import json
import re
from types import SimpleNamespace

import pytest

from sbpeye.ai import (
    _EMPTY_RESPONSE_RETRIES,
    GENERIC_CHAT_ERROR,
    AIClient,
    AIConfig,
    ProviderResponseError,
    classify_provider_state,
    friendly_chat_error,
)
from sbpeye.checklist import (
    AnalysisBlock,
    ReferenceUnit,
    automatic_na_reason,
    build_analysis_blocks,
    build_checklist_corpus,
    build_extraction_batches,
    compact_required_checklist,
    prepare_reference_chunks,
    segment_document,
)
from sbpeye.document_structure import expand_marker
from sbpeye.scraper.clean_html import clean_sbp_html, extract_sbp_text
from sbpeye.scraper.circulars import _clean_pdf_pages


def make_circular(content: str, attachments=None):
    return SimpleNamespace(
        id="circular-1",
        title="Reporting requirements",
        reference="BPRD Circular No. 1",
        department="BPRD",
        content_text=content,
        attachments=attachments or [],
    )


def test_html_extraction_preserves_blocks_and_inline_text():
    text = extract_sbp_text(b"""
        <html><body>
          <h1>Reporting Rules</h1>
          <p>1. Banks <strong>shall</strong> report monthly.</p>
          <p>2. Records must be retained.</p>
        </body></html>
    """)

    assert "Banks shall report" in text
    assert "Reporting Rules\n\n1. Banks" in text
    assert "monthly.\n\n2. Records" in text


def test_html_extraction_removes_known_sbp_navigation_footer():
    text = extract_sbp_text(b"""
        <html><body>
          <p>1. Banks shall report.</p>
          <div>Home About SBP Publications Economic Data Press Releases
          Circulars/Notifications Laws &amp; Regulations Best view Screen Resolution :
          1024 * 768 Copyright 2016. All Rights Reserved.</div>
        </body></html>
    """)

    assert text == "1. Banks shall report."


def test_clean_html_removes_back_to_circular_and_home_row():
    cleaned = clean_sbp_html(b"""
        <html><body>
          <table>
            <tr><td><p>1. Banks shall report monthly to the State Bank of Pakistan and retain supporting records for inspection by supervisors and internal audit teams.</p></td></tr>
            <tr><td><p>2. The submission must include transaction summaries, exception reports, account-level reconciliations, evidence of management review, and any remediation steps taken after control failures so the circular body remains substantially longer than the navigation footer.</p></td></tr>
            <tr>
              <td>
                <a href="../../circulars/index.asp"><strong>Back to Circular Page</strong></a>
                <strong>/</strong>
                <a href="../index.htm"><strong>Home Page</strong></a>
              </td>
            </tr>
          </table>
        </body></html>
    """)

    assert "Back to Circular Page" not in cleaned
    assert "Home Page" not in cleaned
    assert "Banks shall report monthly" in cleaned


def test_pdf_page_cleaning_removes_repeated_furniture_and_dehyphenates():
    pages = _clean_pdf_pages([
        "Rules Manual\n1. Banks shall meet require-\nments.\n1",
        "Rules Manual\n2. Banks must report.\n2",
        "Rules Manual\n3. Banks may file online.\n3",
    ])

    assert pages[0] == "1. Banks shall meet requirements."
    assert all("Rules Manual" not in page for page in pages)


def test_parsing_preserves_heading_reference_and_source_text():
    document = {
        "doc_id": "attachment-1",
        "doc_type": "attachment",
        "doc_label": "rules.pdf",
        "file_type": "html",
        "text": (
            "# CAPITAL REQUIREMENTS\n\n"
            "1. Banks shall maintain capital.\n"
            "2. Banks may use eligible instruments."
        ),
    }

    units = segment_document(document)

    assert [unit.ref for unit in units] == [
        "Section CAPITAL REQUIREMENTS > Para 1",
        "Section CAPITAL REQUIREMENTS > Para 2",
    ]
    assert all(unit.page_start is None for unit in units)
    assert units[0].heading_path == ["CAPITAL REQUIREMENTS"]
    assert units[0].source_text == "1. Banks shall maintain capital."
    # Bypassing the cache on purpose: served from it this would assert nothing beyond
    # "the same file was read twice", where the claim is that the parser segments the same
    # bytes into the same unit ids.
    assert units[0].unit_id == segment_document(document, use_cache=False)[0].unit_id

    chunks = prepare_reference_chunks(document)
    assert chunks[0]["ref"] == "Chunk 1"
    assert chunks[0]["page_start"] is None
    assert chunks[0]["text"].startswith("rules.pdf. Chunk 1.")


def test_parsing_uses_structural_nested_list_paths():
    document = {
        "doc_id": "attachment-1",
        "doc_type": "attachment",
        "doc_label": "rules.pdf",
        "file_type": "pdf",
        "text": """1. First duty.
   1. Nested duty.
   2. Second nested duty.
2. Final duty.""",
    }

    assert [unit.ref for unit in segment_document(document)] == [
        "Para 1",
        "Para 1 > Sub-para 1",
        "Para 1 > Sub-para 2",
        "Para 2",
    ]


def test_flattened_legal_markers_expand_into_hierarchy():
    assert expand_marker("2.3.1") == ["2", "3", "1"]
    assert expand_marker("2.3(a)") == ["2", "3", "(a)"]
    assert expand_marker("R-2.3") == ["R-2.3"]


def test_parsing_assigns_deterministic_paragraph_references():
    document = {
        "doc_id": "attachment-1",
        "doc_type": "attachment",
        "doc_label": "rules.pdf",
        "file_type": "pdf",
        "text": "Submit reports online through the portal.\n\nRetain the receipt.",
    }

    units = segment_document(document)

    assert [unit.ref for unit in units] == ["Para 1", "Para 2"]


def test_plain_form_fields_are_not_promoted_to_headings():
    document = {
        "doc_id": "attachment-1",
        "doc_type": "attachment",
        "doc_label": "form.pdf",
        "file_type": "pdf",
        "text": "The Chief Manager, Dated: _____________\n\n1. Name of institution.",
    }

    units = segment_document(document)

    assert all("The Chief Manager" not in unit.ref for unit in units)


def test_artifact_heuristics_identify_templates_and_table_headers():
    assert automatic_na_reason("Reporting month <MM-YYYY>: __________") == "template_placeholder"
    assert automatic_na_reason(
        "General format Accounting format ISO 3166-1 General format"
    ) == "table_header"
    assert automatic_na_reason("Banks shall report in ISO 3166-1 format.") is None


def test_checklist_corpus_uses_cached_pdfs_and_reports_missing_files(tmp_path):
    pdf_path = tmp_path / "rules.pdf"
    pdf_path.write_bytes(b"%PDF placeholder")
    attachments = [
        SimpleNamespace(
            id="pdf-ok", filename="rules.pdf", file_type="pdf",
            content_text="1. Banks shall report.", extraction_status="extracted",
            extraction_error=None, local_path=str(pdf_path),
        ),
        SimpleNamespace(
            id="pdf-scan", filename="scan.pdf", file_type="pdf",
            content_text=None, extraction_status="scanned", extraction_error=None,
            local_path=None,
        ),
        SimpleNamespace(
            id="sheet", filename="format.xlsx", file_type="xlsx",
            content_text="Headers", extraction_status="extracted", extraction_error=None,
            local_path=None,
        ),
    ]

    documents, gaps = build_checklist_corpus(make_circular("Circular body.", attachments))

    assert [item["doc_id"] for item in documents] == ["circular-1", "pdf-ok"]
    assert gaps == [{
        "doc_id": "pdf-scan",
        "doc_type": "attachment",
        "doc_label": "scan.pdf",
        "reason": "missing_file",
        "error": None,
    }]


def test_analysis_blocks_group_complete_sections():
    document = {
        "doc_id": "attachment-1",
        "doc_type": "attachment",
        "doc_label": "rules.pdf",
        "file_type": "pdf",
        "text": (
            "# REPORTING\n\n"
            "1. Banks shall submit reports.\n"
            "2. Banks shall retain receipts.\n\n"
            "# GOVERNANCE\n\n"
            "1. Boards must approve the policy."
        ),
    }

    blocks = build_analysis_blocks(segment_document(document))

    assert [block.ref for block in blocks] == [
        "Section REPORTING",
        "Section GOVERNANCE",
    ]
    assert len(blocks[0].source_unit_ids) == 2
    assert "[SOURCE_ID:" in blocks[0].source_text


def test_generate_checklist_extracts_items_from_blocks_and_reports_progress(monkeypatch):
    client = AIClient(AIConfig())

    def complete(system, user, **kwargs):
        source_ids = re.findall(r"\[SOURCE_ID: ([^]]+)]", user)
        return json.dumps({"items": [
            {
                "requirement": "Banks must submit monthly reports and retain records.",
                "classification": "required",
                "actor": "Banks",
                "action": "submit and retain",
                "object": "monthly reports and records",
                "source_unit_ids": [source_ids[0]],
            },
            {
                "requirement": "Banks may file reports electronically.",
                "classification": "optional",
                "actor": "Banks",
                "action": "file",
                "object": "reports electronically",
                "source_unit_ids": [source_ids[-1]],
            },
        ]})

    monkeypatch.setattr(client, "_complete", complete)
    progress = []
    trace_events = []
    circular = make_circular(
        "1. Banks shall submit monthly reports and must retain records.\n\n"
        "2. Banks may file electronically."
    )

    result = client.generate_checklist(
        circular,
        progress_callback=lambda completed, total: progress.append((completed, total)),
        trace_callback=lambda event, payload: trace_events.append(event),
    )

    assert result["status"] == "completed"
    assert result["schema_version"] == 2
    assert result["coverage_gaps"] == []
    assert [item["classification"] for item in result["checklist_items"]] == ["required", "optional"]
    assert all(item["source_refs"] for item in result["checklist_items"])
    assert progress == [(0, 1), (1, 1)]
    assert trace_events == [
        "document",
        "parsing",
        "analysis_blocks",
        "llm_input", "llm_output", "normalized_block",
    ]


def test_generate_checklist_skips_llm_for_known_artifacts(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(
        client,
        "_complete",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("LLM called")),
    )

    result = client.generate_checklist(
        make_circular("Reporting month <MM-YYYY>: __________")
    )

    assert result["checklist_items"] == []
    assert result["analysis_blocks"] == []
    assert result["source_units"][0]["source_text"].startswith("Reporting month")


def test_checklist_extraction_normalizes_fenced_and_embedded_json():
    valid_ids = {"source-1"}
    responses = [
        '```json\n{"items":[{"requirement":"Banks shall report monthly.","classification":"required","source_unit_ids":["source-1"]}]}\n```',
        'Result: {"items":[{"requirement":"Banks may report online.","classification":"optional","source_unit_ids":["source-1"]}]}',
    ]

    assert [
        AIClient._parse_checklist_items(response, valid_ids)[0]["classification"]
        for response in responses
    ] == ["required", "optional"]


def test_checklist_extraction_rejects_unknown_source_citations():
    response = json.dumps({"items": [{
        "requirement": "Banks shall report monthly.",
        "classification": "required",
        "source_unit_ids": ["invented-source"],
    }]})

    with pytest.raises(ValueError, match="valid source citation"):
        AIClient._parse_checklist_items(response, {"source-1"})


def test_checklist_extraction_accepts_citations_alias():
    # Models in json_object mode (no schema enforcement) sometimes return the
    # citation list under "citations" instead of "source_unit_ids".
    response = json.dumps({"items": [{
        "requirement": "Banks shall report monthly.",
        "classification": "required",
        "citations": ["source-1"],
    }]})

    items = AIClient._parse_checklist_items(response, {"source-1"})
    assert items[0]["source_unit_ids"] == ["source-1"]


def test_checklist_system_prompt_specifies_required_keys():
    # The prompt is the contract in json_object/text mode (schema not enforced),
    # so it must name the keys the parser requires or every response fails.
    prompt = AIClient._CHECKLIST_SYSTEM_PROMPT
    assert "requirement" in prompt
    assert "source_unit_ids" in prompt


def test_invalid_checklist_response_is_retried(monkeypatch):
    client = AIClient(AIConfig())
    responses = iter(["The unit is required.", None])

    def complete(system, user, **kwargs):
        response = next(responses)
        if response is not None:
            return response
        source_id = re.search(r"\[SOURCE_ID: ([^]]+)]", user).group(1)
        return json.dumps({"items": [{
            "requirement": "Banks shall report monthly.",
            "classification": "required",
            "source_unit_ids": [source_id],
        }]})

    monkeypatch.setattr(client, "_complete", complete)

    result = client.generate_checklist(make_circular("1. Banks shall report."))

    assert result["status"] == "completed"
    assert result["checklist_items"][0]["classification"] == "required"


def test_invalid_block_response_is_recorded_as_coverage_gap(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(client, "_complete", lambda *args, **kwargs: "not json")

    result = client.generate_checklist(make_circular("1. Banks shall report."))
    assert result["checklist_items"] == []
    assert result["source_units"][0]["source_text"] == "1. Banks shall report."
    assert result["coverage_gaps"][0]["reason"] == "checklist_extraction_error"
    assert "First: 'not json'" in result["coverage_gaps"][0]["error"]
    assert result["status"] == "completed_with_gaps"


def test_scanned_pdf_marks_completed_checklist_as_having_gaps(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(
        client,
        "_complete",
        lambda *args, **kwargs: json.dumps({"items": []}),
    )
    scanned = SimpleNamespace(
        id="scan", filename="scan.pdf", file_type="pdf", content_text=None,
        extraction_status="scanned", extraction_error=None, local_path=None,
    )

    result = client.generate_checklist(make_circular("Background information.", [scanned]))

    assert result["status"] == "completed_with_gaps"
    assert result["coverage_gaps"][0]["reason"] == "missing_file"


def test_conversion_failure_is_reported_as_coverage_gap(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(
        "sbpeye.checklist.segment_document",
        lambda document: (_ for _ in ()).throw(RuntimeError("conversion failed")),
    )

    result = client.generate_checklist(make_circular("Banks shall report."))

    assert result["status"] == "completed_with_gaps"
    assert result["source_units"] == []
    assert result["coverage_gaps"][0]["reason"] == "conversion_error"
    assert result["coverage_gaps"][0]["error"] == "conversion failed"


def test_compact_checklist_prefers_normalized_required_items():
    value = {
        "checklist_items": [
            {"ref": "2.1", "doc_label": "rules.pdf", "classification": "required", "requirement": "File reports."},
            {"ref": "2.2", "doc_label": "rules.pdf", "classification": "optional", "requirement": "Use the portal."},
        ],
        "source_units": [],
    }

    assert compact_required_checklist(value) == [{
        "ref": "2.1",
        "doc_label": "rules.pdf",
        "requirement": "File reports.",
    }]


def test_compact_checklist_supports_legacy_required_source_units():
    value = {
        "source_units": [
            {"ref": "2.1", "doc_label": "rules.pdf", "classification": "required", "source_text": "File reports."},
            {"ref": "2.2", "doc_label": "rules.pdf", "classification": "optional", "source_text": "Use the portal."},
        ],
    }

    assert compact_required_checklist(value) == [{
        "ref": "2.1",
        "doc_label": "rules.pdf",
        "requirement": "File reports.",
    }]


# --- Batching, capability tiers, and degradation -------------------------------


def _make_block(block_id, text="Banks shall report monthly.", source_unit_ids=None):
    return AnalysisBlock(
        block_id=block_id,
        ref=block_id,
        doc_id="doc-1",
        doc_type="circular",
        doc_label="Doc",
        block_type="regulation",
        source_text=text,
        source_unit_ids=source_unit_ids or [block_id],
        heading_path=[],
        page_start=None,
        page_end=None,
    )


def _make_unit(unit_id, text="Banks shall report monthly."):
    return ReferenceUnit(
        unit_id=unit_id,
        ref=f"ref-{unit_id}",
        doc_id="doc-1",
        doc_type="circular",
        doc_label="Doc",
        source_text=text,
        heading_path=[],
        page_start=1,
        page_end=1,
        start_offset=0,
        end_offset=len(text),
        oversized=False,
        kind="text",
    )


def test_build_extraction_batches_packs_small_corpus_into_single_batch():
    blocks = [_make_block(f"b{i}", "short text") for i in range(3)]
    batches = build_extraction_batches(blocks, 1000, AIClient._estimate_tokens)
    assert len(batches) == 1
    assert [block.block_id for block in batches[0]] == ["b0", "b1", "b2"]


def test_build_extraction_batches_splits_when_over_budget():
    # Each block is ~100 estimated tokens (400 chars); budget fits two per batch.
    blocks = [_make_block(f"b{i}", "x" * 400) for i in range(3)]
    batches = build_extraction_batches(blocks, 250, AIClient._estimate_tokens)
    assert [[block.block_id for block in batch] for batch in batches] == [
        ["b0", "b1"],
        ["b2"],
    ]


def test_build_extraction_batches_isolates_oversized_block():
    big = _make_block("big", "x" * 4000)  # ~1000 tokens, over budget on its own
    small = _make_block("small", "x" * 40)
    batches = build_extraction_batches([big, small], 250, AIClient._estimate_tokens)
    assert [[block.block_id for block in batch] for batch in batches] == [
        ["big"],
        ["small"],
    ]


# --- Parse cache --------------------------------------------------------------------


def _md_document(doc_id="attachment-1", text="# CAPITAL\n\n1. Banks shall hold capital."):
    return {
        "doc_id": doc_id,
        "doc_type": "attachment",
        "doc_label": "rules.pdf",
        "file_type": "html",
        "text": text,
    }


def test_second_parse_of_the_same_document_is_served_from_cache(monkeypatch):
    document = _md_document()
    first = segment_document(document)

    monkeypatch.setattr(
        "sbpeye.checklist._read_document",
        lambda *args, **kwargs: pytest.fail("the parser ran on a cache hit"),
    )
    cached = segment_document(document)

    assert [unit.payload() for unit in cached] == [unit.payload() for unit in first]


def test_parse_cache_misses_when_the_content_changes():
    document = _md_document()
    segment_document(document)

    changed = _md_document(text="# LIQUIDITY\n\n1. Banks shall hold liquid assets.")
    units = segment_document(changed)

    assert units[0].source_text == "1. Banks shall hold liquid assets."


def test_parse_cache_keys_on_doc_id_because_unit_ids_derive_from_it():
    """Same bytes under a different doc_id is a different parse, not a cache hit."""
    first = segment_document(_md_document(doc_id="attachment-1"))
    second = segment_document(_md_document(doc_id="attachment-2"))

    assert first[0].unit_id != second[0].unit_id
    assert second[0].unit_id.startswith("attachment-2:")


def test_a_corrupt_cache_entry_is_treated_as_a_miss(monkeypatch):
    from sbpeye import checklist as checklist_module

    document = _md_document()
    expected = segment_document(document)

    key = checklist_module._parse_cache_key(document)
    checklist_module._parse_cache_path(key).write_text("{ truncated", encoding="utf-8")

    # A cache artifact must never be the reason an analysis fails.
    assert [unit.payload() for unit in segment_document(document)] == [
        unit.payload() for unit in expected
    ]


class _FakeBadRequest(Exception):
    status_code = 400


def _fake_response(content):
    """One completion, as the stream of chunks generation reads."""
    return [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])]


def _install_fake_client(client, create):
    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def test_complete_downgrades_structured_mode_on_response_format_error():
    client = AIClient(AIConfig())
    client._structured_mode = "json_schema"
    calls = []

    def create(**kwargs):
        calls.append(kwargs.get("response_format"))
        rf = kwargs.get("response_format") or {}
        if rf.get("type") == "json_schema":
            raise _FakeBadRequest("response_format json_schema is not supported")
        return _fake_response('{"items": []}')

    _install_fake_client(client, create)
    result = client._complete("sys", "user", json_schema={"type": "object"})

    assert result == '{"items": []}'
    assert client._structured_mode == "json_object"
    assert [rf and rf.get("type") for rf in calls] == ["json_schema", "json_object"]


def test_complete_json_downgrades_when_model_ignores_structured_output():
    client = AIClient(AIConfig())
    client._structured_mode = "json_object"

    def create(**kwargs):
        # json_object mode returns prose; plain-text mode returns valid JSON.
        if kwargs.get("response_format"):
            return _fake_response("Sorry, here is the answer in prose.")
        return _fake_response('{"items": []}')

    _install_fake_client(client, create)
    result = client._complete_json("sys", "user", json_schema={"type": "object"})

    assert result == '{"items": []}'
    assert client._structured_mode == "text"


def test_complete_retries_an_empty_provider_response_without_downgrading():
    """A provider hiccup must not be read as a missing capability.

    OpenRouter's free tier intermittently answers 200 with no choices. Downgrading on
    that would strand the client in a weaker tier for the rest of the process on
    evidence that says nothing about what the model supports.
    """
    client = AIClient(AIConfig())
    client._structured_mode = "json_schema"
    calls = []

    def create(**kwargs):
        calls.append((kwargs.get("response_format") or {}).get("type"))
        if len(calls) == 1:
            return [SimpleNamespace(choices=None)]
        return _fake_response('{"items": []}')

    _install_fake_client(client, create)
    result = client._complete("sys", "user", json_schema={"type": "object"})

    assert result == '{"items": []}'
    assert calls == ["json_schema", "json_schema"]
    assert client._structured_mode == "json_schema"


def test_complete_raises_a_named_error_when_the_provider_never_answers():
    """Never `TypeError: 'NoneType' object is not subscriptable` at the call site."""
    client = AIClient(AIConfig())
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return [SimpleNamespace(choices=[])]

    _install_fake_client(client, create)
    with pytest.raises(ProviderResponseError) as excinfo:
        client._complete("sys", "user", json_schema={"type": "object"})

    assert len(calls) == _EMPTY_RESPONSE_RETRIES + 1
    assert "no completion" in str(excinfo.value)


def test_complete_treats_a_reasoning_only_response_as_no_answer():
    """Content=None with the text in `reasoning` is thinking, not an answer."""
    client = AIClient(AIConfig())

    def create(**kwargs):
        return [SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=None, reasoning="I should answer with JSON.")
        )])]

    _install_fake_client(client, create)
    with pytest.raises(ProviderResponseError):
        client._complete("sys", "user", json_schema={"type": "object"})


def _tool_call_response(content, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content, tool_calls=tool_calls)
    )])


def test_chat_raises_a_named_error_when_the_provider_returns_no_choice():
    """An empty body must not reach the tool-calling loop as a TypeError.

    `chat` reads `.tool_calls` off the message, so it needs the whole choice rather
    than just its text — the same fault, one layer further in.
    """
    client = AIClient(AIConfig())
    _install_fake_client(client, lambda **kwargs: SimpleNamespace(choices=None))

    with pytest.raises(ProviderResponseError):
        client.chat([{"role": "user", "content": "hello"}], db=None)


def test_chat_synthesis_fallback_raises_rather_than_answering_emptily():
    """The post-tool-loop synthesis call has the same exposure as the loop itself."""
    client = AIClient(AIConfig())
    client._apply_tool_calls = lambda *a, **kw: None

    def create(**kwargs):
        # Tool-enabled calls keep asking for another round, so the loop exhausts its
        # iterations and falls through to the synthesis call — the site under test,
        # which is issued without `tools`.
        if "tools" in kwargs:
            return _tool_call_response("", tool_calls=[SimpleNamespace(
                id="1",
                function=SimpleNamespace(name="search", arguments="{}"),
            )])
        return SimpleNamespace(choices=[])

    _install_fake_client(client, create)
    with pytest.raises(ProviderResponseError):
        client.chat([{"role": "user", "content": "hello"}], db=None)


def _stream_chunk(content=None, has_choice=True):
    if not has_choice:
        return SimpleNamespace(choices=[])
    return SimpleNamespace(choices=[SimpleNamespace(
        delta=SimpleNamespace(content=content, tool_calls=None)
    )])


def test_stream_chat_skips_empty_chunks_but_still_streams_content():
    """A chunk with no choices is normal framing, not a fault."""
    client = AIClient(AIConfig())
    _install_fake_client(client, lambda **kwargs: iter([
        _stream_chunk(has_choice=False),
        _stream_chunk("Hello "),
        _stream_chunk(has_choice=False),
        _stream_chunk("world."),
    ]))

    parts = [c for c in client.stream_chat([{"role": "user", "content": "hi"}], db=None)
             if not isinstance(c, dict)]

    assert "".join(parts) == "Hello world."


def test_stream_chat_raises_when_the_whole_stream_carries_no_choice():
    """The streaming form of the empty body — otherwise a silent blank answer."""
    client = AIClient(AIConfig())
    _install_fake_client(client, lambda **kwargs: iter([
        _stream_chunk(has_choice=False),
        _stream_chunk(has_choice=False),
    ]))

    with pytest.raises(ProviderResponseError):
        list(client.stream_chat([{"role": "user", "content": "hi"}], db=None))


def test_an_empty_response_gets_its_own_user_facing_message():
    """`friendly_chat_error` must not bury this in the generic message.

    The advice that matters — retry, it is transient — is specific to this fault.
    """
    message = friendly_chat_error(ProviderResponseError("openrouter returned no completion"))

    assert message != GENERIC_CHAT_ERROR
    assert "empty response" in message
    assert "try again" in message.lower()


def test_an_empty_response_classifies_as_a_server_error():
    state, detail = classify_provider_state(ProviderResponseError("no completion"))

    assert state == "server_error"
    assert "empty" in detail.lower()


def test_connection_test_reports_an_empty_response_as_failure():
    """Reaching the provider and getting nothing is a failed test, not a passing one."""
    client = AIClient(AIConfig())
    _install_fake_client(client, lambda **kwargs: SimpleNamespace(choices=[]))

    result = client.test_connection()

    assert result["success"] is False
    assert "no completion" in result["error"]


def test_run_checklist_batch_recovers_by_splitting_failed_batch(monkeypatch):
    client = AIClient(AIConfig())

    def fake_extract(*, label, blocks, trace_callback=None):
        if len(blocks) > 1:
            raise ValueError("batch too large for one call")
        unit_id = blocks[0].source_unit_ids[0]
        return [{
            "requirement": "Banks shall report monthly.",
            "classification": "required",
            "actor": "", "action": "", "object": "",
            "conditions": "", "deadline": "", "evidence": "", "applicability": "",
            "source_unit_ids": [unit_id],
        }]

    monkeypatch.setattr(client, "_extract_checklist_batch", fake_extract)
    batch = [_make_block("u1"), _make_block("u2")]
    units_by_id = {"u1": _make_unit("u1"), "u2": _make_unit("u2")}
    gaps = []

    items = client._run_checklist_batch(
        label="C",
        batch=batch,
        units_by_id=units_by_id,
        gaps=gaps,
    )

    assert len(items) == 2
    assert gaps == []
    assert {item["source_unit_ids"][0] for item in items} == {"u1", "u2"}


def test_run_checklist_batch_records_gap_when_single_block_fails(monkeypatch):
    client = AIClient(AIConfig())

    def fake_extract(*, label, blocks, trace_callback=None):
        raise ValueError("still malformed")

    monkeypatch.setattr(client, "_extract_checklist_batch", fake_extract)
    gaps = []

    items = client._run_checklist_batch(
        label="C",
        batch=[_make_block("u1")],
        units_by_id={"u1": _make_unit("u1")},
        gaps=gaps,
    )

    assert items == []
    assert gaps[0]["reason"] == "checklist_extraction_error"
    assert gaps[0]["block_id"] == "u1"


def test_run_checklist_batch_propagates_rate_limit(monkeypatch):
    client = AIClient(AIConfig())

    class _RateLimited(Exception):
        status_code = 429

    def fake_extract(*, label, blocks, trace_callback=None):
        raise _RateLimited("rate limit exceeded")

    monkeypatch.setattr(client, "_extract_checklist_batch", fake_extract)

    with pytest.raises(_RateLimited):
        client._run_checklist_batch(
            label="C",
            batch=[_make_block("u1"), _make_block("u2")],
            units_by_id={"u1": _make_unit("u1"), "u2": _make_unit("u2")},
            gaps=[],
        )


# --- Regulatory value extraction ----------------------------------------------------


def test_extract_entities_packs_blocks_into_batches(monkeypatch):
    """One call per block was affordable on a circular and is not on a regulation."""
    client = AIClient(AIConfig())
    calls = []

    def complete(system, user, **kwargs):
        calls.append(user)
        source_ids = re.findall(r"\[SOURCE_ID: ([^]]+)]", user)
        return json.dumps({"entities": [{
            "entity_type": "ratio",
            "metric": "CAR",
            "comparator": "min",
            "value_numeric": 11.5,
            "value_high": None,
            "unit": "%",
            "value_text": "11.5%",
            "subject": "banks",
            "effective_date": None,
            "context_snippet": "CAR of 11.5%",
            "source_unit_ids": [source_ids[0]],
            "confidence": 0.9,
        }]})

    monkeypatch.setattr(client, "_complete", complete)
    monkeypatch.setattr(client, "resolve_context_budget", lambda: 100_000)
    progress = []
    circular = make_circular(
        "# CAPITAL\n\n1. Banks shall maintain a CAR of 11.5%.\n\n"
        "# LIQUIDITY\n\n2. Banks shall maintain an LCR of 100%."
    )

    entities = client.extract_entities(
        circular,
        progress_callback=lambda completed, total: progress.append((completed, total)),
    )

    # Both sections fit one context budget, so they travel in a single call.
    assert len(calls) == 1
    assert progress == [(0, 1), (1, 1)]
    assert entities[0]["metric"] == "CAR"
    assert entities[0]["source_unit_id"] is not None


def test_extract_entities_reports_progress_per_batch_not_per_block(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(client, "resolve_context_budget", lambda: 60)
    monkeypatch.setattr(
        client, "_complete", lambda system, user, **kwargs: json.dumps({"entities": []})
    )

    circular = make_circular(
        "# CAPITAL\n\n1. Banks shall maintain adequate regulatory capital at all times.\n\n"
        "# LIQUIDITY\n\n2. Banks shall maintain a liquidity coverage ratio at all times."
    )
    progress = []
    client.extract_entities(
        circular,
        progress_callback=lambda completed, total: progress.append((completed, total)),
    )

    # A tight budget splits the document; totals count calls, and the run reaches it.
    assert progress[0] == (0, progress[-1][1])
    assert progress[-1][0] == progress[-1][1] > 1


def test_run_entities_batch_salvages_blocks_when_the_batch_response_is_malformed(monkeypatch):
    """A malformed batch response must not cost every block packed alongside it."""
    client = AIClient(AIConfig())
    seen = []

    def fake_extract(*, label, blocks):
        seen.append([block.block_id for block in blocks])
        if len(blocks) > 1:
            raise ValueError("malformed batch response")
        if blocks[0].block_id == "u2":
            raise ValueError("still malformed")
        return [{"metric": "CAR", "source_unit_ids": ["u1"]}]

    monkeypatch.setattr(client, "_extract_entities_batch", fake_extract)

    extracted = client._run_entities_batch(
        label="C", batch=[_make_block("u1"), _make_block("u2")]
    )

    assert seen == [["u1", "u2"], ["u1"], ["u2"]]
    assert [entry["metric"] for entry in extracted] == ["CAR"]


def test_run_entities_batch_propagates_rate_limit(monkeypatch):
    client = AIClient(AIConfig())

    class _RateLimited(Exception):
        status_code = 429

    def fake_extract(*, label, blocks):
        raise _RateLimited("rate limit exceeded")

    monkeypatch.setattr(client, "_extract_entities_batch", fake_extract)

    with pytest.raises(_RateLimited):
        client._run_entities_batch(
            label="C", batch=[_make_block("u1"), _make_block("u2")]
        )


# --- Stalled calls --------------------------------------------------------------------


def _timeout():
    import httpx
    from openai import APITimeoutError

    return APITimeoutError(request=httpx.Request("POST", "http://provider.test"))


def _stalling_client(monkeypatch, stalls):
    """A client packing two sections per call. `stalls(text, attempt)` says which hang."""
    client = AIClient(AIConfig())
    calls = []

    def complete(system, user, **kwargs):
        calls.append(user)
        if stalls(user, len(calls)):
            raise _timeout()
        found = re.findall(r"\[SOURCE_ID: ([^]]+)][^\[]*?Banks shall report (\w+)", user, re.S)
        return json.dumps({"items": [{
            "requirement": f"Banks shall report {name}.", "classification": "required",
            "actor": "Banks", "action": "report", "object": name, "conditions": "",
            "deadline": "", "evidence": "", "applicability": "", "source_unit_ids": [source_id],
        } for source_id, name in found]})

    monkeypatch.setattr(client, "_complete", complete)
    monkeypatch.setattr(
        "sbpeye.checklist.build_extraction_batches",
        lambda blocks, *_: [blocks[i:i + 2] for i in range(0, len(blocks), 2)],
    )
    return client, calls


_SIX = "\n\n".join(
    f"{number}. Section {name.title()}\n\nBanks shall report {name}."
    for number, name in enumerate(["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"], 1)
)


def _reported(result):
    return [item["object"] for item in result["checklist_items"]]


def test_a_stalled_batch_is_tried_again_and_keeps_its_place(monkeypatch):
    client, _ = _stalling_client(monkeypatch, lambda text, attempt: attempt == 2)
    progress = []

    result = client.generate_checklist(
        make_circular(_SIX), progress_callback=lambda done, total: progress.append((done, total))
    )

    assert _reported(result) == ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
    assert result["status"] == "completed"
    assert progress == [(0, 3), (1, 3), (2, 3), (3, 3)]


def test_a_section_that_keeps_stalling_is_a_gap_and_the_rest_is_kept(monkeypatch):
    client, _ = _stalling_client(monkeypatch, lambda text, attempt: "charlie" in text)

    result = client.generate_checklist(make_circular(_SIX))

    assert _reported(result) == ["alpha", "bravo", "delta", "echo", "foxtrot"]
    assert result["status"] == "completed_with_gaps"
    (gap,) = result["coverage_gaps"]
    assert "Charlie" in gap["ref"]
    assert "did not answer" in gap["error"]


def test_a_provider_that_is_down_fails_after_two_calls(monkeypatch):
    from openai import APITimeoutError

    client, calls = _stalling_client(monkeypatch, lambda text, attempt: True)
    with pytest.raises(APITimeoutError):
        client.generate_checklist(make_circular(_SIX))
    assert len(calls) == 2


def test_values_are_not_stored_when_part_of_the_document_was_lost(monkeypatch):
    from openai import APITimeoutError

    client = AIClient(AIConfig())

    def complete(system, user, **kwargs):
        if "charlie" in user:
            raise _timeout()
        return json.dumps({"entities": []})

    monkeypatch.setattr(client, "_complete", complete)
    monkeypatch.setattr(
        "sbpeye.checklist.build_extraction_batches", lambda blocks, *_: [[b] for b in blocks]
    )
    with pytest.raises(APITimeoutError):
        client.extract_entities(make_circular(_SIX))


def test_a_section_recovered_after_a_stall_leaves_no_gap(monkeypatch):
    """The first try of the batch had already given up on `u1` when `u2` stalled."""
    client = AIClient(AIConfig())
    stalled = []

    def extract(*, label, blocks, trace_callback=None):
        if len(blocks) > 1 or blocks[0].block_id == "u1":
            raise ValueError("malformed")
        stalled.append(blocks[0].block_id)
        raise _timeout()

    monkeypatch.setattr(client, "_extract_checklist_batch", extract)
    gaps = []
    with pytest.raises(Exception, match="timed out"):
        client._run_checklist_batch(
            label="C", batch=[_make_block("u1"), _make_block("u2")],
            units_by_id={"u1": _make_unit("u1"), "u2": _make_unit("u2")}, gaps=gaps,
        )
    assert stalled == ["u2"]
    assert gaps == []


def test_a_large_window_does_not_make_large_extraction_calls(monkeypatch):
    client = AIClient(AIConfig())
    monkeypatch.setattr(client, "resolve_context_budget", lambda: 600_000)
    assert client._extraction_budget() == 6_000
    monkeypatch.setattr(client, "resolve_context_budget", lambda: 1_000)
    assert client._extraction_budget() == 1_000


@pytest.mark.parametrize("status, transient", [(None, True), (503, True), (408, True), (401, False), (429, False)])
def test_which_failures_are_worth_another_try(status, transient):
    from sbpeye.intelligence.providers import is_transient_error

    error = _timeout()
    if status:
        error = Exception("provider said no")
        error.status_code = status
    assert is_transient_error(error) is transient


def _streaming(*texts, error=None):
    """A provider client that streams each call's text in two pieces, then maybe fails."""
    sent, answers = [], list(texts)

    def create(**kwargs):
        sent.append(kwargs)
        text = answers.pop(0) if answers else ""

        def chunks():
            for piece in (text[:4], text[4:]):
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])
            if error:
                raise error
            yield SimpleNamespace(choices=[], usage=SimpleNamespace(total_tokens=9))

        return chunks()

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), sent


def test_generation_is_streamed_and_sends_no_temperature():
    client = AIClient(AIConfig(provider="openai"))
    client._client, sent = _streaming("Summary of it.")
    assert client._complete("system", "user") == "Summary of it."
    assert sent[0]["stream"] is True
    assert sent[0]["stream_options"] == {"include_usage": True}
    assert "temperature" not in sent[0] and "timeout" not in sent[0]


def test_an_unknown_provider_is_not_sent_stream_options():
    client = AIClient(AIConfig(provider="custom"))
    client._client, sent = _streaming("Summary.")
    client._complete("system", "user")
    assert "stream_options" not in sent[0]


def test_a_stream_cut_short_is_a_failure_and_not_a_short_answer():
    import httpx

    from sbpeye.intelligence.providers import is_transient_error

    client = AIClient(AIConfig())
    client._client, _ = _streaming("Half an ans", error=httpx.ReadTimeout("silent"))
    with pytest.raises(httpx.ReadTimeout) as failure:
        client._complete("system", "user")
    assert is_transient_error(failure.value)


def test_an_answer_that_never_ends_is_stopped(monkeypatch):
    from sbpeye import ai
    from sbpeye.intelligence.providers import is_transient_error

    monkeypatch.setattr(ai, "_GENERATION_CEILING_SECONDS", -1.0)
    client = AIClient(AIConfig())
    client._client, _ = _streaming("     ")
    with pytest.raises(TimeoutError) as failure:
        client._complete("system", "user")
    assert is_transient_error(failure.value)
