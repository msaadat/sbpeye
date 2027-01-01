"""Homepage rates, the lookup behind the chat tool, and how a chat turn uses it."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from sbpeye import economic_data
from sbpeye.ai import AIClient, AIConfig
from sbpeye.chat_steps import build_step
from sbpeye.intelligence.prompts import tools_for_turn
from sbpeye.models import EasyDataSeries, EcoDataSeries, EcoRate
from sbpeye.scraper import homepage_rates
from sbpeye.scraper.homepage_rates import (
    HomepageRatesChanged,
    parse_date,
    parse_homepage_rates,
    save_observations,
    utcnow,
)

PAGE = (Path(__file__).parent / "fixtures" / "sbp_homepage_rates.html").read_text()
KIBOR = "TS_GP_BAM_SIRKIBOR_D.KIBOR0030"


class _Response:
    def __init__(self, text):
        self.content = text.encode()


@pytest.fixture
def db(db_factory, monkeypatch):
    monkeypatch.setattr(homepage_rates, "_get_sbp", lambda *a, **k: _Response(PAGE))
    session = db_factory()
    yield session
    session.close()


@pytest.fixture
def stocked(db):
    homepage_rates.refresh_homepage_rates(db, now=utcnow())
    return db


def _client():
    return AIClient(AIConfig(provider="openai", api_key="test", model="test"))


# ----------------------------------------------------------------------- the homepage


def test_the_homepage_rates_are_read_with_their_own_dates():
    rates = {rate.key: rate for rate in parse_homepage_rates(PAGE)}
    assert (rates["kibor_6m_bid"].value, rates["kibor_6m_offer"].value) == (12.44, 12.69)
    assert rates["kibor_6m_offer"].as_of == date(2026, 12, 30)
    assert rates["overnight_repo"].as_of == date(2026, 12, 29)
    assert (rates["policy_rate"].value, rates["policy_rate"].as_of) == (12.0, None)
    assert (rates["reverse_repo_ceiling"].value, rates["repo_floor"].value) == (13.0, 11.0)
    # The PDF of these reserves reads "2 1,616.6"; the page does not have that fault.
    assert rates["reserves_total"].value == 27627.3
    assert rates["reserves_sbp"].value + rates["reserves_banks"].value == pytest.approx(27627.3)
    assert rates["usd_pkr_m2m"].value == 276.0615
    assert rates["usd_pkr_average_offer"].value == 276.2018
    assert rates["mtb_3m"].value == 12.4707


def test_a_rejected_auction_is_words_and_not_a_number():
    rate = next(rate for rate in parse_homepage_rates(PAGE) if rate.key == "pib_fixed_15y")
    assert (rate.value, rate.value_text) == (None, "Bids Rejected")


def test_a_redesigned_homepage_raises_and_keeps_what_was_stored(stocked, monkeypatch):
    monkeypatch.setattr(homepage_rates, "_get_sbp", lambda *a, **k: _Response("<html>New look</html>"))
    with pytest.raises(HomepageRatesChanged):
        homepage_rates.refresh_homepage_rates(stocked)
    assert stocked.get(EcoRate, "kibor_6m_offer").value == 12.69


@pytest.mark.parametrize("text, expected", [
    ("As on 18- December - 2026", date(2026, 12, 18)), ("29-Dec-26", date(2026, 12, 29)),
    ("(as on Dec 23, 2026)", date(2026, 12, 23)), ("31-Feb-2026", None), ("", None),
])
def test_dates(text, expected):
    assert parse_date(text) == expected


def test_reading_twice_adds_no_second_observation_and_a_correction_replaces(stocked):
    homepage_rates.refresh_homepage_rates(stocked)
    query = stocked.query(EcoDataSeries).filter(EcoDataSeries.name == "kibor_6m_offer")
    assert query.count() == 1
    assert save_observations(stocked, "kibor_6m_offer", {date(2026, 12, 30): 12.7}) == 1
    stocked.commit()
    assert query.one().value == 12.7
    # An undated rate has no day to be filed under.
    assert stocked.query(EcoDataSeries).filter(EcoDataSeries.name == "policy_rate").count() == 0


# --------------------------------------------------------------------------- the lookup


def _keys(result):
    return {row["id"] for row in result["results"]}


def test_whats_the_current_kibor(stocked):
    result = economic_data.lookup(stocked, "whats the current kibor")
    assert _keys(result) == {f"kibor_{tenor}_{side}" for tenor in ("3m", "6m", "12m") for side in ("bid", "offer")}
    assert all(row["as_of"] == "2026-12-30" and row["unit"] == "% p.a." for row in result["results"])


@pytest.mark.parametrize("query, expected", [
    ("6 month KIBOR offer", {"kibor_6m_offer"}),
    ("6M KIBOR", {"kibor_6m_bid", "kibor_6m_offer"}),
    ("one year kibor", {"kibor_12m_bid", "kibor_12m_offer"}),
    ("policy rate", {"policy_rate"}),
    ("SBP reserves", {"reserves_total", "reserves_sbp", "reserves_banks"}),
    ("3 month t-bill", {"mtb_3m"}),
    ("overnight repo rate", {"overnight_repo"}),
])
def test_what_people_type(stocked, query, expected):
    found = _keys(economic_data.lookup(stocked, query))
    assert expected <= found if query == "overnight repo rate" else found == expected


@pytest.mark.parametrize("query", ["dollar rate", "exchange rate", "USD to PKR"])
def test_the_price_of_a_dollar_is_not_the_reserves(stocked, query):
    assert _keys(economic_data.lookup(stocked, query)) == {
        "usd_pkr_m2m", "usd_pkr_average_bid", "usd_pkr_average_offer"}


def test_an_unknown_indicator_says_what_is_held(stocked):
    result = economic_data.lookup(stocked, "wheat price")
    assert result["count"] == 0 and "KIBOR 6-month offer" in result["available"]


def test_an_undated_and_an_old_figure_both_say_so(stocked):
    policy = next(i for i in economic_data.indicators(stocked) if i.key == "policy_rate")
    fresh = economic_data.latest_payload(policy, now=policy.checked_at)
    assert "no date" in fresh["date_note"] and "stale_note" not in fresh
    assert "stale_note" in economic_data.latest_payload(policy, now=policy.checked_at + timedelta(days=3))


def _add_easydata(db):
    db.add(EasyDataSeries(key=KIBOR, name="KIBOR 6-month offer", unit="Percent", synced_at=utcnow()))
    save_observations(db, KIBOR, {date(2025, 1, 1) + timedelta(days=n): 10 + n / 100 for n in range(300)})
    db.commit()


def test_easydata_history_and_the_homepage_are_one_series(stocked):
    _add_easydata(stocked)
    result = economic_data.lookup(stocked, "6 month KIBOR offer", start="2025")
    row, = result["results"]
    assert row["value"] == 12.69
    history = row["history"]
    assert history["count"] == 301
    assert history["last"] == {"date": "2026-12-30", "value": 12.69}
    assert history["first"] == {"date": "2025-01-01", "value": 10.0}
    assert len(history["points"]) == economic_data.MAX_POINTS and "points_note" in history


def test_the_newer_of_the_two_sources_is_the_current_figure(stocked):
    _add_easydata(stocked)
    save_observations(stocked, KIBOR, {date(2026, 12, 31): 12.75})
    policy = "TS_GP_IR_SIRPR_AH.SBPOL0030"
    stocked.add(EasyDataSeries(key=policy, name="Policy rate", unit="Percent", synced_at=utcnow()))
    save_observations(stocked, policy, {date(2026, 12, 15): 11.5})
    stocked.commit()

    def current(key):
        return next(item for item in economic_data.indicators(stocked) if item.key == key)

    assert (current("kibor_6m_offer").value, current("kibor_6m_offer").source) == (12.75, "SBP EasyData")
    # No date to compare on the homepage's policy rate, so it stands while it is being read.
    assert current("policy_rate").value == 12.0
    stocked.get(EcoRate, "policy_rate").checked_at = utcnow() - timedelta(days=5)
    stocked.commit()
    assert (current("policy_rate").value, current("policy_rate").as_of) == (11.5, date(2026, 12, 15))


def test_a_period_is_bounded_and_a_bad_date_is_explained(stocked):
    _add_easydata(stocked)
    row, = economic_data.lookup(stocked, "6 month KIBOR offer", "2025-02", "2025-02")["results"]
    assert (row["history"]["first"]["date"], row["history"]["last"]["date"]) == ("2025-02-01", "2025-02-28")
    with pytest.raises(ValueError, match="start_date"):
        economic_data.lookup(stocked, "KIBOR", "last year")
    with pytest.raises(ValueError, match="after"):
        economic_data.lookup(stocked, "KIBOR", "2026", "2025")


# ------------------------------------------------------------- a rate that holds until changed

POLICY = "TS_GP_IR_SIRPR_AH.SBPOL0030"


@pytest.fixture
def policy(stocked):
    """SBP's own dates. The homepage of the fixture says 12.0, as the last change does."""
    stocked.add(EasyDataSeries(key=POLICY, name="SBP policy (target) rate", unit="Percent", synced_at=utcnow()))
    save_observations(stocked, POLICY, {
        date(2025, 5, 6): 11.0, date(2025, 5, 7): 11.0, date(2025, 12, 16): 10.5,
        date(2026, 4, 28): 11.5, date(2026, 10, 26): 12.0})
    stocked.get(EcoRate, "policy_rate").checked_at = datetime(2027, 1, 1, 4)
    stocked.commit()
    return stocked


def _policy_history(db, *period):
    row, = economic_data.lookup(db, "policy rate", *period)["results"]
    return row["history"]


def test_a_period_starts_at_the_rate_already_in_force(policy):
    found = _policy_history(policy, "2026-06", "2026-11")
    assert (found["from"], found["to"]) == ("2026-06-01", "2026-11-30")
    assert found["at_start"] == {"value": 11.5, "in_force_since": "2026-04-28"}
    assert found["changes"] == [["2026-10-26", 12.0]]
    assert found["at_end"] == {"value": 12.0, "in_force_since": "2026-10-26"}
    assert found["change"] == 0.5 and "changed 1 time in" in found["note"]


def test_a_period_with_no_change_still_has_a_rate(policy):
    found = _policy_history(policy, "2026-06", "2026-09")
    assert (found["at_start"], found["changes"]) == ({"value": 11.5, "in_force_since": "2026-04-28"}, [])
    assert "did not change" in found["note"]


def test_a_repeated_value_is_not_a_change(policy):
    found = _policy_history(policy, "2025-05-07", "2025-06")
    assert found["at_start"]["in_force_since"] == "2025-05-06" and found["changes"] == []


def test_a_rate_is_not_claimed_outside_the_days_it_is_known(policy):
    assert _policy_history(policy, "2020", "2025-06")["from"] == "2025-05-06"
    assert _policy_history(policy, "2026-12", "2027-12")["to"] == "2027-01-01"
    assert _policy_history(policy, "2020", "2021")["count"] == 0
    # The homepage shows a rate EasyData has not dated yet: 12.0 ended on some unknown day.
    policy.get(EcoRate, "policy_rate").value = 12.5
    policy.commit()
    assert _policy_history(policy, "2026-06")["to"] == "2026-10-26"


def test_each_period_of_a_holding_rate_is_new_evidence(policy):
    client = _client()

    def ask(start, end):
        before = client._begin_round()
        client._note_round_result("get_economic_data", client._execute_tool(
            "get_economic_data", {"query": "policy rate", "start_date": start, "end_date": end}, policy))
        return client._evidence_state() != before

    assert ask("2026-06", "2026-07") and ask("2026-08", "2026-09") and not ask("2026-08", "2026-09")


def test_the_research_step_says_what_a_holding_rate_did(policy):
    def note(start, end):
        arguments = {"query": "policy rate", "start_date": start, "end_date": end}
        raw = _client()._execute_tool("get_economic_data", arguments, policy)
        return build_step("get_economic_data", arguments, raw, label="x")["hits"][0]["note"]

    assert note("2026-06", "2026-11") == "11.5 at the start, then 1 change"
    assert note("2026-06", "2026-09") == "11.5 throughout"


# ------------------------------------------------------------------------------ the chat


def _names(tools):
    return [tool["function"]["name"] for tool in tools]


def test_the_tool_is_offered_only_when_there_is_something_to_look_up(db):
    assert "get_economic_data" not in _names(tools_for_turn(None, db))
    homepage_rates.refresh_homepage_rates(db)
    assert "get_economic_data" in _names(tools_for_turn(None, db))


@pytest.mark.parametrize("context", [None, "Circular A: text"])
def test_the_prompt_names_the_tool_only_on_a_turn_that_has_it(context):
    client = _client()
    assert "get_economic_data" not in client._chat_system_prompt(context)
    assert "get_economic_data" in client._chat_system_prompt(context, offers_economic_data=True)


def test_a_figure_counts_as_evidence_so_the_turn_is_not_cut_short(stocked):
    client = _client()

    def ask(**arguments):
        before = client._begin_round()
        client._note_round_result(
            "get_economic_data", client._execute_tool("get_economic_data", arguments, stocked))
        return client._evidence_state() != before

    assert ask(query="KIBOR") is True
    assert ask(query="KIBOR") is False
    assert ask(query="KIBOR", start_date="2026") is True


def test_a_bad_date_is_an_error_the_model_can_correct(stocked):
    client = _client()
    client._begin_round()
    raw = client._execute_tool("get_economic_data", {"query": "KIBOR", "start_date": "soon"}, stocked)
    client._note_round_result("get_economic_data", raw)
    assert "start_date" in json.loads(raw)["error"] and client._round_failed


def test_the_research_step_shows_the_figures(stocked):
    raw = _client()._execute_tool("get_economic_data", {"query": "6 month KIBOR offer"}, stocked)
    step = build_step("get_economic_data", {"query": "6 month KIBOR offer"}, raw, label="Looking up economic data")
    assert "12.69 % p.a." in json.dumps(step) and "1 value" in json.dumps(step)


def test_the_page_gets_rates_and_their_history(client, db_factory, monkeypatch):
    client, _ = client
    monkeypatch.setattr(homepage_rates, "_get_sbp", lambda *a, **k: _Response(PAGE))
    with db_factory() as session:
        homepage_rates.refresh_homepage_rates(session)
    rows = {row["id"]: row for row in client.get("/api/ecodata/indicators").json()}
    assert rows["kibor_6m_offer"]["value"] == 12.69 and rows["pib_fixed_15y"]["value_text"] == "Bids Rejected"
    history = client.get("/api/ecodata/history", params={"id": "kibor_6m_offer"}).json()
    assert history["points"] == [["2026-12-30", 12.69]]
    assert (history["holds"], history["known_until"]) == (False, None)
    assert client.get("/api/ecodata/history", params={"id": "policy_rate"}).json()["holds"] is True
    assert client.get("/api/ecodata/history", params={"id": "nope"}).status_code == 404
