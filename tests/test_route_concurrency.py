"""Route handlers that block must not be declared `async def`.

FastAPI runs an `async def` handler *on the event loop* and a plain `def` handler in a
threadpool. So for code that blocks — every SQLAlchemy query in this application, since
the ORM is synchronous — `async def` is not the more concurrent choice, it is the one that
serializes the whole process. Measured through this app: five concurrent 300 ms requests
took 1.50 s and served 1 other request as `async def`, against 0.30 s and 39 as `def`.

This is a *convention* test rather than a behaviour one, and it exists because the
convention had no other home. Every route in the initial commit was `async def` — 34 of 34
— and the one place it was corrected (`search_circulars`, in an embeddings commit) left no
note, so the fix never propagated and later routes kept inheriting the default. A rule
nobody wrote down is a rule that drifts back. See docs/PERFORMANCE_PLAN.md P6.
"""
import ast
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parent.parent / "src" / "sbpeye"
ROUTE_FILES = ["main.py", "auth_routes.py", *sorted((SOURCE_ROOT / "api").glob("*.py"))]
ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}

# Anything that means a database session is in play. A handler holding one is blocking by
# definition here, whatever it goes on to do with it.
SESSION_DEPENDENCIES = ("get_db", "get_app_db", "get_debug_db")


def _is_route(node: ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        func = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            isinstance(func, ast.Attribute)
            and func.attr in ROUTE_METHODS
            and isinstance(func.value, ast.Name)
            and func.value.id in ("app", "router")
        ):
            return True
    return False


def _awaits(node: ast.AsyncFunctionDef) -> bool:
    """A real suspension point anywhere inside, nested scopes included."""
    return any(
        isinstance(child, (ast.Await, ast.AsyncWith, ast.AsyncFor))
        for child in ast.walk(node)
    )


def _takes_a_session(node, source: str) -> bool:
    defaults = [d for d in node.args.defaults + node.args.kw_defaults if d is not None]
    texts = [ast.get_source_segment(source, d) or "" for d in defaults]
    texts += [ast.get_source_segment(source, d) or "" for d in node.decorator_list]
    return any(dep in text for text in texts for dep in SESSION_DEPENDENCIES)


def _offenders():
    for filename in ROUTE_FILES:
        path = SOURCE_ROOT / filename
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.AsyncFunctionDef) or not _is_route(node):
                continue
            # An `async def` that awaits is doing what async is for; leave it be.
            if _awaits(node):
                continue
            if _takes_a_session(node, source):
                yield f"{filename}:{node.lineno} {node.name}"


def test_no_route_holds_a_database_session_on_the_event_loop():
    offenders = sorted(_offenders())
    assert not offenders, (
        "These routes are `async def`, never `await`, and hold a database session — so "
        "their queries run on the event loop and block every other request in the "
        "process for the duration. Drop the `async`; FastAPI will run them in its "
        "threadpool.\n  " + "\n  ".join(offenders)
    )


def test_the_check_can_actually_find_something():
    """Guards the guard: an AST walk that silently matches nothing always passes.

    If `_is_route` stops recognising the decorator — a rename, a new router object, a
    different FastAPI idiom — the test above goes green by finding no routes at all rather
    than by the routes being correct.
    """
    source = "\n".join((SOURCE_ROOT / path).read_text(encoding="utf-8") for path in ROUTE_FILES)
    routes = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and _is_route(node)
    ]
    assert len(routes) > 50, f"only found {len(routes)} routes across API modules — parser drift?"

    # And that the session sniffer still recognises the idiom the routes actually use.
    with_session = [
        node for node in routes
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and _takes_a_session(node, source)
    ]
    assert len(with_session) > 20, (
        f"only {len(with_session)} routes appear to take a session — the dependency "
        "idiom probably changed, which would make the check above vacuous"
    )


def test_targeted_blocking_routes_are_synchronous_handlers():
    """BACKEND_REVIEW.md §3.2: routes doing sync AI, hashing, or file I/O must be `def`."""
    expected_sync = {
        "main.py": {"upload_law"},
        "api/chat.py": {"chat_message", "chat_message_stream"},
        "api/settings.py": {"list_settings_models"},
        "auth_routes.py": {"login", "add_user", "set_my_ai_settings"},
    }
    for filename, names in expected_sync.items():
        source = (SOURCE_ROOT / filename).read_text(encoding="utf-8")
        funcs = {
            node.name: node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and _is_route(node)
        }
        for name in names:
            assert name in funcs, f"{filename}:{name} not found"
            assert isinstance(funcs[name], ast.FunctionDef), (
                f"{filename}:{name} must be a synchronous `def` so blocking work stays off the event loop"
            )


def _wal_file_db(tmp_path, monkeypatch, filename="concurrency.db"):
    """Real file-backed WAL SQLite DB so concurrent worker threads each get their own connection."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    import sbpeye.auth_routes as auth_routes_module
    import sbpeye.main as main_module
    from sbpeye.database import get_app_db, get_db
    from sbpeye.models import AppBase, Base, User
    from conftest import TEST_ADMIN_ID

    db_engine = create_engine(
        f"sqlite:///{tmp_path / filename}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(db_engine, "connect")
    def _wal(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    Base.metadata.create_all(bind=db_engine)
    AppBase.metadata.create_all(bind=db_engine)
    file_factory = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)
    seed = file_factory()
    seed.add(User(id=TEST_ADMIN_ID, email="admin@test.example", password_hash="x", is_admin=1))
    seed.commit()
    seed.close()

    def _override_db():
        s = file_factory()
        try:
            yield s
        finally:
            s.close()

    monkeypatch.setattr("sbpeye.api.chat.AppSessionLocal", file_factory)
    monkeypatch.setattr("sbpeye.api.chat.SessionLocal", file_factory)
    monkeypatch.setattr(main_module, "SessionLocal", file_factory)
    monkeypatch.setattr(auth_routes_module, "AppSessionLocal", file_factory)
    main_module.app.dependency_overrides[get_db] = _override_db
    main_module.app.dependency_overrides[get_app_db] = _override_db
    return db_engine


def test_four_concurrent_slow_chat_calls_do_not_stall_event_loop(client, tmp_path, monkeypatch):
    """BACKEND_REVIEW.md §3.2 & §8: four 250ms sync provider calls must keep a 10ms timer < 50ms."""
    import asyncio
    import time
    import httpx
    import sbpeye.main as main_module

    test_client, _mem_factory = client
    cookie = test_client.cookies.get("sbpeye_session")
    db_engine = _wal_file_db(tmp_path, monkeypatch, "chat_conc.db")

    class _SlowClient:
        config = type("_Cfg", (), {"max_context_tokens": 4000, "provider": "openai", "model": "test"})()
        turn_steps: list = []

        def chat(self, *args, **kwargs):
            time.sleep(0.25)
            return "ok"

        def verify_answer(self, *args, **kwargs):
            return []

    monkeypatch.setattr("sbpeye.api.chat.get_ai_client_for_user", lambda _user: _SlowClient())

    async def run():
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            cookies={"sbpeye_session": cookie},
        ) as ac:
            timer_elapsed = None

            async def timer():
                nonlocal timer_elapsed
                await asyncio.sleep(0.02)  # let requests enter the handler
                t0 = time.monotonic()
                await asyncio.sleep(0.01)
                timer_elapsed = (time.monotonic() - t0) * 1000.0

            t_start = time.monotonic()
            responses, _ = await asyncio.gather(
                asyncio.gather(*[
                    ac.post("/api/chat", json={"message": f"hello {i}"})
                    for i in range(4)
                ]),
                timer(),
            )
            total_ms = (time.monotonic() - t_start) * 1000.0
            return responses, timer_elapsed, total_ms

    try:
        responses, timer_ms, total_ms = asyncio.run(run())
    finally:
        db_engine.dispose()

    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    # Section 8 target: independent 10ms timer fires well under 50ms (was ~1,018ms).
    assert timer_ms < 50.0, f"Event loop blocked! 10ms timer took {timer_ms:.1f}ms"
    # Four 250ms calls should overlap in workers rather than serialize to >= 1000ms.
    assert total_ms < 850.0, f"Chat calls serialized instead of overlapping ({total_ms:.1f}ms)"


def test_slow_stream_setup_settings_models_and_login_keep_event_loop_responsive(client, tmp_path, monkeypatch):
    """Stream setup, provider model listing, and login hashing stay off the event loop."""
    import asyncio
    import time
    import httpx
    import sbpeye.auth_routes as auth_routes_module
    import sbpeye.main as main_module

    test_client, _mem_factory = client
    cookie = test_client.cookies.get("sbpeye_session")
    db_engine = _wal_file_db(tmp_path, monkeypatch, "mixed_conc.db")

    def _slow_auth(db, email, password):
        time.sleep(0.20)
        return None

    def _slow_list_models(self):
        time.sleep(0.20)
        return ["model-a"]

    monkeypatch.setattr(auth_routes_module, "authenticate", _slow_auth)
    monkeypatch.setattr(main_module.AIClient, "list_models", _slow_list_models)

    class _SlowStreamClient:
        config = type("_Cfg", (), {"max_context_tokens": 4000, "provider": "openai", "model": "test"})()
        turn_steps: list = []

        def chat_stream(self, *args, **kwargs):
            time.sleep(0.20)
            yield {"type": "token", "content": "hi"}

        def verify_answer(self, *args, **kwargs):
            return []

    monkeypatch.setattr("sbpeye.api.chat.get_ai_client_for_user", lambda _user: _SlowStreamClient())

    async def run():
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            cookies={"sbpeye_session": cookie},
        ) as ac:
            timer_elapsed = None

            async def timer():
                nonlocal timer_elapsed
                await asyncio.sleep(0.02)
                t0 = time.monotonic()
                await asyncio.sleep(0.01)
                timer_elapsed = (time.monotonic() - t0) * 1000.0

            results, _ = await asyncio.gather(
                asyncio.gather(
                    ac.post("/api/auth/login", json={"email": "x@example.com", "password": "wrong"}),
                    ac.post("/api/settings/models", json={"provider": "openai", "api_key": "k"}),
                    ac.post("/api/chat/stream", json={"message": "stream hi"}),
                ),
                timer(),
            )
            return results, timer_elapsed

    try:
        results, timer_ms = asyncio.run(run())
    finally:
        db_engine.dispose()

    assert results[0].status_code == 401
    assert results[1].status_code == 200 and results[1].json()["models"] == ["model-a"]
    assert results[2].status_code == 200
    assert timer_ms < 50.0, f"Event loop blocked during login/models/stream ({timer_ms:.1f}ms)"
