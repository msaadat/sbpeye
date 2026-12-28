"""Search terms and supporting helpers."""

import re
from collections.abc import Iterable

# ---------------------------------------------------------------------------
# Stopwords — English common words + SBP boilerplate terms
# ---------------------------------------------------------------------------
STOPWORDS: set[str] = {
    # English function words
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "are", "was", "were", "be", "been",
    "being", "have", "has", "had", "do", "does", "did", "will", "would",
    "shall", "should", "may", "might", "can", "could", "not", "no", "nor",
    "if", "then", "than", "that", "this", "these", "those", "it", "its",
    "as", "so", "up", "out", "about", "into", "over", "after", "before",
    "between", "under", "above", "below", "through", "during", "each",
    "all", "any", "both", "few", "more", "most", "other", "some", "such",
    "only", "own", "same", "too", "very", "just", "also", "which", "who",
    "whom", "what", "when", "where", "how", "here", "there", "their",
    "them", "they", "we", "us", "our", "you", "your", "he", "she", "his",
    "her", "my", "me",
    # SBP boilerplate
    "state", "bank", "pakistan", 
    "dear", "sir", "madam", "ref", "subject", "please", "kindly",
    "enclosed", "attached", "herewith", "mentioned", "undersigned",
    "regards", "sincerely", "obedient", "servant",
}

# ---------------------------------------------------------------------------
# Comprehensive SBP regulatory synonym / acronym dictionary
# ---------------------------------------------------------------------------
SYNONYMS: dict[str, list[str]] = {
    # Anti-Money Laundering & Counter-Terrorism
    "aml": ["anti money laundering", "money laundering"],
    "cft": ["combating financing terrorism", "terror financing"],
    "cpf": ["countering proliferation financing", "proliferation financing"],
    "fatf": ["financial action task force"],
    "tfs": ["targeted financial sanctions", "financial sanctions"],
    "str": ["suspicious transaction report"],
    "ctr": ["currency transaction report"],
    "pep": ["politically exposed person"],
    "ml": ["money laundering"],
    "tf": ["terror financing", "terrorism financing"],

    # KYC & Customer Due Diligence
    "kyc": ["know your customer", "customer due diligence", "cdd"],
    "cdd": ["customer due diligence", "kyc", "know your customer"],
    "edd": ["enhanced due diligence"],
    "sdd": ["simplified due diligence"],
    "cip": ["customer identification program"],
    "ekyc": ["electronic know your customer", "digital kyc", "e kyc"],

    # Foreign Exchange
    "fx": ["foreign exchange", "forex"],
    "forex": ["foreign exchange", "fx"],
    "epd": ["exchange policy department"],
    "fca": ["foreign currency account"],
    "rda": ["roshan digital account"],
    "nrp": ["non resident pakistani"],
    "nrfc": ["non resident foreign currency"],
    "rfc": ["resident foreign currency"],
    "feam": ["foreign exchange adjudication manual"],
    "fema": ["foreign exchange manual"],
    "nostro": ["foreign correspondent account"],
    "vostro": ["domestic correspondent account"],
    "kerb": ["open market", "interbank"],
    "swap": ["currency swap", "fx swap"],
    "forward": ["forward contract", "forward cover"],
    "remittance": ["money transfer", "home remittance", "inward remittance"],
    "tt": ["telegraphic transfer", "wire transfer"],

    # SBP Departments
    "bprd": ["banking policy regulations department", "banking policy"],
    "acfid": ["agriculture credit financial inclusion"],
    "acd": ["agriculture credit department"],
    "dmmd": ["domestic markets monetary management"],
    "bsd": ["banking supervision department"],
    "psd": ["payment systems department", "payment systems oversight"],
    "ifpd": ["islamic finance policy department"],
    "ifdd": ["islamic finance development department"],
    "cpd": ["consumer protection department"],
    "bcpd": ["banking conduct policy department"],
    "fsd": ["financial stability department"],
    "cmd": ["currency management department", "currency accounts department"],
    "cad": ["currency accounts department"],
    "crmd": ["cyber risk management department"],
    "disd": ["digital innovation settlements department"],
    "fird": ["financial institutions resolution department"],
    "mfd": ["microfinance department"],
    "tod": ["treasury operations department"],
    "smefd": ["sme finance department"],
    "bsrvd": ["banking surveillance department"],

    # Prudential / Capital
    "car": ["capital adequacy ratio", "capital adequacy"],
    "crwa": ["credit risk weighted assets"],
    "npl": ["non performing loan", "bad loan", "classified loan"],
    "oaem": ["other assets especially mentioned"],
    "irac": ["income recognition asset classification"],
    "ecl": ["expected credit loss", "exchange company license"],
    "pcr": ["provision coverage ratio"],
    "leverage": ["leverage ratio"],
    "lcr": ["liquidity coverage ratio"],
    "nsfr": ["net stable funding ratio"],
    "hqla": ["high quality liquid assets"],
    "ccb": ["capital conservation buffer"],
    "d-sib": ["domestic systemically important bank"],
    "dsib": ["domestic systemically important bank"],
    "icaap": ["internal capital adequacy assessment process"],
    "orr": ["obligor risk rating"],
    "tier1": ["tier one capital", "core capital"],
    "tier2": ["tier two capital", "supplementary capital"],
    "cet1": ["common equity tier one"],
    "slr": ["statutory liquidity requirement"],
    "crr": ["cash reserve requirement"],
    "mcr": ["minimum capital requirement"],
    "paid up capital": ["minimum paid up capital"],

    # Monetary Policy & Rates
    "kibor": ["karachi interbank offered rate", "interbank rate"],
    "repo": ["repurchase agreement"],
    "omo": ["open market operation"],
    "orf": ["overnight reverse repo facility"],
    "sdf": ["standing deposit facility"],
    "slf": ["standing lending facility"],
    "discount": ["discount rate", "policy rate"],
    "policy rate": ["discount rate", "key policy rate"],
    "monetary policy": ["interest rate", "policy rate"],
    "mpc": ["monetary policy committee"],

    # Payment Systems
    "rtgs": ["real time gross settlement", "prism"],
    "prism": ["pakistan real time interbank settlement", "rtgs"],
    "iban": ["international bank account number"],
    "swift": ["society worldwide interbank financial telecommunication"],
    "raast": ["instant payment system", "faster payment"],
    "1link": ["interbank switch", "atm switch"],
    "psp": ["payment service provider"],
    "tpsp": ["third party service provider"],
    "emi": ["electronic money institution", "e money"],
    "emoney": ["electronic money", "e money", "emi"],
    "pos": ["point of sale"],
    "atm": ["automated teller machine"],
    "nift": ["national institutional facilitation technologies"],
    "dpc": ["digital payment certification"],

    # Banking Types & Institutions
    "dfi": ["development finance institution"],
    "mfb": ["microfinance bank"],
    "mfi": ["microfinance institution"],
    "nbfi": ["non banking financial institution"],
    "nbfc": ["non banking finance company"],
    "modaraba": ["islamic fund management"],
    "leasing": ["lease finance", "ijarah"],
    "branchless banking": ["digital banking", "mobile banking", "agent banking"],
    "digital banking": ["branchless banking", "mobile banking"],
    "mobile banking": ["branchless banking", "digital banking"],

    # Islamic Finance
    "sukuk": ["islamic bond", "shariah compliant bond"],
    "musharakah": ["partnership financing", "islamic partnership", "diminishing musharakah"],
    "murabaha": ["cost plus financing", "islamic trade finance"],
    "ijarah": ["islamic leasing", "shariah leasing"],
    "mudarabah": ["profit sharing", "islamic investment"],
    "salam": ["advance purchase", "forward sale"],
    "istisna": ["manufacturing contract", "construction finance"],
    "wakalah": ["agency contract", "islamic agency"],
    "takaful": ["islamic insurance", "shariah insurance"],
    "shariah": ["islamic law", "sharia"],
    "ssb": ["shariah supervisory board", "shariah board"],

    # SME & Agriculture
    "sme": ["small medium enterprise", "small business"],
    "msme": ["micro small medium enterprise"],
    "agri": ["agriculture", "agricultural", "farm"],
    "zarai": ["agriculture", "agricultural"],
    "crop loan": ["agricultural loan", "crop financing"],
    "clis": ["crop loan insurance scheme"],
    "markup": ["interest", "profit rate"],

    # Consumer / Conduct
    "bcp": ["banking conduct prudential", "business continuity plan"],
    "adr": ["alternative dispute resolution"],
    "grievance": ["complaint", "dispute"],
    "disclosure": ["transparency", "fair dealing"],
    "pricing": ["charges", "fees", "schedule of charges"],
    "soc": ["schedule of charges"],

    # Risk Management
    "orm": ["operational risk management"],
    "crm": ["credit risk management"],
    "mrm": ["market risk management"],
    "alm": ["asset liability management"],
    "alco": ["asset liability committee"],
    "stress test": ["scenario analysis", "stress testing"],
    "bcm": ["business continuity management"],
    "drp": ["disaster recovery plan"],
    "outsourcing": ["third party", "service provider"],
    "cybersecurity": ["cyber security", "information security", "it security"],
    "ransomware": ["cyber attack", "malware"],

    # Credit Bureau & Data
    "ecib": ["electronic credit information bureau", "credit bureau", "credit information"],
    "cib": ["credit information bureau"],

    # General Regulatory
    "gazette": ["official gazette", "government notification"],
    "sro": ["statutory regulatory order"],
    "prudential": ["prudential regulations", "prs"],
    "prs": ["prudential regulations"],
    "bpd": ["banking policy division"],
    "exposure": ["credit exposure", "concentration"],
    "provisioning": ["provision", "loan loss provision"],
    "write off": ["write-off", "loan write off"],
    "restructuring": ["loan restructuring", "rescheduling"],
    "covid": ["covid 19", "pandemic", "coronavirus"],
    "msb": ["minimum savings balance", "minimum balance"],
    "dormant": ["inactive account", "unclaimed deposit"],
    "escheat": ["unclaimed deposit"],
    "whitelist": ["approved list", "permitted list"],
    "blacklist": ["sanctioned", "debarred"],
    "fit proper": ["fit and proper", "eligibility criteria"],
    "moratorium": ["payment deferral", "grace period"],
    "green banking": ["sustainable finance", "climate finance", "esg"],
    "esg": ["environmental social governance", "green banking"],
    "climate": ["climate finance", "green banking", "climate risk"],
    "housing": ["housing finance", "mortgage", "home loan"],
    "mortgage": ["housing finance", "home loan"],
}

# ---------------------------------------------------------------------------
# Reference pattern — matches queries like "BPRD Circular No. 05 of 2024"
# ---------------------------------------------------------------------------
REFERENCE_PATTERN = re.compile(
    r"(?:^|\b)"
    r"([A-Za-z&]{2,}(?:\d)?)"        # dept code: BPRD, AC&MFD, BSD1, etc.
    r"\s*"
    r"(circular\s+letter|circular\s+let\.?|cir\.?\s+let\.?|letter|circular|cir\.?)?"  # doc type
    r"\s*"
    r"(?:no\.?|number|#)?"
    r"\s*"
    r"(\d{1,3})"                      # circular number (group 3)
    r"(?:"                            # optional year group
        r"\s*(?:of\s*)?"
        r"(\d{4})"                    # year (optional, group 4)
    r")?",
    re.IGNORECASE,
)


def tokenize(text: str) -> list[str]:
    """Tokenize text into lowercase words, removing stopwords."""
    text_lower = text.lower()
    pattern = r"(?<=\b[a-z])\.(?=[a-z]|\s|$)"
    normalized = re.sub(pattern, "", text_lower)
    return [w for w in re.findall(r"\w+", normalized) if len(w) > 1 and w not in STOPWORDS]


def _build_multiword_synonyms() -> dict[str, list[str]]:
    """Index multi-word SYNONYMS keys by their tokenized (stopword-stripped)
    form, so a key like "paid up capital" is looked up as "paid capital" —
    matching what query tokens look like after tokenize() has already
    dropped stopwords like "up" and split on hyphens.
    """
    index: dict[str, list[str]] = {}
    for key, values in SYNONYMS.items():
        key_tokens = tokenize(key)
        if len(key_tokens) < 2:
            continue
        index.setdefault(" ".join(key_tokens), []).extend(values)
    return index


# Multi-word keys indexed by tokenized form, e.g. "paid up capital" -> "paid capital".
MULTIWORD_SYNONYMS: dict[str, list[str]] = _build_multiword_synonyms()


def expand_query_tokens(tokens: list[str]) -> list[str]:
    """Expand query tokens with domain synonyms/acronyms.

    Also handles multi-word synonym keys by checking bigrams/trigrams.
    """
    expanded = list(tokens)
    seen: set[str] = set(tokens)

    # Single-token synonyms
    for token in tokens:
        for synonym_phrase in SYNONYMS.get(token, []):
            for w in tokenize(synonym_phrase):
                if w not in seen:
                    expanded.append(w)
                    seen.add(w)

    # Multi-word keys (bigrams/trigrams) — e.g. "policy rate", "paid up capital"
    for window in (2, 3):
        for i in range(len(tokens) - window + 1):
            phrase = " ".join(tokens[i:i + window])
            for synonym_phrase in MULTIWORD_SYNONYMS.get(phrase, []):
                for w in tokenize(synonym_phrase):
                    if w not in seen:
                        expanded.append(w)
                        seen.add(w)

    return expanded


# ---------------------------------------------------------------------------
# Metric resolution — acronym/expansion-aware matching for regulatory values
# ---------------------------------------------------------------------------

_SYNONYM_GROUPS: list[set[str]] | None = None


def _synonym_groups() -> list[set[str]]:
    """Group every SYNONYMS key with its expansion phrases (lowercased).

    e.g. {"crr", "cash reserve requirement"} so a query for either surface form
    resolves to the whole group. Built once and cached.
    """
    global _SYNONYM_GROUPS
    if _SYNONYM_GROUPS is None:
        groups: list[set[str]] = []
        for key, phrases in SYNONYMS.items():
            group = {key.lower()}
            group.update(p.lower() for p in phrases)
            groups.append(group)
        _SYNONYM_GROUPS = groups
    return _SYNONYM_GROUPS


def _expansion_set(term: str) -> set[str]:
    """All surface forms a term should also match: the term plus any synonym
    group(s) any of its forms belongs to."""
    term_l = term.strip().lower()
    forms = {term_l}
    for group in _synonym_groups():
        if forms & group or any(g in term_l or term_l in g for g in group):
            forms |= group
    return {f for f in forms if f}


def resolve_metric_terms(term: str, distinct_metrics: Iterable[str]) -> list[str]:
    """Return the stored metric strings that match ``term``, acronym/expansion-aware.

    Matching is precision-first and never returns *fewer* hits than a plain
    substring filter:
      1. Expand ``term`` to its synonym group(s) (e.g. CRR ↔ cash reserve requirement).
      2. A metric matches if any expanded form is a substring of it (or vice versa),
         or the metric's own expansion set intersects the term's.
      3. Fallback: synonym-expanded token overlap, so word-order/partial phrasings hit.
    """
    term_l = (term or "").strip().lower()
    if not term_l:
        return []

    metrics = [m for m in distinct_metrics if m]
    term_forms = _expansion_set(term_l)

    matched: list[str] = []
    leftovers: list[str] = []
    for metric in metrics:
        metric_l = metric.lower()
        # 1. Plain substring (preserve current behavior as a floor).
        # 2. Synonym-expanded substring, either direction.
        if any(form in metric_l or metric_l in form for form in term_forms):
            matched.append(metric)
            continue
        # 3. Group-intersection: metric expands into the same synonym group.
        if _expansion_set(metric_l) & term_forms:
            matched.append(metric)
            continue
        leftovers.append(metric)

    if matched:
        return matched

    # Fallback: synonym-expanded token overlap for word-order / partial phrasings.
    query_tokens = set(expand_query_tokens(tokenize(term_l)))
    if not query_tokens:
        return []
    for metric in leftovers:
        metric_tokens = set(expand_query_tokens(tokenize(metric)))
        if query_tokens & metric_tokens:
            matched.append(metric)
    return matched
