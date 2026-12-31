"""The headline rates SBP shows on its homepage: policy rate, KIBOR, reserves, USD/PKR and
the latest auction cut-offs.

This is the freshest place SBP publishes them and needs no key. It is a page rather than a
feed, so every figure is found by its own label and an unfamiliar label is skipped, never
guessed at. A page that yields no policy rate and no KIBOR has changed shape, and raises.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from bs4 import BeautifulSoup, Tag
from sqlalchemy.orm import Session

from ..models import EcoDataSeries, EcoRate
from .circulars import HEADERS, _get_sbp

HOMEPAGE_URL = "https://www.sbp.org.pk/"


def utcnow() -> datetime:
    """UTC without a zone, which is how the database holds every time."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class HomepageRatesChanged(RuntimeError):
    """SBP's homepage no longer shows the rates where this module looks for them."""


@dataclass(frozen=True)
class Rate:
    key: str
    name: str
    category: str
    value: float | None
    unit: str
    as_of: date | None = None
    value_text: str | None = None


_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_DAY_FIRST = re.compile(r"(\d{1,2})\s*-\s*([A-Za-z]{3,9})\s*-\s*(\d{4}|\d{2})\b")
_MONTH_FIRST = re.compile(r"([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})")
_NUMBER = re.compile(r"^-?\d[\d,]*(?:\.\d+)?\s*%?$")
_TENOR = re.compile(r"^(\d{1,2})\s*-\s*([MYW])$", re.IGNORECASE)


def _text(node: Tag | None) -> str:
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def parse_date(text: str) -> date | None:
    """`18- December - 2026`, `29-Dec-26` or `Dec 23, 2026`."""
    if match := _DAY_FIRST.search(text or ""):
        day, month, year = match.groups()
    elif match := _MONTH_FIRST.search(text or ""):
        month, day, year = match.groups()
    else:
        return None
    number = _MONTHS.get(month[:3].lower())
    if number is None:
        return None
    try:
        return date(int(year) + (2000 if len(year) == 2 else 0), number, int(day))
    except ValueError:
        return None


def parse_number(text: str) -> float | None:
    text = (text or "").strip()
    return float(text.rstrip("% ").replace(",", "")) if _NUMBER.match(text) else None


def _tenor(text: str) -> tuple[str, str] | None:
    """`6-M` as the key part `6m` and the words `6-month`."""
    match = _TENOR.match(text.strip())
    if not match:
        return None
    count, unit = match[1], match[2].upper()
    return f"{count}{unit.lower()}", f"{count}-{ {'M': 'month', 'Y': 'year', 'W': 'week'}[unit]}"


def _rows(table: Tag | None) -> list[list[str]]:
    return [[_text(cell) for cell in row.find_all("td")]
            for row in (table.find_all("tr") if table else [])]


def _policy(box: Tag) -> list[Rate]:
    labels = (("policy", "policy_rate", "SBP policy (target) rate"),
              ("ceiling", "reverse_repo_ceiling", "SBP overnight reverse repo rate (corridor ceiling)"),
              ("floor", "repo_floor", "SBP overnight repo rate (corridor floor)"))
    rates = []
    for figure in box.find_all("span"):
        value = parse_number(_text(figure))
        label = _text(figure.find_previous_sibling("p")).lower()
        for word, key, name in labels:
            if value is not None and word in label:
                rates.append(Rate(key, name, "Policy rate", value, "% p.a."))
    return rates


def _reserves(box: Tag) -> list[Rate]:
    as_of = parse_date(_text(box.find("h5")))
    labels = (("total", "reserves_total", "Total liquid foreign exchange reserves"),
              ("sbp", "reserves_sbp", "Foreign exchange reserves held by SBP"),
              ("bank", "reserves_banks", "Foreign exchange reserves held by banks"))
    rates = []
    for label in box.find_all("p"):
        value = parse_number(_text(label.find_next_sibling("h4")))
        words = _text(label).lower()
        match = next(((key, name) for word, key, name in labels if word in words), None)
        if value is not None and match:
            rates.append(Rate(*match, "Reserves", value, "USD million", as_of))
    return rates


def _money_market(box: Tag) -> list[Rate]:
    rates = []
    repo = parse_number(_text(box.find("span")))
    if repo is not None and "overnight repo" in _text(box).lower():
        rates.append(Rate("overnight_repo", "Weighted average overnight repo rate", "Money market",
                          repo, "% p.a.", parse_date(_text(box.find("small")))))
    heading = next((h for h in box.find_all("h5") if "kibor" in _text(h).lower()), None)
    if heading:
        as_of = parse_date(_text(heading))
        for row in _rows(heading.find_next("table")):
            tenor = _tenor(row[0]) if len(row) == 3 else None
            if not tenor:
                continue
            for side, cell in (("bid", row[1]), ("offer", row[2])):
                value = parse_number(cell)
                if value is not None:
                    rates.append(Rate(f"kibor_{tenor[0]}_{side}", f"KIBOR {tenor[1]} {side}",
                                      "KIBOR", value, "% p.a.", as_of))
    return rates


def _usd_pkr(box: Tag) -> list[Rate]:
    as_of = parse_date(_text(box))
    rates = []
    for label in box.find_all("p"):
        words = _text(label).lower()
        value = parse_number(_text(label.find_next_sibling("h4")))
        if value is None:
            continue
        if "m2m" in words or "revaluation" in words:
            rates.append(Rate("usd_pkr_m2m", "USD/PKR exchange rate, mark-to-market revaluation",
                              "Exchange rate", value, "PKR per USD", as_of))
        elif words in ("bid", "offer"):
            rates.append(Rate(f"usd_pkr_average_{words}", f"USD/PKR exchange rate, weighted average for customers, {words}",
                              "Exchange rate", value, "PKR per USD", as_of))
    return rates


# Matched in order against the heading above each auction table.
_AUCTIONS = (
    (("mtb",), "mtb", "Market Treasury Bill (T-bill)"),
    (("floating", "quarterly"), "pib_floating_quarterly", "Floating-rate PIB, quarterly coupon"),
    (("floating", "half"), "pib_floating_half_yearly", "Floating-rate PIB, half-yearly coupon"),
    (("fixed", "pib"), "pib_fixed", "Fixed-rate Pakistan Investment Bond (PIB)"),
    (("gis", "frr"), "gis_frr", "GoP Ijara Sukuk, fixed rental rate"),
    (("gis", "vrr"), "gis_vrr", "GoP Ijara Sukuk, variable rental rate"),
)


def _auctions(box: Tag) -> list[Rate]:
    rates = []
    for card in box.select(".box-small"):
        heading = _text(card.find("p")).lower()
        found = next(((key, name) for words, key, name in _AUCTIONS
                      if all(word in heading for word in words)), None)
        if not found:
            continue
        key, name = found
        sukuk = key.startswith("gis")
        rows = _rows(card.find("table"))
        as_of = next((parsed for row in rows if len(row) == 1 and (parsed := parse_date(row[0]))), None)
        for row in rows:
            tenor = _tenor(row[0]) if len(row) == 2 else None
            if not tenor or not row[1]:
                continue
            value = parse_number(row[1])
            rates.append(Rate(
                f"{key}_{tenor[0]}", f"{name}, {tenor[1]}, cut-off {'rental rate or price' if sukuk else 'yield'}",
                "Auction cut-offs", value, "rental rate or price" if sukuk else "% p.a.", as_of,
                None if value is not None else row[1]))
    return rates


_BOXES = (("policy rate", _policy), ("foreign exchange reserves", _reserves),
          ("money market", _money_market), ("pkr rates", _usd_pkr), ("cut-off rates", _auctions))


def parse_homepage_rates(html: bytes | str) -> list[Rate]:
    soup = BeautifulSoup(html, "html.parser")
    rates: dict[str, Rate] = {}
    for title in soup.select(".ecoDataSwiper .box > h4.eco-data-title"):
        heading = _text(title).lower()
        for words, read in _BOXES:
            if words in heading:
                rates.update((rate.key, rate) for rate in read(title.parent))
                break
    if "policy_rate" not in rates and not any(key.startswith("kibor_") for key in rates):
        raise HomepageRatesChanged(
            "SBP's homepage answered, but the policy rate and KIBOR were not where they used to be.")
    return list(rates.values())


def save_observations(db: Session, name: str, observations: dict[date, float]) -> int:
    """Insert or correct dated values for one series. Returns how many changed. No commit."""
    if not observations:
        return 0
    held = {row.date.date(): row for row in db.query(EcoDataSeries).filter(EcoDataSeries.name == name)}
    changed = 0
    for day, value in observations.items():
        row = held.get(day)
        if row is None:
            db.add(EcoDataSeries(name=name, date=datetime(day.year, day.month, day.day), value=value))
        elif row.value != value:
            row.value = value
        else:
            continue
        changed += 1
    return changed


def refresh_homepage_rates(db: Session, now: datetime | None = None) -> int:
    """Read the homepage and store what it shows. Returns the number of rates.

    A rate that has left the page keeps its old row and its old `checked_at`, so it reads as
    an old figure rather than vanishing or passing for a current one.
    """
    response = _get_sbp(HOMEPAGE_URL, headers=HEADERS)
    rates = parse_homepage_rates(response.content)
    now = now or utcnow()
    for order, rate in enumerate(rates):
        db.merge(EcoRate(
            key=rate.key, name=rate.name, category=rate.category, value=rate.value,
            value_text=rate.value_text, unit=rate.unit, as_of=rate.as_of, checked_at=now,
            sort_order=order))
        if rate.as_of and rate.value is not None:
            save_observations(db, rate.key, {rate.as_of: rate.value})
    db.commit()
    return len(rates)
