"""
Rebuild Claude Code conversations into readable Markdown.

Reads   <source>/<project-hash>/*.jsonl   (default ~/.claude/projects)
Writes  <output>/<project-hash>/<YYYY-MM-DD> - <title>.md

ONE OUTPUT FILE = ONE CONVERSATION (matches the Claude Code UI sidebar). Every
JSONL file in a project is loaded into a single uuid->entry graph linked by
parentUuid. Each ROOT (a message with no parent) becomes one conversation,
which transparently handles:
  - resumes / continues  (new file parented to the previous file's last entry)
  - rewinds / forks       (new branch off an internal node; the most recently
                           active branch is chosen as the canonical chain)

The title comes from the most recent `summary` entry whose `leafUuid` appears
anywhere in the chain (summaries often point to a uuid that has since become an
internal node). Falls back to the first user message.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


@dataclass
class RebuildOptions:
    source: Path
    output: Path
    since: str | None = None
    truncate: int = 2000
    include_thinking: bool = False
    no_sidechains: bool = False
    only_summarized: bool = False
    include_forks: bool = False
    no_date_prefix: bool = False
    quiet: bool = False


# ---------- time helpers ----------

def parse_since(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"(\d+)d", s)
    if m:
        return datetime.now(timezone.utc) - timedelta(days=int(m.group(1)))
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except ValueError as e:
        raise SystemExit(f"--since: bad value {s!r}: {e}")


def fmt_ts(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


# ---------- io helpers ----------

def load_jsonl(path: Path) -> list[dict]:
    out = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"  warning: {path.name}:{line_num} bad JSON ({e}); skipping",
                      file=sys.stderr)
                continue
            obj["__source_file__"] = path.name
            out.append(obj)
    return out


def trunc(s: str, n: int) -> str:
    if n <= 0 or len(s) <= n:
        return s
    return s[:n] + f"\n... [{len(s) - n:,} more chars truncated]"


def project_dir_to_path(dir_name: str) -> str:
    return dir_name.replace("-", "/")


_BAD_FILENAME_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def safe_filename_component(s: str, max_len: int = 120) -> str:
    s = _BAD_FILENAME_CHARS.sub("-", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(".")
    return s[:max_len] or "untitled"


def make_filename(date_str: str | None, title: str, leaf_uuid: str, no_date_prefix: bool) -> str:
    title_part = safe_filename_component(title)
    base = title_part if (no_date_prefix or not date_str) else f"{date_str} - {title_part}"
    return f"{base}.md"


# ---------- user-turn classification ----------
#
# Not every "user"-role entry is something the developer actually typed. Claude
# Code surfaces hook output, slash-command stdout, system reminders, interrupt
# markers and compaction summaries as user turns. We tag those as [SYSTEM] so the
# analyzer reads them as context but never scores them as prompts. Real slash
# commands the developer ran (e.g. /code-review) are normalised to "/name args" and
# kept as scoreable [USER] actions.

# Shown verbatim wherever an image appeared, so the analyzer knows content exists
# that it cannot see and can abstain rather than penalise.
IMAGE_PLACEHOLDER = "*[image — not visible to the analyzer]*"

_COMMAND_NAME_RE = re.compile(r"<command-name>\s*/?([^<]+?)\s*</command-name>", re.I)
_COMMAND_ARGS_RE = re.compile(r"<command-args>\s*([^<]*?)\s*</command-args>", re.I | re.DOTALL)

# Built-in CLI commands that are session plumbing, not prompts.
_NOISE_COMMANDS = {
    "model", "clear", "compact", "help", "config", "cost", "doctor", "login",
    "logout", "status", "resume", "continue", "init", "memory", "agents", "hooks",
    "permissions", "mcp", "vim", "terminal-setup", "bug", "release-notes",
    "exit", "quit", "add-dir", "ide",
}

# Substrings that mark an automated / injected "user" turn (case-insensitive).
_AUTOMATED_SUBSTRINGS = (
    "stop hook feedback",
    "<local-command-stdout>",
    "<local-command-caveat>",
    "<system-reminder>",
    "[request interrupted",
    "caveat: the messages below were generated",
    "this session is being continued from a previous conversation",
    "[no response requested]",
)


def classify_user_body(body: str, entry: dict) -> tuple[str, str]:
    """Classify a user-role entry's text. Returns (kind, cleaned_body).

    kind is "user" (a real prompt/action, scoreable) or "system" (an automated
    injection, kept as context only).
    """
    if entry.get("isMeta") or entry.get("isCompactSummary"):
        return "system", body
    m = _COMMAND_NAME_RE.search(body)
    if m:
        name = m.group(1).strip().lstrip("/")
        args_m = _COMMAND_ARGS_RE.search(body)
        args = args_m.group(1).strip() if args_m else ""
        if name.lower() in _NOISE_COMMANDS:
            return "system", f"(ran built-in /{name} command)"
        return "user", (f"/{name} {args}".strip())
    low = body.lower()
    if any(marker in low for marker in _AUTOMATED_SUBSTRINGS):
        return "system", body
    return "user", body


# ---------- rendering ----------

def build_tool_result_index(entries: list[dict]) -> dict[str, object]:
    idx: dict[str, object] = {}
    for e in entries:
        msg = e.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                tid = b.get("tool_use_id")
                if tid:
                    idx[tid] = b.get("content", "")
    return idx


def render_tool_result(result, truncate_chars: int) -> str:
    if isinstance(result, str):
        return f"```\n{trunc(result, truncate_chars)}\n```"
    if isinstance(result, list):
        parts = []
        for b in result:
            if isinstance(b, dict):
                t = b.get("type")
                if t == "text":
                    parts.append(b.get("text", ""))
                elif t == "image":
                    parts.append(IMAGE_PLACEHOLDER)
                else:
                    parts.append(f"*[{t} block]*")
            else:
                parts.append(str(b))
        return f"```\n{trunc(chr(10).join(parts), truncate_chars)}\n```"
    return f"```\n{trunc(str(result), truncate_chars)}\n```"


def render_block(block: dict, *, truncate_chars: int, include_thinking: bool,
                 tool_results: dict[str, object]) -> str:
    t = block.get("type")
    if t == "text":
        return block.get("text", "").rstrip()
    if t == "thinking":
        if not include_thinking:
            return ""
        body = block.get("thinking", "").rstrip()
        return f"<details>\n<summary><em>Thinking</em></summary>\n\n{body}\n\n</details>"
    if t == "tool_use":
        name = block.get("name", "unknown")
        tool_input = block.get("input", {})
        tid = block.get("id", "")
        try:
            input_str = json.dumps(tool_input, indent=2, ensure_ascii=False)
        except Exception:
            input_str = str(tool_input)
        out = [f"#### Tool: `{name}`", "", "```json", trunc(input_str, truncate_chars), "```"]
        if tid in tool_results:
            out += ["", "**Result:**", "", render_tool_result(tool_results[tid], truncate_chars)]
        return "\n".join(out)
    if t == "tool_result":
        return ""
    if t == "image":
        return IMAGE_PLACEHOLDER
    return f"*[{t} block]*"


def render_entry(entry: dict, *, truncate_chars: int, include_thinking: bool,
                 tool_results: dict[str, object], skip_sidechains: bool) -> str | None:
    etype = entry.get("type")
    if skip_sidechains and entry.get("isSidechain"):
        return None
    if etype not in ("user", "assistant"):
        return None

    msg = entry.get("message") or {}
    content = msg.get("content") if isinstance(msg, dict) else None
    if content is None:
        return None

    if etype == "user" and isinstance(content, list) and content and all(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    ):
        return None

    if isinstance(content, str):
        body = content.strip()
    elif isinstance(content, list):
        rendered = []
        for b in content:
            if isinstance(b, dict):
                r = render_block(b, truncate_chars=truncate_chars,
                                 include_thinking=include_thinking, tool_results=tool_results)
                if r:
                    rendered.append(r)
        body = "\n\n".join(rendered).strip()
    else:
        body = str(content).strip()

    if not body:
        return None

    if etype == "user":
        kind, body = classify_user_body(body, entry)
        body = body.strip()
        if not body:
            return None
        icon, label = ("[SYSTEM]", "System / automated") if kind == "system" else ("[USER]", "User")
    else:
        icon, label = "[ASSISTANT]", "Assistant"
    if entry.get("isSidechain"):
        label += " (sub-agent)"
    ts = fmt_ts(entry.get("timestamp"))
    header = f"### {icon} {label}" + (f"  -  *{ts}*" if ts else "")
    return f"{header}\n\n{body}"


# ---------- conversation reconstruction ----------

def load_project_entries(project_dir: Path) -> list[dict]:
    entries: list[dict] = []
    for jp in sorted(project_dir.glob("*.jsonl")):
        entries.extend(load_jsonl(jp))
    return entries


def index_entries(all_entries: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    by_uuid: dict[str, dict] = {}
    summaries: dict[str, str] = {}
    for e in all_entries:
        if e.get("type") == "summary":
            leaf = e.get("leafUuid")
            if leaf:
                summaries[leaf] = (e.get("summary") or "").strip()
            continue
        uuid = e.get("uuid")
        if uuid:
            by_uuid[uuid] = e
    return by_uuid, summaries


def find_roots(by_uuid: dict[str, dict]) -> list[str]:
    return [uuid for uuid, e in by_uuid.items()
            if not e.get("parentUuid") or e.get("parentUuid") not in by_uuid]


def build_children_map(by_uuid: dict[str, dict]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for uuid, e in by_uuid.items():
        parent_id = e.get("parentUuid")
        if parent_id and parent_id in by_uuid:
            children[parent_id].append(uuid)
    return children


def find_descendants(root_uuid: str, children_of: dict[str, list[str]]) -> tuple[set[str], list[str]]:
    all_uuids: set[str] = set()
    leaves: list[str] = []
    stack = [root_uuid]
    while stack:
        u = stack.pop()
        if u in all_uuids:
            continue
        all_uuids.add(u)
        kids = children_of.get(u, [])
        if not kids:
            leaves.append(u)
        else:
            stack.extend(kids)
    return all_uuids, leaves


def pick_canonical_leaf(leaves: list[str], by_uuid: dict[str, dict]) -> str:
    def key(uuid: str) -> datetime:
        e = by_uuid.get(uuid) or {}
        return parse_ts(e.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)
    return max(leaves, key=key)


def find_summary_for_chain(chain: list[dict], summaries_by_leaf: dict[str, str]) -> str | None:
    for entry in reversed(chain):
        uuid = entry.get("uuid")
        if uuid and uuid in summaries_by_leaf and summaries_by_leaf[uuid]:
            return summaries_by_leaf[uuid]
    return None


def walk_chain(leaf_uuid: str, by_uuid: dict[str, dict]) -> list[dict]:
    chain: list[dict] = []
    visited: set[str] = set()
    current = by_uuid.get(leaf_uuid)
    while current is not None:
        uuid = current.get("uuid")
        if not uuid or uuid in visited:
            break
        visited.add(uuid)
        chain.append(current)
        parent_id = current.get("parentUuid")
        if not parent_id:
            break
        current = by_uuid.get(parent_id)
    chain.reverse()
    return chain


def derive_title(chain: list[dict], summary: str | None, leaf_uuid: str) -> str:
    if summary:
        return summary
    for entry in chain:
        if entry.get("type") != "user":
            continue
        msg = entry.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        text = None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text":
                    text = b.get("text", "")
                    break
        if text:
            first_line = text.strip().split("\n", 1)[0]
            if first_line:
                return first_line[:80]
    return f"Untitled - {leaf_uuid[:8]}"


def render_conversation(chain: list[dict], title: str, leaf_uuid: str, opts: RebuildOptions) -> str:
    tool_results = build_tool_result_index(chain)
    timestamps = [t for t in (parse_ts(e.get("timestamp")) for e in chain) if t]
    first_ts = timestamps[0].strftime("%Y-%m-%d %H:%M:%S") if timestamps else ""
    last_ts = timestamps[-1].strftime("%Y-%m-%d %H:%M:%S") if timestamps else ""

    cwd = branch = version = ""
    session_ids: list[str] = []
    source_files: list[str] = []
    seen_sessions: set[str] = set()
    seen_files: set[str] = set()
    for e in chain:
        cwd = e.get("cwd") or cwd
        branch = e.get("gitBranch") or branch
        version = e.get("version") or version
        sid = e.get("sessionId")
        if sid and sid not in seen_sessions:
            seen_sessions.add(sid)
            session_ids.append(sid)
        sf = e.get("__source_file__")
        if sf and sf not in seen_files:
            seen_files.add(sf)
            source_files.append(sf)

    user_n = sum(
        1 for e in chain if e.get("type") == "user" and not (
            isinstance((e.get("message") or {}).get("content"), list)
            and all(isinstance(b, dict) and b.get("type") == "tool_result"
                    for b in e["message"]["content"])
        )
    )
    asst_n = sum(1 for e in chain if e.get("type") == "assistant")

    n_user_images = 0
    for e in chain:
        if e.get("type") != "user":
            continue
        c = (e.get("message") or {}).get("content")
        if isinstance(c, list):
            n_user_images += sum(1 for b in c if isinstance(b, dict) and b.get("type") == "image")

    lines: list[str] = [f"# {title}", "", "| | |", "|---|---|"]
    if cwd:      lines.append(f"| **Project** | `{cwd}` |")
    if branch:   lines.append(f"| **Branch**  | `{branch}` |")
    if first_ts: lines.append(f"| **Started** | {first_ts} |")
    if last_ts and last_ts != first_ts:
        lines.append(f"| **Ended**   | {last_ts} |")
    lines.append(f"| **Messages**| {user_n} user / {asst_n} assistant |")
    if n_user_images:
        lines.append(f"| **Images** | {n_user_images} user-attached image(s) — NOT visible to the analyzer |")
    if version:  lines.append(f"| **Claude Code** | {version} |")
    if session_ids:
        lines.append(f"| **Session{'s' if len(session_ids) > 1 else ''}** | "
                     + ", ".join(f"`{s}`" for s in session_ids) + " |")
    if len(source_files) > 1:
        lines.append(f"| **Source files** | {', '.join(source_files)} |")
    lines.append(f"| **Leaf UUID** | `{leaf_uuid}` |")
    lines += ["", "---", ""]

    for e in chain:
        rendered = render_entry(
            e, truncate_chars=opts.truncate, include_thinking=opts.include_thinking,
            tool_results=tool_results, skip_sidechains=opts.no_sidechains,
        )
        if rendered:
            lines += [rendered, "", "---", ""]
    return "\n".join(lines)


def process_project(project_dir: Path, opts: RebuildOptions, since_dt: datetime | None) -> tuple[int, int]:
    all_entries = load_project_entries(project_dir)
    if not all_entries:
        return 0, 0
    by_uuid, summaries = index_entries(all_entries)
    if not by_uuid:
        return 0, 0

    children_of = build_children_map(by_uuid)
    roots = find_roots(by_uuid)
    out_dir = opts.output / project_dir.name
    written = skipped = 0
    used_filenames: dict[str, int] = defaultdict(int)

    def root_latest_ts(root_uuid: str) -> datetime:
        _, leaves = find_descendants(root_uuid, children_of)
        latest = None
        for leaf in leaves:
            ts = parse_ts(by_uuid[leaf].get("timestamp"))
            if ts and (latest is None or ts > latest):
                latest = ts
        return latest or datetime.min.replace(tzinfo=timezone.utc)

    for root_uuid in sorted(roots, key=root_latest_ts, reverse=True):
        _, leaves = find_descendants(root_uuid, children_of)
        if not leaves:
            skipped += 1
            continue
        target_leaves = leaves if opts.include_forks else [pick_canonical_leaf(leaves, by_uuid)]

        for leaf_uuid in target_leaves:
            chain = walk_chain(leaf_uuid, by_uuid)
            if not chain:
                skipped += 1
                continue
            summary = find_summary_for_chain(chain, summaries)
            if opts.only_summarized and not summary:
                skipped += 1
                continue
            if since_dt:
                cts = [t for t in (parse_ts(e.get("timestamp")) for e in chain) if t]
                latest = max(cts, default=None)
                if not latest or latest < since_dt:
                    skipped += 1
                    continue

            title = derive_title(chain, summary, leaf_uuid)
            first_ts = next((parse_ts(e.get("timestamp")) for e in chain
                             if parse_ts(e.get("timestamp"))), None)
            date_str = first_ts.strftime("%Y-%m-%d") if first_ts else None
            filename = make_filename(date_str, title, leaf_uuid, opts.no_date_prefix)
            if used_filenames[filename] > 0:
                stem, _, ext = filename.rpartition(".")
                filename = f"{stem} ({leaf_uuid[:6]}).{ext}"
            used_filenames[filename] += 1

            md = render_conversation(chain, title, leaf_uuid, opts)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / filename).write_text(md, encoding="utf-8")
            if not opts.quiet:
                print(f"   - {filename}")
            written += 1

    return written, skipped


def rebuild_all(opts: RebuildOptions) -> int:
    """Run the rebuild. Returns the number of conversations written."""
    since_dt = parse_since(opts.since)
    source = opts.source.expanduser()
    opts.output = opts.output.expanduser()

    if not source.exists():
        raise SystemExit(f"Source directory not found: {source}")

    if not opts.quiet:
        print(f"Rebuilding transcripts")
        print(f"  source: {source}")
        print(f"  output: {opts.output}")
        if since_dt:
            print(f"  filter: conversations active on/after {since_dt.date()}")
        print()

    total_written = total_skipped = 0
    for project_dir in sorted(p for p in source.iterdir() if p.is_dir()):
        if not any(project_dir.glob("*.jsonl")):
            continue
        if not opts.quiet:
            print(f"[project] {project_dir_to_path(project_dir.name)}")
        w, s = process_project(project_dir, opts, since_dt)
        total_written += w
        total_skipped += s

    if not opts.quiet:
        print()
        print(f"Rebuilt {total_written} conversations ({total_skipped} skipped).")
    return total_written
