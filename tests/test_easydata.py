"""EasyData: the API client, signing in for a key, and keeping one that works.

The sign-in runs against a stand-in for SBP's portal built from its real login form and the
labels on its real My Account page. No test reaches SBP.
"""

import json
import logging
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from sbpeye import easydata
from sbpeye.auth import decrypt_secret
from sbpeye.easydata import (
    BotCheck,
    EasyDataClient,
    EasyDataError,
    EasyDataPortal,
    KeyRejected,
    LoginRefused,
    RateLimited,
    SeriesData,
)
from sbpeye.models import EasyDataSeries, EcoDataSeries, Settings
from sbpeye.scraper.homepage_rates import utcnow
from conftest import sign_in

OLD_KEY, NEW_KEY = "A1" * 20, "B2" * 20
KIBOR = "TS_GP_BAM_SIRKIBOR_D.KIBOR0030"
PASSWORD = "pa55 word&<x>"


class _Response:
    def __init__(self, body="", status=200, headers=None, url="https://easydata.sbp.org.pk/apex/f?p=10"):
        self.content, self.status_code = body.encode(), status
        self.headers, self.url = headers or {}, url
        self.text = body


# ------------------------------------------------------------------------------ the API


def _payload(rows, name="6-Months KIBOR"):
    return json.dumps({
        "columns": ["Dataset Name", "Series Key", "Series Name", "Observation Date", "Observation Value",
                    "Unit", "Observation Status", "Status Comments"],
        "rows": [["KIBORs and KIBIDs", KIBOR, name, day, value, "Percent", "Normal", ""] for day, value in rows]})


def test_a_series_is_read_with_its_name_and_unit():
    asked = {}

    def get(url, params, **_):
        asked.update(url=url, **params)
        return _Response(_payload([("2026-12-28", "12.68"), ("2026-12-29", "12.69")]))

    data = EasyDataClient(OLD_KEY, get=get).series(KIBOR, date(2026, 12, 1), date(2026, 12, 31))
    assert data.observations == {date(2026, 12, 28): 12.68, date(2026, 12, 29): 12.69}
    assert (data.name, data.unit) == ("6-Months KIBOR", "Percent")
    assert asked["url"].endswith(f"/series/{KIBOR}/data")
    assert (asked["start_date"], asked["end_date"], asked["api_key"]) == ("2026-12-01", "2026-12-31", OLD_KEY)


def test_sbps_two_kinds_of_broken_json_are_still_read():
    control = _payload([("2026-12-29", "12.69")]).replace("6-Months", "6-\tMonths")
    assert EasyDataClient(OLD_KEY, get=lambda *a, **k: _Response(control)).series(KIBOR, date(2026, 1, 1)).observations

    def get(url, params, **_):
        if params["format"] == "json":
            return _Response(_payload([("2026-12-29", "12.69")]).replace("6-Months", 'the "6" Months'))
        return _Response("Series Name,Observation Date,Observation Value,Unit\nKIBOR,2026-12-29,12.69,Percent\n")

    assert EasyDataClient(OLD_KEY, get=get).series(KIBOR, date(2026, 1, 1)).observations == {date(2026, 12, 29): 12.69}


@pytest.mark.parametrize("response, error", [
    (_Response(status=401), KeyRejected), (_Response(status=429), RateLimited),
    (_Response(status=500), EasyDataError),
    (_Response("<title>Just a moment...</title>", status=403), BotCheck),
])
def test_each_refusal_is_its_own_error(response, error):
    with pytest.raises(error):
        EasyDataClient(OLD_KEY, get=lambda *a, **k: response).series(KIBOR, date(2026, 1, 1))


def test_a_network_failure_never_carries_the_key():
    def get(url, params, **_):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}?api_key={params['api_key']}")

    with pytest.raises(EasyDataError) as caught:
        EasyDataClient(OLD_KEY, get=get).series(KIBOR, date(2026, 1, 1))
    assert OLD_KEY not in str(caught.value)
    assert caught.value.__suppress_context__ and caught.value.__cause__ is None


# --------------------------------------------------------------------------- the portal

LOGIN = """<form action="wwv_flow.accept" id="wwvFlowForm">
<input type="hidden" name="p_flow_id" value="10" id="pFlowId"><input type="hidden" name="p_flow_step_id" value="310">
<input type="hidden" name="p_instance" value="777" id="pInstance">
<input type="hidden" name="p_page_submission_id" value="55"><input type="hidden" name="p_request" value="">
<input type="hidden" name="p_reload_on_submit" value="A"><input type="hidden" value="55" id="pSalt">
<input type="text" id="P310_USERNAME" name="P310_USERNAME" value="">
<input type="password" id="P310_PASSWORD" name="P310_PASSWORD" value="">
<input type="hidden" id="P310_PREVIOUS_PAGE_ID" name="P310_PREVIOUS_PAGE_ID" value="">
<input type="hidden" data-for="P310_PREVIOUS_PAGE_ID" value="checksum">
<input type="hidden" id="pPageFormRegionChecksums" value="[]"><input type="hidden" id="pPageItemsRowVersion" value="">
<input type="hidden" id="pPageItemsProtected" value="protected"></form>"""
# Any page that only has to carry the session: the front page, and where a sign-in lands.
SESSION_PAGE = '<form id="wwvFlowForm"><input type="hidden" name="p_instance" value="777" id="pInstance"></form>'


def _account(key, end, generate="apex.submit({request:'Generate_API_Key',validate:true});"):
    return f"""<form id="wwvFlowForm"><input type="hidden" name="p_instance" value="777" id="pInstance">
<input type="hidden" id="pSalt" value="9"><input type="hidden" id="pPageItemsProtected" value="{'C3' * 20}">
<table><tr><td><dl><dt>Password Expiry Date</dt><dd>15-Jan-2027</dd></dl></td></tr></table>
<table><tr><td><dl><dt>Last Login Date</dt><dd>31-DEC-2026 11:55AM</dd></dl></td></tr></table>
<table><tr><td><dl><dt>Api Key</dt><dd>{key or '-'}</dd></dl></td></tr></table>
<table><tr><td><dl><dt>Api Key Start Date</dt><dd>31-Dec-2026</dd></dl></td></tr></table>
<table><tr><td><dl><dt>Api Key End Date</dt><dd>{end or '-'}</dd></dl></td></tr></table>
<button type="button" onclick="deleteAccount();"><span>Delete Account</span></button>
<button type="button" onclick="{generate}"><span>Generate API Key</span></button></form>"""


class _Portal:
    """SBP's portal as far as a sign-in sees it."""

    def __init__(self, key="", end="", accepts=True, issues=True, generate=None, blocked=False):
        self.headers = {}
        self.key, self.end, self.accepts, self.issues, self.blocked = key, end, accepts, issues, blocked
        self.generate = {"generate": generate} if generate is not None else {}
        self.requests = []

    def request(self, method, url, data=None, **_):
        if self.blocked:
            return _Response("<title>Just a moment...</title>", status=403)
        if method == "GET":
            if url == "https://easydata.sbp.org.pk/":
                self.requests.append(("open", "front"))
                return _Response(SESSION_PAGE)
            _, page, *session = parse_qs(urlparse(url).query)["p"][0].split(":")
            self.requests.append(("open", page))
            # As SBP does for an address that names no session.
            if session[:1] != ["777"]:
                return _Response("Not Found", status=404)
            return _Response(LOGIN if page == "310" else _account(self.key, self.end, **self.generate))
        self.requests.append(("submit", data["p_request"]))
        if data["p_request"] == "SUBMIT":
            self.login = data
            return _Response(SESSION_PAGE if self.accepts else LOGIN)
        assert data["p_request"] == "Generate_API_Key", "Pressed the wrong button"
        if self.issues:
            self.key, self.end = NEW_KEY, "31-Mar-2027"
        return _Response(SESSION_PAGE)


TODAY = date(2026, 12, 31)


def _fetch(portal, renew=False):
    return EasyDataPortal(portal).fetch_key("a@example.com", PASSWORD, renew=renew, today=TODAY)


def test_an_account_with_no_key_gets_one():
    portal = _Portal()
    issued = _fetch(portal)
    assert (issued.key, issued.expires) == (NEW_KEY, date(2027, 3, 31))
    assert portal.requests == [
        ("open", "front"), ("open", "310"), ("submit", "SUBMIT"), ("open", "350"), ("submit", "Generate_API_Key"), ("open", "350")]
    sent = json.loads(portal.login["p_json"])
    items = {item["n"]: item for item in sent["pageItems"]["itemsToSubmit"]}
    assert items["P310_USERNAME"]["v"] == "a@example.com" and items["P310_PASSWORD"]["v"] == PASSWORD
    assert items["P310_PREVIOUS_PAGE_ID"]["ck"] == "checksum"
    assert (sent["salt"], sent["pageItems"]["protected"], portal.login["p_instance"]) == ("55", "protected", "777")
    # The password goes in the page items only, never as a field of its own.
    assert "P310_PASSWORD" not in portal.login


def test_a_key_with_time_left_is_kept_unless_a_new_one_is_asked_for():
    kept = _fetch(_Portal(OLD_KEY, "31-Mar-2027"))
    # Its own end date, not the password's or the last login's.
    assert (kept.key, kept.expires) == (OLD_KEY, date(2027, 3, 31))
    assert _fetch(_Portal(OLD_KEY, "31-Mar-2027"), renew=True).key == NEW_KEY
    assert _fetch(_Portal(OLD_KEY, "04-Jan-2027")).key == NEW_KEY


def test_a_refused_login_a_bot_check_and_an_unknown_button_each_say_so():
    with pytest.raises(LoginRefused):
        _fetch(_Portal(accepts=False))
    with pytest.raises(BotCheck, match="paste"):
        _fetch(_Portal(blocked=True))
    with pytest.raises(EasyDataError, match="paste"):
        _fetch(_Portal(generate="void(0)"))
    with pytest.raises(EasyDataError, match="did not issue"):
        _fetch(_Portal(OLD_KEY, "04-Jan-2027", issues=False))


def test_the_login_is_not_sent_on_to_another_site():
    class Elsewhere(_Portal):
        def request(self, *args, **kwargs):
            response = super().request(*args, **kwargs)
            response.url = "https://example.com/login"
            return response

    portal = Elsewhere()
    with pytest.raises(EasyDataError, match="unexpected"):
        _fetch(portal)
    assert portal.requests == [("open", "front")]


# --------------------------------------------------------------------- renewal and sync


@pytest.fixture
def app_db(db_factory):
    session = db_factory()
    yield session
    session.close()


class _FakePortal:
    calls = 0

    def __init__(self, error=None):
        self.error = error

    def fetch_key(self, email, password, *, renew):
        type(self).calls += 1
        if self.error:
            raise self.error
        return easydata.IssuedKey(NEW_KEY, date.today() + timedelta(days=90))


@pytest.fixture
def portal(monkeypatch):
    fake = _FakePortal()
    _FakePortal.calls = 0
    monkeypatch.setattr(easydata, "EasyDataPortal", lambda: fake)
    return fake


class _FakeClient:
    def __init__(self, key, reject=(), broken=()):
        self.key, self.reject, self.broken = key, reject, broken

    def series(self, key, start):
        if self.key in self.reject:
            raise KeyRejected("no")
        if key in self.broken:
            raise EasyDataError("EasyData answered with error 500.")
        return SeriesData(f"SBP name of {key}", "Dataset", "Percent", {date(2026, 12, 29): 12.69})


def _sync(app_db, **options):
    return easydata.sync(app_db, app_db, client_factory=lambda key: _FakeClient(key, **options), pause=0)


def test_secrets_are_stored_encrypted_and_never_reported(app_db, portal):
    easydata.save_login(app_db, " a@example.com ", PASSWORD)
    easydata.renew_key(app_db)
    stored = {row.key: row.value for row in app_db.query(Settings)}
    assert not any(PASSWORD in value or NEW_KEY in value for value in stored.values())
    assert decrypt_secret(stored["easydata_password"]) == PASSWORD
    shown = json.dumps(easydata.status(app_db, app_db))
    assert PASSWORD not in shown and NEW_KEY not in shown
    assert easydata.status(app_db, app_db)["key_days_left"] == 90


def test_the_key_is_renewed_in_its_last_week_and_not_before(app_db, portal):
    easydata.save_login(app_db, "a@example.com", PASSWORD)
    easydata.save_key(app_db, OLD_KEY, date.today() + timedelta(days=30))
    _sync(app_db)
    assert portal.calls == 0
    easydata.save_key(app_db, OLD_KEY, date.today() + timedelta(days=5))
    _sync(app_db)
    assert portal.calls == 1 and easydata.status(app_db, app_db)["key_days_left"] == 90


def test_a_failed_renewal_still_uses_the_key_until_it_runs_out(app_db, portal):
    portal.error = BotCheck("asked for a bot check")
    easydata.save_login(app_db, "a@example.com", PASSWORD)
    easydata.save_key(app_db, OLD_KEY, date.today() + timedelta(days=2))
    assert _sync(app_db)["updated"] == len(easydata.DEFAULT_SERIES)
    easydata.save_key(app_db, OLD_KEY, date.today() - timedelta(days=1))
    with pytest.raises(BotCheck):
        _sync(app_db)


def test_a_refused_login_is_tried_once_until_it_is_saved_again(app_db, portal):
    portal.error = LoginRefused("not accepted")
    easydata.save_login(app_db, "a@example.com", PASSWORD)
    for _ in range(3):
        with pytest.raises(LoginRefused):
            _sync(app_db)
    assert portal.calls == 1 and easydata.status(app_db, app_db)["login_refused"]
    portal.error = None
    easydata.save_login(app_db, "a@example.com", "new password")
    assert _sync(app_db)["failed"] == 0


def test_a_key_replaced_on_the_portal_is_fetched_again_once(app_db, portal):
    easydata.save_login(app_db, "a@example.com", PASSWORD)
    easydata.save_key(app_db, OLD_KEY)
    assert _sync(app_db, reject={OLD_KEY})["failed"] == 0 and portal.calls == 1
    with pytest.raises(KeyRejected):
        _sync(app_db, reject={OLD_KEY, NEW_KEY})
    assert portal.calls == 2


def test_one_bad_series_does_not_stop_the_rest(app_db):
    easydata.save_key(app_db, OLD_KEY)
    assert _sync(app_db, broken={KIBOR}) == {"updated": len(easydata.DEFAULT_SERIES) - 1, "failed": 1}
    assert "500" in app_db.get(EasyDataSeries, KIBOR).error
    assert "1 of" in easydata.status(app_db, app_db)["message"]
    _sync(app_db)
    assert app_db.get(EasyDataSeries, KIBOR).error is None
    assert app_db.query(EcoDataSeries).filter(EcoDataSeries.name == KIBOR).one().value == 12.69


def test_a_pasted_key_and_series_list_are_checked(app_db):
    with pytest.raises(ValueError):
        easydata.save_key(app_db, "not a key")
    with pytest.raises(ValueError):
        easydata.save_series(app_db, ["KIBOR"])
    easydata.save_series(app_db, [KIBOR.lower(), "", KIBOR])
    assert easydata.series_keys(app_db) == [KIBOR]


def test_a_sync_is_due_every_few_hours(app_db):
    easydata.save_key(app_db, OLD_KEY)
    assert easydata.is_due(app_db)
    _sync(app_db)
    assert not easydata.is_due(app_db)
    assert easydata.is_due(app_db, utcnow() + easydata.SYNC_INTERVAL)


# --------------------------------------------------------------------------- the routes


@pytest.fixture
def console(client, portal, monkeypatch):
    from sbpeye.api import ecodata

    started = []
    monkeypatch.setattr(ecodata, "_sync_in_background", lambda: started.append(1))
    return client[0], started


def test_saving_a_login_signs_in_at_once_and_starts_a_sync(console, caplog):
    console, started = console
    with caplog.at_level(logging.DEBUG):
        saved = console.post("/api/easydata/login", json={"email": "a@example.com", "password": PASSWORD})
    assert saved.status_code == 200 and saved.json()["has_key"] and started == [1]
    assert PASSWORD not in saved.text and NEW_KEY not in saved.text
    assert PASSWORD not in caplog.text and NEW_KEY not in caplog.text
    forgotten = console.delete("/api/easydata/login").json()
    assert (forgotten["has_password"], forgotten["has_key"]) == (False, True)


def test_a_wrong_password_is_reported_where_it_was_typed(console, portal):
    console, started = console
    portal.error = LoginRefused("EasyData did not accept this email and password.")
    answer = console.post("/api/easydata/login", json={"email": "a@example.com", "password": "x"})
    assert answer.status_code == 502 and "did not accept" in answer.json()["error"] and not started


def test_only_an_administrator_reaches_the_account(client, db_factory):
    client, _ = client
    sign_in(client, db_factory, is_admin=False)
    for method, path in (("GET", ""), ("POST", "/login"), ("DELETE", "/login"), ("POST", "/key"),
                         ("POST", "/renew"), ("POST", "/series"), ("POST", "/sync")):
        assert client.request(method, f"/api/easydata{path}", json={}).status_code == 403, path
