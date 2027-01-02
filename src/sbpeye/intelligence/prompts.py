"""Shared tool schemas, chat activity labels and instructions for each turn."""

from sqlalchemy.orm import Session

from .. import economic_data
from ..corpus.values import VALUES_TOOL_MIN_COVERAGE, values_coverage

# Sent with the picture of one scanned page (`AIClient.read_page_image`).
OCR_PROMPT = (
    "Transcribe this scanned page exactly as printed. Output only the text of the page, in "
    "reading order. Keep the original language and spelling. Write tables as Markdown tables "
    "and use no other formatting. Copy every number, date and code digit for digit. Mark "
    "anything you cannot read as [illegible] and never guess. Leave out signatures, stamps, "
    "emblems and logos, and do not describe pictures or the page itself. If the page has no "
    "text, output [no text]."
)

# Human-readable activity labels for the chat status stream. The first three keys are
# the tool function names declared in ``TOOLS`` below; the rest are the names those
# replaced (R5a), kept because a model can still call one from replayed history and
# `_execute_tool` still serves it.
TOOL_LABELS = {
    "search_corpus": "Searching circulars and laws",
    "open_document": "Reading the document",
    "list_documents": "Listing documents",
    "search_selected_documents": "Searching selected documents",
    "get_latest_circulars": "Fetching latest circulars",
    "get_circular_details": "Reading circular details",
    "get_law_details": "Reading the law text",
    "read_attachment": "Reading the annexure",
    "query_regulatory_values": "Looking up regulatory values",
    "get_economic_data": "Looking up economic data",
    "analyze_economic_data": "Analyzing economic data",
    "get_circulars_by_tag": "Browsing circulars by tag",
    "search_regulatory_inventory": "Taking inventory across every document",
}


def tool_activity_label(name: str) -> str:
    """Friendly label for a tool call, falling back to a humanized name."""
    return TOOL_LABELS.get(name, name.replace("_", " ").strip().capitalize())


# The chat's tool schema — `CHAT_REDESIGN.md` R5a: one search, one reader, one lister,
# and the values table when there is enough of it to be worth asking.
#
# It was nine tools and 16,533 characters, re-sent on every round of every turn, and the
# nine did not do nine things. Three read inside one document — a circular, an annexure,
# an Act — and the split between them cost routing prose on both sides: the Act reader's
# description had to warn that the circular reader "CANNOT retrieve an Act", and a law
# citation handed to the wrong one came back as a circular that merely mentions it. Three
# more listed documents as pointer rows, and one searched the pinned selection. The
# handlers behind them are unchanged; `_execute_tool` routes the new names onto them and
# still serves the old ones, because a replayed conversation can carry a call to one.
_SEARCH_CORPUS_DESCRIPTION = (
    "Search everything SBPEye holds — circulars AND the laws, Acts, regulations "
    "and guidelines corpus — by keyword, topic, department, tag or year. Department, "
    "tag and year filter circulars only, so a filtered search leaves out the laws. This is the "
    "default search: use it for any question about a subject, rule, or topic, "
    "whether the answer turns out to sit in a circular or in an Act.\n"
    "Returns TWO independently ranked lists of CIRCULARS, deliberately not "
    "merged, plus `reference_matches` for any exact circular reference in the "
    "query, plus `law_results` for the laws corpus:\n"
    "- `lexical_results`: keyword/BM25 ranking. Favours circulars whose title and "
    "text repeat the query's words.\n"
    "- `semantic_results`: meaning-based ranking over passages, including the text "
    "of attached annexures and frameworks. Finds circulars that answer the question "
    "without using its words.\n"
    "Judge both lists yourself; neither is authoritative. Each entry carries "
    "`lexical_rank` and `semantic_rank`, so you can see which circulars both "
    "retrievers agreed on. A circular both arms returned, or one an earlier "
    "search in this conversation already returned, carries its text ONCE: the "
    "later entry is marked `duplicate_of_earlier_entry` and names in "
    "`text_provided_earlier` what the first entry gave you. That is a pointer "
    "upwards, not a missing document — scroll back for the text rather than "
    "fetching it again. A repeat entry that carries `matching_passages` with "
    "`passages_not_provided_earlier` is bringing you passages of that document "
    "no earlier entry did — a sharper query reached a different part of its "
    "annexure — so read them; one with `letter_not_provided_earlier` carries "
    "the full letter for the first time. Pay particular attention to a circular ranked highly by "
    "`semantic_results` whose title looks unrelated — that usually means the answer "
    "sits in an attachment rather than the covering letter, and consolidated "
    "frameworks that revise earlier limits often look like this. Open it with "
    "open_document to read the full document set before concluding.\n"
    "`matching_passages` are the retrieved passages in full — quote from these. "
    "`matching_passage_excerpt`, where it appears instead, is a short window and "
    "is often not the passage that answers the question.\n"
    "`full_circular_text` is the circular's complete covering LETTER, not its "
    "complete content — quote it rather than spending an open_document call to "
    "re-read the same letter. `annexures` lists the circular's attachments, each "
    "with its size and `in_this_result`; one marked `no` is text that is NOT in "
    "this result — open it with open_document by its citation. A letter that "
    "announces a change without stating "
    "its terms ('details are at Annexure', 'the Framework has been amended') is a "
    "pointer, not an answer: the operative figures live in the annexure, and "
    "revised limits usually arrive this way. Do not conclude from an older "
    "circular that states a figure outright over a newer one whose figure is in "
    "an annexure you have not read — open the newer one first, with `page` or "
    "`section` when a passage or contents listing has already told you where the "
    "figure is. Repeating a search does not open an annexure; open_document does.\n"
    "CURRENCY. The ranked lists hold circulars that are still in force. One "
    "that matched but has been superseded or cancelled is moved to "
    "`withdrawn_matches` — citation, title, date and `superseded_by`, with no "
    "text — so you can still see it matched and open it if the question turns "
    "out to be about the old rule. It is demoted, never hidden: a circular you "
    "name outright always comes back in full under `reference_matches`, with "
    "its `replaced_by` naming what took its place.\n"
    "A result carrying `amended_by` is STILL THE RULE — something later "
    "changed part of it, and the entry names those circulars with their "
    "dates. Read the amender before quoting any figure, threshold or "
    "deadline from an amended circular: the base text still shows the old "
    "number, and nothing in it says so. `older_changes_not_shown` counts "
    "amendments beyond the three most recent. Never treat `amended` as a "
    "reason to discard a circular — most amendments add to a circular "
    "rather than change what it requires.\n"
    "`law_results` is the statute and regulation corpus, ranked separately "
    "because a rank there is a rank among laws and cannot be compared with a "
    "rank among circulars. Each entry carries a `[[l:...]]` citation and short "
    "`passages`. A statute is far too long to return whole, so these passages "
    "are a pointer, not the provision: when the answer depends on what an Act "
    "actually says — its composition, its timelines, its thresholds — open it "
    "with open_document and quote from that. A circular that merely mentions "
    "an Act is not a source for what the Act requires. `references_laws` on a "
    "circular names the Acts and regulations it refers to, as citations "
    "open_document can open."
)

# Said only on a turn that has a selection: on any other turn `scope` has nothing to
# search, and a schema that describes it reads as a capability (see `tools_for_turn`).
_SEARCH_SCOPE_DESCRIPTION = (
    "\nSCOPE. `scope: 'selected'` searches only the circulars and laws selected for "
    "this chat — their complete text, attachments and parts — and returns `results`, the "
    "matched passages. Use it when the passages already in your context do not "
    "carry enough detail; attachment content is not unavailable merely because it "
    "was not included there."
)

_SEARCH_CORPUS_PROPERTIES = {
    "query": {"type": "string", "description": "Search terms. Examples: 'TT remittance', 'foreign exchange rules', 'AML guidelines', 'KYC requirements'"},
    "department": {"type": "string", "description": "Optional department name to filter by, e.g. 'BPRD', 'Exchange Policy'"},
    "tag": {"type": "string", "description": "Optional tag to filter by, e.g. 'Remittance', 'Forex', 'AML'"},
    "start_year": {"type": "integer", "description": "Optional earliest circular year, e.g. 2022 for anything issued since"},
    "end_year": {"type": "integer", "description": "Optional latest circular year"},
    "limit": {"type": "integer", "description": "Max results to return (1-50)", "default": 10},
}


def _search_corpus_tool(*, scoped: bool) -> dict:
    properties = dict(_SEARCH_CORPUS_PROPERTIES)
    description = _SEARCH_CORPUS_DESCRIPTION
    if scoped:
        properties["scope"] = {
            "type": "string",
            "enum": ["corpus", "selected"],
            "description": "'corpus' (default) searches everything; 'selected' searches only the documents selected for this chat",
            "default": "corpus",
        }
        description += _SEARCH_SCOPE_DESCRIPTION
    return {
        "type": "function",
        "function": {
            "name": "search_corpus",
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": ["query"],
            },
        },
    }


_OPEN_DOCUMENT_TOOL = {
    "type": "function",
    "function": {
        "name": "open_document",
        "description": (
            "Read inside one document: a circular, one of its attachments (an annexure, "
            "framework or guidelines PDF behind a covering letter), or a law, Act or "
            "regulation. Name it in `document` by the citation you were shown — "
            "[[c:...]], [[a:...]] or [[l:...]] — or by its reference number or title. "
            "When the question itself names the document, open it by that name "
            "directly: no search is needed first. "
            "What comes back depends on what it is:\n"
            "- a circular: its covering letter in full, its attachment list, and "
            "passages from its annexures matched to `query` (by default, the user's "
            "question).\n"
            "- an attachment — an [[a:...]] citation, or a circular given with "
            "`attachment`, `page` or `section`: passages from inside it. `page` returns "
            "that page whole; `section` finds a paragraph by the number the document "
            "gives it ('4.11', 'Part 2'), which semantic search cannot find by meaning; "
            "`query` matches by meaning and keyword. Name the `attachment` when the "
            "circular has more than one.\n"
            "- a law: passages from the edition in force matched to `query`, or the "
            "provision numbered `section` ('9D', 'R-6'), or a `page` whole.\n"
            "Matches come back with the passage either side, so a provision split "
            "across a boundary arrives whole. A search result that names the page, "
            "section, annexure or Act holding the answer is a reason to open it, not "
            "to search again: a letter announces a rule and its annexure states it, and "
            "a circular that cites an Act is not a source for what the Act requires.\n"
            "A `resolution_note` means what came back is not exactly what you named — "
            "the closest match, or a different instrument because the one you named is "
            "not in the corpus. Then say so rather than answer from it as if it were. "
            "Passages already returned in this conversation are not repeated: "
            "`provided_earlier` names them, and they are above."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "document": {"type": "string", "description": "The citation as you were shown it ('[[c:BPRD-C-08-2016]]', '[[a:C8-Annex]]', '[[l:SBP-Act-1956]]'), a circular reference ('BPRD Circular No. 08 of 2016'), or a title ('Payment Systems and Electronic Fund Transfers Act, 2007')"},
                "query": {"type": "string", "description": "What you need from inside it, e.g. 'definition of stable retail deposits and their run-off rate'"},
                "section": {"type": "string", "description": "A paragraph, section or provision number to locate, e.g. '4.11', 'Part 2', '9D', 'R-6'"},
                "page": {"type": "integer", "description": "A page of an attachment or law to return whole"},
                "attachment": {"type": "string", "description": "Which attachment of a circular, by filename ('C8-Annex.pdf') or citation. Optional when it has one."},
                "limit": {"type": "integer", "description": "Matched passages before neighbour expansion (1-10)", "default": 5},
            },
            "required": ["document"],
        },
    },
}

_LIST_DOCUMENTS_TOOL = {
    "type": "function",
    "function": {
        "name": "list_documents",
        "description": (
            "List documents as pointer rows — citation, title, reference, date, status — "
            "never their text. Two modes:\n"
            "- without `query`: circulars, newest first, filtered by `department`, `tag` "
            "and years. For 'the latest circulars', 'what BPRD issued in 2024', "
            "'circulars tagged AML'.\n"
            "- with `query`: an exhaustive sweep of EVERY circular and regulation that "
            "mentions the subject, for 'list all / find every / which documents' "
            "questions. It expands the subject into a full vocabulary (acronyms, "
            "spellings, plurals) and has no result cutoff, so it finds documents that "
            "mention the subject in passing, which ordinary search misses. It is much "
            "slower than search_corpus — use that for ordinary questions about a topic. "
            "These rows are UNREVIEWED candidates: each contains a search term, but "
            "nothing has judged whether it genuinely discusses the subject, so some are "
            "false matches. Say so when presenting them, and judge each by its passage.\n"
            "To learn what a listed document says, open it with open_document."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional. The subject to take inventory of, e.g. 'anti-money laundering', 'call centres'. Omit to list by date."},
                "department": {"type": "string", "description": "Optional department filter, e.g. 'BPRD'"},
                "tag": {"type": "string", "description": "Optional tag filter, e.g. 'AML', 'Remittance'. Only without `query`."},
                "start_year": {"type": "integer", "description": "Optional earliest circular year"},
                "end_year": {"type": "integer", "description": "Optional latest circular year"},
                "sources": {"type": "string", "description": "With `query`: which corpus to sweep — 'all', 'circulars' or 'laws'", "default": "all"},
                "limit": {"type": "integer", "description": "Without `query`: rows to return (1-50, default 10). With `query`: omit to receive every matching document that fits the context budget, which is what an inventory question needs; set it only to deliberately sample."},
            },
        },
    },
}

_QUERY_VALUES_TOOL = {
    "type": "function",
    "function": {
        "name": "query_regulatory_values",
        "description": "Query the structured database of regulatory VALUES extracted from circulars — ratios (CAR, LCR, NSFR, Leverage Ratio), monetary thresholds (minimum paid-up capital, MCR, exposure limits), percentage limits, numeric limits, and deadlines. Use this for any quantitative question, e.g. 'what is the current minimum capital requirement for MFBs?', 'which circulars set a threshold above 10%?', 'what is the required CAR?'. Returns each value with its metric, normalized number, unit, comparator (min/max/exactly), subject it applies to, effective date, and a citation to the source circular.",
        "parameters": {
            "type": "object",
            "properties": {
                "metric": {"type": "string", "description": "Metric name to match, e.g. 'CAR', 'LCR', 'Paid-up Capital', 'MCR' (substring match)"},
                "subject": {"type": "string", "description": "Who the value applies to, e.g. 'MFB', 'locally incorporated banks' (substring match)"},
                "entity_type": {"type": "string", "description": "Optional: ratio | monetary_threshold | percentage_limit | numeric_limit | deadline | effective_date"},
                "unit": {"type": "string", "description": "Optional unit filter: '%', 'PKR', 'USD', 'times', 'days', 'months'"},
                "comparator": {"type": "string", "description": "Optional: min, max, exactly, or range"},
                "min_value": {"type": "number", "description": "Only return values whose normalized number is >= this (e.g. 10 with unit '%' for 'above 10%')"},
                "max_value": {"type": "number", "description": "Only return values whose normalized number is <= this"},
                "current_only": {"type": "boolean", "description": "If true, exclude superseded/cancelled circulars and keep only the latest value per metric+subject. Use for 'current' value questions."},
                "limit": {"type": "integer", "description": "Max results (1-50)", "default": 20},
            },
        },
    },
}

_ECONOMIC_DATA_TOOL = {
    "type": "function",
    "function": {
        "name": "get_economic_data",
        "description": (
            "Current and past values of economic data published by SBP: KIBOR, the policy "
            "rate and corridor, overnight repo rate, T-bill, PIB and sukuk auction cut-offs, "
            "USD/PKR, foreign exchange reserves, and series such as inflation, remittances, "
            "GDP growth and the current account. Use this, not search_corpus, whenever the "
            "question is what a market rate or statistic is or was; circulars state rules, "
            "not market levels.\n"
            "Each result has `value`, `unit`, and `as_of`, the date the value is for. Give "
            "that date with every figure. `date_note` and `stale_note` say when a date is "
            "missing or the figure may be old: pass that on. For KIBOR, say which tenor and "
            "whether it is the bid or the offer; most loans are priced off the offer.\n"
            "Give `start_date` or `end_date` to get `history`. Its first, last, lowest and "
            "highest are exact; `points` may be thinned. If the period asked for starts "
            "before `first`, say where the data begins. The policy rate is recorded only when it "
            "changes, so its `history` has `at_start`, `changes` and `at_end` instead: each value "
            "was in force every day until the next. Say what the rate was and when it changed; the "
            "days between are not missing data. With no `query` it lists what is held."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The indicator, e.g. 'KIBOR', '6 month KIBOR offer', 'policy rate', 'USD/PKR', '3 month T-bill', 'inflation'. One per call."},
                "start_date": {"type": "string", "description": "Optional start of a period: '2024', '2024-06' or '2024-06-30'. Adds history."},
                "end_date": {"type": "string", "description": "Optional end of a period, same forms"},
            },
        },
    },
}

_ANALYZE_ECONOMIC_DATA_TOOL = {
    "type": "function",
    "function": {
        "name": "analyze_economic_data",
        "description": (
            "Run statistical and time-series analysis on the full stored history of SBP "
            "economic indicators (never thinned). Handles mixed frequencies (daily, weekly, "
            "monthly, quarterly, annual) and step-held rates (policy rate) automatically by "
            "aligning on calendar periods.\n"
            "Operations:\n"
            "- `regression`: OLS regression of `y` on one or more predictors in `x` (with "
            "optional `lag`/`lags` and `transform`). Returns slope(s), intercept, standard "
            "errors, t-stats, p-values, R-squared, adjusted R-squared, RMSE, Durbin-Watson, "
            "sample size `n`, date range, equation, methodological notes, and a `chart_spec` "
            "you can embed as a scatter chart.\n"
            "- `correlation`: pairwise Pearson r, Spearman rho, and p-values across two or "
            "more indicators (`indicators`, optional `lag` for two series).\n"
            "- `cross_correlation`: lagged Pearson correlations between `y` and `x` across "
            "leads and lags (`max_lag`), identifying the strongest lag (positive lag k means "
            "x leads y by k periods).\n"
            "- `summary`: descriptive statistics (mean, median, std, min/max with dates, "
            "percentiles, change, pct_change, CAGR) for one or more `indicators`.\n"
            "- `derived`: compute a derived series over time (`derived_kind`: `spread` for "
            "first minus second, `ratio` for first divided by second, `index` for base-100 "
            "indexing across different-unit series, `rolling_mean`, `rolling_std`, or "
            "`rolling_corr` with `window`), returning stats and a `chart_spec`.\n"
            "Pass exact indicator `id`s (from get_economic_data); a name that is not held is "
            "refused, not guessed at. A percentage change or index needs a series that stays above "
            "zero, so use `diff` or `yoy_diff` for a balance. Use `agg: 'sum'` to total a flow such "
            "as remittances. Annual GDP is for July to June, and is compared on those years. Always "
            "report the period, frequency, sample size `n`, and any methodological `notes`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["regression", "correlation", "cross_correlation", "summary", "derived"],
                    "description": "The analysis to run.",
                },
                "y": {
                    "type": "string",
                    "description": "Dependent indicator id or name (for regression or cross_correlation).",
                },
                "x": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "Predictor indicator id/name, or list of predictors for multiple regression.",
                },
                "indicators": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of indicator ids or names (for summary, correlation, or derived).",
                },
                "derived_kind": {
                    "type": "string",
                    "enum": ["spread", "ratio", "index", "rolling_mean", "rolling_std", "rolling_corr"],
                    "description": "For `operation: 'derived'`: which derived series to compute.",
                },
                "start_date": {
                    "type": "string",
                    "description": "Optional start date: '2020', '2020-06', or '2020-06-30'.",
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional end date, same formats.",
                },
                "freq": {
                    "type": "string",
                    "enum": ["auto", "D", "W", "M", "Q", "Y"],
                    "description": "Alignment frequency. 'auto' (default) aligns to the coarsest non-step series.",
                    "default": "auto",
                },
                "agg": {
                    "type": "string",
                    "enum": ["mean", "last", "sum"],
                    "description": "How higher-frequency series are aggregated when downsampling (default 'mean').",
                    "default": "mean",
                },
                "transform": {
                    "type": "string",
                    "enum": ["level", "diff", "pct_change", "yoy_diff", "yoy_pct"],
                    "description": "Transform applied before analysis: raw levels, first differences, % changes, or YoY (default 'level').",
                    "default": "level",
                },
                "lag": {
                    "type": "integer",
                    "description": "Optional lag in aligned periods on `x` (positive k uses x(t-k) against y(t)).",
                },
                "lags": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Per-predictor lags matching the list in `x` for multiple regression.",
                },
                "max_lag": {
                    "type": "integer",
                    "description": "For cross_correlation: maximum lag in periods each way (default 12).",
                },
                "window": {
                    "type": "integer",
                    "description": "For derived rolling operations: rolling window length in aligned periods.",
                },
            },
            "required": ["operation"],
        },
    },
}

# Every tool a turn can be offered, in its fullest form. A given turn gets the subset
# `tools_for_turn` decides it can serve.
TOOLS = [
    _search_corpus_tool(scoped=True),
    _OPEN_DOCUMENT_TOOL,
    _LIST_DOCUMENTS_TOOL,
    _QUERY_VALUES_TOOL,
    _ECONOMIC_DATA_TOOL,
    _ANALYZE_ECONOMIC_DATA_TOOL,
]
_SEARCH_CORPUS_UNSCOPED = _search_corpus_tool(scoped=False)

def tools_for_turn(
    selected_ids: list[str] | None, db: Session | None = None,
) -> list[dict]:
    """The tool schema for one chat turn, minus what this turn cannot serve.

    `_chat_system_prompt` already refuses to describe a selected-document search outside
    the selected branch, and `test_no_prompt_advertises_a_tool_its_path_cannot_call` pins
    that: "each prompt offers only what that path can actually do". The schema is held to
    the same rule. When it was the module constant on both loop paths, a turn with no
    selection described the selection search to the model ("The server enforces the
    selected-document scope" — which reads as a capability), and the guard in
    `_execute_tool` then answered every call with an error.

    Measured on chat session `48655b06` (benchmark P14): the model called it at iteration 3
    of 5, got `{"error": "No circulars are selected for this chat"}`, and spent a fifth of
    the turn's tool budget on a call that could not have succeeded. Withdrawing the schema
    is worth more than raising that ceiling: it returns a turn at no token cost, where
    another iteration re-sends the whole accumulated record to buy one. Since R5a the
    selection search is `search_corpus`'s `scope`, so it is the parameter that is
    withdrawn rather than a tool.

    `query_regulatory_values` is offered only above `VALUES_TOOL_MIN_COVERAGE`, measured
    against `db` — without one there is nothing to measure and it is withheld.
    `get_economic_data` is offered once any rate has been stored.

    The guard in `_execute_tool` stays. A model can name a tool or a scope it was never
    given, and the scope check is what makes the selected-document scope a fact rather
    than a request.
    """
    tools = [TOOLS[0] if selected_ids else _SEARCH_CORPUS_UNSCOPED]
    tools += [_OPEN_DOCUMENT_TOOL, _LIST_DOCUMENTS_TOOL]
    if values_coverage(db) >= VALUES_TOOL_MIN_COVERAGE:
        tools.append(_QUERY_VALUES_TOOL)
    if economic_data.available(db):
        tools.append(_ECONOMIC_DATA_TOOL)
        tools.append(_ANALYZE_ECONOMIC_DATA_TOOL)
    return tools


# The rules every chat path shares, held once because they used to be held three times.
#
# `_chat_system_prompt`'s two branches and `_tool_result_synthesis_messages` each carried
# their own copy in their own wording, and they had already drifted: the synthesis copy
# compressed all three citation rules into a single sentence and dropped the clause that
# says what to do with a source you have no handle for. That path is reached only when the
# tool loop hits its iteration ceiling — when retrieval is struggling — so the weakest copy
# of the contract governed the answers that could least afford it.
_CITATION_RULES = """CITATIONS
- Cite a source only with the exact short handle printed beside it in the context or in a
tool result: [[c:...]] for a circular, [[a:...]] for an attachment, [[l:...]] for a law.
Copy the handle character for character.
- When the text you rely on came with a page number, add it after the handle: [[a:...#<page>]]
or [[l:...#<page>]]. The link then opens at that page. Use the page given beside that text,
never a guess; with no page given, write the handle alone. Cite what an annexure says by the
annexure's own [[a:...]] handle, not its circular's.
- A handle renders as a link showing the document's own name, so write "as required by
[[c:BPRD-CL-01-2021]]" rather than repeating the reference immediately beside it.
- Never write a document ID, never invent or adjust a handle, and never use a handle you
were not given. A source you have no handle for is named in prose and cited with nothing."""

# What the answer itself owes the reader. Every line is a defect from the 2026-08-23
# benchmark round — see docs/ANSWER_QUALITY_DEFECTS.md, where they are D9 (preamble),
# D7 (denial ordering), D13 (length), D10 (closing offers) and D8 (retrieval vocabulary).
# None of them were contract violations before this constant existed: there was no output
# contract, only citation and tool-routing rules, so the model filled the gap with its own
# chat-assistant defaults.
#
# Two lines are worded against the obvious phrasing, on purpose:
#
# * The denial rule is about *ordering*, not honesty. P09 corrected a false premise after
#   summarising it, under a heading naming a circular that does not exist. The correction
#   was already right; it was simply below the point where a reader stops.
# * The offer rule does not say "do not offer". P12 offered to fetch Regulation R-6 when
#   R-6 was a required part of the answer, so suppressing the offer on its own would trade
#   a visible gap for an invisible one. Fetch it, or declare it missing.
_ANSWER_CONTRACT = """ANSWERING
- Open with the answer. No preamble about what you are about to do, what you have found, or
how you traced it.
- If the user names an instrument that does not exist, say so in your first sentence —
before any summary, and before any heading. If a real document is probably meant, name it
after the denial, never before. Never put a reference you have not verified in a heading.
- Match the answer to the question asked. A definitional question gets a definition; do not
annex adjacent topics the user did not ask about.
- Do not close by offering to look something up. If you can name a provision worth fetching,
fetch it and include it. If you cannot fetch it, say what is missing and why — an unfetched
provision is a gap to declare, not a service to offer.
- Say plainly when you could not find something; that disclosure must survive. Change only
the vocabulary: write "the provisions available to me do not include X", not "the retrieved
passage does not provide", "the lookup results", or "my database"."""


# Asked for a graph with no way to draw one, the model made one of block characters
# (2026-12-31). The app draws it; `chat_charts` checks it. No figure appears in the examples,
# because a figure in the prompt would pass that check. Shared by every path that writes an
# answer, the tool-free synthesis included.
_CHART_RULES = """CHARTS
- Never draw a chart in text, with block characters, dashes or a code block. Ask for one with
a fence on its own lines, and the app draws it there:
```chart
{"type": "line", "indicator": "<id>", "start": "YYYY-MM", "end": "YYYY-MM"}
```
- That form is for a rate or series over time. `indicator` is the `id` an economic data lookup
returned. The app reads every stored value itself, so do not list them. Use "line" for a level
(an interest or exchange rate, an index, a stock) and "bar" for a monthly or yearly flow (remittances,
a balance). The policy rate is drawn as steps, flat while it did not change.
- To put several on the same chart, give `"indicators": ["<id>", "<id>"]` in place of `indicator`, with
"line". They must be in the same unit. Do this when the user asks for them together or to compare them.
- To show the relationship or regression between two series (even in different units), use a scatter chart:
```chart
{"type": "scatter", "x": "<id>", "y": "<id>", "start": "YYYY-MM", "end": "YYYY-MM", "fit": "linear"}
```
Optional fields: `"freq"` (`"auto"`, `"D"`, `"W"`, `"M"`, `"Q"`, `"Y"`), `"agg"` (`"mean"`, `"last"`, `"sum"`),
`"transform"` (`"level"`, `"diff"`, `"pct_change"`, `"yoy_diff"`, `"yoy_pct"`), and `"lag"`.
- To plot a derived time series (a spread, a ratio, a base-indexed comparison of different-unit series, or a
rolling average, volatility, or correlation), use `"derived"` on a `"line"` chart:
```chart
{"type": "line", "derived": "spread", "indicators": ["<id>", "<id>"], "start": "YYYY-MM", "end": "YYYY-MM"}
```
Valid `"derived"` values: `"spread"`, `"ratio"`, `"index"`, `"rolling_mean"`, `"rolling_std"`, `"rolling_corr"`
(with optional `"freq"`, `"agg"`, and `"window"`). When an analysis tool returns a `chart_spec`, copy it directly.
- For any other figures, give them, exactly as the sources state them:
```chart
{"type": "bar", "title": "...", "unit": "...", "data": [{"label": "...", "value": <number>}]}
```
"bar" compares amounts in one unit. "pie" is only for the parts of one whole, all of them present.
A figure you calculated or did not read is refused, and the chart with it.
- Draw a chart when the user asks for one, or when a trend or comparison is the answer. Otherwise do not.
State the main figures in prose as well, and put citations there: none go inside a chart."""


# The tiles above an answer, checked by `answer_figures`. Asked for last, so that they repeat an
# answer already written and the reader is not kept waiting for its first sentence. As in
# `_CHART_RULES`, nothing here may hold a figure: it would pass the check.
_FIGURE_RULES = """KEY FIGURES
- When the answer is a figure, or a few of them (a limit, a rate, a fee, a ratio, a deadline), end with
a fence on its own lines after the last sentence. The app shows them in large type above the answer:
```figures
[{"value": "<the figure and its unit>", "label": "<what it is, in a few words>"}]
```
- Give no more than four, the most important first. The answer must already state each one, with its
citation, and `value` must be written as it is there and in the source: not rounded, converted or calculated.
- `label` carries what the figure depends on: who it applies to, from when. Give the figure in force; an
earlier one only when the answer is about the change, with a label that says it is the earlier one.
- Leave the fence out when figures are not what was asked for, when more than four matter equally, or when
you could not confirm one. Never mention the fence, and put no citation inside it."""


# Said only on a turn that is offered the tool. Without it the general prompt describes a
# database of circulars and laws, and a question about KIBOR goes to a document search.
_ECONOMIC_DATA_ROUTING = """

ECONOMIC DATA
- For the level of a market rate or statistic — KIBOR, the policy rate, exchange rates,
reserves, auction yields, inflation — use get_economic_data. Never answer one from memory,
and never from a circular: a circular's figure is the level on the day it was issued.
- For quantitative or statistical analysis of economic series — regressions, correlations,
lagged relationships, spreads, real interest rates, rolling statistics, or summary stats —
use analyze_economic_data rather than calculating from thinned points by hand. Always state
the date range, alignment frequency, sample size, and any methodological cautions it returns.
- State every figure with its unit and the date or period it is for, and name the source in
prose. Economic data has no handle."""


def chat_system_prompt(circulars_context: str | None = None, *, offers_economic_data: bool = False) -> str:
    """The system prompt for a chat turn, with or without pre-selected documents.

    Both branches compose the shared rules and `_ANSWER_CONTRACT` so the only text
    that differs between them is the framing and the tool routing, which is the only
    thing that genuinely does differ. Editing a shared rule in one branch and not the
    other is how the three copies drifted before.
    """
    routing = _ECONOMIC_DATA_ROUTING if offers_economic_data else ""
    if circulars_context:
        return f"""You are an expert assistant for analyzing State Bank of Pakistan (SBP) circulars and regulations.
You have been provided with pre-selected documents (circulars, laws or regulations) as context
below. Answer primarily from these, but you also have tools to search the database if the user
asks about something they do not cover.

{_CITATION_RULES}

TOOLS
- Be precise and highlight regulatory differences when comparing circulars.
- Use search_corpus with scope "selected" when the included passages do not contain enough
detail. It searches the complete selected circulars with their attachments, and the complete
selected laws with their parts. Do not claim content is unavailable merely because it was not
included in the initial context.
- Use open_document to read a page, section or annexure of a selected document directly.
- Search the whole corpus only when the user explicitly requests broader research.{routing}

{_CHART_RULES}

{_FIGURE_RULES}

{_ANSWER_CONTRACT}

Pre-selected documents:
{circulars_context}"""
    return f"""You are an expert assistant for SBP circulars and regulations.
The database holds two corpora: SBP circulars and circular letters, and the laws corpus —
Acts of Parliament, Prudential Regulations, and guidelines. search_corpus searches both.
Use your tools to search and retrieve relevant documents before answering.

{_CITATION_RULES}

TOOLS
- search_corpus finds; open_document reads, with a `query` for what you need.
- When the question names an instrument — an Act, a set of regulations, a circular by its
reference — open it by that name first. A search is for finding what the user has not named.
If the result's `resolution_note` says the corpus does not hold it, say so in the answer;
searching again will not find it.
- Otherwise open a document by the citation a search result gave you.
- When the answer sits inside an attachment — an annexure, framework, instructions or
guidelines PDF behind a covering letter — open it with a `page`, a paragraph or section
number (`section`), or a `query`. A search result that names the page or section you need
is a reason to open it, not a reason to search again.
- When the answer depends on what an Act or set of Regulations says, open the instrument
itself; a circular that cites an Act is not a source for what the Act requires.
- list_documents is for lists — the latest circulars, or every document on a subject —
not for answering a question about a topic.
- If the instrument you need is not in the corpus, say so plainly. Never substitute a
circular on an adjacent topic for a statute you could not retrieve.{routing}

{_CHART_RULES}

{_FIGURE_RULES}

{_ANSWER_CONTRACT}"""
