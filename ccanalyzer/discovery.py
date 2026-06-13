"""
Discover Claude Code skills and slash-commands so the analyzer knows what was
available to developers.

Skills   : <scope>/.claude/skills/<name>/SKILL.md   (YAML frontmatter: name, description)
Commands : <scope>/.claude/commands/<name>.md       (optional frontmatter: description)

Scopes scanned (both, deduplicated by name; project overrides personal):
  - personal: ~/.claude/...
  - project : <project>/.claude/...   (one or more --project paths)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Skill:
    name: str
    description: str
    scope: str          # "personal" or "project"
    path: Path


@dataclass
class Command:
    name: str           # the slash command, e.g. "test-summary" -> /test-summary
    description: str
    scope: str
    path: Path


@dataclass
class Discovery:
    skills: list[Skill] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Minimal YAML frontmatter parser for flat key: value pairs (no deps)."""
    m = _FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if not m:
        return {}
    fields: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" not in line or line.strip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            fields[key] = value
    return fields


def _first_paragraph(text: str) -> str:
    body = _FRONTMATTER_RE.sub("", text.lstrip("\ufeff"), count=1).strip()
    for para in body.split("\n\n"):
        cleaned = para.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:300]
    return ""


def _discover_skills(claude_dir: Path, scope: str) -> list[Skill]:
    skills_dir = claude_dir / "skills"
    if not skills_dir.is_dir():
        return []
    found: list[Skill] = []
    for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        # SKILL.md is canonical; accept skill.md case-insensitively too.
        md = next((c for c in (skill_dir / "SKILL.md", skill_dir / "skill.md") if c.exists()), None)
        if not md:
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        fm = _parse_frontmatter(text)
        name = fm.get("name") or skill_dir.name
        description = fm.get("description") or _first_paragraph(text) or "(no description)"
        found.append(Skill(name=name, description=description, scope=scope, path=md))
    return found


def _discover_commands(claude_dir: Path, scope: str) -> list[Command]:
    commands_dir = claude_dir / "commands"
    if not commands_dir.is_dir():
        return []
    found: list[Command] = []
    # Commands can be nested (namespaces); rglob picks those up too.
    for md in sorted(commands_dir.rglob("*.md")):
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        fm = _parse_frontmatter(text)
        rel = md.relative_to(commands_dir).with_suffix("")
        name = str(rel).replace("\\", "/")  # namespaced commands use "/"
        description = fm.get("description") or _first_paragraph(text) or "(no description)"
        found.append(Command(name=name, description=description, scope=scope, path=md))
    return found


def discover(project_dirs: list[Path] | None = None,
             home: Path | None = None) -> Discovery:
    """Discover skills and commands across personal + project scopes."""
    home = home or Path.home()
    project_dirs = project_dirs or []

    skills_by_name: dict[str, Skill] = {}
    commands_by_name: dict[str, Command] = {}

    # Personal scope first; project scope overrides on name collision.
    scopes: list[tuple[Path, str]] = [(home / ".claude", "personal")]
    for pd in project_dirs:
        scopes.append((pd.expanduser() / ".claude", "project"))

    for claude_dir, scope in scopes:
        if not claude_dir.is_dir():
            continue
        for s in _discover_skills(claude_dir, scope):
            skills_by_name[s.name] = s
        for c in _discover_commands(claude_dir, scope):
            commands_by_name[c.name] = c

    return Discovery(
        skills=sorted(skills_by_name.values(), key=lambda s: s.name.lower()),
        commands=sorted(commands_by_name.values(), key=lambda c: c.name.lower()),
    )


def infer_project_dirs_from_transcripts(transcript_root: Path) -> list[Path]:
    """Best-effort: read the cwd from rebuilt transcripts to find real project paths.

    The rebuilt Markdown header contains a line like:  | **Project** | `/path/to/repo` |
    We collect distinct existing cwd paths so we can scan their .claude/ dirs.
    """
    cwds: set[Path] = set()
    pat = re.compile(r"\|\s*\*\*Project\*\*\s*\|\s*`([^`]+)`")
    if not transcript_root.exists():
        return []
    for md in transcript_root.rglob("*.md"):
        try:
            head = md.read_text(encoding="utf-8", errors="replace")[:2000]
        except Exception:
            continue
        m = pat.search(head)
        if m:
            p = Path(m.group(1)).expanduser()
            if p.is_dir():
                cwds.add(p)
    return sorted(cwds)


def render_skills_block(disc: Discovery) -> str:
    """Render the available skills + commands as Markdown for prompt injection."""
    lines: list[str] = []
    if disc.skills:
        lines.append("Skills available to developers (auto-loaded by Claude Code when relevant):")
        for s in disc.skills:
            scope_tag = "" if s.scope == "personal" else " [project]"
            lines.append(f"- **{s.name}**{scope_tag}: {s.description}")
    else:
        lines.append("No skills were discovered in the personal or project `.claude/skills` directories.")

    if disc.commands:
        lines.append("")
        lines.append("Slash commands available to developers:")
        for c in disc.commands:
            scope_tag = "" if c.scope == "personal" else " [project]"
            lines.append(f"- **/{c.name}**{scope_tag}: {c.description}")
    return "\n".join(lines)
