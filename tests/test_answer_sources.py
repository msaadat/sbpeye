"""The documents an answer cites, and the sentence quoted from each.

A quotation is found by comparing words, so what matters is that it is always the document's
own text, that it is left out when nothing matches, and that cutting it never changes a figure.
"""

from sbpeye.answer_sources import QUOTE_CHARS, answer_sources, find_quote
from sbpeye.models import Attachment, ChatMessage, ChatSession, RegDocument, RegDocumentVersion

from conftest import TEST_ADMIN_ID, make_circular, sign_in

LETTER = (
    "The Presidents/Chief Executives\n\nAll Banks\n\nMinimum rate of return on saving deposits\n\n"
    "Please refer to the earlier circular on the captioned subject.\n\n"
    "2. The minimum profit rate shall only be applicable on the deposits of natural persons "
    "maintaining monthly average balance of up to PKR 10 million.\n\n"
    "3. All other instructions on the subject shall remain unchanged."
)
CLAIM = "It covers natural persons with a monthly average balance of up to PKR 10 million."


def _seed(db):
    circular = make_circular("c-1", title="Minimum rate of return on saving deposits",
                             reference="BPRD Circular Letter No. 15 of 2026", content_text=LETTER,
                             status="amended")
    db.add(circular)
    db.add(Attachment(
        id="a-1", circular_id="c-1", original_url="https://x/a.pdf", filename="Annex.pdf",
        content_text="[[SBPEYE_PAGE:1]]\nContents\n\n[[SBPEYE_PAGE:2]]\n"
                     "Banks shall verify the customer's fingerprint before an account is opened.",
        ocr_state='{"read": [2], "blank": []}'))
    db.add(RegDocument(id="l-1", title="Some Act, 1956", normalized_title="some act", doc_type="law"))
    db.add(RegDocumentVersion(
        id="v-1", document_id="l-1", content_hash="h", is_current=1, file_type="pdf",
        content_text="[[SBPEYE_PAGE:3]]\nThe quorum of the Committee shall be four members."))
    db.commit()


def test_a_source_carries_the_sentence_that_bears_the_claim_out(db_factory):
    db = db_factory()
    _seed(db)
    found = answer_sources(db, f"{CLAIM} [[circular:c-1|BPRD Circular Letter No. 15 of 2026]]")
    assert len(found) == 1
    assert found[0]["status"] == "amended"
    assert found[0]["quote"] in " ".join(LETTER.split())
    assert "natural persons" in found[0]["quote"] and "PKR 10 million" in found[0]["quote"]


def test_each_document_is_listed_once_in_the_order_it_is_cited(db_factory):
    db = db_factory()
    _seed(db)
    answer = ("The quorum of the Committee is four members [[law:l-1|Some Act, 1956, p. 3]].\n"
              f"{CLAIM} [[circular:c-1|X]]\nAgain, {CLAIM} [[circular:c-1|X]]\n"
              "[[circular:gone|BPRD Circular No. 1 of 1990]]")
    found = answer_sources(db, answer)
    assert [(item["kind"], item["id"]) for item in found] == [("law", "l-1"), ("circular", "c-1")]
    assert (found[0]["label"], found[0]["page"]) == ("Some Act, 1956", 3)


def test_a_quotation_from_a_scan_says_a_model_read_it(db_factory):
    db = db_factory()
    _seed(db)
    found = answer_sources(
        db, "The fingerprint of a customer is verified before an account is opened. [[attachment:a-1|Annex.pdf]]")
    assert found[0]["page"] == 2 and found[0]["machine_read"] is True
    assert found[0]["title"] == "BPRD Circular Letter No. 15 of 2026"


def test_no_quotation_when_nothing_in_the_document_says_it(db_factory):
    db = db_factory()
    _seed(db)
    found = answer_sources(db, "Exporters must repatriate proceeds within ninety days. [[circular:c-1|X]]")
    assert found[0]["quote"] is None


def test_the_subject_line_is_not_a_quotation():
    title = "Minimum rate of return on saving deposits"
    claim = f"The {title.lower()}."
    assert find_quote(f"{title}\n\nPlease acknowledge receipt of this.", [claim], title) is None
    assert find_quote(LETTER, [claim], title)["quote"].startswith("The minimum profit rate shall")


def test_a_cut_never_falls_beside_a_number():
    filler = "whereas the undertakings aforementioned remain wholly undisturbed thereby "
    text = f"{filler * 3}the exposure limit of unrated borrowers is raised to PKR 10 billion {filler * 4}."
    quote = find_quote(text, ["The exposure limit of unrated borrowers is raised to PKR 10 billion."])["quote"]
    assert quote.startswith("…") and quote.endswith("…")
    assert "PKR 10 billion" in quote and len(quote) < QUOTE_CHARS + 40
    for size in range(1, 12):
        cut = find_quote(f"{'padding ' * size}{text}", ["unrated borrowers exposure limit raised"])["quote"]
        assert not cut.rstrip("…").split()[-1].rstrip(".,").isdigit()


def test_sources_are_only_for_the_owner_of_the_conversation(client):
    http, db_factory = client
    db = db_factory()
    _seed(db)
    db.add(ChatSession(id="s-1", user_id=TEST_ADMIN_ID, title="T"))
    db.add(ChatMessage(id="m-1", session_id="s-1", role="assistant", content=f"{CLAIM} [[circular:c-1|X]]"))
    db.commit()
    url = "/api/chat/sessions/s-1/messages/m-1/sources"
    assert [item["id"] for item in http.get(url).json()] == ["c-1"]
    assert http.get("/api/chat/sessions/s-1/messages/none/sources").status_code == 404
    sign_in(http, db_factory, user_id="other", email="other@example.com")
    assert http.get(url).status_code == 404
