# Contributing to ccanalyzer

Thanks for your interest in improving ccanalyzer.

## Development setup

```bash
git clone https://github.com/your-org/ccanalyzer
cd ccanalyzer
python -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
pytest -q
```

You only need an `ANTHROPIC_API_KEY` to exercise the live analysis/report
stages. The test suite is fully offline (no network, no key required).

## How the pipeline fits together

```
rebuild  ─►  discover  ─►  analyze  ─►  report
(JSONL → MD)  (skills)     (per-conv     (cross-conv
                            LLM scoring)   synthesis memo)
```

- `ccanalyzer/rebuild.py` — reconstructs one Markdown transcript per conversation
  from Claude Code's JSONL session logs (handles resumes, forks, sidechains).
  Also classifies user turns so automated injections (hooks, command stdout,
  system reminders) are kept as context but never scored.
- `ccanalyzer/discovery.py` — finds available skills/slash-commands so the
  analyzer knows what the developer could have used.
- `ccanalyzer/analyze.py` — sends each transcript to the model, validates and
  normalizes the JSON, and writes per-conversation JSON + `analyses.jsonl` +
  `summary.csv`.
- `ccanalyzer/report.py` — rolls every analysis into one prioritized improvement
  memo (`report.md`) plus exact aggregates (`report.json`).
- `ccanalyzer/cli.py` — the `run` / `rebuild` / `analyze` / `report` / `discover`
  subcommands.

The scoring rubric lives in `ccanalyzer/prompts/analysis_prompt.md` — most
behavior changes to *what* is judged belong there, not in Python.

## Guidelines

- Add or update tests in `tests/` for any logic change; keep them offline.
- Keep changes focused; match the surrounding style (no formatter is enforced,
  but stay consistent and readable).
- Don't commit transcripts, analyses, or company-specific flows — `analyses/`
  and `flows.md` are gitignored for a reason. Never paste real conversation
  content into issues or PRs.

## Reporting issues

Open an issue with the command you ran, the expected vs. actual behavior, and
(redacted) relevant output. Please strip secrets, file paths, and any private
conversation content first.
