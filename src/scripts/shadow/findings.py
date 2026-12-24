"""Structured Investigator findings: the record_finding tool, its validation and the block the Critic reads."""
import re

from .untrusted import neutralize_struct_tags

NAME = "record_finding"
MAX_FINDINGS = 40
MAX_FIELD_CHARS = 4_000

SPEC = {"toolSpec": {
    "name": NAME,
    "description": (
        "Record one investigated hypothesis. This is the only way a finding reaches the Critic and the review: "
        "findings written as text are not read. Call it once per hypothesis, DISPROVED ones too, as soon as the "
        "evidence is decisive, and call it again with the same id to update. Calls do not count against the tool "
        "budget and still work after it is exhausted. Put them in the same turn as other tool calls. An ERROR "
        "result means nothing was recorded: fix the fields and call again."),
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": (
                "Short id that starts with a letter and contains only letters, digits, and underscores, up to 16 "
                "characters, e.g. C1. Reuse it to update the finding.")},
            "status": {"type": "string", "enum": ["CONFIRMED", "DISPROVED", "UNVERIFIED"]},
            "file": {"type": "string", "description": "Repo-relative path of a file this PR changes."},
            "line": {"type": "integer", "description": "Right-side diff line, the last line of a range."},
            "start_line": {"type": "integer", "description": "First line of a multi-line range. Omit for one line."},
            "hypothesis": {"type": "string"},
            "falsification_attempt": {"type": "string", "description": "What was searched and read, with cited lines."},
            "severity": {"type": "string", "enum": ["BUG", "EDGE_CASE", "MISSING_TEST", "DESIGN", "NIT"],
                         "description": "Required unless DISPROVED."},
            "confidence": {"type": "integer", "description": "1 to 10. Required unless DISPROVED."},
            "comment": {"type": "string", "description": "Required unless DISPROVED: what is wrong and what should change."},
            "evidence": {"type": "string",
                         "description": "Required unless DISPROVED: lines read, or (none reachable within budget)."},
            "trigger": {"type": "string", "description": "Concrete failing scenario for BUG or EDGE_CASE."},
        },
        "required": ["id", "status", "file", "line", "hypothesis", "falsification_attempt"]}}}}


def declares_structured(template):
    """True when the resolved Investigator prompt tells the model to use record_finding."""
    return NAME in (template or "")


_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,15}$")
_STATUSES = frozenset(SPEC["toolSpec"]["inputSchema"]["json"]["properties"]["status"]["enum"])
_SEVERITIES = frozenset(SPEC["toolSpec"]["inputSchema"]["json"]["properties"]["severity"]["enum"])
_STRING_FIELDS = frozenset({
    "id", "status", "file", "hypothesis", "falsification_attempt",
    "severity", "comment", "evidence", "trigger",
})
_REQUIRED = ("id", "status", "file", "line", "hypothesis", "falsification_attempt")
_CANDIDATE_REQUIRED = ("severity", "confidence", "comment", "evidence")


class FindingRecorder:
    """Validate Investigator findings and retain the last accepted call per ID."""
    records_findings = True

    def __init__(self, inner, changed_files, prefix="", canonicalize=None):
        self._inner = inner
        self._changed_files = None if changed_files is None else set(changed_files)
        self._prefix = prefix
        self._canonicalize = canonicalize or (lambda path: path if isinstance(path, str) else "")
        match = re.fullmatch(r"F([1-9][0-9]*)-", prefix)
        self._loop = int(match.group(1)) if match else 1
        self._records = {}
        self._repair = False
        self.attempts = []

    def run(self, name, args):
        if name != NAME:
            return self._inner.run(name, args)

        raw_id = args.get("id") if isinstance(args, dict) else None
        attempt_id = raw_id.upper() if isinstance(raw_id, str) and _ID_RE.fullmatch(raw_id) else None

        def reject(message):
            self.attempts.append({"id": attempt_id, "ok": False, "repair": self._repair})
            return f"ERROR: {message}"

        if self._changed_files is None:
            return reject("this PR's changed files could not be identified, so no finding can be recorded. Do not retry.")
        if not isinstance(args, dict):
            return reject("record_finding input must be an object.")
        args = {k: v for k, v in args.items() if v is not None}  # models send null for a field they mean to omit
        missing = [field for field in _REQUIRED if field not in args]
        if missing:
            return reject("missing required fields: " + ", ".join(missing) + ".")
        if attempt_id is None:
            return reject("id must match ^[A-Za-z][A-Za-z0-9_]{0,15}$.")
        for field in _STRING_FIELDS:
            if field not in args:
                continue
            if not isinstance(args[field], str):
                return reject(f"{field} must be a string.")
            if len(args[field]) > MAX_FIELD_CHARS:
                return reject(f"{field} exceeds {MAX_FIELD_CHARS} characters.")

        status = args["status"].upper()
        if status not in _STATUSES:
            return reject("status must be one of: " + ", ".join(sorted(_STATUSES)) + ".")
        severity = args.get("severity")
        if severity is not None:
            if not isinstance(severity, str) or severity.upper() not in _SEVERITIES:
                return reject("severity must be one of: " + ", ".join(sorted(_SEVERITIES)) + ".")
            severity = severity.upper()

        line = args["line"]
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            return reject("line must be an integer of at least 1.")
        start_line = args.get("start_line")
        if "start_line" in args and (
                not isinstance(start_line, int) or isinstance(start_line, bool)
                or start_line < 1 or start_line >= line):
            return reject("start_line must be an integer from 1 through line - 1.")

        path = self._canonicalize(args["file"])
        if not path or path not in self._changed_files:
            choices = ", ".join(sorted(self._changed_files)[:20]) or "(none)"
            return reject(f"file must name a changed file. Changed files: {choices}.")

        if status != "DISPROVED":
            missing = [field for field in _CANDIDATE_REQUIRED if field not in args]
            if missing:
                return reject("missing required fields: " + ", ".join(missing) + ".")
            confidence = args["confidence"]
            if not isinstance(confidence, int) or isinstance(confidence, bool) or not 1 <= confidence <= 10:
                return reject("confidence must be an integer from 1 through 10.")
            if severity is None:
                return reject("severity is required unless status is DISPROVED.")
            for field in ("comment", "evidence"):
                if not isinstance(args[field], str) or not args[field].strip():
                    return reject(f"{field} must be a non-empty string.")
        else:
            confidence = None
            severity = None

        if attempt_id not in self._records and len(self._records) >= MAX_FINDINGS:
            return reject(f"at most {MAX_FINDINGS} distinct finding IDs may be recorded.")

        record = {
            "id": self._prefix + attempt_id,
            "raw_id": attempt_id,
            "loop": self._loop,
            "status": status,
            "file": path,
            "line": line,
            "start_line": start_line,
            "severity": severity,
            "confidence": confidence,
            "hypothesis": args["hypothesis"],
            "falsification_attempt": args["falsification_attempt"],
            "comment": args.get("comment", "") if status != "DISPROVED" else "",
            "evidence": args.get("evidence", "") if status != "DISPROVED" else "",
            "trigger": args.get("trigger", "") if status != "DISPROVED" else "",
        }
        old = self._records.get(attempt_id)
        self._records[attempt_id] = record
        self.attempts.append({"id": attempt_id, "ok": True, "repair": self._repair})
        if old and (old["file"], old["line"]) != (path, line):
            return f"Replaced {attempt_id} (was {old['file']}:{old['line']}). Use a new id for a different concern."
        return f"Recorded {attempt_id} ({status})."

    def records(self):
        return [dict(record) for record in self._records.values()]

    def start_repair(self):
        self._repair = True


def render(record, confidence=None):
    """Render one validated record in the block format the Critic already reads."""
    start, end = record.get("start_line"), record.get("line")
    line = f"{start}-{end}" if start is not None else str(end)
    effective_confidence = record.get("confidence") if confidence is None else confidence

    def text(field):
        value = record.get(field, "")
        return neutralize_struct_tags(value if isinstance(value, str) else "", openers=False)

    return "\n".join((
        f"ID: {record.get('id', '')}",
        f"FILE: {record.get('file', '')}",
        f"LINE: {line}",
        f"HYPOTHESIS: {text('hypothesis')}",
        f"FALSIFICATION_ATTEMPT: {text('falsification_attempt')}",
        f"STATUS: {record.get('status', '')}",
        f"SEVERITY: {record.get('severity') or ''}",
        f"CONFIDENCE: {effective_confidence if effective_confidence is not None else ''}",
        f"COMMENT: {text('comment')}",
        f"EVIDENCE: {text('evidence')}",
        f"TRIGGER: {text('trigger')}",
    ))
