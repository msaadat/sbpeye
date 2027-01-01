"""Charts in an answer: what is drawn, what is refused, and what a file gets instead."""

import json
from datetime import date, datetime, timedelta

import pytest

from sbpeye.ai import AIClient, AIConfig
from sbpeye.api.chat import _draw_charts
from sbpeye.chat_charts import CHART_BLOCK, MAX_CHARTS, charts_as_text, numbers_in, resolve_charts
from sbpeye.models import EcoDataSeries, EcoRate
from sbpeye.scraper.homepage_rates import utcnow


@pytest.fixture
def db(db_factory):
    session = db_factory()
    session.add(EcoRate(key="kibor_6m_offer", name="KIBOR 6-month offer", category="KIBOR", unit="%",
                        value=11.5, as_of=date(2026, 11, 30), checked_at=utcnow(), sort_order=1))
    for n in range(100):
        session.add(EcoDataSeries(name="kibor_6m_offer", value=11 + n / 100,
                                  date=datetime(2026, 6, 1) + timedelta(days=n)))
    session.commit()
    yield session
    session.close()


def fence(**spec):
    return "```chart\n" + json.dumps(spec) + "\n```"


def drawn(answer):
    return [json.loads(match.group(1)) for match in CHART_BLOCK.finditer(answer)]


def bars(*rows, **extra):
    return fence(**{"type": "bar", "title": "Ratios", "data": [
        {"label": label, "value": value} for label, value in rows], **extra})


def test_a_rate_is_read_from_the_database_not_from_the_model(db):
    answer = resolve_charts("Before.\n\n" + fence(
        type="line", indicator="kibor_6m_offer", start="2026-06", end="2026-07",
        title="Made up", data=[{"label": "x", "value": 99}]) + "\n\nAfter.", db, [])
    [chart] = drawn(answer)
    assert (chart["title"], chart["unit"], chart["count"]) == ("KIBOR 6-month offer", "%", 61)
    assert (chart["start"], chart["end"]) == ("2026-06-01", "2026-07-31")
    assert chart["highest"] == {"date": "2026-07-31", "value": 11.6}
    assert chart["checked"] is True and "data" not in chart
    assert answer.startswith("Before.\n\n```chart\n") and answer.endswith("```\n\nAfter.")


def test_an_open_period_is_fixed_to_the_days_it_covered(db):
    [chart] = drawn(resolve_charts(fence(type="line", indicator="kibor_6m_offer"), db, []))
    assert (chart["start"], chart["end"]) == ("2026-06-01", "2026-09-08")


def test_a_series_is_columns_until_there_are_too_many(db):
    ask = lambda end: drawn(resolve_charts(
        fence(type="bar", indicator="kibor_6m_offer", end=end), db, []))[0]["type"]
    assert (ask("2026-06"), ask("2026-08")) == ("bar", "line")


@pytest.mark.parametrize("spec,reason", [
    ({"type": "line", "indicator": "gold"}, "does not name"),
    ({"type": "line", "indicator": "kibor_6m_offer", "start": "2020", "end": "2021"}, "fewer than two"),
    ({"type": "line", "indicator": "kibor_6m_offer", "start": "June"}, "dates"),
    ({"type": "pie", "indicator": "kibor_6m_offer"}, "parts of a whole"),
    ({"type": "line", "title": "x", "data": [{"label": "a", "value": 1}]}, "a line needs"),
    ({"type": "radar"}, "can be drawn"),
    ({"type": "bar", "title": "x", "data": []}, "no figures"),
    ({"type": "bar", "title": "x", "data": [{"label": "a", "value": "10"}]}, "not a number"),
    ({"type": "bar", "data": [{"label": "a", "value": 10}]}, "no title"),
    ({"type": "bar", "title": "x", "data": [{"label": "a", "value": 10}] * 31}, "at most 30"),
    ({"type": "pie", "title": "x", "data": [{"label": "a", "value": 10}, {"label": "b", "value": -10}]}, "negative"),
])
def test_a_chart_that_cannot_be_drawn_says_why(db, spec, reason):
    answer = resolve_charts(f"See below.\n\n{fence(**spec)}\n\nMore.", db, ["10 and 1"])
    assert not drawn(answer)
    assert "*A chart was left out: " in answer and reason in answer
    assert answer.startswith("See below.") and answer.endswith("More.")


@pytest.fixture
def rates(db):
    """A policy rate stored by its changes, another rate in per cent, and one in rupees."""
    db.add_all([
        EcoRate(key="policy_rate", name="SBP policy (target) rate", category="Policy rate", unit="% p.a.",
                value=12.0, checked_at=datetime(2026, 9, 20), sort_order=0),
        EcoRate(key="usd_pkr_m2m", name="USD/PKR", category="Exchange rate", unit="PKR",
                value=276.0, as_of=date(2026, 9, 1), checked_at=utcnow(), sort_order=2)])
    for day, value in ((datetime(2026, 4, 28), 11.5), (datetime(2026, 8, 3), 12.0)):
        db.add(EcoDataSeries(name="policy_rate", date=day, value=value))
    db.commit()
    return db


def test_a_rate_that_holds_is_drawn_over_the_whole_period(rates):
    [chart] = drawn(resolve_charts(fence(type="bar", indicator="policy_rate", start="2026-06", end="2026-08"), rates, []))
    assert (chart["type"], chart["step"], chart["count"]) == ("line", True, 1)
    assert chart["first"] == {"date": "2026-06-01", "value": 11.5}
    assert chart["last"] == {"date": "2026-08-31", "value": 12.0}
    # No change at all is a flat line, and no line runs past the day the rate was last read.
    [flat] = drawn(resolve_charts(fence(type="line", indicator="policy_rate", start="2026-06", end="2026-07"), rates, []))
    assert flat["count"] == 0 and flat["lowest"]["value"] == flat["highest"]["value"] == 11.5
    [late] = drawn(resolve_charts(fence(type="line", indicator="policy_rate", start="2026-08", end="2027-12"), rates, []))
    assert late["end"] == "2026-09-20"


def test_series_in_one_unit_share_a_chart(rates):
    answer = resolve_charts(fence(
        type="line", indicators=["kibor_6m_offer", "policy_rate", "policy_rate"], start="2026-06", end="2026-08"), rates, [])
    [chart] = drawn(answer)
    assert chart["title"] == "KIBOR 6-month offer and SBP policy (target) rate"
    assert (chart["type"], chart["unit"], chart["start"], chart["end"]) == ("line", "%", "2026-06-01", "2026-08-31")
    kibor, policy = chart["series"]
    assert (kibor["count"], "step" in kibor, policy["count"], policy["step"]) == (92, False, 1, True)
    text = charts_as_text(answer)
    assert "- KIBOR 6-month offer (92 values). First 11 on 2026-06-01" in text
    assert "- SBP policy (target) rate (1 change). First 11.5 on 2026-06-01, last 12 on 2026-08-31" in text


@pytest.mark.parametrize("keys,reason", [
    (["kibor_6m_offer", "usd_pkr_m2m"], "different units"),
    (["kibor_6m_offer", "gold"], "one of its series"),
    ([f"rate_{n}" for n in range(3)], "one of its series"),
])
def test_series_that_cannot_share_a_chart(rates, keys, reason):
    answer = resolve_charts(fence(type="line", indicators=keys), rates, [])
    assert not drawn(answer) and reason in answer


def test_one_name_in_the_list_is_an_ordinary_chart(rates):
    [chart] = drawn(resolve_charts(fence(type="line", indicators=["kibor_6m_offer"]), rates, []))
    assert chart["indicator"] == "kibor_6m_offer" and "series" not in chart


def test_a_figure_nobody_read_takes_its_chart_with_it(db):
    given = ["Tier 1 is 7.5% and total capital is 11.50%."]
    assert drawn(resolve_charts(bars(("Tier 1", 7.5), ("Total", 11.5)), db, given))
    refused = resolve_charts(bars(("Tier 1", 7.5), ("Buffer", 2.25)), db, given)
    assert not drawn(refused) and "its figure for Buffer was not found" in refused
    # The refusal is replayed next turn, and must not be what lets the figure through.
    assert not drawn(resolve_charts(bars(("Buffer", 2.25)), db, [refused]))


@pytest.mark.parametrize("value,text,found", [
    (1234567, "Rs 1,234,567 million", True),
    (1234567, "12,34,567", True),
    (-3.2, "fell 3.2%", True),
    (12.7, "the offer was 12.69", True),   # rounded
    (13, "the offer was 12.69", True),
    (12.8, "the offer was 12.69", False),
    (12.69, "the offer was 12.7", False),  # more precise than what was read
    (45, "", False),
])
def test_what_counts_as_having_read_a_figure(db, value, text, found):
    assert bool(drawn(resolve_charts(bars(("a", value)), db, [text]))) is found


def test_numbers_are_read_out_of_json():
    assert numbers_in(['{"points": [["2026-06-01", 11.2], ["2026-06-02", 1100]]}']) == [1, 2, 6, 11.2, 1100, 2026]


def test_labels_are_plain_text(db):
    [chart] = drawn(resolve_charts(bars(
        ("[[circular:abc|BPRD 1]]", 5), title="Under [[law:x|the Act]] ```", unit="%"), db, ["5"]))
    assert chart["title"] == "Under the Act '''" and chart["data"][0]["label"] == "BPRD 1"


def test_only_so_many_charts_and_a_cut_off_one_is_dropped(db):
    many = resolve_charts("\n\n".join([bars(("a", 5))] * (MAX_CHARTS + 1)), db, ["5"])
    assert len(drawn(many)) == MAX_CHARTS and "at most 4" in many
    cut = resolve_charts('Text.\n\n```chart\n{"type": "bar", "ti', db, [])
    assert not drawn(cut) and "could not be read" in cut


def test_other_code_blocks_and_plain_answers_are_untouched(db):
    for answer in ("Plain.", "```\nchart\n```", "```json\n{}\n```"):
        assert resolve_charts(answer, db, []) == answer


# ------------------------------------------------------------------ in a chat turn


def _client(*messages):
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    client._turn_messages = list(messages)
    return client


def test_the_models_own_tool_call_does_not_vouch_for_a_figure(db):
    call = {"role": "assistant", "content": "I expect 42.5", "tool_calls": [{"id": "1"}]}
    assert not drawn(_client(call).draw_charts(bars(("a", 42.5)), db))
    assert drawn(_client(call, {"role": "tool", "content": '{"value": 42.5}'}).draw_charts(bars(("a", 42.5)), db))
    # "Chart those": the figures are in the answer before.
    assert drawn(_client({"role": "assistant", "content": "It is 42.5."}).draw_charts(bars(("a", 42.5)), db))


def test_the_prompt_vouches_for_no_figure_of_its_own(db):
    client = _client()
    client._turn_messages = client._chat_full_messages([{"role": "user", "content": "chart it"}], None, None)
    assert not drawn(client.draw_charts(bars(("a", 11.35)), db))


def test_a_failed_check_never_saves_the_models_version(db):
    class Broken:
        def draw_charts(self, answer, db):
            raise RuntimeError("no")

    for client in (Broken(), None):
        answer = _draw_charts(client, "Text.\n\n" + bars(("a", 5)), db)
        assert answer == "Text.\n\n*A chart was left out: it could not be checked.*"
        assert _draw_charts(client, "No chart.", db) == "No chart."


# ------------------------------------------------------------------ in a file


def test_an_export_gets_the_figures(db):
    text = charts_as_text(resolve_charts(
        fence(type="line", indicator="kibor_6m_offer", end="2026-07") + "\n\n"
        + bars(("Tier 1", 7.5), ("Total | all", 1100), unit="%"), db, ["7.5 1100"]))
    assert "```" not in text
    assert "**KIBOR 6-month offer (%), 2026-06-01 to 2026-07-31** (chart of 61 values)" in text
    assert "First 11 on 2026-06-01, last 11.6 on 2026-07-31" in text
    assert "| Tier 1 | 7.5 |" in text and "| Total / all | 1,100 |" in text
