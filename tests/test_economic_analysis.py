"""Statistical analysis, mixed-frequency alignment, scatter & derived charts, and tool wiring."""

import json
import math
from datetime import date, datetime, timedelta

import pytest
from sbpeye import economic_analysis
from sbpeye.ai import AIClient, AIConfig
from sbpeye.chat_charts import CHART_BLOCK, charts_as_text, resolve_charts
from sbpeye.chat_steps import build_step
from sbpeye.intelligence.prompts import tools_for_turn
from sbpeye.models import EasyDataSeries, EcoDataSeries, EcoRate
from sbpeye.scraper.homepage_rates import save_observations, utcnow

POLICY_ED = "TS_GP_IR_SIRPR_AH.SBPOL0030"
KIBOR_ED = "TS_GP_BAM_SIRKIBOR_D.KIBOR0030"
CPI_ED = "TS_GP_PT_CPI_M.P00011516"
FX_ED = "TS_GP_ES_M2M_D.M2MUSD00DY"


def _client():
    return AIClient(AIConfig(provider="openai", api_key="test", model="test"))


@pytest.fixture
def db(db_factory):
    """Mixed-frequency macro dataset:
    - policy_rate: step-held (ad-hoc change dates), in % p.a.
    - kibor_6m_offer: daily, in % p.a., closely tracks policy_rate + 0.85
    - CPI (EasyData monthly, stamped 1st of month), in %
    - usd_pkr_m2m: daily, in PKR (different unit from rates)
    """
    session = db_factory()
    now = datetime(2026, 12, 31, 12, 0)
    session.add_all([
        EcoRate(key="policy_rate", name="SBP policy (target) rate", category="Policy rate",
                unit="% p.a.", value=12.0, as_of=None, checked_at=now, sort_order=0),
        EcoRate(key="kibor_6m_offer", name="KIBOR 6-month offer", category="KIBOR",
                unit="% p.a.", value=12.85, as_of=date(2026, 12, 30), checked_at=now, sort_order=1),
        EcoRate(key="usd_pkr_m2m", name="USD/PKR", category="Exchange rate",
                unit="PKR", value=280.0, as_of=date(2026, 12, 30), checked_at=now, sort_order=2),
        EasyDataSeries(key=POLICY_ED, name="SBP policy (target) rate", unit="Percent", synced_at=now),
        EasyDataSeries(key=KIBOR_ED, name="KIBOR 6-month offer", unit="Percent", synced_at=now),
        EasyDataSeries(key=CPI_ED, name="CPI inflation, national, year on year", unit="Percent", synced_at=now),
        EasyDataSeries(key=FX_ED, name="USD/PKR exchange rate, mark-to-market revaluation", unit="PKR", synced_at=now),
    ])

    # Policy rate changes across 24 months (2025-01 to 2026-12)
    policy_changes = {
        date(2024, 12, 1): 15.0,
        date(2025, 4, 1): 14.0,
        date(2025, 7, 1): 13.0,
        date(2025, 10, 1): 11.0,
        date(2026, 1, 1): 10.5,
        date(2026, 5, 1): 11.5,
        date(2026, 9, 1): 12.0,
    }
    save_observations(session, POLICY_ED, policy_changes)

    def policy_on(d: date) -> float:
        val = 15.0
        for cd, cv in sorted(policy_changes.items()):
            if cd <= d:
                val = cv
        return val

    # Daily KIBOR and USD/PKR across 2025-01-01 to 2026-12-30 (weekdays)
    kibor_obs: dict[date, float] = {}
    fx_obs: dict[date, float] = {}
    cur = date(2025, 1, 1)
    idx = 0
    while cur <= date(2026, 12, 30):
        if cur.weekday() < 5:
            p = policy_on(cur)
            # Deterministic small oscillation around exact linear relationship: y = 0.8 + 1.0 * p
            noise = ((idx % 5) - 2) * 0.04
            kibor_obs[cur] = round(0.8 + 1.0 * p + noise, 4)
            fx_obs[cur] = round(260.0 + idx * 0.04 + ((idx % 7) - 3) * 0.2, 4)
            idx += 1
        cur += timedelta(days=1)
    save_observations(session, KIBOR_ED, kibor_obs)
    save_observations(session, FX_ED, fx_obs)

    # Monthly CPI stamped on the 1st of each month (tests calendar-period alignment against daily/month-end)
    cpi_obs: dict[date, float] = {}
    cpi_series_vals = [
        18.2, 17.5, 16.8, 15.9, 15.1, 14.3, 13.5, 12.8, 12.1, 11.0, 10.2, 9.6,
        9.1, 8.8, 8.5, 8.7, 9.2, 9.8, 10.4, 10.9, 11.3, 11.6, 11.9, 12.2,
    ]
    for m_idx, val in enumerate(cpi_series_vals):
        year = 2025 + m_idx // 12
        month = (m_idx % 12) + 1
        cpi_obs[date(year, month, 1)] = val
    save_observations(session, CPI_ED, cpi_obs)

    session.commit()
    yield session
    session.close()


# ------------------------------------------------------------------ exact p-values


def test_student_t_and_f_pvalues_match_known_critical_values():
    # Exact analytical case: df=1 (Cauchy), two-sided p = 1 - (2/pi) * atan(|t|)
    assert economic_analysis.student_t_pvalue(1.0, 1) == pytest.approx(0.5, abs=1e-10)
    assert economic_analysis.student_t_pvalue(12.7062047364, 1) == pytest.approx(0.05, abs=1e-6)
    # Exact analytical case: df=2, two-sided p = 1 - |t| / sqrt(2 + t^2)
    assert economic_analysis.student_t_pvalue(2.0, 2) == pytest.approx(1.0 - 2.0 / math.sqrt(6.0), abs=1e-10)
    # t(df=10) at 2.228139 is two-sided p = 0.05
    assert economic_analysis.student_t_pvalue(2.228139, 10) == pytest.approx(0.05, abs=1e-4)
    # t(df=30) at 2.042272 is two-sided p = 0.05; at 2.749996 is p = 0.01
    assert economic_analysis.student_t_pvalue(2.042272, 30) == pytest.approx(0.05, abs=1e-4)
    assert economic_analysis.student_t_pvalue(2.749996, 30) == pytest.approx(0.01, abs=1e-4)
    # Large df approaches normal: z = 1.959964 -> p = 0.05
    assert economic_analysis.student_t_pvalue(1.959964, 10_000) == pytest.approx(0.05, abs=1e-4)
    # Extreme tail stays finite and bounded in [0, 1]
    assert 0.0 <= economic_analysis.student_t_pvalue(100.0, 50) < 1e-15
    assert economic_analysis.student_t_pvalue(0.0, 20) == pytest.approx(1.0, abs=1e-12)
    # F(1, 20) = t(20)^2: at t = 2.085963 -> F = 4.35124 -> p = 0.05
    assert economic_analysis.f_pvalue(2.085963 ** 2, 1, 20) == pytest.approx(0.05, abs=1e-4)
    # F(3, 40) at 2.838745 -> p = 0.05
    assert economic_analysis.f_pvalue(2.838745, 3, 40) == pytest.approx(0.05, abs=1e-4)
    assert economic_analysis.f_pvalue(0.0, 3, 40) == 1.0


def test_qr_ols_handles_wildly_different_predictor_scales():
    import numpy as np

    # Mix predictors spanning 8 orders of magnitude with large offsets (e.g. reserves + small rate)
    t = np.arange(1, 61, dtype="float64")
    x1 = 1_000_000.0 + t * 500.0
    x2 = 0.01 + np.sin(t) * 0.005
    noise = np.cos(t * 1.7) * 0.01
    y = 5.0 + 0.002 * x1 - 120.0 * x2 + noise

    fit = economic_analysis._ols(y, [x1, x2])
    # Reference via centered/standardized predictors (condition number ~ 1)
    m1, s1 = np.mean(x1), np.std(x1)
    m2, s2 = np.mean(x2), np.std(x2)
    z1, z2 = (x1 - m1) / s1, (x2 - m2) / s2
    ref = economic_analysis._ols(y, [z1, z2])

    ref_b1 = ref["beta"][1] / s1
    ref_b2 = ref["beta"][2] / s2
    ref_b0 = ref["beta"][0] - ref_b1 * m1 - ref_b2 * m2

    assert fit["beta"][0] == pytest.approx(ref_b0, rel=1e-9, abs=1e-9)
    assert fit["beta"][1] == pytest.approx(ref_b1, rel=1e-9, abs=1e-12)
    assert fit["beta"][2] == pytest.approx(ref_b2, rel=1e-9, abs=1e-9)
    assert fit["se"][1] == pytest.approx(ref["se"][1] / s1, rel=1e-9)
    assert fit["se"][2] == pytest.approx(ref["se"][2] / s2, rel=1e-9)
    assert fit["r_squared"] == pytest.approx(ref["r_squared"], rel=1e-12)


# ------------------------------------------------------------------ resolution & alignment


def test_indicator_resolution_accepts_ids_twins_and_unambiguous_names(db):
    assert economic_analysis.resolve_indicator(db, "policy_rate").key == "policy_rate"
    assert economic_analysis.resolve_indicator(db, POLICY_ED).key == "policy_rate"
    assert economic_analysis.resolve_indicator(db, "6 month KIBOR offer").key == "kibor_6m_offer"
    assert economic_analysis.resolve_indicator(db, "CPI inflation").key == CPI_ED

    with pytest.raises(ValueError, match="No indicator held here"):
        economic_analysis.resolve_indicator(db, "wheat futures")


def test_mixed_frequency_alignment_joins_daily_monthly_and_step_held_rates(db):
    kibor = economic_analysis.resolve_indicator(db, "kibor_6m_offer")
    policy = economic_analysis.resolve_indicator(db, "policy_rate")
    cpi = economic_analysis.resolve_indicator(db, CPI_ED)

    # Daily KIBOR + step-held policy rate -> aligns at daily frequency
    daily = economic_analysis.align_series(db, [kibor, policy], start=date(2025, 1, 1), end=date(2026, 12, 30))
    assert daily.freq == "D"
    assert len(daily.frame) > 450

    # Daily KIBOR + monthly CPI (stamped 1st of month) + step-held policy rate -> aligns at monthly frequency (24 months)
    monthly = economic_analysis.align_series(db, [kibor, cpi, policy], start=date(2025, 1, 1), end=date(2026, 12, 31))
    assert monthly.freq == "M"
    assert len(monthly.frame) == 24


# ------------------------------------------------------------------ statistical operations


def test_ols_regression_recovers_exact_relationship_and_diagnostics(db):
    result = economic_analysis.run_tool(db, {
        "operation": "regression",
        "y": "kibor_6m_offer",
        "x": "policy_rate",
        "start_date": "2025-01",
        "end_date": "2026-12",
        "freq": "M",
    })
    assert result["operation"] == "regression"
    assert result["n"] == 24
    assert result["alignment"]["frequency"] == "M"
    assert result["intercept"]["estimate"] == pytest.approx(0.8, abs=0.05)
    assert result["coefficients"][0]["slope"] == pytest.approx(1.0, abs=0.01)
    assert result["r_squared"] > 0.99
    assert result["coefficients"][0]["p_value"] < 0.0001
    assert result["chart_spec"]["type"] == "scatter"
    assert result["chart_spec"]["x"] == "policy_rate"
    assert result["chart_spec"]["y"] == "kibor_6m_offer"


def test_multiple_regression_with_lags_and_transforms(db):
    result = economic_analysis.run_tool(db, {
        "operation": "regression",
        "y": "kibor_6m_offer",
        "x": ["policy_rate", CPI_ED],
        "lags": [0, 1],
        "freq": "M",
        "transform": "diff",
    })
    assert len(result["coefficients"]) == 2
    assert result["coefficients"][1]["lag"] == 1
    assert result["alignment"]["transform"] == "diff"
    # Multiple regression has no single-x 2D scatter chart_spec
    assert "chart_spec" not in result


def test_regression_warns_about_autocorrelation_in_trending_levels(db):
    result = economic_analysis.run_tool(db, {
        "operation": "regression",
        "y": "usd_pkr_m2m",
        "x": CPI_ED,
        "freq": "M",
        "transform": "level",
    })
    assert result["durbin_watson"] < 1.2
    assert any("Durbin-Watson" in note for note in result.get("notes", []))


def test_correlation_and_cross_correlation(db):
    corr = economic_analysis.run_tool(db, {
        "operation": "correlation",
        "indicators": ["kibor_6m_offer", "policy_rate", CPI_ED],
        "freq": "M",
    })
    assert len(corr["pairs"]) == 3
    kibor_policy = corr["pairs"][0]
    assert kibor_policy["pearson_r"] > 0.99
    assert kibor_policy["spearman_rho"] > 0.95

    xcorr = economic_analysis.run_tool(db, {
        "operation": "cross_correlation",
        "y": "kibor_6m_offer",
        "x": "policy_rate",
        "freq": "M",
        "max_lag": 4,
    })
    assert xcorr["best_lag"]["lag"] == 0
    assert xcorr["best_lag"]["pearson_r"] > 0.99


def test_summary_and_derived_operations(db):
    summary = economic_analysis.run_tool(db, {
        "operation": "summary",
        "indicators": ["kibor_6m_offer", CPI_ED],
        "start_date": "2025-01",
        "end_date": "2026-12",
    })
    assert len(summary["results"]) == 2
    cpi_row = summary["results"][1]
    assert cpi_row["count"] == 24
    assert cpi_row["min"]["value"] == 8.5
    assert cpi_row["max"]["value"] == 18.2

    # Real policy rate: policy_rate - CPI (both in %)
    spread = economic_analysis.run_tool(db, {
        "operation": "derived",
        "derived_kind": "spread",
        "indicators": ["policy_rate", CPI_ED],
        "freq": "M",
    })
    assert spread["kind"] == "spread"
    assert spread["unit"] == "percentage points"
    assert spread["series"][0]["count"] == 24
    assert spread["chart_spec"]["derived"] == "spread"

    # Base-100 index allows different units (PKR and %)
    indexed = economic_analysis.run_tool(db, {
        "operation": "derived",
        "derived_kind": "index",
        "indicators": ["usd_pkr_m2m", CPI_ED],
        "freq": "M",
    })
    assert len(indexed["series"]) == 2
    assert indexed["series"][0]["first"]["value"] == pytest.approx(100.0)
    assert indexed["series"][1]["first"]["value"] == pytest.approx(100.0)

    # Spread refuses mismatched units
    with pytest.raises(ValueError, match="different units"):
        economic_analysis.run_tool(db, {
            "operation": "derived",
            "derived_kind": "spread",
            "indicators": ["usd_pkr_m2m", CPI_ED],
            "freq": "M",
        })

    # Rolling mean warms up on earlier data when start_date is inside the series
    rolling = economic_analysis.run_tool(db, {
        "operation": "derived",
        "derived_kind": "rolling_mean",
        "indicators": [CPI_ED],
        "start_date": "2026-01",
        "end_date": "2026-12",
        "window": 6,
    })
    assert rolling["series"][0]["count"] == 12


# ------------------------------------------------------------------ chat & MCP wiring


def test_chat_tool_is_withheld_when_no_economic_data_exists(db_factory):
    empty = db_factory()
    try:
        assert "analyze_economic_data" not in {t["function"]["name"] for t in tools_for_turn(None, empty)}
    finally:
        empty.close()


def test_chat_tool_gating_evidence_tracking_and_step_digest(db):
    assert "analyze_economic_data" in {t["function"]["name"] for t in tools_for_turn(None, db)}

    client = _client()
    assert "analyze_economic_data" not in client._chat_system_prompt(None, offers_economic_data=False)
    assert "analyze_economic_data" in client._chat_system_prompt(None, offers_economic_data=True)
    # Prompt must still vouch for no fabricated figures of its own
    client._turn_messages = client._chat_full_messages(
        [{"role": "user", "content": "analyze"}], None, None, offers_economic_data=True,
    )
    assert not list(CHART_BLOCK.finditer(client.draw_charts(
        '```chart\n{"type": "bar", "title": "x", "data": [{"label": "a", "value": 100}]}\n```', db,
    )))

    before = client._begin_round()
    raw = client._execute_tool("analyze_economic_data", {
        "operation": "regression", "y": "kibor_6m_offer", "x": "policy_rate", "freq": "M",
    }, db)
    client._note_round_result("analyze_economic_data", raw)
    assert client._evidence_state() != before

    step = build_step("analyze_economic_data", {"operation": "regression"}, raw, label="Analyzing economic data")
    assert step["hits"] and "R²" in step["hits"][0]["snippet"]


# ------------------------------------------------------------------ scatter & derived charts


def _fence(**spec):
    return "```chart\n" + json.dumps(spec) + "\n```"


def _drawn(answer):
    return [json.loads(match.group(1)) for match in CHART_BLOCK.finditer(answer)]


def test_scatter_chart_resolution_and_text_export(db):
    answer = resolve_charts(
        _fence(type="scatter", x="usd_pkr_m2m", y=CPI_ED, start="2025-01", end="2026-12", freq="M", fit="linear"),
        db, [],
    )
    [chart] = _drawn(answer)
    assert chart["checked"] is True
    assert chart["type"] == "scatter"
    assert chart["x"]["id"] == "usd_pkr_m2m" and chart["x"]["unit"] == "PKR"
    assert chart["y"]["id"] == CPI_ED and chart["y"]["unit"] == "Percent"
    assert chart["count"] == 24
    assert "slope" in chart["regression"] and "r_squared" in chart["regression"]
    assert "points" not in chart  # points are fetched live from /api/ecodata/scatter

    exported = charts_as_text(answer)
    assert "scatter chart" in exported and "OLS fit" in exported and "R²" in exported


def test_derived_chart_resolution_and_text_export(db):
    answer = resolve_charts(
        _fence(type="line", derived="spread", indicators=["kibor_6m_offer", "policy_rate"], freq="M"),
        db, [],
    )
    [chart] = _drawn(answer)
    assert chart["checked"] is True
    assert chart["derived"] == "spread"
    assert chart["unit"] == "percentage points"
    assert chart["count"] == 24
    assert "KIBOR 6-month offer minus SBP policy (target) rate" in charts_as_text(answer)

    # Index of different units succeeds
    idx_answer = resolve_charts(
        _fence(type="line", derived="index", indicators=["usd_pkr_m2m", CPI_ED], freq="M"),
        db, [],
    )
    [idx_chart] = _drawn(idx_answer)
    assert len(idx_chart["series"]) == 2
    assert "indexed to 100" in idx_chart["title"]

    # Bad scatter or derived spec explains why it was omitted
    bad = resolve_charts(_fence(type="scatter", x="policy_rate"), db, [])
    assert not _drawn(bad) and "needs both" in bad


# ------------------------------------------------------------------ HTTP routes


def test_ecodata_scatter_and_derived_http_routes(client, db):
    http_client, _ = client
    res = http_client.get("/api/ecodata/scatter", params={
        "x": "policy_rate", "y": "kibor_6m_offer", "freq": "M", "fit": "linear",
    })
    assert res.status_code == 200
    body = res.json()
    assert body["count"] == 24
    assert len(body["points"]) == 24
    assert len(body["regression"]["line"]) == 2

    derived_res = http_client.get("/api/ecodata/derived", params=[
        ("kind", "spread"), ("indicators", "kibor_6m_offer"), ("indicators", "policy_rate"), ("freq", "M"),
    ])
    assert derived_res.status_code == 200
    d_body = derived_res.json()
    assert len(d_body["lines"]) == 1
    assert len(d_body["lines"][0]["points"]) == 24

    bad_res = http_client.get("/api/ecodata/scatter", params={"x": "policy_rate", "y": "nonexistent"})
    assert bad_res.status_code == 400


# ------------------------------------------------------------------ what each figure covers

GDP_ED = "TS_GP_RLS_PAKGDP15_Y.GDP00160000"
CA_ED = "TS_GP_BOP_BPM6SUM_M.P00010"
REMIT_ED = "TS_GP_BOP_WR_M.WR0340"


def _month_ends(first_year, count):
    return [economic_analysis._month_end(first_year, month) for month in range(1, count + 1)]


@pytest.fixture
def macro(db):
    """Beside the rates: GDP growth dated 30 June, a balance that is mostly negative, and a flow
    held to November 2026."""
    now = datetime(2026, 12, 31, 12, 0)
    db.add_all([
        EasyDataSeries(key=GDP_ED, name="Real GDP growth rate", unit="Percent", synced_at=now),
        EasyDataSeries(key=CA_ED, name="Current account balance", unit="Million USD", synced_at=now),
        EasyDataSeries(key=REMIT_ED, name="Workers' remittances, total", unit="Million USD", synced_at=now),
    ])
    save_observations(db, GDP_ED, {date(year, 6, 30): value for year, value in
                                   [(2014, 9.0), (2023, -0.3), (2024, 2.6), (2025, 3.1), (2026, 3.6)]})
    save_observations(db, CA_ED, dict(zip(_month_ends(2026, 11), [
        50.0, 40.0, 30.0, 20.0, -10.0, -40.0, -60.0, -73.0, -371.0, 65.0, -158.0])))
    save_observations(db, REMIT_ED, {day: 3000.0 + 10 * at for at, day in enumerate(_month_ends(2024, 35))})
    db.commit()
    return db


def _align(db, *refs, **options):
    return economic_analysis.align_series(
        db, [economic_analysis.resolve_indicator(db, ref) for ref in refs], **options)


def _kibor_mean(db, first, last):
    rows = db.query(EcoDataSeries).filter(
        EcoDataSeries.name == KIBOR_ED, EcoDataSeries.date >= first, EcoDataSeries.date <= last).all()
    return sum(row.value for row in rows) / len(rows)


def test_annual_gdp_is_compared_over_its_own_july_to_june_year(macro):
    aligned = _align(macro, GDP_ED, "kibor_6m_offer")
    assert aligned.freq == "Y" and aligned.year_end == 6
    row = aligned.frame.loc[date(2026, 6, 30)]
    assert row["s0"] == 3.6
    assert row["s1"] == pytest.approx(_kibor_mean(macro, datetime(2025, 7, 1), datetime(2026, 6, 30)))


def test_a_percentage_change_from_a_negative_value_is_refused(macro):
    for transform in ("pct_change", "yoy_pct"):
        ref = CA_ED if transform == "pct_change" else GDP_ED
        with pytest.raises(ValueError, match="zero or negative"):
            _align(macro, ref, transform=transform)
    # While it stays above zero there is nothing wrong with one.
    assert len(_align(macro, CA_ED, transform="pct_change", end=date(2026, 4, 30)).frame) == 3
    with pytest.raises(ValueError, match="zero or negative"):
        economic_analysis.derived_data(macro, "index", [CA_ED], start=date(2026, 8, 1))
    assert _align(macro, CA_ED, transform="diff").frame["s0"].loc[date(2026, 9, 30)] == -298.0


def test_year_on_year_compares_the_same_period_a_year_earlier(macro):
    with pytest.raises(ValueError, match="annual"):
        _align(macro, GDP_ED, freq="M", transform="yoy_diff")
    growth = _align(macro, GDP_ED, transform="yoy_diff").frame["s0"]
    # 2014 is the row before 2023, and is not the year before it.
    assert list(growth.index) == [date(2024, 6, 30), date(2025, 6, 30), date(2026, 6, 30)]

    daily = _align(macro, "kibor_6m_offer", transform="yoy_diff").frame["s0"]
    held = {row.date.date(): row.value for row in macro.query(EcoDataSeries).filter(EcoDataSeries.name == KIBOR_ED)}
    # 20 December 2025 is a Saturday, so Friday's value stands.
    assert daily.loc[date(2026, 12, 18)] == pytest.approx(held[date(2026, 12, 18)] - held[date(2025, 12, 18)])
    assert daily.loc[date(2026, 12, 21)] == pytest.approx(held[date(2026, 12, 21)] - held[date(2025, 12, 19)])


def test_a_year_that_is_not_over_is_left_out_of_a_total(macro):
    totals = _align(macro, REMIT_ED, freq="Y", agg="sum")
    assert list(totals.frame.index) == [date(2024, 12, 31), date(2025, 12, 31)]
    assert any("2026-12-31" in note and "left out" in note for note in totals.notes)
    # A mean of what is held so far is still a mean, and says so.
    means = _align(macro, REMIT_ED, freq="Y")
    assert len(means.frame) == 3
    assert any("only part of" in note for note in means.notes)


@pytest.mark.parametrize("name", ["real interest rate", "core inflation", "trade balance", "real policy rate"])
def test_a_series_not_held_is_refused_and_not_swapped_for_a_near_one(macro, name):
    with pytest.raises(ValueError, match="No indicator held here"):
        economic_analysis.resolve_indicator(macro, name)


def test_a_different_analysis_is_new_evidence_and_the_same_one_is_not(macro):
    client = _client()

    def adds(**arguments):
        before = client._begin_round()
        client._note_round_result("analyze_economic_data", client._execute_tool("analyze_economic_data", arguments, macro))
        return client._evidence_state() != before

    first = {"operation": "correlation", "indicators": ["kibor_6m_offer", CPI_ED]}
    assert adds(**first)
    assert not adds(**first)
    assert adds(operation="correlation", indicators=["policy_rate", CPI_ED])
    for start in ("2025-01", "2026-01"):
        assert adds(operation="summary", indicators=[CPI_ED], start_date=start)
        assert adds(operation="derived", derived_kind="spread", indicators=["kibor_6m_offer", "policy_rate"], start_date=start)
        assert adds(operation="cross_correlation", y="kibor_6m_offer", x=CPI_ED, start_date=start, max_lag=2)


def test_the_unit_is_that_of_what_was_measured(macro):
    def unit(ref, transform):
        return economic_analysis.summary_stats(macro, [ref], transform=transform)["results"][0]["unit"]

    assert unit(REMIT_ED, "level") == unit(REMIT_ED, "diff") == "Million USD"
    assert unit(REMIT_ED, "pct_change") == "%"
    assert unit("kibor_6m_offer", "diff") == "percentage points"
    fitted = economic_analysis.regression_analysis(macro, "kibor_6m_offer", [REMIT_ED], transform="pct_change")
    assert fitted["y"]["unit"] == fitted["x"][0]["unit"] == fitted["coefficients"][0]["unit"] == "%"


def test_a_policy_rate_summary_gives_rates_that_were_in_force(macro):
    [row] = economic_analysis.summary_stats(
        macro, ["policy_rate"], start=date(2025, 3, 20), end=date(2025, 7, 10))["results"]
    assert row["first"] == {"date": "2025-03-20", "value": 15.0}
    assert row["last"] == {"date": "2025-07-10", "value": 13.0}
    assert row["max"]["value"] == 15.0 and row["min"] == {"date": "2025-07-01", "value": 13.0}
    assert row["mean"] == pytest.approx((12 * 15 + 91 * 14 + 10 * 13) / 113, abs=1e-5)
    assert row["aggregation"] == "none"
    monthly = economic_analysis.summary_stats(macro, ["policy_rate"], freq="M")["results"][0]
    assert monthly["aggregation"] == "mean"


def test_a_policy_rate_change_reads_what_came_before_the_start(macro):
    change = _align(macro, "policy_rate", start=date(2026, 1, 1), end=date(2026, 11, 30), transform="yoy_diff").frame["s0"]
    assert len(change) == 11
    assert change.iloc[0] == pytest.approx(10.5 - 15.0)


def test_a_negative_lag_reads_the_periods_after(macro):
    aligned = _align(macro, "kibor_6m_offer", "policy_rate", freq="M", lags=[0, -2])
    assert aligned.end == date(2026, 10, 30)
    assert aligned.frame["s1"].iloc[-3] == 12.0 and aligned.frame["s1"].iloc[-5] == 11.5


def test_nothing_outside_the_dates_asked_for_is_measured(macro):
    aligned = _align(macro, "kibor_6m_offer", freq="M", start=date(2026, 8, 20), end=date(2026, 10, 5))
    values = list(aligned.frame["s0"])
    assert values[0] == pytest.approx(_kibor_mean(macro, datetime(2026, 8, 20), datetime(2026, 8, 31)))
    assert values[-1] == pytest.approx(_kibor_mean(macro, datetime(2026, 10, 1), datetime(2026, 10, 5)))
    assert (aligned.start, aligned.end) == (date(2026, 8, 20), date(2026, 10, 5))
    assert any("only part of" in note for note in aligned.notes)
    # A monthly figure is for the whole month, so the daily rate beside it has to be as well.
    mixed = _align(macro, "kibor_6m_offer", REMIT_ED, start=date(2026, 8, 20))
    assert mixed.start == date(2026, 9, 1) and mixed.notes


def test_a_refused_chart_repeats_nothing_the_model_wrote(macro):
    for spec in (
        {"type": "scatter", "x": "x 73.25", "y": "policy_rate"},
        {"type": "scatter", "x": "policy_rate", "y": "kibor_6m_offer", "transform": "73.25"},
        {"type": "line", "derived": "spread 73.25", "indicators": ["policy_rate", "kibor_6m_offer"]},
        {"type": "line", "derived": "spread", "indicators": ["inflation 73.25", "policy_rate"]},
        {"type": "line", "derived": "index", "indicators": [GDP_ED], "start": "2023"},
    ):
        note = resolve_charts(_fence(**spec), macro, [])
        assert note.startswith("*A chart was left out") and not any(c.isdigit() for c in note), note
        assert ".." not in note


@pytest.mark.parametrize("spec", [
    {"type": "scatter", "x": "policy_rate", "y": "kibor_6m_offer", "freq": "M"},
    {"type": "scatter", "x": "kibor_6m_offer", "y": CPI_ED},
    {"type": "scatter", "x": "policy_rate", "y": "kibor_6m_offer", "freq": "M", "lag": 2, "transform": "diff"},
    {"type": "line", "derived": "spread", "indicators": ["kibor_6m_offer", "policy_rate"], "freq": "M"},
    {"type": "line", "derived": "rolling_mean", "indicators": ["kibor_6m_offer"], "freq": "M", "start": "2026-03"},
])
def test_a_saved_chart_stays_the_same_as_values_arrive(macro, client, spec):
    """Saved part of the way through a month, then opened when the month is over."""
    http_client, _ = client
    late = [row for row in macro.query(EcoDataSeries).filter(
        EcoDataSeries.name == KIBOR_ED, EcoDataSeries.date > datetime(2026, 12, 11))]
    later = {row.date.date(): row.value + 3.0 for row in late}
    for row in late:
        macro.delete(row)
    macro.commit()
    [chart] = _drawn(resolve_charts(_fence(**spec), macro, []))
    assert chart["end"] <= "2026-12-11"

    if chart["type"] == "scatter":
        path, params = "/api/ecodata/scatter", [("x", chart["x"]["id"]), ("y", chart["y"]["id"])]
        params += [(key, chart[key]) for key in ("transform", "lag", "fit")]
    else:
        path, params = "/api/ecodata/derived", [("kind", chart["derived"]), *(("indicators", key) for key in chart["indicators"])]
        params += [("window", chart["window"])] if "window" in chart else []
    params += [(key, chart[key]) for key in ("start", "end", "through", "freq", "agg") if key in chart]
    before = http_client.get(path, params=params).json()
    save_observations(macro, KIBOR_ED, later)
    macro.commit()
    after = http_client.get(path, params=params).json()
    assert before == after
    assert (after["start"], after["end"]) == (chart["start"], chart["end"])
    if chart["type"] == "scatter":
        assert {k: v for k, v in after["regression"].items() if k != "line"} == chart["regression"]
        assert after["count"] == chart["count"]
    else:
        assert len(after["lines"][0]["points"]) == chart["count"]


def test_changed_and_lagged_axes_say_what_they_hold(macro):
    answer = resolve_charts(
        _fence(type="scatter", x="policy_rate", y="kibor_6m_offer", freq="M", transform="diff", lag=3), macro, [])
    [chart] = _drawn(answer)
    assert chart["x"]["label"] == "SBP policy (target) rate, monthly change, 3 months earlier"
    assert chart["y"]["label"] == "KIBOR 6-month offer, monthly change"
    assert chart["x"]["unit"] == "percentage points"
    assert "3 months earlier" in charts_as_text(answer)


def test_a_rolling_correlation_has_gaps_where_a_series_was_flat(macro):
    # The policy rate does not change from May to August 2026.
    computed = economic_analysis.derived_data(macro, "rolling_corr", ["policy_rate", CPI_ED], window=3)
    points = dict(map(tuple, computed["lines"][0]["points"]))
    assert points["2026-07-31"] is None and points["2026-09-30"] is not None
    assert any("No correlation exists" in note for note in computed["notes"])
    [chart] = _drawn(resolve_charts(
        _fence(type="line", derived="rolling_corr", indicators=["policy_rate", CPI_ED], window=3), macro, []))
    assert chart["count"] == sum(value is not None for value in points.values())


def test_a_small_slope_keeps_its_digits(macro):
    save_observations(macro, REMIT_ED, {day: 3_000_000.0 + 1000 * at for at, day in enumerate(_month_ends(2024, 35))})
    macro.commit()
    answer = resolve_charts(_fence(type="scatter", x=REMIT_ED, y=CPI_ED), macro, [])
    [chart] = _drawn(answer)
    slope = chart["regression"]["slope"]
    aligned = _align(macro, CPI_ED, REMIT_ED).frame
    assert slope == pytest.approx(aligned["s0"].cov(aligned["s1"]) / aligned["s1"].var(), rel=1e-5)
    shown = charts_as_text(answer).split("y = ")[1].split("x ")[0]
    assert float(shown) == pytest.approx(slope, rel=1e-3)
