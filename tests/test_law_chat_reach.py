"""Whether a chat question can reach the laws corpus at all.

The motivating failure, from the 2026-08-23 benchmark round: two questions answerable
only from an Act of Parliament, and neither answer came from one. The catalogue recorded
this as retrieval never routing to the laws corpus. The traces say otherwise — the SBP
Act came back as the *top* result of a laws sweep in both runs of P15. What was missing
was everything after retrieval:

* no discovery tool asked for laws, so reaching one depended on the model choosing an
  inventory sweep described as being for "list all" questions;
* `get_circular_details("State Bank of Pakistan Act, 1956")` answered with BPRD Circular
  No. 27 of 1999 — a cash-reserve circular whose title merely mentions the Act — and
  presented it as the requested document;
* the one passage a law hit did carry was 240 characters, which is s.9D(6) alone. The
  composition of the committee is s.9D(1), one chunk earlier, across a page boundary.

These pin the three properties that fix it.
"""

import json
from datetime import datetime

import pytest

from sbpeye.ai import AIClient, AIConfig
from sbpeye.chat_retrieval import LAW_NEIGHBOUR_CHUNKS, ScopedLawRetriever
from sbpeye.models import RegDocument, RegDocumentVersion
from sbpeye.scraper.laws import vectorize_law_document
from sbpeye.search import backfill_fts, index_law_fts, search_engine

from conftest import make_circular


# The real text, abridged, with the real chunk split: SBP's PDF puts s.9D(1) on page 19
# and s.9D(6) on page 20, so retrieval that matches "quorum" lands one chunk past the
# membership list it is asked about.
MPC_COMPOSITION = (
    "9D. Establishment of Monetary Policy Committee. (1) The Monetary Policy Committee "
    "shall consist of the Governor as Chairperson, one Deputy Governor, three members of "
    "the Board to be nominated by the Board, and three external members."
)
MPC_QUORUM = (
    "(6) The quorum for the Monetary Policy Committee meeting shall be four members "
    "including at least one of whom shall be the Governor as Chairperson, or in his "
    "absence, the relevant Deputy Governor as nominated by the Governor."
)
SBP_ACT_TEXT = f"{MPC_COMPOSITION}\n\n{MPC_QUORUM}"


def add_law(db, document_id="sbp-act", title="State Bank of Pakistan Act, 1956",
            text_body=SBP_ACT_TEXT, doc_type="law"):
    document = RegDocument(
        id=document_id,
        title=title,
        normalized_title=title.casefold(),
        doc_type=doc_type,
        first_seen_at=datetime(2026, 8, 1),
        last_seen_at=datetime(2026, 8, 1),
    )
    db.add(document)
    db.add(RegDocumentVersion(
        id=f"{document_id}-v1",
        document_id=document_id,
        content_hash=f"hash-{document_id}",
        file_type="pdf",
        content_text=text_body,
        is_current=1,
        first_seen_at=datetime(2026, 8, 1),
        last_seen_at=datetime(2026, 8, 1),
    ))
    db.commit()
    index_law_fts(db, document)
    return document


class StubCollection:
    """The chunks of one law, addressable the way Chroma addresses them."""

    def __init__(self, chunks: list[tuple[int, str, str, int]], document_id: str):
        self.document_id = document_id
        self.chunks = chunks

    def get(self, where=None, include=None):
        return {
            "documents": [text for _, text, _, _ in self.chunks],
            "metadatas": [
                {"chunk_index": index, "ref": ref, "page_start": page,
                 "document_id": self.document_id}
                for index, _, ref, page in self.chunks
            ],
        }

    def query(self, **kwargs):
        # Ranked so the quorum chunk wins, reproducing the real failure: the retriever
        # matches the sub-section the question names and not the one it depends on.
        ordered = sorted(self.chunks, key=lambda item: 0 if "quorum" in item[1] else 1)
        return {
            "ids": [[f"chunk-{index}" for index, _, _, _ in ordered]],
            "documents": [[text for _, text, _, _ in ordered]],
            "distances": [[0.1 * rank for rank in range(len(ordered))]],
            "metadatas": [[
                {"chunk_index": index, "ref": ref, "page_start": page,
                 "doc_type": "law", "kind": "law",
                 "document_id": self.document_id,
                 "version_id": f"{self.document_id}-v1"}
                for index, _, ref, page in ordered
            ]],
        }


@pytest.fixture
def act_chunks():
    return [
        (41, MPC_COMPOSITION, "Page 19", 19),
        (42, MPC_QUORUM, "Page 20", 20),
    ]


@pytest.fixture
def db(db_factory):
    session = db_factory()
    try:
        yield session
    finally:
        session.close()


class EmptyCollection:
    def query(self, **kwargs):
        return {"ids": [[]], "metadatas": [[]]}


@pytest.fixture
def no_vectors(monkeypatch):
    monkeypatch.setattr("sbpeye.search.collection", EmptyCollection())
    monkeypatch.setattr(
        "sbpeye.search.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )


# --------------------------------------------------------------- discovery reaches laws

def test_discovery_returns_laws_alongside_circulars(db, no_vectors):
    add_law(db)
    db.add(make_circular(
        id="c-1", title="Cash reserve requirement",
        content_text="Scheduled banks shall maintain a cash reserve with the State Bank.",
    ))
    db.commit()
    backfill_fts(db)

    arms = search_engine.dual_arm_search("Monetary Policy Committee quorum", db)

    assert [r["law"].id for r in arms["law_results"]] == ["sbp-act"]


def test_a_law_only_question_is_not_lost_to_the_circular_short_circuit(db, no_vectors):
    """The case that used to return nothing.

    A statutory question typically matches no circular at all, and `dual_arm_search`
    returned its empty dict the moment the circular candidate set came back empty —
    discarding a law arm that had matched.
    """
    add_law(db)
    backfill_fts(db)

    arms = search_engine.dual_arm_search("Monetary Policy Committee quorum", db)

    assert arms["lexical_results"] == []
    assert [r["law"].id for r in arms["law_results"]] == ["sbp-act"]


def test_circular_only_filters_drop_the_law_arm(db, no_vectors):
    """A law never faced the department filter, so it must not sit beside ones that did."""
    add_law(db)
    backfill_fts(db)

    arms = search_engine.dual_arm_search(
        "Monetary Policy Committee quorum", db, department="BPRD", include_laws=False
    )

    assert arms["law_results"] == []


def test_law_results_carry_whole_passages(db, monkeypatch, act_chunks):
    """A window across a provision boundary quotes half a rule, so laws get chunks whole."""
    add_law(db)
    backfill_fts(db)
    stub = StubCollection(act_chunks, "sbp-act")
    monkeypatch.setattr("sbpeye.search.collection", stub)
    monkeypatch.setattr(
        "sbpeye.search.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    arms = search_engine.dual_arm_search("Monetary Policy Committee quorum", db)

    passages = arms["law_results"][0]["passages"]
    assert passages, "a law hit with vector evidence must carry its chunks whole"
    assert any(item["text"] == MPC_QUORUM for item in passages)


# ------------------------------------------------------------------ drill-in reads laws

def test_neighbour_expansion_returns_the_provision_whole(db, monkeypatch, act_chunks):
    """The P15 failure, directly.

    Retrieval matches the quorum chunk. The question also asks who sits on the committee,
    which is the chunk before it, across a page boundary. Without expansion the answer is
    "the retrieved passage does not provide a full list of the committee's membership" —
    which is what the system actually said.
    """
    document = add_law(db)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "sbp-act")
    )
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    passages = ScopedLawRetriever(db, document).search(
        "quorum for the Monetary Policy Committee", limit=1, token_budget=4000
    )

    texts = [item["passage"] for item in passages]
    assert MPC_QUORUM in texts, "the matched chunk"
    assert MPC_COMPOSITION in texts, "and the chunk it depends on, one index away"
    assert LAW_NEIGHBOUR_CHUNKS >= 1


def test_expanded_passages_come_back_in_document_order(db, monkeypatch, act_chunks):
    """Consecutive sub-sections read as the provision only in the order they were written."""
    document = add_law(db)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "sbp-act")
    )
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    passages = ScopedLawRetriever(db, document).search(
        "quorum", limit=1, token_budget=4000
    )

    assert [item["chunk_index"] for item in passages] == [41, 42]


def test_a_provision_can_be_fetched_by_its_number(db, monkeypatch, act_chunks):
    """Semantic search cannot find "section 9D" by meaning — the phrase carries none."""
    document = add_law(db)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "sbp-act")
    )

    passages = ScopedLawRetriever(db, document).section("9D", token_budget=4000)

    assert any(item["passage"] == MPC_COMPOSITION for item in passages)


def test_a_section_lookup_prefers_the_provision_over_the_contents_page(db, monkeypatch):
    """Found live against the real Act, not reasoned about.

    A table of contents is heading-shaped by construction — "9D. Establishment of
    Monetary Policy Committee 14" matches any pattern the provision itself matches, and
    it sits 39 chunks earlier, so under a budget it arrived instead of the provision.
    Density separates them: the contents chunk holds 20 headings, the provision holds 4.
    """
    document = add_law(db)
    contents = (
        "CONTENTS 9. Board of Directors 12 9C. Prohibition on Government Borrowing. 13 "
        "9D. Establishment of Monetary Policy Committee 14 9E. Powers and Functions of "
        "Monetary Policy Committee 15 10. Deputy Governors 16 11. Meetings 17"
    )
    # Footnote markers are glued onto the text that follows them by PDF extraction, so
    # the real heading extracts as "419D." — footnote 41, then the section number.
    provision = f"41{MPC_COMPOSITION}"
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", StubCollection(
        [(2, contents, "Page 3", 3), (41, provision, "Page 19", 19)], "sbp-act"
    ))

    passages = ScopedLawRetriever(db, document).section("9D", token_budget=4000)

    assert passages[0]["chunk_index"] == 41, "the provision, not the contents listing"


def test_a_section_lookup_ignores_a_cross_reference_when_the_provision_exists(
    db, monkeypatch
):
    """"…established under section 9D" is a mention, and mentions outnumber declarations."""
    document = add_law(db)
    definitions = (
        '(p) "Monetary Policy Committee" means the Monetary Policy Committee '
        "established under section 9D."
    )
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", StubCollection(
        [(16, definitions, "Page 9", 9), (41, f"41{MPC_COMPOSITION}", "Page 19", 19)],
        "sbp-act",
    ))

    passages = ScopedLawRetriever(db, document).section("9D", token_budget=4000)

    assert 41 in [item["chunk_index"] for item in passages]


# ------------------------------------------------------------------- resolution honesty

def _client():
    from sbpeye.ai import AIClient, AIConfig

    return AIClient(AIConfig(provider="openai", api_key="test", model="test"))


def test_asking_for_an_act_never_returns_a_circular(db, no_vectors):
    """RC-2, for the law path.

    `get_circular_details` resolves an unfound reference through a top-1 search with no
    threshold, so asking it for the SBP Act returned a 1999 circular about cash reserves.
    A tool that reads laws must not have that failure mode: the corpus either holds the
    instrument or it does not.
    """
    db.add(make_circular(
        id="c-27-1999",
        title="Maintenance of Statutory Cash Reserve under Section 35 (1) of State Bank "
              "of Pakistan Act, 1956",
        reference="BPRD Circular No. 27 of 1999",
        content_text="Every scheduled bank shall maintain an average weekly balance.",
    ))
    db.commit()
    backfill_fts(db)

    payload = json.loads(_client()._law_details_tool(
        {"law_title": "State Bank of Pakistan Act, 1956", "query": "quorum"}, db
    ))

    assert "error" in payload
    assert "citation" not in payload


def test_the_resolved_document_is_named_back(db, no_vectors, monkeypatch, act_chunks):
    """A near-match is reported as one, rather than passed off as what was asked for."""
    add_law(db)
    backfill_fts(db)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "sbp-act")
    )
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    payload = json.loads(_client()._law_details_tool(
        {"law_title": "State Bank of Pakistan Act", "query": "quorum"}, db
    ))

    assert payload["requested"] == "State Bank of Pakistan Act"
    assert payload["resolved_title"] == "State Bank of Pakistan Act, 1956"
    assert payload["citation"] == "[[law:sbp-act|State Bank of Pakistan Act, 1956]]"
    assert payload["full_text_chars"] == len(SBP_ACT_TEXT)


def test_a_law_that_matches_nothing_says_so(db, no_vectors, monkeypatch):
    """Protect the abstention the round got right: disclosed misses, never papered over."""
    document = add_law(db)
    backfill_fts(db)

    class Empty:
        def get(self, **kwargs):
            return {"documents": [], "metadatas": []}

        def query(self, **kwargs):
            return {"ids": [[]], "metadatas": [[]]}

    monkeypatch.setattr("sbpeye.chat_retrieval.collection", Empty())
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    payload = json.loads(_client()._law_details_tool(
        {"law_title": document.title, "query": "reserve requirement"}, db
    ))

    assert payload["passages"] == []
    assert "note" in payload


# -------------------------------------------------------- an instrument the corpus lacks

AML_REGS = (
    "Anti-Money Laundering, Combating the Financing of Terrorism & Countering "
    "Proliferation Financing (AML/CFT/CPF) Regulations"
)


def _search_returns(monkeypatch, document):
    monkeypatch.setattr(
        "sbpeye.search.search_engine.search",
        lambda *args, **kwargs: ([{"law": document}], 1),
    )


def test_a_missing_act_is_named_as_missing(db, no_vectors, monkeypatch, act_chunks):
    """2026-09-26, P01/P02: three requests for the AML Act, 2010, which the corpus does not
    hold. Each resolved to the Regulations; `resolved_title` said so and the model asked
    again. The payload now says it in words, first."""
    regs = add_law(db, document_id="aml-regs", title=AML_REGS, doc_type="regulation")
    _search_returns(monkeypatch, regs)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "aml-regs")
    )
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    payload = json.loads(_client()._law_details_tool(
        {"law_title": "Anti-Money Laundering Act, 2010", "query": "enhanced due diligence"}, db
    ))

    assert next(iter(payload)) == "resolution_note"
    assert "does not hold a document titled 'Anti-Money Laundering Act, 2010'" in (
        payload["resolution_note"]
    )
    assert payload["resolved_title"] == AML_REGS


@pytest.mark.parametrize("requested, held", [
    # P14: "Transfer" for "Transfers" — the same Act, reached by the search arm.
    ("Payment Systems and Electronic Fund Transfer Act, 2007",
     "Payment Systems and Electronic Fund Transfers Act, 2007"),
    ("Foreign Exchange Regulation Act 1947", "FOREIGN EXCHANGE REGULATION ACT, 1947 (VII OF 1947)"),
    ("Banking Companies Ordinance, 1962", "Banking Companies Ordinance 1962 (being updated)"),
])
def test_a_spelling_variant_is_not_called_a_different_instrument(requested, held):
    from sbpeye.ai import AIClient

    assert AIClient._law_resolution_note(requested, RegDocument(title=held)) is None


@pytest.mark.parametrize("requested, held", [
    ("Anti-Money Laundering Act, 2010", AML_REGS),
    ("Companies Act, 2017", "Banks Nationalization Act 1974 (as modified up to June 1997)"),
    # Same words, different year: a different enactment.
    ("Foreign Exchange Regulation Act, 1972", "Foreign Exchange Regulation Act, 1947"),
])
def test_a_different_instrument_is_called_one(requested, held):
    from sbpeye.ai import AIClient

    assert AIClient._law_resolution_note(requested, RegDocument(title=held))


def test_a_title_match_carries_no_note(db, no_vectors, monkeypatch, act_chunks):
    add_law(db)
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.collection", StubCollection(act_chunks, "sbp-act")
    )
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]]
    )

    payload = json.loads(_client()._law_details_tool(
        {"law_title": "State Bank of Pakistan Act", "query": "quorum"}, db
    ))

    assert "resolution_note" not in payload


# ------------------------------------------------------ which document a title names

def _listed(db, document_id, title, *, normalized=None, parent_id=None, part_label=None):
    document = RegDocument(
        id=document_id, title=title, normalized_title=normalized or title.casefold(),
        doc_type="regulation", parent_id=parent_id, part_label=part_label,
        first_seen_at=datetime(2026, 8, 1), last_seen_at=datetime(2026, 8, 1),
    )
    db.add(document)
    db.commit()
    return document


def _resolved(db, title):
    from sbpeye.ai import AIClient

    document, by_title = AIClient._resolve_law(db, title)
    assert by_title, f"{title!r} fell through to search"
    return document.id


def test_the_regulations_win_over_their_companion_documents(db):
    """The substring cascade resolved "AML/CFT/CPF Regulations" to the sanctions
    guidelines: the Regulations' own title brackets "(AML/CFT/CPF)", and the companion's
    title begins with the phrase. A model asking for the Regulations read the guidelines
    as them, and a title match carried no note to say otherwise."""
    _listed(db, "tfs", "AML/CFT/CPF Regulations - Guidelines on Targeted Financial "
                       "Sanctions (TFS) under UNSC Resolutions")
    _listed(db, "faqs", "AML/CFT/CPF Regulations - Frequently Asked Questions (FAQs) on "
                        "Targeted Financial Sanctions (TFS) Obligations")
    _listed(db, "regs", AML_REGS)

    assert _resolved(db, "AML/CFT/CPF Regulations") == "regs"
    assert _resolved(db, "AML CFT CPF Regulations") == "regs"
    # Named for what they are, the companions are still reachable.
    assert _resolved(db, "Guidelines on Targeted Financial Sanctions") == "tfs"
    assert _resolved(db, "AML/CFT/CPF Regulations - Frequently Asked Questions") == "faqs"


def test_a_version_suffix_does_not_lose_to_a_companion(db):
    _listed(db, "faq", "FAQs - Prudential Regulations for SME Financing")
    _listed(db, "sme", "Prudential Regulations for SME Financing (Updated till July 16, 2026)",
            normalized="prudential regulations for sme financing")

    assert _resolved(db, "Prudential Regulations for SME Financing") == "sme"


def test_the_act_named_beats_the_regulation_that_mentions_it(db):
    _listed(db, "lolr", "Regulations for Lender of Last Resort (LOLR) Facility under "
                        "Section 17G of the State Bank of Pakistan Act, 1956")
    _listed(db, "act", "State Bank of Pakistan Act, 1956")

    assert _resolved(db, "State Bank of Pakistan Act") == "act"


def test_a_chapter_is_reached_by_the_name_a_reader_gives_it(db):
    """FE Manual chapters are titled by subject alone ("EXPORTS"), "Chapter 12" in
    `part_label` — so "Foreign Exchange Manual Chapter 12" was in no title at all."""
    _listed(db, "fem", "Foreign Exchange Manual")
    _listed(db, "ch12", "EXPORTS", parent_id="fem", part_label="Chapter 12")
    _listed(db, "ch13", "IMPORTS", parent_id="fem", part_label="Chapter 13")

    assert _resolved(db, "Foreign Exchange Manual") == "fem"
    assert _resolved(db, "Foreign Exchange Manual Chapter 12") == "ch12"
    assert _resolved(db, "Foreign Exchange Manual - Imports") == "ch13"


# ------------------------------------------------------- a law the store does not hold

PAGED_ACT = f"[[SBPEYE_PAGE:19]]\n{MPC_COMPOSITION}\n[[SBPEYE_PAGE:20]]\n{MPC_QUORUM}"


class UnindexedCollection:
    """A store that answers, and holds none of this law: restored without its directory."""

    def get(self, where=None, include=None):
        return {"ids": [], "documents": [], "metadatas": []}

    def query(self, **kwargs):
        return {"ids": [[]], "metadatas": [[]]}


class BrokenCollection:
    def get(self, **kwargs):
        raise RuntimeError("no such collection")

    query = get


def _open_law(db, **arguments):
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    title = "State Bank of Pakistan Act, 1956"
    return json.loads(client._execute_tool(
        "open_document", {"document": title, **arguments}, db, None, "q"))


@pytest.mark.parametrize("store", [UnindexedCollection, BrokenCollection])
@pytest.mark.parametrize("arguments", [{"query": "committee quorum"}, {"section": "9D"}])
def test_a_law_missing_from_the_index_is_read_from_its_stored_text(
    db, monkeypatch, store, arguments
):
    """A missing index used to be reported as "Nothing in this document matched"."""
    add_law(db, text_body=PAGED_ACT)
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", store())
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]])

    payload = _open_law(db, **arguments)

    text = " ".join(item["passage"] for item in payload["passages"])
    assert "consist of the Governor" in text and "shall be four members" in text
    assert [item["page"] for item in payload["passages"]] == [19, 20]
    assert "note" not in payload


def test_the_fallback_numbers_chunks_as_the_index_will(db, monkeypatch):
    """The passage ledger is keyed on these ids, so they have to survive indexing."""
    body = " ".join(f"Clause {n} the bank shall maintain adequate records." for n in range(200))
    document = add_law(db, text_body=body)
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", UnindexedCollection())
    written = {}

    class Recorder(UnindexedCollection):
        def add(self, *, documents, ids, **kwargs):
            written.update(zip(ids, documents))

        def delete(self, **kwargs):
            pass

    monkeypatch.setattr("sbpeye.scraper.circulars.collection", Recorder())
    monkeypatch.setattr(
        "sbpeye.scraper.circulars.embedding_backend.embed_documents",
        lambda chunks: [[0.0] for _ in chunks])
    vectorize_law_document(db, document)

    retriever = ScopedLawRetriever(db, document)
    read = {
        retriever.chunk_ids([{"chunk_index": chunk.chunk_index}])[0]: chunk.text
        for chunk in retriever._chunks
    }
    assert len(read) > 1 and read == written


def test_no_match_and_no_text_are_different_answers(db, monkeypatch):
    add_law(db, text_body=PAGED_ACT)
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", UnindexedCollection())
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]])
    assert "matched" in _open_law(db, query="zebra")["note"]

    version = db.query(RegDocumentVersion).one()
    version.content_text = "[[SBPEYE_PAGE:1]]\n[[SBPEYE_PAGE:2]]\n"
    db.commit()
    note = _open_law(db, query="committee quorum")["note"]
    assert "could not be read" in note and "matched" not in note


# --------------------------------------------------------------------- a law by its page


@pytest.fixture
def paged_act(db, monkeypatch):
    monkeypatch.setattr("sbpeye.chat_retrieval.collection", UnindexedCollection())
    monkeypatch.setattr(
        "sbpeye.chat_retrieval.embedding_backend.embed_queries", lambda queries: [[0.0]])
    return add_law(db, text_body=PAGED_ACT)


def test_a_law_opens_at_the_page_named(db, paged_act):
    """The follow-up note gives a law's pages, so the reader has to accept one."""
    payload = _open_law(db, page=20)
    assert [item["page"] for item in payload["passages"]] == [20]
    assert "shall be four members" in payload["passages"][0]["passage"]
    assert payload["pages"] == {"first": 19, "last": 20, "count": 2}
    assert "note" not in payload


def test_a_page_the_law_does_not_have_is_said_not_swapped(db, paged_act):
    payload = _open_law(db, page=99)
    assert payload["passages"] == []
    assert "No page 99 in this document (pages with text: 19-20)" in payload["note"]
    assert "must be a number" in _open_law(db, page="last")["error"]


def test_a_page_already_sent_is_named_not_repeated(db, paged_act):
    client = AIClient(AIConfig(provider="openai", api_key="test", model="test"))
    call = {"document": "State Bank of Pakistan Act, 1956", "page": 20}
    client._execute_tool("open_document", call, db, None, "q")
    again = json.loads(client._execute_tool("open_document", call, db, None, "q"))
    assert again["passages"] == [] and "provided_earlier" in again
    assert "No page" not in again.get("note", "")


def test_a_missing_section_says_the_passages_came_from_the_query(db, paged_act):
    payload = _open_law(db, section="77Z", query="committee quorum")
    assert payload["passages"]
    assert "77Z was located" in payload["note"]
