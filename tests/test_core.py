"""Unit tests for ccanalyzer's pure logic (no network).

Covers the transcript classification, JSON extraction/validation, CSV
flattening, the temperature-drop wrapper, and the report aggregation — the
parts most likely to regress.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from ccanalyzer import analyze as A
from ccanalyzer import report as R
from ccanalyzer.rebuild import (
    IMAGE_PLACEHOLDER,
    RebuildOptions,
    classify_user_body,
    rebuild_all,
)


# ---------- rebuild: user-turn classification ----------

@pytest.mark.parametrize("body,entry,kind,contains", [
    ("Refactor loader.py to async", {}, "user", "Refactor"),
    ("Stop hook feedback:\n[bash check.sh] passed", {}, "system", "Stop hook"),
    ("<local-command-stdout>Set model to opus</local-command-stdout>", {}, "system", "local-command"),
    ("This session is being continued from a previous conversation.", {}, "system", "continued"),
    ("<command-name>/model</command-name><command-args>opus</command-args>", {}, "system", "/model"),
    ("<command-name>/code-review</command-name><command-args>MR-1</command-args>", {}, "user", "/code-review MR-1"),
    ("anything", {"isMeta": True}, "system", "anything"),
])
def test_classify_user_body(body, entry, kind, contains):
    got_kind, cleaned = classify_user_body(body, entry)
    assert got_kind == kind
    assert contains in cleaned


def test_rebuild_end_to_end_marks_system_and_images():
    src = Path(tempfile.mkdtemp())
    proj = src / "-Users-x-repo"
    proj.mkdir()
    entries = [
        {"uuid": "u1", "parentUuid": None, "type": "user", "sessionId": "s",
         "timestamp": "2026-06-12T10:00:00Z", "cwd": "/Users/x/repo",
         "message": {"role": "user", "content": "Add a retry to the client"}},
        {"uuid": "a1", "parentUuid": "u1", "type": "assistant", "timestamp": "2026-06-12T10:00:05Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
        {"uuid": "u2", "parentUuid": "a1", "type": "user", "timestamp": "2026-06-12T10:01:00Z",
         "message": {"role": "user", "content": "Stop hook feedback:\n[bash test.sh] ok"}},
        {"uuid": "u3", "parentUuid": "u2", "type": "user", "timestamp": "2026-06-12T10:02:00Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "see this"},
                                                  {"type": "image", "source": {}}]}},
    ]
    with (proj / "s.jsonl").open("w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    out = Path(tempfile.mkdtemp())
    rebuild_all(RebuildOptions(source=src, output=out, quiet=True))
    md = next(out.rglob("*.md")).read_text()

    assert md.count("### [USER]") == 2          # the real prompt + the image turn
    assert "### [SYSTEM]" in md                  # the stop-hook turn, not scored
    assert IMAGE_PLACEHOLDER in md               # image rendered as a placeholder
    assert "user-attached image(s)" in md        # flagged in metadata


# ---------- analyze: JSON extraction ----------

def test_extract_json_fenced_and_prose():
    assert A.extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert A.extract_json('Sure! {"a": 2} done') == {"a": 2}


def test_extract_json_raises_on_garbage():
    with pytest.raises((ValueError, json.JSONDecodeError)):
        A.extract_json("no json here")


# ---------- analyze: validation/normalization ----------

def test_validate_clamps_and_flags():
    analysis = {
        "conversation_type": "NONSENSE",
        "interaction_mode": "INTERACTIVE",
        "messages": [{"index": 1, "reason": "BOGUS", "quality": {"score": 9, "category": "AMAZING"}}],
        "metrics": {k: {"score": 99} for k in A.METRIC_KEYS},
        "task_outcome": {"outcome": "DONE"},
    }
    warnings = A.validate_and_normalize(analysis)
    assert analysis["metrics"]["efficiency"]["score"] == 10     # clamped 1..10
    assert analysis["messages"][0]["quality"]["score"] == 5     # clamped 1..5
    assert any("conversation_type" in w for w in warnings)
    assert any("reason" in w for w in warnings)
    assert any("category" in w for w in warnings)


def test_validate_passes_clean_null_scores():
    analysis = {
        "conversation_type": "CODE_FEATURE", "interaction_mode": "INTERACTIVE",
        "messages": [{"index": 1, "reason": "INITIAL_REQUEST",
                      "quality": {"score": 3, "category": "ADEQUATE"}}],
        "metrics": {k: {"score": None} for k in A.METRIC_KEYS},
        "task_outcome": {"outcome": "COMPLETED"},
    }
    assert A.validate_and_normalize(analysis) == []


# ---------- analyze: CSV flattening ----------

def test_flatten_for_csv_columns_and_project_decode():
    analysis = {
        "conversation_type": "CODE_DEBUGGING", "interaction_mode": "INTERACTIVE",
        "messages": [{"reason": "INITIAL_REQUEST", "quality": {"score": 4}},
                     {"reason": "APPROVAL", "quality": {"score": 5}}],
        "metrics": {k: {"score": 6} for k in A.METRIC_KEYS},
        "task_outcome": {"outcome": "COMPLETED"}, "overall": {"summary": "s"},
    }
    row = A.flatten_for_csv(analysis, "-Users-x-myrepo/2026-06-07 - foo.md", developer="dev@x.io")
    assert row["developer"] == "dev@x.io"
    assert row["project"] == "/Users/x/myrepo"
    assert row["conversation"] == "2026-06-07 - foo.md"
    assert row["avg_message_quality"] == 4.5
    assert row["task_handling"] == 6


# ---------- analyze: temperature-drop wrapper ----------

def test_create_message_drops_temperature_when_rejected():
    class FakeMessages:
        def __init__(self):
            self.calls = []

        def create(self, **kw):
            self.calls.append(dict(kw))
            if "temperature" in kw:
                raise Exception("Error 400: `temperature` is deprecated for this model.")
            return "ok"

    class FakeClient:
        def __init__(self):
            self.messages = FakeMessages()

    A._TEMP_UNSUPPORTED.discard("m-1")
    c = FakeClient()
    assert A.create_message(c, model="m-1", temperature=0.0, messages=[]) == "ok"
    assert len(c.messages.calls) == 2                     # retried without temperature
    assert "temperature" not in c.messages.calls[1]
    # Second logical call should skip temperature up front (no wasted 400).
    A.create_message(c, model="m-1", temperature=0.0, messages=[])
    assert len(c.messages.calls) == 3


def test_is_transient():
    assert A._is_transient(TimeoutError()) is True
    assert A._is_transient(ConnectionError()) is True
    assert A._is_transient(ValueError("parse")) is False


# ---------- report: aggregation + digest ----------

def _row(**kw):
    base = {
        "conversation_type": "CODE_FEATURE", "interaction_mode": "INTERACTIVE",
        "messages": [], "metrics": {}, "task_outcome": {"outcome": "COMPLETED"},
        "overall": {}, "_source_file": "p/conv.md",
    }
    base.update(kw)
    return base


def test_compute_aggregates_basic():
    rows = [
        _row(metrics={"task_handling": {"score": 8}, "flow_compliance": {"score": 3}},
             messages=[{"reason": "INITIAL_REQUEST", "quality": {"score": 3, "category": "ADEQUATE"}},
                       {"reason": "APPROVAL", "quality": {"score": 5, "category": "EXCELLENT"}}]),
        _row(metrics={"task_handling": {"score": 6}, "flow_compliance": {"score": None}},
             messages=[{"reason": "INITIAL_REQUEST", "quality": {"score": 4, "category": "GOOD"}}]),
    ]
    agg = R.compute_aggregates(rows)
    assert agg["n_conversations"] == 2
    assert agg["metric_stats"]["task_handling"]["mean"] == 7.0
    assert agg["flow"]["applied_to"] == 1          # only one had a non-null flow score
    assert agg["flow"]["skipped_low"] == 1         # and it was <= 4
    # quality_by_reason: INITIAL_REQUEST mean = (3+4)/2 = 3.5
    assert agg["quality_by_reason"]["INITIAL_REQUEST"]["mean"] == 3.5


def test_build_digest_includes_rewrites():
    rows = [_row(
        overall={"key_weaknesses": ["vague opener"], "actionable_feedback": "name the file"},
        messages=[{"reason": "INITIAL_REQUEST", "preview": "fix the thing",
                   "quality": {"score": 2, "suggested_improvement": "fix load() in api.py"}}],
    )]
    digest = R.build_digest(rows)
    assert "prompt rewrites:" in digest
    assert "fix the thing" in digest          # what they wrote
    assert "fix load() in api.py" in digest   # the stronger version
    assert "name the file" in digest          # coach's advice carried through
