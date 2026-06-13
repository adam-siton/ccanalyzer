"""
ccanalyzer — analyze how developers work with Claude Code.

One command runs the whole pipeline:
    ccanalyzer run --since 7d

Or run stages individually:
    ccanalyzer rebuild  --since 7d --output ./chats
    ccanalyzer analyze  --source ./chats --output ./analyses
    ccanalyzer discover
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__
from .analyze import AnalyzeOptions, DEFAULT_MODEL, analyze_all
from .discovery import discover, infer_project_dirs_from_transcripts, render_skills_block
from .rebuild import RebuildOptions, rebuild_all
from .report import DEFAULT_REPORT_MODEL, ReportOptions, run_report

DEFAULT_PROJECTS = Path.home() / ".claude" / "projects"


def _load_flows(flows_path: Path | None) -> str:
    """Load company-flows text. Looks for the given path, else ./flows.md, else empty."""
    candidates = [flows_path] if flows_path else [Path.cwd() / "flows.md"]
    for c in candidates:
        if c and c.expanduser().exists():
            return c.expanduser().read_text(encoding="utf-8")
    return ""


def _resolve_developer(explicit: str | None) -> str:
    """Identity tag for per-developer rollups: --developer, else git email, else $USER."""
    if explicit:
        return explicit
    try:
        out = subprocess.run(["git", "config", "user.email"],
                             capture_output=True, text=True, timeout=3)
        email = out.stdout.strip()
        if email:
            return email
    except Exception:
        pass
    return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


def _add_rebuild_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--projects", type=Path, default=DEFAULT_PROJECTS,
                   help=f"Claude Code projects dir (default: {DEFAULT_PROJECTS})")
    p.add_argument("--since", default=None,
                   help="Only conversations active on/after this point: 'Nd' (e.g. 7d) or ISO date.")
    p.add_argument("--truncate", type=int, default=2000,
                   help="Truncate tool inputs/outputs to N chars (0 = no truncation).")
    p.add_argument("--include-thinking", action="store_true", help="Include extended-thinking blocks.")
    p.add_argument("--no-sidechains", action="store_true", help="Skip sub-agent sidechain messages.")
    p.add_argument("--only-summarized", action="store_true", help="Only sidebar-named conversations.")
    p.add_argument("--include-forks", action="store_true", help="One file per leaf (keep rewind branches).")
    p.add_argument("--no-date-prefix", action="store_true", help="Don't prefix filenames with the date.")


def _add_analyze_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"Model (default: {DEFAULT_MODEL}). Use claude-haiku-4-5-20251001 for cheap bulk runs.")
    p.add_argument("--workers", type=int, default=4, help="Parallel API calls (default: 4).")
    p.add_argument("--max-tokens", type=int, default=8192, help="max_tokens per analysis (default: 8192).")
    p.add_argument("--temperature", type=float, default=None,
                   help="Sampling temperature for analysis (default: 0.0 for stable scoring).")
    p.add_argument("--overwrite", action="store_true", help="Re-analyze files that already have output JSON.")
    p.add_argument("--retries", type=int, default=3, help="Retries on transient API errors (default: 3).")
    p.add_argument("--developer", default=None,
                   help="Identity tag stored on each analysis for per-developer rollups "
                        "(default: git user.email, else $USER).")
    p.add_argument("--price-in", type=float, default=None,
                   help="$ per 1M input tokens; if set with --price-out, prints an estimated cost.")
    p.add_argument("--price-out", type=float, default=None,
                   help="$ per 1M output tokens; if set with --price-in, prints an estimated cost.")
    p.add_argument("--flows", type=Path, default=None,
                   help="Path to a company-flows Markdown file (default: ./flows.md if present).")
    p.add_argument("--project", action="append", type=Path, default=None, dest="projects_scan",
                   help="Repo path(s) to scan for project-scoped .claude skills/commands. Repeatable. "
                        "If omitted, project paths are inferred from transcript metadata.")
    p.add_argument("--no-discovery", action="store_true",
                   help="Skip skill/command discovery (skill_utilization will be null).")


def _add_report_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--no-report", action="store_true",
                   help="Skip the cross-conversation rollup report.")
    p.add_argument("--report-model", default=DEFAULT_REPORT_MODEL,
                   help=f"Model for the synthesis rollup (default: {DEFAULT_REPORT_MODEL}).")


def cmd_discover(args) -> int:
    project_dirs = args.projects_scan or []
    disc = discover(project_dirs=project_dirs)
    print(render_skills_block(disc))
    print(f"\n({len(disc.skills)} skills, {len(disc.commands)} commands)")
    return 0


def cmd_rebuild(args) -> int:
    opts = RebuildOptions(
        source=args.projects, output=args.output, since=args.since, truncate=args.truncate,
        include_thinking=args.include_thinking, no_sidechains=args.no_sidechains,
        only_summarized=args.only_summarized, include_forks=args.include_forks,
        no_date_prefix=args.no_date_prefix,
    )
    rebuild_all(opts)
    return 0


def _resolve_skills_block(args, transcript_root: Path) -> str:
    if getattr(args, "no_discovery", False):
        return ""
    project_dirs = args.projects_scan or infer_project_dirs_from_transcripts(transcript_root)
    disc = discover(project_dirs=project_dirs)
    block = render_skills_block(disc)
    if not args.quiet:
        print(f"Discovered {len(disc.skills)} skills, {len(disc.commands)} commands "
              f"across {len(project_dirs)} project path(s).")
    return block


def _analyze_options(args, source: Path, skills_block: str, flows_block: str) -> AnalyzeOptions:
    return AnalyzeOptions(
        source=source, output=args.output, model=args.model, workers=args.workers,
        max_tokens=args.max_tokens, overwrite=args.overwrite, retries=args.retries,
        temperature=0.0 if args.temperature is None else args.temperature,
        skills_block=skills_block, flows_block=flows_block,
        developer=_resolve_developer(args.developer),
        price_in=args.price_in, price_out=args.price_out, quiet=args.quiet,
    )


def _maybe_report(args, analyses_dir: Path) -> None:
    if getattr(args, "no_report", False):
        return
    print()
    try:
        run_report(ReportOptions(
            analyses_dir=analyses_dir, output=analyses_dir,
            model=args.report_model, developer=_resolve_developer(args.developer),
            quiet=args.quiet,
        ))
    except Exception as e:  # noqa: BLE001 - a report failure shouldn't fail the run
        print(f"Report step failed ({type(e).__name__}: {e}); per-conversation output is unaffected.",
              file=sys.stderr)


def cmd_analyze(args) -> int:
    skills_block = _resolve_skills_block(args, transcript_root=args.source)
    flows_block = _load_flows(args.flows)
    opts = _analyze_options(args, args.source, skills_block, flows_block)
    _, errors = analyze_all(opts)
    _maybe_report(args, args.output)
    return 1 if errors else 0


def cmd_report(args) -> int:
    run_report(ReportOptions(
        analyses_dir=args.source, output=args.output or args.source,
        model=args.report_model, max_tokens=args.max_tokens,
        developer=_resolve_developer(args.developer), quiet=args.quiet,
    ))
    return 0


def cmd_run(args) -> int:
    """Full pipeline: rebuild -> discover -> analyze, in one command."""
    # Stage 1: rebuild into a working dir (temp by default, or --chats-dir to keep).
    chats_dir = args.chats_dir or Path(tempfile.mkdtemp(prefix="ccanalyzer_chats_"))
    rebuild_opts = RebuildOptions(
        source=args.projects, output=chats_dir, since=args.since, truncate=args.truncate,
        include_thinking=args.include_thinking, no_sidechains=args.no_sidechains,
        only_summarized=args.only_summarized, include_forks=args.include_forks,
        no_date_prefix=args.no_date_prefix, quiet=args.quiet,
    )
    n = rebuild_all(rebuild_opts)
    if n == 0:
        print("No conversations matched — nothing to analyze.")
        return 0
    print()

    # Stage 2 + 3: discover skills/commands, then analyze.
    skills_block = _resolve_skills_block(args, transcript_root=chats_dir)
    flows_block = _load_flows(args.flows)
    analyze_opts = _analyze_options(args, chats_dir, skills_block, flows_block)
    print()
    _, errors = analyze_all(analyze_opts)

    # Stage 4: cross-conversation rollup.
    _maybe_report(args, args.output)

    if args.chats_dir and not args.quiet:
        print(f"\nRebuilt transcripts kept at: {chats_dir}")
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    # Shared flags available both globally and after any subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-q", "--quiet", action="store_true", help="Reduce output.")

    p = argparse.ArgumentParser(prog="ccanalyzer", parents=[common],
                                description="Analyze how developers work with Claude Code.")
    p.add_argument("--version", action="version", version=f"ccanalyzer {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    # run (the one-command pipeline)
    pr = sub.add_parser("run", parents=[common], help="Rebuild + discover + analyze + report in one command.")
    _add_rebuild_flags(pr)
    _add_analyze_flags(pr)
    _add_report_flags(pr)
    pr.add_argument("--output", type=Path, default=Path.cwd() / "analyses",
                    help="Where analyses are written (default: ./analyses).")
    pr.add_argument("--chats-dir", type=Path, default=None,
                    help="Keep rebuilt transcripts here instead of a temp dir.")
    pr.set_defaults(func=cmd_run)

    # rebuild
    pb = sub.add_parser("rebuild", parents=[common], help="Only rebuild JSONL transcripts into Markdown.")
    _add_rebuild_flags(pb)
    pb.add_argument("--output", type=Path, default=Path.cwd() / "claude_chats",
                    help="Output dir (default: ./claude_chats).")
    pb.set_defaults(func=cmd_rebuild)

    # analyze
    pa = sub.add_parser("analyze", parents=[common], help="Only analyze a folder of rebuilt Markdown conversations.")
    pa.add_argument("--source", type=Path, required=True, help="Folder of rebuilt *.md conversations.")
    pa.add_argument("--output", type=Path, default=Path.cwd() / "analyses",
                    help="Output dir (default: ./analyses).")
    _add_analyze_flags(pa)
    _add_report_flags(pa)
    pa.set_defaults(func=cmd_analyze)

    # report (cross-conversation rollup over existing analyses)
    prep = sub.add_parser("report", parents=[common],
                          help="Synthesize existing analyses into a prioritized improvement report.")
    prep.add_argument("--source", type=Path, default=Path.cwd() / "analyses",
                      help="Folder of analyses (default: ./analyses).")
    prep.add_argument("--output", type=Path, default=None,
                      help="Where report.md / report.json are written (default: same as --source).")
    prep.add_argument("--report-model", default=DEFAULT_REPORT_MODEL,
                      help=f"Model for the synthesis (default: {DEFAULT_REPORT_MODEL}).")
    prep.add_argument("--max-tokens", type=int, default=16384,
                      help="max_tokens for the synthesis memo (default: 16384).")
    prep.add_argument("--developer", default=None, help="Identity label for the report header.")
    prep.set_defaults(func=cmd_report)

    # discover
    pd = sub.add_parser("discover", parents=[common], help="Print discovered skills and commands and exit.")
    pd.add_argument("--project", action="append", type=Path, default=None, dest="projects_scan",
                    help="Repo path(s) to scan for project-scoped skills/commands. Repeatable.")
    pd.set_defaults(func=cmd_discover)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Ensure attributes referenced across commands exist.
    if not hasattr(args, "quiet"):
        args.quiet = False
    if not hasattr(args, "projects_scan"):
        args.projects_scan = None
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
