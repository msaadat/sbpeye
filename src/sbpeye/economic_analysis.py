"""Statistical analysis and period alignment over SBP's stored economic data.

Reads only. Built on top of `economic_data`, using the full un-thinned observation history
stored in SQLite. Shared by the chat tool (`analyze_economic_data`), the MCP server, chart
validation (`chat_charts`), and the chart data routes (`/api/ecodata/scatter`, `/api/ecodata/derived`).

Key domain rules enforced here:
- Step-held rates (`HOLDS_UNTIL_CHANGED`, e.g. policy rate) are never joined by exact change
  dates; they are evaluated as in force over the requested period (time-weighted mean or
  period-end level), never extrapolated before the first recorded date or past `known_until`.
- Mixed-frequency series (daily, weekly, monthly, quarterly, annual) are aligned by calendar
  period rather than exact timestamp, downsampling higher-frequency series to the coarsest
  frequency unless `freq` is specified explicitly. Never to a finer one than a series has.
- A year ends where the annual series' own years end: SBP's GDP year is July to June.
- Nothing outside the requested dates is measured. Earlier values are read only as the base of
  a change, a lag or a rolling window.
- A period that is only partly held is left out of a sum, and named in `notes` otherwise.
- Statistical results include sample size, overlap dates, alignment details, and plain-language
  diagnostics (small sample, residual autocorrelation in levels).
"""

from __future__ import annotations

import calendar
import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from . import economic_data

OPERATIONS = ("summary", "correlation", "cross_correlation", "regression", "derived")
DERIVED_KINDS = ("spread", "ratio", "index", "rolling_mean", "rolling_std", "rolling_corr")
FREQUENCIES = ("auto", "D", "W", "M", "Q", "Y")
AGGREGATIONS = ("mean", "last", "sum")
TRANSFORMS = ("level", "diff", "pct_change", "yoy_diff", "yoy_pct")

MAX_PREDICTORS = 6
MAX_LAG = 24
MAX_WINDOW = 365
_FREQ_ORDER = {"D": 0, "W": 1, "M": 2, "Q": 3, "Y": 4}
_FREQ_NAMES = {"D": "daily", "W": "weekly", "M": "monthly", "Q": "quarterly", "Y": "annual"}
_PERIOD_NAMES = {"D": "trading day", "W": "week", "M": "month", "Q": "quarter", "Y": "year"}
#: How many values of a finer series make a whole period of a coarser one.
_WHOLE = {("M", "Q"): 3, ("M", "Y"): 12, ("Q", "Y"): 4}
_EASYDATA_FREQ = re.compile(r"^TS_[A-Z0-9_]+_(D|W|M|Q|Y|AH)\.")


class AnalysisError(ValueError):
    """Why an analysis cannot be run. The message may quote what was asked for.

    `reason` never does. It is what a saved answer says in place of a chart, and figures in a
    saved answer count as read on the next turn.
    """
    reason = "its values could not be worked out for these series, dates and settings"


class UnknownIndicatorError(AnalysisError):
    reason = "one of its series does not match a single rate or series held here"


class UnitMismatchError(AnalysisError):
    reason = "its series are in different units, so one cannot be taken from the other"


class NonPositiveBaseError(AnalysisError):
    reason = "one of its series is zero or negative at times, so a percentage change or an index of it means nothing"


class TooFewValuesError(AnalysisError):
    reason = "too few values are held for its series in that period"


# ------------------------------------------------------------------ exact p-values (no scipy)


def _betacf(a: float, b: float, x: float) -> float:
    """Lentz's continued fraction for the regularized incomplete beta function."""
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) for 0 <= x <= 1."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def student_t_pvalue(t_stat: float, df: int) -> float | None:
    """Exact two-sided p-value for a Student-t statistic."""
    if df <= 0 or not math.isfinite(t_stat):
        return None
    x = df / (df + t_stat * t_stat)
    return max(0.0, min(1.0, _betainc(0.5 * df, 0.5, x)))


def f_pvalue(f_stat: float, df1: int, df2: int) -> float | None:
    """Exact upper-tail p-value for an F statistic."""
    if df1 <= 0 or df2 <= 0 or not math.isfinite(f_stat) or f_stat < 0.0:
        return None
    if f_stat == 0.0:
        return 1.0
    x = df2 / (df2 + df1 * f_stat)
    return max(0.0, min(1.0, _betainc(0.5 * df2, 0.5 * df1, x)))


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _significant(value: float | None, digits: int = 6) -> float | None:
    """For a slope: per cent on USD million is small, and fixed decimals would leave one digit."""
    if value is None or not math.isfinite(value):
        return None
    return float(f"{value:.{digits}g}")


def _unit_family(unit: str | None) -> str:
    text = (unit or "").strip().lower()
    return "%" if text.startswith(("%", "percent")) else text


def _effective_unit(indicator: economic_data.Indicator, transform: str) -> str:
    """The unit of what was measured, which a transform can change."""
    if transform in ("pct_change", "yoy_pct"):
        return "%"
    if transform in ("diff", "yoy_diff") and _unit_family(indicator.unit) == "%":
        return "percentage points"
    return indicator.unit or ""


def _measure_label(indicator: economic_data.Indicator, transform: str, lag: int, freq: str) -> str:
    """What one axis or column holds: a change or an earlier value is not the level on that day."""
    text = indicator.name + {
        "level": "",
        "diff": f", {_FREQ_NAMES[freq]} change",
        "pct_change": f", {_FREQ_NAMES[freq]} % change",
        "yoy_diff": ", change on a year earlier",
        "yoy_pct": ", % change on a year earlier",
    }[transform]
    if lag:
        count = abs(lag)
        text += f", {count} {_PERIOD_NAMES[freq]}{'s' if count != 1 else ''} {'earlier' if lag > 0 else 'later'}"
    return text


def _joined(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


# ------------------------------------------------------------------ indicator resolution


def resolve_indicator(db: Session, ref: str) -> economic_data.Indicator:
    """Resolve an exact indicator key or a natural-language query to a single Indicator."""
    text = str(ref or "").strip()
    if not text:
        raise AnalysisError("Indicator name or id is required.")
    held = economic_data.indicators(db)
    by_key = {item.key: item for item in held}
    if text in by_key:
        return by_key[text]
    # Also accept EasyData twin keys directly (e.g. TS_GP_IR_SIRPR_AH.SBPOL0030 -> policy_rate)
    for item in held:
        if text in item.history:
            return item
    matches = economic_data.search(db, text)
    # One shared word is enough to be found, not to be the same thing: "real interest rate"
    # finds real GDP growth, and "core inflation" finds the headline rate.
    whole = [item for item in matches if economic_data.names_every_word(item, text)]
    if len(whole) == 1:
        return whole[0]
    if whole:
        choices = ", ".join(f"{m.key} ({m.name})" for m in whole[:6])
        raise UnknownIndicatorError(f"'{text}' matches multiple indicators: {choices}. Pass an exact indicator id.")
    if matches:
        choices = ", ".join(f"{m.key} ({m.name})" for m in matches[:6])
        raise UnknownIndicatorError(
            f"No indicator held here is '{text}'. The nearest, which may measure something else: {choices}. "
            "Pass an exact indicator id if one of them is meant.")
    available = ", ".join(f"{item.key} ({item.name})" for item in held[:12])
    raise UnknownIndicatorError(f"No indicator held here matches '{text}'. Available include: {available}")


def infer_frequency(indicator: economic_data.Indicator, points: list[tuple[date, float]]) -> str:
    """Native frequency code: 'step', 'D', 'W', 'M', 'Q', or 'Y'."""
    if indicator.holds:
        return "step"
    for name in indicator.history:
        match = _EASYDATA_FREQ.match(name)
        if match:
            code = match.group(1)
            return "step" if code == "AH" else code
    if len(points) < 2:
        return "D"
    gaps = sorted((points[i][0] - points[i - 1][0]).days for i in range(1, len(points)) if points[i][0] > points[i - 1][0])
    if not gaps:
        return "D"
    median = gaps[len(gaps) // 2]
    if median <= 3:
        return "D"
    if median <= 10:
        return "W"
    if median <= 45:
        return "M"
    if median <= 120:
        return "Q"
    return "Y"


# ------------------------------------------------------------------ period alignment


def _period_key(day: date, freq: str, year_end: int = 12) -> date:
    """The last day of the period containing `day`. A year ends with the month `year_end`."""
    if freq == "D":
        return day
    if freq == "W":
        # ISO week ending Sunday
        return day + timedelta(days=6 - day.weekday())
    if freq == "M":
        return _month_end(day.year, day.month)
    if freq == "Q":
        return _month_end(day.year, ((day.month - 1) // 3 + 1) * 3)
    if freq == "Y":
        return _month_end(day.year + (day.month > year_end), year_end)
    raise AnalysisError(f"Unsupported frequency {freq!r}")


def _month_end(year: int, month: int) -> date:
    """`month` may run past December or before January."""
    after = date(year + month // 12, month % 12 + 1, 1)
    return after - timedelta(days=1)


def _period_start(period_end: date, freq: str) -> date:
    if freq == "D":
        return period_end
    if freq == "W":
        return period_end - timedelta(days=6)
    return _month_end(period_end.year, period_end.month - {"M": 1, "Q": 3, "Y": 12}[freq]) + timedelta(days=1)


def _move_period(period_end: date, freq: str, count: int) -> date:
    if freq in ("D", "W"):
        # A day series has no weekends, so a little further than asked is read.
        return period_end + timedelta(days=count * (7 if freq == "W" else 2) + (7 if freq == "D" else 0))
    return _month_end(period_end.year, period_end.month + count * {"M": 1, "Q": 3, "Y": 12}[freq])


@dataclass(frozen=True)
class _OnPeriods:
    """One series by period: its values, the last day each was measured to, and which are partial."""
    values: dict[date, float]
    measured_to: dict[date, date]
    partial: frozenset[date]


def _step_on_periods(
    found: economic_data.InForce,
    periods: list[date],
    freq: str,
    agg: str,
    start: date | None,
    end: date | None,
) -> _OnPeriods:
    """A step-held rate over each period, never beyond the days it is known for or `end`. The
    period `start` falls in is measured from there; earlier ones are whole, as a base."""
    changes = found.changes  # sorted [(day, val), ...], changes[0][0] <= found.start
    last = min(found.end, end) if end else found.end
    values: dict[date, float] = {}
    measured_to: dict[date, date] = {}
    partial = set()

    def value_on(day: date) -> float:
        val = changes[0][1]
        for change_day, change_val in changes:
            if change_day <= day:
                val = change_val
            else:
                break
        return val

    for p_end in periods:
        p_start = _period_start(p_end, freq)
        eff_start = max(p_start, found.start)
        if start and p_start < start <= p_end:
            eff_start = max(eff_start, start)
        eff_end = min(p_end, last)
        if eff_start > eff_end:
            continue
        measured_to[p_end] = eff_end
        if eff_start > p_start or eff_end < p_end:
            partial.add(p_end)
        if freq == "D" or agg == "last":
            values[p_end] = value_on(eff_end)
        else:
            # Time-weighted average over the days of the period where the rate is known
            total_days = (eff_end - eff_start).days + 1
            weighted = 0.0
            cur = eff_start
            cur_val = value_on(cur)
            for change_day, change_val in changes:
                if eff_start < change_day <= eff_end:
                    weighted += (change_day - cur).days * cur_val
                    cur = change_day
                    cur_val = change_val
            weighted += ((eff_end - cur).days + 1) * cur_val
            values[p_end] = weighted / total_days
    return _OnPeriods(values, measured_to, frozenset(partial))


def _regular_on_periods(
    points: list[tuple[date, float]],
    native: str,
    freq: str,
    agg: str,
    year_end: int,
    start: date | None,
    end: date | None,
) -> _OnPeriods:
    """Group dated observations by period, reading none after `end`, nor any before `start` in
    the period `start` falls in."""
    buckets: dict[date, list[tuple[date, float]]] = {}
    first_period = _period_key(start, freq, year_end) if start else None
    for day, val in points:
        if end and day > end:
            continue
        key = _period_key(day, freq, year_end)
        if key == first_period and day < start:
            continue
        buckets.setdefault(key, []).append((day, val))

    partial = set()
    if _FREQ_ORDER[native] < _FREQ_ORDER[freq]:
        # Weekends and holidays: a month is whole though its last day has no value.
        slack = 3 if freq == "W" else 7
        for key, held in buckets.items():
            whole = _WHOLE.get((native, freq))
            if whole:
                if len({(day.year, day.month) for day, _ in held}) < whole:
                    partial.add(key)
            elif ((held[0][0] - _period_start(key, freq)).days > slack or (key - held[-1][0]).days > slack):
                partial.add(key)

    def combine(vals: list[float]) -> float:
        if agg == "last":
            return vals[-1]
        return float(sum(vals)) if agg == "sum" else float(sum(vals) / len(vals))

    return _OnPeriods(
        {key: combine([val for _, val in held]) for key, held in buckets.items()},
        {key: held[-1][0] for key, held in buckets.items()},
        frozenset(partial),
    )


def _earlier(series: pd.Series, transform: str, freq: str) -> pd.Series:
    """What each value is compared with: the one before it, or the same period a year earlier."""
    if transform in ("diff", "pct_change"):
        return series.shift(1)
    days = list(series.index)
    found = []
    for day in days:
        if freq == "D":
            wanted = date(day.year - 1, day.month, min(day.day, 28) if day.month == 2 else day.day)
            # The last value on or before that day, across a weekend or a holiday.
            at = bisect_right(days, wanted) - 1
            found.append(series.iloc[at] if at >= 0 and (wanted - days[at]).days <= 7 else np.nan)
        else:
            wanted = day - timedelta(days=364) if freq == "W" else _month_end(day.year - 1, day.month)
            found.append(series.get(wanted, np.nan))
    return pd.Series(found, index=series.index, dtype="float64")


@dataclass(frozen=True)
class AlignedFrame:
    indicators: list[economic_data.Indicator]
    freq: str
    agg: str
    transform: str
    native_freqs: dict[str, str]
    frame: pd.DataFrame  # index = list[date], columns = unique col names
    year_end: int
    # The days actually measured, so the last is never in the future.
    start: date | None
    end: date | None
    # Series finer than `freq` are not read past this day, so each covers the same part of the
    # last period. Asked for again with it, the same rows come back however much has been added.
    through: date | None
    notes: list[str]

    @property
    def sources(self) -> str:
        return "; ".join(dict.fromkeys(ind.history_source for ind in self.indicators))

    def first_day(self, label: date, start: date | None) -> date:
        """The first day measured for the period `label` stands for."""
        p_start = _period_start(_period_key(label, self.freq, self.year_end), self.freq)
        return max(p_start, start) if start else p_start


def _normalize_transform(raw: str | None) -> str:
    text = str(raw or "level").strip().lower()
    if text == "yoy":
        return "yoy_pct"
    if text not in TRANSFORMS:
        raise AnalysisError(f"`transform` must be one of {', '.join(TRANSFORMS)}, got {raw!r}")
    return text


def _normalize_freq(raw: str | None) -> str:
    text = str(raw or "auto").strip()
    if not text or text.lower() == "auto":
        return "auto"
    upper = text.upper()
    aliases = {"DAILY": "D", "WEEKLY": "W", "MONTHLY": "M", "QUARTERLY": "Q", "ANNUAL": "Y", "YEARLY": "Y"}
    code = aliases.get(upper, upper)
    if code not in _FREQ_ORDER:
        raise AnalysisError(f"`freq` must be one of {', '.join(FREQUENCIES)}, got {raw!r}")
    return code


def _normalize_agg(raw: str | None) -> str:
    text = str(raw or "mean").strip().lower()
    if text not in AGGREGATIONS:
        raise AnalysisError(f"`agg` must be one of {', '.join(AGGREGATIONS)}, got {raw!r}")
    return text


def align_series(
    db: Session,
    indicators: list[economic_data.Indicator],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
    lags: list[int] | None = None,
    through: date | None = None,
) -> AlignedFrame:
    """Load, frequency-align, transform, lag, and inner-join one or more indicators.

    Series finer than the target frequency are read to the same day, `through`: the last day
    that all of them cover in the last period, unless one is given.
    """
    if not indicators:
        raise AnalysisError("At least one indicator is required.")
    freq_req = _normalize_freq(freq)
    agg_req = _normalize_agg(agg)
    transform_req = _normalize_transform(transform)
    if start and end and start > end:
        raise AnalysisError("`start_date` is after `end_date`")

    lag_list = list(lags) if lags is not None else [0] * len(indicators)
    if len(lag_list) != len(indicators):
        raise AnalysisError("`lags` length must match the number of indicators.")
    for lag in lag_list:
        if not isinstance(lag, int) or isinstance(lag, bool) or abs(lag) > MAX_LAG:
            raise AnalysisError(f"Each lag must be an integer between -{MAX_LAG} and {MAX_LAG}.")

    # Full histories: a change, a lag and a held rate all need what came before `start`.
    raw_histories: dict[str, list[tuple[date, float]]] = {}
    in_forces: dict[str, economic_data.InForce | None] = {}
    native_freqs: dict[str, str] = {}
    for ind in indicators:
        if ind.key not in raw_histories:
            pts = economic_data.history(db, ind)
            raw_histories[ind.key] = pts
            native_freqs[ind.key] = infer_frequency(ind, pts)
            if ind.holds:
                in_forces[ind.key] = economic_data.in_force(db, ind)

    # Choose target frequency.
    non_step = [native_freqs[ind.key] for ind in indicators if native_freqs[ind.key] != "step"]
    if freq_req == "auto":
        target_freq = max(non_step, key=lambda f: _FREQ_ORDER[f]) if non_step else "M"
    else:
        target_freq = freq_req
    for ind in indicators:
        native = native_freqs[ind.key]
        if native != "step" and _FREQ_ORDER[native] > _FREQ_ORDER[target_freq]:
            raise AnalysisError(
                f"{ind.name} is {_FREQ_NAMES[native]}, so it has no {_FREQ_NAMES[target_freq]} values. "
                f"Use `freq` '{native}' or 'auto'.")

    year_end = 12
    if target_freq == "Y":
        ends = {}
        for ind in indicators:
            if native_freqs[ind.key] == "Y" and raw_histories[ind.key]:
                ends[ind.name] = raw_histories[ind.key][-1][0].month
        if len(set(ends.values())) > 1:
            raise AnalysisError("The years of these annual series end in different months, so they cannot be compared: "
                                + ", ".join(f"{name} ({calendar.month_name[month]})" for name, month in ends.items()))
        year_end = next(iter(ends.values()), 12)

    notes: list[str] = []
    finer = {ind.key for ind in indicators if native_freqs[ind.key] != target_freq}
    if start and finer and len(finer) < len(raw_histories):
        # One value stands for the whole of its period, so the others need the whole of it too.
        first_period = _period_key(start, target_freq, year_end)
        if start > _period_start(first_period, target_freq):
            start = first_period + timedelta(days=1)
            notes.append(f"Starts on {start.isoformat()}, the first whole {_PERIOD_NAMES[target_freq]} of the period asked for.")

    def measure(through: date | None) -> tuple[pd.DataFrame, dict[str, _OnPeriods], list[str]]:
        found_notes: list[str] = []
        by_column: dict[str, _OnPeriods] = {}

        def cutoff(ind: economic_data.Indicator, lag: int) -> date | None:
            if lag < 0:
                # A later value is the point of a negative lag, as an earlier one is of a positive.
                return _move_period(_period_key(end, target_freq, year_end), target_freq, -lag) if end else None
            limits = [day for day in (end, through if ind.key in finer else None) if day]
            return min(limits) if limits else None

        for idx, (ind, lag) in enumerate(zip(indicators, lag_list)):
            if not ind.holds:
                by_column[f"s{idx}"] = _regular_on_periods(
                    raw_histories[ind.key], native_freqs[ind.key], target_freq, agg_req, year_end,
                    start, cutoff(ind, lag))
        if by_column:
            # From all that is held, since a later period of a held rate may be wanted for a lag.
            step_periods = sorted({
                _period_key(day, target_freq, year_end)
                for ind in indicators if not ind.holds for day, _ in raw_histories[ind.key]})
        else:
            # Every indicator is step-held: each period of the time they are all known for.
            known = [found for found in in_forces.values() if found is not None]
            step_periods = []
            if len(known) == len(in_forces):
                cur, last = max(found.start for found in known), min(found.end for found in known)
                while cur <= last:
                    step_periods.append(_period_key(cur, target_freq, year_end))
                    cur = step_periods[-1] + timedelta(days=1)
        for idx, (ind, lag) in enumerate(zip(indicators, lag_list)):
            if ind.holds:
                found = in_forces[ind.key]
                by_column[f"s{idx}"] = (
                    _step_on_periods(found, step_periods, target_freq, agg_req, start, cutoff(ind, lag))
                    if found is not None else _OnPeriods({}, {}, frozenset()))

        # Transform and lag each series on its full timeline, then clip to [start, end].
        columns: dict[str, pd.Series] = {}
        no_base: dict[str, pd.Series] = {}
        partial: dict[str, pd.Series] = {}
        for idx, (ind, lag) in enumerate(zip(indicators, lag_list)):
            col = f"s{idx}"
            series = by_column[col]
            left_out = set()
            if agg_req == "sum" and not ind.holds:
                left_out = set(series.partial)
                shown = [key for key in sorted(left_out)
                         if (not start or key >= start) and (not end or _period_start(key, target_freq) <= end)]
                if shown:
                    found_notes.append(
                        f"{ind.name}: left out of the totals, because not all of it is held: {_periods(shown, target_freq)}.")
            elif lag:
                # Its last period may still be filling up, out of sight of the rows it is used in.
                left_out = {key for key in series.partial if key == max(series.values)}
            items = sorted((key, val) for key, val in series.values.items() if key not in left_out)
            s = pd.Series([val for _, val in items], index=[key for key, _ in items], dtype="float64")
            part = pd.Series([float(key in series.partial) for key, _ in items], index=s.index, dtype="float64")
            bad = pd.Series(0.0, index=s.index, dtype="float64")
            if transform_req != "level" and len(s):
                base = _earlier(s, transform_req, target_freq)
                part = part.combine(_earlier(part, transform_req, target_freq), lambda a, b: max(a, b if b == b else 0.0))
                if transform_req in ("pct_change", "yoy_pct"):
                    bad = (base <= 0.0).astype("float64")
                    s = (s - base) / base.where(base != 0.0, 1.0) * 100.0
                else:
                    s = s - base
            if lag:
                s, part, bad = s.shift(lag), part.shift(lag), bad.shift(lag)
            columns[col], partial[col], no_base[col] = s, part, bad

        df = pd.DataFrame(columns)
        if not df.empty:
            df = df.sort_index()
            first = _period_key(start, target_freq, year_end) if start else None
            last = _period_key(end, target_freq, year_end) if end else None
            df = df.loc[[day for day in df.index if (not first or day >= first) and (not last or day <= last)]]
            df = df.replace([np.inf, -np.inf], np.nan).dropna()
        for col, ind in zip(columns, indicators):
            if any(no_base[col].get(day, 0.0) > 0 for day in df.index):
                raise NonPositiveBaseError(
                    f"{ind.name} is zero or negative in part of this period, so a percentage change from it has no "
                    f"meaning. Use `transform` '{'yoy_diff' if transform_req == 'yoy_pct' else 'diff'}'.")
            days = [day for day in df.index if partial[col].get(day, 0.0) > 0]
            if days:
                found_notes.append(f"{ind.name} covers only part of {_periods(days, target_freq)}.")
        return df, by_column, list(dict.fromkeys(found_notes))

    def last_days(df: pd.DataFrame, by_column: dict[str, _OnPeriods], keys: set[str]) -> list[date]:
        return [by_column[f"s{idx}"].measured_to[df.index[-1]]
                for idx, (ind, lag) in enumerate(zip(indicators, lag_list))
                if not lag and ind.key in keys and df.index[-1] in by_column[f"s{idx}"].measured_to]

    df, by_column, found_notes = measure(through)
    if through is None and len(df):
        through = min(last_days(df, by_column, finer), default=None)
        if through is not None:
            # What was left out of a total is no longer seen once nothing past `through` is read.
            left_out = [note for note in found_notes if "left out of the totals" in note]
            df, by_column, found_notes = measure(through)
            found_notes = list(dict.fromkeys(left_out + found_notes))

    first_day = last_day = None
    if len(df):
        last_period = df.index[-1]
        p_start = _period_start(df.index[0], target_freq)
        first_day = max(p_start, start) if start else p_start
        last_day = last_period
        if last_days(df, by_column, finer):
            last_day = max(last_days(df, by_column, set(raw_histories)))
        if end:
            last_day = min(last_day, end)
        # Not the end of a month that is still running.
        df.index = pd.Index([*df.index[:-1], last_day], dtype="object")

    return AlignedFrame(
        indicators=indicators,
        freq=target_freq,
        agg=agg_req,
        transform=transform_req,
        native_freqs=native_freqs,
        frame=df,
        year_end=year_end,
        start=first_day,
        end=last_day,
        through=through,
        notes=notes + found_notes,
    )


def _periods(keys: list[date], freq: str) -> str:
    """"the month ending 2026-12-31", the newest few of them."""
    shown = [key.isoformat() for key in keys[-3:]]
    text = f"the {_PERIOD_NAMES[freq]}{'s' if len(keys) > 1 else ''} ending {_joined(shown)}"
    return text + (f" and {len(keys) - 3} earlier" if len(keys) > 3 else "")


# ------------------------------------------------------------------ statistical operations


def _alignment_meta(aligned: AlignedFrame) -> dict[str, Any]:
    df = aligned.frame
    meta: dict[str, Any] = {
        "frequency": aligned.freq,
        "aggregation": aligned.agg,
        "transform": aligned.transform,
        "n": int(len(df)),
        "start": aligned.start.isoformat() if aligned.start else None,
        "end": aligned.end.isoformat() if aligned.end else None,
        **({"year_ends": calendar.month_name[aligned.year_end]} if aligned.freq == "Y" else {}),
        "native_frequencies": {ind.key: aligned.native_freqs[ind.key] for ind in aligned.indicators},
        "source": aligned.sources,
    }
    return meta


def _pearson(x: np.ndarray, y: np.ndarray) -> tuple[float | None, float | None]:
    n = len(x)
    if n < 3:
        return None, None
    sx = float(np.std(x, ddof=1))
    sy = float(np.std(y, ddof=1))
    if sx == 0.0 or sy == 0.0:
        return None, None
    r = float(np.cov(x, y, ddof=1)[0, 1] / (sx * sy))
    r = max(-1.0, min(1.0, r))
    if abs(r) >= 1.0 - 1e-15:
        return r, 0.0
    t_stat = r * math.sqrt((n - 2) / max(1e-30, 1.0 - r * r))
    return r, student_t_pvalue(t_stat, n - 2)


def _spearman(x: np.ndarray, y: np.ndarray) -> tuple[float | None, float | None]:
    if len(x) < 3:
        return None, None
    rx = pd.Series(x).rank(method="average").to_numpy(dtype="float64")
    ry = pd.Series(y).rank(method="average").to_numpy(dtype="float64")
    return _pearson(rx, ry)


def _ols(y: np.ndarray, X_cols: list[np.ndarray]) -> dict[str, Any]:
    """Ordinary Least Squares with intercept. Returns exact fit & diagnostic stats."""
    n = len(y)
    k = len(X_cols)
    df_res = n - k - 1
    if df_res <= 0:
        raise TooFewValuesError(f"Need at least {k + 2} aligned observations for {k} predictor(s); found {n}.")
    X = np.column_stack([np.ones(n, dtype="float64"), *X_cols])
    rank = int(np.linalg.matrix_rank(X))
    if rank < k + 1:
        raise AnalysisError("Predictors are constant or collinear over this period; OLS regression cannot be estimated.")
    # Reduced QR avoids squaring the condition number via X.T @ X.
    Q, R = np.linalg.qr(X, mode="reduced")
    qty = Q.T @ y
    beta = np.linalg.solve(R, qty)
    y_hat = Q @ qty
    resid = y - y_hat
    sse = float(np.dot(resid, resid))
    y_mean = float(np.mean(y))
    sst = float(np.dot(y - y_mean, y - y_mean))
    if sst <= 0.0:
        raise AnalysisError("Dependent variable is constant over this period; regression is undefined.")

    r2 = max(0.0, min(1.0, 1.0 - sse / sst))
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / df_res
    rmse = math.sqrt(sse / df_res)
    sigma2 = sse / df_res
    # diag((X.T @ X)^-1) = row squared norms of R^-1; guaranteed non-negative.
    r_inv = np.linalg.solve(R, np.eye(k + 1, dtype="float64"))
    se = np.sqrt(sigma2 * np.sum(r_inv * r_inv, axis=1))
    t_stats = np.where(se > 0, beta / se, np.nan)
    p_vals = [student_t_pvalue(float(t), df_res) for t in t_stats]

    ssr = max(0.0, sst - sse)
    f_stat = (ssr / k) / sigma2 if sigma2 > 0 else float("inf")
    f_p = f_pvalue(f_stat, k, df_res) if math.isfinite(f_stat) else 0.0

    # Durbin-Watson statistic for first-order residual autocorrelation (≈2 means none)
    dw = float(np.sum(np.diff(resid) ** 2) / sse) if sse > 0 and n >= 2 else None

    return {
        "beta": beta,
        "se": se,
        "t_stats": t_stats,
        "p_vals": p_vals,
        "y_hat": y_hat,
        "resid": resid,
        "r_squared": r2,
        "adj_r_squared": adj_r2,
        "rmse": rmse,
        "f_stat": f_stat if math.isfinite(f_stat) else None,
        "f_p_value": f_p,
        "durbin_watson": dw,
        "n": n,
        "df_residual": df_res,
    }


def summary_stats(
    db: Session,
    indicator_refs: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
) -> dict[str, Any]:
    indicators = [resolve_indicator(db, ref) for ref in indicator_refs]
    results = []
    for ind in indicators:
        # A held rate is summarised from the levels in force: a monthly mean is a rate SBP never set.
        by_day = ind.holds and _normalize_freq(freq) == "auto" and _normalize_transform(transform) == "level"
        aligned = align_series(
            db, [ind], start=start, end=end, freq="D" if by_day else freq, agg=agg, transform=transform)
        unit = _effective_unit(ind, aligned.transform)
        averaged = aligned.freq != "D" and aligned.native_freqs[ind.key] != aligned.freq
        notes = [*(["Measured over every day, from the rate in force on each."] if by_day else []), *aligned.notes]
        s = aligned.frame["s0"] if not aligned.frame.empty else pd.Series(dtype="float64")
        if s.empty:
            results.append({
                "id": ind.key, "name": ind.name, "unit": unit,
                "count": 0, "note": "No observations held for this period/transform.",
            })
            continue
        vals = s.to_numpy(dtype="float64")
        dates = list(s.index)
        min_idx = int(np.argmin(vals))
        max_idx = int(np.argmax(vals))
        first_val, last_val = float(vals[0]), float(vals[-1])
        change = last_val - first_val
        pct_change = (change / first_val * 100.0) if aligned.transform == "level" and first_val > 0.0 else None
        span_years = (dates[-1] - dates[0]).days / 365.25
        cagr = None
        if aligned.transform == "level" and span_years >= 0.95 and first_val > 0 and last_val > 0:
            cagr = ((last_val / first_val) ** (1.0 / span_years) - 1.0) * 100.0
        q10, q25, q50, q75, q90 = np.percentile(vals, [10, 25, 50, 75, 90])
        results.append({
            "id": ind.key,
            "name": ind.name,
            "unit": unit,
            "source": ind.history_source,
            "frequency": aligned.freq,
            "aggregation": aligned.agg if averaged else "none",
            "transform": aligned.transform,
            "count": int(len(vals)),
            "start": aligned.start.isoformat(),
            "end": aligned.end.isoformat(),
            "first": {"date": dates[0].isoformat(), "value": _round(first_val)},
            "last": {"date": dates[-1].isoformat(), "value": _round(last_val)},
            "mean": _round(float(np.mean(vals))),
            "median": _round(float(q50)),
            "std": _round(float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0),
            "min": {"date": dates[min_idx].isoformat(), "value": _round(float(vals[min_idx]))},
            "max": {"date": dates[max_idx].isoformat(), "value": _round(float(vals[max_idx]))},
            "percentiles": {"p10": _round(q10), "p25": _round(q25), "p75": _round(q75), "p90": _round(q90)},
            "change": _round(change),
            **({"pct_change": _round(pct_change, 4)} if pct_change is not None else {}),
            **({"cagr_pct": _round(cagr, 4)} if cagr is not None else {}),
            **({"notes": notes} if notes else {}),
        })
    return {"operation": "summary", "results": results}


def correlation_analysis(
    db: Session,
    indicator_refs: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
    lag: int = 0,
) -> dict[str, Any]:
    if len(indicator_refs) < 2:
        raise AnalysisError("Correlation requires at least two indicators.")
    if len(indicator_refs) > MAX_PREDICTORS + 1:
        raise AnalysisError(f"At most {MAX_PREDICTORS + 1} indicators can be correlated at once.")
    indicators = [resolve_indicator(db, ref) for ref in indicator_refs]
    lags = [0, lag] if (len(indicators) == 2 and lag) else [0] * len(indicators)
    aligned = align_series(db, indicators, start=start, end=end, freq=freq, agg=agg, transform=transform, lags=lags)
    df = aligned.frame
    if len(df) < 3:
        raise TooFewValuesError(f"Fewer than 3 aligned observations ({len(df)}) for these series in this period.")

    pairs = []
    for i in range(len(indicators)):
        for j in range(i + 1, len(indicators)):
            xi = df[f"s{i}"].to_numpy(dtype="float64")
            xj = df[f"s{j}"].to_numpy(dtype="float64")
            r, p = _pearson(xi, xj)
            rho, sp_p = _spearman(xi, xj)
            pairs.append({
                "series_a": {"id": indicators[i].key, "name": indicators[i].name, "unit": _effective_unit(indicators[i], aligned.transform)},
                "series_b": {"id": indicators[j].key, "name": indicators[j].name, "unit": _effective_unit(indicators[j], aligned.transform)},
                "lag_b": lags[j],
                "pearson_r": _round(r, 4),
                "p_value": _round(p, 6),
                "spearman_rho": _round(rho, 4),
                "spearman_p_value": _round(sp_p, 6),
                "n": int(len(df)),
            })
    notes = list(aligned.notes)
    if len(df) < 15:
        notes.append(f"Small sample (n={len(df)}); interpret correlation and p-values cautiously.")
    if aligned.transform == "level":
        notes.append("Computed on levels; trending macro series can show spurious correlation — compare with transform='diff' or 'pct_change'.")
    return {
        "operation": "correlation",
        "alignment": _alignment_meta(aligned),
        "pairs": pairs,
        **({"notes": notes} if notes else {}),
    }


def cross_correlation_analysis(
    db: Session,
    y_ref: str,
    x_ref: str,
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
    max_lag: int = 12,
) -> dict[str, Any]:
    if not isinstance(max_lag, int) or isinstance(max_lag, bool) or max_lag < 1 or max_lag > MAX_LAG:
        raise AnalysisError(f"`max_lag` must be an integer between 1 and {MAX_LAG}.")
    y_ind = resolve_indicator(db, y_ref)
    x_ind = resolve_indicator(db, x_ref)
    aligned = align_series(db, [y_ind, x_ind], start=start, end=end, freq=freq, agg=agg, transform=transform)
    df = aligned.frame
    if len(df) < 5:
        raise TooFewValuesError(f"Fewer than 5 aligned observations ({len(df)}) for cross-correlation.")
    capped_lag = min(max_lag, max(1, len(df) // 3))
    y_s, x_s = df["s0"], df["s1"]

    rows = []
    best = None
    for lag in range(-capped_lag, capped_lag + 1):
        paired = pd.DataFrame({"y": y_s, "x": x_s.shift(lag)}).dropna()
        if len(paired) < 3:
            continue
        r, p = _pearson(paired["x"].to_numpy(dtype="float64"), paired["y"].to_numpy(dtype="float64"))
        if r is None:
            continue
        row = {"lag": lag, "pearson_r": _round(r, 4), "p_value": _round(p, 6), "n": int(len(paired))}
        rows.append(row)
        if best is None or abs(r) > abs(best["pearson_r"]):
            best = row

    if not rows:
        raise TooFewValuesError("Could not compute cross-correlation (constant series or too few observations).")

    return {
        "operation": "cross_correlation",
        "y": {"id": y_ind.key, "name": y_ind.name, "unit": _effective_unit(y_ind, aligned.transform)},
        "x": {"id": x_ind.key, "name": x_ind.name, "unit": _effective_unit(x_ind, aligned.transform)},
        "lag_convention": "Positive lag k correlates x(t - k) with y(t), i.e. x leads y by k periods.",
        "alignment": _alignment_meta(aligned),
        "best_lag": best,
        "lags": rows,
        **({"notes": aligned.notes} if aligned.notes else {}),
    }


def regression_analysis(
    db: Session,
    y_ref: str,
    x_refs: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
    lags: list[int] | None = None,
) -> dict[str, Any]:
    if not x_refs:
        raise AnalysisError("Regression requires at least one predictor (`x`).")
    if len(x_refs) > MAX_PREDICTORS:
        raise AnalysisError(f"At most {MAX_PREDICTORS} predictors are supported.")
    y_ind = resolve_indicator(db, y_ref)
    x_inds = [resolve_indicator(db, ref) for ref in x_refs]
    pred_lags = list(lags) if lags is not None else [0] * len(x_inds)
    if len(pred_lags) != len(x_inds):
        raise AnalysisError("`lags` length must match the number of predictors in `x`.")

    aligned = align_series(
        db, [y_ind, *x_inds],
        start=start, end=end, freq=freq, agg=agg, transform=transform,
        lags=[0, *pred_lags],
    )
    df = aligned.frame
    y_arr = df["s0"].to_numpy(dtype="float64")
    x_arrs = [df[f"s{i + 1}"].to_numpy(dtype="float64") for i in range(len(x_inds))]
    fit = _ols(y_arr, x_arrs)

    intercept = {
        "estimate": _significant(float(fit["beta"][0])),
        "std_error": _significant(float(fit["se"][0])),
        "t_stat": _round(float(fit["t_stats"][0]), 4),
        "p_value": _round(fit["p_vals"][0], 6),
    }
    coefficients = []
    eq_terms = [f"{fit['beta'][0]:.4g}"]
    for i, (ind, lag) in enumerate(zip(x_inds, pred_lags)):
        coef = float(fit["beta"][i + 1])
        coefficients.append({
            "id": ind.key,
            "name": ind.name,
            "unit": _effective_unit(ind, aligned.transform),
            "lag": lag,
            "slope": _significant(coef),
            "std_error": _significant(float(fit["se"][i + 1])),
            "t_stat": _round(float(fit["t_stats"][i + 1]), 4),
            "p_value": _round(fit["p_vals"][i + 1], 6),
        })
        sign = "+" if coef >= 0 else "-"
        lag_suffix = f"(t-{lag})" if lag > 0 else (f"(t+{abs(lag)})" if lag < 0 else "")
        eq_terms.append(f"{sign} {abs(coef):.4g} * {ind.name}{lag_suffix}")

    notes = list(aligned.notes)
    if fit["n"] < 15:
        notes.append(f"Small sample (n={fit['n']}); estimates and p-values have wide uncertainty.")
    dw = fit["durbin_watson"]
    if dw is not None and (dw < 1.2 or dw > 2.8):
        hint = " Re-running with transform='diff' or 'pct_change' checks whether the relationship holds in changes." if aligned.transform == "level" else ""
        notes.append(f"Residual autocorrelation detected (Durbin-Watson = {dw:.2f}, far from 2.0); standard errors may be understated.{hint}")
    if len(x_inds) == 1:
        r, _ = _pearson(x_arrs[0], y_arr)
    else:
        r = None

    chart_hint = None
    if len(x_inds) == 1:
        chart_hint = {
            "type": "scatter",
            "x": x_inds[0].key,
            "y": y_ind.key,
            "start": aligned.start.isoformat(),
            "end": aligned.end.isoformat(),
            **({"through": aligned.through.isoformat()} if aligned.through else {}),
            "freq": aligned.freq,
            "agg": aligned.agg,
            "transform": aligned.transform,
            "lag": pred_lags[0],
            "fit": "linear",
        }

    return {
        "operation": "regression",
        "y": {"id": y_ind.key, "name": y_ind.name, "unit": _effective_unit(y_ind, aligned.transform)},
        "x": [{"id": ind.key, "name": ind.name, "unit": _effective_unit(ind, aligned.transform), "lag": lag} for ind, lag in zip(x_inds, pred_lags)],
        "alignment": _alignment_meta(aligned),
        "intercept": intercept,
        "coefficients": coefficients,
        "r_squared": _round(fit["r_squared"], 4),
        "adj_r_squared": _round(fit["adj_r_squared"], 4),
        **({"pearson_r": _round(r, 4)} if r is not None else {}),
        "rmse": _round(fit["rmse"]),
        "f_stat": _round(fit["f_stat"], 4),
        "f_p_value": _round(fit["f_p_value"], 6),
        "durbin_watson": _round(dw, 4),
        "n": fit["n"],
        "df_residual": fit["df_residual"],
        "equation": f"{y_ind.name} = {' '.join(eq_terms)}",
        **({"notes": notes} if notes else {}),
        **({"chart_spec": chart_hint} if chart_hint else {}),
    }


def scatter_data(
    db: Session,
    x_ref: str,
    y_ref: str,
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    transform: str = "level",
    lag: int = 0,
    fit: str | None = "linear",
    through: date | None = None,
) -> dict[str, Any]:
    """Aligned (date, x, y) points and optional OLS regression line for a scatter chart."""
    x_ind = resolve_indicator(db, x_ref)
    y_ind = resolve_indicator(db, y_ref)
    if fit not in (None, "", "none", "linear"):
        raise AnalysisError("`fit` must be 'linear' or 'none'.")
    aligned = align_series(
        db, [y_ind, x_ind],
        start=start, end=end, freq=freq, agg=agg, transform=transform,
        lags=[0, lag],
        through=through,
    )
    df = aligned.frame
    min_needed = 3 if fit == "linear" else 2
    if len(df) < min_needed:
        raise TooFewValuesError(f"Fewer than {min_needed} aligned observations ({len(df)}) for {x_ind.name} and {y_ind.name} in this period.")

    y_arr = df["s0"].to_numpy(dtype="float64")
    x_arr = df["s1"].to_numpy(dtype="float64")
    dates = [d.isoformat() for d in df.index]

    regression = None
    if fit == "linear":
        ols = _ols(y_arr, [x_arr])
        slope = float(ols["beta"][1])
        intercept = float(ols["beta"][0])
        r, p = _pearson(x_arr, y_arr)
        x_min, x_max = float(np.min(x_arr)), float(np.max(x_arr))
        regression = {
            "slope": _significant(slope),
            "intercept": _significant(intercept),
            "r_squared": _round(ols["r_squared"], 4),
            "r": _round(r, 4),
            "p_value": _round(p, 6),
            "durbin_watson": _round(ols["durbin_watson"], 4),
            "n": ols["n"],
            "line": [
                [_round(x_min), _round(intercept + slope * x_min)],
                [_round(x_max), _round(intercept + slope * x_max)],
            ],
        }

    def axis(ind: economic_data.Indicator, lagged: int) -> dict[str, str]:
        return {"id": ind.key, "name": ind.name, "unit": _effective_unit(ind, aligned.transform),
                "label": _measure_label(ind, aligned.transform, lagged, aligned.freq)}

    x_axis, y_axis = axis(x_ind, lag), axis(y_ind, 0)
    return {
        "x": x_axis,
        "y": y_axis,
        "title": f"{y_axis['label']} vs {x_axis['label']}",
        "source": aligned.sources,
        "freq": aligned.freq,
        "agg": aligned.agg,
        "transform": aligned.transform,
        "lag": lag,
        "start": aligned.start.isoformat(),
        "end": aligned.end.isoformat(),
        "through": aligned.through.isoformat() if aligned.through else None,
        "count": len(dates),
        "points": [[day, _round(float(xv)), _round(float(yv))] for day, xv, yv in zip(dates, x_arr, y_arr)],
        "regression": regression,
        "notes": aligned.notes,
    }


def _default_window(freq: str) -> int:
    return {"D": 30, "W": 12, "M": 12, "Q": 4, "Y": 3}.get(freq, 12)


def derived_data(
    db: Session,
    kind: str,
    indicator_refs: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    window: int | None = None,
    through: date | None = None,
) -> dict[str, Any]:
    """Compute a derived series: spread, ratio, base-100 index, or rolling statistic."""
    kind = str(kind or "").strip().lower()
    if kind not in DERIVED_KINDS:
        raise AnalysisError(f"`kind` must be one of {', '.join(DERIVED_KINDS)}, got {kind!r}")
    indicators = [resolve_indicator(db, ref) for ref in indicator_refs]

    if kind in ("spread", "ratio", "rolling_corr") and len(indicators) != 2:
        raise AnalysisError(f"`{kind}` requires exactly two indicators.")
    if kind in ("rolling_mean", "rolling_std") and len(indicators) != 1:
        raise AnalysisError(f"`{kind}` requires exactly one indicator.")
    if kind == "index" and not (1 <= len(indicators) <= 6):
        raise AnalysisError("`index` requires between 1 and 6 indicators.")

    if kind == "spread":
        u0, u1 = _unit_family(indicators[0].unit), _unit_family(indicators[1].unit)
        if u0 and u1 and u0 != u1:
            raise UnitMismatchError(
                f"Cannot take spread of {indicators[0].name} ({indicators[0].unit}) and "
                f"{indicators[1].name} ({indicators[1].unit}): different units."
            )

    is_rolling = kind in ("rolling_mean", "rolling_std", "rolling_corr")
    aligned = align_series(
        db, indicators,
        start=None if is_rolling else start,
        end=end,
        freq=freq,
        agg=agg,
        transform="level",
        through=through,
    )
    df = aligned.frame
    notes = list(aligned.notes)
    if len(df) < 2:
        raise TooFewValuesError(f"Fewer than 2 aligned observations ({len(df)}) for this period.")

    win = window
    if is_rolling:
        win = _default_window(aligned.freq) if win is None else win
        if not isinstance(win, int) or isinstance(win, bool) or win < 2 or win > MAX_WINDOW:
            raise AnalysisError(f"`window` must be an integer between 2 and {MAX_WINDOW}.")
        if len(df) < win + 1:
            raise TooFewValuesError(f"Need at least {win + 1} aligned observations for a {win}-period rolling window; found {len(df)}.")

    def _clip_start(series: pd.Series) -> pd.Series:
        if start is None or series.empty:
            return series
        first = _period_key(start, aligned.freq, aligned.year_end)
        return series.loc[[d for d in series.index if _period_key(d, aligned.freq, aligned.year_end) >= first]]

    lines: list[dict[str, Any]] = []
    if kind == "spread":
        vals = df["s0"] - df["s1"]
        unit = "percentage points" if _unit_family(indicators[0].unit) == "%" else (indicators[0].unit or "")
        title = f"{indicators[0].name} minus {indicators[1].name}"
        lines.append({"label": title, "unit": unit, "points": _series_points(vals)})
    elif kind == "ratio":
        denom = df["s1"].replace(0.0, np.nan)
        vals = (df["s0"] / denom).dropna()
        if len(vals) < 2:
            raise TooFewValuesError("Too few non-zero observations to compute ratio.")
        unit = "ratio"
        title = f"{indicators[0].name} / {indicators[1].name}"
        lines.append({"label": title, "unit": unit, "points": _series_points(vals)})
    elif kind == "index":
        unit = "index (base = 100)"
        title = f"{_joined([ind.name for ind in indicators])} (indexed to 100)"
        for idx, ind in enumerate(indicators):
            col = df[f"s{idx}"]
            base = float(col.iloc[0])
            if base <= 0.0:
                raise NonPositiveBaseError(
                    f"Cannot index {ind.name}: its starting value on {col.index[0].isoformat()} is zero or negative. "
                    "Start from another date, or compare the levels.")
            indexed = (col / base) * 100.0
            lines.append({"label": ind.name, "unit": unit, "points": _series_points(indexed)})
    elif kind == "rolling_mean":
        vals = _clip_start(df["s0"].rolling(win).mean().dropna())
        if len(vals) < 2:
            raise TooFewValuesError(f"Fewer than 2 observations remain after applying the {win}-period rolling window in this period.")
        unit = indicators[0].unit or ""
        title = f"{indicators[0].name} ({win}-period rolling mean)"
        lines.append({"label": title, "unit": unit, "points": _series_points(vals)})
    elif kind == "rolling_std":
        vals = _clip_start(df["s0"].rolling(win).std(ddof=1).dropna())
        if len(vals) < 2:
            raise TooFewValuesError(f"Fewer than 2 observations remain after applying the {win}-period rolling window in this period.")
        unit = indicators[0].unit or ""
        title = f"{indicators[0].name} ({win}-period rolling volatility)"
        lines.append({"label": title, "unit": unit, "points": _series_points(vals)})
    elif kind == "rolling_corr":
        vals = _clip_start(df["s0"].rolling(win).corr(df["s1"]).replace([np.inf, -np.inf], np.nan))
        held = vals.dropna()
        if len(held):
            # Kept as gaps: a line drawn across them would be a correlation that does not exist.
            vals = vals.loc[held.index[0]:held.index[-1]]
            missing = int(vals.isna().sum())
            if missing:
                notes.append(f"No correlation exists for {missing} of these {len(vals)} periods, "
                             "because one of the series did not change within the window.")
        if len(held) < 2:
            raise TooFewValuesError("Too few valid rolling-correlation windows (constant series or short period).")
        unit = "correlation"
        title = f"{win}-period rolling correlation: {indicators[0].name} & {indicators[1].name}"
        lines.append({"label": title, "unit": unit, "points": _series_points(vals)})

    first_label = date.fromisoformat(min(line["points"][0][0] for line in lines))
    last_label = date.fromisoformat(max(line["points"][-1][0] for line in lines))
    return {
        "kind": kind,
        "indicators": [ind.key for ind in indicators],
        "title": title,
        "unit": unit,
        "source": aligned.sources,
        "freq": aligned.freq,
        "agg": aligned.agg,
        "window": win,
        "start": aligned.first_day(first_label, start).isoformat(),
        "end": last_label.isoformat(),
        "through": aligned.through.isoformat() if aligned.through else None,
        "lines": lines,
        "notes": notes,
    }


def _series_points(series: pd.Series) -> list[list[Any]]:
    """`[day, value]`, the value None where there is none."""
    return [[day.isoformat(), _round(float(val))] for day, val in series.items()]


def held_points(line: dict[str, Any]) -> list[tuple[date, float]]:
    """The values of a derived line, without its gaps."""
    return [(date.fromisoformat(day), float(value)) for day, value in line["points"] if value is not None]


def derived_analysis(
    db: Session,
    kind: str,
    indicator_refs: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    freq: str = "auto",
    agg: str = "mean",
    window: int | None = None,
) -> dict[str, Any]:
    """Tool-sized summary of a derived series, with thinned points and a chart_spec."""
    computed = derived_data(db, kind, indicator_refs, start=start, end=end, freq=freq, agg=agg, window=window)
    summaries = []
    for line in computed["lines"]:
        pts = held_points(line)
        hist = economic_data.history_payload(pts)
        vals = np.array([v for _, v in pts], dtype="float64")
        summaries.append({
            "label": line["label"],
            "unit": line["unit"],
            "mean": _round(float(np.mean(vals))),
            "std": _round(float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0),
            **hist,
        })
    chart_spec: dict[str, Any] = {
        "type": "line",
        "derived": computed["kind"],
        "indicators": computed["indicators"],
        "start": computed["start"],
        "end": computed["end"],
        "freq": computed["freq"],
        "agg": computed["agg"],
    }
    for key in ("window", "through"):
        if computed[key] is not None:
            chart_spec[key] = computed[key]
    return {
        "operation": "derived",
        "kind": computed["kind"],
        "title": computed["title"],
        "unit": computed["unit"],
        "source": computed["source"],
        "frequency": computed["freq"],
        "aggregation": computed["agg"],
        **({"window": computed["window"]} if computed["window"] is not None else {}),
        "series": summaries,
        **({"notes": computed["notes"]} if computed["notes"] else {}),
        "chart_spec": chart_spec,
    }


# ------------------------------------------------------------------ unified tool entry point


def _as_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item or "").strip()]
    raise AnalysisError("Expected an indicator id or list of indicator ids.")


def _as_lags(raw: Any, count: int) -> list[int]:
    if raw is None:
        return [0] * count
    if isinstance(raw, int) and not isinstance(raw, bool):
        return [raw] * count
    if isinstance(raw, list):
        if len(raw) != count:
            raise AnalysisError(f"`lags` must have {count} value(s) to match the predictors.")
        return raw
    raise AnalysisError("`lag` must be an integer or list of integers.")


def run_tool(db: Session, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch `analyze_economic_data` arguments from chat or MCP."""
    op = str(arguments.get("operation") or "").strip().lower()
    if op not in OPERATIONS:
        raise AnalysisError(f"`operation` must be one of {', '.join(OPERATIONS)}, got {op!r}")

    start = economic_data.parse_day("start_date", arguments.get("start_date"))
    end = economic_data.parse_day("end_date", arguments.get("end_date"), end=True)
    freq = arguments.get("freq") or "auto"
    agg = arguments.get("agg") or "mean"
    transform = arguments.get("transform") or "level"

    if op == "summary":
        refs = _as_list(arguments.get("indicators")) or _as_list(arguments.get("y")) or _as_list(arguments.get("x"))
        if not refs:
            raise AnalysisError("`summary` requires `indicators` (one or more indicator ids or names).")
        return summary_stats(db, refs, start=start, end=end, freq=freq, agg=agg, transform=transform)

    if op == "correlation":
        refs = _as_list(arguments.get("indicators"))
        if not refs:
            refs = _as_list(arguments.get("y")) + _as_list(arguments.get("x"))
        lag = arguments.get("lag") or 0
        if not isinstance(lag, int) or isinstance(lag, bool):
            raise AnalysisError("`lag` must be an integer.")
        return correlation_analysis(db, refs, start=start, end=end, freq=freq, agg=agg, transform=transform, lag=lag)

    if op == "cross_correlation":
        y_refs = _as_list(arguments.get("y"))
        x_refs = _as_list(arguments.get("x"))
        if not y_refs and not x_refs:
            inds = _as_list(arguments.get("indicators"))
            if len(inds) == 2:
                y_refs, x_refs = [inds[0]], [inds[1]]
        if len(y_refs) != 1 or len(x_refs) != 1:
            raise AnalysisError("`cross_correlation` requires one `y` and one `x` indicator.")
        max_lag = arguments.get("max_lag", 12)
        return cross_correlation_analysis(
            db, y_refs[0], x_refs[0],
            start=start, end=end, freq=freq, agg=agg, transform=transform, max_lag=max_lag,
        )

    if op == "regression":
        y_refs = _as_list(arguments.get("y"))
        x_refs = _as_list(arguments.get("x"))
        if len(y_refs) != 1 or not x_refs:
            raise AnalysisError("`regression` requires one `y` (dependent) and at least one `x` (predictor) indicator.")
        raw_lags = arguments.get("lags") if arguments.get("lags") is not None else arguments.get("lag")
        lags = _as_lags(raw_lags, len(x_refs))
        return regression_analysis(
            db, y_refs[0], x_refs,
            start=start, end=end, freq=freq, agg=agg, transform=transform, lags=lags,
        )

    # op == "derived"
    kind = arguments.get("derived_kind") or arguments.get("kind") or ""
    refs = _as_list(arguments.get("indicators"))
    if not refs:
        refs = _as_list(arguments.get("y")) + _as_list(arguments.get("x"))
    window = arguments.get("window")
    return derived_analysis(db, kind, refs, start=start, end=end, freq=freq, agg=agg, window=window)
