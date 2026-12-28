"""Regression checks for bounded reads, grouped writes and caller-visible behaviour."""

import io
import json
from datetime import datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile

import pytest
from conftest import make_circular, sign_in, sign_out
from sqlalchemy import event, text

from sbpeye import circular_jobs
from sbpeye.ai import AIClient, AIConfig
from sbpeye.api import exports, values
from sbpeye.corpus import exports as archive
from sbpeye.corpus.readers import CorpusTools
from sbpeye.intelligence.budget import InputTooLarge, request_size
from sbpeye.models import Attachment, CircularEntity
from sbpeye.scraper import circulars


def test_presence_rechecks_alias_changes_without_loading_text(db_factory):
    with db_factory() as db:
        item = make_circular(old_url="http://www.sbp.org.pk/example.htm#section")
        db.add(item)
        db.commit()
        desc = {"url": "https://www.sbp.org.pk/example.htm"}
        statements = []
        event.listen(
            db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2])
        )
        assert circular_jobs._presence(db, desc, []) == ("circular-1", False)
        assert len(statements) == 1 and "content_text" not in statements[0]
        db.add(make_circular("another", new_url=desc["url"]))
        db.commit()
        assert circular_jobs._presence(db, desc, []) == (None, True)


def test_values_rank_before_paging_and_only_load_selected_rows(db_factory):
    with db_factory() as db:
        db.add(make_circular())
        for i in range(205):
            db.add(
                CircularEntity(
                    circular_id="circular-1",
                    metric="CAR" if i % 2 else "car",
                    subject="Banks",
                    entity_type="ratio",
                    value_numeric=i,
                    effective_date=datetime(2025, 1, 1),
                )
            )
        db.add(
            CircularEntity(
                circular_id="circular-1",
                metric="LCR",
                subject="Banks",
                entity_type="ratio",
                value_numeric=100,
            )
        )
        db.commit()
        statements, loaded = [], []
        event.listen(
            db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2])
        )
        event.listen(db, "loaded_as_persistent", lambda _, row: loaded.append(row))
        result = values.query_circular_entities(current_only=True, per_page=1, page=2, db=db)
        assert result["total"] == 2 and result["results"][0]["metric"] == "LCR"
        assert sum(isinstance(row, CircularEntity) for row in loaded) == 1
        assert len(statements) == 2
        assert all("content_text" not in sql for sql in statements)
        payload = json.loads(
            CorpusTools()._execute_tool("query_regulatory_values", {"current_only": True}, db)
        )
        assert [row["metric"] for row in payload["results"]] == ["car", "LCR"]


def test_many_attachments_publish_one_aggregate_fts_row(db_factory, monkeypatch):
    from test_sync_processing import _stub_scrape

    _stub_scrape(monkeypatch)
    monkeypatch.setattr(
        circulars, "detect_attachments", lambda *args: [{"id": f"annexure{n}"} for n in range(5)]
    )

    def process(db, circular, info, **kwargs):
        db.add(
            Attachment(
                id=info["id"],
                circular_id=circular.id,
                filename="a.pdf",
                original_url="https://www.sbp.org.pk/a.pdf",
                content_text=info["id"] + " liquidity requirements",
            )
        )
        db.commit()

    monkeypatch.setattr(circulars, "process_attachment", process)
    with db_factory() as db:
        statements = []
        event.listen(
            db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2])
        )
        circulars.process_circular(
            db, "Report", "https://www.sbp.org.pk/report", listing_date="January 01 2026"
        )
        assert sum("INSERT INTO circulars_fts" in sql for sql in statements) == 1
        body = db.execute(text("SELECT body FROM circulars_fts")).scalar_one()
        assert all(f"annexure{n}" in body for n in range(5))


@pytest.mark.parametrize("stream", [False, True])
def test_multi_call_overflow_goes_to_bounded_synthesis(monkeypatch, stream):
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    client._context_budget = 6000
    history = [
        {"role": "user", "content": "old" * 10000},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "latest question"},
    ]
    stages = []
    calls = [
        SimpleNamespace(
            id=f"id-{i}",
            index=i,
            type="function",
            function=SimpleNamespace(name="search_corpus", arguments="{}"),
        )
        for i in range(2)
    ]

    def complete(*, stage, messages, tools=None, **kwargs):
        stages.append(stage)
        assert request_size(messages, tools) <= 24000
        assert any(m["content"] == "latest question" for m in messages)
        assert all("oldold" not in m["content"] for m in messages)
        if tools:
            msg = SimpleNamespace(content="", tool_calls=calls)
        else:
            assert messages[-1]["content"].count("Result of search_corpus") == 2
            assert "[clipped:" in messages[-1]["content"]
            msg = SimpleNamespace(content="answer", tool_calls=[])
        result = SimpleNamespace(choices=[SimpleNamespace(message=msg, delta=msg)])
        return iter([result]) if stream else result

    monkeypatch.setattr(client, "_create_traced_completion", complete)
    monkeypatch.setattr(client, "_execute_tool", lambda *a: json.dumps({"text": "x" * 15000}))
    if stream:
        list(client._stream_chat_impl(history, None))
    else:
        assert client._chat_impl(history, None) == "answer"
    assert stages == ["chat.iteration.1", "chat.final_synthesis"]
    with pytest.raises(InputTooLarge):
        client._chat_impl([{"role": "user", "content": "x" * 25000}], None)


def test_owner_only_zip_job_with_missing_file_and_cache_hit(client, tmp_path, monkeypatch):
    http, factory = client
    monkeypatch.setattr(archive, "HTML_CACHE_DIR", tmp_path)
    callbacks = []
    monkeypatch.setattr(
        exports.maintenance, "start_thread", lambda fn: callbacks.append(fn) or True
    )
    with factory() as db:
        row = make_circular()
        (tmp_path / f"{uuid5(NAMESPACE_URL, row.url)}.html").write_bytes(b"<p>body</p>")
        row.attachments.append(
            Attachment(
                id="missing",
                filename="a.pdf",
                file_type="pdf",
                original_url="https://www.sbp.org.pk/a.pdf",
            )
        )
        db.add(row)
        db.commit()

    def missing(url, **kwargs):
        assert url.endswith("a.pdf")
        raise ValueError("Unavailable")

    monkeypatch.setattr(archive, "get", missing)
    response = http.post(
        "/api/circulars/batch_download?background=true", data={"circular_ids": "circular-1"}
    )
    assert response.status_code == 202
    path = "/api/exports/" + response.json()["job_id"]
    assert http.get(path + "/status").json()["state"] == "running"
    callbacks.pop()()
    status = http.get(path + "/status").json()
    assert status["state"] == "ready" and status["missing"] == 1
    cookies = dict(http.cookies)
    sign_out(http)
    sign_in(http, factory)
    assert http.get(path + "/status").status_code == 404
    assert http.get(path + "/download").status_code == 404
    http.cookies.update(cookies)
    with ZipFile(io.BytesIO(http.get(path + "/download").content)) as z:
        assert len(z.namelist()) == 2
        assert "a.pdf" in z.read("missing-files.txt").decode()
    assert http.get(path + "/download").status_code == 404


def test_zip_direct_download_and_limits(client, tmp_path, monkeypatch):
    http, factory = client
    monkeypatch.setattr(archive, "HTML_CACHE_DIR", tmp_path)
    with factory() as db:
        c = make_circular()
        (tmp_path / f"{uuid5(NAMESPACE_URL, c.url)}.html").write_bytes(b"<p>body</p>")
        db.add(c)
        db.commit()
    url = "/api/circulars/batch_download"
    response = http.post(url, data={"circular_ids": "circular-1"})
    assert response.status_code == 200
    with ZipFile(io.BytesIO(response.content)) as z:
        assert z.read(z.namelist()[0]) == b"<p>body</p>"
    monkeypatch.setattr(archive, "MAX_BYTES", 2)
    assert http.post(url, data={"circular_ids": "circular-1"}).status_code == 422
    assert not exports._jobs


def test_expiration_does_not_interrupt_an_active_download(monkeypatch):
    key = "streaming-job"
    archive_file = io.BytesIO(b"test")
    job = exports.Job("owner", total=1, archive=archive_file)
    monkeypatch.setitem(exports._jobs, key, job)
    response = exports.download_export(key, SimpleNamespace(id="owner"))
    exports._expire(key)
    assert not archive_file.closed
    assert key in exports._jobs
    with pytest.raises(exports.HTTPException) as error:
        exports.download_export(key, SimpleNamespace(id="owner"))
    assert error.value.status_code == 404

    async def disconnect(_message):
        raise OSError("disconnected")

    import asyncio

    from starlette.requests import ClientDisconnect

    with pytest.raises(ClientDisconnect):
        asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, disconnect))
    assert archive_file.closed
    assert key not in exports._jobs


def test_unclaimed_export_closes_on_expiry(monkeypatch):
    archive_file = io.BytesIO(b"test")
    job = exports.Job("owner", total=1, archive=archive_file)
    monkeypatch.setitem(exports._jobs, "unclaimed", job)
    exports._expire("unclaimed")
    assert archive_file.closed
    assert "unclaimed" not in exports._jobs


def test_recovery_reuses_one_projection_for_distinct_attempts(db_factory):
    with db_factory() as db:
        db.add_all([make_circular(str(i)) for i in range(5)])
        db.commit()
        statements = []
        event.listen(
            db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2])
        )
        snapshot = circular_jobs._PresenceSnapshot(db)
        for i in range(5):
            found = circular_jobs._presence(
                db, {"url": f"https://www.sbp.org.pk/{i}.htm"}, [], snapshot=snapshot
            )
            assert found == (str(i), False)
        assert len(statements) == 1
        assert "content_text" not in statements[0]


def test_partial_attachment_batch_keeps_successful_text(db_factory, monkeypatch):
    from test_sync_processing import _stub_scrape

    _stub_scrape(monkeypatch)
    original = circulars.process_attachment
    monkeypatch.setattr(
        circulars,
        "detect_attachments",
        lambda *args: [{"url": "https://www.sbp.org.pk/rules.pdf"}, {}],
    )

    def ingest(db, circular, item, **kwargs):
        if not item:
            raise ValueError("interrupted")
        return original(db, circular, item, **kwargs)

    monkeypatch.setattr(circulars, "process_attachment", ingest)
    with db_factory() as db:
        with pytest.raises(ValueError, match="interrupted"):
            circulars.process_circular(
                db, "Report", "https://www.sbp.org.pk/report", listing_date="January 01 2026"
            )
        assert "liquidity" in db.execute(text("SELECT body FROM circulars_fts")).scalar_one()


def test_wide_vector_scope_refills_using_filtered_batches(monkeypatch):
    from sbpeye import search

    calls = []

    def query(**kwargs):
        where = kwargs["where"]
        calls.append(where)
        if "$and" in where:
            ids = where["$and"][1]["circular_id"]["$in"]
        else:
            ids = ["unrelated"] * kwargs["n_results"]
        return {
            "ids": [[f"{key}__chunk_0" for key in ids]],
            "metadatas": [[{"doc_type": "circular", "circular_id": key} for key in ids]],
            "documents": [["body"] * len(ids)],
            "distances": [[0.1] * len(ids)],
        }

    monkeypatch.setattr(search, "collection", SimpleNamespace(query=query))
    monkeypatch.setattr(search.embedding_backend, "embed_queries", lambda qs: [[0.0]])
    engine = search.SearchEngine()
    engine._CHROMA_IN_BATCH_SIZE = 2
    keys = {"a", "b", "c"}
    ranks, _ = engine._vector_ranks("query", eligible_ids=keys)
    assert set(ranks) == keys
    assert len(calls) == 3
    assert calls[0] == {"doc_type": {"$in": ["circular", "attachment"]}}
    assert all(calls[0] in where["$and"] for where in calls[1:])


def test_partial_remote_download_never_enters_zip(monkeypatch, tmp_path):
    from time import monotonic

    class Response:
        def iter_content(self, size):
            yield b"%PDF partial"
            raise OSError("connection lost")

    def fetch(url, *, consume, **kwargs):
        return consume(Response(), monotonic() + 30)

    monkeypatch.setattr(archive, "get", fetch)
    cache = tmp_path / "body.html"
    cache.write_bytes(b"<p>complete</p>")
    target = io.BytesIO()
    files = [
        archive.ExportFile("body.html", "", cache, "html"),
        archive.ExportFile("partial.pdf", "https://www.sbp.org.pk/a.pdf", None, "pdf"),
    ]
    archive.build_zip(files, target, lambda *args: None)
    with ZipFile(target) as z:
        assert z.namelist() == ["body.html", "missing-files.txt"]
        assert b"partial.pdf" in z.read("missing-files.txt")


def test_export_rejects_busy_or_oversized_selection_before_fetch(client, monkeypatch):
    http, factory = client
    with factory() as db:
        circular = make_circular()
        circular.attachments.append(
            Attachment(id="a", filename="extra.pdf", original_url="https://www.sbp.org.pk/a.pdf")
        )
        db.add(circular)
        db.commit()

    url = "/api/circulars/batch_download?background=true"
    data = {"circular_ids": "circular-1"}
    monkeypatch.setattr(exports, "MAX_JOBS", 0)
    assert http.post(url, data=data).status_code == 429
    monkeypatch.setattr(exports, "MAX_JOBS", 1)
    monkeypatch.setattr(archive, "MAX_FILES", 1)
    assert http.post(url, data=data).status_code == 422
    assert not exports._jobs


def test_failed_background_export_releases_slot_after_status(client, monkeypatch):
    http, factory = client
    with factory() as db:
        db.add(make_circular())
        db.commit()

    monkeypatch.setattr(exports.maintenance, "start_thread", lambda fn: fn() or True)

    def fail(*args):
        raise ValueError("No source files available")

    monkeypatch.setattr(exports, "build_zip", fail)
    response = http.post(
        "/api/circulars/batch_download?background=true", data={"circular_ids": "circular-1"}
    )
    key = response.json()["job_id"]
    result = http.get(f"/api/exports/{key}/status")
    assert result.json()["state"] == "failed"
    assert result.json()["error"] == "No source files available"
    assert key not in exports._jobs
