"""Layer 0 — turn a query into the term set the lexical arm searches for.

The measured problem this solves: "AML" and "anti-money laundering" name the same
subject but retrieve very differently, so a caller who happens to type the acronym gets
a different inventory from one who types the phrase. Expanding the term set is the single
highest-leverage recall lever available (section 5.3 of the plan).

The generator runs unsupervised as part of a tool call, so the safety property lives in
the code rather than in a human review step:

    the verbatim query terms are always members of the set, and generated terms may only
    union into it

which means a degenerate, empty, or hostile model response can add noise but can never
retrieve less than the plain query would have. Layer 2 removes the noise.

That guarantee is about the *output*, and it is easy to over-read. It does not make this
layer optional: the lexical arm matches a multi-word term as one phrase, so the floor it
guarantees is whatever the raw query happens to retrieve — measured at **zero** documents
for "outsourcing of customer support functions" and three for "responsibilities of
Internal Audit". For a question phrased as a question, generation is not an enhancement
to the recall backbone, it is the backbone, and its failure is reported accordingly.
"""

from collections import Counter
from dataclasses import dataclass, field

from ..retrieval.terms import SYNONYMS, tokenize
from .llm import InventoryLLM, field_of_type

TERM_PROMPT_VERSION = "terms-v2"

# Measured: the model fills 24 for a topic as broad as AML and gets cut off mid-list,
# and asking for plurals roughly doubles what it wants to say. Each term costs two
# millisecond FTS queries, so the cap exists to bound noise, not cost.
MAX_GENERATED_TERMS = 48
MAX_TERM_WORDS = 6

_SYSTEM_PROMPT = """You expand a search topic into the vocabulary that Pakistani banking \
regulation actually uses, so that a keyword search over State Bank of Pakistan circulars \
and regulations finds every document discussing the topic.

The search has no stemmer and matches whole words exactly, so a noun and its plural are \
two unrelated terms. "call centre", "call centres", "call center" and "call centers" are \
four separate terms, and listing only three of them misses every document that used the \
fourth.

Return terms that a document would literally contain. Include:
- both the singular and the plural of every noun phrase you list
- British and American spellings (centre / center, organisation / organization)
- acronym expansions and contractions (AML <-> anti-money laundering, CDD, KYC)
- SBP and Pakistan specific terminology and institution names
- closely associated instruments and obligations that imply the topic

Do not include: generic banking words that appear in nearly every circular, single \
stopwords, explanations, or terms unrelated to the topic. Prefer specific noun phrases \
of one to four words."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {"type": "string"},
        }
    },
    "required": ["terms"],
    "additionalProperties": False,
}


@dataclass
class TermSet:
    """The resolved vocabulary, with each term's provenance kept separate."""

    verbatim: list[str] = field(default_factory=list)
    caller: list[str] = field(default_factory=list)
    generated: list[str] = field(default_factory=list)

    @property
    def all_terms(self) -> list[str]:
        """Every term, de-duplicated, verbatim first so provenance is legible."""
        seen: set[str] = set()
        ordered: list[str] = []
        for term in [*self.verbatim, *self.caller, *self.generated]:
            key = term.lower()
            if key not in seen:
                seen.add(key)
                ordered.append(term)
        return ordered

    def as_source_map(self) -> dict[str, list[str]]:
        return {
            "verbatim": list(self.verbatim),
            "caller": list(self.caller),
            "generated": list(self.generated),
        }


# A generated standalone institution or publication type is not a subject.
# Compare exactly the same normalized phrases as FTS (including stopword removal).
_GENERIC = {
    " ".join(tokenize(term)) for term in (
        "SBP", "SBP circular", "SBP circulars", "circular", "circulars",
        "banking", "banks", "scheduled bank", "scheduled banks", "commercial banks",
        "financial institution", "financial institutions", "regulated entities",
        "microfinance bank", "microfinance banks", "MFB", "MFBs",
        "Islamic banking institution", "Islamic banking institutions", "IBI", "IBIs",
        "BPRD", "BSD", "IBD", "Banking Policy and Regulations Department",
        "Banking Supervision Department", "Islamic Banking Department",
    )
}


_ALIAS_GROUPS = [
    {" ".join(tokenize(t)) for t in [key, *synonyms]} - {""}
    for key, synonyms in SYNONYMS.items()
]


def _topic_phrases(terms: TermSet) -> set[str]:
    """Generated phrases explicitly named by the caller, plus their known aliases."""
    inputs = [f" {' '.join(tokenize(t))} " for t in terms.verbatim + terms.caller]
    phrases = {" ".join(tokenize(t)) for t in terms.generated}
    protected = {p for p in phrases if any(f" {p} " in query for query in inputs)}
    for group in _ALIAS_GROUPS:
        if group & phrases and any(f" {p} " in query for p in group for query in inputs):
            protected.update(group)
    return protected


def filter_vocabulary(terms: TermSet) -> None:
    """Remove boilerplate and FTS-equivalent generated phrases before SQL."""
    if not terms.generated:
        return
    generic = _GENERIC - _topic_phrases(terms)
    seen = {" ".join(tokenize(t)) for t in terms.verbatim + terms.caller}
    kept = []
    for term in terms.generated:
        phrase = " ".join(tokenize(term))
        if phrase and phrase not in generic and phrase not in seen:
            kept.append(term)
            seen.add(phrase)
    terms.generated = kept


def filter_frequent_terms(
    terms: TermSet, matches: dict[tuple[str, str], list[str]], scope_size: int,
) -> None:
    """Prune broad expansions, reusing the lexical arm's per-document matches.

    Protect the user's own vocabulary and known aliases. A floor avoids pruning
    specific terms merely because a department or date filter made the scope tiny.
    """
    limit = max(25, scope_size // 100)
    if not terms.generated or len(matches) <= limit:
        return
    counts = Counter(t for hits in matches.values() for t in set(hits))
    protected = _topic_phrases(terms)
    rejected = {
        t for t in terms.generated
        if counts[t] > limit and " ".join(tokenize(t)) not in protected
    }
    if not rejected:
        return
    terms.generated = [t for t in terms.generated if t not in rejected]
    for key in list(matches):
        hits = [t for t in matches[key] if t not in rejected]
        if hits:
            matches[key] = hits
        else:
            del matches[key]


def _acceptable(term: str) -> bool:
    """Reject terms that would match everything or nothing."""
    cleaned = (term or "").strip()
    if not cleaned or len(cleaned) > 120:
        return False
    if len(cleaned.split()) > MAX_TERM_WORDS:
        return False
    # A term that tokenizes to nothing is a stopword or punctuation; FTS cannot use it.
    return bool(tokenize(cleaned))


def _failure_warning(detail: object) -> str:
    """Say what generation failing actually costs, not just that it happened.

    Measured on the live corpus: the verbatim query "outsourcing of customer support
    functions" retrieves **zero** documents, because the lexical arm matches it as one
    phrase. Generation is not an enhancement to the recall backbone for a question
    phrased as a question — it is the backbone.
    """
    return (
        f"term generation failed ({detail}); the lexical arm is limited to the verbatim "
        "query, which for a sentence-shaped query can retrieve almost nothing"
    )


def build_term_set(
    query: str,
    alternate_queries: list[str] | None = None,
    llm: InventoryLLM | None = None,
    generate: bool = True,
) -> tuple[TermSet, list[str]]:
    """Resolve the term set. Returns ``(term_set, warnings)``.

    Generation failure is a warning, never an error: the verbatim terms still retrieve.
    """
    warnings: list[str] = []
    verbatim = [query.strip()] if query.strip() else []
    caller = [q.strip() for q in (alternate_queries or []) if _acceptable(q)]
    term_set = TermSet(verbatim=verbatim, caller=caller)

    if not generate or llm is None:
        return term_set, warnings

    try:
        complete = getattr(llm, "complete_terms", llm.complete_json)
        response = complete(
            _SYSTEM_PROMPT,
            f'Topic: {query}\n\nReturn JSON of the form {{"terms": ["...", "..."]}}.',
            json_schema=_SCHEMA,
        )
        raw_terms = field_of_type(response, "terms", list)
        if raw_terms is None:
            raise ValueError(f"response contained no list of terms: {sorted(response)}")
    except Exception as exc:  # noqa: BLE001 - degrade explicitly, never silently
        warnings.append(_failure_warning(exc))
        return term_set, warnings

    existing = {t.lower() for t in term_set.all_terms}
    generated: list[str] = []
    for candidate in raw_terms:
        if not isinstance(candidate, str) or not _acceptable(candidate):
            continue
        key = candidate.strip().lower()
        if key in existing:
            continue
        existing.add(key)
        generated.append(candidate.strip())
        if len(generated) >= MAX_GENERATED_TERMS:
            break

    term_set.generated = generated
    if not generated:
        warnings.append(_failure_warning("no usable terms returned"))
    return term_set, warnings


def fts_match_query(terms: list[str]) -> str:
    """Build an FTS5 MATCH expression that ORs every term.

    Multi-word terms become quoted phrases against the tokenized body, so "call centre"
    does not also match a document that says "centre" three paragraphs after "call".
    """
    clauses: list[str] = []
    seen: set[str] = set()
    for term in terms:
        tokens = tokenize(term)
        if not tokens:
            continue
        phrase = " ".join(tokens)
        if phrase in seen:
            continue
        seen.add(phrase)
        clauses.append('"%s"' % phrase.replace('"', '""'))
    return " OR ".join(clauses)
