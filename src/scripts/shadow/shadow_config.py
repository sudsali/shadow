"""Loads .shadow.yml from the adopter repo's root; env var > .shadow.yml > built-in default.
Common fields (all optional; config.py reads the full set):

    codebase:
      src_dir: src/main/scala       # primary source root
      file_ext: .scala              # default ""
      test_dir: src/test/scala      # default: inferred via _infer_test_dir
      language: scala               # code-fence language for file snippets; default ""
    bot:
      name: shadow                  # marker comment + comment provenance
      escalate_label: needs-human
    models:
      investigator: <model-id>      # default: built-in investigator default
      critic: <model-id>            # default: matches investigator (must support tool use)
      critic_fallback: <model-id>   # default: Opus 4.8; reruns the Critic when its turn is content_filtered
      reporter: <model-id>          # default: built-in Haiku default
    review:
      profile: precise              # or maintainer
      depth: fixed                  # or adaptive (maintainer only): per-finding Critic, per-file budgets by size
      tools_read_pr: false          # or true: the tools read the PR's version of the code
      knowledge_base: true          # or false: leave the knowledge base out of PR reviews

"""
import logging
import os
from pathlib import Path

logger = logging.getLogger("shadow")


def load(repo_root="."):
    """Return the sanitized .shadow.yml dict, or {} if absent or unparseable; path values escaping repo root are dropped.
    repo_root must be the base-branch checkout so a PR cannot ship its own config."""
    path = Path(repo_root) / ".shadow.yml"
    if not path.exists():
        return {}
    try:
        import yaml
    except ImportError:
        logger.warning("pyyaml not installed; .shadow.yml will be ignored")
        return {}
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        logger.warning("Failed to parse .shadow.yml: %s; using defaults", e)
        return {}
    return _sanitize(data)


_PATH_FIELDS = (("codebase", "src_dir"), ("codebase", "test_dir"))


def _sanitize(data):
    """Reject path-shaped values that escape repo root. Mutates `data`."""
    for keys in _PATH_FIELDS:
        val = data
        for k in keys[:-1]:
            if not isinstance(val, dict):
                val = None
                break
            val = val.get(k)
        if not isinstance(val, dict):
            continue
        last = keys[-1]
        raw = val.get(last)
        if not isinstance(raw, str):
            continue
        # env_or strips later, so check the value that will actually be used.
        raw = val[last] = raw.strip()
        if not raw:
            continue
        reason = escapes_repo_root(raw)
        if reason:
            logger.warning(".shadow.yml %s rejected: %s %r", ".".join(keys), reason, raw)
            del val[last]
    return data


def escapes_repo_root(raw):
    """Return why a repo-relative path value would escape the repo root, or ""."""
    # Match the same drive-letter shape as main._canonicalize_path so a legitimate
    # POSIX name like "a:b" isn't rejected as a Windows path.
    if raw.startswith("/") or raw.startswith("\\") or (
        len(raw) >= 3 and raw[0].isascii() and raw[0].isalpha()
        and raw[1] == ":" and raw[2] in ("/", "\\")
    ):
        return "absolute path"
    if ".." in raw.replace("\\", "/").split("/"):
        return "'..' segment in"
    return ""


def get(cfg_dict, *keys, default=None):
    """Walk a nested dict; return `default` if any key is missing."""
    cur = cfg_dict
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur if cur is not None else default


def env_or(name, yaml_value, default):
    """Return env > yaml > default, with both string sides stripped."""
    env = (os.getenv(name) or "").strip()
    if env:
        return env
    if isinstance(yaml_value, str):
        yaml_value = yaml_value.strip()
    if yaml_value not in (None, ""):
        return yaml_value
    return default
