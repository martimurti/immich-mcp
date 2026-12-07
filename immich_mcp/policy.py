"""Visibility policy: a client sees only albums matching the allow-list, and only assets inside them.

Immich's own album filter is AND (an asset must be in *every* listed album), so "in any allowed album"
can't be one query. We keep a cached set of visible asset IDs, refreshed every few minutes and after
every write, and confirm misses with a direct per-asset album lookup.
"""
from __future__ import annotations

import asyncio
import time
from uuid import UUID

from .config import Config
from .immich import Immich, ImmichError


class Denied(Exception):
    """The asset or album exists (or may exist) but is outside the allow-list. Reported as not_found."""


class AlbumReadApprovalRequired(Exception):
    """Immich album GET housekeeping needs explicit operator acknowledgement."""


class Policy:
    def __init__(self, cfg: Config, immich: Immich, *, album_ttl: float = 60, asset_ttl: float = 300):
        self.cfg, self.immich = cfg, immich
        self.album_ttl, self.asset_ttl = album_ttl, asset_ttl
        self._albums: list[dict] = []
        self._albums_at = float("-inf")     # never loaded (monotonic() starts near 0 on a fresh boot)
        self._assets: set[str] = set()
        self._people: dict[str, dict] = {}
        self._album_members: dict[str, set[str]] = {}
        self._excluded_album_ids: list[str] = []
        self._assets_at = float("-inf")
        self._lock = asyncio.Lock()

    def _check_album_reads(self):
        if self.cfg.read_only and not self.cfg.allow_album_read_housekeeping:
            raise AlbumReadApprovalRequired("Immich album reads may repair covers; explicit housekeeping approval is required")

    async def _fetch_albums(self, asset_id=None):
        self._check_album_reads()
        return await self.immich.albums(asset_id)

    @staticmethod
    def _validate_id(value: str):
        try:
            parsed = UUID(value)
            if parsed.version != 4 or str(parsed) != value.lower():
                raise ValueError("Immich requires a hyphenated UUIDv4")
        except (ValueError, TypeError, AttributeError):
            raise Denied("invalid UUID") from None

    def invalidate(self):
        self._albums_at = self._assets_at = float("-inf")

    async def visible_albums(self) -> list[dict]:
        if time.monotonic() - self._albums_at > self.album_ttl:
            allb = await self._fetch_albums()
            self._albums = sorted((a for a in allb if self.cfg.album_allowed(a["albumName"])),
                                  key=lambda a: a["albumName"])
            self._albums_at = time.monotonic()
        return self._albums

    async def visible_asset_ids(self) -> set[str]:
        async with self._lock:
            if time.monotonic() - self._assets_at > self.asset_ttl:
                # Refresh names directly: a near-expiry album cache must not extend revocation.
                allb = await self._fetch_albums()
                refreshed_at = time.monotonic()
                albums = sorted((a for a in allb if self.cfg.album_allowed(a["albumName"])),
                                key=lambda a: a["albumName"])
                excluded_albums = [a["id"] for a in allb if self.cfg.album_excluded(a["albumName"])]
                members: dict[str, set[str]] = {}
                ids: set[str] = set()
                rows: dict[str, list] = {}          # asset id -> its people
                excluded: set[str] = set()

                async def scan(body: dict, into_ids: bool):
                    page = 1
                    while page:
                        r = await self.immich.search_metadata({**body, "size": 1000, "page": page, "withPeople": True})
                        for x in r["items"]:
                            if into_ids:
                                if body.get("albumIds"):
                                    members.setdefault(body["albumIds"][0], set()).add(x["id"])
                                ids.add(x["id"])
                                rows[x["id"]] = x.get("people") or []
                            else:
                                excluded.add(x["id"])
                        page = int(r["nextPage"]) if r.get("nextPage") else 0

                for a in albums:
                    await scan({"albumIds": [a["id"]]}, True)
                if self.cfg.include_assets_without_album:
                    await scan({"isNotInAlbum": True}, True)
                for aid in excluded_albums:
                    await scan({"albumIds": [aid]}, False)
                ids -= excluded
                people: dict[str, dict] = {}
                for aid in ids:
                    for p in rows.get(aid, []):
                        e = people.setdefault(p["id"], {"id": p["id"], "name": p.get("name") or "", "photo_count": 0})
                        e["photo_count"] += 1
                self._albums, self._albums_at = albums, refreshed_at
                self._album_members, self._excluded_album_ids = members, excluded_albums
                self._assets, self._people, self._assets_at = ids, people, refreshed_at
            return self._assets

    async def album_asset_count(self, album_id: str) -> int:
        visible = await self.visible_asset_ids()
        return len(self._album_members.get(album_id, set()) & visible)

    async def search_filter(self, album_id: str | None = None) -> dict | None:
        """Native any-album union, with deny membership excluded before ranking/limits."""
        await self.visible_asset_ids()
        if album_id:
            await self.album(album_id)
            result = {"albumIds": {"any": [album_id]}}
        else:
            branches = []
            if self._albums:
                branches.append({"albumIds": {"any": [a["id"] for a in self._albums]}})
            if self.cfg.include_assets_without_album:
                branches.append({"hasAlbums": {"eq": False}})
            if not branches:
                return None
            result = branches[0] if len(branches) == 1 else {"or": branches}
        if self._excluded_album_ids:
            result.setdefault("albumIds", {})["none"] = list(self._excluded_album_ids)
        return result

    async def visible_people(self) -> dict[str, dict]:
        """People who appear in at least one visible asset -> {id, name, photo_count (visible photos)}."""
        await self.visible_asset_ids()
        return self._people

    async def require_person(self, person_id: str) -> dict:
        p = (await self.visible_people()).get(person_id)
        if not p:
            raise Denied(person_id)
        return p

    async def album(self, album_id: str) -> dict:
        self._validate_id(album_id)
        self._check_album_reads()
        try:
            a = await self.immich.album(album_id)
        except ImmichError as e:
            if e.kind in ("not_found", "bad_request", "permission"):
                raise Denied(album_id)
            raise
        if not self.cfg.album_allowed(a["albumName"]):
            raise Denied(album_id)
        return a

    async def is_visible(self, asset_id: str) -> bool:
        self._validate_id(asset_id)
        if asset_id in await self.visible_asset_ids():
            return True
        try:   # cache may be stale (just uploaded/added): ask Immich directly. Exclude wins.
            names = [a["albumName"] for a in await self._fetch_albums(asset_id)]
        except ImmichError:
            return False
        if any(self.cfg.album_excluded(n) for n in names):
            return False
        if any(self.cfg.album_allowed(n) for n in names):
            return True
        if not names and self.cfg.include_assets_without_album:
            # Empty album lists can mean private partner albums, not genuinely unfiled.
            r = await self.immich.search_metadata({"id": asset_id, "isNotInAlbum": True, "size": 1})
            return any(a["id"] == asset_id and not a.get("isTrashed") and
                       a.get("visibility") not in ("hidden", "locked") for a in r["items"])
        return False

    async def require_assets(self, ids: list[str]) -> None:
        hidden = [i for i in ids if not await self.is_visible(i)]
        if hidden:
            raise Denied(", ".join(hidden))

    async def visible_album_names_for(self, asset_id: str) -> list[dict]:
        return [{"id": a["id"], "name": a["albumName"]} for a in await self._fetch_albums(asset_id)
                if self.cfg.album_allowed(a["albumName"])]
