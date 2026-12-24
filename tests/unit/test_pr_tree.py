"""The tools' copy of the PR: every file in it is byte-for-byte the PR's, and nothing outside it is written."""
import errno
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from shadow import pr_tree, tools

_STATUS = {"A": "added", "D": "removed", "M": "modified", "R": "renamed", "C": "copied", "T": "changed"}


class _Repo:
    """A base checkout and a PR head in one Git repository, described the way GitHub's API describes a PR."""

    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args, check=True):
        cmd = ["git", "-C", str(self.path), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false",
               "-c", "protocol.file.allow=always", *args]
        return subprocess.run(cmd, capture_output=True, check=check, stdin=subprocess.DEVNULL).stdout

    def commit(self, files=None, remove=()):
        for rel in remove:
            os.unlink(self.path / rel)
        for rel, content in (files or {}).items():
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple):
                os.symlink(content[0], target)
            else:
                target.write_bytes(content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD").decode().strip()

    def pr(self, base, head):
        """(files, diff) of base...head; the checkout is left at base."""
        self.git("checkout", "-q", base)
        opts = ("-M", "--no-ext-diff", "--no-color")
        names = self.git("diff", *opts, "--name-status", "-z", base, head).decode().split("\0")
        files, i = [], 0
        while names[i]:
            renamed = names[i][0] in "RC"
            entry = {"status": _STATUS[names[i][0]], "filename": names[i + 1 + renamed]}
            if renamed:
                entry["previous_filename"] = names[i + 1]
            i += 2 + renamed
            files.append(entry)
            if entry["status"] == "removed":
                continue
            entry["sha"] = self.git("rev-parse", f"{head}:{entry['filename']}").decode().strip()
        return files, self.git("diff", *opts, base, head).decode("utf-8", "replace")

    def head_files(self, head):
        """path -> bytes of every regular file at head."""
        rows = self.git("ls-tree", "-r", "-z", head).decode().split("\0")[:-1]
        return {p: self.git("cat-file", "blob", meta.split()[2])
                for meta, p in (r.split("\t") for r in rows) if meta.startswith("100")}


def _snapshot(root):
    return {os.path.relpath(os.path.join(d, f), root): (os.readlink(p) if os.path.islink(p) else open(p, "rb").read())
            for d, _, fs in os.walk(root) for f in fs if ".git" not in d.split(os.sep) and f != ".git"
            for p in [os.path.join(d, f)]}


@pytest.fixture
def repo(tmp_path):
    return _Repo(tmp_path / "repo")


def _inodes(root):
    return {p: os.lstat(os.path.join(root, p)).st_ino for p in _snapshot(root)}


def _build(repo, before, after=None, remove=()):
    base = repo.commit(before)
    head = repo.commit(after, remove)
    files, diff = repo.pr(base, head)
    checkout = _snapshot(repo.path), _inodes(repo.path)
    tree = pr_tree.build(str(repo.path), files, diff, len(files))
    assert (_snapshot(repo.path), _inodes(repo.path)) == checkout, "the base checkout changed"
    assert repo.git("status", "--porcelain") == b""
    return tree, repo.head_files(head)


LONG = b"".join(b"line %d\n" % i for i in range(60))


# Each case is one directory of a single PR: name -> (base files, PR files, removed files).
_CASES = {
    "two hunks": ({"a.py": LONG}, {"a.py": LONG.replace(b"line 3\n", b"").replace(b"line 50\n", b"x\ny\n")}, ()),
    "added in a new directory": ({"a.py": b"1\n"}, {"new/dir/b.py": b"b\n"}, ()),
    "removed with its directory": ({"a.py": b"1\n", "d/e/b.py": b"2\n"}, {}, ("d/e/b.py",)),
    "pure rename": ({"a.py": LONG + b"p\n"}, {"b/c.py": LONG + b"p\n"}, ("a.py",)),
    "rename with an edit": ({"a.py": LONG + b"q\n"}, {"b.py": LONG + b"q\nmore\n"}, ("a.py",)),
    "swapped contents": ({"a.py": LONG, "b.py": LONG[::-1]}, {"a.py": LONG[::-1], "b.py": LONG}, ()),
    "moved and recreated": ({"a.py": LONG}, {"a.py": b"fresh\n", "b.py": LONG}, ()),
    "newline added at the end": ({"a.py": b"x"}, {"a.py": b"x\n"}, ()),
    "newline removed at the end": ({"a.py": b"x\ny\n"}, {"a.py": b"x\nz"}, ()),
    "no newline on either side": ({"a.py": b"x\ny"}, {"a.py": b"w\ny"}, ()),
    "last line without newline removed": ({"a.py": b"x\ny"}, {"a.py": b"x\n"}, ()),
    "CRLF": ({"a.py": b"1\r\n2\r\n"}, {"a.py": b"1\r\n3\r\n"}, ()),
    "other line separators": ({"a.py": b"a\n"}, {"a.py": "a\x0cb\u2028c\x85\n\u00e9\n".encode()}, ()),
    "text that looks like a patch": ({"a.py": b"a\n"}, {"a.py": b"@@ -1 +1 @@\n-- x\n++ y\n\\ z\n"}, ()),
    "empty files": ({"a.py": b"a\n"}, {"a.py": b"", "e.py": b""}, ()),
    "two files made identical": ({"a.py": b"1\n", "b.py": b"2\n"}, {"a.py": b"same\n", "b.py": b"same\n"}, ()),
    "empty file filled": ({"a.py": b""}, {"a.py": b"1\n2\n"}, ()),
    "insert at the top": ({"a.py": LONG}, {"a.py": b"top\n" + LONG}, ()),
    "unusual \u00e9 `<name>": ({"a.py": b"1\n"}, {"a.py": b"2\n"}, ()),
}


def test_the_copy_equals_the_pr_head(repo):
    before, after, remove = {"untouched.py": b"1\n"}, {}, []
    for case, (old, new, gone) in _CASES.items():
        before.update({f"{case}/{p}": c for p, c in old.items()})
        after.update({f"{case}/{p}": c for p, c in new.items()})
        remove += [f"{case}/{p}" for p in gone]
    tree, head = _build(repo, before, after, remove)
    assert tree.unreadable == set()
    assert _snapshot(tree.root) == head
    assert [d for d, dirs, files in os.walk(tree.root) if not dirs and not files] == []


@pytest.mark.parametrize("before, after", [
    pytest.param({"d/a.py": b"1\n"}, {"d": b"now a file\n"}, id="directory becomes a file"),
    pytest.param({"d": b"1\n"}, {"d/a.py": b"2\n"}, id="file becomes a directory"),
    pytest.param({"real/a.py": b"1\n", "d": ("real",)}, {"d/a.py": b"2\n"}, id="directory symlink becomes a directory"),
])
def test_a_path_that_changes_kind(repo, before, after):
    base = repo.commit(before)
    old = repo.path / "d"
    shutil.rmtree(old) if old.is_dir() and not old.is_symlink() else old.unlink()
    head = repo.commit(after)
    files, diff = repo.pr(base, head)
    tree = pr_tree.build(str(repo.path), files, diff, len(files))
    assert (tree.unreadable, _snapshot(tree.root)) == (set(), repo.head_files(head))


def test_a_mode_only_change_keeps_the_file(repo):
    base = repo.commit({"a.sh": b"x\n"})
    os.chmod(repo.path / "a.sh", 0o755)
    files, diff = repo.pr(base, repo.commit())
    tree = pr_tree.build(str(repo.path), files, diff)
    assert (tree.unreadable, open(os.path.join(tree.root, "a.sh"), "rb").read()) == (set(), b"x\n")


def _absent(tree, *paths):
    assert tree.unreadable == set(paths)
    for p in paths:
        assert not os.path.lexists(os.path.join(tree.root, p)), p


def test_binary_and_symlink_changes_are_left_out(repo):
    tree, _ = _build(repo, {"a.bin": b"\0\1", "gone": ("a.py",), "a.py": b"1\n"},
                     {"a.bin": b"\0\2", "secrets": ("/etc/passwd",), "a.py": b"2\n"}, ("gone",))
    _absent(tree, "a.bin", "secrets")
    assert not os.path.lexists(os.path.join(tree.root, "gone"))
    assert open(os.path.join(tree.root, "a.py")).read() == "2\n"


def test_a_symlink_that_turns_into_a_file_or_changes_target_is_left_out(repo):
    base = repo.commit({"l1": ("a.py",), "l2": ("a.py",), "a.py": b"1\n"})
    for rel in ("l1", "l2"):
        os.unlink(repo.path / rel)
    # l1 gets its old target's text, so only the refusal to read through a symlink leaves it out.
    files, diff = repo.pr(base, repo.commit({"l1": b"1\n", "l2": ("b.py",)}))
    _absent(pr_tree.build(str(repo.path), files, diff), "l1", "l2")
    assert os.readlink(repo.path / "l1") == "a.py"


@pytest.mark.parametrize("change", ["bump", "remove", "replace"])
def test_a_checked_out_submodule_the_pr_changes_is_not_served(repo, tmp_path, change):
    sub = _Repo(tmp_path / "sub")
    sub.commit({"s.py": b"old_text\n"})
    repo.git("submodule", "add", "-q", str(sub.path), "src/vendor")
    base = repo.commit({"src/a.py": b"1\n"})
    if change == "bump":
        new = sub.commit({"s.py": b"new_text\n"})
        for args in (("fetch", "-q"), ("checkout", "-q", new)):
            subprocess.run(["git", "-C", str(repo.path / "src/vendor"), *args], check=True)
    else:
        repo.git("rm", "-q", "-f", "src/vendor")
    files, diff = repo.pr(base, repo.commit({"src/vendor/own.py": b"own\n"} if change == "replace" else None))
    if change == "replace":
        shutil.rmtree(repo.path / "src/vendor", ignore_errors=True)
    (repo.path / "src/vendor").mkdir(exist_ok=True)
    (repo.path / "src/vendor/s.py").write_text("old_text\n")

    tree = pr_tree.build(str(repo.path), files, diff)

    run = _runner(repo, tree).run
    assert tree.unreadable == ({"src/vendor"} if change == "bump" else set())
    assert "old_text" not in run("read_file", {"path": "src/vendor/s.py"})
    assert "src/vendor/s.py:" not in run("grep_codebase", {"pattern": "old_text"})
    assert ("could not be rebuilt" in run("read_file", {"path": "src/vendor/s.py"})) == (change == "bump")
    assert (repo.path / "src/vendor/s.py").read_text() == "old_text\n"
    if change == "replace":
        assert "own" in run("read_file", {"path": "src/vendor/own.py"})


@pytest.mark.parametrize("spoil", [
    pytest.param(lambda d, f: d.replace("+more text\n", ""), id="a line is missing"),
    pytest.param(lambda d, f: d[:d.index("+more text")] + "\n", id="the diff is cut"),
    pytest.param(lambda d, f: "", id="the diff omits the file"),
    pytest.param(lambda d, f: d.replace("@@ -58", "@@ -999999999"), id="a hunk is past the end"),
    pytest.param(lambda d, f: d.replace("+more text", "+\ud800"), id="a character is lost"),
    pytest.param(lambda d, f: f.pop("sha") and d, id="no blob id"),
    pytest.param(lambda d, f: f.update(sha=None) or d, id="null blob id"),
])
def test_a_diff_that_does_not_give_the_pr_file_leaves_it_out(repo, spoil):
    base = repo.commit({"a.py": LONG, "ok.py": b"1\n"})
    files, diff = repo.pr(base, repo.commit({"a.py": LONG + b"more text\n", "ok.py": b"2\n"}))
    ok = diff.index("diff --git a/ok.py")
    tree = pr_tree.build(str(repo.path), files, spoil(diff[:ok], files[0]) + diff[ok:])
    _absent(tree, "a.py")
    assert open(os.path.join(tree.root, "ok.py")).read() == "2\n"


def test_a_file_the_base_branch_changed_after_the_pr_forked_is_left_out(repo):
    base = repo.commit({"a.py": LONG})
    files, diff = repo.pr(base, repo.commit({"a.py": LONG + b"pr\n"}))
    repo.git("checkout", "-q", "-B", "main", base)
    repo.commit({"a.py": b"base moved\n" + LONG})
    _absent(pr_tree.build(str(repo.path), files, diff), "a.py")


@pytest.mark.parametrize("name", ["../x", "/etc/x", "a/../../x", "a//b", "./a", "", "a\0b", ".git/config", "a/.GIT/hooks/x", None])
@pytest.mark.parametrize("key", ["filename", "previous_filename"])
def test_a_path_outside_the_repository_abandons_the_copy(tmp_path, name, key):
    entry = {"filename": "b.py", "previous_filename": "a.py", "status": "renamed", "sha": "0" * 40, key: name}
    with pytest.raises(pr_tree.Unavailable, match="not a repository path"):
        pr_tree.build(str(tmp_path), [entry], "")


@pytest.mark.parametrize("status", ["added", "removed", "modified"])
def test_a_path_below_a_symlink_never_reaches_the_target(tmp_path, status):
    outside, base = tmp_path / "outside", tmp_path / "base"
    outside.mkdir()
    base.mkdir()
    (outside / "x.py").write_text("keep")
    (base / "link").symlink_to(outside)
    with pytest.raises(pr_tree.Unavailable, match="below a symlink"):
        pr_tree.build(str(base), [{"filename": "link/x.py", "status": status, "sha": "0" * 40}], "")
    assert (outside / "x.py").read_text() == "keep"
    assert os.listdir(outside) == ["x.py"]


@pytest.mark.parametrize("cap, value", [("_MAX_READ_FILE_BYTES", 8), ("_MAX_REBUILT_BYTES", 8)])
def test_files_over_a_size_cap_are_left_out(repo, monkeypatch, cap, value):
    monkeypatch.setattr(pr_tree, cap, value)
    tree, _ = _build(repo, {"z.py": b"1\n"}, {"a.py": b"small\n", "b.py": b"more than eight\n"})
    _absent(tree, "b.py")


def test_too_many_files_or_no_hard_links_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "rt"))
    for name in ("rt", "base"):
        (tmp_path / name).mkdir()
    for name in ("a.py", "b.py"):
        (tmp_path / "base" / name).write_text("1\n")
    with monkeypatch.context() as m:
        m.setattr(pr_tree, "_MAX_FILES", 1)
        with pytest.raises(pr_tree.Unavailable, match="too many files"):
            pr_tree.build(str(tmp_path / "base"), [], "")

    def no_link(*a, **k):
        raise OSError(errno.EXDEV, "cross-device")
    monkeypatch.setattr(pr_tree.os, "link", no_link)
    with pytest.raises(pr_tree.Unavailable, match="hard-linked"):
        pr_tree.build(str(tmp_path / "base"), [], "")
    assert os.listdir(tmp_path / "rt") == []


def test_a_failed_removal_abandons_the_copy(repo, monkeypatch):
    base = repo.commit({"a.py": b"1\n"})
    files, diff = repo.pr(base, repo.commit({"a.py": b"2\n"}))

    unlink, denied = os.unlink, []

    def fail_once(path, *a, **k):
        if str(path).endswith("a.py") and not denied:
            denied.append(path)
            raise PermissionError(path)
        unlink(path, *a, **k)
    monkeypatch.setattr(pr_tree.os, "unlink", fail_once)
    with pytest.raises(pr_tree.Unavailable, match="could not be copied"):
        pr_tree.build(str(repo.path), files, diff)
    assert denied


def test_changed_files_are_new_files_and_the_rest_are_links(repo):
    tree, _ = _build(repo, {"a.py": b"1\n", "same.py": b"1\n"}, {"a.py": b"2\n"})
    base, copy = _inodes(repo.path), _inodes(tree.root)
    assert copy["same.py"] == base["same.py"]
    assert copy["a.py"] != base["a.py"]
    assert (repo.path / "a.py").read_bytes() == b"1\n"


def test_a_write_never_goes_through_a_hard_link(repo, monkeypatch):
    monkeypatch.setattr(pr_tree, "_remove", lambda root, path: None)
    tree, _ = _build(repo, {"a.py": b"1\n"}, {"a.py": b"2\n"})  # asserts that the checkout did not change
    assert tree.unreadable == {"a.py"}


def test_an_incomplete_file_list_falls_back(repo):
    base = repo.commit({"a.py": b"1\n", "b.py": b"1\n"})
    files, diff = repo.pr(base, repo.commit({"a.py": b"2\n", "b.py": b"2\n"}))
    with pytest.raises(pr_tree.Unavailable, match="incomplete"):
        pr_tree.build(str(repo.path), files[:1], diff, 2)


def test_the_copy_has_no_git_directory_and_is_deleted_with_the_object(repo):
    tree, _ = _build(repo, {"a.py": b"1\n"}, {"a.py": b"2\n"})
    root = tree.root
    assert not os.path.exists(os.path.join(root, ".git"))
    assert os.stat(os.path.dirname(root)).st_mode & 0o077 == 0
    del tree
    assert not os.path.exists(root)


def test_cleanup_leaves_the_mode_of_base_files_alone(tmp_path):
    base = tmp_path / "base"
    (base / "locked").mkdir(parents=True)
    kept = base / "locked/a.py"
    kept.write_text("1\n")
    kept.chmod(0o644)
    (base / "locked").chmod(0o555)
    try:
        tree = pr_tree.build(str(base), [], "")
        root = tree.root
        del tree
        assert not os.path.exists(root)
        assert kept.stat().st_mode & 0o777 == 0o644
        assert (base / "locked").stat().st_mode & 0o777 == 0o555
    finally:
        (base / "locked").chmod(0o755)


def _runner(repo, tree, **cfg):
    settings = dict(codebase_src_dir="src", codebase_test_dir="tests", codebase_file_ext=".py",
                    codebase_language="python")
    return tools.ToolRunner(SimpleNamespace(**{**settings, **cfg}), str(repo.path), pr_tree=tree)


@pytest.fixture
def reviewed(repo):
    """One file changed, one added, one test added, one the PR changes that cannot be rebuilt, one untouched."""
    base = repo.commit({"src/a.py": b"def old_name():\n    pass\n", "src/lost.py": b"def stale():\n    helper()\n",
                        "src/same.py": b"def caller():\n    helper()\n", "tests/test_x.py": b"x\n"})
    files, diff = repo.pr(base, repo.commit({
        "src/a.py": b"import os\ndef new_name():\n    helper()\n", "src/b.py": b"def helper():\n    pass\n",
        "tests/test_b.py": b"b\n", "src/lost.py": b"def fresh():\n    helper()\n"}))
    diff = diff.replace("+def fresh():\n", "")
    return repo, pr_tree.build(str(repo.path), files, diff)


def test_every_tool_reads_the_pr_version(reviewed):
    run = _runner(*reviewed).run
    assert "2│ def new_name():" in run("read_file", {"path": "src/a.py"})
    assert "def helper" in run("read_file", {"path": "src/b.py"})
    assert "src/b.py:1:def helper" in run("grep_codebase", {"pattern": "def helper"})
    assert "No matches" in run("grep_codebase", {"pattern": "old_name"})
    assert "src/a.py" in run("find_callers", {"symbol": "helper"})
    assert "tests/test_b.py" in run("find_tests_for", {"target": "src/b.py"})
    assert "b.py" in run("list_dir", {"path": "src"})
    late = _runner(*reviewed).with_deadline(None)
    assert "new_name" in late.run("read_file", {"path": "src/a.py"})
    assert "could not be rebuilt" in late.run("read_file", {"path": "src/lost.py"})


def test_a_file_that_could_not_be_rebuilt_is_reported_and_its_base_version_never_shown(reviewed):
    runner = _runner(*reviewed)
    for path in ("src/lost.py", "./src/lost.py", "src//lost.py"):
        out = runner.run("read_file", {"path": path})
        assert out.startswith("ERROR") and "could not be rebuilt" in out and "stale" not in out
    for name, args in (("grep_codebase", {"pattern": "stale"}), ("find_callers", {"symbol": "stale"}),
                       ("find_tests_for", {"target": "stale"}), ("list_dir", {"path": "src"})):
        out = runner.run(name, args)
        assert "could not be rebuilt and were not searched: src/lost.py" in out, name
        assert "def stale" not in out
    assert "Note:" not in runner.run("read_file", {"path": "src/a.py"})
    assert "Note:" not in runner.run("grep_codebase", {"pattern": "("})  # an error stays an error
    assert runner.run("read_file", "x").startswith("ERROR")


def test_the_note_names_at_most_ten_files():
    tree = SimpleNamespace(root="/nowhere", changed=set(), unreadable={f"f{i:02}.py" for i in range(12)})
    out = tools.ToolRunner(SimpleNamespace(), "", pr_tree=tree)
    out._dispatch = lambda *a: "text"
    note = out.run("grep_codebase", {})
    assert "f09.py and 2 more\ntext" in note and "f10.py" not in note
