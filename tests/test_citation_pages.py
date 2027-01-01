"""A citation opens at the page it was read from, and never at one nobody read."""

import json

import pytest

from sbpeye.chat_export import CitationIndex, linkify_citations
from sbpeye.citation_handles import CitationHandles, StreamExpander
from sbpeye.citation_pages import split_argument, split_label, split_slug

LETTER = "[[circular:c-1|BPRD Circular No. 08 of 2016]]"
ANNEX = "[[attachment:a-1|C8-Annex.pdf]]"
ACT = "[[law:l-1|State Bank of Pakistan Act, 1956]]"

DEPOSITS = "Stable deposits are those covered by an effective deposit insurance scheme."
OUTFLOWS = "Run-off factors for wholesale funding apply to unsecured obligations callable within thirty days."
REPORTING = "Monthly returns are submitted electronically before the fifteenth working day."


def _handles(*results) -> CitationHandles:
    handles = CitationHandles()
    for result in results:
        text = result if isinstance(result, str) else json.dumps(result)
        handles.pages.read(text)
        handles.to_handles(text)
    return handles


def _annexure_read(*pages):
    return {
        "citation": LETTER, "attachment_citation": ANNEX,
        "passages": [{"passage": text, "page": page} for page, text in pages],
    }


ALL = _annexure_read((14, DEPOSITS), (15, OUTFLOWS), (16, REPORTING))


# ------------------------------------------------------------ the page the model writes


@pytest.mark.parametrize("written", [
    "[[a:C8-Annex#15]]", "[[a:C8-Annex#p15]]", "[[a:C8-Annex#p. 15]]", "[[a:C8-Annex#<15>]]",
    "[[a:C8-Annex, page 15]]", "[[a:C8-Annex#15-16]]", "[[A: c8-annex#15 ]]",
])
def test_a_page_written_on_a_handle_reaches_the_label(written):
    assert _handles(ALL).expand(f"See {written}.") == "See [[attachment:a-1|C8-Annex.pdf, p. 15]]."


def test_a_page_the_turn_never_read_is_dropped_and_the_citation_kept():
    handles = _handles(ALL)
    assert handles.expand("See [[a:C8-Annex#40]].") == f"See {ANNEX}."
    assert handles.dropped == []


def test_an_unknown_handle_leaves_no_page_behind():
    assert _handles(ALL).expand("See [[a:Nothing#15]].") == "See Nothing."


def test_a_slug_that_ends_in_a_number_is_not_a_page():
    handles = _handles({"citation": "[[circular:c-9|BPRD Circular Letter No. 01 of 2021]]"})
    assert handles.expand("[[c:BPRD-CL-01-2021]]") == "[[circular:c-9|BPRD Circular Letter No. 01 of 2021]]"


def test_a_page_arrives_whole_however_the_stream_is_cut():
    answer = "Under [[a:C8-Annex#15]] and [[l:State-Bank-of-Pakistan-Act-1956#3]] banks report."
    law = {"citation": ACT, "passages": [{"passage": "Powers.", "page": 3}]}
    whole = _handles(ALL, law).expand(answer)
    assert "C8-Annex.pdf, p. 15]]" in whole and "Act, 1956, p. 3]]" in whole
    for size in (1, 3, 7):
        expander = StreamExpander(_handles(ALL, law))
        pieces = [expander.feed(answer[i : i + size]) for i in range(0, len(answer), size)]
        assert "".join([*pieces, expander.close()]) == whole


def test_a_letter_cited_at_a_page_of_its_annexure_opens_the_annexure():
    assert _handles(ALL).expand("[[c:BPRD-C-08-2016#15]]") == (
        "[[attachment:a-1|BPRD Circular No. 08 of 2016, C8-Annex.pdf, p. 15]]")
    # Two annexures have a page 15: which was meant is a guess, so neither is opened.
    other = {**ALL, "attachment_citation": "[[attachment:a-2|C8-Annex-B.pdf]]"}
    assert _handles(ALL, other).expand("[[c:BPRD-C-08-2016#15]]") == LETTER


# ------------------------------------------------------------- what counts as having read


def test_pages_are_read_from_search_rows():
    handles = _handles({
        "lexical_results": [{"citation": LETTER, "matching_passages": [
            {"passage": "The letter.", "page": None, "attachment_citation": None},
            {"passage": OUTFLOWS, "page": 15, "attachment_citation": ANNEX}]}],
        "law_results": [{"citation": ACT, "passages": [{"passage": "Powers.", "page": 7}]}],
    })
    assert handles.pages.has("attachment", "a-1", 15)
    assert handles.pages.has("law", "l-1", 7)
    assert not handles.pages.has("circular", "c-1", 15)


def test_pages_are_read_from_context_handed_over_as_prose():
    context = (
        f"Small documents included in full:\n\nSource: {ANNEX}\nFull extracted text:\n"
        f"[[SBPEYE_PAGE:1]]\n{DEPOSITS}\n[[SBPEYE_PAGE:2]]\n{OUTFLOWS}\n\n"
        "Automatically retrieved passages for this question:\n\n"
        "Source: [[attachment:a-2|C6-Annex.pdf]]\nPassage:\nC6-Annex.pdf. Page 8. Returns."
    )
    for given in (context, {"citation": LETTER, "document_context": context}):
        handles = _handles(given)
        assert [page for page in range(1, 10) if handles.pages.has("attachment", "a-1", page)] == [1, 2]
        assert handles.pages.has("attachment", "a-2", 8)
    assert handles.pages.annexure("c-1", 8) == ("a-2", "C6-Annex.pdf")


def test_an_earlier_answers_page_survives_the_next_turn():
    handles = CitationHandles()
    replayed = handles.for_history("See [[attachment:a-1|C8-Annex.pdf, p. 15]].")
    assert replayed == "See [[a:C8-Annex#15]]."
    assert handles.expand(replayed) == "See [[attachment:a-1|C8-Annex.pdf, p. 15]]."
    # The name alone made the handle, so the document has one however often it is cited.
    assert handles.to_handles(ANNEX) == "[[a:C8-Annex]]"


# ----------------------------------------------------------- where the model wrote none


def test_the_page_a_sentence_repeats_is_added():
    complete = _handles(ALL).pages.complete
    assert complete(
        f"Overview of the rules.\n\n- Unsecured wholesale obligations callable within thirty days "
        f"carry run-off factors {ANNEX}.\n- Returns are submitted electronically each month, by the "
        f"fifteenth working day {ANNEX}."
    ).count(", p. 15]]") == 1
    assert ", p. 14]]" in complete(f"Under {ANNEX}, stable deposits are covered by deposit insurance.")


def test_an_unclear_sentence_gets_no_page():
    answer = f"The framework is set out in {ANNEX}."
    assert _handles(ALL).pages.complete(answer) == answer


def test_pages_that_share_their_words_are_told_apart_by_phrases():
    handles = _handles(_annexure_read(
        (20, "If a bank assesses that a counterparty bank does not meet the definition of Grade A, "
             "exposures to it shall be classified as Grade B or Grade C."),
        (21, "Grade B refers to exposures to a counterparty bank subject to credit risk. The "
             "definition of each grade is assessed by the bank; exposures not classified meet Grade A."),
    ))
    assert ", p. 20]]" in handles.pages.complete(
        f"Where a counterparty bank does not meet the definition of Grade A, exposures to it are "
        f"classified as Grade B or Grade C {ANNEX}.")


def test_a_sentence_from_a_page_that_was_not_read_gets_none():
    """It shares a few words with every page of its document, and more with one than another."""
    answer = (f"Banks submit a contingency plan for wholesale funding to the supervisor each year, "
              f"with unsecured lines tested against a stress scenario {ANNEX}.")
    assert _handles(ALL).pages.complete(answer) == answer


def test_the_only_page_read_is_the_page_meant():
    handles = _handles(_annexure_read((15, OUTFLOWS)))
    assert handles.pages.complete(f"See {ANNEX}.") == "See [[attachment:a-1|C8-Annex.pdf, p. 15]]."


def test_completing_changes_nothing_else():
    handles = _handles(ALL)
    for answer in ("", "No citation.", f"The letter {LETTER}.", f"Never opened {ACT}.",
                   "Placed [[attachment:a-1|C8-Annex.pdf, p. 14]] already."):
        assert handles.pages.complete(answer) == answer


# ------------------------------------------------------------------ the forms themselves


def test_labels_and_slugs_split():
    assert split_label("C8-Annex.pdf, p. 15") == ("C8-Annex.pdf", 15)
    assert split_label("State Bank of Pakistan Act, 1956") == ("State Bank of Pakistan Act, 1956", None)
    assert split_slug("C8-Annex#15") == ("C8-Annex", 15)
    assert split_slug("C8-Annex") == ("C8-Annex", None)
    assert split_argument("[[a:C8-Annex#15]]") == ("[[a:C8-Annex]]", 15)
    assert split_argument("a:C8-Annex#p15") == ("a:C8-Annex", 15)
    assert split_argument("BPRD Circular No. 08 of 2016") == ("BPRD Circular No. 08 of 2016", None)


def test_an_exported_link_opens_the_pdf_at_the_page():
    index = CitationIndex(
        {("attachment", "a-1"): "https://www.sbp.org.pk/a.pdf", ("law", "l-1"): "https://www.sbp.org.pk/acts"},
        {})
    assert linkify_citations(
        "[[attachment:a-1|C8-Annex.pdf, p. 15]] [[law:l-1|The Act, p. 3]]", index, is_assistant=True,
    ) == ("[C8-Annex.pdf, p. 15](https://www.sbp.org.pk/a.pdf#page=15) "
          "[The Act, p. 3](https://www.sbp.org.pk/acts)")
