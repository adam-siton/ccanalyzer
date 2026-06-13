# ccanalyzer

Analyze how your developers actually work with [Claude Code](https://www.anthropic.com/claude-code).

`ccanalyzer` reads Claude Code's local session logs, rebuilds them into readable
conversation transcripts, and uses the Anthropic API to score each conversation
on prompting quality — what kinds of prompts developers write, how they correct
the agent, whether they use available skills and follow your team's required
flows. The output is per-conversation JSON plus a flat CSV you can pivot per
developer.

It runs entirely on data that already lives on each developer's machine
(`~/.claude/projects`). Nothing is uploaded except the transcript text sent to
the Anthropic API for analysis.

> **Privacy note.** This reads the content of developer–agent conversations.
> Tell your team, put it in your acceptable-use policy, and consider redacting
> secrets before analysis. See [Privacy](#privacy).

## Install

```bash
pip install ccanalyzer            # from PyPI (once published)
# or, from a checkout:
pip install -e .
```

Set your API key:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

## Quick start

One command does everything — rebuild transcripts, discover skills, analyze:

```bash
ccanalyzer run --since 7d
```

This writes analyses to `./analyses/`:

- `analyses/<project>/<conversation>.json` — full per-conversation analysis
- `analyses/analyses.jsonl` — one analysis per line (for `jq` / pandas)
- `analyses/summary.csv` — flat scores per conversation (for spreadsheets/pivots),
  tagged with a `developer` column and the conversation type/mode
- `analyses/report.md` — a prioritized, cross-conversation improvement report
  (the "where do I actually improve?" rollup)
- `analyses/report.json` — the exact aggregate statistics behind the report

## What you get per conversation

Each conversation is scored on:

| Metric | What it measures |
|---|---|
| `task_handling` | Clear goal, efficient path, validated outcome |
| `user_value_add` | Contribution beyond what the agent would produce unaided |
| `prompting_maturity` | Clear goals, context, specific feedback |
| `efficiency` | Accomplished in a reasonable number of turns |
| `domain_expertise_contribution` | Specialized knowledge the agent couldn't know |
| `course_correction_quality` | How well the user caught and steered agent mistakes |
| `skill_utilization` | Whether available skills/commands were used effectively |
| `flow_compliance` | Whether your team's required flows were followed |

Each conversation is also classified by `conversation_type` (code feature,
debugging, review, refactor, research, planning, ops, writing, personal) and
`interaction_mode` (interactive vs. scheduled-autonomous), which calibrates the
metrics — engineering flows and skill use aren't forced onto a planning chat,
and a cron job isn't judged as if a human were prompting live.

Plus, for every individual user message: a reason category (why they wrote it),
a 1–5 quality score, and — when a message was suboptimal — a concrete rewrite of
the better message they could have sent.

The analysis prompt is deliberately calibrated to be **honest, not nice**: it is
an internal improvement tool, so it avoids grade inflation and gives direct,
actionable feedback. See [`ccanalyzer/prompts/analysis_prompt.md`](ccanalyzer/prompts/analysis_prompt.md).

### The rollup report

Per-conversation scores are inputs, not the answer. `report.md` rolls every
analysis into one prioritized list of the patterns that most limit how you work
with the agent — each with evidence (which conversations) and a concrete change
to try — plus exact aggregate statistics (`report.json`). It runs automatically
at the end of `run`, or on its own over existing analyses with `ccanalyzer report`.

### How it handles automated turns and images

- **Automated turns aren't scored.** Hook output, slash-command stdout, system
  reminders, interrupt markers and compaction summaries are surfaced by Claude
  Code as "user" turns; ccanalyzer tags them `[SYSTEM]` so they're read as
  context but never scored. Real commands you ran (e.g. `/code-review`) are kept
  and credited.
- **Images: abstain, don't penalize.** The analyzer is text-only, so attached
  screenshots render as a placeholder. Rather than marking image-heavy prompts
  as "under-specified", the prompt instructs the model to assume the image
  carried the context and to abstain — it only penalizes when the message would
  be deficient even with a rich image.

## Commands

```bash
# Full pipeline (rebuild + discover + analyze + report)
ccanalyzer run --since 7d --output ./analyses

# Keep the intermediate transcripts instead of using a temp dir
ccanalyzer run --since 7d --chats-dir ./chats

# Cheaper bulk pass; skip the rollup
ccanalyzer run --since 7d --model claude-haiku-4-5-20251001 --workers 8 --no-report

# Tag who this is (for per-developer pivots) and estimate spend
ccanalyzer run --since 7d --developer alice@acme.com --price-in 3 --price-out 15

# Individual stages
ccanalyzer rebuild --since 7d --output ./chats
ccanalyzer analyze --source ./chats --output ./analyses
ccanalyzer report  --source ./analyses          # rollup over existing analyses

# See which skills/commands were discovered
ccanalyzer discover --project ~/code/my-repo
```

Run `ccanalyzer <command> --help` for all flags.

### Which model?

The per-conversation pass defaults to **Sonnet** (`--model`) — it runs once per
conversation, so cost scales with your corpus, and scoring is well within
Sonnet's range. The rollup defaults to **Opus** (`--report-model`) — it's a
single call regardless of corpus size and is the highest-value reasoning in the
pipeline (finding cross-conversation patterns). Override either as you like;
calibration is controlled by the prompt and `--temperature` (default `0.0`), not
by reaching for a bigger model.

## Configuring company flows

Teams often require certain flows for significant work (e.g. running a review or
test-summary command before merging). Put your rules in a `flows.md` file in the
working directory and the analyzer scores a `flow_compliance` metric against
them. A template is provided:

```bash
cp flows.example.md flows.md   # then edit flows.md with your team's flows
```

`flows.md` is gitignored so your company-specific policy never gets committed.
If no `flows.md` is present, `flow_compliance` is reported as not-applicable.

## How transcript reconstruction works

Claude Code stores sessions as JSONL under `~/.claude/projects/<hash>/`. A single
logical conversation can span multiple files (after `--resume`/`--continue`) and
contain branches (after a rewind). `ccanalyzer` loads every file in a project
into one `uuid -> entry` graph linked by `parentUuid`, treats each root as one
conversation, and picks the most recently active branch — so one output file
equals one conversation, matching the Claude Code sidebar. Titles come from the
session summary; tool calls and results are inlined; thinking blocks are
optional. Use `--include-forks` to emit every branch separately.

## Skill discovery

Before analyzing, `ccanalyzer` scans for skills (`<scope>/.claude/skills/<name>/SKILL.md`)
and slash commands (`<scope>/.claude/commands/<name>.md`) in both your personal
(`~/.claude`) and project scopes, and tells the analyzer what was available. The
analyzer then judges whether developers used the right skill — and flags cases
where a skill would have helped but wasn't used. Project paths are inferred from
transcript metadata, or pass them explicitly with `--project`.

## Privacy

This tool sends conversation transcript text to the Anthropic API for analysis.
Conversations may contain source code, file paths, and anything a developer
pasted into the agent. Before running this across a team:

- Tell developers and reflect it in your acceptable-use / monitoring policy.
- Consider stripping secrets and PII from transcripts before analysis.
- Review your data-processing agreements for the Anthropic API.

The tool does not transmit anything to third parties other than the Anthropic
API, and writes all output to local files.

## Roadmap

- Multimodal analysis: send attached images to the model instead of abstaining,
  so screenshot-heavy prompts can be judged on their real content.
- Built-in secret/PII redaction pass before analysis.
- Per-developer rollups across a team (the `report` stage exists; aggregating
  multiple developers' tagged analyses into a comparison is the next step).

## License

MIT — see [LICENSE](LICENSE).

Not affiliated with or endorsed by Anthropic.
