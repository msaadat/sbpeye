"""What the traces say about a round, as distinct from what the answers say.

    python benchmarks/trace_readout.py benchmarks/results/2026-08-26-sbpeye/answers

Joins each captured answer to its `chat.turn` trace in `sbpeye_debug.db` by session id and
reports the things a rater cannot see:

  * **Turn time** — `llm_traces.duration_ms`, not the wall clock the runner recorded.
    Whenever a round is not run serially the runner's elapsed time is the batch total, not
    the item's: in the 2026-08-23 round three items each reported 279.1 s, which was the
    span of all three. This is the per-item number that column should have held.
  * **First text and first answer** in seconds from trace start. Text can include a
    research note. Answer starts after the final tool round. Missing measurements
    appear as dashes. Inventory phase durations are in milliseconds.
  * **Tool calls, and how the loop ended.** `fallback` is `CEIL` when the turn used every
    iteration and `early` when C6 ended it because a round added no new evidence (an
    `early_stop` event) — both go through the final synthesis, so the synthesis stage
    alone cannot tell them apart. The synthesis rebuilds the turn from the tool results
    gathered so far, and has historically been where evidence went missing — in the
    2026-08-23 round the three turns that fell through were exactly the three worst answers.
  * **Dropped citations** — `citation_drop` events, one per handle the renderer refused.
    A per-round count says whether a prompt change broke citation compliance without
    grading a single answer. The 2026-08-23 baseline is 8 handles across 15 items and 3
    reruns; 3 of those fell in the round proper.
  * **Answer checks (R6)** — the `verification` event's counts: citations whose text the
    turn never read (`grounding`), and withdrawn or `amends`-changed circulars cited
    without saying so (`supersession`). Warn-only, so this is the number that decides
    whether either check is ever allowed to withhold a citation.
  * **Which tools were called**, so the reach of `search_corpus` / `get_law_details` into
    the laws corpus can be read off directly rather than inferred from the prose.

Counts are recorded at every level. The names of dropped citations need the round to have been
recorded in full (Admin → Settings → AI request log).
"""

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path


def turn_trace(db: sqlite3.Connection, session_id: str) -> dict | None:
    row = db.execute(
        "SELECT id, duration_ms, prompt_tokens, completion_tokens, total_tokens, status "
        "FROM llm_traces WHERE chat_session_id = ? AND operation = 'chat.turn' "
        "ORDER BY started_at DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if not row:
        return None
    trace_id, duration_ms, prompt, completion, total, status = row
    events = db.execute(
        "SELECT kind, stage, payload_json FROM llm_trace_events "
        "WHERE trace_id = ? ORDER BY sequence",
        (trace_id,),
    ).fetchall()

    tools = Counter()
    timing = {}
    inventory = []
    outputs = []
    cached = []
    reasoning = []
    dropped: list[str] = []
    iterations = 0
    synthesis = False
    early = False
    checks = {"grounding": 0, "supersession": 0}
    for kind, stage, payload_json in events:
        if kind == "chat_timing":
            timing = json.loads(payload_json)
        if kind == "inventory_timing":
            inventory.append(json.loads(payload_json))
        if kind == "inventory_output":
            outputs.append(json.loads(payload_json))
        if kind == "provider_response":
            usage = json.loads(payload_json).get("usage") or {}
            for counts, field, key in (
                (cached, "prompt_tokens_details", "cached_tokens"),
                (reasoning, "completion_tokens_details", "reasoning_tokens"),
            ):
                value = (usage.get(field) or {}).get(key)
                if isinstance(value, int):
                    counts.append(value)
        if kind == "tool_request":
            payload = json.loads(payload_json)
            name = payload.get("name") or payload.get("tool") or "?"
            tools[name] += 1
        if kind == "early_stop":
            early = True
        if kind == "verification":
            payload = json.loads(payload_json)
            for key in checks:
                checks[key] += int(payload.get(key) or 0)
        if kind == "citation_drop":
            # Each entry is {"reason": …, "handle": …}; the handle is the readable half.
            for entry in json.loads(payload_json).get("dropped", []):
                dropped.append(
                    entry.get("handle", "?") if isinstance(entry, dict) else str(entry)
                )
        if stage and stage.startswith("chat.iteration."):
            iterations = max(iterations, int(stage.rsplit(".", 1)[1]))
        if stage == "chat.final_synthesis":
            synthesis = True

    return {
        "trace_id": trace_id[:8],
        "status": status,
        "duration_ms": duration_ms,
        "first_text_ms": timing.get("first_text_ms"),
        "first_answer_ms": timing.get("first_answer_ms"),
        "cached_tokens": sum(cached) if cached else None,
        "reasoning_tokens": sum(reasoning) if reasoning else None,
        "inventory": inventory,
        "outputs": outputs,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "tool_calls": sum(tools.values()),
        "tools": dict(tools),
        "iterations": iterations,
        "hit_ceiling": synthesis and not early,
        "stopped_early": early,
        "checks": checks,
        "dropped": dropped,
    }


def seconds_or_dash(ms):
    return "-" if ms is None else f"{ms / 1000:.1f}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("answers", help="a round's answers directory")
    parser.add_argument("--db", default="sbpeye_debug.db")
    args = parser.parse_args()

    files = sorted(Path(args.answers).glob("P*.json"))
    if not files:
        raise SystemExit(f"{args.answers}: no answer files found")

    db = sqlite3.connect(args.db)
    rows = []
    for path in files:
        record = json.loads(path.read_text(encoding="utf-8"))
        session_id = record.get("session_id")
        trace = turn_trace(db, session_id) if session_id else None
        rows.append((record.get("item", path.stem), record.get("elapsed_s"), trace))

    print(f"\nTrace readout — {len(rows)} item(s) against {args.db}\n")
    header = (
        f"{'item':<5}{'trace':<10}{'wall':>7}{'turn':>8}{'text':>7}{'answer':>8}{'tools':>7}{'iters':>7}"
        f"{'fallback':>10}{'in_tok':>9}{'out_tok':>9}  drops"
    )
    print(header)
    print("-" * len(header))

    totals = Counter()
    for item, wall, trace in rows:
        if not trace:
            print(f"{item:<5}{'-':<10}{wall or 0:>7.1f}   no trace")
            continue
        seconds = (trace["duration_ms"] or 0) / 1000
        totals["tool_calls"] += trace["tool_calls"]
        totals["ceilings"] += trace["hit_ceiling"]
        totals["early"] += trace["stopped_early"]
        totals["grounding"] += trace["checks"]["grounding"]
        totals["supersession"] += trace["checks"]["supersession"]
        totals["flagged"] += any(trace["checks"].values())
        totals["drops"] += len(trace["dropped"])
        totals["in"] += trace["prompt_tokens"] or 0
        totals["out"] += trace["completion_tokens"] or 0
        print(
            f"{item:<5}{trace['trace_id']:<10}{wall or 0:>7.1f}{seconds:>8.1f}"
            f"{seconds_or_dash(trace['first_text_ms']):>7}{seconds_or_dash(trace['first_answer_ms']):>8}"
            f"{trace['tool_calls']:>7}{trace['iterations']:>7}"
            f"{'CEIL' if trace['hit_ceiling'] else 'early' if trace['stopped_early'] else '-':>10}"
            f"{trace['prompt_tokens'] or 0:>9}{trace['completion_tokens'] or 0:>9}"
            f"  {', '.join(trace['dropped'])}"
        )

        for key in ("cached_tokens", "reasoning_tokens"):
            if trace[key] is not None:
                print(f"    reported {key}={trace[key]}")
        for sweep in trace["inventory"] + trace["outputs"]:
            stages = " ".join(f"{k[:-3]}={v:.1f}" for k, v in sweep.items() if k.endswith("_ms"))
            print(f"    inventory (ms)  {stages}")

    tool_totals = Counter()
    for _, _, trace in rows:
        if trace:
            tool_totals.update(trace["tools"])

    print(
        f"\n  {totals['tool_calls']} tool calls · {totals['ceilings']} turns hit the "
        f"iteration ceiling · {totals['early']} ended early (C6) · "
        f"{totals['drops']} dropped citation handles\n"
        f"  answer checks: {totals['grounding']} unread citations, "
        f"{totals['supersession']} supersession warnings, "
        f"across {totals['flagged']} answer(s)\n"
        f"  tokens: {totals['in']:,} in, {totals['out']:,} out\n"
    )
    print("  tool usage across the round:")
    for name, count in tool_totals.most_common():
        print(f"    {count:>4}  {name}")
    print()


if __name__ == "__main__":
    main()
