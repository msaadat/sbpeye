"""Looking up stored economic data, for the chat, the MCP server and the economic data page.

Reads only. Two sources feed it: the headline rates on SBP's homepage (`EcoRate`), which are
the freshest, and EasyData series (`EasyDataSeries`), which have the history. Four measures
are in both; those are served as one, with the homepage's later days added to EasyData's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from .easydata import PORTAL_URL
from .models import EasyDataSeries, EcoDataSeries, EcoRate
from .scraper.homepage_rates import HOMEPAGE_URL, utcnow

# The homepage measure and the EasyData series that is the same measure.
SAME_MEASURE = {
    "policy_rate": "TS_GP_IR_SIRPR_AH.SBPOL0030",
    "kibor_6m_offer": "TS_GP_BAM_SIRKIBOR_D.KIBOR0030",
    "usd_pkr_m2m": "TS_GP_ES_M2M_D.M2MUSD00DY",
}

# SBP records these only on the days they change, and each value is in force until the next.
# A period between two changes has no rows of its own, but it does have a rate.
HOLDS_UNTIL_CHANGED = frozenset({"policy_rate", SAME_MEASURE["policy_rate"]})

# The homepage is read hourly. Two days without an answer means it is not being read.
STALE_AFTER = timedelta(days=2)
MAX_INDICATORS = 12
MAX_POINTS = 60

_WORD = re.compile(r"[a-z0-9]+")
_IGNORED = frozenset(
    "a an and are as at by current currently does for from has have how in is it latest much now of on or pakistan "
    "pakistani price prices rate rates sbp since state bank the to today trend value was what whats when which with history over".split())
# What people type, and the words the names use.
_SYNONYMS = {
    "dollar": "usd", "dollars": "usd", "rupee": "pkr", "rupees": "pkr", "forex": "exchange", "fx": "exchange",
    "tbill": "mtb", "tbills": "mtb", "bills": "bill", "bonds": "bond", "pibs": "pib", "sukuks": "sukuk",
    "ijarah": "ijara", "gis": "sukuk", "cpi": "inflation", "remittance": "remittances", "reserve": "reserves",
    "deposit": "deposits", "yields": "yield", "auctions": "auction", "cab": "account", "yr": "year",
    "months": "month", "years": "year", "discount": "policy",
    "loans": "credit", "lending": "credit",
}
_COMPACT_TENOR = re.compile(r"\b(\d{1,2})\s*-?\s*(m|y|month|year)s?\b", re.IGNORECASE)
_ONE_YEAR = re.compile(r"\b(?:1|one)[\s-]*y(?:ea)?r?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Indicator:
    key: str
    name: str
    category: str
    unit: str | None
    value: float | None
    value_text: str | None
    as_of: date | None
    checked_at: datetime | None
    source: str
    source_url: str
    # Names in `ecodata_series`, the later ones overriding the earlier on a shared day.
    history: tuple[str, ...]

    @property
    def history_source(self) -> str:
        return "SBP EasyData and homepage" if len(self.history) > 1 else self.source

    @property
    def holds(self) -> bool:
        return self.key in HOLDS_UNTIL_CHANGED


def available(db: Session | None) -> bool:
    """Whether there is anything to look up, so the tool is offered only when it can answer."""
    if db is None:
        return False
    return (db.query(EcoRate.key).first() is not None
            or db.query(EasyDataSeries.key).filter(EasyDataSeries.synced_at.isnot(None)).first() is not None)


def _newest(db: Session, names: list[str]) -> dict[str, tuple[date, float]]:
    latest = (db.query(EcoDataSeries.name, func.max(EcoDataSeries.date).label("day"))
              .filter(EcoDataSeries.name.in_(names)).group_by(EcoDataSeries.name).subquery())
    rows = db.query(EcoDataSeries).join(
        latest, (EcoDataSeries.name == latest.c.name) & (EcoDataSeries.date == latest.c.day))
    return {row.name: (row.date.date(), row.value) for row in rows}


def _easydata_is_newer(rate: EcoRate, row: EasyDataSeries, day: date) -> bool:
    """SBP's homepage can refuse to be read while EasyData still answers."""
    if rate.as_of:
        return day > rate.as_of
    # The policy rate has no date on the homepage: go by which of the two was last read.
    return row.synced_at - rate.checked_at > STALE_AFTER


def indicators(db: Session) -> list[Indicator]:
    """Everything held, homepage rates first, each with its latest value."""
    rates = db.query(EcoRate).order_by(EcoRate.sort_order).all()
    series = {row.key: row for row in
              db.query(EasyDataSeries).filter(EasyDataSeries.synced_at.isnot(None)).order_by(EasyDataSeries.name)}
    newest = _newest(db, list(series))
    shown = {rate.key for rate in rates}
    found = []
    for rate in rates:
        twin = SAME_MEASURE.get(rate.key)
        if twin in newest and _easydata_is_newer(rate, series[twin], newest[twin][0]):
            day, value = newest[twin]
            found.append(Indicator(
                key=rate.key, name=rate.name, category=rate.category, unit=rate.unit, value=value,
                value_text=None, as_of=day, checked_at=series[twin].synced_at,
                source="SBP EasyData", source_url=PORTAL_URL, history=(rate.key, twin)))
            continue
        found.append(Indicator(
            key=rate.key, name=rate.name, category=rate.category, unit=rate.unit, value=rate.value,
            value_text=rate.value_text, as_of=rate.as_of, checked_at=rate.checked_at,
            source="State Bank of Pakistan homepage", source_url=HOMEPAGE_URL,
            history=(rate.key, twin) if twin in series else (rate.key,)))
    for key, row in series.items():
        if key not in newest or any(twin == key and own in shown for own, twin in SAME_MEASURE.items()):
            continue
        day, value = newest[key]
        found.append(Indicator(
            key=key, name=row.name, category="EasyData", unit=row.unit, value=value, value_text=None,
            as_of=day, checked_at=row.synced_at, source="SBP EasyData", source_url=PORTAL_URL, history=(key,)))
    return found


def history(db: Session, indicator: Indicator, start: date | None = None, end: date | None = None) -> list[tuple[date, float]]:
    values: dict[date, float] = {}
    for name in indicator.history:
        query = db.query(EcoDataSeries.date, EcoDataSeries.value).filter(EcoDataSeries.name == name)
        if start:
            query = query.filter(EcoDataSeries.date >= datetime(start.year, start.month, start.day))
        if end:
            query = query.filter(EcoDataSeries.date <= datetime(end.year, end.month, end.day))
        values.update((day.date(), value) for day, value in query)
    return sorted(values.items())


@dataclass(frozen=True)
class InForce:
    """A rate that holds until changed, over the part of a period for which it is known."""
    start: date
    end: date
    # The day each value took effect. The first may be before `start`: it is the one in force then.
    changes: list[tuple[date, float]]

    @property
    def levels(self) -> list[tuple[date, float]]:
        """The value on the first day, on each change, and on the last day."""
        points = {max(day, self.start): value for day, value in self.changes}
        points[self.end] = self.changes[-1][1]
        return sorted(points.items())


def known_until(indicator: Indicator, points: list[tuple[date, float]]) -> date | None:
    """The last day a holding rate's newest stored value is known to have been in force."""
    if not points:
        return None
    day, value = points[-1]
    # A different current value means it changed since, on a day not held yet.
    if indicator.checked_at and indicator.value is not None and abs(indicator.value - value) < 1e-9:
        return max(day, indicator.checked_at.date())
    return day


def in_force(db: Session, indicator: Indicator, start: date | None = None, end: date | None = None) -> InForce | None:
    """What a holding rate was over a period, or None where that is not known."""
    points = history(db, indicator)
    if not points:
        return None
    first = max(start or points[0][0], points[0][0])
    known = known_until(indicator, points)
    last = min(end or known, known)
    if first > last:
        return None
    # SBP repeats a value now and then; only a different one is a change.
    changes = [point for index, point in enumerate(points) if not index or point[1] != points[index - 1][1]]
    before = [point for point in changes if point[0] <= first][-1:]
    return InForce(first, last, before + [point for point in changes if first < point[0] <= last])


# --------------------------------------------------------------------------- matching


def _words(text: str) -> set[str]:
    text = _ONE_YEAR.sub("12-month", text)
    text = _COMPACT_TENOR.sub(
        lambda m: f"{m[1]}-{'month' if m[2].lower().startswith('m') else 'year'}", text)
    text = re.sub(r"\bt[\s-]*bills?\b", "mtb", text, flags=re.IGNORECASE)
    # The price of a dollar, as against "foreign exchange reserves".
    text = re.sub(r"\b(?:exchange|forex|fx)[\s-]+rates?\b", "fxrate", text, flags=re.IGNORECASE)
    # "3-month" stays one word: a three-month question must not match every "month".
    joined = re.sub(r"(\d+)-(month|year)", r"\1\2", text.lower())
    return {_SYNONYMS.get(word, word) for word in _WORD.findall(joined)}


def search(db: Session, query: str, limit: int = MAX_INDICATORS) -> list[Indicator]:
    """The indicators that share the most of the question's words. All of them, up to
    `limit`, for a bare "KIBOR"; only the tenor asked for, for "6 month KIBOR"."""
    held = indicators(db)
    wanted = _words(query) - _IGNORED
    if not wanted:
        return held[:limit] if not query.strip() else []
    scored = []
    for indicator in held:
        named = _words(f"{indicator.name} {indicator.key.replace('_', ' ')}")
        everywhere = named | _words(indicator.category)
        # The name breaks a tie: the corridor's ceiling is in the policy rate's category.
        score = (len(wanted & everywhere), len(wanted & named))
        if score[0]:
            scored.append((score, indicator))
    best = max((score for score, _ in scored), default=None)
    return [indicator for score, indicator in scored if score == best][:limit]


def names_every_word(indicator: Indicator, query: str) -> bool:
    """Whether the indicator is all of what was asked for, and not just near it."""
    wanted = _words(query) - _IGNORED
    return bool(wanted) and wanted <= _words(f"{indicator.name} {indicator.key.replace('_', ' ')} {indicator.category}")


# --------------------------------------------------------------------------- payloads


def latest_payload(indicator: Indicator, now: datetime | None = None) -> dict:
    now = now or utcnow()
    row = {"id": indicator.key, "name": indicator.name, "unit": indicator.unit,
           "value": indicator.value if indicator.value is not None else indicator.value_text,
           "as_of": indicator.as_of.isoformat() if indicator.as_of else None,
           "source": indicator.source, "source_url": indicator.source_url}
    checked = indicator.checked_at.date().isoformat() if indicator.checked_at else "an unknown date"
    if indicator.as_of is None:
        row["date_note"] = f"SBP gives no date for this figure. It was on SBP's homepage on {checked}."
    if indicator.checked_at and now - indicator.checked_at > STALE_AFTER:
        row["stale_note"] = f"Last read from SBP on {checked}; a newer figure may have been published since."
    return row


def _thin(points: list[tuple[date, float]], limit: int = MAX_POINTS) -> list[tuple[date, float]]:
    """At most `limit` points, evenly spaced, always with the first and last."""
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    return [points[round(index * step)] for index in range(limit)]


def history_payload(points: list[tuple[date, float]]) -> dict:
    if not points:
        return {"count": 0, "note": "No values are held for this period."}
    low, high = min(points, key=lambda p: p[1]), max(points, key=lambda p: p[1])

    def at(point):
        return {"date": point[0].isoformat(), "value": point[1]}

    kept = _thin(points)
    payload = {"count": len(points), "first": at(points[0]), "last": at(points[-1]),
               "lowest": at(low), "highest": at(high),
               "change": round(points[-1][1] - points[0][1], 6),
               "points": [[day.isoformat(), value] for day, value in kept]}
    if len(kept) < len(points):
        payload["points_note"] = (f"{len(kept)} evenly spaced values out of {len(points)}. "
                                  "The first, last, lowest and highest are exact.")
    return payload


def in_force_payload(found: InForce | None) -> dict:
    if found is None:
        return {"count": 0, "note": "What this rate was in this period is not known here."}
    values = [value for _, value in found.changes]
    changed = [point for point in found.changes if point[0] > found.start]

    def at(point):
        return {"value": point[1], "in_force_since": point[0].isoformat()}

    return {"from": found.start.isoformat(), "to": found.end.isoformat(),
            "at_start": at(found.changes[0]), "at_end": at(found.changes[-1]),
            "changes": [[day.isoformat(), value] for day, value in changed],
            "lowest": min(values), "highest": max(values), "change": round(values[-1] - values[0], 6),
            "note": ("This rate is recorded only when it changes, and each value stays in force until the next. "
                     "It is known for every day from `from` to `to`; the days between changes are not missing. "
                     + (f"It changed {len(changed)} time{'s' if len(changed) != 1 else ''} in this period."
                        if changed else "It did not change in this period."))}


def parse_day(name: str, raw, *, end: bool = False) -> date | None:
    """`2024`, `2024-06` or `2024-06-30`."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"\d{4}", text):
            return date(int(text), 12, 31) if end else date(int(text), 1, 1)
        if re.fullmatch(r"\d{4}-\d{2}", text):
            year, month = map(int, text.split("-"))
            if not end:
                return date(year, month, 1)
            return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"`{name}` must be a date such as 2024-06-30, got {text!r}") from None


def lookup(db: Session, query: str = "", start=None, end=None) -> dict:
    """The tool's answer: matching indicators, with history when a period is given."""
    first, last = parse_day("start_date", start), parse_day("end_date", end, end=True)
    if first and last and first > last:
        raise ValueError("`start_date` is after `end_date`")
    query = str(query or "").strip()
    if not query:
        return {"available": [{"id": i.key, "name": i.name} for i in indicators(db)],
                "note": "Name one of these in `query` to get its value."}
    matches = search(db, query)
    if not matches:
        return {"results": [], "count": 0,
                "note": "No indicator held here matches.",
                "available": [i.name for i in indicators(db)]}
    results = []
    for indicator in matches:
        row = latest_payload(indicator)
        if first or last:
            past = (in_force_payload(in_force(db, indicator, first, last)) if indicator.holds
                    else history_payload(history(db, indicator, first, last)))
            row["history"] = {**past, "source": indicator.history_source}
        results.append(row)
    return {"results": results, "count": len(results)}
