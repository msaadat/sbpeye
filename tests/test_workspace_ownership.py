"""Workspaces belong to one user each. They were shared until 2027-01, so this also covers
handing out the shared ones at the first start after the change.
"""

from datetime import datetime

import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session

from conftest import TEST_ADMIN_ID, TEST_TESTER_ID, sign_in, sign_out
from sbpeye.api.serializers import _ensure_default_workspace
from sbpeye.auth_routes import claim_shared_workspaces
from sbpeye.database import AppBase, _ensure_app_columns
from sbpeye.models import (
    ChatMessage,
    ChatSession,
    Circular,
    ResearchWorkspace,
    User,
    WorkspaceCircular,
)

ADMIN_DEFAULT_CHAT = f"workspace:{TEST_ADMIN_ID}:default"


@pytest.fixture
def db(db_factory):
    session = db_factory()
    yield session
    session.close()


@pytest.fixture
def admins_workspace(client, db):
    """A workspace of the admin's holding a pin and a conversation; the tester is signed in."""
    http, db_factory = client
    db.add(Circular(id="c1", title="One", url="https://www.sbp.org.pk/c1"))
    db.commit()
    workspace_id = http.post("/api/workspaces", json={"name": "Capital"}).json()["id"]
    http.post(f"/api/workspaces/{workspace_id}/circulars", json={"circular_id": "c1"})
    for session_id in (f"workspace:{TEST_ADMIN_ID}:{workspace_id}", ADMIN_DEFAULT_CHAT):
        assert http.post("/api/chat", json={
            "message": "my private question", "session_id": session_id,
        }).status_code == 200
    sign_out(http)
    sign_in(http, db_factory)
    return workspace_id


def test_each_user_lists_only_their_own(client, admins_workspace):
    http, _ = client
    http.post("/api/workspaces", json={"name": "Mine"})

    assert [w["name"] for w in http.get("/api/workspaces").json()] == ["Default", "Mine"]
    assert [s["title"] for s in http.get("/api/chat/sessions").json()] == ["Default", "Mine"]


def test_another_users_workspace_is_not_found(client, admins_workspace, db):
    http, _ = client
    url = f"/api/workspaces/{admins_workspace}"

    assert http.get(url).status_code == 404
    assert http.patch(url, json={"name": "Taken"}).status_code == 404
    assert http.post(f"{url}/circulars", json={"circular_id": "c1"}).status_code == 404
    assert http.delete(f"{url}/circulars/c1").status_code == 404
    assert http.delete(url).status_code == 404

    kept = db.query(ResearchWorkspace).filter_by(id=admins_workspace).one()
    assert (kept.name, len(kept.pinned_circulars)) == ("Capital", 1)


def test_everyone_has_their_own_default(client, admins_workspace):
    http, db_factory = client
    http.post("/api/workspaces/default/circulars", json={"circular_id": "c1"})
    assert http.get("/api/workspaces/default").json()["pinned_count"] == 1

    db = db_factory()
    admins = _ensure_default_workspace(db, TEST_ADMIN_ID)
    assert admins.pinned_circulars == []
    db.close()


@pytest.mark.parametrize("owner_part", [f"{TEST_ADMIN_ID}:", ""])
def test_another_users_workspace_chat_is_out_of_reach(client, admins_workspace, db, owner_part):
    """Everyone's Default is "default" in a session id, so resolving it is not proof of owning it."""
    http, _ = client
    before = db.query(ChatMessage).count()
    for key in ("default", admins_workspace):
        url = f"/api/chat/sessions/workspace:{owner_part}{key}"
        for response in (http.get(url), http.get(f"{url}/export.md"), http.delete(url)):
            assert "my private question" not in response.text
            # The form without an owner names the asking user's own Default.
            assert response.status_code == (404 if owner_part or key != "default" else 200)
    assert db.query(ChatMessage).count() == before


def test_an_ownerless_id_does_not_open_someone_elses_old_chat(client, db):
    """Conversations from before sign-in kept ids with no owner, and the first admin has them."""
    http, db_factory = client
    db.add(ChatSession(id="workspace:default", user_id=TEST_ADMIN_ID, title="Default"))
    db.add(ChatMessage(id="m", session_id="workspace:default", role="user", content="private"))
    db.commit()
    sign_out(http)
    sign_in(http, db_factory)

    assert http.get("/api/chat/sessions/workspace:default").json()["messages"] == []
    assert "private" not in http.get("/api/chat/sessions/workspace:default/export.md").text
    assert http.delete("/api/chat/sessions/workspace:default").status_code == 200
    assert db.query(ChatMessage).count() == 1


def test_two_first_requests_make_one_default(tmp_path):
    """The second has looked, found none and is about to write when the first commits."""
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    AppBase.metadata.create_all(engine)
    first, second = Session(engine), Session(engine)
    made = []
    event.listen(second, "before_flush",
                 lambda *_: made.append(_ensure_default_workspace(first, "u").id))

    assert _ensure_default_workspace(second, "u").id == made[0]
    assert second.query(ResearchWorkspace).count() == 1
    first.close()
    second.close()


def test_deleting_a_user_takes_their_workspaces(client, admins_workspace, db):
    http, db_factory = client
    http.post("/api/workspaces/default/circulars", json={"circular_id": "c1"})
    sign_out(http)
    sign_in(http, db_factory, user_id="other-admin", email="other@example.com", is_admin=True)

    assert http.delete(f"/api/admin/users/{TEST_TESTER_ID}").status_code == 200
    assert db.query(ResearchWorkspace).filter_by(user_id=TEST_TESTER_ID).count() == 0
    # The admin's own pin is still there.
    assert [pin.workspace_id for pin in db.query(WorkspaceCircular)] == [admins_workspace]


# --------------------------------------------------- handing out the shared ones


THEN = datetime(2026, 5, 1)


def _user(user_id, is_admin=0, day=1):
    return User(id=user_id, email=f"{user_id}@example.com", password_hash="x",
                is_admin=is_admin, created_at=datetime(2026, 1, day))


def _shared(db):
    for workspace_id, name, is_default in (("default", "Default", 1), ("ws", "Capital", 0)):
        db.add(ResearchWorkspace(
            id=workspace_id, name=name, is_default=is_default, search_state='{"q": "car"}',
            created_at=THEN, updated_at=THEN,
            pinned_circulars=[WorkspaceCircular(circular_id="c1", note="keep", added_at=THEN)],
        ))


def test_everyone_keeps_what_they_could_see(db):
    db.add_all([_user("tester", day=1), _user("late-admin", 1, 3), _user("admin", 1, 2)])
    _shared(db)
    for user_id in ("admin", "tester"):
        for key in ("default", "ws"):
            session_id = f"workspace:{user_id}:{key}"
            db.add(ChatSession(id=session_id, user_id=user_id, updated_at=THEN))
            db.add(ChatMessage(id=session_id, session_id=session_id, role="user",
                               content=f"{user_id} {key}"))
    db.commit()

    assert claim_shared_workspaces(db) == 2

    rows = db.query(ResearchWorkspace).all()
    assert sorted((w.user_id, w.name, w.is_default) for w in rows) == sorted(
        (user, name, default) for user in ("admin", "late-admin", "tester")
        for name, default in (("Default", 1), ("Capital", 0)))
    assert {(w.search_state, w.updated_at) for w in rows} == {('{"q": "car"}', THEN)}
    assert {(p.circular_id, p.note) for w in rows for p in w.pinned_circulars} == {("c1", "keep")}
    assert all(len(w.pinned_circulars) == 1 for w in rows)
    # The oldest admin has the originals.
    assert {w.id for w in rows if w.user_id == "admin"} == {"default", "ws"}

    # A conversation went with its workspace, and the Default's kept its id.
    copy = next(w for w in rows if w.user_id == "tester" and not w.is_default)
    said = {m.session_id: m.content for m in db.query(ChatMessage)}
    assert said == {
        "workspace:admin:default": "admin default", "workspace:admin:ws": "admin ws",
        "workspace:tester:default": "tester default",
        f"workspace:tester:{copy.id}": "tester ws",
    }
    assert {s.id for s in db.query(ChatSession)} == set(said)
    assert {s.updated_at for s in db.query(ChatSession)} == {THEN}

    assert claim_shared_workspaces(db) == 0
    assert db.query(ResearchWorkspace).count() == 6


def test_shared_workspaces_wait_for_the_first_user(db):
    _shared(db)
    db.commit()
    assert claim_shared_workspaces(db) == 0
    db.add(_user("admin", 1))
    db.commit()
    assert claim_shared_workspaces(db) == 2


def test_a_shared_default_that_comes_back_does_not_replace_anyones(db):
    db.add_all([_user("admin", 1), _user("tester")])
    db.commit()
    mine = _ensure_default_workspace(db, "admin").id
    _shared(db)
    db.commit()

    claim_shared_workspaces(db)

    defaults = {w.user_id: w.id for w in db.query(ResearchWorkspace).filter_by(is_default=1)}
    assert defaults == {"admin": mine, "tester": "default:tester"}
    assert sorted(w.name for w in db.query(ResearchWorkspace).filter_by(user_id="admin")) == [
        "Capital", "Default", "Default"]
    assert db.get(ResearchWorkspace, "default") is None


def test_an_older_database_gains_the_owner_column(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE research_workspaces (id VARCHAR PRIMARY KEY, name VARCHAR, is_default INTEGER)"))
        conn.execute(text("INSERT INTO research_workspaces VALUES ('default', 'Default', 1)"))
    _ensure_app_columns(engine)
    _ensure_app_columns(engine)
    assert "user_id" in {c["name"] for c in inspect(engine).get_columns("research_workspaces")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT user_id FROM research_workspaces")).scalar() is None
