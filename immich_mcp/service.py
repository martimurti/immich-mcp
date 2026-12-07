"""Tool logic, independent of MCP and of the transport. server.py only adapts these to MCP tools."""
from __future__ import annotations

import base64
import hashlib
import functools
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from .auth import principal
from .config import Config
from .immich import Immich, ImmichError
from .ingest import IngestError, Media, check_media, fetch_url, from_base64
from .ledger import Ledger, upload_id_for
from .policy import AlbumReadApprovalRequired, Denied, Policy

audit_log = logging.getLogger("immich_mcp.audit")
PAGE_MAX = 100


class ToolFailure(Exception):
    """Raised to the client as a tool error. kind is machine-readable."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"[{kind}] {message}")
        self.kind, self.message = kind, message


def requires_write(fn):
    """Reject non-read operations before their network, ledger, or filesystem work."""
    @functools.wraps(fn)
    async def guarded(self, *args, **kwargs):
        if self.cfg.read_only:
            raise ToolFailure("permission", "operation disabled by READ_ONLY")
        return await fn(self, *args, **kwargs)
    return guarded


def audit(action: str, **fields):
    audit_log.info(json.dumps({"action": action, "principal": principal.get(), **fields}, default=str))


def _asset_summary(a: dict) -> dict:
    exif = a.get("exifInfo") or {}
    return {
        "id": a["id"], "type": a.get("type"), "filename": a.get("originalFileName"),
        "mime_type": a.get("originalMimeType"),
        "taken_at": a.get("localDateTime") or a.get("fileCreatedAt"),
        "width": a.get("width") or exif.get("exifImageWidth"), "height": a.get("height") or exif.get("exifImageHeight"),
        "is_favorite": a.get("isFavorite", False), "duplicate_id": a.get("duplicateId"),
        "description": exif.get("description") or None,
    }


def _album_summary(a: dict) -> dict:
    return {"id": a["id"], "name": a["albumName"], "asset_count": a.get("assetCount", 0),
            "description": a.get("description") or "", "start_date": a.get("startDate"), "end_date": a.get("endDate")}


# Same convention as the semantic captioner: prose caption first, then (optionally) this separator and the
# image's generation JSON. Caption edits only ever touch the part before it.
GEN_INFO_SEPARATOR = "\n\n--- generation info ---\n"


def split_description(desc: str | None) -> tuple[str, str]:
    """-> (caption, tail) where tail is "" or GEN_INFO_SEPARATOR + generation info, unchanged."""
    desc = desc or ""
    i = desc.find(GEN_INFO_SEPARATOR)
    if i == -1:
        return desc.strip(), ""
    return desc[:i].strip(), desc[i:]


def _page(page: int, page_size: int) -> tuple[int, int]:
    return max(1, int(page or 1)), min(PAGE_MAX, max(1, int(page_size or 25)))


class Service:
    def __init__(self, cfg: Config, immich: Immich, ledger: Ledger | None):
        self.cfg, self.immich, self.ledger = cfg, immich, ledger
        self.policy = Policy(cfg, immich)

    async def _wrap(self, coro):
        try:
            return await coro
        except AlbumReadApprovalRequired as e:
            raise ToolFailure("permission", str(e))
        except Denied as e:
            raise ToolFailure("not_found", f"not found or not visible to this connector: {e}")
        except ImmichError as e:
            raise ToolFailure(e.kind, e.message)
        except IngestError as e:
            raise ToolFailure(e.kind, e.message)

    # ------------------------------------------------------------------ discovery
    async def server_info(self) -> dict:
        return {
            "server": "immich-mcp", "immich_version": await self.immich.version(),
            "visible_album_prefixes": list(self.cfg.allowed_album_prefixes),
            "excluded_album_prefixes": list(self.cfg.excluded_album_prefixes),
            "includes_assets_without_album": self.cfg.include_assets_without_album,
            "visible_album_count": len(await self.policy.visible_albums()),
            "limits": {"max_upload_bytes": self.cfg.max_upload_bytes, "max_base64_bytes": self.cfg.max_base64_bytes,
                       "max_page_size": PAGE_MAX},
            "read_only": self.cfg.read_only,
            "upload_sources": [] if self.cfg.read_only else ["data_base64", "url (public https only)", "file (ChatGPT file param)"],
            "delete_behavior": "disabled" if self.cfg.read_only else "moves to Immich trash; recovery follows Immich retention settings",
            "share_links_enabled": bool(not self.cfg.read_only and self.cfg.share_links_enabled and self.cfg.public_immich_url),
        }

    async def list_albums(self, name_contains: str | None, page: int, page_size: int) -> dict:
        page, size = _page(page, page_size)
        await self.policy.visible_asset_ids()
        albums = await self.policy.visible_albums()
        if name_contains:
            albums = [a for a in albums if name_contains.lower() in a["albumName"].lower()]
        chunk = albums[(page - 1) * size: page * size]
        return {"albums": [await self._visible_album_summary(a) for a in chunk], "total": len(albums), "page": page,
                "next_page": page + 1 if page * size < len(albums) else None}

    async def _visible_album_summary(self, album: dict) -> dict:
        count = await self.policy.album_asset_count(album["id"])
        # Upstream album dates include excluded members; suppress those aggregates.
        return _album_summary({**album, "assetCount": count, "startDate": None, "endDate": None})

    async def get_album(self, album_id: str, page: int, page_size: int) -> dict:
        page, size = _page(page, page_size)
        a = await self.policy.album(album_id)
        visible = await self.policy.visible_asset_ids()
        # Count and page share the same live stream; retain only the requested range.
        selected, count, ipage, cursor = [], 0, 1, None
        structured = tuple(int(p) for p in (await self.immich.version()).split(".")[:2]) >= (3, 2)
        start, stop = (page - 1) * size, page * size
        while True:
            if structured:
                body = {"filter": {"albumIds": {"any": [album_id]}, "trashedAt": {"eq": None}},
                        "size": 1000, "withExif": True, "orderBy": {"field": "fileCreatedAt", "direction": "asc"}}
                if cursor:
                    body["cursor"] = cursor
            else:
                body = {"albumIds": [album_id], "page": ipage, "size": 1000, "order": "asc", "withExif": True}
            result = await self.immich.search_metadata(body)
            for row in result["items"]:
                if row["id"] in visible:
                    if start <= count < stop:
                        selected.append(_asset_summary(row))
                    count += 1
            cursor = result.get("nextCursor") if structured else None
            if structured:
                if not cursor:
                    break
            elif result.get("nextPage"):
                ipage = int(result["nextPage"])
            else:
                break
        summary = _album_summary({**a, "assetCount": count, "startDate": None, "endDate": None})
        return {"album": summary, "assets": selected, "page": page,
                "next_page": page + 1 if count > stop else None}

    async def search_assets(self, *, query, filename, description, asset_type, taken_after, taken_before,
                            album_id, is_favorite, page, page_size, person_ids=None, tag_ids=None) -> dict:
        page, size = _page(page, page_size)
        if album_id is not None:
            self.policy._validate_id(album_id)
        version = tuple(int(p) for p in (await self.immich.version()).split(".")[:2])
        if version < (3, 2):
            if self.cfg.read_only:
                raise ToolFailure("not_configured", "READ_ONLY search requires Immich >=3.2")
            return await self._legacy_search_assets(query=query, filename=filename, description=description,
                asset_type=asset_type, taken_after=taken_after, taken_before=taken_before, album_id=album_id,
                is_favorite=is_favorite, page=page, page_size=page_size, person_ids=person_ids, tag_ids=tag_ids)
        visible = await self.policy.visible_asset_ids()
        selection = await self.policy.search_filter(album_id)
        if selection is None:
            return {"assets": [], "page": page, "next_page": None, "truncated_scan": False}
        selection["trashedAt"] = {"eq": None}
        if asset_type:
            selection["type"] = {"eq": asset_type}
        if taken_after or taken_before:
            selection["takenAt"] = {}
            if taken_after:
                selection["takenAt"]["gte"] = taken_after
            if taken_before:
                selection["takenAt"]["lt"] = taken_before
        if is_favorite is not None:
            selection["isFavorite"] = {"eq": is_favorite}
        if person_ids:
            selection["personIds"] = {"all": list(person_ids)}
        if tag_ids:
            selection["tagIds"] = {"all": list(tag_ids)}
        if filename:
            selection["originalFileName"] = {"like": self._literal_pattern(filename)}
        if description:
            selection["description"] = {"like": self._literal_pattern(description)}
        # Immich >=3.2 structured filters are mutually exclusive with flat fields/page.
        # One bounded top-result request preserves native ranking across the album union.
        limit = min(1000, max(1, self.cfg.search_scan_limit))
        body = {"filter": selection, "withExif": True, "size": min(1000, limit + 1)}
        search = self.immich.search_smart if query else self.immich.search_metadata
        if query:
            body["query"] = query
        r = await search(body)
        hits = [x for x in r["items"][:limit] if x["id"] in visible]
        return {"assets": [_asset_summary(x) for x in hits[(page - 1) * size:page * size]], "page": page,
                "next_page": page + 1 if len(hits) > page * size else None,
                "truncated_scan": bool(len(r["items"]) > limit or (limit == 1000 and len(r["items"]) == limit)
                                       or r.get("nextPage") or r.get("nextCursor") or r.get("total", 0) > len(r["items"]))}

    @staticmethod
    def _literal_pattern(value: str) -> str:
        # Escape after the punctuation substitutions in PostgreSQL's default unaccent rules.
        # Immich adds surrounding wildcards itself. A custom unaccent dictionary is not supported.
        value = value.translate(str.maketrans({'＿':'_', '％':'%', '﹪':'%', '＼':'\\', '﹨':'\\', '∖':'\\'}))
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def _legacy_search_assets(self, *, query, filename, description, asset_type, taken_after, taken_before,
                            album_id, is_favorite, page, page_size, person_ids=None, tag_ids=None) -> dict:
        page, size = _page(page, page_size)
        body: dict = {"withExif": True}
        if asset_type:
            body["type"] = asset_type
        if taken_after:
            body["takenAfter"] = taken_after
        if taken_before:
            body["takenBefore"] = taken_before
        if is_favorite is not None:
            body["isFavorite"] = is_favorite
        if album_id:
            await self.policy.album(album_id)
            body["albumIds"] = [album_id]
        if person_ids:
            body["personIds"] = list(person_ids)       # Immich: the asset must show ALL of these people
        if tag_ids:
            body["tagIds"] = list(tag_ids)
        if not query:
            if filename:
                body["originalFileName"] = filename
            if description:
                body["description"] = description
        search = self.immich.search_smart if query else self.immich.search_metadata
        if query:
            body["query"] = query
        visible = await self.policy.visible_asset_ids()     # always: an allowed album can hold excluded assets
        want_from, want_to = (page - 1) * size, page * size
        hits, scanned, ipage, more = [], 0, 1, True
        while more and len(hits) < want_to + 1 and scanned < self.cfg.search_scan_limit:
            r = await search({**body, "page": ipage, "size": 100})
            items = r["items"]
            scanned += len(items)
            if query and (filename or description):   # smart search can't combine these server-side
                items = [x for x in items if (not filename or filename.lower() in (x.get("originalFileName") or "").lower())
                         and (not description or description.lower() in ((x.get("exifInfo") or {}).get("description") or "").lower())]
            hits += [x for x in items if visible is None or x["id"] in visible]
            more = bool(r.get("nextPage"))
            ipage += 1
        return {"assets": [_asset_summary(x) for x in hits[want_from:want_to]], "page": page,
                "next_page": page + 1 if len(hits) > want_to else None,
                "truncated_scan": more and scanned >= self.cfg.search_scan_limit}

    async def get_asset(self, asset_id: str) -> dict:
        await self.policy.require_assets([asset_id])
        a = await self.immich.asset(asset_id)
        out = _asset_summary(a)
        exif = a.get("exifInfo") or {}
        out.update({
            "rating": exif.get("rating"), "camera": " ".join(x for x in (exif.get("make"), exif.get("model")) if x) or None,
            "location": ", ".join(x for x in (exif.get("city"), exif.get("state"), exif.get("country")) if x) or None,
            "file_size": exif.get("fileSizeInByte"),
            "people": [{"id": p["id"], "name": p.get("name") or ""} for p in a.get("people", []) or []],
            "tags": [t.get("value") or t.get("name") for t in a.get("tags", []) or []],
            "albums": await self.policy.visible_album_names_for(asset_id),
            "is_archived": a.get("visibility") == "archive",
            "is_trashed": a.get("isTrashed", False),
        })
        return out

    async def get_asset_image(self, asset_id: str, size: str) -> tuple[bytes, str, dict]:
        await self.policy.require_assets([asset_id])
        data, mime = await self.immich.thumbnail(asset_id, size)
        if len(data) > self.cfg.max_image_return_bytes and size == "preview":
            data, mime = await self.immich.thumbnail(asset_id, "thumbnail")
            size = "thumbnail"
        return data, mime, {"asset_id": asset_id, "size": size, "mime_type": mime, "bytes": len(data)}

    @requires_write
    async def get_duplicates(self, page: int, page_size: int) -> dict:
        page, size = _page(page, page_size)
        visible = await self.policy.visible_asset_ids()
        groups = []
        for g in await self.immich.duplicates():
            assets = [a for a in g.get("assets", []) if a["id"] in visible]
            if len(assets) >= 2:
                groups.append({"duplicate_id": g["duplicateId"], "assets": [_asset_summary(a) for a in assets],
                               "suggested_keep": [i for i in g.get("suggestedKeepAssetIds", []) if i in visible]})
        return {"groups": groups[(page - 1) * size: page * size], "total": len(groups), "page": page,
                "next_page": page + 1 if page * size < len(groups) else None}

    # ------------------------------------------------------------------ albums
    async def _resolve_album(self, album_id: str | None, album_name: str | None, create: bool) -> dict:
        if album_id:
            return await self.policy.album(album_id)
        if not album_name:
            raise ToolFailure("bad_request", "give album_id or album_name")
        for a in await self.policy.visible_albums():
            if a["albumName"] == album_name:
                return a
        if not create:
            raise ToolFailure("not_found", f"no visible album named {album_name!r}")
        return (await self.create_album(album_name, ""))["album_raw"]

    @requires_write
    async def create_album(self, name: str, description: str) -> dict:
        name = name.strip()
        if not self.cfg.album_allowed(name):
            raise ToolFailure("permission", f"album names must start with one of {list(self.cfg.allowed_album_prefixes)}")
        self.policy.invalidate()
        for a in await self.policy.visible_albums():
            if a["albumName"] == name:
                return {"album": _album_summary(a), "created": False, "album_raw": a}
        a = await self.immich.create_album(name, description)
        audit("create_album", album_id=a["id"], name=name)
        self.policy.invalidate()
        return {"album": _album_summary(a), "created": True, "album_raw": a}

    @requires_write
    async def update_album(self, album_id: str, new_name: str | None, description: str | None) -> dict:
        if new_name is None and description is None:
            raise ToolFailure("bad_request", "give new_name and/or description")
        a = await self.policy.album(album_id)                 # must be visible now
        fields: dict = {}
        if new_name is not None:
            new_name = new_name.strip()
            if not self.cfg.album_allowed(new_name):           # ...and stay visible afterwards
                raise ToolFailure("permission", f"album names must start with one of {list(self.cfg.allowed_album_prefixes)}")
            if new_name != a["albumName"]:
                self.policy.invalidate()
                clash = [x for x in await self.policy.visible_albums() if x["albumName"] == new_name and x["id"] != album_id]
                if clash:
                    raise ToolFailure("bad_request", f"another album is already named {new_name!r} ({clash[0]['id']})")
            fields["albumName"] = new_name
        if description is not None:
            fields["description"] = description
        updated = await self.immich.update_album(album_id, fields)
        audit("update_album", album_id=album_id, old_name=a["albumName"], new_name=fields.get("albumName"),
              description_changed=description is not None)
        self.policy.invalidate()
        return {"album": _album_summary({**a, **updated}), "old_name": a["albumName"]}

    @requires_write
    async def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict:
        a = await self.policy.album(album_id)
        await self.policy.require_assets(asset_ids)   # never pull a hidden asset into a visible album
        res = await self.immich.add_to_album(album_id, asset_ids)
        audit("add_assets_to_album", album_id=album_id, asset_ids=asset_ids)
        self.policy.invalidate()
        return {"album_id": album_id, "album_name": a["albumName"], "results": [
            {"asset_id": r["id"], "status": "added" if r.get("success") else ("already_in_album" if r.get("error") == "duplicate" else "failed"),
             "error": None if r.get("success") or r.get("error") == "duplicate" else r.get("error")} for r in res]}

    @requires_write
    async def remove_assets_from_album(self, album_id: str, asset_ids: list[str], confirm: bool) -> dict:
        if confirm is not True:
            raise ToolFailure("confirmation_required", "set confirm=true to remove assets from the album (originals are kept)")
        a = await self.policy.album(album_id)
        res = await self.immich.remove_from_album(album_id, asset_ids)
        audit("remove_assets_from_album", album_id=album_id, asset_ids=asset_ids)
        self.policy.invalidate()
        return {"album_id": album_id, "album_name": a["albumName"], "results": [
            {"asset_id": r["id"], "status": "removed" if r.get("success") else "failed",
             "error": None if r.get("success") else r.get("error")} for r in res]}

    # ------------------------------------------------------------------ event albums
    async def _scan(self, body: dict) -> list[dict]:
        out, page = [], 1
        while page:
            r = await self.immich.search_metadata({**body, "size": 1000, "page": page})
            out += r["items"]
            page = int(r["nextPage"]) if r.get("nextPage") else 0
        return out

    async def _event_assets(self, after: datetime, before: datetime, album_id: str | None = None) -> list[dict]:
        seen, out = set(), []
        for vis in ("timeline", "archive"):          # never hidden (live-photo motion parts) or locked
            body = {"takenAfter": after.isoformat().replace("+00:00", "Z"),
                    "takenBefore": before.isoformat().replace("+00:00", "Z"), "visibility": vis, "withExif": True}
            if album_id:
                body["albumIds"] = [album_id]
            for a in await self._scan(body):
                if a["id"] not in seen and not a.get("isTrashed"):
                    seen.add(a["id"]); out.append(a)
        return out

    @requires_write
    async def file_event_pictures(self, *, title: str, start: str, end: str, apply: bool,
                                  timezone_name: str | None, pad_minutes: int | None,
                                  album_id: str | None = None, new_album: bool = False) -> dict:
        from zoneinfo import ZoneInfo
        from .events import EventError, album_number, parse_rules, pick_album, rule_of, shot_time, window
        if not self.cfg.events_enabled:
            raise ToolFailure("not_configured", "event albums are not enabled on this server (EVENT_CAMERA_RULES)")
        title = (title or "").strip()
        if not title:
            raise ToolFailure("bad_request", "title is required")
        try:
            tz = ZoneInfo(timezone_name or self.cfg.event_timezone)
        except Exception:
            raise ToolFailure("bad_request", f"unknown time zone {timezone_name!r}")
        pad = self.cfg.event_pad_minutes if pad_minutes is None else pad_minutes
        try:
            rules = parse_rules(self.cfg.event_camera_rules_json)
            ws, we, all_day = window(start, end, tz, pad)
        except EventError as e:
            raise ToolFailure("bad_request", str(e))
        # Query a day wider in UTC, then filter on the wall clock (events.shot_time).
        q_after = ws.replace(tzinfo=tz).astimezone(timezone.utc) - timedelta(days=1)
        q_before = we.replace(tzinfo=tz).astimezone(timezone.utc) + timedelta(days=1)

        def inside(a: dict) -> bool:
            t = shot_time(a, rule_of(a, rules))
            return t is not None and ws <= t < we

        in_window = [a for a in await self._event_assets(q_after, q_before) if inside(a)]

        all_albums = await self.immich.albums()
        excluded: set[str] = set()                   # the deny list still wins
        for al in all_albums:
            if self.cfg.album_excluded(al["albumName"]):
                excluded |= {a["id"] for a in await self._event_assets(q_after, q_before, al["id"])}
        matched: list[tuple[dict, str]] = []
        for a in in_window:
            r = rule_of(a, rules)
            if r and a["id"] not in excluded:
                matched.append((a, r["device"]))
        by_device: dict[str, int] = {}
        for _, d in matched:
            by_device[d] = by_device.get(d, 0) + 1
        ids = [a["id"] for a, _ in matched]

        prefix = self.cfg.event_album_prefix
        # Albums that already hold pictures from inside this window: probably this event under another name.
        idset = set(ids)
        candidates = []
        for al in all_albums:
            if album_number(al["albumName"], prefix) is None or not self.cfg.album_allowed(al["albumName"]):
                continue
            sd, ed = (al.get("startDate") or "")[:10], (al.get("endDate") or "")[:10]
            if sd and ed and (ed < ws.date().isoformat() or sd > we.date().isoformat()):
                continue
            held = [a for a in await self._event_assets(q_after, q_before, al["id"]) if inside(a)]
            if held:
                candidates.append({"album_id": al["id"], "album_name": al["albumName"], "assets_in_window": len(held),
                                   "matched_already_in": len(idset & {a["id"] for a in held})})
        candidates.sort(key=lambda c: -c["assets_in_window"])

        try:
            existing, album_name = pick_album(all_albums, prefix, title, self.cfg.event_number_min, self.cfg.event_number_max)
        except EventError as e:
            raise ToolFailure("bad_request", str(e))
        if album_id:
            chosen = next((a for a in all_albums if a["id"] == album_id), None)
            if not chosen or album_number(chosen["albumName"], prefix) is None or not self.cfg.album_allowed(chosen["albumName"]):
                raise ToolFailure("bad_request", f"album_id must be an existing visible {prefix}nnn album")
            existing, album_name = chosen, chosen["albumName"]
        if not self.cfg.album_allowed(album_name):
            raise ToolFailure("permission", f"{album_name!r} would not be a visible album")
        out = {"event": title, "window_start": ws.isoformat(), "window_end": we.isoformat(), "time_zone": tz.key,
               "all_day": all_day, "pad_minutes": 0 if all_day else pad, "album_name": album_name,
               "album_id": existing["id"] if existing else None, "album_existed": existing is not None,
               "matched": len(ids), "by_device": by_device, "skipped_excluded": len(excluded & {a["id"] for a in in_window}),
               "in_window": len(in_window), "existing_candidates": candidates, "applied": False, "added": 0,
               "already_in_album": 0, "failed": 0, "verified_in_album": 0, "asset_ids": []}
        if apply and not existing and candidates and not new_album:
            raise ToolFailure("possible_duplicate",
                              "these albums already hold pictures from this event's window: "
                              + "; ".join(f"{c['album_name']} ({c['album_id']}, {c['assets_in_window']} in window)" for c in candidates)
                              + ". Pass album_id to add to one of them, or new_album=true to create "
                              + album_name + " anyway. Ask the owner if unsure.")
        if not apply or not ids:
            return out
        if existing:
            album = existing
        else:
            album = await self.immich.create_album(album_name, f"{title} ({ws:%Y-%m-%d}). Filed by file_event_pictures.")
            audit("create_album", album_id=album["id"], name=album_name, via="file_event_pictures")
        res = []
        for i in range(0, len(ids), 500):
            res += await self.immich.add_to_album(album["id"], ids[i:i + 500]) or []
        # Intentionally bypasses policy.require_assets: these are the owner's own camera shots, selected by rule, and
        # they become visible by landing in an allowed album.
        audit("file_event_pictures", album_id=album["id"], album_name=album_name, event=title,
              window=[ws.isoformat(), we.isoformat(), tz.key], asset_ids=ids, by_device=by_device)
        self.policy.invalidate()
        now_in = {a["id"] for a in await self._event_assets(q_after, q_before, album["id"])}
        out.update(applied=True, album_id=album["id"],
                   added=sum(1 for r in res if r.get("success")),
                   already_in_album=sum(1 for r in res if not r.get("success") and r.get("error") == "duplicate"),
                   failed=sum(1 for r in res if not r.get("success") and r.get("error") != "duplicate"),
                   verified_in_album=len(set(ids) & now_in), asset_ids=sorted(set(ids) & now_in))
        return out

    # ------------------------------------------------------------------ asset changes
    @requires_write
    async def set_caption(self, asset_ids: list[str], caption: str, mode: str) -> dict:
        """Edit only the caption part of each description; a generation-info section after GEN_INFO_SEPARATOR
        (written by the semantic captioner for AI-generated images) is kept byte-for-byte."""
        if mode not in ("replace", "append"):
            raise ToolFailure("bad_request", "mode must be replace or append")
        await self.policy.require_assets(asset_ids)
        caption = caption.strip()
        results = []
        for aid in asset_ids:
            current = ((await self.immich.asset(aid)).get("exifInfo") or {}).get("description") or ""
            prose, tail = split_description(current)
            new_prose = (prose + "\n\n" + caption).strip() if mode == "append" and prose else caption
            new_desc = new_prose + tail
            if new_desc != current:
                await self.immich.update_assets([aid], {"description": new_desc})
            results.append({"asset_id": aid, "caption": new_prose, "kept_generation_info": bool(tail),
                            "changed": new_desc != current})
        audit("set_caption", asset_ids=asset_ids, mode=mode, chars=len(caption))
        return {"results": results}

    @requires_write
    async def update_asset_metadata(self, asset_ids: list[str], description, is_favorite, rating, taken_at) -> dict:
        await self.policy.require_assets(asset_ids)
        fields = {k: v for k, v in {"isFavorite": is_favorite, "rating": rating,
                                    "dateTimeOriginal": taken_at}.items() if v is not None}
        if not fields and description is None:
            raise ToolFailure("bad_request", "nothing to update")
        if fields:
            await self.immich.update_assets(asset_ids, fields)
        if description is not None:            # same caption-only rule as set_caption
            await self.set_caption(asset_ids, description, "replace")
        names = sorted(fields) + (["description"] if description is not None else [])
        audit("update_asset_metadata", asset_ids=asset_ids, fields=names)
        return {"updated": asset_ids, "fields": names}

    @requires_write
    async def delete_assets(self, asset_ids: list[str], confirm: bool) -> dict:
        if confirm is not True:
            raise ToolFailure("confirmation_required", "set confirm=true to move these assets to the Immich trash")
        await self.policy.require_assets(asset_ids)
        await self.immich.trash(asset_ids)
        audit("delete_assets", asset_ids=asset_ids, mode="trash")
        self.policy.invalidate()
        return {"trashed": asset_ids, "restorable_days": 30}

    # ------------------------------------------------------------------ people
    async def list_people(self, name_contains: str | None, named_only: bool, page: int, page_size: int) -> dict:
        page, size = _page(page, page_size)
        people = list((await self.policy.visible_people()).values())
        if named_only:
            people = [p for p in people if p["name"]]
        if name_contains:
            people = [p for p in people if name_contains.lower() in p["name"].lower()]
        people.sort(key=lambda p: (-p.get("photo_count", 0), p["name"].lower()))
        chunk = people[(page - 1) * size: page * size]
        return {"people": [{"id": p["id"], "name": p["name"], "photo_count": p.get("photo_count", 0)} for p in chunk],
                "total": len(people), "page": page, "next_page": page + 1 if page * size < len(people) else None}

    @requires_write
    async def name_person(self, person_id: str, name: str) -> dict:
        before = await self.policy.require_person(person_id)
        name = name.strip()
        if not name:
            raise ToolFailure("bad_request", "name must not be empty")
        await self.immich.update_person(person_id, {"name": name})
        audit("name_person", person_id=person_id, old_name=before["name"], new_name=name)
        self.policy.invalidate()
        return {"id": person_id, "name": name, "old_name": before["name"]}

    # ------------------------------------------------------------------ archive
    @requires_write
    async def set_archived(self, asset_ids: list[str], archived: bool) -> dict:
        await self.policy.require_assets(asset_ids)
        changed, unchanged, skipped = [], [], []
        target = "archive" if archived else "timeline"
        for aid in asset_ids:
            vis = (await self.immich.asset(aid)).get("visibility")
            if vis not in ("archive", "timeline"):
                skipped.append({"asset_id": aid, "visibility": vis})   # locked / hidden: never touched
            elif vis == target:
                unchanged.append(aid)
            else:
                changed.append(aid)
        if changed:
            await self.immich.update_assets(changed, {"visibility": target})
            audit("set_archived", asset_ids=changed, archived=archived)
        return {"archived": archived, "changed": changed, "unchanged": unchanged, "skipped": skipped}

    # ------------------------------------------------------------------ batch upload
    @requires_write
    async def upload_assets(self, *, album_id, album_name, files, urls, images, taken_at) -> dict:
        items = [("file", f) for f in files or []] + [("url", u) for u in urls or []] + [("base64", i) for i in images or []]
        if not items:
            raise ToolFailure("bad_request", "give at least one of files, urls or images")
        if len(items) > self.cfg.max_batch_items:
            raise ToolFailure("too_large", f"{len(items)} items; the limit is {self.cfg.max_batch_items} per call")
        album = await self._resolve_album(album_id, album_name, create=True)
        results, counts = [], {"created": 0, "duplicate": 0, "already_uploaded": 0, "failed": 0}
        for i, (kind, it) in enumerate(items, 1):
            try:
                if kind == "file":
                    media, source = await self.get_media(data_base64=None, url=None, file=it, filename=None, mime_type=None)
                elif kind == "url":
                    media, source = await self.get_media(data_base64=None, url=it, file=None, filename=None, mime_type=None)
                else:
                    media, source = await self.get_media(data_base64=it.get("data_base64"), url=None, file=None,
                                                         filename=it.get("filename"), mime_type=it.get("mime_type"))
                r = await self.store(media, source, album, taken_at=taken_at)
                counts[r["status"]] += 1
                results.append({"index": i, "status": r["status"], "upload_id": r["upload_id"], "asset_id": r["asset_id"],
                                "filename": r["filename"], "album_status": r["album"]["status"], "error": None})
            except (IngestError, ImmichError, ToolFailure) as e:
                counts["failed"] += 1
                kind_ = getattr(e, "kind", "server")
                results.append({"index": i, "status": "failed", "upload_id": None, "asset_id": None, "filename": None,
                                "album_status": None, "error": f"[{kind_}] {getattr(e, 'message', str(e))}"})
        return {"album": {"id": album["id"], "name": album["albumName"]}, "counts": counts, "results": results}

    # ------------------------------------------------------------------ chunked uploads (files bigger than one request)
    CHUNK_TTL = 24 * 3600

    def _chunk_dir(self, session_id: str):
        from pathlib import Path
        return Path(self.cfg.state_dir) / "chunks" / session_id

    def _expire_chunk_sessions(self):
        import shutil
        for sid in self.ledger.expired_chunk_sessions(self.CHUNK_TTL):
            shutil.rmtree(self._chunk_dir(sid), ignore_errors=True)
            self.ledger.drop_chunk_session(sid)

    @requires_write
    async def begin_upload(self, *, filename, total_bytes, mime_type, sha256, album_id, album_name, taken_at,
                           description) -> dict:
        import uuid
        self._expire_chunk_sessions()
        total = int(total_bytes)
        if total < 1 or total > self.cfg.max_upload_bytes:
            raise ToolFailure("too_large" if total > 0 else "bad_request",
                              f"total_bytes must be 1..{self.cfg.max_upload_bytes}")
        if sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ToolFailure("bad_request", "sha256 must be 64 hex characters")
        album = await self._resolve_album(album_id, album_name, create=True)
        sid = "us_" + uuid.uuid4().hex
        self._chunk_dir(sid).mkdir(parents=True, exist_ok=True)
        self.ledger.add_chunk_session(sid, filename, mime_type, total, (sha256 or "").lower() or None, album["id"],
                                      taken_at, description, principal.get())
        chunk = min(self.cfg.max_base64_bytes, 16 * 1024 * 1024)
        return {"upload_session": sid, "total_bytes": total, "max_chunk_bytes": self.cfg.max_base64_bytes,
                "suggested_chunk_bytes": chunk, "chunks_needed": -(-total // chunk), "expires_in_hours": 24,
                "album": {"id": album["id"], "name": album["albumName"]}}

    def _session(self, session_id: str) -> dict:
        row = self.ledger.chunk_session(session_id)
        if not row or row["principal"] != principal.get():
            raise ToolFailure("not_found", "no such upload session (it may have expired)")
        return row

    def _received(self, session_id: str) -> tuple[int, list[int]]:
        files = sorted(self._chunk_dir(session_id).glob("*.part"))
        return sum(f.stat().st_size for f in files), [int(f.stem) for f in files]

    @requires_write
    async def upload_chunk(self, upload_session: str, index: int, data_base64: str) -> dict:
        row = self._session(upload_session)
        if index < 0 or index > 100000:
            raise ToolFailure("bad_request", "index must be 0..100000")
        if len(data_base64) > self.cfg.max_base64_bytes * 4 // 3 + 8:
            raise ToolFailure("too_large", f"a chunk may be at most {self.cfg.max_base64_bytes} bytes")
        try:
            data = base64.b64decode(re.sub(r"\s+", "", data_base64), validate=True)
        except (ValueError, TypeError):
            raise ToolFailure("bad_request", "data_base64 is not valid base64")
        if not data:
            raise ToolFailure("bad_request", "empty chunk")
        part = self._chunk_dir(upload_session) / f"{index:06d}.part"
        part.write_bytes(data)                      # re-sending the same index just replaces it
        got, idx = self._received(upload_session)
        if got > row["total_bytes"]:
            part.unlink()
            raise ToolFailure("bad_request", f"chunks now exceed total_bytes ({row['total_bytes']}); chunk {index} discarded")
        return {"upload_session": upload_session, "index": index, "chunk_bytes": len(data),
                "received_bytes": got, "total_bytes": row["total_bytes"], "chunks_received": idx}

    @requires_write
    async def finish_upload(self, upload_session: str) -> dict:
        import shutil
        row = self._session(upload_session)
        got, idx = self._received(upload_session)
        if idx != list(range(len(idx))):
            raise ToolFailure("bad_request", f"chunks must be numbered 0..n-1 with no gaps; have {idx}")
        if got != row["total_bytes"]:
            raise ToolFailure("bad_request", f"received {got} of {row['total_bytes']} bytes; send the missing chunks")
        data = b"".join((self._chunk_dir(upload_session) / f"{i:06d}.part").read_bytes() for i in idx)
        if row["sha256"] and hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ToolFailure("bad_request", "sha256 of the assembled file doesn't match; re-send the chunks")
        media = check_media(data, row["filename"], row["mime"], self.cfg.max_upload_bytes)
        album = await self.policy.album(row["album_id"])
        result = await self.store(media, "chunked", album, taken_at=row["taken_at"], description=row["description"])
        shutil.rmtree(self._chunk_dir(upload_session), ignore_errors=True)
        self.ledger.drop_chunk_session(upload_session)
        return result

    # ------------------------------------------------------------------ share links
    @requires_write
    async def create_share_link(self, asset_ids: list[str], expires_in_hours: int, allow_download: bool,
                                description: str | None, confirm: bool) -> dict:
        if not self.cfg.share_links_enabled:
            raise ToolFailure("not_configured", "share links are disabled on this server (ENABLE_SHARE_LINKS)")
        if not self.cfg.public_immich_url:
            raise ToolFailure("not_configured", "PUBLIC_IMMICH_URL is not set, so a link can't be built")
        if confirm is not True:
            raise ToolFailure("confirmation_required", "set confirm=true: anyone with the link can view these photos")
        hours = max(1, min(int(expires_in_hours or 72), self.cfg.share_link_max_hours))
        await self.policy.require_assets(asset_ids)
        expires = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds").replace("+00:00", "Z")
        link = await self.immich.create_shared_link({
            "type": "INDIVIDUAL", "assetIds": asset_ids, "expiresAt": expires, "allowDownload": bool(allow_download),
            "allowUpload": False, "showMetadata": False, **({"description": description} if description else {})})
        url = f"{self.cfg.public_immich_url}/share/{link['key']}"
        self.ledger.add_share_link(link["id"], url, asset_ids, expires, principal.get())
        audit("create_share_link", link_id=link["id"], asset_ids=asset_ids, expires_at=expires)
        return {"link_id": link["id"], "url": url, "expires_at": expires, "asset_count": len(asset_ids),
                "allow_download": bool(allow_download), "shows_metadata": False}

    @requires_write
    async def revoke_share_link(self, link_id: str) -> dict:
        row = self.ledger.share_link(link_id)
        if not row:
            raise ToolFailure("not_found", "no share link with that id was created through this server")
        if not row["revoked"]:
            try:
                await self.immich.delete_shared_link(link_id)
            except ImmichError as e:
                if e.kind not in ("not_found", "bad_request"):
                    raise
            self.ledger.revoke_share_link(link_id)
            audit("revoke_share_link", link_id=link_id)
        return {"link_id": link_id, "revoked": True}

    # ------------------------------------------------------------------ tags
    async def _all_tags(self) -> list[dict]:
        if not hasattr(self, "_tags_cache") or time.monotonic() - self._tags_cache[0] > 600:   # [0] = -inf: reload
            self._tags_cache = (time.monotonic(), await self.immich.tags())
        return self._tags_cache[1]

    async def list_tags(self, name_contains: str, page: int, page_size: int) -> dict:
        page, size = _page(page, page_size)
        needle = (name_contains or "").strip().lower()
        if len(needle) < 2:
            raise ToolFailure("bad_request", "name_contains needs at least 2 characters (libraries can have tens of thousands of tags)")
        visible = await self.policy.visible_asset_ids()
        candidates = [t for t in await self._all_tags() if needle in (t.get("value") or "").lower()][:200]
        found = []
        for t in candidates:      # only tags that are on at least one visible asset (tag names can be revealing)
            r = await self.immich.search_metadata({"tagIds": [t["id"]], "size": 200})
            n = sum(1 for x in r["items"] if x["id"] in visible)
            if n:
                found.append({"id": t["id"], "name": t.get("value") or t.get("name"), "visible_asset_count": n})
        found.sort(key=lambda t: (-t["visible_asset_count"], t["name"].lower()))
        return {"tags": found[(page - 1) * size: page * size], "total": len(found), "page": page,
                "next_page": page + 1 if page * size < len(found) else None, "scanned_candidates": len(found)}

    async def _tag_id(self, name: str, create: bool) -> str | None:
        name = name.strip()
        for t in await self._all_tags():
            if (t.get("value") or "") == name:
                return t["id"]
        if not create:
            return None
        t = await self.immich.create_tag(name)
        self._tags_cache = (float("-inf"), [])
        audit("create_tag", tag_id=t["id"], name=name)
        return t["id"]

    @requires_write
    async def tag_assets(self, asset_ids: list[str], tags: list[str]) -> dict:
        await self.policy.require_assets(asset_ids)
        out = []
        for name in tags:
            tid = await self._tag_id(name, create=True)
            res = await self.immich.tag_assets(tid, asset_ids)
            out.append({"tag": name.strip(), "tag_id": tid,
                        "added": sum(1 for r in res if r.get("success")), "already": sum(1 for r in res if r.get("error") == "duplicate")})
        audit("tag_assets", asset_ids=asset_ids, tags=tags)
        return {"results": out}

    @requires_write
    async def untag_assets(self, asset_ids: list[str], tags: list[str]) -> dict:
        await self.policy.require_assets(asset_ids)
        out = []
        for name in tags:
            tid = await self._tag_id(name, create=False)
            if not tid:
                out.append({"tag": name.strip(), "tag_id": None, "removed": 0})
                continue
            res = await self.immich.untag_assets(tid, asset_ids)
            out.append({"tag": name.strip(), "tag_id": tid, "removed": sum(1 for r in res if r.get("success"))})
        audit("untag_assets", asset_ids=asset_ids, tags=tags)
        return {"results": out}

    # ------------------------------------------------------------------ uploads
    async def get_media(self, *, data_base64, url, file, filename, mime_type) -> tuple[Media, str]:
        given = [x for x in (data_base64, url, file) if x]
        if len(given) != 1:
            raise ToolFailure("bad_request", "give exactly one of data_base64, url, or file")
        if data_base64:
            return from_base64(data_base64, filename, mime_type, self.cfg.max_base64_bytes), "base64"
        if file:
            dl = file.get("download_url") if isinstance(file, dict) else None
            if not dl:
                raise ToolFailure("bad_request", "file must carry a download_url")
            return await fetch_url(dl, max_bytes=self.cfg.max_upload_bytes, timeout=self.cfg.url_fetch_timeout,
                                   filename=filename or file.get("file_name")), "file"
        return await fetch_url(url, max_bytes=self.cfg.max_upload_bytes, allowed_hosts=self.cfg.url_fetch_allowed_hosts,
                               timeout=self.cfg.url_fetch_timeout, filename=filename), "url"

    async def store(self, media: Media, source: str, album: dict, *, taken_at: str | None = None,
                    description: str | None = None) -> dict:
        """Idempotent: upload once per content hash, then (independently) ensure album membership."""
        sha256 = hashlib.sha256(media.data).hexdigest()
        sha1 = hashlib.sha1(media.data).hexdigest()
        uid = upload_id_for(sha256)
        prior = self.ledger.get(uid)
        when = taken_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        if prior and prior["status"] in ("created", "duplicate") and prior["asset_id"]:
            status, asset_id = "already_uploaded", prior["asset_id"]
        else:
            self.ledger.begin(uid, sha256, sha1, media.filename, media.mime, len(media.data), source)
            try:
                r = await self.immich.upload(media.data, media.filename, media.mime, device_asset_id=uid,
                                             created_at=when, sha1_hex=sha1)
            except ImmichError as e:
                self.ledger.finish(uid, "failed", error=e.message)
                raise
            status, asset_id = r["status"], r["id"]          # "created" | "duplicate"
            self.ledger.finish(uid, status, asset_id)
            audit("upload_asset", upload_id=uid, asset_id=asset_id, status=status, source=source,
                  size=len(media.data), mime=media.mime)
        album_status, album_error = "pending", None
        try:
            res = await self.immich.add_to_album(album["id"], [asset_id])
            r0 = res[0] if res else {}
            album_status = "added" if r0.get("success") else ("already_in_album" if r0.get("error") == "duplicate" else "failed")
            album_error = None if album_status != "failed" else r0.get("error")
        except ImmichError as e:
            album_status, album_error = "failed", e.message
        self.ledger.album(uid, album["id"], album_status, album_error)
        if album_status == "added":
            audit("add_assets_to_album", album_id=album["id"], asset_ids=[asset_id], via=uid)
        if description and status == "created":
            try:
                await self.immich.update_assets([asset_id], {"description": description})
            except ImmichError:
                pass
        self.policy.invalidate()
        return {"upload_id": uid, "status": status, "asset_id": asset_id, "sha256": sha256,
                "filename": media.filename, "mime_type": media.mime, "bytes": len(media.data),
                "album": {"id": album["id"], "name": album["albumName"], "status": album_status, "error": album_error}}

    @requires_write
    async def upload_asset(self, *, album_id, album_name, data_base64, url, file, filename, mime_type,
                           taken_at, description) -> dict:
        album = await self._resolve_album(album_id, album_name, create=True)
        media, source = await self.get_media(data_base64=data_base64, url=url, file=file, filename=filename,
                                             mime_type=mime_type)
        return await self.store(media, source, album, taken_at=taken_at, description=description)

    @requires_write
    async def get_upload_status(self, upload_id: str | None, sha256: str | None) -> dict:
        if not upload_id and not sha256:
            raise ToolFailure("bad_request", "give upload_id or sha256")
        uid = upload_id or upload_id_for(sha256.lower())
        row = self.ledger.get(uid)
        if not row:
            raise ToolFailure("not_found", f"no upload {uid} recorded")
        return {"upload_id": uid, "status": row["status"], "asset_id": row["asset_id"], "sha256": row["sha256"],
                "filename": row["filename"], "mime_type": row["mime"], "bytes": row["size"], "error": row["error"],
                "albums": row["albums"]}
