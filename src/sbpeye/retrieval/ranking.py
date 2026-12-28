"""Pure ranking rules. Chat can combine law ranks without the UI search bonuses."""

from .terms import tokenize


def reciprocal_rank_score(
    key: str, lexical: dict[str, int], semantic: dict[str, int], k: int
) -> float:
    score = 0.0
    if key in lexical:
        score += 1.0 / (k + lexical[key])
    if key in semantic:
        score += 1.0 / (k + semantic[key])
    return score


def circular_scores(metadata, lexical, semantic, references, query_tokens, weights, now):
    """Apply the UI's reference, title, department and recency bonuses after fusion."""
    query_words = set(query_tokens)
    scores = {}
    for key, row in metadata.items():
        score = reciprocal_rank_score(key, lexical, semantic, weights.RRF_K)
        if key in references:
            score += weights.REFERENCE_BONUS
        score += (
            len(query_words.intersection(tokenize(row.title or ""))) * weights.TITLE_MATCH_BONUS
        )
        score += (
            len(query_words.intersection(tokenize(row.department or ""))) * weights.DEPT_MATCH_BONUS
        )
        if row.date:
            age_years = max((now - row.date).days / 365.25, 0)
            score += weights.RECENCY_WEIGHT / (1 + age_years)
        scores[key] = score
    return scores
