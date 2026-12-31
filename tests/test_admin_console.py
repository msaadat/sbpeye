"""The console's four screens: one summary, one circular list, one list of jobs.

Most of these pin a reading the old console got wrong: a cancelled job shown as failed, a
batch listed twice, an index called healthy while its store was empty.
"""

import json
import threading
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from sbpeye import admin_console, admin_maintenance, circular_jobs, main
from sbpeye.mirror_models import MirrorAudit, MirrorGap
from sbpeye.mirror_types import AuditRequest, BackfillRequest
from sbpeye.models import AIGenerationJob, Circular, RegDocument, Settings, SyncStatus
from sbpeye.sync_schedule import Schedule, load_schedule, save_schedule

from conftest import make_circular, sign_in, sign_out


@pytest.fixture(autouse=True)
def no_sbp(monkeypatch):
    """No test here may look at the live listing."""
    monkeypatch.setattr(main, "_run_remote_circular_check", lambda: None)
    monkeypatch.setattr(main, "_REMOTE_CIRCULAR_CHECK_CACHE", None)
    monkeypatch.setattr(main, "_REMOTE_CIRCULAR_CHECK_RUNNING", False)


def _add(db, identity, **values):
    db.add(make_circular(identity, attachments_scanned_at=datetime(2026, 1, 1), **values))


def _gap(identity, status="pending", **values):
    descriptor = {"title": identity, "url": f"https://www.sbp.org.pk/{identity}.htm", "reference": None}
    return MirrorGap(id=identity, descriptor=json.dumps(descriptor), variants=json.dumps([descriptor]), status=status,
                     eligible=True, attempts=0, failures_since_requeue=0, first_seen_at=datetime(2026, 1, 1), **values)


def _remote(monkeypatch, ids, more=False):
    monkeypatch.setattr(main, "_REMOTE_CIRCULAR_CHECK_CACHE", {
        "remote_check_status": "new_available" if ids else "fresh", "remote_checked_at": "2026-01-01T04:00:00",
        "remote_new_count": len(ids), "remote_newest": None, "remote_error": None,
        "_missing_ids": ids, "_more": more, "_expires_at": datetime.utcnow() + timedelta(hours=1)})


# --------------------------------------------------------------------------- reads


def test_every_console_read_is_admin_only(client):
    http, factory = client
    paths = ["summary", "circulars", "activity", "activity/running", "failed-downloads", "schedule"]
    for path in paths:
        assert http.get(f"/api/admin/{path}").status_code == 200, path
    sign_out(http)
    sign_in(http, factory)
    writes = ["circulars/sync/check", "circulars/sync/schedule", "laws/sync",
              "circulars/jobs/x/cancel", "circulars/maintenance/jobs/x/retry"]
    assert {http.get(f"/api/admin/{path}").status_code for path in paths} == {403}
    assert {http.post(f"/api/{path}", json={}).status_code for path in writes} == {403}


def test_home_counts_and_the_list_behind_them_agree(client):
    http, factory = client
    with factory() as db:
        _add(db, "bare", title="Prudential Regulations", department="BPRD")
        _add(db, "summarised", title="Foreign Exchange", department="EPD", summary="Done")
        db.add(make_circular("unscanned", title="Cash", department="EPD"))
        _add(db, "empty", title="No text", content_text="")
        db.commit()
    counts = http.get("/api/admin/summary").json()["problems"]
    assert counts["attachments"] == 1 and counts["body"] == 1 and counts["no_summary"] == 2
    for name, count in counts.items():
        listed = http.get("/api/admin/circulars", params={"show": name}).json()
        assert listed["total"] == len(listed["items"]) == count == listed["counts"][name], name

    found = http.get("/api/admin/circulars", params={"q": "exchange foreign", "department": "EPD"}).json()
    assert [row["id"] for row in found["items"]] == ["summarised"]
    assert found["items"][0]["ai_done"] == 1 and found["items"][0]["ai_total"] == 5
    page = http.get("/api/admin/circulars", params={"per_page": 3, "page": 2}).json()
    assert page["total"] == 4 and len(page["items"]) == 1
    assert http.get("/api/admin/circulars", params={"show": "nonsense"}).status_code == 422


def test_an_empty_vector_store_is_not_reported_as_indexed(db_factory):
    from sbpeye.database import collection
    from sbpeye.inventory.ledger import record_source
    from sbpeye.search import index_circular_fts
    with db_factory() as db:
        _add(db, "one")
        db.commit()
        circular = db.get(Circular, "one")
        index_circular_fts(db, circular)
        record_source(db, source_kind="circular", source_id="one", logical_kind="circular",
                      logical_document_id="one", text=circular.content_text, indexed_chunks=1)
        db.commit()
        # The ledger says "indexed" and there is not one vector in the store.
        summary = admin_console.summary(db, db)
        assert summary["problems"]["search"] == 1 and summary["search_state"] == "empty"
        collection.add(ids=["one__chunk_0"], documents=["Circular body text"], metadatas=[{"circular_id": "one"}])
        assert admin_console.summary(db, db)["problems"]["search"] == 0


def test_repairing_one_circular_does_not_vouch_for_the_rest(db_factory):
    from sbpeye.database import collection
    from sbpeye.inventory.ledger import record_source
    from sbpeye.search import index_circular_fts
    with db_factory() as db:
        for identity in ("one", "two"):
            _add(db, identity)
            db.commit()
            circular = db.get(Circular, identity)
            index_circular_fts(db, circular)
            record_source(db, source_kind="circular", source_id=identity, logical_kind="circular",
                          logical_document_id=identity, text=circular.content_text, indexed_chunks=1)
        db.commit()
        # The store is no longer empty, but it holds only one of the two it is said to.
        collection.add(ids=["one__chunk_0"], documents=["Circular body text"], metadatas=[{"circular_id": "one"}])
        listed = admin_console.circular_list(db, show="search")
        assert [row["id"] for row in listed["items"]] == ["two"]
        assert admin_console.summary(db, db)["search_state"] == "outdated"


def test_new_on_sbp_counts_a_circular_known_two_ways_once(client, monkeypatch):
    http, factory = client
    with factory() as db:
        _add(db, "held")
        db.add_all([_gap("both"), _gap("gap-only", status="failed", last_error="404"),
                    _gap("not-wanted", status="skipped")])
        db.commit()
    _remote(monkeypatch, ["both", "listed-only", "held", "not-wanted"], more=True)
    sbp = http.get("/api/admin/summary").json()["sbp"]
    assert sbp["count"] == 3 and sbp["more"] is True and sbp["state"] == "ok"
    assert [row["id"] for row in http.get("/api/admin/failed-downloads").json()["items"]] == ["gap-only"]


def test_a_check_that_has_not_finished_is_not_zero_new(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(main.maintenance, "start_thread", lambda worker: True)
    assert http.get("/api/admin/summary").json()["sbp"]["state"] == "checking"
    _remote(monkeypatch, [])
    assert http.get("/api/admin/summary").json()["sbp"]["state"] == "ok"
    assert http.post("/api/circulars/sync/check").json()["state"] == "checking"


# ------------------------------------------------------------------------ activity


def _batch(job_id, status, items, action="attachments", features=(), **values):
    return SyncStatus(job_id=job_id, kind="circulars", status=status,
                      parameters=json.dumps({"operation": "maintenance", "action": action, "features": list(features)}),
                      progress=json.dumps({"items": items}), **values)


def test_each_run_is_listed_once(client):
    http, factory = client
    start = datetime(2026, 1, 1, 9)
    with factory() as db:
        _add(db, "one")
        db.add(_batch("batch", "success", [{"id": "one", "feature": "summary", "status": "completed"}],
                      action="ai", features=["summary"], processed_count=1, error_count=0,
                      started_at=start, completed_at=start + timedelta(minutes=5)))
        # Written by the batch, so already in its row.
        db.add(AIGenerationJob(id="part", circular_id="one", feature="summary", status="succeeded",
                               created_at=start + timedelta(minutes=1)))
        # Someone pressed Generate on the circular's page.
        db.add(AIGenerationJob(id="single", circular_id="one", feature="tags", status="failed",
                               created_at=start + timedelta(minutes=2), error="No provider"))
        db.add(MirrorAudit(id="check", status="success", started_at=start + timedelta(hours=1), parameters="{}",
                           distinct_total=10, counts=json.dumps({"missing": 1}), completed_at=start + timedelta(hours=2)))
        db.commit()
    rows = http.get("/api/admin/activity").json()["items"]
    assert [row["id"] for row in rows] == ["check", "single", "batch"]
    assert rows[0]["result"] == "10 listed on SBP; 1 missing circular found"
    assert rows[1]["error"] == "No provider" and rows[2]["result"] == "1 of 1 analyses written"
    assert http.get("/api/admin/activity?limit=2").json()["more"] is True


def test_failures_say_which_document_and_why(client):
    http, factory = client
    with factory() as db:
        _add(db, "one", reference="BPRD Circular No. 1")
        db.add(_batch("batch", "failed", [{"id": "one", "status": "failed", "error": "SBP unavailable"}],
                      processed_count=0, error_count=1, started_at=datetime(2026, 1, 1)))
        db.commit()
    row = http.get("/api/admin/activity").json()["items"][0]
    assert row["failed"] == 1 and row["retry"] == "job" and row["result"] == "0 of 1 circular fixed; 1 failed"
    assert http.get("/api/admin/activity/batch/failures").json()["items"] == [
        {"id": "one", "label": "BPRD Circular No. 1", "feature": None, "error": "SBP unavailable"}]
    assert http.get("/api/admin/activity/unknown/failures").status_code == 404


def test_retry_starts_a_job_for_only_the_failures(client, monkeypatch):
    http, factory = client
    monkeypatch.setattr(circular_jobs, "preflight", lambda db: None)
    monkeypatch.setattr(main.maintenance, "start_thread", lambda worker: True)
    with factory() as db:
        db.add_all([make_circular("one"), make_circular("two")])
        db.add(_batch("batch", "failed", [{"id": "one", "status": "completed"}, {"id": "two", "status": "failed"}]))
        db.add(_batch("clean", "success", [{"id": "one", "status": "completed"}]))
        db.commit()
    assert http.post("/api/circulars/maintenance/jobs/clean/retry").status_code == 409
    try:
        response = http.post("/api/circulars/maintenance/jobs/batch/retry")
        assert response.status_code == 202, response.text
    finally:
        main._CIRCULAR_SYNC_LOCK.release()
    with factory() as db:
        assert json.loads(db.query(SyncStatus).filter_by(job_id=response.json()["job_id"]).one().selection) == ["two"]


# ------------------------------------------------------------- stopping and counting


def test_a_cancelled_batch_is_cancelled_not_failed(db_factory, monkeypatch):
    monkeypatch.setattr(circular_jobs, "preflight", lambda db: None)
    with db_factory() as db:
        db.add_all([make_circular("one"), make_circular("two")])
        db.commit()
        job_id = admin_maintenance.create_job(
            db, admin_maintenance.BatchRequest(action="attachments", ids=["one", "two"])).job_id
    monkeypatch.setattr(admin_maintenance, "perform", lambda *args: admin_maintenance.cancel_job(job_id))
    admin_maintenance.run_job(job_id, db_factory)
    with db_factory() as db:
        assert db.query(SyncStatus).filter_by(job_id=job_id).one().status == "cancelled"
        row = admin_console.activity(db)["items"][0]
        assert row["result"] == "Cancelled. 1 of 2 circulars fixed" and not row["can_cancel"]


def test_a_cancelled_backfill_is_cancelled_not_failed(db_factory, monkeypatch):
    monkeypatch.setattr(circular_jobs, "preflight", lambda db: None)
    request = BackfillRequest()
    with db_factory() as db:
        db.add(_gap("one"))
        db.commit()
        job_id, _ = circular_jobs.create_backfill(db, request)
    circular_jobs.cancel_job(job_id)
    circular_jobs.run_backfill(job_id, request, db_factory)
    with db_factory() as db:
        assert db.query(SyncStatus).filter_by(job_id=job_id).one().status == "cancelled"
        assert db.get(MirrorGap, "one").status == "pending"


def test_a_cancelled_full_check_publishes_nothing(db_factory, monkeypatch):
    def crawl(request, fetch, progress, baseline):
        circular_jobs.cancel_job("check")
        return {"status": "partial", "entries": [{"title": "New", "url": "https://www.sbp.org.pk/new.htm"}],
                "diagnostics": [], "pages_total": 2}
    monkeypatch.setattr(circular_jobs, "crawl_listing", crawl)
    with db_factory() as db:
        db.add(MirrorAudit(id="check", status="queued", started_at=datetime(2026, 1, 1), parameters="{}"))
        db.commit()
    circular_jobs.run_audit("check", AuditRequest(), db_factory)
    with db_factory() as db:
        audit = db.get(MirrorAudit, "check")
        assert audit.status == "cancelled" and audit.error is None
        assert db.query(MirrorGap).count() == 0


def test_cancel_reaches_any_running_job(client):
    http, factory = client
    with factory() as db:
        db.add_all([SyncStatus(job_id="sync", kind="circulars", status="running"),
                    SyncStatus(job_id="elsewhere", kind="laws", status="running"),
                    SyncStatus(job_id="done", kind="laws", status="success")])
        db.commit()
        db.query(SyncStatus).filter_by(job_id="elsewhere").update({"status": "success"})
        assert admin_console.running(db)["cancelling"] is False
        db.rollback()
    event = circular_jobs.cancel_event("sync")
    try:
        assert http.post("/api/circulars/jobs/sync/cancel").json()["status"] == "cancelling"
        assert event.is_set()
        with factory() as db:
            db.query(SyncStatus).filter_by(job_id="elsewhere").update({"status": "success"})
            # A page opened now must not offer Cancel as if nothing had been asked.
            assert admin_console.running(db)["cancelling"] is True
            db.rollback()
    finally:
        circular_jobs.release("sync")
    # Running in another process (the CLI): there is no signal to send.
    assert http.post("/api/circulars/jobs/elsewhere/cancel").status_code == 409
    assert http.post("/api/circulars/jobs/done/cancel").json()["status"] == "success"
    assert http.post("/api/circulars/jobs/unknown/cancel").status_code == 404


@pytest.fixture
def scraper(db_factory, monkeypatch):
    """The real circular sync with only the network and the per-circular fetch replaced."""
    from sbpeye import database
    from sbpeye.scraper import circulars
    fetched = []

    def process(db, title, url, reference="", outcome=None, **_):
        fetched.append(title)
        if title == "broken":
            raise RuntimeError("404")
        circular = make_circular(circulars.circular_identity(reference, url), title=title, url=url, reference=reference)
        db.add(circular)
        db.commit()
        outcome.update(body="ready", fts="ready", vector="ready")
        return circular

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(circular_jobs, "preflight", lambda db: None)
    monkeypatch.setattr(circulars, "process_circular", process)
    monkeypatch.setattr(circulars, "discover_circulars", lambda **_: [
        {"title": name, "url": f"https://www.sbp.org.pk/{name}.htm", "department": "BPRD", "reference": ""}
        for name in ("listed", "second")])
    return SimpleNamespace(run=circulars.scrape_circulars, fetched=fetched, identity=circulars.circular_identity)


def test_download_fetches_known_gaps_as_well(db_factory, scraper):
    with db_factory() as db:
        db.add(SyncStatus(job_id="run", status="running"))
        for name in ("old", "broken", "listed"):
            gap = _gap(name)
            gap.id = scraper.identity(None, f"https://www.sbp.org.pk/{name}.htm")
            db.add(gap)
        db.commit()
        plain = scraper.run(db, workers=1, run_id="run")
        assert sorted(scraper.fetched) == ["listed", "second"] and plain["processed"] == 2
        scraper.fetched.clear()
        result = scraper.run(db, workers=1, run_id="run", include_gaps=True)
        # Each gap once: "listed" was resolved by the first run.
        assert sorted(scraper.fetched) == ["broken", "old"]
        assert result["processed"] == 1 and result["errors"] == 1
        assert json.loads(db.query(SyncStatus).filter_by(job_id="run").one().progress)["total"] == 2
    circular_jobs.release("run")


def test_a_stopped_sync_leaves_the_rest_for_next_time(db_factory, scraper, monkeypatch):
    from sbpeye.scraper import circulars
    process = circulars.process_circular

    def stop_after_one(*args, **kwargs):
        circular_jobs.cancel_job("run")
        return process(*args, **kwargs)

    monkeypatch.setattr(circulars, "process_circular", stop_after_one)
    with db_factory() as db:
        result = scraper.run(db, workers=1, run_id="run")
        assert (result["processed"], result["unstarted"], result["errors"]) == (1, 1, 0)
        assert db.query(MirrorGap).count() == 0
    circular_jobs.release("run")


def test_a_stopped_sync_is_recorded_as_cancelled(db_factory, monkeypatch):
    monkeypatch.setattr(main, "SessionLocal", db_factory)
    monkeypatch.setattr(main, "scrape_circulars", lambda db, run_id, **_: circular_jobs.cancel_job(run_id) and {})
    monkeypatch.setattr(main, "run_sync_generation", lambda *a: pytest.fail("cancelled"))
    with db_factory() as db:
        db.add(SyncStatus(job_id="run", kind="circulars", status="queued"))
        db.commit()
    main._CIRCULAR_SYNC_LOCK.acquire()
    main._run_circular_sync("run", {"llm_features": ["summary"]})
    with db_factory() as db:
        assert db.query(SyncStatus).one().status == "cancelled"
    assert not main._CIRCULAR_SYNC_LOCK.locked()


# -------------------------------------------------------------- server-side selection


def test_newest_takes_the_newest_that_need_it(db_factory, monkeypatch):
    monkeypatch.setattr(circular_jobs, "preflight", lambda db: None)
    with db_factory() as db:
        for year, name in enumerate(("oldest", "older", "newer", "newest"), start=2020):
            db.add(make_circular(name, date=datetime(year, 1, 1), summary="Done" if name == "newest" else None))
        db.commit()

        def selected(newest):
            job = admin_maintenance.create_job(db, admin_maintenance.BatchRequest(
                action="ai", features=["summary"], newest=newest))
            return json.loads(job.selection)

        assert selected(2) == ["newer", "older"]
        assert selected(0) == ["newer", "older", "oldest"]
    for bad in ({}, {"ids": ["one"], "newest": 5}):
        with pytest.raises(ValueError):
            admin_maintenance.BatchRequest(action="index", **bad)


def test_repair_does_only_what_each_circular_needs(db_factory, monkeypatch):
    done = []
    perform = admin_maintenance.perform

    def record(db, identity, action, features):
        if action == "repair":
            return perform(db, identity, action, features)
        done.append((identity, action))
        if action == "body":
            db.get(Circular, identity).content_text = "Now here"
            db.commit()

    monkeypatch.setattr(admin_maintenance, "perform", record)
    with db_factory() as db:
        _add(db, "no-text", content_text="")
        db.add(make_circular("no-files"))
        db.commit()
        for identity in ("no-text", "no-files"):
            record(db, identity, "repair", [])
    assert done == [("no-text", "body"), ("no-text", "index"), ("no-files", "attachments"), ("no-files", "index")]


# ----------------------------------------------------------------------- schedule


def test_the_saved_schedule_wins_over_the_environment(client, monkeypatch):
    http, factory = client
    monkeypatch.setenv("SBPEYE_CIRCULAR_SYNC_TIME", "07:15")
    assert http.get("/api/admin/schedule").json()["time_of_day"] == "07:15"
    saved = http.post("/api/circulars/sync/schedule", json={"time_of_day": "18:30", "run_ai": True}).json()
    assert saved["time_of_day"] == "18:30" and saved["run_ai"] is True and "T18:30:00+05:00" in saved["next_run"]
    off = http.post("/api/circulars/sync/schedule", json={"time_of_day": "off", "run_ai": False}).json()
    assert off["time_of_day"] == "off" and off["next_run"] is None
    assert http.post("/api/circulars/sync/schedule", json={"time_of_day": "9am", "run_ai": False}).status_code == 400
    with factory() as db:
        assert load_schedule(db) == Schedule(at=None, run_ai=False)
        # A value nobody could have saved from the console falls back rather than stopping the sync.
        db.query(Settings).filter_by(key="circular_sync_time").update({"value": "nine"})
        db.commit()
        assert load_schedule(db).at == time(7, 15)


def test_the_schedule_runs_ai_only_when_asked(db_factory, monkeypatch):
    launched = []
    monkeypatch.setattr(main, "SessionLocal", db_factory)
    monkeypatch.setattr(main, "AppSessionLocal", db_factory)
    monkeypatch.setattr(main, "_launch_circular_sync", lambda db, options, trigger: launched.append(options["llm_features"]))
    main._start_scheduled_circular_sync()
    with db_factory() as db:
        save_schedule(db, Schedule(at=time(9), run_ai=True))
    main._start_scheduled_circular_sync()
    assert launched == [[], ["summary", "tags", "checklist", "relationships", "entities", "consolidation"]]


# ---------------------------------------------------------------------------- laws


def test_the_console_can_check_for_law_updates(client, monkeypatch):
    http, factory = client
    finished = threading.Event()

    def sync(db, step, **options):
        assert step(0, 4) is True
        return {"new_versions": 2, "unchanged": 1, "stubs": 0, "external": 1, "errors": 0}

    def start(worker):
        worker()
        finished.set()
        return True

    monkeypatch.setattr("sbpeye.scraper.laws.sync_laws", sync)
    monkeypatch.setattr(main.maintenance, "start_thread", start)
    assert http.post("/api/laws/sync").status_code == 202
    assert finished.is_set() and not main._CIRCULAR_SYNC_LOCK.locked()
    row = http.get("/api/admin/activity").json()["items"][0]
    assert row["title"] == "Check SBP for law updates" and row["result"] == "2 new editions"

    main._CIRCULAR_SYNC_LOCK.acquire()
    try:
        assert http.post("/api/laws/sync").status_code == 409
    finally:
        main._CIRCULAR_SYNC_LOCK.release()


def test_a_stopped_laws_sync_delists_nothing(db_factory, monkeypatch):
    """The rows after the stop were never seen, which is not the same as SBP removing them."""
    from sbpeye.scraper import laws
    monkeypatch.setattr(laws, "fetch_listing", lambda force=False: [
        {"id": "seen", "title": "Seen", "doc_type": "law", "url": "https://example.com", "route": laws.ROUTE_EXTERNAL}])
    with db_factory() as db:
        db.add(RegDocument(id="later", title="Later", normalized_title="later", doc_type="law"))
        db.commit()
        laws.sync_laws(db, step=lambda done, total: False, skip_indexing=True)
        assert db.get(RegDocument, "later").delisted_at is None
        assert db.get(RegDocument, "seen") is None


def test_a_refusal_because_a_job_is_running_says_so(client):
    http, _ = client
    assert circular_jobs.CIRCULAR_JOB_LOCK.acquire(blocking=False)
    try:
        response = http.post("/api/laws/sync")
    finally:
        circular_jobs.CIRCULAR_JOB_LOCK.release()
    assert response.status_code == 409
    assert response.json()["error"] != "The request could not be completed."
    assert "running" in response.json()["error"]


def test_home_and_content_share_health_until_corpus_changes(db_factory, monkeypatch):
    calls = []
    original = admin_console.assess

    def counted(db):
        calls.append(1)
        return original(db)

    monkeypatch.setattr(admin_console, "assess", counted)
    with db_factory() as db:
        _add(db, "a")
        db.commit()
        assert admin_console.summary(db, db)["problems"]["no_summary"] == 1
    with db_factory() as db:
        assert admin_console.circular_list(db, show="no_summary")["total"] == 1
        assert len(calls) == 1
        db.get(Circular, "a").summary = "done"
        db.commit()
        assert admin_console.circular_list(db, show="no_summary")["total"] == 0
        assert len(calls) == 2
        monkeypatch.setattr(admin_console, "_SNAPSHOT_SECONDS", 0)
        _add(db, "b")
        db.commit()
        assert admin_console.summary(db, db)["circulars"] == 2
        assert admin_console.circular_list(db)["total"] == 2
        assert len(calls) == 4


def test_snapshot_detects_cli_write_in_wal(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sbpeye.database import Base
    import sqlite3

    path = tmp_path / "corpus.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            _add(db, "one")
            db.commit()
            assert admin_console.circular_list(db)["counts"]["no_summary"] == 1
            with sqlite3.connect(path) as other:
                other.execute("UPDATE circulars SET summary='done'")
            other.close()
            assert admin_console.circular_list(db)["counts"]["no_summary"] == 0
    finally:
        engine.dispose()
