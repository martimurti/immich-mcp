"""Read-only behavior across the actual authenticated MCP HTTP transport."""
import pytest
from .test_mcp_http import server, session_call, TOKEN
from .test_readonly_privacy import READ_TOOLS


@pytest.fixture
def cfg(cfg):
    cfg.read_only = True
    return cfg


async def test_readonly_http_discovery_and_unknown_write(server, fake, tmp_path):
    async def use(session):
        tools = await session.list_tools()
        before = len(fake.calls)
        rejected = await session.call_tool('upload_asset', {'url': 'https://example.com/image.jpg'})
        assert rejected.is_error
        assert len(fake.calls) == before
        info = await session.call_tool('get_server_info', {})
        return tools, info
    tools, info = await session_call(server, {'X-Immich-MCP-Token': TOKEN}, use)
    assert {t.name for t in tools.tools} == READ_TOOLS
    assert info.structured_content['read_only'] is True
    assert info.structured_content['upload_sources'] == []
    assert info.structured_content['delete_behavior'] == 'disabled'
    assert not (tmp_path / 'chunks').exists()
