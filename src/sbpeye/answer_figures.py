"""The figures an answer is about, set large above it.

The model ends its answer with a fence naming them:

    ```figures
    [{"value": "PKR 10 billion", "label": "Aggregate limit, all lenders"}]
    ```

`resolve_figures` runs before the answer is saved, as `chat_charts.resolve_charts` does, and
is stricter, because these are read first and often alone. Every number must stand in what
the model was given, unrounded and at the same scale, so "PKR 10 million" is refused where
the source says billion. The value must also be in the answer's own sentences, which is where
its citation is. What it cannot tell is that a real figure was put under the wrong label.

One that fails takes the rest with it: of a limit before and after, the one left would
mislead. Nothing is said about it, because the answer already states every figure.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from .chat_charts import _NUMBER, CHART_BLOCK, _text

MAX_FIGURES = 4
MAX_VALUE = 36
MAX_LABEL = 90

FIGURES_BLOCK = re.compile(
    r"^[ \t]*```figures[ \t]*\r?\n(.*?)(?:^[ \t]*```[ \t]*\r?$|\Z)", re.DOTALL | re.MULTILINE)

_SCALES = {
    "thousand": r"thousand", "million": r"million|mn", "billion": r"billion|bn",
    "trillion": r"trillion|trn", "lakh": r"lakh|lac", "crore": r"crore",
}
_PARTS = {"%": r"%|per\s?cent", "basis points": r"basis\s+points?|bps"}
_UNITS = [(name, re.compile(rf"(?:{pattern})(?![a-z])", re.IGNORECASE))
          for name, pattern in ({name: f"(?:{p})s?" for name, p in _SCALES.items()} | _PARTS).items()]
# Where a table or a tool result says once what its numbers are in: "(PKR in million)".
_DECLARED = {
    name: re.compile(rf'(?:\bin\s|\(|"unit[^"]*":\s*")[^")]{{0,16}}\b(?:{pattern})s?\b', re.IGNORECASE)
    for name, pattern in _SCALES.items()
}
_ESCAPES = re.compile(r"\\(?:u[0-9a-fA-F]{4}|[nrt])")


def _numbers(text: str) -> set[tuple[float, str]]:
    """Every number with the unit right after it, "" for none."""
    found = set()
    for match in _NUMBER.finditer(text):
        after = text[match.end():match.end() + 20].lstrip(" \t\r\n\u00a0-")
        unit = next((name for name, pattern in _UNITS if pattern.match(after)), "")
        found.add((float(match.group().replace(",", "")), unit))
    return found


class _Read:
    """The numbers in some texts, for asking whether a figure is one of them."""

    def __init__(self, texts: Iterable[str]):
        self.numbers: set[tuple[float, str]] = set()
        for text in texts:
            # A tool result is JSON, where a line break inside "10\\nbillion" is two letters.
            text = _ESCAPES.sub(" ", text or "")
            found = _numbers(text)
            self.numbers |= found
            bare = {number for number, unit in found if not unit}
            for name, pattern in _DECLARED.items():
                if bare and pattern.search(text):
                    self.numbers |= {(number, name) for number in bare}

    def has(self, text: str) -> bool:
        return all(
            (number, unit) in self.numbers or (unit in _PARTS and (number, "") in self.numbers)
            for number, unit in _numbers(text)
        )


def _resolve(source: str, given: _Read, said: _Read) -> list[dict[str, str]] | None:
    try:
        rows: Any = json.loads(source)
    except ValueError:
        return None
    if isinstance(rows, dict):  # As saved, which is how an earlier answer shows it.
        rows = rows.get("figures")
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_FIGURES:
        return None
    figures = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        value, label = _text(row.get("value")), _text(row.get("label"))
        if not label or len(label) > MAX_LABEL or len(value) > MAX_VALUE or not _NUMBER.search(value):
            return None
        if not (given.has(value) and given.has(label) and said.has(value)):
            return None
        figures.append({"value": value, "label": label})
    return figures


def without_figures(content: str | None) -> str:
    """The answer alone, for a copy or a file: its sentences already state every figure."""
    return FIGURES_BLOCK.sub("", content or "")


def resolve_figures(answer: str, given: Iterable[str]) -> str:
    """The answer with its figures checked, or without them. They are kept after the text."""
    match = FIGURES_BLOCK.search(answer or "")
    if not match:
        return answer
    prose = without_figures(answer).strip()
    figures = _resolve(match.group(1), _Read(given), _Read([CHART_BLOCK.sub("", prose)]))
    if not figures:
        return prose
    # `checked` is what the page draws on, as for a chart.
    saved = json.dumps({"figures": figures, "checked": True}, ensure_ascii=False)
    return f"{prose}\n\n```figures\n{saved}\n```"
