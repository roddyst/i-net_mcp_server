"""Knowledge base tools: the two switches, and requests out / articles in."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inet_helpdesk_mcp.cli import build_parser, settings_from_args
from inet_helpdesk_mcp.config import Settings

from conftest import RecordingHelpDesk
from test_server import build, call, patched_client  # noqa: F401 - fixture

READ = {"search_knowledge_base", "get_knowledge_base_article"}
WRITE = {"create_knowledge_base_article", "update_knowledge_base_article"}
ARTICLES = "/api/knowledgebase/articles"


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, set()),
        ({"kb_read": True}, READ),
        ({"kb_write": True}, WRITE),
        ({"kb_read": True, "kb_write": True}, READ | WRITE),
        ({"kb_read": True, "kb_write": True, "read_only": True}, READ),
    ],
)
async def test_switches_select_the_tools(overrides: dict, expected: set[str]) -> None:
    server = build(**overrides)
    names = {tool.name for tool in await server.list_tools()}
    assert names & (READ | WRITE) == expected
    assert ("search_knowledge_base" in server.instructions) == bool(expected & READ)
    assert ("create_knowledge_base_article" in server.instructions) == bool(expected & WRITE)


def test_switches_from_env_and_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("INET_KB_READ", "INET_KB_WRITE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert (settings.kb_read, settings.kb_write) == (False, False)

    monkeypatch.setenv("INET_KB_READ", "true")
    monkeypatch.setenv("INET_KB_WRITE", "false")
    settings = Settings.from_env()
    assert (settings.kb_read, settings.kb_write) == (True, False)

    settings = settings_from_args(build_parser().parse_args(["--kb-write"]))
    assert (settings.kb_read, settings.kb_write) == (True, True)


async def test_search(patched_client: RecordingHelpDesk) -> None:  # noqa: F811
    patched_client.route(
        "GET",
        ARTICLES,
        {
            "previews": [
                {"articleId": 7, "problem": "<p>No&nbsp;paper</p>", "createdOn": 1601294709690}
            ],
            "hasMore": False,
        },
    )
    payload = await call(
        build(kb_read=True),
        "search_knowledge_base",
        {"query": "printer", "category_id": 3, "limit": 5},
    )
    assert payload["previews"][0]["problem"] == "No paper"
    assert payload["previews"][0]["createdOn_iso"] == "2020-09-28T12:05:09Z"
    assert dict(patched_client.last_request.url.params) == {
        "query": "printer",
        "categoryId": "3",
        "limit": "5",
    }


async def test_search_rejects_a_limit_the_api_would_cap() -> None:
    with pytest.raises(ToolError):
        await build(kb_read=True).call_tool("search_knowledge_base", {"limit": 101})


async def test_get_article_as_text_and_raw(patched_client: RecordingHelpDesk) -> None:  # noqa: F811
    patched_client.route("GET", f"{ARTICLES}/7", {"articleId": 7, "solution": "<b>Reboot</b>"})
    server = build(kb_read=True)
    arguments = {"article_id": "7"}
    assert (await call(server, "get_knowledge_base_article", arguments))["solution"] == "Reboot"
    arguments["raw"] = True
    payload = await call(server, "get_knowledge_base_article", arguments)
    assert payload["solution"] == "<b>Reboot</b>"


async def test_missing_endpoint_names_the_version(
    patched_client: RecordingHelpDesk,  # noqa: F811
) -> None:
    with pytest.raises(ToolError, match="26.10"):
        await build(kb_read=True).call_tool("search_knowledge_base", {})


async def test_article_id_cannot_leave_the_path(
    patched_client: RecordingHelpDesk,  # noqa: F811
) -> None:
    server = build(kb_read=True, kb_write=True)
    for name, extra in (
        ("get_knowledge_base_article", {}),
        ("update_knowledge_base_article", {"title": "x"}),
    ):
        with pytest.raises(ToolError, match="not a valid article id"):
            await server.call_tool(name, {"article_id": "../../ticket/1", **extra})
    assert patched_client.requests == []


async def test_create_escapes_plain_text_and_stays_in_review(
    patched_client: RecordingHelpDesk,  # noqa: F811
) -> None:
    patched_client.route("POST", ARTICLES, {"articleId": 8, "title": "T"}, 201)
    payload = await call(
        build(kb_write=True),
        "create_knowledge_base_article",
        {"title": "T", "solution": "ping <server>\nthen wait"},
    )
    assert payload["articleId"] == 8
    assert patched_client.last_json() == {
        "title": "T",
        "solution": "ping &lt;server&gt;<br>\nthen wait",
        "publishState": "INREVIEW",
    }


async def test_update_sends_only_the_given_values(
    patched_client: RecordingHelpDesk,  # noqa: F811
) -> None:
    patched_client.route("PATCH", f"{ARTICLES}/7", {"articleId": 7})
    await call(
        build(kb_write=True),
        "update_knowledge_base_article",
        {"article_id": "7", "solution": "<b>x</b>", "html_content": True, "pinned": False},
    )
    assert patched_client.last_json() == {"solution": "<b>x</b>", "pinned": False}


async def test_update_without_values_is_refused(
    patched_client: RecordingHelpDesk,  # noqa: F811
) -> None:
    with pytest.raises(ToolError, match="Nothing to change"):
        await build(kb_write=True).call_tool("update_knowledge_base_article", {"article_id": "7"})
    assert patched_client.requests == []


async def test_dry_run_sends_nothing(patched_client: RecordingHelpDesk) -> None:  # noqa: F811
    server = build(kb_write=True, dry_run=True)
    created = await call(server, "create_knowledge_base_article", {"title": "T"})
    updated = await call(
        server, "update_knowledge_base_article", {"article_id": "7", "title": "T"}
    )
    assert (created["method"], created["path"]) == ("POST", ARTICLES)
    assert (updated["method"], updated["path"]) == ("PATCH", f"{ARTICLES}/7")
    assert patched_client.requests == []
