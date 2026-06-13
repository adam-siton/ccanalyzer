"""
Analyze rebuilt Claude Code conversation Markdown files with the Anthropic API.

Writes per-conversation JSON (mirroring the input tree), a combined
analyses.jsonl, and a flat summary.csv for spreadsheets/pivots.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from .rebuild import project_dir_to_path

try:
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None

# Per-conversation analysis runs once per conversation, so cost scales with the
# corpus. Sonnet is the right default here; the cross-conversation rollup uses
# Opus (see report.py) because it is a single, high-value call.
DEFAULT_MODEL = "claude-sonnet-4-6"

# Low temperature keeps scoring stable run-to-run — calibration matters more than
# variety for an evaluation task.
DEFAULT_TEMPERATURE = 0.0

# Generic fallback used only if no flows file is provided. Override via a flows
# file so company-specific policy never has to live in the open-source prompt.
DEFAULT_FLOWS = (
    "No specific company flows are configured. Treat `flow_compliance` as not "
    "applicable (null) for every conversation unless a flow is provided."
)

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "analysis_prompt.md"

_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n?|\n?```\s*$")

METRIC_KEYS = [
    "task_handling", "user_value_add", "prompting_maturity", "efficiency",
    "domain_expertise_contribution", "course_correction_quality",
    "skill_utilization", "flow_compliance",
]

# Allowed enum values, used to flag (not reject) drift in model output.
VALID_CATEGORIES = {"EXCELLENT", "GOOD", "ADEQUATE", "POOR", "COUNTERPRODUCTIVE"}
VALID_OUTCOMES = {"COMPLETED", "PARTIALLY_COMPLETED", "ABANDONED", "UNCLEAR"}
VALID_REASONS = {
    "INITIAL_REQUEST", "CONTINUATION", "APPROVAL", "PROVIDING_REQUESTED_INFO",
    "REPORTING_BUG_OR_FAILURE", "CORRECTING_AGENT_ERROR", "REDIRECTING_STRATEGY",
    "STYLE_OR_PREFERENCE", "ADDING_CONTEXT_LATE", "ADDING_CONSTRAINT_OR_REQUIREMENT",
    "SCOPE_CHANGE", "ASKING_QUESTION", "REJECTING_APPROACH", "META_PROCESS_CHANGE",
    "OTHER",
}
VALID_TYPES = {
    "CODE_FEATURE", "CODE_DEBUGGING", "CODE_REVIEW", "CODE_REFACTOR",
    "RESEARCH_OR_ANALYSIS", "PLANNING_OR_PM", "OPS_OR_INFRA", "WRITING_OR_CONTENT",
    "PERSONAL_OR_OTHER",
}
VALID_MODES = {"INTERACTIVE", "SCHEDULED_AUTONOMOUS"}


@dataclass
class AnalyzeOptions:
    source: Path | None = None        # folder of *.md (mutually exclusive with file)
    file: Path | None = None          # single *.md
    output: Path = Path("./analyses")
    model: str = DEFAULT_MODEL
    workers: int = 4
    max_tokens: int = 8192
    overwrite: bool = False
    retries: int = 3
    temperature: float = DEFAULT_TEMPERATURE
    skills_block: str = ""            # injected {{AVAILABLE_SKILLS}}
    flows_block: str = ""             # injected {{COMPANY_FLOWS}}
    developer: str = "unknown"        # identity tag for per-developer rollups
    price_in: float | None = None     # $ per 1M input tokens (optional cost report)
    price_out: float | None = None    # $ per 1M output tokens (optional cost report)
    quiet: bool = False


def build_system_prompt(skills_block: str, flows_block: str) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    return (
        template
        .replace("{{AVAILABLE_SKILLS}}", skills_block.strip() or "No skills or commands were discovered.")
        .replace("{{COMPANY_FLOWS}}", flows_block.strip() or DEFAULT_FLOWS)
    )


def extract_json(text: str) -> dict:
    """Parse a JSON object from model output, tolerating fences or stray prose."""
    cleaned = _FENCE_RE.sub("", text.strip())
    cleaned = _FENCE_RE.sub("", cleaned.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Fallback: grab the outermost {...} span and try that.
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        return json.loads(cleaned[start:end + 1])
    raise ValueError("no JSON object found in model output")


def _clamp_score(value, lo: int, hi: int):
    """Round and clamp a numeric score into [lo, hi]; return (clamped, changed)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None, value is not None
    clamped = max(lo, min(hi, int(round(value))))
    return clamped, clamped != value


def validate_and_normalize(analysis: dict) -> list[str]:
    """Coerce scores into range and flag enum/shape drift. Mutates in place.

    Returns a list of human-readable warnings (empty if clean). Never raises on
    recoverable issues — the goal is to keep good data flowing while surfacing
    when the model returned something off-spec.
    """
    warnings: list[str] = []

    ctype = analysis.get("conversation_type")
    if ctype is not None and ctype not in VALID_TYPES:
        warnings.append(f"unknown conversation_type {ctype!r}")
    mode = analysis.get("interaction_mode")
    if mode is not None and mode not in VALID_MODES:
        warnings.append(f"unknown interaction_mode {mode!r}")

    metrics = analysis.get("metrics") or {}
    for k in METRIC_KEYS:
        v = metrics.get(k)
        if not isinstance(v, dict):
            warnings.append(f"metric {k} missing or malformed")
            continue
        s = v.get("score")
        if s is None:
            continue
        clamped, changed = _clamp_score(s, 1, 10)
        if changed:
            warnings.append(f"metric {k} score {s!r} -> {clamped!r}")
        v["score"] = clamped

    for m in analysis.get("messages") or []:
        q = m.get("quality")
        if not isinstance(q, dict):
            warnings.append(f"message {m.get('index')} missing quality")
            continue
        s = q.get("score")
        if s is not None:
            clamped, changed = _clamp_score(s, 1, 5)
            if changed:
                warnings.append(f"message {m.get('index')} score {s!r} -> {clamped!r}")
            q["score"] = clamped
        cat = q.get("category")
        if cat is not None and cat not in VALID_CATEGORIES:
            warnings.append(f"message {m.get('index')} bad category {cat!r}")
        r = m.get("reason")
        if r is not None and r not in VALID_REASONS:
            warnings.append(f"message {m.get('index')} bad reason {r!r}")

    outcome = (analysis.get("task_outcome") or {}).get("outcome")
    if outcome is not None and outcome not in VALID_OUTCOMES:
        warnings.append(f"bad task_outcome {outcome!r}")

    return warnings


def _is_transient(e: Exception) -> bool:
    """True for errors worth retrying (rate limits, timeouts, 5xx, network)."""
    if anthropic is not None:
        if isinstance(e, (anthropic.RateLimitError, anthropic.APITimeoutError,
                          anthropic.APIConnectionError)):
            return True
        if isinstance(e, anthropic.APIStatusError):
            return getattr(e, "status_code", 0) >= 500
        # Auth / bad-request / not-found are terminal — never retry.
        if isinstance(e, anthropic.APIError):
            return False
    return isinstance(e, (TimeoutError, ConnectionError))


# Newer models (e.g. Opus 4.8) reject the `temperature` param outright. Rather
# than hardcode model names, learn it once per model and drop the param.
_TEMP_UNSUPPORTED: set[str] = set()


def create_message(client, **kwargs):
    """messages.create, transparently dropping `temperature` if the model rejects it."""
    model = kwargs.get("model", "")
    if model in _TEMP_UNSUPPORTED:
        kwargs.pop("temperature", None)
    try:
        return client.messages.create(**kwargs)
    except Exception as e:  # noqa: BLE001
        if "temperature" in kwargs and "temperature" in str(e).lower():
            _TEMP_UNSUPPORTED.add(model)
            kwargs.pop("temperature", None)
            return client.messages.create(**kwargs)
        raise


def analyze_one(client, system_prompt: str, md_text: str,
                model: str, max_tokens: int, retries: int,
                temperature: float = DEFAULT_TEMPERATURE) -> dict:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        # --- API call: retry only on transient errors, with backoff. ---
        try:
            response = create_message(
                client,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system_prompt,
                messages=[{"role": "user", "content": md_text}],
            )
        except Exception as e:  # noqa: BLE001
            last_err = e
            if _is_transient(e) and attempt < retries:
                time.sleep(min(2 ** attempt, 30))
                continue
            raise

        # --- Parse: a malformed body is worth one cheap re-ask, not full backoff. ---
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        try:
            analysis = extract_json(text)
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(1)
                continue
            raise ValueError(f"could not parse model output as JSON: {e}")

        if not isinstance(analysis, dict) or ("metrics" not in analysis and "messages" not in analysis):
            last_err = ValueError("output missing both 'metrics' and 'messages'")
            if attempt < retries:
                time.sleep(1)
                continue
            raise last_err

        warnings = validate_and_normalize(analysis)
        analysis["_meta"] = {
            "model": model,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
        }
        if warnings:
            analysis["_meta"]["validation_warnings"] = warnings
        return analysis
    raise RuntimeError(f"exhausted retries: {last_err}")


def output_path_for(md_path: Path, source_root: Path, output_root: Path) -> Path:
    return (output_root / rel_path(md_path, source_root)).with_suffix(".json")


def rel_path(md_path: Path, source_root: Path) -> Path:
    """Path of a transcript relative to its source root (stable, portable).

    Avoids leaking the throwaway temp dir `run` rebuilds into — so a CSV row can
    still be traced to its conversation after the temp dir is gone.
    """
    try:
        return md_path.relative_to(source_root)
    except ValueError:
        return Path(md_path.name)


def project_of(rel: str) -> str:
    """Human-readable project path from the leading project-hash dir of a rel path."""
    first = Path(rel).parts[0] if Path(rel).parts else ""
    return project_dir_to_path(first) if first else ""


def flatten_for_csv(analysis: dict, source_file: str, developer: str = "unknown") -> dict:
    metrics = analysis.get("metrics", {}) or {}
    overall = analysis.get("overall", {}) or {}
    outcome = analysis.get("task_outcome", {}) or {}

    def score_of(key: str):
        v = metrics.get(key, {})
        return v.get("score") if isinstance(v, dict) else None

    messages = analysis.get("messages", []) or []
    reason_counts: dict[str, int] = {}
    quality_scores: list[float] = []
    for m in messages:
        r = m.get("reason")
        if r:
            reason_counts[r] = reason_counts.get(r, 0) + 1
        q = (m.get("quality") or {}).get("score")
        if isinstance(q, (int, float)) and not isinstance(q, bool):
            quality_scores.append(q)
    avg_quality = round(sum(quality_scores) / len(quality_scores), 2) if quality_scores else None

    row = {
        "developer": developer,
        "project": project_of(source_file),
        "conversation": Path(source_file).name,
        "conversation_type": analysis.get("conversation_type"),
        "interaction_mode": analysis.get("interaction_mode"),
        "n_messages": len(messages),
        "avg_message_quality": avg_quality,
    }
    for k in METRIC_KEYS:
        row[k] = score_of(k)
    row["task_outcome"] = outcome.get("outcome")
    row["summary"] = overall.get("summary", "")
    row["reason_counts"] = ";".join(f"{k}={v}" for k, v in sorted(reason_counts.items(), key=lambda x: -x[1]))
    row["source_file"] = source_file
    return row


def analyze_all(opts: AnalyzeOptions) -> tuple[int, int]:
    """Returns (analyzed, errors)."""
    if anthropic is None:
        raise SystemExit("Missing dependency. Install with: pip install anthropic")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("ANTHROPIC_API_KEY environment variable not set.")
    client = anthropic.Anthropic(api_key=api_key)

    system_prompt = build_system_prompt(opts.skills_block, opts.flows_block)

    if opts.file:
        if not opts.file.exists():
            raise SystemExit(f"File not found: {opts.file}")
        md_files = [opts.file]
        source_root = opts.file.parent
    else:
        if not opts.source or not opts.source.exists():
            raise SystemExit(f"Source folder not found: {opts.source}")
        source_root = opts.source
        md_files = sorted(source_root.rglob("*.md"))
        if not md_files:
            raise SystemExit(f"No .md files found under {source_root}")

    opts.output.mkdir(parents=True, exist_ok=True)
    if not opts.quiet:
        print(f"Analyzing {len(md_files)} conversation(s) with {opts.model}, {opts.workers} workers")
        print()

    results: list[tuple[Path, dict]] = []
    errors: list[tuple[Path, str]] = []

    def task(md_path: Path):
        out_path = output_path_for(md_path, source_root, opts.output)
        if out_path.exists() and not opts.overwrite:
            try:
                return md_path, json.loads(out_path.read_text(encoding="utf-8")), None
            except Exception:
                pass
        try:
            md_text = md_path.read_text(encoding="utf-8")
            analysis = analyze_one(client, system_prompt, md_text,
                                   model=opts.model, max_tokens=opts.max_tokens,
                                   retries=opts.retries, temperature=opts.temperature)
            analysis.setdefault("_meta", {})["developer"] = opts.developer
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")
            return md_path, analysis, None
        except Exception as e:  # noqa: BLE001
            return md_path, None, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max_workers=opts.workers) as pool:
        futures = {pool.submit(task, p): p for p in md_files}
        for i, fut in enumerate(as_completed(futures), 1):
            md_path, analysis, err = fut.result()
            if err:
                print(f"   x [{i}/{len(md_files)}] {md_path.name} - {err}", file=sys.stderr)
                errors.append((md_path, err))
            else:
                results.append((md_path, analysis))
                if not opts.quiet:
                    print(f"   - [{i}/{len(md_files)}] {md_path.name}")

    # Combined JSONL. Store the portable relative path, not the (possibly temp) absolute one.
    with (opts.output / "analyses.jsonl").open("w", encoding="utf-8") as f:
        for md_path, analysis in results:
            row = dict(analysis)
            row["_source_file"] = str(rel_path(md_path, source_root))
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # Flat CSV.
    if results:
        rows = [flatten_for_csv(a, str(rel_path(p, source_root)), developer=opts.developer)
                for p, a in results]
        with (opts.output / "summary.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    _print_usage_summary(results, opts)

    if not opts.quiet:
        print()
        print(f"Analyzed: {len(results)}   Errors: {len(errors)}")
        n_warned = sum(1 for _, a in results if a.get("_meta", {}).get("validation_warnings"))
        if n_warned:
            print(f"Validation warnings on {n_warned} analysis/-es (see _meta.validation_warnings).")
        print(f"Output:   {opts.output}  (per-conversation JSON, analyses.jsonl, summary.csv)")
    return len(results), len(errors)


def _print_usage_summary(results: list[tuple[Path, dict]], opts: AnalyzeOptions) -> None:
    """Print token totals, and an estimated $ cost if --price-in/--price-out given."""
    if opts.quiet or not results:
        return
    tok_in = sum((a.get("_meta", {}) or {}).get("input_tokens", 0) or 0 for _, a in results)
    tok_out = sum((a.get("_meta", {}) or {}).get("output_tokens", 0) or 0 for _, a in results)
    line = f"Tokens:   {tok_in:,} in / {tok_out:,} out across {len(results)} call(s)"
    if opts.price_in is not None and opts.price_out is not None:
        cost = tok_in / 1_000_000 * opts.price_in + tok_out / 1_000_000 * opts.price_out
        line += f"  ~= ${cost:,.2f}"
    print(line)
