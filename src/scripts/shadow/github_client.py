import datetime
import logging
import os
import re
import time

import requests

logger = logging.getLogger("shadow")

# GitHub 422s bodies above 65,536 UTF-16 units; len() counts codepoints, so emoji undercount.
_GITHUB_COMMENT_MAX_UNITS = 65_536
_COMMENT_TRUNCATE_AT_UNITS = 64_000
_MAX_RUN_PAGES = 5  # 500 runs/window; more than that and the cap is already far exceeded
_COMMENT_TRUNCATE_MARKER = "\n\n_… [truncated by Shadow at 64,000 chars; see workflow artifact for full output]_"


# Cap on one rate-limit wait; longer resets surface the failure instead of blocking act().
_MAX_RETRY_WAIT_SECONDS = 60
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_BASE_DELAY_S = 1.0
_MAX_PAGES = 10
# The map is pasted whole into the system prompt; a huge repo would make Bedrock reject every call.
_MAX_CODEBASE_MAP_CHARS = 50_000


def _is_rate_limited(resp):
    """True for GitHub's primary (403, X-RateLimit-Remaining=0) and secondary (429, or 403 with
    Retry-After) rate limits. A permission 403 won't recover by retry."""
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    return resp.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in resp.headers


def _retry_delay(resp, attempt, base_delay):
    """Return the uncapped backoff in seconds, honoring Retry-After and X-RateLimit-Reset."""
    base = base_delay * (2 ** attempt)
    retry_after = resp.headers.get("Retry-After") if resp is not None else None
    if retry_after and retry_after.isdigit():
        return max(base, int(retry_after))
    reset = resp.headers.get("X-RateLimit-Reset") if resp is not None else None
    try:
        reset_at = int(reset) if reset else 0
    except (TypeError, ValueError):
        reset_at = 0
    if reset_at:
        wait = reset_at - time.time()
        if wait > 0:
            return max(base, wait)
    return base


def _retry_request(func, max_attempts=_DEFAULT_MAX_ATTEMPTS,
                   base_delay=_DEFAULT_BASE_DELAY_S, sleep_fn=None, idempotent=True):
    """Run `func()` and return its last Response, retrying rate limits, plus 5xx and connection errors when idempotent.
    Non-idempotent calls skip 5xx retries and retry only connect timeouts; the last Response may be a 5xx."""
    if sleep_fn is None:
        sleep_fn = time.sleep
    for attempt in range(max_attempts):
        try:
            resp = func()
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            # A POST may have landed before a read timeout or reset; only a connect timeout is safe to resend.
            if not idempotent and not isinstance(e, requests.exceptions.ConnectTimeout):
                raise
            if attempt < max_attempts - 1:
                sleep_fn(min(base_delay * (2 ** attempt), _MAX_RETRY_WAIT_SECONDS))
                continue
            raise
        rate_limited = _is_rate_limited(resp)
        if ((resp.status_code >= 500 and idempotent) or rate_limited) and attempt < max_attempts - 1:
            delay = _retry_delay(resp, attempt, base_delay)
            if rate_limited and delay > _MAX_RETRY_WAIT_SECONDS:
                return resp
            sleep_fn(min(delay, _MAX_RETRY_WAIT_SECONDS))
            continue
        return resp


def _truncate_comment_body(body):
    """Return body truncated by UTF-16 units to fit GitHub's cap; non-strings become ""."""
    if not isinstance(body, str):
        return ""
    if not body:
        return body
    encoded = body.encode("utf-16-le")
    if len(encoded) <= _GITHUB_COMMENT_MAX_UNITS * 2:
        return body
    truncated = encoded[: _COMMENT_TRUNCATE_AT_UNITS * 2].decode(
        "utf-16-le", errors="ignore"
    )
    return truncated + _COMMENT_TRUNCATE_MARKER


class GitHubClient:
    def __init__(self, cfg):
        self._token = cfg.github_token
        self._repo = cfg.repo
        self._timeout = cfg.github_api_timeout
        self._dry_run = cfg.dry_run
        self._cfg = cfg
        self._repo_root = os.getenv("GITHUB_WORKSPACE", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
        self._headers = {
            "Authorization": f"token {self._token}",
            "Accept": "application/vnd.github.v3+json",
        }

    @property
    def repo_root(self):
        """Absolute path to the checked-out repo (GITHUB_WORKSPACE in CI)."""
        return self._repo_root

    def get_issue(self, number):
        return self._get(f"/repos/{self._repo}/issues/{number}")

    def _paginate(self, path, fail_if_capped=False):
        """Return all items, or None if any page fetch failed so a failure never reads as "no data"."""
        items = []
        for page in range(1, _MAX_PAGES + 1):
            batch = self._get(f"{path}?per_page=100&page={page}")
            if batch is None:
                return None
            if not batch:
                break
            items.extend(batch)
            if len(batch) < 100:
                break
        else:
            if fail_if_capped:
                logger.warning("%s has more than %d items; refusing a list that may miss the newest", path, len(items))
                return None
        return items

    def get_comments(self, number):
        # Oldest-first, so a capped list drops the newest comments that the follow-up guards read.
        return self._paginate(f"/repos/{self._repo}/issues/{number}/comments", fail_if_capped=True)

    def get_pr(self, number):
        return self._get(f"/repos/{self._repo}/pulls/{number}")

    def get_pr_diff(self, number):
        """Return the PR's unified diff, or None on any failure; never "" for a failure, which would read as clean."""
        headers = {**self._headers, "Accept": "application/vnd.github.v3.diff"}
        try:
            resp = _retry_request(lambda: requests.get(
                f"https://api.github.com/repos/{self._repo}/pulls/{number}",
                headers=headers, timeout=self._timeout,
            ))
            if resp is None or resp.status_code != 200:
                logger.warning("PR diff fetch failed: status=%s",
                               resp.status_code if resp is not None else "no_response")
                return None
            return resp.text
        except (requests.RequestException, ValueError) as e:
            logger.error(f"PR diff fetch failed: {e}")
            return None

    def get_compare_diff(self, base_sha, head_sha):
        """Return the base...head diff, None on fetch failure (e.g. force-pushed base), "" only for a missing SHA."""
        if not base_sha or not head_sha:
            return ""
        headers = {**self._headers, "Accept": "application/vnd.github.v3.diff"}
        try:
            resp = _retry_request(lambda: requests.get(
                f"https://api.github.com/repos/{self._repo}/compare/{base_sha}...{head_sha}",
                headers=headers, timeout=self._timeout,
            ))
            if resp is None or resp.status_code != 200:
                status = resp.status_code if resp is not None else "no_response"
                logger.warning(f"Compare API {base_sha[:7]}...{head_sha[:7]}: {status}")
                return None
            return resp.text
        except (requests.RequestException, ValueError) as e:
            logger.error(f"Compare diff failed: {e}")
            return None

    def get_ci_status(self, sha):
        """Return (passed, summary): True all green, False something failed, None pending or unknown."""
        status = self._get(f"/repos/{self._repo}/commits/{sha}/status")
        if status is None:
            return None, "CI status unavailable"
        combined_state = status.get("state", "pending")

        check_data = self._get(f"/repos/{self._repo}/commits/{sha}/check-runs?per_page=100")
        if check_data is None:
            return None, "CI status unavailable"  # unread check runs must not read as green
        runs = check_data.get("check_runs", [])
        unread = check_data.get("total_count", len(runs)) - len(runs)

        workflow_name = os.getenv("GITHUB_WORKFLOW", "")
        bot_prefix = workflow_name.lower() + " / " if workflow_name else ""
        external_runs = [
            r for r in runs
            if not (bot_prefix and r.get("name", "").lower().startswith(bot_prefix))
        ]

        failed = []
        pending = []
        for r in external_runs:
            name = r.get("name") or "(unnamed)"
            if r.get("status") != "completed":
                pending.append(name)
            elif r.get("conclusion") not in ("success", "neutral", "skipped"):
                failed.append(name)

        if failed:
            return False, f"CI failing: {', '.join(failed)}"
        if isinstance(unread, int) and unread > 0:
            pending.append(f"{unread} more checks not read")
        if pending:
            return None, f"CI pending: {', '.join(pending)}"
        if combined_state == "failure":
            return False, "CI failing (status checks)"
        # GitHub reports "pending" with total_count 0 when a commit has only check runs and no statuses.
        if combined_state == "pending" and status.get("total_count", 1):
            return None, "CI pending (status checks)"
        return True, "CI passed"

    def get_pr_files(self, number):
        """Return the PR's files (None on failure), capped at _MAX_PAGES x 100 so a huge PR cannot burn the budget."""
        return self._paginate(f"/repos/{self._repo}/pulls/{number}/files")

    def get_pr_review_comments(self, number):
        return self._paginate(f"/repos/{self._repo}/pulls/{number}/comments")

    def count_recent_workflow_runs_for_item(self, item_number,
                                            since_minutes=60):
        """Return how many other runs of this workflow hit the same item in the window, or None on API error.
        Issue runs match only if the caller workflow puts `#<n>` in its `run-name:` (see examples/caller-workflow.yml)."""
        try:
            since = (datetime.datetime.now(datetime.timezone.utc)
                     - datetime.timedelta(minutes=since_minutes))
            since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
            url = f"https://api.github.com/repos/{self._repo}/actions/runs"
            runs = []
            for page in range(1, _MAX_RUN_PAGES + 1):
                params = {"created": f">={since_iso}", "per_page": 100, "page": page}
                resp = _retry_request(lambda: requests.get(
                    url, headers=self._headers, params=params, timeout=self._timeout))
                if resp.status_code != 200:
                    logger.warning("Workflow runs API: %d", resp.status_code)
                    return None
                batch = (resp.json() or {}).get("workflow_runs") or []
                runs.extend(batch)
                if len(batch) < 100:
                    break
            target = str(item_number)
            this_workflow = os.getenv("GITHUB_WORKFLOW", "")
            self_run_id = os.getenv("GITHUB_RUN_ID", "")
            count = 0
            needle = re.compile(rf"#\s*{re.escape(target)}\b")
            for r in runs:
                if str(r.get("id") or "") == self_run_id:
                    continue
                if this_workflow and (r.get("name") or "") != this_workflow:
                    continue
                pr_match = any(
                    str((pr or {}).get("number") or "") == target
                    for pr in (r.get("pull_requests") or [])
                )
                if pr_match:
                    count += 1
                    continue
                name = r.get("name") or ""
                display = r.get("display_title") or ""
                if needle.search(name) or needle.search(display):
                    count += 1
            return count
        except (requests.RequestException, ValueError, TypeError, KeyError) as e:
            logger.warning("Workflow runs API failed (%s); skipping rate limit",
                           type(e).__name__)
            return None

    def get_codebase_map(self):
        """List source files (excluding tests) as relative paths."""
        src_dir = self._cfg.codebase_src_dir
        file_ext = self._cfg.codebase_file_ext
        full_dir = os.path.join(self._repo_root, src_dir)
        prefix = self._repo_root.rstrip("/") + "/"
        try:
            paths = []
            for root, dirs, files in os.walk(full_dir):
                dirs[:] = [d for d in dirs if d not in ("examples", "__pycache__", ".git", "tests", "test")]
                for f in files:
                    if file_ext and f.endswith(file_ext):  # unset file_ext must not match every file
                        full = os.path.join(root, f)
                        rel = full[len(prefix):] if full.startswith(prefix) else full
                        paths.append(rel)
            listing = "\n".join(sorted(paths))
            if len(listing) > _MAX_CODEBASE_MAP_CHARS:
                listing = listing[:listing.rfind("\n", 0, _MAX_CODEBASE_MAP_CHARS + 1)]
            return listing
        except Exception as e:
            logger.error(f"Codebase map failed: {e}")
            return ""

    def read_local_file(self, path):
        repo_root = os.path.realpath(self._repo_root)
        if repo_root == "/":
            logger.error("Blocked: repo root is /")
            return ""
        full_path = os.path.realpath(os.path.join(self._repo_root, path))
        if not (full_path.startswith(repo_root + os.sep) or full_path == repo_root):
            logger.error("Blocked path traversal (%d chars)", len(str(path)))  # the model chose the path
            return ""
        try:
            with open(full_path, "r", errors="replace") as f:
                return f.read()
        except Exception:
            return ""

    def get_file_content(self, path, repo=None):
        target = repo or self._repo
        url = f"https://api.github.com/repos/{target}/contents/{path}"
        headers = {**self._headers, "Accept": "application/vnd.github.v3.raw"}
        try:
            resp = requests.get(url, headers=headers, timeout=self._timeout)
            return resp.text if resp.status_code == 200 else ""
        except Exception as e:
            logger.error("File fetch failed (%s)", type(e).__name__)  # the model chose the path, and the error repeats it
            return ""

    def post_comment(self, number, body):
        if self._dry_run:
            # One line: a model-written line break could start a forged "::error::" workflow command.
            logger.info("[DRY RUN] Comment on #%s: %s...", number, re.sub(r"[\x00-\x1f\x7f\x85\u2028\u2029]", " ", str(body)[:80]))
            return True
        body = _truncate_comment_body(body)
        return self._post(f"/repos/{self._repo}/issues/{number}/comments", {"body": body})

    def post_pr_review(self, number, summary, inline_comments, event="COMMENT",
                       commit_id=""):
        if self._dry_run:
            logger.info(
                "[DRY RUN] PR review on #%s: %d inline comments, event=%s, commit_id=%s",
                number, len(inline_comments), event, commit_id or "(current head)")
            return True

        valid_lines = self._get_valid_diff_lines(number)

        projection = []
        groups = {}
        for position, ic in enumerate(inline_comments):
            standalone = ic.get("standalone")
            if isinstance(standalone, list) and standalone:
                groups[position] = ic
                projection.extend((entry, position) for entry in standalone)
            else:
                projection.append((ic, None))
        if any("order" in ic for ic, _group in projection):
            projection = [
                item for _position, item in sorted(
                    enumerate(projection),
                    key=lambda positioned: positioned[1][0].get("order", positioned[0]),
                )
            ]

        def inline_payload(ic):
            line = ic.get("line")
            path = ic.get("file", "")
            if not (line and path in valid_lines and line in valid_lines[path]):
                return None
            entry = {"path": path, "body": ic["comment"], "line": line, "side": "RIGHT"}
            start = ic.get("start_line")
            # GitHub 422s the whole review if a range leaves its hunk; contiguous valid lines stay in one hunk.
            if isinstance(start, int) and not isinstance(start, bool) and 0 < start < line \
                    and all(n in valid_lines[path] for n in range(start, line + 1)):
                entry.update(start_line=start, start_side="RIGHT")
            return entry

        classified = [(ic, group, inline_payload(ic)) for ic, group in projection]
        kept_groups = {}
        for group, ic in groups.items():
            payload = inline_payload(ic)
            if payload is not None and all(
                    member_payload is not None
                    for _member, member_group, member_payload in classified
                    if member_group == group):
                kept_groups[group] = payload

        valid_comments = []
        invalid_comments = []
        emitted_groups = set()
        for ic, group, payload in classified:
            if group in kept_groups:
                if group not in emitted_groups:
                    valid_comments.append(kept_groups[group])
                    emitted_groups.add(group)
            elif payload is not None:
                valid_comments.append(payload)
            else:
                invalid_comments.append(ic)

        body = summary
        if invalid_comments:
            body += "\n\n**Additional feedback:**\n"
            for ic in invalid_comments:
                line_ref = f":{ic['line']}" if ic.get('line') else ""
                body += f"\n`{ic['file']}{line_ref}` — {ic['comment']}\n"

        body = _truncate_comment_body(body)
        valid_comments = [
            {**c, "body": _truncate_comment_body(c["body"])} for c in valid_comments
        ]

        payload = {"body": body, "event": event}
        # Without commit_id, a push between analyze and act binds old-code analysis to the new head.
        if commit_id:
            payload["commit_id"] = commit_id
        if valid_comments:
            payload["comments"] = valid_comments

        try:
            resp = _retry_request(
                lambda: requests.post(
                    f"https://api.github.com/repos/{self._repo}/pulls/{number}/reviews",
                    headers=self._headers, json=payload, timeout=self._timeout,
                ),
                idempotent=False,
            )
            if resp is not None and resp.status_code in (200, 201):
                return True
            if resp is not None and resp.status_code >= 500:
                # The review may have been stored anyway; a fallback comment could duplicate it.
                logger.error(f"PR review API failed: {resp.status_code}")
                return False
            if resp is not None:
                # The error body can echo the model-written request, and Actions logs may be public.
                logger.error(f"PR review API failed: {resp.status_code}, falling back to comment")
        except requests.exceptions.ConnectTimeout as e:
            logger.error(f"PR review API failed: {type(e).__name__}, falling back to comment")
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            # The review may have landed before the reset or timeout; a fallback comment could duplicate it.
            logger.error(f"PR review API failed after sending: {type(e).__name__}; not falling back")
            return False
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"PR review API failed: {type(e).__name__}, falling back to comment")

        body = summary
        if projection:
            body += "\n\n**Inline feedback:**\n"
            for ic, _group in projection:
                line_ref = f":{ic['line']}" if ic.get('line') else ""
                body += f"\n`{ic['file']}{line_ref}` — {ic['comment']}\n"
        body = _truncate_comment_body(body)
        return self._post(f"/repos/{self._repo}/issues/{number}/comments", {"body": body})

    def _get_valid_diff_lines(self, number):
        """Extract valid right-side line numbers from each file's diff hunks."""
        valid = {}
        files = self.get_pr_files(number) or []
        for f in files:
            path = f.get("filename", "")
            patch = f.get("patch", "")
            if not patch:
                continue
            lines = set()
            current_line = None
            for line in patch.split("\n"):
                hunk = re.match(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@', line)
                if hunk:
                    current_line = int(hunk.group(1))
                    continue
                if current_line is None:
                    continue
                if line.startswith("-"):
                    continue
                if line.startswith("\\"):
                    continue
                lines.add(current_line)
                current_line += 1
            valid[path] = lines
        return valid

    def add_labels(self, number, labels):
        if not labels:
            return True
        if self._dry_run:
            logger.info(f"[DRY RUN] Labels on #{number}: {labels}")
            return True
        return self._post(f"/repos/{self._repo}/issues/{number}/labels", {"labels": labels}, idempotent=True)

    def _get(self, path):
        try:
            resp = _retry_request(
                lambda: requests.get(
                    f"https://api.github.com{path}", headers=self._headers,
                    timeout=self._timeout,
                ),
            )
            if resp is not None and resp.status_code == 200:
                return resp.json()
            if resp is not None:
                logger.error(f"GET {path}: {resp.status_code}")
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"GET {path}: {type(e).__name__}")
        return None

    def _post(self, path, payload, idempotent=False):
        try:
            resp = _retry_request(
                lambda: requests.post(
                    f"https://api.github.com{path}", headers=self._headers,
                    json=payload, timeout=self._timeout,
                ),
                idempotent=idempotent,
            )
            if resp is not None and resp.status_code in (200, 201):
                return True
            if resp is not None:
                logger.error(f"POST {path}: {resp.status_code}")
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error(f"POST {path}: {type(e).__name__}")
        return False
