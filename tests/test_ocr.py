"""Scanned pages read by a vision model: kept by file, merged into the text, searchable."""

import json
from datetime import datetime
from types import SimpleNamespace

import pymupdf
import pytest
from sqlalchemy import text as sql

import sbpeye.ai as ai_module
from sbpeye import admin_console, admin_maintenance as service, laws_jobs, ocr
from sbpeye.ai import AIClient, AIConfig
from sbpeye.checklist import build_checklist_corpus, scanned_page_gap, segment_document
from sbpeye.intelligence.providers import OllamaCloudClient, ProviderResponseError
from sbpeye.models import Attachment, Circular, OcrPage, RegDocument, RegDocumentVersion, SyncStatus
from sbpeye.scraper import circulars as scraper, laws as laws_scraper

TYPED = "1. Banks shall report every month to the State Bank of Pakistan."


def write_pdf(path, *pages):
    """Each page is a line of text, "scan" for a picture, or "" for nothing at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    for content in pages:
        page = document.new_page()
        if content == "scan":
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 60))
            pixmap.clear_with(120)
            page.insert_image(pymupdf.Rect(50, 50, 500, 700), pixmap=pixmap)
        elif content:
            page.insert_text((72, 90), content, fontsize=11)
    document.save(path)
    return path


class Refused(Exception):
    def __init__(self, status, message="refused"):
        super().__init__(message)
        self.status_code = status


class Reader:
    """A model that answers each page from a list, in the order the pages are asked for."""

    def __init__(self, *answers, model="vision-1"):
        self.config = SimpleNamespace(ocr_model=model)
        self.answers, self.calls = list(answers), 0

    def read_page_image(self, image):
        assert image.startswith(b"\xff\xd8")  # a JPEG
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def one_page_at_a_time(monkeypatch):
    # So that `Reader` can answer in page order.
    monkeypatch.setattr(ocr, "_WORKERS", 1)


@pytest.fixture
def root(monkeypatch, tmp_path):
    for module in ("sbpeye.database", "sbpeye.scraper.circulars", "sbpeye.scraper.laws"):
        monkeypatch.setattr(f"{module}.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("sbpeye.documents.DATA_ROOT", tmp_path)
    monkeypatch.setattr(scraper.embedding_backend, "embed_documents", lambda rows: [[0.1, 0.2] for _ in rows])
    monkeypatch.setattr("sbpeye.circular_jobs.preflight", lambda db: None)
    return tmp_path


def add_scan(db, root, *pages, identity="one"):
    path = write_pdf(root / f"{identity}.pdf", *pages)
    circular = Circular(id=identity, title=identity, reference=identity, content_text="See the annexure.",
                        url=f"https://www.sbp.org.pk/circulars/{identity}",
                        attachments_scanned_at=datetime(2026, 1, 1))
    body, status, _ = scraper.extract_pdf_text(path)
    attachment = Attachment(id=f"{identity}-a", circular_id=identity, filename="annex.pdf", file_type="pdf",
                            original_url="https://www.sbp.org.pk/annex.pdf", local_path=path.name,
                            content_text=body, extraction_status=status)
    db.add_all([circular, attachment])
    db.commit()
    return circular, attachment


def add_law(db, root, *pages, identity="law"):
    path = write_pdf(root / f"{identity}.pdf", *pages)
    body, status, _ = scraper.extract_pdf_text(path)
    document = RegDocument(id=identity, title=f"The {identity} Act", normalized_title=identity, doc_type="law")
    version = RegDocumentVersion(id=f"{identity}-v", document_id=identity, content_hash=identity, file_type="pdf",
                                 local_path=path.name, content_text=body, extraction_status=status, is_current=1)
    db.add_all([document, version])
    db.commit()
    return document, version


# ------------------------------------------------------------ reading and merging


def test_scanned_pages_get_their_text_and_typed_pages_keep_theirs(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, TYPED, "scan", "")
        assert ocr.unread_pages(attachment) == [2, 3]
        reader = Reader("The margin is 12.5 percent.")
        assert ocr.read_circular(db, reader, circular) == 1

        assert reader.calls == 1  # the empty page has nothing on it to send
        assert attachment.content_text == (
            f"[[SBPEYE_PAGE:1]]\n{TYPED}\n\n[[SBPEYE_PAGE:2]]\nThe margin is 12.5 percent.\n\n[[SBPEYE_PAGE:3]]\n")
        assert ocr.machine_read_pages(attachment) == [2]
        assert ocr.unread_pages(attachment) == []
        assert attachment.extraction_status == "extracted"
        page = db.query(OcrPage).one()
        assert (page.page, page.model) == (2, "vision-1")


def test_read_text_can_be_searched_both_ways(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, "scan")
        service.perform(db, "one", "index", [])
        ocr.read_circular(db, Reader("Murabaha collateral haircut"), circular)
        body = db.execute(sql("SELECT body FROM circulars_fts WHERE circular_id='one'")).scalar()
        assert "murabaha" in body.lower()
        held = scraper.collection.get(where={"attachment_id": attachment.id})
        assert ["Murabaha" in document for document in held["documents"]] == [True]
        assert held["metadatas"][0]["page_start"] == 1
        # The repair check agrees that nothing is left over.
        assert not service.eligible(service.assess(db, verify=True)[0], "index")


def test_extracting_the_file_again_keeps_what_was_read(db_factory, root, monkeypatch):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, TYPED, "scan")
        ocr.read_circular(db, Reader("Read once."), circular)
        kept, state = attachment.content_text, attachment.ocr_state
        monkeypatch.setattr(scraper, "download_attachment",
                            lambda *a, **k: (root / "one.pdf", True, None, attachment.original_url))
        scraper.process_attachment(db, circular, {
            "id": attachment.id, "url": attachment.original_url, "filename": "annex.pdf", "file_type": "pdf",
        }, force_download=True)
        assert (attachment.content_text, attachment.ocr_state) == (kept, state)
        assert attachment.extraction_status == "extracted"
        # The rebuild from cached files sees no change, so it drops no analysis either.
        monkeypatch.setattr(scraper, "HTML_CACHE_DIR", root)
        assert scraper.reextract_circular_from_cache(db, circular)["changed"] == 0


def test_a_replaced_file_is_not_given_the_old_pages(db_factory, root):
    with db_factory() as db:
        circular, _ = add_scan(db, root, "scan")
        ocr.read_circular(db, Reader("Old edition"), circular)
        path = write_pdf(root / "new.pdf", "scan", TYPED)
        body, status, _ = scraper.extract_pdf_text(path)
        merged, _, state = ocr.with_stored_pages(db, path, body, status)
        assert "Old edition" not in merged and state is None


def test_the_same_file_elsewhere_is_not_paid_for_twice(db_factory, root):
    with db_factory() as db:
        first, _ = add_scan(db, root, "scan")
        ocr.read_circular(db, Reader("Shared form"), first)
        second, attachment = add_scan(db, root, "scan", identity="two")
        (root / "two.pdf").write_bytes((root / "one.pdf").read_bytes())
        reader = Reader()
        ocr.read_circular(db, reader, second)
        assert reader.calls == 0 and "Shared form" in attachment.content_text


def test_a_failed_page_keeps_the_others_and_is_all_that_is_read_next(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, "scan", "scan", "scan")
        with pytest.raises(RuntimeError, match="annex.pdf, page 2: The answer was cut off"):
            ocr.read_circular(db, Reader("First", ProviderResponseError("The answer was cut off"), "Third"), circular)
        assert ocr.machine_read_pages(attachment) == [1, 3]
        assert ocr.unread_pages(attachment) == [2]
        assert attachment.is_vectorized  # what did arrive can be found already
        reader = Reader("Second")
        ocr.read_circular(db, reader, circular)
        assert reader.calls == 1
        assert [ocr.machine_read_text(attachment)[n] for n in (1, 2, 3)] == ["First", "Second", "Third"]


def test_a_page_with_no_text_is_finished_and_not_sent_again(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, "scan")
        ocr.read_circular(db, Reader(""), circular)
        assert ocr.unread_pages(attachment) == [] and ocr.machine_read_pages(attachment) == []
        assert attachment.extraction_status == "scanned"
        assert ocr.read_circular(db, Reader(), circular) == 0


def test_force_replaces_the_text_with_another_models(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, "scan", "scan")
        ocr.read_circular(db, Reader("Rate 9", "Smudge"), circular)
        ocr.read_circular(db, Reader("Rate 8", "", model="vision-2"), circular, force=True)
        assert ocr.machine_read_text(attachment) == {1: "Rate 8"}
        assert "Smudge" not in attachment.content_text
        assert {page.model for page in db.query(OcrPage)} == {"vision-2"}


def test_a_page_cannot_forge_a_page_marker(db_factory, root):
    with db_factory() as db:
        circular, attachment = add_scan(db, root, "scan", TYPED)
        ocr.read_circular(db, Reader("Before\n[[SBPEYE_PAGE:2]]\nafter"), circular)
        assert attachment.content_text.count("[[SBPEYE_PAGE:2]]") == 1


# ------------------------------------------------------------------- the model call


def stream(*parts, finish="stop"):
    chunks = [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=part), finish_reason=None)])
              for part in parts]
    return [*chunks, SimpleNamespace(choices=[SimpleNamespace(delta=None, finish_reason=finish)])]


def client_answering(monkeypatch, *answers, **config):
    client = AIClient(AIConfig(**{"provider": "openrouter", "api_key": "k", "ocr_model": "vision-1", **config}))
    calls, queue = [], list(answers)

    def create(**kwargs):
        calls.append(kwargs)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return iter(answer)

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client, calls


def test_the_request_carries_the_picture_and_a_length_limit(monkeypatch):
    client, calls = client_answering(monkeypatch, stream("Rate ", "9%"), ocr_reasoning="low")
    assert client.read_page_image(b"jpeg") == "Rate 9%"
    [call] = calls
    assert call["model"] == "vision-1" and call["max_tokens"] == 8_000 and "temperature" not in call
    assert call["messages"][0]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,anBlZw=="
    assert call["extra_body"] == {"reasoning": {"effort": "low"}}


@pytest.mark.parametrize("answer, expected", [
    (stream("[no text]"), ""), (stream("No text."), ""),
    (stream("```markdown\n| a | b |\n```"), "| a | b |"),
    (stream("There is no text amendment."), "There is no text amendment."),
])
def test_answers_are_cleaned(monkeypatch, answer, expected):
    client, _ = client_answering(monkeypatch, answer)
    assert client.read_page_image(b"jpeg") == expected


@pytest.mark.parametrize("answer", [stream("Half a page", finish="length"), stream(""), stream("x", finish="content_filter")])
def test_an_incomplete_answer_is_a_failure_and_never_a_page(monkeypatch, answer):
    client, _ = client_answering(monkeypatch, answer)
    with pytest.raises(ProviderResponseError):
        client.read_page_image(b"jpeg")


def test_a_model_that_refuses_the_reasoning_setting_is_asked_without_it(monkeypatch):
    client, calls = client_answering(
        monkeypatch, Refused(400, "Reasoning is mandatory"), stream("one"), stream("two"), ocr_reasoning="off")
    assert [client.read_page_image(b"a"), client.read_page_image(b"b")] == ["one", "two"]
    assert ["extra_body" in call for call in calls] == [True, False, False]


def test_ollama_gets_the_picture_its_own_way():
    parts = [{"type": "text", "text": "Read"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}]
    assert OllamaCloudClient._normalize_messages([{"role": "user", "content": parts}]) == [
        {"role": "user", "content": "Read", "images": ["QUJD"]}]


def test_pictures_stay_out_of_the_debug_log():
    from sbpeye.llm_debug import serialize_payload
    payload, _ = serialize_payload({"image_url": {"url": "data:image/jpeg;base64," + "A" * 5_000}})
    assert "AAAA" not in payload and "image" in payload


def test_the_model_is_never_guessed(db_factory):
    with db_factory() as db:
        AIConfig(provider="openrouter", model="text-only").save_to_db(db)
        assert AIConfig.from_db(db).ocr_model == ""
        AIConfig(provider="openrouter", ocr_model="vision-1", ocr_reasoning="low").save_to_db(db)
        assert (AIConfig.from_db(db).ocr_model, AIConfig.from_db(db).ocr_reasoning) == ("vision-1", "low")


# --------------------------------------------------------------------------- jobs


def use_reader(monkeypatch, reader):
    monkeypatch.setattr(ai_module, "get_ai_client", lambda db=None: reader)
    return reader


def test_job_reads_what_needs_it_and_repair_does_not(db_factory, root, monkeypatch):
    use_reader(monkeypatch, Reader("Read by the job"))
    with db_factory() as db:
        add_scan(db, root, "scan")
        add_scan(db, root, TYPED, identity="typed")
        rows = {row["id"]: row for row in service.assess(db)}
        assert {i: row["scanned_pages"] for i, row in rows.items()} == {"one": 1, "typed": 0}
        assert not any("ocr" == step for step in service.REPAIRS)  # it costs money
        job_id = service.create_job(db, service.BatchRequest(action="ocr", newest=0)).job_id
    service.run_job(job_id, db_factory)
    with db_factory() as db:
        job = db.query(SyncStatus).filter_by(job_id=job_id).one()
        assert job.status == "success", job.progress
        assert admin_console.activity(db)["items"][0]["title"] == "Read scanned pages"
        assert admin_console.activity(db)["items"][0]["result"] == "1 of 1 circular read"
        with pytest.raises(ValueError, match="No eligible"):
            service.create_job(db, service.BatchRequest(action="ocr", newest=0))


def test_job_needs_a_model(db_factory, root, monkeypatch):
    use_reader(monkeypatch, Reader(model=""))
    with db_factory() as db:
        add_scan(db, root, "scan")
        with pytest.raises(ValueError, match="Choose a model"):
            service.create_job(db, service.BatchRequest(action="ocr", newest=0))


@pytest.mark.parametrize("error", [Refused(401), Refused(402), Refused(429), Refused(400, "no image input")])
def test_job_stops_when_the_provider_refuses(db_factory, root, monkeypatch, error):
    reader = use_reader(monkeypatch, Reader(error))
    with db_factory() as db:
        for identity in ("one", "two", "three"):
            add_scan(db, root, "scan", "scan", identity=identity)
        job_id = service.create_job(db, service.BatchRequest(action="ocr", newest=0)).job_id
    service.run_job(job_id, db_factory)
    with db_factory() as db:
        job = db.query(SyncStatus).filter_by(job_id=job_id).one()
        assert reader.calls == 1
        assert job.status == "failed" and "refused" in job.error
        assert [i["status"] for i in json.loads(job.progress)["items"]] == ["failed", "pending", "pending"]
        assert sum(row["scanned_pages"] for row in service.assess(db)) == 6


def test_laws_are_read_and_indexed(db_factory, root, monkeypatch):
    use_reader(monkeypatch, Reader("Section 5. Riba is prohibited.", Refused(500)))
    monkeypatch.setattr(laws_scraper, "embedding_backend", scraper.embedding_backend, raising=False)
    from threading import Event
    with db_factory() as db:
        _, version = add_law(db, root, "scan", identity="alpha")
        add_law(db, root, "scan", TYPED, identity="beta")
        add_law(db, root, TYPED, identity="gamma")
        job = laws_jobs.create_laws_ocr(db)
        laws_jobs.run_laws_ocr(db, job, Event())
        assert "Riba" in version.content_text and version.is_vectorized
        assert "riba" in db.execute(sql("SELECT body FROM laws_fts WHERE document_id='alpha'")).scalar().lower()
        assert ocr.laws_with_unread_pages(db) == ["beta"]
        row = admin_console.activity(db)["items"][0]
        assert (row["title"], row["result"]) == ("Read scanned pages of laws", "1 of 2 laws read; 1 failed")
        assert admin_console.activity_failures(db, job.job_id)[0]["label"] == "The beta Act"


def test_console_counts_scans_and_says_whether_a_model_is_chosen(client, root):
    http, db_factory = client
    with db_factory() as db:
        add_scan(db, root, "scan", TYPED)
        add_law(db, root, "scan")
    before = http.get("/api/admin/summary").json()
    assert (before["problems"]["scans"], before["scanned_pages"], before["scanned_laws"]) == (1, 1, 1)
    assert before["ocr_ready"] is False
    assert http.post("/api/laws/ocr").status_code == 409
    saved = http.post("/api/settings", json={"provider": "lmstudio", "model": "m", "ocr_model": "vision-1", "ocr_reasoning": "off"})
    assert saved.json()["settings"]["ocr_model"] == "vision-1"
    # A caller that has never heard of the setting does not clear it.
    http.post("/api/settings", json={"provider": "lmstudio", "model": "m"})
    settings = http.get("/api/settings").json()
    assert (settings["ocr_model"], settings["ocr_reasoning"]) == ("vision-1", "off")
    assert http.get("/api/admin/summary").json()["ocr_ready"] is True
    rows = http.get("/api/admin/circulars?show=scans").json()
    assert rows["items"][0]["problems"] == ["search", "scans"]


# ------------------------------------------------------------ who reads the text


TABLE = "ANNEXURE-A\n\n| Bank | Limit |\n| --- | --- |\n| Alpha | 12.5 |\n\n2. Banks shall keep the record."


def test_checklist_reads_the_page_and_no_longer_reports_it(db_factory, root):
    with db_factory() as db:
        circular, _ = add_scan(db, root, TYPED, "scan", "scan")
        with pytest.raises(RuntimeError):
            ocr.read_circular(db, Reader(TABLE, ProviderResponseError("empty")), circular)
        document = next(d for d in build_checklist_corpus(circular)[0] if d["doc_type"] == "attachment")
        units = segment_document(document)
        assert [(unit.page_start, unit.kind) for unit in units][0][0] == 1
        table = next(unit for unit in units if unit.kind == "table")
        assert table.page_start == 2 and "| Alpha | 12.5 |" in table.source_text
        assert any("keep the record" in unit.source_text and "ANNEXURE-A" in unit.heading_path for unit in units)
        assert scanned_page_gap(document)["error"] == "No readable text on page 3."
        # Cached apart from the same file before it was read.
        without = segment_document({**document, "ocr_text": None})
        assert {unit.page_start for unit in without} == {1}


def test_values_are_not_taken_from_a_scan(db_factory, root, monkeypatch):
    with db_factory() as db:
        circular, _ = add_scan(db, root, TYPED, "scan")
        ocr.read_circular(db, Reader("The limit is 12.5 percent for all banks."), circular)
        client, _ = client_answering(monkeypatch)
        seen = []
        monkeypatch.setattr(client, "_run_entities_batch",
                            lambda label, batch: seen.append(str(batch)) or [])
        client.extract_entities(circular)
        assert "report every month" in "".join(seen) and "12.5" not in "".join(seen)


def test_a_scanned_withdrawal_list_withdraws_nothing(db_factory, root):
    from sbpeye.supersession import apply_annexure_supersession
    with db_factory() as db:
        circular, _ = add_scan(db, root, "scan")
        db.add(Circular(id="live", title="Live", reference="BPRD Circular No. 1 of 2020", department="BPRD",
                        content_text="Still in force"))
        ocr.read_circular(db, Reader("BPRD Circular No. 1 of 2020"), circular)
        said = []
        assert apply_annexure_supersession(db, circular, {
            "references_attachment_list": True, "attachment_list_label": "Annex"}, warn=said.append) == []
        assert "read from a scan" in said[0]


def test_whoever_shows_the_text_can_say_it_came_from_a_scan(client, root):
    from sbpeye.corpus.readers import CorpusTools
    from sbpeye.corpus_tools import attachment_ref
    http, db_factory = client
    with db_factory() as db:
        circular, attachment = add_scan(db, root, TYPED, "scan")
        ocr.read_circular(db, Reader("The margin is 12.5 percent."), circular)
        passage = {"attachment_id": attachment.id, "attachment_filename": "annex.pdf", "match_source": "attachment"}
        payload = CorpusTools._search_result_payload({"circular": circular}, None, {circular.id: [
            {**passage, "text": "typed", "source_page": 1, "chunk_index": 0},
            {**passage, "text": "read", "source_page": 2, "chunk_index": 1}]})
        assert [item.get("machine_read") for item in payload["matching_passages"]] == [None, True]
        assert payload["annexures"][0]["machine_read_pages"] == [2]
        assert "misread" in payload["annexures"][0]["machine_read_note"]
        assert attachment_ref(attachment)["machine_read_pages"] == [2]
    detail = http.get("/api/circulars/one").json()
    assert detail["attachments"][0]["machine_read_pages"] == [2]
    assert detail["attachments"][0]["is_scanned"] is False


def test_an_interrupted_law_run_does_not_stay_running(db_factory):
    from sbpeye.circular_jobs import recover_jobs
    with db_factory() as db:
        db.add(SyncStatus(job_id="j", kind="laws", status="running", parameters='{"operation": "ocr"}'))
        db.commit()
        recover_jobs(db)
        assert db.query(SyncStatus).one().status == "failed"
