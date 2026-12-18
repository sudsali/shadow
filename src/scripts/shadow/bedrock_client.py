import logging
import threading
import time
from typing import Optional, Tuple

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, BotoCoreError

logger = logging.getLogger("shadow")

_CIRCUIT_BREAKER_THRESHOLD = 3
_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 60
# guardContent is capped near 25K characters; beyond it Converse raises ValidationException.
_GUARD_CONTENT_MAX_CHARS = 20_000


def fit_for_guardrail(text):
    """Keep the start (title, body) and end (newest comments) of an over-long untrusted prompt."""
    if len(text) <= _GUARD_CONTENT_MAX_CHARS:
        return text
    logger.warning("Untrusted prompt is %d chars; truncating its middle to fit the guardrail cap", len(text))
    half = _GUARD_CONTENT_MAX_CHARS // 2
    return text[:half] + "\n[...truncated...]\n" + text[-half:]


def error_label(exc):
    """Exception class plus the AWS error code; never the message, which can echo request content or bucket and key names."""
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    return f"{type(exc).__name__} ({code})" if code else type(exc).__name__


def _is_throttling_error(exc):
    """True for a Bedrock throttle ClientError, so callers can SKIP (rerun later) instead of escalating."""
    if not isinstance(exc, ClientError):
        return False
    code = ""
    try:
        code = (exc.response or {}).get("Error", {}).get("Code", "") or ""
    except (AttributeError, TypeError):
        return False
    return code == "ThrottlingException" or code == "TooManyRequestsException"

class BedrockClient:
    def __init__(self, cfg):
        self._model_id = cfg.bedrock_model_id
        self._default_timeout = cfg.bedrock_timeout
        self._client = boto3.client(
            "bedrock-runtime",
            config=BotoConfig(
                read_timeout=self._default_timeout,
                connect_timeout=self._default_timeout,
                retries={"max_attempts": 3, "mode": "adaptive"},
            ),
        )
        self._guardrail_id = cfg.guardrail_id
        self._guardrail_version = cfg.guardrail_version
        # Per-model breaker: Reporter (Haiku) and Investigator/Critic (Opus) default to separate throttle pools.
        self._failures = {}
        self._open_models = {}  # model_id -> when the breaker opened
        # (model_id, exception_class_name or unfinished stopReason, monotonic_timestamp, is_throttle) or None.
        self._last_failure = None
        self._timeout_clients = {}
        # Parallel Critic runs share this client: breaker bookkeeping and the timeout-client cache are read-modify-writes.
        self._lock = threading.Lock()
        self._thread = threading.local()

    def _client_for_timeout(self, timeout_seconds):
        """Return a client whose read_timeout is at most timeout_seconds, with a single attempt."""
        # The default client can spend 3 attempts × read_timeout, so it's only safe with that much left.
        if timeout_seconds is None or timeout_seconds >= 3 * self._default_timeout:
            return self._client
        timeout_seconds = max(1, min(timeout_seconds, self._default_timeout))  # botocore rejects 0
        # Whole-second buckets so a shrinking budget reuses a client instead of rebuilding one per turn.
        bucket = int(timeout_seconds)
        # boto3's default session is not thread-safe, so clients are also built under the lock.
        with self._lock:
            client = self._timeout_clients.get(bucket)
            if client is None:
                client = boto3.client(
                    "bedrock-runtime",
                    config=BotoConfig(
                        read_timeout=bucket,
                        connect_timeout=bucket,
                        retries={"max_attempts": 1, "mode": "standard"},
                    ),
                )
                self._timeout_clients[bucket] = client
        return client

    def is_model_available(self, model_id):
        # After the cooldown one probe may pass: a failure re-opens the breaker, a success closes it.
        opened = self._open_models.get(model_id or self._model_id)
        return opened is None or time.monotonic() - opened >= _CIRCUIT_BREAKER_COOLDOWN_SECONDS

    def _breaker_skips(self, model_id):
        if self.is_model_available(model_id):
            return False
        logger.warning("Circuit breaker open for %s, skipping", model_id)
        # A skipped call has no outcome of its own, so it takes the breaker's cause rather than this thread's last call.
        self._thread.throttled = self.last_failure_was_throttle()
        return True

    def _record_success(self, model_id):
        self._thread.throttled = False
        with self._lock:
            self._failures[model_id] = 0
            self._open_models.pop(model_id, None)
            # Stale throttle attribution would turn a later empty result into a SKIP that needed to ESCALATE.
            self._last_failure = None

    def _record_failure(self, model_id, exc):
        self._thread.throttled = _is_throttling_error(exc)
        with self._lock:
            n = self._failures.get(model_id, 0) + 1
            self._failures[model_id] = n
            self._last_failure = (
                model_id,
                type(exc).__name__,
                time.monotonic(),
                _is_throttling_error(exc),
            )
            if n >= _CIRCUIT_BREAKER_THRESHOLD:
                self._open_models[model_id] = time.monotonic()
        logger.error(
            f"Bedrock failed for {model_id} ({n}/{_CIRCUIT_BREAKER_THRESHOLD}): {error_label(exc)}"
        )

    def _record_unfinished(self, model_id, reason):
        """Record a reply the model did not finish (guardrail, max_tokens, ...) as the last failure without counting it toward the breaker."""
        self._thread.throttled = False
        with self._lock:
            self._last_failure = (
                model_id,
                reason,
                time.monotonic(),
                False,  # never a throttle
            )

    def last_failed_model(self) -> Optional[Tuple[str, str]]:
        """Return (model_id, exception class or unfinished stopReason) of the latest failure, or None; a success clears it."""
        if self._last_failure is None:
            return None
        model_id, exc_name, _ts, _is_throttle = self._last_failure
        return (model_id, exc_name)

    def this_thread_was_throttled(self) -> bool:
        """True iff this thread's latest Bedrock call was throttled; another thread's success cannot clear it."""
        return getattr(self._thread, "throttled", False)

    def last_failure_was_throttle(self) -> bool:
        """True iff the most recent failure was a throttle, so callers SKIP instead of escalating."""
        return self._last_failure is not None and self._last_failure[3]

    @property
    def has_guardrail(self):
        """Whether a guardrail is configured on this client."""
        return bool(self._guardrail_id)

    def invoke(self, system_prompt, user_prompt, max_tokens=4096,
               json_schema=None, cache_prefix=False, model_id=None):
        """Converse call returning only the text (None on failure). The guardrail scans only the
        user message. cache_prefix adds a cachePoint after a system prompt that repeats across calls."""
        return self.invoke_with_usage(system_prompt, user_prompt, max_tokens, json_schema,
                                      model_id=model_id, cache_prefix=cache_prefix)[0]

    def invoke_with_usage(self, system_prompt, user_prompt, max_tokens=4096,
                           json_schema=None, timeout_seconds=None, model_id=None, cache_prefix=False,
                           untrusted_text=None):
        """Like invoke() but returns (text, usage); (None, {}) on failure.
        untrusted_text, when set, is the only part sent as guardContent (cap ~25K) and must be
        the untrusted slice of user_prompt; without it the whole user_prompt is guarded."""
        effective_model = model_id or self._model_id
        if self._breaker_skips(effective_model):
            return None, {}
        try:
            if self._guardrail_id and untrusted_text:
                # The slice is already inside user_prompt; send it once, in the guarded block.
                trusted = user_prompt.replace(untrusted_text, "", 1).strip()
                user_content = ([{"text": trusted}] if trusted else []) + [
                    {"guardContent": {"text": {"text": fit_for_guardrail(untrusted_text)}}}]
            elif self._guardrail_id:
                user_content = [{"guardContent": {"text": {"text": fit_for_guardrail(user_prompt)}}}]
            else:
                user_content = [{"text": user_prompt}]
            kwargs = {
                "modelId": effective_model,
                "messages": [{"role": "user", "content": user_content}],
                "inferenceConfig": {"maxTokens": max_tokens},
            }
            if system_prompt:
                kwargs["system"] = [{"text": system_prompt}]
                if cache_prefix:
                    kwargs["system"].append({"cachePoint": {"type": "default"}})
            if json_schema:
                kwargs["outputConfig"] = {
                    "textFormat": {
                        "type": "json_schema",
                        "structure": {"jsonSchema": {
                            "schema": json_schema,
                            "name": "bot_response",
                        }},
                    }
                }
            if self._guardrail_id:
                kwargs["guardrailConfig"] = {
                    "guardrailIdentifier": self._guardrail_id,
                    "guardrailVersion": self._guardrail_version,
                }
            client = self._client_for_timeout(timeout_seconds)
            resp = client.converse(**kwargs)
            if resp.get("stopReason") == "guardrail_intervened":
                # The trace can carry the matched secret or PII, and Actions logs may be public.
                logger.warning("Guardrail intervened: stopReason=guardrail_intervened")
                self._record_unfinished(effective_model, "GuardrailIntervention")
                return None, resp.get("usage", {}) or {}
            if resp.get("stopReason") != "end_turn":
                # Only an end_turn reply is a complete answer.
                logger.warning("Bedrock turn incomplete: stopReason=%s", resp.get("stopReason"))
                self._record_unfinished(effective_model, f"stopReason={resp.get('stopReason')}")
                return None, resp.get("usage", {}) or {}
            output = resp.get("output", {}).get("message", {}).get("content", [])
            if not output:
                raise ValueError("Empty Bedrock response")
            self._record_success(effective_model)
            usage = resp.get("usage", {}) or {}
            logger.info(
                "Bedrock: input=%s, output=%s, cacheRead=%s, cacheWrite=%s",
                usage.get("inputTokens"), usage.get("outputTokens"),
                usage.get("cacheReadInputTokens"), usage.get("cacheWriteInputTokens"),
            )
            # A reasoning block can precede the answer, so join every text block.
            return "\n".join(b["text"] for b in output if b.get("text")).strip(), usage
        except (ClientError, BotoCoreError, ValueError, KeyError, ConnectionError) as e:
            self._record_failure(effective_model, e)
            return None, {}

    def converse_with_tools(self, system_prompt, messages, tool_specs,
                             max_tokens=8000, model_id=None, timeout_seconds=None):
        """One Converse turn; returns the raw response, or None on failure, guardrail or open circuit.
        Keep tool_specs set whenever history holds toolUse/toolResult blocks (Bedrock validates them),
        and keep model_id fixed within one loop (switching invalidates the cache)."""
        effective_model = model_id or self._model_id
        if self._breaker_skips(effective_model):
            return None
        try:
            wrapped_messages = self._wrap_first_user_for_guardrail(messages)
            # Opus 4.x and Haiku 4.5 need >=4,096 tokens before a cachePoint; smaller first-turn tails no-op.
            wrapped_messages = self._append_tail_cache_point(wrapped_messages)
            kwargs = {
                "modelId": effective_model,
                "messages": wrapped_messages,
                "inferenceConfig": {"maxTokens": max_tokens},
            }
            if tool_specs:
                kwargs["toolConfig"] = {"tools": tool_specs}
            if system_prompt:
                kwargs["system"] = [
                    {"text": system_prompt},
                    {"cachePoint": {"type": "default"}},
                ]
            if self._guardrail_id:
                kwargs["guardrailConfig"] = {
                    "guardrailIdentifier": self._guardrail_id,
                    "guardrailVersion": self._guardrail_version,
                }
            resp = self._client_for_timeout(timeout_seconds).converse(**kwargs)
            if resp.get("stopReason") == "guardrail_intervened":
                logger.warning("Guardrail intervened on tool-use turn: stopReason=guardrail_intervened")
                self._record_unfinished(effective_model, "GuardrailIntervention")
                return None
            self._record_success(effective_model)
            return resp
        except (ClientError, BotoCoreError, ValueError, TypeError, ConnectionError) as e:
            self._record_failure(effective_model, e)
            return None

    def _append_tail_cache_point(self, messages):
        """Return a new list with a cachePoint on the last message; never mutates `messages`."""
        if not messages:
            return messages
        last = messages[-1]
        content = list(last.get("content") or [])
        if content and isinstance(content[-1], dict) and "cachePoint" in content[-1]:
            return messages
        content.append({"cachePoint": {"type": "default"}})
        return messages[:-1] + [{**last, "content": content}]

    def _wrap_first_user_for_guardrail(self, messages):
        """Wrap the first user message's text blocks in guardContent.
        If that message already has a guardContent block, every text block in it passes through unguarded."""
        if not self._guardrail_id or not messages:
            return messages
        out = []
        guarded = False
        for msg in messages:
            if not guarded and msg.get("role") == "user":
                content = msg.get("content", [])
                if any("guardContent" in block for block in content):
                    out.append(msg)
                    guarded = True
                    continue
                new_content = []
                for block in content:
                    if "text" in block:
                        new_content.append({"guardContent": {"text": {"text": block["text"]}}})
                    else:
                        new_content.append(block)
                out.append({**msg, "content": new_content})
                guarded = True
            else:
                out.append(msg)
        return out
