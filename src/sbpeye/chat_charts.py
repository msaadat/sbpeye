"""Charts in a chat answer: asked for by the model, drawn by the app.

Asked for a graph with no way to make one, the model drew it out of block characters. Now
it writes a fence saying what to draw:

    ```chart
    {"type": "line", "indicator": "kibor_6m_offer", "start": "2026-06", "end": "2026-11"}
    ```
    ```chart
    {"type": "line", "indicators": ["kibor_6m_offer", "policy_rate"], "start": "2026-06"}
    ```
    ```chart
    {"type": "bar", "title": "KIBOR offer by tenor", "unit": "%",
     "data": [{"label": "3-month", "value": 11.2}, {"label": "6-month", "value": 11.35}]}
    ```

A rate or series names an indicator and its values are read from the database, so the
model never writes them. Bars and pies of anything else carry their own figures, and each
must appear in something the model was given during the turn. That catches an invented
figure; it cannot tell that a real one was put against the wrong label.

`resolve_charts` runs before the answer is saved. A chart that cannot be drawn becomes a
sentence saying why, because the prose around it usually says "the chart below". What is
saved is all a chart needs in order to be drawn, copied or exported without the turn.
"""

from __future__ import annotations

import json
import math
import re
from bisect import bisect_left
from datetime import date
from typing import Any, Iterable

from sqlalchemy.orm import Session

from . import economic_analysis, economic_data
from .citation_handles import TOKEN_PATTERN

TYPES = ("line", "bar", "pie", "scatter")
MAX_CHARTS = 4
MAX_ITEMS = 30
#: One line for each colour the page has.
MAX_SERIES = 6
#: Past this a column per value is a smear, and the same values are drawn as a line.
MAX_COLUMNS = 60
MAX_TEXT = 120
NOT_CHECKED = "*A chart was left out: it could not be checked.*"

#: An answer cut off inside a chart leaves the fence open, hence the `\Z`.
CHART_BLOCK = re.compile(
    r"^[ \t]*```chart[ \t]*\r?\n(.*?)(?:^[ \t]*```[ \t]*\r?$|\Z)", re.DOTALL | re.MULTILINE)
_NUMBER = re.compile(r"\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?")


class ChartError(ValueError):
    """Why a chart is not drawn, in words for the reader."""


def numbers_in(texts: Iterable[str]) -> list[float]:
    """Every figure in the texts, sorted and without its sign ("fell 3.2%", "(1,204)")."""
    found = {float(match.replace(",", "")) for text in texts for match in _NUMBER.findall(text or "")}
    return sorted(found)


def _was_given(value: float, known: list[float]) -> bool:
    """Whether a figure was read, as it stands or rounded to the places it is shown with."""
    text = repr(abs(value))
    places = 0 if "e" in text or text.endswith(".0") else len(text.partition(".")[2])
    slack = 0.5 * 10 ** -places + 1e-9
    at = bisect_left(known, abs(value) - slack)
    return at < len(known) and known[at] <= abs(value) + slack


def _text(value: Any) -> str:
    """A title, label or unit on one line, with any citation reduced to its name."""
    text = TOKEN_PATTERN.sub(lambda match: (match.group(3) or "").strip(), str(value or ""))
    # A fence inside the JSON would end the block early when it is read back.
    return " ".join(text.replace("`", "'").split())[:MAX_TEXT]


def _one_series(found: economic_data.Indicator, kind: str, start: date | None, end: date | None, db: Session) -> dict:
    named = {"indicator": found.key, "title": found.name, "unit": found.unit or "", "source": found.history_source}
    if found.holds:
        known = economic_data.in_force(db, found, start, end)
        if known is None or known.start == known.end:
            raise ChartError(f"what {found.name} was in that period is not known here")
        # `step` is what stops the page sloping a line between two changes.
        kind, points, extra = "line", known.levels, {"step": True}
        count = sum(day > known.start for day, _ in known.changes)
    else:
        points, extra = economic_data.history(db, found, start, end), {}
        count = len(points)
        if count < 2:
            raise ChartError(f"fewer than two values of {found.name} are held for that period")
        # The real first and last days, so the chart does not grow as new values arrive.
        kind = "line" if count > MAX_COLUMNS else kind
    summary = economic_data.history_payload(points)
    return {"type": kind, **named, **extra, "start": summary["first"]["date"], "end": summary["last"]["date"],
            "count": count, **{key: summary[key] for key in ("first", "last", "lowest", "highest")}}


def _unit_family(unit: str) -> str:
    """"% p.a." and "Percent" share an axis; "PKR" and "USD million" do not."""
    text = unit.strip().lower()
    return "%" if text.startswith(("%", "percent")) else text


def _joined(names: list[str]) -> str:
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _wanted(spec: dict) -> list[str]:
    """The series named, whether as one or as a list, each once."""
    named = spec.get("indicators") or spec.get("indicator")
    return list(dict.fromkeys(str(key or "").strip() for key in (named if isinstance(named, list) else [named])))


def _series(spec: dict, db: Session) -> dict:
    held = {item.key: item for item in economic_data.indicators(db)}
    wanted = _wanted(spec)
    if not all(key in held for key in wanted):
        raise ChartError("it does not name a rate or series held here" if len(wanted) == 1
                         else "one of its series is not a rate or series held here")
    if len(wanted) > MAX_SERIES:
        raise ChartError(f"it has {len(wanted)} series and at most {MAX_SERIES} can be told apart")
    try:
        start = economic_data.parse_day("start", spec.get("start"))
        end = economic_data.parse_day("end", spec.get("end"), end=True)
    except ValueError:
        raise ChartError("its dates could not be read") from None
    if len(wanted) == 1:
        return _one_series(held[wanted[0]], spec["type"], start, end, db)
    units = list(dict.fromkeys(held[key].unit or "" for key in wanted))
    if len({_unit_family(unit) for unit in units}) > 1:
        raise ChartError("its series are in different units, which one scale cannot show")
    lines = [_one_series(held[key], "line", start, end, db) for key in wanted]
    for line in lines:
        del line["type"]
    return {"type": "line", "title": _joined([line["title"] for line in lines]),
            "unit": units[0] if len(units) == 1 else "%",
            "source": "; ".join(dict.fromkeys(line["source"] for line in lines)),
            "start": min(line["start"] for line in lines), "end": max(line["end"] for line in lines),
            "series": lines}


def _items(spec: dict, known: list[float]) -> dict:
    rows = spec.get("data")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ChartError("it has no figures")
    if len(rows) > MAX_ITEMS:
        raise ChartError(f"it has {len(rows)} figures and at most {MAX_ITEMS} can be shown clearly")
    data = []
    for row in rows:
        label, value = _text(row.get("label")), row.get("value")
        if not label or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ChartError("one of its figures has no name or is not a number")
        if not _was_given(value, known):
            # Without the figure: this note is history next turn, where it would vouch for it.
            raise ChartError(f"its figure for {label} was not found in what was read for this answer")
        data.append({"label": label, "value": value})
    if spec["type"] == "pie" and (len(data) < 2 or min(row["value"] for row in data) < 0
                                  or not any(row["value"] for row in data)):
        raise ChartError("a pie needs at least two parts, none of them negative")
    title = _text(spec.get("title"))
    if not title:
        raise ChartError("it has no title")
    return {"type": spec["type"], "title": title, "unit": _text(spec.get("unit"))[:24], "data": data}


def _not_worked_out(error: ValueError) -> ChartError:
    """Why, in fixed words: the error quotes the model's own text, and a figure in it would be
    vouched for next turn by the note this becomes."""
    return ChartError(getattr(error, "reason", economic_analysis.AnalysisError.reason))


def _scatter(spec: dict, db: Session) -> dict:
    x_ref = str(spec.get("x") or "").strip()
    y_ref = str(spec.get("y") or "").strip()
    if not x_ref or not y_ref:
        raise ChartError("a scatter chart needs both `x` and `y` indicators")
    try:
        start = economic_data.parse_day("start", spec.get("start"))
        end = economic_data.parse_day("end", spec.get("end"), end=True)
        through = economic_data.parse_day("through", spec.get("through"), end=True)
    except ValueError:
        raise ChartError("its dates could not be read") from None
    raw_fit = spec.get("fit", "linear")
    fit = "none" if raw_fit in (None, False, "", "none") else str(raw_fit).strip().lower()
    raw_lag = spec.get("lag", 0)
    if raw_lag is None:
        raw_lag = 0
    if not isinstance(raw_lag, int) or isinstance(raw_lag, bool):
        raise ChartError("its lag must be a whole number")
    try:
        result = economic_analysis.scatter_data(
            db, x_ref, y_ref,
            start=start, end=end,
            freq=spec.get("freq") or "auto",
            agg=spec.get("agg") or "mean",
            transform=spec.get("transform") or "level",
            lag=raw_lag,
            fit=fit,
            through=through,
        )
    except ValueError as error:
        raise _not_worked_out(error) from None
    regression = None
    if result["regression"]:
        regression = {k: v for k, v in result["regression"].items() if k != "line"}
    return {
        "type": "scatter",
        "x": result["x"],
        "y": result["y"],
        "title": result["title"],
        "source": result["source"],
        # The days measured. The page asks with these again, and gets the same points.
        "start": result["start"],
        "end": result["end"],
        **({"through": result["through"]} if result["through"] else {}),
        "freq": result["freq"],
        "agg": result["agg"],
        "transform": result["transform"],
        "lag": result["lag"],
        "fit": fit,
        "count": result["count"],
        **({"regression": regression} if regression else {}),
    }


def _derived(spec: dict, db: Session) -> dict:
    kind = str(spec.get("derived") or "").strip().lower()
    wanted = _wanted(spec)
    if not wanted or not all(wanted):
        raise ChartError("a derived chart needs at least one rate or series held here")
    try:
        start = economic_data.parse_day("start", spec.get("start"))
        end = economic_data.parse_day("end", spec.get("end"), end=True)
        through = economic_data.parse_day("through", spec.get("through"), end=True)
    except ValueError:
        raise ChartError("its dates could not be read") from None
    raw_window = spec.get("window")
    if raw_window is not None and (not isinstance(raw_window, int) or isinstance(raw_window, bool)):
        raise ChartError("its rolling window must be a whole number")
    try:
        computed = economic_analysis.derived_data(
            db, kind, wanted,
            start=start, end=end,
            freq=spec.get("freq") or "auto",
            agg=spec.get("agg") or "mean",
            window=raw_window,
            through=through,
        )
    except ValueError as error:
        raise _not_worked_out(error) from None

    summaries = []
    for line in computed["lines"]:
        pts = economic_analysis.held_points(line)
        hist = economic_data.history_payload(pts)
        summaries.append({
            "title": line["label"],
            "unit": line["unit"],
            "source": computed["source"],
            "start": hist["first"]["date"],
            "end": hist["last"]["date"],
            "count": hist["count"],
            **{key: hist[key] for key in ("first", "last", "lowest", "highest")},
        })

    base = {
        "type": "line",
        "derived": computed["kind"],
        "indicators": computed["indicators"],
        "freq": computed["freq"],
        "agg": computed["agg"],
        **({"window": computed["window"]} if computed["window"] is not None else {}),
        "title": computed["title"],
        "unit": computed["unit"],
        "source": computed["source"],
        "start": computed["start"],
        "end": computed["end"],
        **({"through": computed["through"]} if computed["through"] else {}),
    }
    if len(summaries) == 1:
        only = summaries[0]
        return {**base, "count": only["count"], **{k: only[k] for k in ("first", "last", "lowest", "highest")}}
    return {**base, "series": summaries}


def _resolve(source: str, db: Session, known: list[float]) -> dict:
    try:
        spec = json.loads(source)
    except ValueError:
        raise ChartError("its description could not be read") from None
    if not isinstance(spec, dict) or spec.get("type") not in TYPES:
        raise ChartError(f"only {', '.join(TYPES[:-1])} and {TYPES[-1]} charts can be drawn")
    if spec["type"] == "scatter":
        return _scatter(spec, db)
    if spec.get("derived"):
        if spec["type"] != "line":
            raise ChartError("derived series can only be drawn as a line chart")
        return _derived(spec, db)
    of_series = spec.get("indicator") or spec.get("indicators")
    if spec["type"] == "pie" and of_series:
        raise ChartError("values over time are not parts of a whole, so a pie cannot show them")
    if of_series:
        return _series(spec, db)
    if spec["type"] == "line":
        raise ChartError("a line needs a rate or series held here")
    return _items(spec, known)


def resolve_charts(answer: str, db: Session, given: Iterable[str]) -> str:
    """The answer with each chart checked and completed, or replaced by why it is missing."""
    if not CHART_BLOCK.search(answer or ""):
        return answer
    known = numbers_in(given)
    drawn = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal drawn
        try:
            if drawn >= MAX_CHARTS:
                raise ChartError(f"an answer shows at most {MAX_CHARTS}")
            chart = _resolve(match.group(1), db, known)
        except ChartError as error:
            return f"*A chart was left out: {error}.*"
        drawn += 1
        # `checked` is what the page draws on: a stream it stopped early carries the model's
        # own version of the chart, which nothing has looked at.
        chart["checked"] = True
        return f"```chart\n{json.dumps(chart, ensure_ascii=False)}\n```"

    return CHART_BLOCK.sub(replace, answer)


def _figure(value: float) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"


def _coefficient(value: float) -> str:
    """Four digits that count, however small: per cent on USD million is 0.0007564."""
    if not value or abs(value) >= 1:
        return _figure(value)
    return f"{value:.{3 - math.floor(math.log10(abs(value)))}f}".rstrip("0")


def _series_in_words(line: dict) -> str:
    """Opened by the caller's bracket: "61 values). First 11 on ..."."""
    at = {key: f"{_figure(line[key]['value'])} on {line[key]['date']}" for key in ("first", "last", "lowest", "highest")}
    noun = "change" if line.get("step") else "value"
    return (f"{line['count']:,} {noun}{'s' if line['count'] != 1 else ''}). First {at['first']}, last {at['last']}, "
            f"lowest {at['lowest']}, highest {at['highest']}.")


def charts_as_text(content: str | None) -> str:
    """Saved charts as words and tables, for a file read where nothing can draw them."""

    def replace(match: re.Match[str]) -> str:
        try:
            chart = json.loads(match.group(1))
            if chart.get("type") == "scatter":
                reg = chart.get("regression") or {}
                parts = [f"{chart['count']:,} aligned observations ({chart.get('freq') or 'auto'})"]
                if "slope" in reg and "intercept" in reg:
                    sign = "+" if reg["intercept"] >= 0 else "-"
                    parts.append(f"OLS fit: y = {_coefficient(reg['slope'])}x {sign} {_coefficient(abs(reg['intercept']))}")
                if reg.get("r_squared") is not None:
                    parts.append(f"R² = {_figure(reg['r_squared'])}")
                if reg.get("r") is not None:
                    parts.append(f"r = {_figure(reg['r'])}")
                return (f"**{chart['title']}, {chart['start']} to {chart['end']}** "
                        f"(scatter chart: {'; '.join(parts)}). Source: {chart['source']}.")
            unit = f" ({chart['unit']})" if chart.get("unit") else ""
            if chart.get("indicator") or (chart.get("derived") and not chart.get("series")):
                return (f"**{chart['title']}{unit}, {chart['start']} to {chart['end']}** (chart of "
                        f"{_series_in_words(chart)} Source: {chart['source']}.")
            if chart.get("series"):
                return "\n".join([
                    f"**{chart['title']}{unit}, {chart['start']} to {chart['end']}**", "",
                    *(f"- {line['title']} ({_series_in_words(line)}" for line in chart["series"]),
                    "", f"Source: {chart['source']}."])
            rows = [f"| {row['label'].replace('|', '/')} | {_figure(row['value'])} |" for row in chart["data"]]
            return "\n".join([f"**{chart['title']}**", "", f"| | {chart.get('unit') or 'Value'} |", "|---|---:|", *rows])
        except (ValueError, KeyError, TypeError, AttributeError):
            return "*(chart)*"

    return CHART_BLOCK.sub(replace, content or "")
