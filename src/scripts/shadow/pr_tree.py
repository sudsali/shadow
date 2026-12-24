"""A copy of the base checkout with the PR's changed files rebuilt in it, for the repository tools to read.

Nothing is fetched or executed. Each changed file is its base version plus its part of the PR diff, kept only when its Git
blob id is the one GitHub reports for the PR. A file that fails is left out, so its base version never passes for the PR's.
"""
import hashlib
import os
import re
import shutil
import tempfile

from .tools import _MAX_READ_FILE_BYTES

_MAX_FILES = 100_000
_MAX_REBUILT_BYTES = 50 * 1024 * 1024

_HUNK_RE = re.compile(r"@@ -(\d{1,9})(?:,\d{1,9})? \+\d{1,9}(?:,\d{1,9})? @@")
# (new blob id, hunks) of each file in a diff. Found by id, not by path, because Git quotes unusual paths.
_FILE_HUNKS_RE = re.compile(
    r"^index [0-9a-f]+\.\.([0-9a-f]{7,40})(?: \d{6})?\n--- [^\n]*\n\+\+\+ [^\n]*\n(@@ .*?)(?=^diff --git |\Z)", re.M | re.S)
_SYMLINK_BLOB_RE = re.compile(
    r"^(?:new file mode 120000\nindex [0-9a-f]+\.\.|index [0-9a-f]+\.\.(?=[0-9a-f]+ 120000$))([0-9a-f]{7,40})", re.M)


class Unavailable(Exception):
    """The copy could not be built; the message is a fixed phrase, safe to publish."""


class PrTree:
    def __init__(self, tmp, root, changed, unreadable):
        self._tmp = tmp  # deletes the copy when this object goes away
        self.root = root
        self.changed = frozenset(changed)
        self.unreadable = frozenset(unreadable)

    def hides(self, path):
        """True for an unreadable path or anything below it, as in a submodule."""
        return any(f"{os.path.normpath(path)}/".startswith(f"{p}/") for p in self.unreadable)


def build(repo_root, pr_files, diff, changed_files=None):
    """The PrTree for GitHub's `/pulls/N/files` entries, or Unavailable. The base checkout is only read."""
    if isinstance(changed_files, int) and changed_files != len(pr_files):
        raise Unavailable("the list of changed files is incomplete")
    base = os.path.realpath(repo_root)
    changed = {f.get("filename") for f in pr_files}
    changed |= {f.get("previous_filename") for f in pr_files if f.get("status") == "renamed"}
    if not all(map(_is_repo_path, changed)):
        raise Unavailable("a changed path is not a repository path")

    tmp = tempfile.TemporaryDirectory(prefix="shadow-pr-", dir=os.getenv("RUNNER_TEMP") or None)
    root = os.path.join(os.path.realpath(tmp.name), "tree")
    try:
        shutil.copytree(base, root, symlinks=True, ignore=shutil.ignore_patterns(".git"), copy_function=_linker())
        # In a read-only directory, cleanup would chmod the files it deletes, and a hard link shares its mode with the base file.
        for directory, _, _ in os.walk(root):
            os.chmod(directory, 0o700)
        # Parents first: a directory symlink the PR replaces must be gone before the paths below it are touched.
        for path in sorted(changed, key=lambda p: p.count("/")):
            _remove(root, path)
    except OSError as e:
        raise Unavailable("the base checkout could not be copied") from e

    symlinks, hunks = tuple(_SYMLINK_BLOB_RE.findall(diff)), _FILE_HUNKS_RE.findall(diff)
    unreadable, room = set(), _MAX_REBUILT_BYTES
    for f in pr_files:
        if f.get("status") == "removed":
            continue
        data = _rebuilt(base, f, hunks)
        if data is None or len(data) > room or f["sha"].startswith(symlinks):
            unreadable.add(f["filename"])
            continue
        room -= len(data)
        target = os.path.join(root, f["filename"])
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "xb") as out:  # x: never write through a hard link or symlink
                out.write(data)
        except OSError:
            unreadable.add(f["filename"])
    return PrTree(tmp, root, changed, unreadable)


def _is_repo_path(path):
    return (isinstance(path, str) and "\0" not in path
            and all(part not in ("", ".", "..") and part.lower() != ".git" for part in path.split("/")))


def _linker():
    """A copy function that hard-links, so a large checkout costs no disk; it stops at the first failure."""
    linked = 0

    def link(src, dst):
        nonlocal linked
        linked += 1
        if linked > _MAX_FILES:
            raise Unavailable("the repository has too many files")
        try:
            os.link(src, dst, follow_symlinks=False)
        except OSError as e:
            # shortcut: no byte copy across filesystems; add one if a runner keeps its temp directory on another disk.
            raise Unavailable("the base checkout could not be hard-linked") from e
    return link


def _remove(root, path):
    """Delete one changed path and the directories it leaves empty."""
    target = os.path.join(root, path)
    parent = os.path.dirname(target)
    if os.path.realpath(parent) != parent:
        raise Unavailable("a changed path is below a symlink")
    if os.path.isdir(target) and not os.path.islink(target):
        shutil.rmtree(target)  # a submodule, or a directory the PR replaces with a file
    else:
        try:
            os.unlink(target)
        except (FileNotFoundError, NotADirectoryError):
            return
    while parent != root:
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


def _rebuilt(base, f, hunks):
    """The PR's version of one file, or None unless its blob id matches."""
    old = b""
    if f.get("status") != "added":
        path = os.path.join(base, f.get("previous_filename") or f["filename"])
        try:
            if os.path.realpath(path) != path or not os.path.isfile(path) or os.path.getsize(path) > _MAX_READ_FILE_BYTES:
                return None
            with open(path, "rb") as src:
                old = src.read()
        except OSError:
            return None
    sha = f.get("sha") or ""
    # "" first: a rename or a mode change alone has no hunks. Two files with one new id can have different hunks.
    for patch in ["", *(text for blob_id, text in hunks if sha.startswith(blob_id))]:
        data = _patched(old, patch)
        if len(data) <= _MAX_READ_FILE_BYTES and hashlib.sha1(
                b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest() == sha:
            return data
    return None


def _patched(old, patch):
    """`old` with one file's hunks applied. Context is not checked: the caller compares the result's blob id."""
    lines, out, pos, last = re.findall(rb"[^\n]*\n|[^\n]+", old), [], 0, ""
    for line in patch.split("\n"):
        hunk, kind = _HUNK_RE.match(line), line[:1]
        if hunk:
            start = max(int(hunk[1]) - 1, 0)
            out += lines[pos:start]
            pos = start
        elif kind == "\\":  # "\ No newline at end of file" is about the line before it
            if last in ("+", " ") and out:
                out[-1] = out[-1][:-1]
        elif kind == "-":
            pos += 1
        elif kind:
            pos += kind == " "
            out.append(line[1:].encode("utf-8", "replace") + b"\n")
        last = kind
    return b"".join(out + lines[pos:])
