"""Repo-reading tools for the PR review agent.

Tools return errors as text so the model can self-correct; path args are realpath-checked
against the repo root.
"""
import contextlib
import itertools
import logging
import os
import re
import signal
import threading
import time

logger = logging.getLogger("shadow")

# Per-call caps; the loop separately bounds total tool output.
_MAX_RESULT_CHARS = 50_000
_MAX_FILE_LINES_PER_CALL = 200
_MAX_GREP_RESULTS = 50
_MAX_FILES_FOR_CALLERS = 20
_MAX_FILES_LINE_SNIPPETS = 10
_MAX_LINES_PER_FILE = 5
_MAX_SNIPPET_CHARS = 200

# Larger files risk an OOM kill on the GHA runner.
_MAX_READ_FILE_BYTES = 5 * 1024 * 1024  # 5MB

# Files visited between deadline checks; checking every file costs more than the walk on small repos.
_DEADLINE_CHECK_INTERVAL = 100


def _deadline_exceeded(deadline):
    """True iff a monotonic deadline was given and has passed."""
    return deadline is not None and time.monotonic() > deadline


def _deadline_error(tool_name):
    """Deadline-exceeded error text, identical across tools."""
    return (
        f"ERROR: tool '{tool_name}' execution exceeded remaining wall-clock budget; "
        "concluding investigation with partial results"
    )

# Keep keys in sync with TOOL_SPECS names; an omitted tool is bounded only by AgentCaps.max_tool_calls.
DEFAULT_PER_TOOL_CALL_CAPS = {
    "grep_codebase": 50,
    "read_file": 30,
    "list_dir": 20,
    "find_callers": 20,
    "find_tests_for": 10,
}

TOOL_SPECS = [
    {
        "toolSpec": {
            "name": "grep_codebase",
            "description": (
                "Search for a regex pattern across the codebase. Returns matching "
                "lines as 'path:line:text'. Use to find references to a symbol, "
                "method, type parameter, or any specific identifier across files. "
                "If it returns an ERROR saying regex syntax is limited, retry with literal text; "
                "alternatives of literal text like foo|bar are allowed."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "pattern": {
                            "type": "string",
                            "description": "Regex pattern to search for. Use \\b for word boundaries on identifiers.",
                        },
                        "path_glob": {
                            "type": "string",
                            "description": (
                                "Optional scope. Accepts: empty (search all files of the "
                                "codebase's primary extension); an extension like '.scala' "
                                "or '.py'; or a repo-relative path to a single file or "
                                "directory INSIDE the configured source directory. Paths "
                                "outside the source dir (tests, docs, build artifacts) are "
                                "rejected — use empty scope plus a more specific pattern instead."
                            ),
                        },
                    },
                    "required": ["pattern"],
                },
            },
        },
    },
    {
        "toolSpec": {
            "name": "read_file",
            "description": (
                "Read a file (or a slice of it) from the BASE branch checkout, not "
                "the PR head: files and lines the PR adds or moves are missing or "
                "shifted here, so use the diff as the source for PR code. Returns "
                "content with line numbers prefixed. Max 200 lines per call — request a specific range for large files. Files larger "
                "than 5 MB are rejected; use grep_codebase to find lines and "
                "request a narrower range."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repo-relative path to the file (e.g., 'src/payments/charge.py').",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "First line to read (1-indexed). Defaults to 1.",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "Last line to read (inclusive). Use -1 for end of file. Defaults to start_line + 199.",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
    },
    {
        "toolSpec": {
            "name": "list_dir",
            "description": (
                "List files and subdirectories in a directory. Use to discover "
                "what files exist before reading."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repo-relative path to a directory.",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
    },
    {
        "toolSpec": {
            "name": "find_callers",
            "description": (
                "Find files that reference a class, trait, object, or method "
                "name. Returns files ranked by reference count, each with the "
                "specific line numbers and matching-line snippets. Use when "
                "changing a type signature to discover impacted callers; the "
                "inlined snippets often surface enough context to decide "
                "whether a follow-up read_file is needed."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "symbol": {
                            "type": "string",
                            "description": "Symbol name (case-sensitive). Must be a single bare identifier matching `[A-Za-z_][A-Za-z0-9_]*` — no dots, colons, generics, hyphens, or namespace prefixes. Use grep_codebase for qualified names.",
                        },
                    },
                    "required": ["symbol"],
                },
            },
        },
    },
    {
        "toolSpec": {
            "name": "find_tests_for",
            "description": (
                "Find test files that exercise a given source file or symbol. "
                "Returns paths to test files in the repository's configured "
                "test directory (e.g. src/test/, tests/, or test/ depending "
                "on the project's convention)."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Either a repo-relative source path (e.g., 'src/payments/charge.py') or a symbol name.",
                        },
                    },
                    "required": ["target"],
                },
            },
        },
    },
]


def _truncate(text):
    if len(text) <= _MAX_RESULT_CHARS:
        return text
    return text[:_MAX_RESULT_CHARS] + (
        f"\n... [truncated at {_MAX_RESULT_CHARS} chars; "
        "ask for specific path or line range to see more]"
    )


def _safe_repo_path(repo_root, rel_path):
    """Return (realpath, "") for a path inside repo_root, else (None, error_message)."""
    if not rel_path or not isinstance(rel_path, str):
        return None, "ERROR: path must be a non-empty string"
    if "\x00" in rel_path:
        return None, "ERROR: path contains NUL byte"
    if rel_path.startswith("/") or ".." in rel_path.split("/"):
        return None, f"ERROR: path '{rel_path}' must be repo-relative without '..' segments"
    real_root = os.path.realpath(repo_root)
    candidate = os.path.realpath(os.path.join(real_root, rel_path))
    if not _is_inside(real_root, candidate):
        return None, f"ERROR: path '{rel_path}' resolves outside repo root"
    return candidate, ""


def _infer_test_dir(repo_root, src_dir, configured_test_dir=""):
    """Return the in-repo test dir realpath, or None.

    Tries configured_test_dir, then src_dir with src/main -> src/test, then src/test, tests, test.
    """
    real_root = os.path.realpath(repo_root)

    def _try(rel):
        candidate = os.path.realpath(os.path.join(repo_root, rel))
        if os.path.isdir(candidate) and _is_inside(real_root, candidate):
            return candidate
        return None

    if configured_test_dir:
        result = _try(configured_test_dir)
        if result:
            return result

    if "src/main" in src_dir:
        result = _try(src_dir.replace("src/main", "src/test", 1))
        if result:
            return result

    for fallback in ("src/test", "tests", "test"):
        result = _try(fallback)
        if result:
            return result
    return None


# Any repeated group, e.g. (a+)+ or (a|aa)*, can backtrack exponentially. grep patterns rarely need one.
_REDOS_PATTERN = re.compile(r"\)[*+{]")
# Backstop for polynomial patterns like a*a*a*b where the timer below is unavailable (no setitimer).
_MAX_GREP_LINE_CHARS = 1000
# Per-file and per-call regex time; a few stars like .*.*.*.*Z already take seconds on one short line.
_GREP_FILE_SECONDS = 1.0
_GREP_CALL_SECONDS = 30.0
# Off the main thread no timer can stop a slow match, so only syntax that cannot backtrack may run;
# alternatives of literal text (foo|bar) cost at most their summed length per position, so they may.
_BACKTRACKING_SYNTAX = re.compile(r"[()*+?{]")


class _RegexTimeout(Exception):
    pass


@contextlib.contextmanager
def _regex_time_limit(seconds):
    """Raise _RegexTimeout after `seconds`; sre polls for signals mid-match, but only the main thread gets them."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
        yield
        return

    def _raise(signum, frame):
        raise _RegexTimeout()

    previous = signal.signal(signal.SIGALRM, _raise)
    started = time.monotonic()
    old_delay, old_interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if old_delay:
            signal.setitimer(signal.ITIMER_REAL,
                             max(old_delay - (time.monotonic() - started), 0.001), old_interval)


def _unreadable(path):
    """True for files read_file would reject, binary files (an empty file_ext makes every file a candidate), or any that cannot be opened."""
    try:
        if os.path.getsize(path) > _MAX_READ_FILE_BYTES:
            return True
        with open(path, "rb") as f:
            return b"\x00" in f.read(1024)
    except OSError:
        return True


def _file_matches(regex, path, rel, limit, budget):
    """Return up to `limit` matches from one file, charging elapsed time to budget[0]."""
    if budget[0] <= 0:
        raise _RegexTimeout()
    out = []
    started = time.monotonic()
    try:
        with _regex_time_limit(min(_GREP_FILE_SECONDS, budget[0])):
            with open(path, encoding="utf-8", errors="ignore") as f:
                for lineno, line in enumerate(f, 1):
                    if len(line) <= _MAX_GREP_LINE_CHARS and regex.search(line):
                        out.append(f"{rel}:{lineno}:{line.rstrip()}")
                        if len(out) >= limit:
                            break
    finally:
        budget[0] -= time.monotonic() - started
    return out


def grep_codebase(pattern, path_glob, repo_root, src_dir, default_ext, deadline=None):
    """Return matching 'path:line:text' lines (path_glob shapes: see _resolve_grep_scope).

    Rejects repeated groups like (a+)+, skips very long lines and times out slow patterns (ReDoS); off the
    main thread it accepts only patterns that cannot backtrack. A deadline hit returns partial matches.
    """
    if not pattern or not isinstance(pattern, str):
        return "ERROR: pattern must be a non-empty string"
    if len(pattern) > 1000:
        return "ERROR: pattern too long (>1000 chars)"
    if threading.current_thread() is not threading.main_thread():
        if _BACKTRACKING_SYNTAX.search(re.sub(r"\\.", "", pattern)):
            return ("ERROR: regex syntax is limited here: use literal text and escapes like \\b \\. \\(; "
                    "groups and quantifiers (* + ? {}) are not supported; literal alternatives like foo|bar are")
    elif _REDOS_PATTERN.search(pattern):
        return "ERROR: repeated groups like (...)+ are not supported (ReDoS risk)"
    try:
        regex = re.compile(pattern)
    except re.error as e:
        return f"ERROR: invalid regex: {e}"

    search_root, ext, scope_label, single_file, err = _resolve_grep_scope(
        path_glob, repo_root, src_dir, default_ext,
    )
    if err:
        return err

    deadline_hit = [False]
    try:
        if single_file:
            matches = list(_iter_matches_in_file(regex, single_file, repo_root, _MAX_GREP_RESULTS))
        else:
            matches = list(_iter_matches(
                regex, search_root, repo_root, ext, _MAX_GREP_RESULTS,
                deadline=deadline, deadline_hit=deadline_hit,
            ))
    except _RegexTimeout:
        return (
            f"ERROR: pattern too slow (over {_GREP_FILE_SECONDS:g}s on one file or {_GREP_CALL_SECONDS:g}s "
            "in total); use a simpler pattern without stacked wildcards, or a narrower path_glob"
        )
    if deadline_hit[0] and not matches:
        return _deadline_error("grep_codebase")
    if not matches:
        return f"No matches for pattern '{pattern}' in {scope_label}"
    header = f"Found {len(matches)} match(es) (capped at {_MAX_GREP_RESULTS}) in {scope_label}"
    if deadline_hit[0]:
        header += " (deadline-truncated)"
    header += ":\n"
    return _truncate(header + "\n".join(matches))


def _resolve_grep_scope(path_glob, repo_root, src_dir, default_ext):
    """Return (search_root, ext, scope_label, single_file, error) for path_glob.

    path_glob is empty, an extension like ".py", or a file/dir path that must resolve inside src_dir.
    """
    real_root = os.path.realpath(repo_root)
    default_root = os.path.realpath(os.path.join(repo_root, src_dir))
    if not os.path.isdir(default_root):
        return None, None, None, None, f"ERROR: search root '{src_dir}' does not exist in repo"
    # A src_dir outside the repo (symlinked checkout) must error, not silently return no matches.
    if not _is_inside(real_root, default_root):
        return None, None, None, None, (
            f"ERROR: configured source dir '{src_dir}' resolves outside the repo root"
        )

    if not path_glob or not isinstance(path_glob, str):
        return default_root, default_ext, f"{src_dir}/**/*{default_ext}", None, ""

    # Not startswith('.'): '../x' must fall through to the path safety check.
    if path_glob == default_ext or re.fullmatch(r"\.[A-Za-z0-9]+", path_glob):
        return default_root, path_glob, f"{src_dir}/**/*{path_glob}", None, ""

    abs_path, err = _safe_repo_path(repo_root, path_glob)
    if err:
        return None, None, None, None, err
    # Inside src_dir, not just repo_root, so a path can only narrow the scope.
    if not _is_inside(default_root, abs_path):
        return None, None, None, None, (
            f"ERROR: path_glob '{path_glob}' must be inside the source directory "
            f"'{src_dir}' (got a path outside it)"
        )
    # Realpath-relative label so the header matches the rows when path_glob is a symlink.
    rel_label = os.path.relpath(abs_path, real_root)
    if os.path.isfile(abs_path):
        return None, default_ext, rel_label, abs_path, ""
    if os.path.isdir(abs_path):
        return abs_path, default_ext, f"{rel_label}/**/*{default_ext}", None, ""
    return None, None, None, None, (
        f"ERROR: path_glob '{path_glob}' is not an extension (start with '.') "
        f"and does not resolve to a file or directory in the repo"
    )


def _walk(root):
    """os.walk without .git: object files are noise to the model and can hold secrets."""
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        yield dirpath, files


def _is_inside(real_root, candidate_full_path):
    """True iff candidate's realpath is at or under real_root; blocks planted symlinks leaking outside files."""
    try:
        real_candidate = os.path.realpath(candidate_full_path)
    except OSError:
        return False
    return real_candidate == real_root or real_candidate.startswith(real_root + os.sep)


def _iter_matches(regex, search_root, repo_root, ext, limit,
                  deadline=None, deadline_hit=None):
    """Yield up to `limit` 'path:line:text' matches, each physical file once, skipping out-of-repo symlinks.
    On deadline it stops and sets deadline_hit[0], so callers can tell timeout from no matches."""
    real_root = os.path.realpath(repo_root)
    seen = set()
    count = 0
    files_visited = 0
    budget = [_GREP_CALL_SECONDS]
    for dirpath, files in _walk(search_root):
        for fn in files:
            if not fn.endswith(ext):
                continue
            full = os.path.join(dirpath, fn)
            if not _is_inside(real_root, full) or _unreadable(full):
                continue
            real_full = os.path.realpath(full)
            if real_full in seen:
                continue
            seen.add(real_full)
            files_visited += 1
            if (
                deadline is not None
                and files_visited % _DEADLINE_CHECK_INTERVAL == 0
                and _deadline_exceeded(deadline)
            ):
                if deadline_hit is not None:
                    deadline_hit[0] = True
                return
            try:
                found = _file_matches(regex, full, os.path.relpath(full, real_root), limit - count, budget)
            except OSError:
                continue
            yield from found
            count += len(found)
            if count >= limit:
                return


def _iter_matches_in_file(regex, abs_path, repo_root, limit):
    """Yield up to `limit` matches from one file; re-checks _is_inside in case a caller skipped validation."""
    real_root = os.path.realpath(repo_root)
    if not _is_inside(real_root, abs_path):
        return
    try:
        yield from _file_matches(regex, abs_path, os.path.relpath(abs_path, real_root), limit,
                                 [_GREP_FILE_SECONDS])
    except OSError:
        return


def read_file(path, start_line, end_line, repo_root):
    """Return a line-numbered slice of at most _MAX_FILE_LINES_PER_CALL lines.

    end_line -1 reads to EOF; None, 0 or other invalid values read the default range. Files over
    _MAX_READ_FILE_BYTES are rejected.
    """
    abs_path, err = _safe_repo_path(repo_root, path)
    if err:
        return err
    if not os.path.isfile(abs_path):
        return f"ERROR: file '{path}' not found"
    try:
        size = os.path.getsize(abs_path)
    except OSError as e:
        return f"ERROR: cannot stat '{path}': {type(e).__name__}"
    if size > _MAX_READ_FILE_BYTES:
        return (
            f"ERROR: file '{path}' is {size} bytes, exceeds {_MAX_READ_FILE_BYTES}-byte cap; "
            "use grep_codebase to find relevant lines or request a narrower range"
        )
    # bool is an int subclass, so `start_line: true` would otherwise pass as 1.
    def _is_real_int(v):
        return isinstance(v, int) and not isinstance(v, bool)
    start = start_line if _is_real_int(start_line) and start_line >= 1 else 1
    if _is_real_int(end_line) and end_line == -1:
        end_request = None  # read until EOF (capped at MAX below)
    elif _is_real_int(end_line) and end_line >= 1:
        if end_line < start:
            return f"ERROR: end_line {end_line} is before start_line {start}"
        end_request = end_line
    else:
        end_request = start + _MAX_FILE_LINES_PER_CALL - 1
    # Two streaming passes (count, then islice) keep memory proportional to the slice.
    try:
        with open(abs_path, encoding="utf-8", errors="ignore") as f:
            total = sum(1 for _ in f)
    except OSError as e:
        return f"ERROR: cannot read '{path}': {type(e).__name__}"
    if start > total:
        return f"ERROR: start_line {start} exceeds file length {total}"
    if end_request is None:
        end = total
    else:
        end = min(end_request, total)
    if end - start + 1 > _MAX_FILE_LINES_PER_CALL:
        end = start + _MAX_FILE_LINES_PER_CALL - 1
    try:
        with open(abs_path, encoding="utf-8", errors="ignore") as f:
            sliced = list(itertools.islice(f, start - 1, end))
    except OSError as e:
        return f"ERROR: cannot read '{path}': {type(e).__name__}"
    out = []
    width = len(str(end))
    for offset, line in enumerate(sliced):
        out.append(f"{str(start + offset).rjust(width)}│ {line.rstrip()}")
    header = f"`{path}` lines {start}-{end} of {total}:\n"
    if end < total:
        out.append(f"... [{total - end} more lines below; request a higher range to see them]")
    return _truncate(header + "\n".join(out))


def list_dir(path, repo_root):
    """List directory contents."""
    abs_path, err = _safe_repo_path(repo_root, path)
    if err:
        return err
    if not os.path.isdir(abs_path):
        return f"ERROR: '{path}' is not a directory"
    try:
        entries = sorted(os.listdir(abs_path))
    except OSError as e:
        return f"ERROR: cannot list '{path}': {e}"
    rows = []
    for name in entries:
        full = os.path.join(abs_path, name)
        if os.path.isdir(full):
            rows.append(f"  {name}/")
        else:
            rows.append(f"  {name}")
    if not rows:
        return f"`{path}` is empty"
    return _truncate(f"`{path}`:\n" + "\n".join(rows))


def find_callers(symbol, repo_root, src_dir, default_ext, deadline=None):
    """Find files referencing a symbol, ranked by count, with line snippets.

    On timeout, returns the partial results gathered so far with a notice in the header so the
    model can keep investigating with what we have.
    """
    if not symbol or not isinstance(symbol, str):
        return "ERROR: symbol must be a non-empty string"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
        return f"ERROR: symbol '{symbol}' is not a valid identifier"
    pattern = re.compile(rf"\b{re.escape(symbol)}\b")
    real_root = os.path.realpath(repo_root)
    # Walk the realpath so relpath against real_root yields clean repo-relative paths.
    search_root = os.path.realpath(os.path.join(repo_root, src_dir))
    if not os.path.isdir(search_root):
        return f"ERROR: search root '{src_dir}' does not exist in repo"
    if not (search_root == real_root or search_root.startswith(real_root + os.sep)):
        return f"ERROR: configured source dir '{src_dir}' resolves outside the repo root"
    file_hits = {}
    seen = set()
    files_visited = 0
    deadline_hit = False
    for dirpath, files in _walk(search_root):
        if deadline_hit:
            break
        for fn in files:
            if not fn.endswith(default_ext):
                continue
            full = os.path.join(dirpath, fn)
            if not _is_inside(real_root, full) or _unreadable(full):
                continue
            real_full = os.path.realpath(full)
            if real_full in seen:
                continue
            seen.add(real_full)
            files_visited += 1
            if (
                deadline is not None
                and files_visited % _DEADLINE_CHECK_INTERVAL == 0
                and _deadline_exceeded(deadline)
            ):
                deadline_hit = True
                break
            try:
                with open(full, encoding="utf-8", errors="ignore") as f:
                    matches = []
                    matched_lines = 0
                    occurrences = 0
                    for lineno, line in enumerate(f, 1):
                        line_count = len(pattern.findall(line))
                        if line_count:
                            matched_lines += 1
                            occurrences += line_count
                            if len(matches) < _MAX_LINES_PER_FILE:
                                matches.append((lineno, line.rstrip()))
            except OSError:
                continue
            if matches:
                rel = os.path.relpath(full, real_root)
                file_hits[rel] = (occurrences, matches, matched_lines)
    if not file_hits:
        if deadline_hit:
            return _deadline_error("find_callers")
        return f"No files reference '{symbol}' in {src_dir}"
    ranked = sorted(file_hits.items(), key=lambda kv: -kv[1][0])
    total = len(ranked)
    shown_total = min(_MAX_FILES_FOR_CALLERS, total)
    header = f"Files referencing '{symbol}' ({shown_total} of {total} by count)"
    out = [header + (" (deadline-truncated):" if deadline_hit else ":")]
    for rel, (occ, matches, matched_lines) in ranked[:_MAX_FILES_LINE_SNIPPETS]:
        out.append(f"  {rel} ({occ} reference{'s' if occ != 1 else ''})")
        for lineno, text in matches:
            out.append(f"    line {lineno}: {text.strip()[:_MAX_SNIPPET_CHARS]}")
        if matched_lines > _MAX_LINES_PER_FILE:
            out.append(f"    ... [{matched_lines - _MAX_LINES_PER_FILE} more lines in this file]")
    names_only = ranked[_MAX_FILES_LINE_SNIPPETS:_MAX_FILES_FOR_CALLERS]
    if names_only:
        out.append(f"  (additional {len(names_only)} files with fewer references, names only:)")
        for rel, (occ, _, _) in names_only:
            out.append(f"    {rel} ({occ} reference{'s' if occ != 1 else ''})")
    if total > _MAX_FILES_FOR_CALLERS:
        out.append(f"  ... [{total - _MAX_FILES_FOR_CALLERS} more files truncated]")
    return _truncate("\n".join(out))


def find_tests_for(target, repo_root, src_dir, default_ext, test_dir_override="", deadline=None):
    """Return up to 20 test files for a path or symbol: convention names (XTest, XSpec, X_test, test_X)
    first, then files mentioning the name. A deadline hit returns what was found so far.
    """
    if not target or not isinstance(target, str):
        return "ERROR: target must be a non-empty string"
    real_root = os.path.realpath(repo_root)
    test_root = _infer_test_dir(repo_root, src_dir, configured_test_dir=test_dir_override)
    if test_root is None:
        return "ERROR: no test directory found (configure codebase.test_dir in .shadow.yml or set CODEBASE_TEST_DIR)"
    if not (test_root == real_root or test_root.startswith(real_root + os.sep)):
        return "ERROR: test directory resolves outside the repo root"

    name = os.path.basename(target)
    # endswith("") is True; [:-0] is "" — strip only when ext is non-empty.
    if default_ext and name.endswith(default_ext):
        name = name[:-len(default_ext)]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return f"ERROR: target '{target}' did not yield a valid identifier"

    # PascalCase + Test/Spec covers Java/Scala; snake-case + _test/test_ covers
    # Go/Python/Rust. Both fire so a misconfigured language still finds tests.
    convention_names = {
        f"{name}{suffix}{default_ext}" for suffix in ("Test", "Spec", "_test")
    } | {f"test_{name}{default_ext}"}
    grep_pattern = re.compile(rf"\b{re.escape(name)}\b")
    # real_full -> (is_convention, rel); a convention hit replaces a grep hit so symlink order can't win.
    by_real = {}
    limit = 20
    files_visited = 0
    deadline_hit = False

    for dirpath, files in _walk(test_root):
        if deadline_hit:
            break
        for fn in files:
            if not fn.endswith(default_ext):
                continue
            full = os.path.join(dirpath, fn)
            if not _is_inside(real_root, full):
                continue
            real_full = os.path.realpath(full)
            existing = by_real.get(real_full)
            if existing and existing[0]:
                # Already accepted as convention; nothing better to find.
                continue
            is_convention = fn in convention_names
            # Past the limit, only convention names (new or upgrading a grep hit) can still displace grep hits.
            if existing is None and len(by_real) >= limit and not is_convention:
                continue
            files_visited += 1
            if (
                deadline is not None
                and files_visited % _DEADLINE_CHECK_INTERVAL == 0
                and _deadline_exceeded(deadline)
            ):
                deadline_hit = True
                break
            rel = os.path.relpath(full, real_root)
            if is_convention:
                by_real[real_full] = (True, rel)
            elif existing is None and not _unreadable(full):
                try:
                    with open(full, encoding="utf-8", errors="ignore") as f:
                        if any(grep_pattern.search(line) for line in f):
                            by_real[real_full] = (False, rel)
                except OSError:
                    continue
        # Stop only when every entry is a convention hit; grep hits could still upgrade.
        if (len(by_real) >= limit
                and all(is_conv for is_conv, _ in by_real.values())):
            break

    if not by_real:
        if deadline_hit:
            return _deadline_error("find_tests_for")
        return f"No tests found for '{target}' under {os.path.relpath(test_root, real_root)}"
    convention_hits = [rel for is_conv, rel in by_real.values() if is_conv]
    grep_hits = [rel for is_conv, rel in by_real.values() if not is_conv]
    out = [f"Tests for '{target}':"] + [f"  {rel}" for rel in (convention_hits + grep_hits)[:limit]]
    return _truncate("\n".join(out))


_PR_READ_FILE_DESCRIPTION = (
    "Read a file (or a slice of it) from this PR's version of the code: files the PR adds are here, and line "
    "numbers match the diff's right side. Returns content with line numbers prefixed. Max 200 lines per call — "
    "request a specific range for large files. Files larger than 5 MB are rejected; use grep_codebase to find "
    "lines and request a narrower range."
)


PR_TREE_NOTE = "Note: these files changed by this PR "


def strip_pr_tree_note(text):
    """A tool result without the note ToolRunner puts in front of it, so it can be judged as evidence."""
    return text.partition("\n")[2] if text.startswith(PR_TREE_NOTE) else text


def tool_specs(cfg, reads_pr=False):
    """TOOL_SPECS; reads_pr describes read_file as reading the PR's version, which ToolRunner does when it has a PR tree."""
    specs = TOOL_SPECS
    if reads_pr:
        # The base-branch warning would steer the model away from the PR files it can read.
        specs = [dict(s, toolSpec=dict(s["toolSpec"], description=_PR_READ_FILE_DESCRIPTION))
                 if s["toolSpec"]["name"] == "read_file" else s for s in specs]
    return specs


class ToolRunner:
    """Dispatches tool calls by name. pipeline_deadline (monotonic seconds, set at construction)
    bounds the walk-based tools."""

    def __init__(self, cfg, repo_root, pipeline_deadline=None, pr_tree=None):
        self._cfg = cfg
        self._pr_tree = pr_tree  # when set, the tools read this copy instead of the base checkout
        self.reads_pr = pr_tree is not None
        self._repo_root = pr_tree.root if pr_tree else repo_root
        self._pipeline_deadline = pipeline_deadline

    def with_deadline(self, deadline):
        """A runner whose walks stop at `deadline`, for a caller with less time than the pipeline."""
        return ToolRunner(self._cfg, self._repo_root, pipeline_deadline=deadline, pr_tree=self._pr_tree)

    def run(self, name, args):
        """Execute a tool call. Returns a string. Never raises."""
        text = self._dispatch(name, args)
        if not self._pr_tree:
            return text
        if name == "read_file":
            path = args.get("path") if isinstance(args, dict) else None
            if isinstance(path, str) and self._pr_tree.hides(path):
                return (f"ERROR: this PR changes '{path}', but its new content could not be rebuilt. "
                        "Use the diff; the base version is not shown.")
            return text
        missing = sorted(self._pr_tree.unreadable)
        if not missing or text.startswith("ERROR"):
            return text
        why = "could not be rebuilt and were not searched"
        more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        # First, so it survives when a long result is cut.
        return f"{PR_TREE_NOTE}{why}: {', '.join(missing[:10])}{more}\n{text}"

    def _dispatch(self, name, args):
        if not isinstance(args, dict):
            return f"ERROR: tool args must be an object, got {type(args).__name__}"
        try:
            if name == "grep_codebase":
                return grep_codebase(
                    pattern=args.get("pattern", ""),
                    path_glob=args.get("path_glob", ""),
                    repo_root=self._repo_root,
                    src_dir=self._cfg.codebase_src_dir,
                    default_ext=self._cfg.codebase_file_ext,
                    deadline=self._pipeline_deadline,
                )
            if name == "read_file":
                return read_file(
                    path=args.get("path", ""),
                    start_line=args.get("start_line", 1),
                    end_line=args.get("end_line", None),
                    repo_root=self._repo_root,
                )
            if name == "list_dir":
                return list_dir(
                    path=args.get("path", ""),
                    repo_root=self._repo_root,
                )
            if name == "find_callers":
                return find_callers(
                    symbol=args.get("symbol", ""),
                    repo_root=self._repo_root,
                    src_dir=self._cfg.codebase_src_dir,
                    default_ext=self._cfg.codebase_file_ext,
                    deadline=self._pipeline_deadline,
                )
            if name == "find_tests_for":
                return find_tests_for(
                    target=args.get("target", ""),
                    repo_root=self._repo_root,
                    src_dir=self._cfg.codebase_src_dir,
                    default_ext=self._cfg.codebase_file_ext,
                    test_dir_override=getattr(self._cfg, "codebase_test_dir", "") or "",
                    deadline=self._pipeline_deadline,
                )
            return f"ERROR: unknown tool '{name}'"
        except Exception as e:
            logger.error("Tool %s raised: %s", name, type(e).__name__)
            return f"ERROR: tool {name} failed: {type(e).__name__}: {e}"
