"""The checklist parser: which heading and clause number each passage sits under.

PDFs are drawn here with PyMuPDF rather than checked in, so each test shows the page it is
about.
"""

import pymupdf
import pytest

from sbpeye.ai import AIClient, AIConfig
from sbpeye.checklist import scanned_page_gap, segment_document
from sbpeye.document_structure import (
    Element,
    _missed_blocks,
    _plain,
    _table_elements,
    pdf_elements,
    read_passages,
    text_elements,
    unreadable_pages,
)


def _document(**overrides):
    return {"doc_id": "a1", "doc_type": "attachment", "doc_label": "rules.pdf", "text": "", **overrides}


def _refs(text):
    return [unit.ref for unit in segment_document(_document(text=text))]


def _paths(elements):
    return [(p.text, p.heading_path, p.markers) for p in read_passages(elements)]


def _items(*texts, page=1, left=90.0):
    return [Element("text", text, page, left) for text in texts]


@pytest.fixture
def pdf(tmp_path):
    def build(*pages):
        path = tmp_path / "rules.pdf"
        document = pymupdf.open()
        for lines in pages:
            page = document.new_page()
            if lines == "scan":
                pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 200))
                pixmap.clear_with(120)
                page.insert_image(pymupdf.Rect(50, 50, 500, 700), pixmap=pixmap)
                continue
            for number, line in enumerate(lines):
                page.insert_text((72, 90 + number * 26), line, fontsize=11)
        document.save(path)
        return path

    return build


# ------------------------------------------------------------------- clause numbers


def test_a_lettered_list_runs_on_through_i_instead_of_starting_a_roman_one():
    markers = [m for _, _, m in _paths(_items("(g) Seven.", "(h) Eight.", "(i) Nine.", "(j) Ten."))]

    assert markers == [["(g)"], ["(h)"], ["(i)"], ["(j)"]]


def test_an_indented_roman_list_nests_under_its_letter():
    elements = [
        *_items("(h) The policy shall cover:"),
        *_items("(i) scope;", "(ii) limits;", left=126.0),
        *_items("(i) Records shall be kept."),
    ]

    assert [m for _, _, m in _paths(elements)] == [["(h)"], ["(h)", "(i)"], ["(h)", "(ii)"], ["(i)"]]


def test_a_list_carries_on_across_a_page_whose_margin_moved():
    elements = [*_items("a) First.", page=1, left=90.0), *_items("b) Second.", page=2, left=130.0)]

    assert [m for _, _, m in _paths(elements)] == [["a"], ["b"]]


def test_a_compound_number_states_its_own_path():
    assert _refs("2.3(a) Banks shall report.") == ["Para 2 > Sub-para 3 > Clause (a)"]


@pytest.mark.parametrize("line", [
    "No. 5 of 2019 is withdrawn.",
    "2.5 percent of deposits shall be held.",
    "30 days are allowed.",
    "i.e. the head office.",
])
def test_ordinary_text_is_not_read_as_a_clause_number(line):
    assert _refs(line) == ["Para 1"]


def test_unnumbered_paragraphs_do_not_take_the_number_of_a_numbered_one():
    """ "Para 2" has to be the paragraph SBP numbered 2."""
    text = "Dear Sir\n\nPlease refer to the circular.\n\n1. Banks shall report.\n\n2. Banks shall keep records."

    assert _refs(text) == ["Unnumbered para 1", "Unnumbered para 2", "Para 1", "Para 2"]


# ------------------------------------------------------------------------- headings


def test_an_annexure_title_governs_every_section_under_it():
    """BPRD Circular 06 of 2019, Annexure-A: the title is what makes the list a ban."""
    elements = [
        Element("heading", "XIV. INFORMATION TECHNOLOGY", 20, level=3),
        *_items("(a) Policy shall be approved.", page=20),
        Element("heading", "ANNEXURE-A", 21, level=0),
        Element("heading", "List of Functions", 21, level=3),
        Element("heading", "Not to Be Performed By Third Party Employees", 21, level=3),
        Element("heading", "1. General Banking", 21, level=3),
        Element("heading", "1.1 Account Opening", 21, level=3),
        *_items("a) Scrutiny of documents.", page=21),
        Element("heading", "11. Compliance", 23, level=3),
        *_items("a) Coordination with inspection teams.", page=23),
        Element("heading", "ANNEXURE-A", 24, level=0),
        *_items("b) Advisory role.", page=24),
    ]
    title = "List of Functions Not to Be Performed By Third Party Employees"

    assert [path for _, path, _ in _paths(elements)] == [
        ["XIV. INFORMATION TECHNOLOGY"],
        ["ANNEXURE-A", title, "1. General Banking", "1.1 Account Opening"],
        ["ANNEXURE-A", title, "11. Compliance"],
        ["ANNEXURE-A", title, "11. Compliance"],
    ]


def test_neither_the_document_title_nor_its_contents_page_heads_the_sections():
    elements = [
        Element("heading", "Framework for Outsourcing", 1, level=9),
        Element("heading", "Table of Contents", 2, level=2),
        Element("heading", "I. INTRODUCTION", 3, level=3),
        *_items("(a) Banks shall comply.", page=3),
    ]

    assert [(text, path) for text, path, _ in _paths(elements)] == [
        ("Framework for Outsourcing", []),
        ("(a) Banks shall comply.", ["I. INTRODUCTION"]),
    ]


def test_a_heading_that_leads_nowhere_is_kept_as_text():
    elements = [
        Element("heading", "1. First Women Bank", 1),
        Element("heading", "2. Habib Bank", 1),
    ]

    assert [text for text, _, _ in _paths(elements)] == ["1. First Women Bank", "2. Habib Bank"]


def test_a_heading_that_imposes_a_duty_is_a_passage():
    elements = [Element("heading", "3. Banks shall report every loss to SBP", 1)]

    assert _paths(elements) == [("3. Banks shall report every loss to SBP", [], ["3"])]


def test_a_sentence_cut_by_a_page_break_is_one_passage():
    elements = [*_items("(a) The policy shall include roles &", page=6), *_items("Responsibilities of all.", page=7)]
    passages = read_passages(elements)

    assert [p.text for p in passages] == ["(a) The policy shall include roles & Responsibilities of all."]
    assert (passages[0].page_start, passages[0].page_end) == (6, 7)


def test_extracted_text_keeps_its_page_numbers_and_loses_its_contents_page():
    text = (
        "[[SBPEYE_PAGE:1]]\nI. INTRODUCTION .................... 2\n"
        "[[SBPEYE_PAGE:2]]\nI. INTRODUCTION\n(a) Banks shall adopt this\nframework.\n2"
    )

    units = segment_document(_document(text=text))

    assert [(u.source_text, u.heading_path, u.page_start) for u in units] == [
        ("(a) Banks shall adopt this framework.", ["I. INTRODUCTION"], 2)
    ]


def test_no_text_is_lost_between_reading_and_passages():
    text = "MARKET RULES\n\nBanks shall:\n\n1. report\n   a) daily;\n   b) monthly.\n\nSCHEDULE I\n\nFees\n\nRs. 500"
    kept = " ".join(p.text + " " + " ".join(p.heading_path) for p in read_passages(text_elements(text)))

    assert all(word in kept for word in text.replace("\n", " ").split())


# ------------------------------------------------------------------------------ PDFs


def test_a_pdf_is_read_with_its_page_numbers(pdf):
    path = pdf(
        ["(a) Banks shall report every loss to the State Bank of Pakistan."],
        ["(b) Banks shall keep records of every report for five years."],
    )

    units = segment_document(_document(local_path=str(path)))

    assert [(u.ref, u.page_start) for u in units] == [("Para (a)", 1), ("Para (b)", 2)]


def test_scanned_pages_are_named_and_blank_ones_are_not(pdf):
    path = pdf(["Banks shall report every loss to the State Bank."], "scan", [], "scan", "scan")

    assert unreadable_pages(path) == [2, 4, 5]
    gap = scanned_page_gap(_document(local_path=str(path)))
    assert gap["reason"] == "scanned_pages"
    assert gap["error"] == "No readable text on pages 2, 4-5."


def test_a_fully_scanned_pdf_reports_the_scan_and_nothing_else(pdf):
    path = pdf("scan")

    result = AIClient(AIConfig()).generate_checklist(
        label="Rules", documents=[_document(local_path=str(path), file_type="pdf")]
    )

    assert result["checklist_items"] == []
    assert result["status"] == "completed_with_gaps"
    assert [gap["reason"] for gap in result["coverage_gaps"]] == ["scanned_pages"]


# ------------------------------------- faults found in the Prudential Regulations


def _heading(text, level=1, page=1):
    return Element("heading", text, page, 72.0, level)


def test_each_regulation_heads_only_its_own_sections():
    paths = _paths([
        _heading("REGULATION R-1"), _heading("EXPOSURE LIMITS"),
        _heading("1. Single Obligor Limit"), *_items("Limits are as under."),
        _heading("REGULATION R-2"), _heading("CONTINGENT LIABILITIES"), *_items("Ten times equity."),
        _heading("REGULATION R-3"), _heading("FINANCIAL ANALYSIS"),
        _heading("1. Statements"), *_items("Banks shall obtain a copy."),
    ])
    assert [path for _, path, _ in paths] == [
        ["REGULATION R-1 EXPOSURE LIMITS", "1. Single Obligor Limit"],
        ["REGULATION R-2 CONTINGENT LIABILITIES"],
        ["REGULATION R-3 FINANCIAL ANALYSIS", "1. Statements"],
    ]


def test_a_numbered_clause_after_a_headed_section_is_not_part_of_it():
    paths = _paths([
        _heading("REGULATION R-1 EXPOSURE LIMITS"),
        _heading("1. Single Obligor Limit"), *_items("Limits are as under."),
        _heading("2. Related Party Limit"), *_items("a) Loans to employees.", "b) Placement of funds."),
        *_items("3. Banks are required to follow Annexure-I."),
    ])
    assert paths[-1][1:] == (["REGULATION R-1 EXPOSURE LIMITS"], ["3"])


def test_section_numbers_with_a_letter_follow_the_plain_one():
    paths = _paths([
        _heading("CHAPTER 12"), _heading("EXPORTS"),
        _heading("11. Delivery of Documents."), *_items("Text one."),
        _heading("11A. Dispatch by Exporters."), *_items("i) Overdues.", "ii) Value."),
        *_items("12. Export of Software and Services."),
        _heading("i) Definitions:"), *_items("a) IT companies mean entities."),
        _heading("13. Exports to Afghanistan."), *_items("Text two."),
    ])
    by_text = {text: path for text, path, _ in paths}
    assert by_text["ii) Value."] == ["CHAPTER 12 EXPORTS", "11A. Dispatch by Exporters."]
    assert by_text["a) IT companies mean entities."] == [
        "CHAPTER 12 EXPORTS", "12. Export of Software and Services.", "i) Definitions:"
    ]
    assert by_text["Text two."] == ["CHAPTER 12 EXPORTS", "13. Exports to Afghanistan."]


def test_a_preface_does_not_head_the_regulations_after_it():
    paths = _paths([
        _heading("Preface"), *_items("These regulations replace earlier ones."),
        _heading("Regulation HF 1: Minimum Requirements", level=2), *_items("Banks shall have a policy."),
    ])
    assert paths[-1][1] == ["Regulation HF 1: Minimum Requirements"]


def test_a_continued_table_row_keeps_its_columns():
    (table,) = _table_elements(
        "|Class|Determinant|Provision|\n|---|---|---|\n|Substandard|overdue by 90|25% of the|\n||days or more|balance|",
        14, 72.0,
    )
    assert table.text.splitlines()[-1] == "|  | days or more | balance |"


def test_a_table_heading_cut_by_a_column_line_is_rejoined():
    words = set("effective date for single obligor or group exposure limit as a disclosed".split())
    (table,) = _table_elements(
        "||Ex<br>(as disc|posure limit<br>losed)|\n|---|---|---|\n"
        "|Effective date|For singl|e obligor|\n|2013|25|20|", 8, 72.0, words,
    )
    assert table.text.splitlines() == [
        "|  | Exposure limit (as disclosed) |  |",
        "| --- | --- | --- |",
        "| Effective date | For single obligor |  |",
        "| 2013 | 25 | 20 |",
    ]


def test_an_introduction_run_together_with_its_first_item_is_split():
    from sbpeye.document_structure import _split_run_on_items

    assert _split_run_on_items("2. The following shall not count: a) Bills. b) Cover.") == [
        "2. The following shall not count:", "a) Bills.", "b) Cover."
    ]


def test_a_link_reads_as_its_words():
    assert _plain("See **[BPRD Circular 17](https://www.sbp.org.pk/bprd/2021/CL17.htm)** [insert name]") == (
        "See BPRD Circular 17 [insert name]"
    )


def test_text_the_layout_leaves_out_is_put_back(pdf, monkeypatch):
    import pymupdf4llm

    path = pdf([
        "1. Banks shall publish their charges every quarter.",
        "2. A deposit unclaimed for ten years shall be surrendered to the State Bank.",
        "3. Banks shall keep the record for five years.",
    ])
    real = pymupdf4llm.to_markdown

    def lossy(*args, **kwargs):
        pages = real(*args, **kwargs)
        for page in pages:
            at = page["text"].index("2. A deposit")
            end = page["text"].index("State Bank.") + len("State Bank.")
            page["text"] = page["text"][:at] + " " * (end - at) + page["text"][end:]
        return pages

    monkeypatch.setattr(pymupdf4llm, "to_markdown", lossy)
    assert "unclaimed for ten years shall be surrendered" in " ".join(e.text for e in pdf_elements(path))


def test_nothing_is_put_back_on_a_page_that_was_read_whole(pdf):
    path = pdf(["1. Banks shall publish their charges every quarter."])
    with pymupdf.open(path) as document:
        assert _missed_blocks(document[0], "1. **Banks** shall publish their charges every quarter.") == []


def test_a_divider_page_is_not_reported_as_a_scan(pdf):
    assert unreadable_pages(pdf(["1. Banks shall report."], ["ANNEXURES"], "scan")) == [3]


def test_a_heading_over_a_series_of_regulations_heads_all_of_them():
    paths = _paths([
        _heading(": C) REGULATIONS"),
        _heading("REGULATION 1 PRE-CONDITIONS"), *_items("Banks shall have a policy."),
        _heading("REGULATION 2 GENERAL REQUIREMENTS"), *_items("A proposal shall be made."),
    ])
    assert [path for _, path, _ in paths] == [
        ["C) REGULATIONS", "REGULATION 1 PRE-CONDITIONS"],
        ["C) REGULATIONS", "REGULATION 2 GENERAL REQUIREMENTS"],
    ]


def test_a_clause_number_run_into_its_text_is_still_a_number():
    markers = [m for _, _, m in _paths(_items("9) Banks shall not sell.", "10)In case of joint owners."))]
    assert markers == [["9"], ["10"]]
