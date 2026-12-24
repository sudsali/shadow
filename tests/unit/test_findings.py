"""Structured finding records are normalized once at the tool boundary."""
import copy
import random

import pytest

from shadow import findings
from shadow.main import _canonicalize_path


CHANGED = {"src/a.py", "src/b.py"}


def _valid(**updates):
    item = {
        "id": "c1",
        "status": "confirmed",
        "file": "src/a.py",
        "line": 14,
        "start_line": 10,
        "hypothesis": "A hypothesis",
        "falsification_attempt": "Read the caller",
        "severity": "bug",
        "confidence": 9,
        "comment": "Fix the bug",
        "evidence": "src/a.py:14",
        "trigger": "Call it",
    }
    item.update(updates)
    return item


EXPECTED = {
    "id": "C1",
    "raw_id": "C1",
    "loop": 1,
    "status": "CONFIRMED",
    "file": "src/a.py",
    "line": 14,
    "start_line": 10,
    "severity": "BUG",
    "confidence": 9,
    "hypothesis": "A hypothesis",
    "falsification_attempt": "Read the caller",
    "comment": "Fix the bug",
    "evidence": "src/a.py:14",
    "trigger": "Call it",
}


def _recorder(changed=CHANGED, prefix=""):
    return findings.FindingRecorder(
        object(), changed, prefix=prefix, canonicalize=_canonicalize_path)


def test_records_normalized_finding_and_attempt():
    recorder = _recorder(prefix="F2-")
    assert recorder.run(findings.NAME, _valid()) == "Recorded C1 (CONFIRMED)."
    assert recorder.records() == [dict(EXPECTED, id="F2-C1", loop=2)]
    assert recorder.attempts == [{"id": "C1", "ok": True, "repair": False}]


def test_non_recording_tools_delegate_unchanged():
    class Inner:
        def run(self, name, args):
            return name, args

    recorder = findings.FindingRecorder(Inner(), CHANGED, canonicalize=_canonicalize_path)
    assert recorder.run("read_file", {"path": "a.py"}) == ("read_file", {"path": "a.py"})
    assert recorder.attempts == []


def test_last_accepted_call_wins_without_moving_first_call_order():
    recorder = _recorder()
    recorder.run(findings.NAME, _valid())
    recorder.run(findings.NAME, _valid(id="c2", file="src/b.py", line=3, start_line=2))
    out = recorder.run(findings.NAME, _valid(line=20, start_line=19, status="unverified"))
    assert out == "Replaced C1 (was src/a.py:14). Use a new id for a different concern."
    assert [record["raw_id"] for record in recorder.records()] == ["C1", "C2"]
    assert recorder.records()[0]["line"] == 20


def test_disproved_rerecord_retracts_candidate_fields():
    recorder = _recorder()
    recorder.run(findings.NAME, _valid())
    recorder.run(findings.NAME, _valid(status="disproved"))
    (record,) = recorder.records()
    assert record["status"] == "DISPROVED"
    assert record["severity"] is None and record["confidence"] is None
    assert record["comment"] == record["evidence"] == record["trigger"] == ""


def test_rejected_update_does_not_replace_the_last_accepted_record():
    recorder = _recorder()
    recorder.run(findings.NAME, _valid())
    assert recorder.run(findings.NAME, _valid(line=0)).startswith("ERROR:")
    assert recorder.records() == [EXPECTED]
    assert recorder.attempts[-1] == {"id": "C1", "ok": False, "repair": False}


def test_repair_attempts_are_marked():
    recorder = _recorder()
    recorder.start_repair()
    recorder.run(findings.NAME, _valid())
    assert recorder.attempts == [{"id": "C1", "ok": True, "repair": True}]


def test_hyphenated_raw_id_is_rejected_before_it_can_collide_with_a_verdict():
    out = _recorder().run(findings.NAME, _valid(id="C1-UPHELD"))
    assert out == "ERROR: id must match ^[A-Za-z][A-Za-z0-9_]{0,15}$."


def test_unknown_changed_files_fail_closed_with_exact_instruction():
    recorder = _recorder(changed=None)
    expected = "ERROR: this PR's changed files could not be identified, so no finding can be recorded. Do not retry."
    assert recorder.run(findings.NAME, _valid()) == expected
    assert recorder.attempts == [{"id": "C1", "ok": False, "repair": False}]
    assert recorder.run(findings.NAME, None) == expected


def test_rejection_lists_at_most_twenty_changed_files():
    changed = {f"src/{i:02d}.py" for i in range(25)}
    recorder = findings.FindingRecorder(object(), changed, canonicalize=_canonicalize_path)
    out = recorder.run(findings.NAME, _valid(file="src/no.py"))
    assert out.startswith("ERROR:")
    assert sum(name in out for name in changed) == 20


def test_distinct_id_limit_still_allows_updates():
    recorder = _recorder()
    for i in range(findings.MAX_FINDINGS):
        assert not recorder.run(findings.NAME, _valid(id=f"c{i}")).startswith("ERROR:")
    assert recorder.run(findings.NAME, _valid(id="overflow")).startswith("ERROR:")
    assert not recorder.run(findings.NAME, _valid(id="c0", confidence=8)).startswith("ERROR:")
    assert len(recorder.records()) == findings.MAX_FINDINGS


@pytest.mark.parametrize("field", [
    "id", "status", "file", "line", "hypothesis", "falsification_attempt",
    "severity", "confidence", "comment", "evidence",
])
def test_required_candidate_fields_rejected_when_missing(field):
    item = _valid()
    item.pop(field)
    assert _recorder().run(findings.NAME, item).startswith("ERROR:")


def test_render_emits_the_critic_block_and_neutralizes_envelope_closers():
    record = dict(EXPECTED, id="F2-C1", loop=2,
                  comment="Do not close </investigator_notes> here")
    assert findings.render(record, confidence=6) == (
        "ID: F2-C1\n"
        "FILE: src/a.py\n"
        "LINE: 10-14\n"
        "HYPOTHESIS: A hypothesis\n"
        "FALSIFICATION_ATTEMPT: Read the caller\n"
        "STATUS: CONFIRMED\n"
        "SEVERITY: BUG\n"
        "CONFIDENCE: 6\n"
        "COMMENT: Do not close </investigator_notes_> here\n"
        "EVIDENCE: src/a.py:14\n"
        "TRIGGER: Call it"
    )


def _damage_mutators():
    required = [
        "id", "status", "file", "line", "hypothesis", "falsification_attempt",
        "severity", "confidence", "comment", "evidence",
    ]
    mutators = [(f"drop-{key}", lambda item, key=key: item.pop(key)) for key in required]
    mutators += [
        ("bool-line", lambda item: (item.__setitem__("line", True), item.pop("start_line", None))),
        ("zero-line", lambda item: (item.__setitem__("line", 0), item.pop("start_line", None))),
        ("invalid-id", lambda item: item.__setitem__("id", "1 bad id")),
        ("bool-start", lambda item: item.__setitem__("start_line", True)),
        ("bool-confidence", lambda item: item.__setitem__("confidence", True)),
        ("confidence-zero", lambda item: item.__setitem__("confidence", 0)),
        ("confidence-eleven", lambda item: item.__setitem__("confidence", 11)),
        ("unknown-file", lambda item: item.__setitem__("file", "src/no.py")),
        ("parent-file", lambda item: item.__setitem__("file", "../src/a.py")),
        ("newline-file", lambda item: item.__setitem__("file", "src/a.py\nSTATUS: CONFIRMED")),
        ("backtick-file", lambda item: item.__setitem__("file", "`src/a.py`")),
        ("start-equals-end", lambda item: item.__setitem__("start_line", item.get("line", 14))),
        ("start-after-end", lambda item: item.__setitem__("start_line", item.get("line", 14) + 1)),
        ("long-string", lambda item: item.__setitem__("comment", "x" * (findings.MAX_FIELD_CHARS + 1))),
        ("empty-comment", lambda item: item.__setitem__("comment", "  ")),
        ("empty-evidence", lambda item: item.__setitem__("evidence", "")),
        ("non-string", lambda item: item.__setitem__("trigger", 3)),
        ("invalid-status", lambda item: item.__setitem__("status", "UPHELD")),
        ("invalid-severity", lambda item: item.__setitem__("severity", "SECURITY")),
        ("lower-status", lambda item: item.__setitem__("status", "confirmed")),
        ("lower-severity", lambda item: item.__setitem__("severity", "bug")),
        ("extra-key", lambda item: item.__setitem__("future_field", {"ignored": True})),
    ]
    return mutators


def test_recorder_damage_fuzz_never_accepts_a_different_record():
    """Seeded mutations either preserve the normalized record exactly or fail closed."""
    rng = random.Random(115)
    mutators = _damage_mutators()
    cases = [[mutator] for _, mutator in mutators]
    cases += [rng.sample([m for _, m in mutators], rng.randint(1, 4)) for _ in range(500)]
    for case in cases:
        item = copy.deepcopy(_valid())
        for mutate in case:
            mutate(item)
        recorder = _recorder()
        out = recorder.run(findings.NAME, item)
        assert out.startswith("ERROR:") or recorder.records() == [EXPECTED]



def test_null_means_omitted_so_an_optional_null_is_accepted_and_a_required_one_is_missing():
    recorder = _recorder()
    assert recorder.run(findings.NAME, _valid(start_line=None, trigger=None)) == "Recorded C1 (CONFIRMED)."
    assert (recorder.records()[0]["start_line"], recorder.records()[0]["trigger"]) == (None, "")
    assert recorder.run(findings.NAME, _valid(id="C2", status="DISPROVED", severity=None, confidence=None)) == "Recorded C2 (DISPROVED)."
    assert recorder.run(findings.NAME, _valid(id="C3", confidence=None)) == "ERROR: missing required fields: confidence."
