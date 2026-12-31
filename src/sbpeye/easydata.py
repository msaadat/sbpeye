"""SBP's EasyData: the API that serves its time series, and the key the API needs.

A key lasts 90 days and is issued only to a signed-in user on the portal's My Account page.
With the operator's EasyData login saved, this module signs in the way a browser does and
renews the key before it runs out. With only a pasted key it works until that key expires.

Three rules hold throughout:

* **Secrets never reach a log, an error or a response.** The API takes its key in the query
  string, and `requests` puts the whole address in its exceptions, so none of those are ever
  re-raised or chained; every failure becomes an `EasyDataError` worded here.
* **A refused login is not retried.** The next attempt waits for the operator to save the
  login again, so a changed password cannot lock the account.
* **A bot check is not answered.** The portal sits behind Cloudflare. If it asks, renewal
  stops and says so, and a key can be pasted by hand.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from sqlalchemy.orm import Session

from .auth import decrypt_secret, encrypt_secret
from .models import EasyDataSeries, EcoDataSeries, Settings, upsert_settings
from .scraper.circulars import HEADERS
from .scraper.homepage_rates import parse_date, save_observations, utcnow

API_BASE = "https://easydata.sbp.org.pk/api/v1"
PORTAL_BASE = "https://easydata.sbp.org.pk/apex/"
PORTAL_URL = "https://easydata.sbp.org.pk/"

KEY_LIFETIME = timedelta(days=90)
RENEW_BEFORE = timedelta(days=7)
SYNC_INTERVAL = timedelta(hours=6)
# SBP allows 250 requests an hour and 2,000 a day. At four syncs a day this leaves room for
# a run by hand and for the odd second request a malformed answer costs.
MAX_SERIES = 100
REQUEST_GAP_SECONDS = 0.5
# Statistics are revised after release, so recent values are fetched again on every sync.
REVISION_WINDOW = timedelta(days=400)
FIRST_DATE = date(1947, 1, 1)

# Every key here was read off SBP's own portal pages. Others are added from the console.
DEFAULT_SERIES: dict[str, str] = {
    "TS_GP_IR_SIRPR_AH.SBPOL0030": "SBP policy (target) rate",
    "TS_GP_BAM_SIRKIBOR_D.KIBOR0030": "KIBOR 6-month offer",
    "TS_GP_ES_M2M_D.M2MUSD00DY": "USD/PKR exchange rate, mark-to-market revaluation",
    "TS_GP_ER_FAERPKR_M.E00220": "USD/PKR exchange rate, monthly average",
    "TS_GP_PT_CPI_M.P00011516": "CPI inflation, national, year on year",
    "TS_GP_BOP_BPM6SUM_M.P00010": "Current account balance",
    "TS_GP_BOP_WR_M.WR0340": "Workers' remittances, total",
    "TS_GP_RLS_PAKGDP15_Y.GDP00160000": "Real GDP growth rate",
    "TS_GP_BAM_M2_W.M000480": "Private sector credit, year-on-year growth",
    "TS_GP_BAM_M2_W.M000490": "Total bank deposits, year-on-year growth",
}

SERIES_KEY = re.compile(r"^TS_[A-Z0-9_]+\.[A-Z0-9_]+$")
_API_KEY = re.compile(r"^[0-9A-Fa-f]{40}$")

EMAIL, PASSWORD, KEY = "easydata_email", "easydata_password", "easydata_key"
KEY_EXPIRES, LOGIN_STATE = "easydata_key_expires", "easydata_login_state"
MESSAGE, SERIES, SYNCED_AT = "easydata_message", "easydata_series", "easydata_synced_at"
_ALL = (EMAIL, PASSWORD, KEY, KEY_EXPIRES, LOGIN_STATE, MESSAGE, SERIES, SYNCED_AT)

# One sync or renewal at a time: two sign-ins at once could each replace the other's key.
_LOCK = threading.Lock()


class EasyDataError(RuntimeError):
    """A failure worded for the operator. Never carries a key, a password or an address."""


class KeyRejected(EasyDataError):
    pass


class LoginRefused(EasyDataError):
    pass


class BotCheck(EasyDataError):
    pass


class RateLimited(EasyDataError):
    pass


# ------------------------------------------------------------------------------ the API


@dataclass(frozen=True)
class SeriesData:
    name: str
    dataset: str
    unit: str
    observations: dict[date, float]


def _is_bot_check(response: requests.Response) -> bool:
    start = response.content[:20_000].lower()
    return "cf-mitigated" in response.headers or b"just a moment" in start or b"challenge-platform/h" in start


def _api_rows(body: str) -> list[dict]:
    """SBP's rows as dictionaries. Its JSON sometimes holds raw control characters."""
    payload = json.loads(body, strict=False)
    columns, rows = payload["columns"], payload["rows"]
    return [dict(zip(columns, row)) for row in rows]


class EasyDataClient:
    def __init__(self, key: str, get=requests.get):
        self._key = key
        self._get = get

    def _fetch(self, path: str, **params) -> str:
        try:
            response = self._get(f"{API_BASE}/{path}", params={"api_key": self._key, **params},
                                 headers=HEADERS, timeout=(10, 60))
        except requests.RequestException:
            # `from None`: the original names the address, and the address holds the key.
            raise EasyDataError("EasyData did not answer.") from None
        if _is_bot_check(response):
            raise BotCheck("EasyData asked for a bot check instead of answering.")
        if response.status_code == 401:
            raise KeyRejected("EasyData did not accept the API key.")
        if response.status_code == 429:
            raise RateLimited("EasyData's request limit has been reached. It resets within the hour.")
        if response.status_code != 200:
            raise EasyDataError(f"EasyData answered with error {response.status_code}.")
        return response.text

    def series(self, key: str, start: date, end: date | None = None) -> SeriesData:
        path = f"series/{key}/data"
        window = {"start_date": start.isoformat(), "end_date": (end or date.today()).isoformat()}
        try:
            rows = _api_rows(self._fetch(path, format="json", **window))
        except (ValueError, KeyError, TypeError):
            # Unescaped quotes in a series name break SBP's JSON; its CSV survives them.
            rows = list(csv.DictReader(io.StringIO(self._fetch(path, format="csv", **window))))
        observations: dict[date, float] = {}
        for row in rows:
            try:
                observations[date.fromisoformat(str(row["Observation Date"])[:10])] = float(
                    str(row["Observation Value"]).replace(",", ""))
            except (KeyError, ValueError):
                continue
        if rows and not observations:
            raise EasyDataError("EasyData answered, but not with dated values.")
        last = rows[-1] if rows else {}
        return SeriesData(name=str(last.get("Series Name") or "").strip(),
                          dataset=str(last.get("Dataset Name") or "").strip(),
                          unit=str(last.get("Unit") or "").strip(), observations=observations)


# --------------------------------------------------------------------------- the portal


@dataclass(frozen=True)
class IssuedKey:
    key: str
    expires: date


def _words(node) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


class _Page:
    """One Oracle APEX page: its form, its links and its buttons.

    `submit` sends what the portal's own script sends (`apex.page.submit` in APEX 19.2):
    the page items as JSON with their checksums, beside the form's own hidden fields.
    """

    def __init__(self, url: str, content: bytes):
        self.url = url
        self.soup = BeautifulSoup(content, "html.parser")

    def value(self, element_id: str) -> str:
        node = self.soup.find(id=element_id)
        return (node.get("value") or "") if node else ""

    def _items(self, values: dict[str, str]) -> list[dict]:
        items = []
        for node in self.soup.select("#wwvFlowForm input[name], #wwvFlowForm select[name], #wwvFlowForm textarea[name]"):
            name = node["name"]
            if name.startswith("p_") or node.get("type") in ("submit", "button", "image", "file"):
                continue
            if node.name == "select":
                chosen = node.find("option", selected=True) or node.find("option")
                current = (chosen.get("value") or "") if chosen else ""
            else:
                current = node.get("value") or ""
            item = {"n": name, "v": values.get(name, current)}
            checksum = self.soup.find("input", attrs={"data-for": name})
            if checksum and checksum.get("value"):
                item["ck"] = checksum["value"]
            items.append(item)
        return items

    def form(self, request: str, values: dict[str, str]) -> dict[str, str]:
        fields = {node["name"]: node.get("value") or ""
                  for node in self.soup.select("#wwvFlowForm input[type=hidden][name]")
                  if node["name"].startswith("p_")}
        try:
            checksums = json.loads(self.value("pPageFormRegionChecksums") or "[]")
        except ValueError:
            checksums = []
        fields["p_request"] = request
        fields["p_json"] = json.dumps({
            "salt": self.value("pSalt"),
            "pageItems": {
                "itemsToSubmit": self._items(values),
                "protected": self.value("pPageItemsProtected"),
                "rowVersion": self.value("pPageItemsRowVersion"),
                "formRegionChecksums": checksums,
            },
        })
        return fields

    def button(self, label: str) -> tuple[str, str] | None:
        """What the link or button with exactly this label does: `("open", url)` or
        `("submit", request)`. Exactly, because Delete Account is on the same row."""
        for node in self.soup.find_all(["a", "button"]):
            if _words(node).lower() == label.lower() and (found := self._behaviour(node)):
                return found
        return None

    def _behaviour(self, node: Tag) -> tuple[str, str] | None:
        href = node.get("href") or ""
        if href.startswith(("f?p=", "/apex/", PORTAL_BASE)):
            return "open", urljoin(PORTAL_BASE, href)
        # Scripts carry addresses with `&` written as `\u0026`.
        script = f"{href} {node.get('onclick') or ''}".replace("\\u0026", "&").replace("\\u002F", "/")
        if match := re.search(r"redirect\(\s*['\"](f\?p=[^'\"]+)", script):
            return "open", urljoin(PORTAL_BASE, match[1])
        if match := (re.search(r"request\s*:\s*['\"]([^'\"]+)", script)
                     or re.search(r"apex\.(?:page\.)?confirm\([^,]+,\s*['\"]([^'\"]+)", script)
                     or re.search(r"(?:apex\.(?:page\.)?submit|doSubmit)\(\s*['\"]([^'\"]+)", script)):
            return "submit", match[1]
        return None

    def field(self, label: str) -> str:
        """The value shown beside a label, whatever markup holds the two."""
        shown = [" ".join(text.split()) for text in self.soup.find_all(string=True)
                 if text.strip() and text.parent.name not in ("script", "style", "title")]
        for index, text in enumerate(shown[:-1]):
            if text.rstrip(":").strip().lower() == label.lower():
                return shown[index + 1]
        return ""

    def issued_key(self) -> tuple[str, date | None]:
        """The account page's key and its last day. The page also shows a password expiry
        and a last login, so each value is taken from beside its own label."""
        key = self.field("Api Key")
        return (key if _API_KEY.match(key) else ""), parse_date(self.field("Api Key End Date"))


class EasyDataPortal:
    """Signs in and brings back an API key. Used for one errand, then dropped."""

    def __init__(self, session: requests.Session | None = None):
        self._session = session or requests.Session()
        self._session.headers.update(HEADERS)

    def _read(self, method: str, url: str, **kwargs) -> _Page:
        try:
            response = self._session.request(method, url, timeout=(10, 60), **kwargs)
        except requests.RequestException:
            raise EasyDataError("The EasyData website did not answer.") from None
        if _is_bot_check(response) or response.status_code == 403:
            raise BotCheck(
                "EasyData asked this server for a bot check, so it could not sign in. "
                "Copy a key from My Account on EasyData and paste it here instead.")
        if response.status_code != 200:
            raise EasyDataError(f"The EasyData website answered with error {response.status_code}.")
        # The login travels in the form, so an answer from anywhere else is not followed further.
        if not response.url.startswith(PORTAL_URL):
            raise EasyDataError("EasyData sent the sign-in somewhere unexpected.")
        return _Page(response.url, response.content)

    def _submit(self, page: _Page, request: str, values: dict[str, str] | None = None) -> _Page:
        return self._read("POST", PORTAL_BASE + "wwv_flow.accept", data=page.form(request, values or {}),
                          headers={"Referer": page.url})

    def _open(self, number: int, page: _Page) -> _Page:
        """Another page of the portal, inside the session `page` belongs to. The portal
        answers 404 to an address that names no session."""
        return self._read("GET", f"{PORTAL_BASE}f?p=10:{number}:{page.value('pInstance')}::NO:::")

    def _account(self, page: _Page) -> _Page:
        account = self._open(350, page)
        if not account.field("Api Key"):
            raise EasyDataError("Signed in to EasyData, but its My Account page was not as expected.")
        return account

    def sign_in(self, email: str, password: str) -> _Page:
        # Only the front page starts a session.
        page = self._open(310, self._read("GET", PORTAL_URL))
        if not page.soup.find(id="P310_PASSWORD"):
            raise EasyDataError("EasyData's sign-in page has changed, so the key cannot be renewed automatically.")
        landed = self._submit(page, "SUBMIT", {"P310_USERNAME": email, "P310_PASSWORD": password})
        if landed.soup.find(id="P310_PASSWORD"):
            raise LoginRefused("EasyData did not accept this email and password.")
        return landed

    def fetch_key(self, email: str, password: str, *, renew: bool, today: date | None = None) -> IssuedKey:
        """The account's key. An existing one is kept while it has time left, unless `renew`."""
        today = today or date.today()
        page = self._account(self.sign_in(email, password))
        key, expires = page.issued_key()
        if key and expires and expires > today + RENEW_BEFORE and not renew:
            return IssuedKey(key, expires)

        generate = page.button("Generate API Key")
        if generate is None:
            raise EasyDataError("Signed in to EasyData, but its Generate API Key button works in a way "
                                "this app does not know. Generate a key there and paste it here.")
        kind, target = generate
        answer = self._read("GET", target) if kind == "open" else self._submit(page, target)
        new_key, new_expires = self._account(answer).issued_key()
        if not new_key or new_key == key:
            raise EasyDataError("EasyData did not issue a new API key.")
        return IssuedKey(new_key, new_expires if new_expires and new_expires > today else today + KEY_LIFETIME)


# ------------------------------------------------------------------- settings and status


def _load(app_db: Session) -> dict[str, str]:
    return {key: value or "" for key, value in
            app_db.query(Settings.key, Settings.value).filter(Settings.key.in_(_ALL))}


def _expiry(saved: dict[str, str]) -> date | None:
    try:
        return date.fromisoformat(saved.get(KEY_EXPIRES, ""))
    except ValueError:
        return None


def series_keys(app_db: Session) -> list[str]:
    try:
        chosen = json.loads(_load(app_db).get(SERIES) or "null")
    except ValueError:
        chosen = None
    return chosen if isinstance(chosen, list) else list(DEFAULT_SERIES)


def status(app_db: Session, db: Session) -> dict:
    """What the console shows. Says whether a password and key are held, never what they are."""
    saved = _load(app_db)
    expires = _expiry(saved)
    held = {row.key: row for row in db.query(EasyDataSeries)}
    return {
        "email": saved.get(EMAIL, ""),
        "has_password": bool(decrypt_secret(saved.get(PASSWORD))),
        "has_key": bool(decrypt_secret(saved.get(KEY))),
        "key_expires": expires.isoformat() if expires else None,
        "key_days_left": (expires - date.today()).days if expires else None,
        "login_refused": saved.get(LOGIN_STATE) == "refused",
        "message": saved.get(MESSAGE, ""),
        "synced_at": saved.get(SYNCED_AT) or None,
        "syncing": _LOCK.locked(),
        "series": [{
            "key": key,
            "name": held[key].name if key in held else DEFAULT_SERIES.get(key, key),
            "synced_at": held[key].synced_at.isoformat() if key in held and held[key].synced_at else None,
            "error": held[key].error if key in held else None,
        } for key in series_keys(app_db)],
    }


def save_login(app_db: Session, email: str, password: str) -> None:
    email = email.strip()
    if not email or not password:
        raise ValueError("Enter both the email and the password.")
    upsert_settings(app_db, {EMAIL: email, PASSWORD: encrypt_secret(password), LOGIN_STATE: "", MESSAGE: ""})


def forget_login(app_db: Session) -> None:
    """Remove the login. The key stays: it works until it expires."""
    upsert_settings(app_db, {EMAIL: "", PASSWORD: "", LOGIN_STATE: "", MESSAGE: ""})


def _store_key(app_db: Session, issued: IssuedKey) -> None:
    upsert_settings(app_db, {KEY: encrypt_secret(issued.key), KEY_EXPIRES: issued.expires.isoformat(), MESSAGE: ""})


def save_key(app_db: Session, key: str, expires: date | None = None) -> None:
    key = key.strip()
    if not _API_KEY.match(key):
        raise ValueError("That does not look like an EasyData API key. A key is 40 letters and digits.")
    _store_key(app_db, IssuedKey(key, expires or date.today() + KEY_LIFETIME))


def save_series(app_db: Session, keys: list[str]) -> None:
    cleaned = list(dict.fromkeys(key.strip().upper() for key in keys if key.strip()))
    wrong = [key for key in cleaned if not SERIES_KEY.match(key)]
    if wrong:
        raise ValueError(f"Not an EasyData series key: {', '.join(wrong[:3])}.")
    if len(cleaned) > MAX_SERIES:
        raise ValueError(f"At most {MAX_SERIES} series, to stay within EasyData's request limit.")
    upsert_settings(app_db, {SERIES: json.dumps(cleaned)})


# ----------------------------------------------------------------------- renewal and sync


def renew_key(app_db: Session, *, renew: bool = False, portal: EasyDataPortal | None = None) -> str:
    """Sign in and store the account's key. `renew` replaces one that still has time left."""
    saved = _load(app_db)
    password = decrypt_secret(saved.get(PASSWORD))
    if not saved.get(EMAIL) or not password:
        raise EasyDataError("No EasyData login is saved.")
    if saved.get(LOGIN_STATE) == "refused":
        raise LoginRefused("EasyData refused the saved login. Save it again to retry.")
    try:
        issued = (portal or EasyDataPortal()).fetch_key(saved[EMAIL], password, renew=renew)
    except LoginRefused as error:
        upsert_settings(app_db, {LOGIN_STATE: "refused", MESSAGE: str(error)})
        raise
    except EasyDataError as error:
        upsert_settings(app_db, {MESSAGE: str(error)})
        raise
    _store_key(app_db, issued)
    return issued.key


def _usable_key(app_db: Session) -> str:
    """The key to call with, renewed first when it is missing or about to run out."""
    saved = _load(app_db)
    key, expires = decrypt_secret(saved.get(KEY)), _expiry(saved)
    if key and expires and expires > date.today() + RENEW_BEFORE:
        return key
    if decrypt_secret(saved.get(PASSWORD)):
        try:
            return renew_key(app_db)
        except EasyDataError:
            # A key in its last week still works, and tomorrow brings another try.
            if key and expires and expires >= date.today():
                return key
            raise
    if key and (expires is None or expires >= date.today()):
        return key
    raise KeyRejected("The EasyData key has expired. Paste a new one, or save a login to renew it automatically."
                      if key else "No EasyData key is saved.")


def is_configured(app_db: Session) -> bool:
    saved = _load(app_db)
    return bool(decrypt_secret(saved.get(KEY)) or decrypt_secret(saved.get(PASSWORD)))


def is_due(app_db: Session, now: datetime | None = None) -> bool:
    try:
        last = datetime.fromisoformat(_load(app_db).get(SYNCED_AT, ""))
    except ValueError:
        return True
    return (now or utcnow()) - last >= SYNC_INTERVAL


def sync(db: Session, app_db: Session, *, client_factory=EasyDataClient,
         pause: float = REQUEST_GAP_SECONDS, stop: threading.Event | None = None) -> dict:
    """Bring every chosen series up to date. One bad series does not stop the rest."""
    if not _LOCK.acquire(blocking=False):
        raise EasyDataError("EasyData is already being updated.")
    try:
        return _sync(db, app_db, client_factory, pause, stop)
    except EasyDataError as error:
        upsert_settings(app_db, {MESSAGE: str(error)})
        raise
    finally:
        _LOCK.release()


def _sync(db, app_db, client_factory, pause, stop) -> dict:
    client = client_factory(_usable_key(app_db))
    keys = series_keys(app_db)
    renewed = False
    updated = failed = 0
    for index, key in enumerate(keys):
        if stop is not None and stop.is_set():
            break
        if index and pause:
            time.sleep(pause)
        newest = (db.query(EcoDataSeries.date).filter(EcoDataSeries.name == key)
                  .order_by(EcoDataSeries.date.desc()).limit(1).scalar())
        start = newest.date() - REVISION_WINDOW if newest else FIRST_DATE
        row = db.get(EasyDataSeries, key) or EasyDataSeries(key=key, name=DEFAULT_SERIES.get(key, key))
        try:
            try:
                data = client.series(key, start)
            except KeyRejected:
                # Regenerated on the portal, perhaps. Fetch the account's key once, not per series.
                if renewed or not decrypt_secret(_load(app_db).get(PASSWORD)):
                    raise
                renewed = True
                client = client_factory(renew_key(app_db))
                data = client.series(key, start)
        except (KeyRejected, LoginRefused, BotCheck, RateLimited):
            db.commit()
            raise
        except EasyDataError as error:
            row.error = str(error)
            failed += 1
        else:
            # SBP's names are long and formal; the ones chosen here are what people ask for.
            row.name = DEFAULT_SERIES.get(key) or data.name or row.name
            row.dataset, row.unit = data.dataset or row.dataset, data.unit or row.unit
            row.synced_at, row.error = utcnow(), None
            save_observations(db, key, data.observations)
            updated += 1
        db.add(row)
        db.commit()
    upsert_settings(app_db, {
        SYNCED_AT: utcnow().isoformat(),
        MESSAGE: f"{failed} of {len(keys)} series could not be updated." if failed else "",
    })
    logging.info("EasyData: %d series updated, %d failed", updated, failed)
    return {"updated": updated, "failed": failed}
