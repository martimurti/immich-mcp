"""Synthetic regressions for a no-mutation connector and album visibility."""
import inspect
import pytest
from immich_mcp.config import Config
from immich_mcp.server import build
from immich_mcp.service import ToolFailure
from immich_mcp.__main__ import make_service
from .test_exclude import search
from .test_service import run

READ_TOOLS = {'get_server_info', 'search_assets', 'get_asset', 'get_asset_image',
              'list_albums', 'get_album', 'list_people', 'list_tags'}
BLOCKED = ['upload_asset', 'upload_assets', 'begin_upload', 'upload_chunk', 'finish_upload',
           'get_upload_status', 'create_album', 'update_album', 'add_assets_to_album',
           'remove_assets_from_album', 'set_caption', 'update_asset_metadata', 'name_person',
           'set_archived', 'tag_assets', 'untag_assets', 'create_share_link', 'revoke_share_link',
           'delete_assets', 'get_duplicates', 'file_event_pictures']


def test_readonly_env(monkeypatch):
    monkeypatch.setenv('READ_ONLY', 'true')
    assert Config.from_env().read_only is True


def test_readonly_needs_no_upload_ledger(cfg, tmp_path):
    cfg.read_only = True
    cfg.state_dir = str(tmp_path / 'unused')
    svc = make_service(cfg)
    assert svc.ledger is None
    assert not (tmp_path / 'unused').exists()


async def test_readonly_tool_discovery(svc):
    svc.cfg.read_only = True
    tools = await build(svc).list_tools()
    assert {t.name for t in tools} == READ_TOOLS


@pytest.mark.parametrize('name', BLOCKED)
async def test_readonly_service_rejects_before_any_side_effect(svc, fake, name):
    svc.cfg.read_only = True
    method = getattr(svc, name)
    params = inspect.signature(method).parameters
    kwargs = {k: None for k, p in params.items() if p.default is inspect.Parameter.empty}
    before = len(fake.calls)
    with pytest.raises(ToolFailure) as err:
        await method(**kwargs)
    assert err.value.kind == 'permission'
    assert len(fake.calls) == before
    assert svc.ledger._db.execute('SELECT COUNT(*) FROM chunk_sessions').fetchone()[0] == 0
    assert svc.ledger._db.execute('SELECT COUNT(*) FROM uploads').fetchone()[0] == 0


async def test_asset_refresh_does_not_reuse_stale_allowed_album(svc, fake, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr('immich_mcp.policy.time.monotonic', lambda: now[0])
    assert fake.visible_asset in await svc.policy.visible_asset_ids()
    now[0] += 295
    await svc.policy.visible_albums()  # refresh near asset-cache expiry
    fake.albums[fake.memes]['albumName'] = 'Private - Renamed'
    now[0] += 6
    assert fake.visible_asset not in await svc.policy.visible_asset_ids()


async def test_album_stats_and_pages_exclude_hidden_members(svc, fake):
    denied = fake.add_album('Family - Denied')
    svc.cfg.excluded_album_prefixes = ('Family - Denied',)
    for i in range(3):
        a = fake.add_asset(fake.memes, f'hidden-{i}.png')
        fake.members[denied].add(a)
    fake.albums[fake.memes].update(startDate='1900-01-01', endDate='2100-01-01')
    listing = await run(svc, svc.list_albums(None, 1, 50))
    summary = listing['albums'][0]
    assert summary['asset_count'] == 1
    assert summary['start_date'] is None and summary['end_date'] is None
    page = await run(svc, svc.get_album(fake.memes, 1, 1))
    assert [a['id'] for a in page['assets']] == [fake.visible_asset]
    assert page['next_page'] is None
    assert page['album']['asset_count'] == 1


@pytest.mark.parametrize('query', [None, 'photo'])
async def test_search_budget_spent_on_allowed_union(svc, fake, query):
    for i in range(650):
        fake.add_asset(fake.private, f'private-{i}.png')
    other = fake.add_album('Family - Other')
    target = fake.add_asset(other, 'wanted.png')
    result = await run(svc, search(svc, query=query))
    assert target in {a['id'] for a in result['assets']}
    assert not result['truncated_scan']


async def test_private_tag_candidate_count_is_not_exposed(svc, fake):
    fake.add_tag('secret-only', fake.hidden_asset)
    r = await run(svc, svc.list_tags('secret', 1, 50))
    assert r['tags'] == []
    assert r['scanned_candidates'] == 0


@pytest.mark.parametrize('bad', ['treu', '', 'enabled'])
def test_invalid_readonly_flag_fails_closed(monkeypatch, bad):
    monkeypatch.setenv('READ_ONLY', bad)
    with pytest.raises(ValueError, match='READ_ONLY'):
        Config.from_env()


@pytest.mark.parametrize('query', [None, 'photo'])
async def test_excluded_assets_do_not_consume_search_budget(svc, fake, query):
    denied = fake.add_album('Family - Denied')
    svc.cfg.excluded_album_prefixes = ('Family - Denied',)
    for i in range(600):
        a = fake.add_asset(fake.memes, f'private-{i}.png')
        fake.members[denied].add(a)
    target = fake.add_asset(fake.memes, 'wanted.png')
    r = await run(svc, search(svc, query=query))
    assert {a['id'] for a in r['assets']} == {fake.visible_asset, target}
    assert not r['truncated_scan']


async def test_search_truncation_and_page_boundaries(svc, fake):
    svc.cfg.search_scan_limit = 3
    for i in range(4):
        fake.add_asset(fake.memes, f'a-{i}.png')
    first = await run(svc, search(svc, page=1, page_size=2))
    second = await run(svc, search(svc, page=2, page_size=2))
    assert first['next_page'] == 2 and second['next_page'] is None
    assert first['truncated_scan'] and second['truncated_scan']
    assert len(first['assets']) == 2 and len(second['assets']) == 1
    assert not ({x['id'] for x in first['assets']} & {x['id'] for x in second['assets']})


async def test_empty_allowlist_search_never_queries_whole_account(svc, fake):
    svc.cfg.allowed_album_prefixes = ('No Such Album',)
    r = await run(svc, search(svc))
    assert r['assets'] == [] and not r['truncated_scan']
    assert not any(path in ('/search/metadata', '/search/smart') for _, path in fake.calls)


async def test_listing_refresh_does_not_return_revoked_album(svc, fake, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr('immich_mcp.policy.time.monotonic', lambda: now[0])
    await svc.policy.visible_asset_ids()
    now[0] += 295
    await svc.policy.visible_albums()
    fake.albums[fake.memes]['albumName'] = 'Private - Renamed'
    now[0] += 6
    r = await run(svc, svc.list_albums(None, 1, 50))
    assert r['albums'] == []


async def test_readonly_album_housekeeping_requires_explicit_ack(svc, fake):
    svc.cfg.read_only = True
    svc.cfg.allow_album_read_housekeeping = False
    with pytest.raises(ToolFailure) as err:
        await run(svc, svc.list_albums(None, 1, 50))
    assert err.value.kind == 'permission'
    assert fake.calls == []


async def test_invalid_album_id_rejected_before_upstream(svc, fake):
    with pytest.raises(ToolFailure):
        await run(svc, svc.get_album('not-an-id', 1, 10))
    assert fake.calls == []


async def test_unfiled_requires_positive_search_not_empty_album_listing(svc, fake):
    svc.cfg.include_assets_without_album = True
    # Simulate partner access: the asset's private album is not visible in album listing.
    orig = svc.immich.albums
    async def albums(asset_id=None):
        return [] if asset_id == fake.hidden_asset else await orig(asset_id)
    svc.immich.albums = albums
    assert not await svc.policy.is_visible(fake.hidden_asset)


async def test_structured_search_excludes_trash_before_window(svc, fake):
    svc.cfg.search_scan_limit = 2
    for _ in range(5):
        aid = fake.add_asset(fake.memes)
        fake.trashed.add(aid)
    target = fake.add_asset(fake.memes, 'target.png')
    # Native structured search includes trash unless an explicit filter excludes it.
    fake.structured_includes_trash = True
    r = await run(svc, search(svc))
    assert {a['id'] for a in r['assets']} == {fake.visible_asset, target}


async def test_smart_window_truncation_without_upstream_paging(svc, fake):
    svc.cfg.search_scan_limit = 2
    for _ in range(5): fake.add_asset(fake.memes)
    fake.smart_no_paging = True
    r = await run(svc, search(svc, query='photo'))
    assert len(r['assets']) == 2 and r['truncated_scan']


async def test_legacy_write_mode_retains_filename_filter(svc, fake):
    async def version(): return '3.1.0'
    svc.immich.version = version
    target = fake.add_asset(fake.memes, 'wanted.png')
    fake.ignore_structured = True
    r = await run(svc, search(svc, filename='wanted'))
    assert [a['id'] for a in r['assets']] == [target]


async def test_smart_filename_substring_is_literal(svc, fake):
    fake.add_asset(fake.memes, 'IMGx001.png')
    target = fake.add_asset(fake.memes, 'IMG_001.png')
    r = await run(svc, search(svc, query='photo', filename='IMG_'))
    assert [a['id'] for a in r['assets']] == [target]


async def test_album_count_tracks_same_live_members_as_page(svc, fake):
    other = fake.add_album('Family - Empty')
    await svc.policy.visible_asset_ids()
    fake.members[other].add(fake.visible_asset)
    r = await run(svc, svc.get_album(other, 1, 10))
    assert r['album']['asset_count'] == len(r['assets']) == 1
    fake.members[other].clear()
    r = await run(svc, svc.get_album(other, 1, 10))
    assert r['album']['asset_count'] == len(r['assets']) == 0


def test_readonly_startup_refuses_housekeeping_without_ack(cfg, tmp_path):
    cfg.read_only = True
    cfg.allow_album_read_housekeeping = False
    cfg.state_dir = str(tmp_path / 'unused')
    assert any('HOUSEKEEPING' in p for p in cfg.problems())
    with pytest.raises(ValueError, match='HOUSEKEEPING'):
        make_service(cfg)
    assert not (tmp_path / 'unused').exists()


async def test_readonly_refuses_legacy_search(svc, fake):
    svc.cfg.read_only = True
    async def version(): return '3.1.0'
    svc.immich.version = version
    with pytest.raises(ToolFailure, match='3.2'):
        await run(svc, search(svc))
    assert fake.calls == []


async def test_full_api_cap_reports_possible_truncation(svc, fake):
    svc.cfg.search_scan_limit = 1000
    for _ in range(999): fake.add_asset(fake.memes)
    fake.smart_no_paging = True
    r = await run(svc, search(svc, query='photo'))
    assert r['truncated_scan'] is True


async def test_deep_empty_album_page_preserves_count(svc, fake):
    r = await run(svc, svc.get_album(fake.memes, 1000000, 100))
    assert r['assets'] == [] and r['next_page'] is None
    assert r['album']['asset_count'] == 1


async def test_album_without_exif_is_counted_and_visible(svc, fake):
    target = fake.add_asset(fake.memes, 'awaiting-metadata.png')
    fake.assets[target]['exifInfo'] = None
    fake.legacy_exif_inner_join = True
    r = await run(svc, svc.get_album(fake.memes, 1, 50))
    assert {a['id'] for a in r['assets']} == {fake.visible_asset, target}
    assert r['album']['asset_count'] == 2


@pytest.mark.parametrize('bad', ['', 'not-an-id', 'a'*32, '00000000-0000-1000-8000-000000000001'])
async def test_search_rejects_bad_album_before_any_request(svc, fake, bad):
    with pytest.raises(ToolFailure):
        await run(svc, search(svc, album_id=bad))
    assert fake.calls == []


@pytest.mark.parametrize('bad', ['a'*32, '00000000-0000-1000-8000-000000000001'])
async def test_direct_asset_requires_canonical_uuid4_before_any_request(svc, fake, bad):
    with pytest.raises(ToolFailure):
        await run(svc, svc.get_asset(bad))
    assert fake.calls == []


@pytest.mark.parametrize('punctuation', ['＿', '％', '﹪', '＼', '﹨', '∖'])
async def test_unaccent_punctuation_cannot_become_wildcard(svc, fake, punctuation):
    fake.add_asset(fake.memes, 'IMGX001.png')
    target = fake.add_asset(fake.memes, 'IMG'+punctuation+'001.png')
    r = await run(svc, search(svc, query='photo', filename='IMG'+punctuation))
    assert [a['id'] for a in r['assets']] == [target]


async def test_album_cursor_scan_keeps_metadata_less_members_across_pages(svc, fake):
    for i in range(1005):
        aid = fake.add_asset(fake.memes, f'{i}.png')
        fake.assets[aid]['exifInfo'] = None
    fake.legacy_exif_inner_join = True
    await svc.policy.visible_asset_ids()
    r = await run(svc, svc.get_album(fake.memes, 11, 100))
    assert r['album']['asset_count'] == 1006
    assert len(r['assets']) == 6 and r['next_page'] is None


async def test_structured_album_pages_remain_oldest_first(svc, fake):
    oldest = fake.add_asset(fake.memes, 'oldest.png')
    fake.assets[oldest]['fileCreatedAt'] = '2000-01-01T00:00:00Z'
    newest = fake.add_asset(fake.memes, 'newest.png')
    fake.assets[newest]['fileCreatedAt'] = '2030-01-01T00:00:00Z'
    first = await run(svc, svc.get_album(fake.memes, 1, 1))
    last = await run(svc, svc.get_album(fake.memes, 3, 1))
    assert first['assets'][0]['id'] == oldest
    assert last['assets'][0]['id'] == newest
