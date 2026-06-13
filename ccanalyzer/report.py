"""
Synthesize per-conversation analyses into one prioritized improvement report.

The per-conversation JSON answers "how did this chat go?". This stage answers
the question the tool actually exists for: "across everything, where should I
change how I work with the agent?" It does two things:

  1. Deterministic aggregates (no API): score means/medians, reason mix, outcome
     and type distributions, flow-skip rate, weakest levers. These are exact and
     free, and are written even if the synthesis step can't run.
  2. An LLM synthesis (one call): feed the aggregates + each conversation's
     weaknesses and actionable_feedback to a strong model and ask for the top
     recurring patterns, with evidence and a concrete behavior change each.

Because it is a single call regardless of corpus size, it defaults to Opus —
the highest-value reasoning in the pipeline.
"""

from __future__ import annotations

import json
import os
import statistics
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

try:
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None

from .analyze import METRIC_KEYS

DEFAULT_REPORT_MODEL = "claude-opus-4-8"

# Metrics where a low score is the actionable signal (skip nulls = not-applicable).
_LOWER_IS_WORSE = METRIC_KEYS


@dataclass
class ReportOptions:
    analyses_dir: Path
    output: Path | None = None        # defaults to analyses_dir
    model: str = DEFAULT_REPORT_MODEL
    max_tokens: int = 16384           # room for a thorough memo
    developer: str | None = None
    quiet: bool = False


def load_analyses(analyses_dir: Path) -> list[dict]:
    """Load analyses, preferring analyses.jsonl, else every *.json under the dir."""
    jsonl = analyses_dir / "analyses.jsonl"
    rows: list[dict] = []
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        if rows:
            return rows
    for jp in sorted(analyses_dir.rglob("*.json")):
        try:
            obj = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            continue
        obj.setdefault("_source_file", str(jp.relative_to(analyses_dir)))
        rows.append(obj)
    return rows


def _metric_score(analysis: dict, key: str):
    v = (analysis.get("metrics") or {}).get(key)
    s = v.get("score") if isinstance(v, dict) else None
    return s if isinstance(s, (int, float)) and not isinstance(s, bool) else None


def _stats(values: list[float]) -> dict | None:
    if not values:
        return None
    return {
        "n": len(values),
        "mean": round(statistics.mean(values), 2),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
    }


def compute_aggregates(rows: list[dict]) -> dict:
    """Exact, API-free rollup of the per-conversation analyses."""
    n = len(rows)

    metric_stats = {k: _stats([s for r in rows if (s := _metric_score(r, k)) is not None])
                    for k in METRIC_KEYS}

    # Per-message quality + reason mix + quality-by-reason cross-tab.
    q_scores: list[float] = []
    reasons: Counter = Counter()
    cats: Counter = Counter()
    q_by_reason: dict[str, list[float]] = {}
    for r in rows:
        for m in r.get("messages", []) or []:
            q = (m.get("quality") or {}).get("score")
            valid_q = isinstance(q, (int, float)) and not isinstance(q, bool)
            if valid_q:
                q_scores.append(q)
            reason = m.get("reason")
            if reason:
                reasons[reason] += 1
                if valid_q:
                    q_by_reason.setdefault(reason, []).append(q)
            if (m.get("quality") or {}).get("category"):
                cats[m["quality"]["category"]] += 1
    total_msgs = sum(reasons.values())
    quality_by_reason = {
        reason: {"n": len(v), "mean": round(statistics.mean(v), 2)}
        for reason, v in sorted(q_by_reason.items(), key=lambda kv: statistics.mean(kv[1]))
    }

    outcomes = Counter(r.get("task_outcome", {}).get("outcome") for r in rows)
    types = Counter(r.get("conversation_type") for r in rows)
    modes = Counter(r.get("interaction_mode") for r in rows)

    # Flow-skip rate: among conversations where a flow applied (score not null),
    # how often was it scored low (<= 4)?
    flow_scored = [s for r in rows if (s := _metric_score(r, "flow_compliance")) is not None]
    flow_skipped = sum(1 for s in flow_scored if s <= 4)

    # Weakest levers: applicable metrics with the lowest mean.
    weakest = sorted(
        ((k, v["mean"]) for k, v in metric_stats.items() if v),
        key=lambda kv: kv[1],
    )[:3]

    return {
        "n_conversations": n,
        "metric_stats": metric_stats,
        "message_quality": {
            "n": len(q_scores),
            "mean": round(statistics.mean(q_scores), 2) if q_scores else None,
            "distribution": {str(k): v for k, v in sorted(Counter(round(x) for x in q_scores).items())},
            "pct_poor_or_worse": round(100 * sum(1 for x in q_scores if x <= 2) / len(q_scores)) if q_scores else None,
        },
        "category_counts": dict(cats.most_common()),
        "reason_mix": {k: v for k, v in reasons.most_common()},
        "quality_by_reason": quality_by_reason,
        "reason_other_pct": round(100 * reasons.get("OTHER", 0) / total_msgs) if total_msgs else None,
        "outcomes": {str(k): v for k, v in outcomes.most_common()},
        "conversation_types": {str(k): v for k, v in types.most_common()},
        "interaction_modes": {str(k): v for k, v in modes.most_common()},
        "flow": {
            "applied_to": len(flow_scored),
            "skipped_low": flow_skipped,
            "skip_rate_pct": round(100 * flow_skipped / len(flow_scored)) if flow_scored else None,
        },
        "weakest_levers": weakest,
    }


_SCORE_ABBR = [
    ("task_handling", "task"), ("user_value_add", "value"),
    ("prompting_maturity", "prompting"), ("efficiency", "efficiency"),
    ("domain_expertise_contribution", "domain"), ("course_correction_quality", "correction"),
    ("skill_utilization", "skill"), ("flow_compliance", "flow"),
]


def _trim(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def build_digest(rows: list[dict]) -> str:
    """Rich per-conversation digest for synthesis.

    Includes the things that actually carry insight: strengths, weaknesses,
    the coach's advice, and — most importantly — every concrete prompt rewrite
    (what the developer wrote -> the stronger version). Aggregating those rewrites
    is what surfaces real, repeatable prompting patterns.
    """
    blocks: list[str] = []
    for r in rows:
        name = Path(r.get("_source_file", "?")).name
        scores = " ".join(f"{abbr}={_metric_score(r, k)}" for k, abbr in _SCORE_ABBR)
        overall = r.get("overall", {}) or {}
        strengths = overall.get("key_strengths") or []
        weaknesses = overall.get("key_weaknesses") or []
        feedback = overall.get("actionable_feedback") or ""

        rewrites = []
        for m in r.get("messages", []) or []:
            improved = (m.get("quality") or {}).get("suggested_improvement")
            if improved:
                rewrites.append((m.get("reason", "?"), _trim(m.get("preview", ""), 100), _trim(improved, 320)))

        parts = [
            f"## {name}",
            f"type={r.get('conversation_type')} · mode={r.get('interaction_mode')} · "
            f"outcome={(r.get('task_outcome') or {}).get('outcome')} · scores: {scores}",
        ]
        if strengths:
            parts.append("strengths:\n" + "".join(f"  - {_trim(s, 240)}\n" for s in strengths).rstrip())
        if weaknesses:
            parts.append("weaknesses:\n" + "".join(f"  - {_trim(w, 240)}\n" for w in weaknesses).rstrip())
        if feedback:
            parts.append(f"coach's advice: {_trim(feedback, 400)}")
        if rewrites:
            rw = "".join(f'  - [{reason}] you wrote: "{prev}"\n    stronger: "{imp}"\n'
                         for reason, prev, imp in rewrites).rstrip()
            parts.append("prompt rewrites:\n" + rw)
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


SYNTHESIS_SYSTEM = """\
You are an exacting, experienced coach writing a PRIVATE development memo to one \
person — "you" — about how they work with AI coding agents. Your only input is a \
set of automated, per-conversation analyses of their Claude Code sessions, plus \
exact aggregate statistics. Your job is NOT to summarize the conversations. It is \
to step back, find the handful of patterns that most shape how effectively they \
work with the agent, and tell them — directly and specifically — what to change.

This memo is the main thing they will read. It must stand on its own and feel \
like it was written by someone who actually studied their work. Numbers are \
evidence, not the point: lead with insight, cite a number only when it sharpens a \
claim.

Method:
- Synthesize across conversations. A pattern earns a place only if it recurs; name the specific conversations that show it. One-offs are not patterns.
- Mine the prompt rewrites. The "you wrote X -> stronger: Y" pairs are your richest signal — they show exactly how this person under-specifies or over-specifies. Find the common shape across them (e.g. "you name the symptom but not the file", "you open with a link instead of pasting the content") and teach the general rule, not 12 separate fixes.
- Use their own words. Quote their actual prompts and the stronger versions. Generic advice ("be more specific") is worthless; "you opened the OA deploy fix with the full spec — do that for debugging too, where you tend to open with just a Jira link" is the bar.
- Prioritize by leverage. What one change would most improve their outcomes? Lead with it.
- Honest, not nice. No grade inflation, no hedging, no filler praise. If something is genuinely strong, say so plainly; if it's weak, say that too.
- Respect calibration. Non-engineering (research/planning/writing/personal) and SCHEDULED_AUTONOMOUS conversations are not interactive-prompting failures — judge them on their own terms. Never treat "context was in a screenshot" as a weakness; the analyzer is blind to images, so that is a tool artifact — ignore it entirely.

Write in second person ("you"), in plain, direct prose. Output GitHub-flavored \
Markdown with EXACTLY these sections and headers:

## The big picture
3–6 sentences. An honest, specific characterization of how you work with the agent: your level, your default style, what you reliably do well, and the 1–2 things most holding you back. This should read like a verdict, not a list.

## Your highest-leverage changes
3–5 items, ordered by impact. For each, use this shape:
### N. <short, memorable pattern name>
- **What's happening:** the recurring behavior, with named conversations as evidence.
- **What it costs you:** the concrete consequence (clarification rounds, wrong direction, redone work, weak outcomes).
- **Change to make:** the specific, repeatable rule to adopt.
- **From your chats:** a real before→after using their actual prompt and the stronger version.

## What you're already doing well
2–4 genuine, evidenced strengths. Be specific; no filler.

## Your prompting playbook
A tight checklist of 5–8 concrete, memorable rules tailored to THIS person, distilled from the patterns above. Each one line, imperative ("Open debugging prompts by pasting the error text, not a link to it.").

## This week
One specific, measurable experiment to try in the next few days.
"""


def synthesize(client, model: str, aggregates: dict, digest: str, max_tokens: int) -> str:
    from .analyze import create_message  # temperature-safe wrapper

    user = (
        "Here is everything from this person's recent Claude Code conversations.\n\n"
        "AGGREGATE STATISTICS (exact — use as supporting evidence):\n```json\n"
        + json.dumps(aggregates, indent=2, ensure_ascii=False)
        + "\n```\n\nPER-CONVERSATION ANALYSES (strengths, weaknesses, advice, and the "
        "actual prompt rewrites):\n\n"
        + digest
        + "\n\nNow write the development memo."
    )
    resp = create_message(
        client, model=model, max_tokens=max_tokens, temperature=0.0,
        system=SYNTHESIS_SYSTEM,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()


def _fmt_aggregates_md(agg: dict) -> str:
    ms = agg["metric_stats"]
    rows = ["| Metric | n | mean | median | min | max |", "|---|--:|--:|--:|--:|--:|"]
    for k in METRIC_KEYS:
        s = ms.get(k)
        if s:
            rows.append(f"| {k} | {s['n']} | {s['mean']} | {s['median']} | {s['min']} | {s['max']} |")
        else:
            rows.append(f"| {k} | 0 | – | – | – | – | (never applicable)")
    mq = agg["message_quality"]
    weakest = ", ".join(f"{k} ({m})" for k, m in agg["weakest_levers"]) or "–"
    flow = agg["flow"]
    qbr = agg.get("quality_by_reason") or {}
    qbr_line = " · ".join(f"{r}={v['mean']} (n={v['n']})" for r, v in list(qbr.items())[:6])
    return "\n".join([
        f"- **Conversations analyzed:** {agg['n_conversations']}",
        f"- **Message quality:** mean {mq['mean']} (n={mq['n']}), {mq['pct_poor_or_worse']}% scored ≤2, distribution {mq['distribution']}",
        f"- **Reason mix:** OTHER={agg['reason_other_pct']}% · "
        + ", ".join(f"{k}={v}" for k, v in agg["reason_mix"].items() if k != "OTHER"),
        f"- **Message quality by type (weakest first):** {qbr_line}" if qbr_line else "",
        f"- **Outcomes:** " + ", ".join(f"{k}={v}" for k, v in agg["outcomes"].items()),
        f"- **Conversation types:** " + ", ".join(f"{k}={v}" for k, v in agg["conversation_types"].items()),
        f"- **Interaction modes:** " + ", ".join(f"{k}={v}" for k, v in agg["interaction_modes"].items()),
        f"- **Flow compliance:** applied to {flow['applied_to']} conversation(s); "
        f"low/skipped in {flow['skipped_low']} ({flow['skip_rate_pct']}% skip rate)"
        if flow["applied_to"] else "- **Flow compliance:** no flow applied to any conversation",
        f"- **Weakest levers (lowest mean):** {weakest}",
        "",
        "**Conversation-level metric distribution:**",
        "",
        *rows,
    ])


def run_report(opts: ReportOptions) -> Path | None:
    """Build the rollup. Returns the report path, or None if no analyses found."""
    out_dir = opts.output or opts.analyses_dir
    rows = load_analyses(opts.analyses_dir)
    if not rows:
        if not opts.quiet:
            print(f"No analyses found under {opts.analyses_dir} — nothing to roll up.")
        return None

    agg = compute_aggregates(rows)
    dev = opts.developer or (rows[0].get("_meta", {}) or {}).get("developer") or "developer"

    header = (f"# How {dev} works with Claude Code\n\n"
              f"_A development memo synthesized from {agg['n_conversations']} recent conversation(s)._\n")
    appendix = "## Appendix — the numbers\n\n" + _fmt_aggregates_md(agg)

    memo = ""
    failed = False
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic is not None and api_key:
        try:
            client = anthropic.Anthropic(api_key=api_key)
            if not opts.quiet:
                print(f"Synthesizing memo with {opts.model} (this is the main report) ...")
            memo = synthesize(client, opts.model, agg, build_digest(rows), opts.max_tokens)
        except Exception as e:  # noqa: BLE001 - still emit the deterministic appendix
            failed = True
            memo = (f"> **The synthesis step failed**, so this report is only the raw numbers below.\n"
                    f"> Error: `{type(e).__name__}: {e}`\n>\n"
                    f"> Re-run `ccanalyzer report --source {opts.analyses_dir}` once resolved.")
    else:
        memo = ("> **Synthesis skipped — no `ANTHROPIC_API_KEY` set.** This report is only the raw "
                "numbers below. Set the key and re-run `ccanalyzer report` for the full memo.")

    # The memo leads; the numbers are an appendix that backs it up.
    report_md = f"{header}\n{memo}\n\n---\n\n{appendix}\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "report.md"
    md_path.write_text(report_md, encoding="utf-8")
    (out_dir / "report.json").write_text(
        json.dumps({"developer": dev, "aggregates": agg}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    if not opts.quiet:
        print(f"Report:   {md_path}" + ("  (synthesis failed — numbers only)" if failed else ""))
    return md_path
