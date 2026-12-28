"""Account for the entire provider input, using the same four-character token estimate as retrieval."""

import json


class InputTooLarge(ValueError):
    """The current question and required instructions cannot fit the model."""


def encoded_size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def request_size(messages, tools=None) -> int:
    # Include roles, call IDs, tool arguments, escaping, and the tool definitions.
    return encoded_size(
        {"messages": messages, **({"tools": tools, "tool_choice": "auto"} if tools else {})}
    )


def recent_history(messages, available):
    """Keep a contiguous suffix of complete exchanges, including the user's full question."""
    used = 0
    start = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        used += encoded_size(messages[index]) + 2
        if used > available:
            break
        if messages[index].get("role") == "user":
            start = index
    if messages and start == len(messages):
        raise InputTooLarge("The question and selected documents exceed the model's input budget.")
    return messages[start:]


class TurnBudget:
    """Only append complete assistant/tool groups. On overflow, switch to fair synthesis."""

    def __init__(self, messages, tools, capacity):
        self.remaining = capacity - request_size(messages[:1], tools)
        history = recent_history(messages[1:], self.remaining)
        messages[1:] = history
        self.charged = 1
        self.charge(messages)

    def charge(self, messages) -> bool:
        for message in messages[self.charged :]:
            self.remaining -= encoded_size(message) + 2
        self.charged = len(messages)
        return self.remaining >= 0


def fair_shares(lengths: list[int], budget: int) -> list[int]:
    """Split `budget` across items wanting `lengths`, max-min fair.

    Every item gets an equal share; an item wanting less than its share takes only
    what it needs and its surplus is redistributed among the ones still short. The
    result does not depend on the order the items are given in, which is the property
    that matters here — no tool result can be starved by where it happens to sit.
    """
    shares = [0] * len(lengths)
    pending = [index for index, length in enumerate(lengths) if length > 0]
    remaining = max(0, budget)
    while pending and remaining > 0:
        share = remaining // len(pending)
        if share == 0:
            break
        for index in list(pending):
            grant = min(share, lengths[index] - shares[index])
            shares[index] += grant
            remaining -= grant
            if shares[index] >= lengths[index]:
                pending.remove(index)
    return shares
