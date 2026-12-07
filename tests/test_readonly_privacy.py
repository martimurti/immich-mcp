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
