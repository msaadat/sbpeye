"""The MCP server (`docs/MCP_SERVER_PLAN.md`): auth boundary, read-only contract, budgets,
the per-session ledger, the values gate, stored-analysis reads, files, and the event loop.

Two harnesses. HTTP-level tests drive `/mcp` with raw JSON-RPC through the app's own
`TestClient`, so the middleware, the bearer token and the audit row are all real.
Tool-level tests call the MCP server in process (`mcp.Client(server)`), which exercises the
same tool functions and SDK dispatch without HTTP.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime

import anyio
import pytest
from mcp import Client

from sbpeye import api_tokens, corpus_tools, mcp_server
from sbpeye import chat_retrieval as retrieval_module
from sbpeye import search as search_module
from sbpeye import database as database_module
from sbpeye.corpus_tools import (
    MCP_MAX_CHARS,
    MCP_MIN_CHARS,
    CorpusSession,
    fit_to_budget,
    normalize_citations,
)
from sbpeye.models import (
    ApiToken,
    Attachment,
    Base,
    Circular,
    CircularConsolidation,
    CircularEntity,
    CircularRelationship,
    McpToolCall,
    RegDocument,
    RegDocumentLink,
    RegDocumentVersion,
    User,
)
from conftest import TEST_ADMIN_ID

PROTOCOL = "2025-06-18"
LONG_LETTER = " ".join(
    f"Paragraph {n}. Banks shall maintain a minimum paid-up capital of Rs {n} billion "
    "free of losses, and report compliance quarterly to the Banking Policy department."
    for n in range(1, 200)
)


# --------------------------------------------------------------------------- fixtures


class _FakeEmbeddings:
    def embed_queries(self, texts):
        return [[0.1] for _ in texts]

    def embed_documents(self, texts):
        return [[0.1] for _ in texts]


def _seed(db) -> None:
    base = Circular(
        id="c-base", reference="BPRD Circular No. 01 of 2020", title="Minimum Capital Requirements",
        department="BPRD", date=datetime(2020, 1, 1), url="https://www.sbp.org.pk/bprd/2020/C1.htm",
        content_text=LONG_LETTER, summary="Sets minimum capital.", summary_generated_at=datetime(2026, 1, 1),
        tags=json.dumps(["Capital Adequacy"]), tags_generated_at=datetime(2026, 1, 1),
        status="amended",
    )
    amender = Circular(
        id="c-amender", reference="BPRD Circular No. 02 of 2022", title="Revision of Minimum Capital Requirements",
        department="BPRD", date=datetime(2022, 1, 1), url="https://www.sbp.org.pk/bprd/2022/C2.pdf",
        content_text="The minimum paid-up capital is raised to Rs 10 billion.", status="active",
    )
    old = Circular(
        id="c-old", reference="BSD Circular No. 03 of 2010", title="Old Capital Rules",
        department="BSD", date=datetime(2010, 1, 1), url="https://www.sbp.org.pk/bsd/2010/C3.htm",
        content_text="Old capital rules.", status="superseded",
    )
    db.add_all([base, amender, old])
    db.add_all([
        CircularRelationship(source_id="c-amender", target_id="c-base", type="amends", confidence=0.9),
        CircularRelationship(source_id="c-base", target_id="c-old", type="supersedes", confidence=0.95),
        CircularRelationship(source_id="c-base", target_id=None, target_reference="FE Circular No. 9 of 1999", type="clarifies"),
    ])
    db.add(Attachment(
        id="a-annex", circular_id="c-amender", filename="Annexure-A.pdf",
        original_url="https://www.sbp.org.pk/bprd/2022/Annexure-A.pdf", file_type="pdf",
        content_text="Annexure text.", extraction_status="extracted",
    ))
    db.add(CircularConsolidation(
        chain_id="c-base", member_ids=json.dumps(["c-base"]), as_of_circular_id="c-base",
        requirements=json.dumps([{"text": "Maintain Rs 1 billion", "source": "[[circular:c-base|BPRD Circular No. 01 of 2020]]"}]),
        stale=0, generated_at=datetime(2026, 1, 1), model="test",
    ))
    law = RegDocument(
        id="law-1", title="Banking Companies Ordinance, 1962", normalized_title="banking companies ordinance, 1962",
        doc_type="law", first_seen_at=datetime(2026, 1, 1), last_seen_at=datetime(2026, 1, 1),
    )
    db.add(law)
    db.add(RegDocumentVersion(
        id="law-1-v1", document_id="law-1", content_hash="abc123", file_type="pdf",
        file_url="https://www.sbp.org.pk/laws/bco.pdf", is_current=1, extraction_status="extracted",
        content_text="Section 13. Requirement as to minimum paid-up capital.",
        summary="The principal banking statute.", summary_generated_at=datetime(2026, 1, 1),
        first_seen_at=datetime(2026, 1, 1), last_seen_at=datetime(2026, 1, 1),
    ))
    db.add(RegDocumentLink(circular_id="c-base", document_id="law-1", link_type="references", detected_via="url_scan"))
    db.commit()


@pytest.fixture
def mcp_env(client, monkeypatch):
    test_client, db_factory = client
    monkeypatch.setattr(mcp_server, "SessionLocal", db_factory)
    monkeypatch.setattr(mcp_server, "DebugSessionLocal", db_factory)
    monkeypatch.setattr(database_module, "AppSessionLocal", db_factory)
    monkeypatch.setattr(database_module, "DebugSessionLocal", db_factory)
    # The semantic arm would load the real embedding model (minutes, and a download).
    monkeypatch.setattr(search_module, "embedding_backend", _FakeEmbeddings())
    monkeypatch.setattr(retrieval_module, "embedding_backend", _FakeEmbeddings())
    monkeypatch.setattr(mcp_server, "sessions", corpus_tools.SessionRegistry())
    monkeypatch.setattr(mcp_server, "limiter", mcp_server.RateLimiter())
    db = db_factory()
    _seed(db)
    admin = db.get(User, TEST_ADMIN_ID)
    _row, secret = api_tokens.create_token(db, admin, "test-agent")
    db.close()
    return test_client, db_factory, secret


def _rpc(test_client, secret, method, params=None, *, session_id=None, rpc_id=1):
    headers = {
        "Authorization": f"Bearer {secret}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    body = {"jsonrpc": "2.0", "method": method}
    if rpc_id is not None:
        body["id"] = rpc_id
    if params is not None:
        body["params"] = params
    return test_client.post("/mcp", headers=headers, json=body)


def _open_session(test_client, secret) -> str:
    response = _rpc(test_client, secret, "initialize", {
        "protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    })
    assert response.status_code == 200, response.text
    session_id = response.headers["mcp-session-id"]
    _rpc(test_client, secret, "notifications/initialized", session_id=session_id, rpc_id=None)
    return session_id


def _call(test_client, secret, session_id, name, arguments, rpc_id=2) -> dict:
    response = _rpc(test_client, secret, "tools/call", {"name": name, "arguments": arguments},
                    session_id=session_id, rpc_id=rpc_id)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _in_process(fn):
    async def run():
        async with Client(mcp_server.server) as session:
            return await fn(session)
    return anyio.run(run)


def _structured(result) -> dict:
    assert not result.is_error, result.content[0].text
    return result.structured_content


# --------------------------------------------------------------------------- auth


def test_mcp_refuses_requests_without_a_token_even_with_a_session_cookie(mcp_env):
    test_client, _factory, _secret = mcp_env
    # The `client` fixture is signed in by cookie; MCP must still demand a token.
    response = test_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


def test_unknown_and_revoked_tokens_are_refused(mcp_env):
    test_client, factory, secret = mcp_env
    assert _rpc(test_client, "sbpe_not-a-token", "tools/list").status_code == 401

    db = factory()
    row = db.query(ApiToken).one()
    api_tokens.revoke_token(db, row.id)
    db.close()
    assert _rpc(test_client, secret, "tools/list").status_code == 401


def test_a_token_reaches_only_mcp_and_file_routes(mcp_env):
    test_client, _factory, secret = mcp_env
    test_client.cookies.clear()
    headers = {"Authorization": f"Bearer {secret}"}
    for path in ("/api/settings", "/api/admin/users", "/api/circulars/search?q=capital", "/api/admin/tokens"):
        assert test_client.get(path, headers=headers).status_code == 403, path
    # File routes accept the token: a missing document is a 404 from the route, not a refusal.
    assert test_client.get("/api/documents/nope/content", headers=headers).status_code == 404
    assert test_client.get("/api/laws/nope/file", headers=headers).status_code == 404


def test_bearer_paths_are_anchored():
    assert api_tokens.bearer_path_allowed("/mcp")
    assert api_tokens.bearer_path_allowed("/api/laws/x/file")
    assert not api_tokens.bearer_path_allowed("/api/laws/x/file/extra")
    assert not api_tokens.bearer_path_allowed("/mcpx")
    assert not api_tokens.bearer_path_allowed("/api/settings")


def test_tokens_are_stored_hashed_and_shown_once(mcp_env):
    _client, factory, secret = mcp_env
    db = factory()
    row = db.query(ApiToken).one()
    assert row.token_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert secret not in json.dumps(api_tokens.token_payload(row))
    db.close()


def test_admin_can_issue_list_and_revoke_tokens(mcp_env):
    test_client, _factory, _secret = mcp_env
    created = test_client.post("/api/admin/tokens", json={"name": "second"}).json()
    assert created["secret"].startswith(api_tokens.TOKEN_PREFIX)
    listed = test_client.get("/api/admin/tokens").json()["items"]
    assert {item["name"] for item in listed} == {"test-agent", "second"}
    assert all("secret" not in item for item in listed)
    revoked = test_client.post(f"/api/admin/tokens/{created['id']}/revoke").json()
    assert revoked["revoked_at"]
    assert _rpc(test_client, created["secret"], "tools/list").status_code == 401


# --------------------------------------------------------------------------- over HTTP


def test_a_tool_call_over_http_is_audited_against_its_token(mcp_env):
    test_client, factory, secret = mcp_env
    session_id = _open_session(test_client, secret)
    tools = _rpc(test_client, secret, "tools/list", session_id=session_id, rpc_id=2).json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"search_corpus", "open_document", "list_documents", "get_analysis",
            "get_relationships", "get_consolidation", "list_facets", "get_file"} <= names
    assert all(tool["annotations"]["readOnlyHint"] for tool in tools)

    result = _call(test_client, secret, session_id, "list_facets", {"kind": "departments"}, rpc_id=3)
    assert not result.get("isError")
    assert {"value": "BPRD", "count": 2} in result["structuredContent"]["values"]

    db = factory()
    token = db.query(ApiToken).one()
    audit = db.query(McpToolCall).filter(McpToolCall.tool == "list_facets").one()
    assert audit.token_id == token.id
    assert audit.user_id == TEST_ADMIN_ID
    assert audit.session_id == session_id
    assert audit.error is None
    calls = test_client.get("/api/admin/mcp/calls").json()["items"]
    assert calls[0]["tool"] == "list_facets"
    db.close()


def test_the_ledger_belongs_to_the_mcp_session(mcp_env):
    test_client, _factory, secret = mcp_env
    first = _open_session(test_client, secret)
    args = {"document": "c-base", "max_chars": 60_000}
    whole = json.dumps(_call(test_client, secret, first, "open_document", args, rpc_id=3)["structuredContent"])
    assert "Paragraph 150" in whole
    repeat = json.dumps(_call(test_client, secret, first, "open_document", args, rpc_id=4)["structuredContent"])
    assert "Paragraph 150" not in repeat
    assert "already provided" in repeat.lower()

    fresh = json.dumps(_call(test_client, secret, first, "open_document", {**args, "fresh": True}, rpc_id=5)["structuredContent"])
    assert "Paragraph 150" in fresh

    # Another session has its own ledger.
    second = _open_session(test_client, secret)
    other = json.dumps(_call(test_client, secret, second, "open_document", args, rpc_id=6)["structuredContent"])
    assert "Paragraph 150" in other


# --------------------------------------------------------------------------- in process


# Written by the app's own background ecodata refresh, which the `client` fixture's
# lifespan starts; no MCP tool reaches either.
_BACKGROUND_TABLES = {"ecodata_entries", "ecodata_series", "ecodata_cache", "sync_status"}


def _snapshot(factory) -> dict:
    db = factory()
    try:
        counts = {}
        for table in Base.metadata.sorted_tables:
            if table.name in _BACKGROUND_TABLES:
                continue
            rows = db.execute(table.select()).fetchall()
            counts[table.name] = hashlib.sha256(repr(sorted(map(repr, rows))).encode()).hexdigest()
        return counts
    finally:
        db.close()


def test_every_tool_leaves_the_corpus_unchanged(mcp_env, monkeypatch):
    _client, factory, _secret = mcp_env
    monkeypatch.setattr(corpus_tools, "values_tool_available", lambda db: True)
    before = _snapshot(factory)

    async def run_all(session):
        await session.call_tool("search_corpus", {"query": "minimum capital"})
        await session.call_tool("open_document", {"document": "c-base", "query": "capital"})
        await session.call_tool("open_document", {"document": "Banking Companies Ordinance, 1962", "section": "13"})
        await session.call_tool("list_documents", {"department": "BPRD"})
        await session.call_tool("query_regulatory_values", {"metric": "capital"})
        await session.call_tool("get_analysis", {"document": "c-base"})
        await session.call_tool("get_analysis", {"document": "law-1"})
        await session.call_tool("get_relationships", {"document": "c-base"})
        await session.call_tool("get_relationships", {"document": "law-1"})
        await session.call_tool("get_consolidation", {"circular": "c-amender"})
        for kind in corpus_tools.FACET_KINDS:
            await session.call_tool("list_facets", {"kind": kind})
        await session.call_tool("get_file", {"document": "c-base"})
        await session.call_tool("get_file", {"document": "c-amender", "attachment": "Annexure-A.pdf"})
        await session.call_tool("get_file", {"document": "law-1"})

    _in_process(run_all)
    assert _snapshot(factory) == before


@pytest.mark.parametrize("max_chars", [MCP_MIN_CHARS, 5_000, 20_000])
def test_responses_fit_max_chars_and_say_what_was_clipped(mcp_env, max_chars):
    async def run(session):
        return await session.call_tool("open_document", {"document": "c-base", "max_chars": max_chars, "fresh": True})

    payload = _structured(_in_process(run))
    assert len(json.dumps(payload, ensure_ascii=False)) <= max_chars
    assert payload["max_chars_used"] == max_chars
    # Under the reader's own budget it shortens the letter itself; below that the
    # envelope is clipped and says so.
    if max_chars <= 5_000:
        assert payload["truncated"] is True
        assert payload["clipped"]
    assert "Paragraph 150" not in json.dumps(payload)


def test_max_chars_is_clamped():
    assert corpus_tools.clamp_max_chars(10) == MCP_MIN_CHARS
    assert corpus_tools.clamp_max_chars(10**9) == MCP_MAX_CHARS
    assert corpus_tools.clamp_max_chars(None) == corpus_tools.MCP_DEFAULT_CHARS


def test_fit_to_budget_drops_list_items_once_strings_are_short():
    payload = {"results": [{"title": f"t{n}"} for n in range(2_000)]}
    fitted = fit_to_budget(payload, 2_000)
    assert len(json.dumps(fitted)) <= 2_000
    assert any("items dropped" in item for item in fitted["clipped"])


def test_citations_become_ids_an_agent_can_pass_back():
    payload = normalize_citations({
        "citation": "[[circular:c-base|BPRD Circular No. 01 of 2020]]",
        "note": "Read [[law:law-1|Banking Companies Ordinance, 1962]] first.",
    })
    assert payload["citation"] == {"kind": "circular", "id": "c-base", "label": "BPRD Circular No. 01 of 2020"}
    assert payload["note"] == "Read Banking Companies Ordinance, 1962 (law law-1) first."


def test_documents_resolve_by_id_reference_and_title(mcp_env):
    _client, factory, _secret = mcp_env
    db = factory()
    assert corpus_tools.resolve_document(db, "c-base")[1].id == "c-base"
    assert corpus_tools.resolve_document(db, "[[circular:c-base|x]]")[1].id == "c-base"
    assert corpus_tools.resolve_document(db, "BPRD Circular No. 02 of 2022")[1].id == "c-amender"
    kind, law, _note = corpus_tools.resolve_document(db, "Banking Companies Ordinance, 1962")
    assert (kind, law.id) == ("law", "law-1")
    assert corpus_tools.resolve_document(db, "a-annex")[0] == "attachment"
    db.close()


def test_the_values_tool_is_listed_only_with_coverage(mcp_env, monkeypatch):
    async def names(session):
        return {tool.name for tool in (await session.list_tools()).tools}

    monkeypatch.setattr(corpus_tools, "values_tool_available", lambda db: False)
    assert "query_regulatory_values" not in _in_process(names)

    async def call(session):
        return await session.call_tool("query_regulatory_values", {"metric": "CAR"})

    refused = _in_process(call)
    assert refused.is_error
    assert "too little of the corpus" in refused.content[0].text

    monkeypatch.setattr(corpus_tools, "values_tool_available", lambda db: True)
    assert "query_regulatory_values" in _in_process(names)


def test_analysis_reports_what_was_never_generated(mcp_env):
    async def run(session):
        return await session.call_tool("get_analysis", {"document": "c-base"})

    analysis = _structured(_in_process(run))["analysis"]
    assert analysis["summary"] == {"status": "available", "generated_at": "2026-01-01T00:00:00", "value": "Sets minimum capital."}
    assert analysis["tags"]["value"] == ["Capital Adequacy"]
    assert analysis["checklist"] == {"status": "not_generated"}
    assert analysis["entities"] == {"status": "not_generated"}


def test_law_analysis_is_of_the_edition_in_force(mcp_env):
    async def run(session):
        return await session.call_tool("get_analysis", {"document": "law-1", "parts": ["summary"]})

    payload = _structured(_in_process(run))
    assert payload["analysis"]["edition"]["version_id"] == "law-1-v1"
    assert payload["analysis"]["summary"]["value"] == "The principal banking statute."
    assert set(payload["analysis"]) == {"edition", "summary"}


def test_every_row_carries_currency(mcp_env):
    async def run(session):
        return await session.call_tool("get_relationships", {"document": "c-base"})

    payload = _structured(_in_process(run))
    # c-base was amended by c-amender: the row says so.
    assert payload["document"]["amended_by"][0]["citation"]["id"] == "c-amender"
    outgoing = {(edge["type"], edge["resolved"]) for edge in payload["outgoing"]}
    assert ("supersedes", True) in outgoing
    # An unresolved target keeps its raw text rather than vanishing.
    unresolved = [edge for edge in payload["outgoing"] if not edge["resolved"]]
    assert unresolved[0]["target_reference"] == "FE Circular No. 9 of 1999"
    superseded = next(edge for edge in payload["outgoing"] if edge["type"] == "supersedes")
    assert superseded["document"]["status"] == "superseded"
    assert payload["laws"][0]["document"]["id"] == "law-1"


def test_relationships_filter_by_direction_and_type(mcp_env):
    async def run(session):
        return await session.call_tool("get_relationships", {"document": "c-base", "direction": "in", "types": ["amends"]})

    payload = _structured(_in_process(run))
    assert "outgoing" not in payload
    assert [edge["document"]["id"] for edge in payload["incoming"]] == ["c-amender"]


def test_consolidation_reports_staleness_and_chain(mcp_env):
    async def run(session):
        return await session.call_tool("get_consolidation", {"circular": "c-amender"})

    payload = _structured(_in_process(run))
    assert [member["id"] for member in payload["chain"]] == ["c-base", "c-amender"]
    # Stored for a one-member chain that has since grown: stale, and said loudly.
    assert payload["status"] == "stale"
    assert "STALE" in payload["stale_warning"]
    assert payload["requirements"][0]["source"]["id"] == "c-base"


def test_get_file_links_attachments_and_returns_text_for_web_page_circulars(mcp_env):
    async def run(session):
        page = await session.call_tool("get_file", {"document": "c-base"})
        annex = await session.call_tool("get_file", {"document": "c-amender", "attachment": "Annexure-A.pdf"})
        law = await session.call_tool("get_file", {"document": "law-1"})
        return page, annex, law

    page, annex, law = _in_process(run)
    page_payload = _structured(page)
    assert page_payload["format"] == "html"
    assert "Paragraph 1." in page_payload["text"]
    assert [block.type for block in page.content] == ["text"]

    annex_payload = _structured(annex)
    assert annex_payload["download_url"].endswith("/api/documents/a-annex/content")
    assert annex.content[1].type == "resource_link"

    law_payload = _structured(law)
    assert law_payload["version"]["content_hash"] == "abc123"
    assert law_payload["download_url"].endswith("/api/laws/law-1/file?version_id=law-1-v1")


def test_get_file_inline_embeds_bytes_under_the_cap_and_refuses_over_it(mcp_env, monkeypatch):
    pdf = b"%PDF-1.4 tiny"
    monkeypatch.setattr(
        corpus_tools.FileTarget, "__init__",
        _wrap_loader(corpus_tools.FileTarget.__init__, lambda: (pdf, None)),
    )

    async def run(session):
        return await session.call_tool("get_file", {"document": "a-annex", "inline": True})

    embedded = _in_process(run)
    assert embedded.content[1].type == "resource"
    assert embedded.structured_content["size"] == len(pdf)

    monkeypatch.setattr(mcp_server, "MCP_INLINE_FILE_MAX_BYTES", 4)
    refused = _in_process(run)
    assert refused.content[1].type == "resource_link"
    assert "inline limit" in refused.structured_content["inline_refused"]


def _wrap_loader(original, loader):
    def init(self, metadata, route, load, text=None):
        original(self, metadata, route, loader if load is not None else None, text)
    return init


def test_unknown_documents_and_bad_arguments_are_tool_errors(mcp_env):
    async def run(session):
        bad_kind = await session.call_tool("list_facets", {"kind": "colours"})
        bad_direction = await session.call_tool("get_relationships", {"document": "c-base", "direction": "sideways"})
        law_chain = await session.call_tool("get_consolidation", {"circular": "law-1"})
        return bad_kind, bad_direction, law_chain

    for result in _in_process(run):
        assert result.is_error


def test_rate_limit_per_token():
    limiter = mcp_server.RateLimiter(per_minute=2, concurrent=5)
    assert limiter.acquire("t") is None
    assert limiter.acquire("t") is None
    assert "per minute" in limiter.acquire("t")
    assert limiter.acquire("other") is None

    busy = mcp_server.RateLimiter(per_minute=100, concurrent=1)
    assert busy.acquire("t") is None
    assert "in flight" in busy.acquire("t")
    busy.release("t")
    assert busy.acquire("t") is None


def test_a_slow_tool_does_not_block_the_event_loop(mcp_env, monkeypatch):
    def slow(db, kind):
        time.sleep(0.5)
        return {"kind": kind, "values": []}

    monkeypatch.setattr(corpus_tools, "list_facets", slow)

    async def run(session):
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await anyio.sleep(0.02)
                ticks += 1

        async with anyio.create_task_group() as group:
            group.start_soon(ticker)
            await session.call_tool("list_facets", {"kind": "tags"})
            group.cancel_scope.cancel()
        return ticks

    # Blocked, the ticker would not run at all while the tool sleeps.
    assert _in_process(run) >= 10


def test_session_registry_evicts_idle_and_excess_sessions():
    registry = corpus_tools.SessionRegistry(idle_seconds=1000, limit=2)
    first = registry.get("a")
    registry.get("b")
    registry.get("c")
    assert len(registry) == 2
    assert registry.get("a") is not first
    assert registry.get("a") is registry.get("a")


def test_corpus_session_needs_no_ai_provider(monkeypatch):
    # The MCP path must never build an AI client: no provider is configured here.
    import sbpeye.ai as ai_module

    monkeypatch.setattr(ai_module.AIClient, "__init__", lambda *a, **k: (_ for _ in ()).throw(AssertionError("AIClient built")))
    assert isinstance(CorpusSession(), ai_module.CorpusTools)
