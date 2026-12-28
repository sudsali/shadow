"""Multi-turn Bedrock Converse tool-use loop with budget caps and a final commit phase."""
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional

from . import findings
from .bedrock_client import fit_for_guardrail
from .sanitizer import sanitize
from .tools import DEFAULT_PER_TOOL_CALL_CAPS, _truncate
from .untrusted import clean_code

logger = logging.getLogger("shadow")


@dataclass
class AgentCaps:
    """Per-agent budgets enforced by the loop."""
    max_turns: int = 15
    max_tool_calls: int = 50
    max_tool_output_chars: int = 400_000
    per_tool_max_calls: Dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_PER_TOOL_CALL_CAPS)
    )
    max_tokens_per_call: int = 8000


@dataclass
class AgentResult:
    """Outcome of an agent loop run. `text` aggregates assistant text from every
    turn; `error` is a one-line label for logs."""
    text: str = ""
    turns: int = 0
    tool_calls: int = 0
    tool_output_chars: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    max_turns_reached: bool = False
    commit_phase_ran: bool = False
    error: Optional[str] = None
    incomplete: Optional[str] = None  # error label when the run ended early without a commit phase
    model_id: Optional[str] = None  # set only when a fallback model produced this result
    unverified: int = 0  # candidate findings without a checked verdict; nonzero blocks the clean marker
    tool_trace: List[Dict[str, Any]] = field(default_factory=list)
    findings: List[Dict[str, Any]] = field(default_factory=list)  # accepted record_finding records, in first-call order
    missed: int = 0  # findings the model wrote or tried to record that never reached `findings`
    miss_kinds: Dict[str, int] = field(default_factory=dict)
    repair_turns: int = 0


# A Bedrock call with less than this left would time out and count against the circuit breaker.
_MIN_CALL_SECONDS = 5


def _time_left(deadline):
    return None if deadline is None else deadline - time.monotonic()


def _out_of_time(deadline):
    return deadline is not None and _time_left(deadline) < _MIN_CALL_SECONDS


def run(
    bedrock_client,
    agent_name: str,
    system_prompt: str,
    user_prompt: str,
    tool_specs: List[Dict[str, Any]],
    tool_runner,
    caps: AgentCaps,
    pipeline_deadline: Optional[float] = None,
    untrusted_user_prompt: Optional[str] = None,
    commit_phase_user_prompt: Optional[str] = None,
    model_id: Optional[str] = None,
    repair=None,
):
    """Run the tool-use loop and return an AgentResult.

    user_prompt is trusted; PR/issue input must go in untrusted_user_prompt (guardrail-scanned).
    Without commit_phase_user_prompt, an exhausted budget ends the loop with no final text turn.
    """
    result = AgentResult()
    messages = [{
        "role": "user",
        "content": _build_user_content(
            user_prompt, untrusted_user_prompt,
            has_guardrail=getattr(bedrock_client, "has_guardrail", False),
        ),
    }]
    per_tool_calls = defaultdict(int)
    retried_empty_tool_use = False

    def _finalize(termination_reason: Optional[str] = None, budget_exhausted: bool = False):
        if termination_reason and not result.error:
            result.error = termination_reason
        if commit_phase_user_prompt and budget_exhausted:
            _run_commit_phase(
                bedrock_client, agent_name, system_prompt, messages,
                commit_phase_user_prompt, tool_specs, caps, result, pipeline_deadline,
                tool_runner=tool_runner, model_id=model_id,
            )
        result.text = _aggregate_all_assistant_text(messages)
        result.incomplete = None if result.commit_phase_ran else result.error
        if (getattr(tool_runner, "records_findings", False) and repair is not None
                and result.incomplete is None and not _out_of_time(pipeline_deadline)):
            repair_prompt = repair(result.text)
            if repair_prompt:
                tool_runner.start_repair()
                error = result.error
                _, finished = _record_only_turn(
                    bedrock_client, agent_name, system_prompt, messages, repair_prompt,
                    tool_specs, caps, result, pipeline_deadline, tool_runner,
                    model_id=model_id,
                )
                result.error = error  # the run already finished; a cut-off repair turn shows only in repair_turns
                # Only a finished repair turn can clear a miss the caller has no ID for.
                result.repair_turns = int(finished)
                result.text = _aggregate_all_assistant_text(messages)
        if getattr(tool_runner, "records_findings", False):
            result.findings = tool_runner.records()
        return result

    for turn in range(max(0, caps.max_turns)):
        result.turns = turn + 1

        if _out_of_time(pipeline_deadline):
            logger.warning(
                "[%s turn=%d] pipeline wall-clock reached, terminating",
                agent_name, turn + 1,
            )
            return _finalize("pipeline wall-clock deadline reached", budget_exhausted=True)

        try:
            resp = bedrock_client.converse_with_tools(
                system_prompt=system_prompt,
                messages=messages,
                tool_specs=tool_specs,
                max_tokens=caps.max_tokens_per_call,
                model_id=model_id,
                timeout_seconds=_time_left(pipeline_deadline),
            )
        # Narrow catch so MemoryError/KeyboardInterrupt/SystemExit still propagate.
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.error("[%s turn=%d] bedrock error: %s", agent_name, turn + 1, type(e).__name__)
            return _finalize(f"bedrock error: {type(e).__name__}")

        if resp is None:
            return _finalize("bedrock returned None (circuit-breaker or transient failure)")

        usage = resp.get("usage") or {}
        result.input_tokens += usage.get("inputTokens") or 0
        result.output_tokens += usage.get("outputTokens") or 0
        result.cache_read_tokens += usage.get("cacheReadInputTokens") or 0
        result.cache_write_tokens += usage.get("cacheWriteInputTokens") or 0
        logger.debug(
            "[%s turn=%d] in=%d out=%d cacheR=%d cacheW=%d",
            agent_name, turn + 1, result.input_tokens, result.output_tokens,
            result.cache_read_tokens, result.cache_write_tokens,
        )

        msg = resp.get("output", {}).get("message", {})
        if not msg:
            return _finalize("empty bedrock message")
        messages.append(msg)

        stop = resp.get("stopReason")
        if stop == "end_turn":
            return _finalize(None)
        if stop != "tool_use":
            # Any stop but end_turn (max_tokens, content_filtered, malformed_model_output, ...) means the turn did not finish.
            logger.warning("[%s turn=%d] stopped early: %s", agent_name, turn + 1, stop)
            return _finalize(stop or "missing stopReason")

        tool_results = _run_tool_calls(
            msg, agent_name, turn + 1, tool_runner, caps, result, per_tool_calls,
        )
        if not tool_results:
            if retried_empty_tool_use or turn + 1 >= caps.max_turns:
                return _finalize("stopReason was tool_use but no toolUse blocks emitted")
            # Models intermittently stop on tool_use without the block, so the same turn is resampled once.
            logger.warning("[%s turn=%d] tool_use stop with no toolUse block; retrying the turn", agent_name, turn + 1)
            retried_empty_tool_use = True
            messages.pop()
            continue

        # Append before the cap check: Bedrock rejects a tool_use turn with no following toolResult.
        messages.append({"role": "user", "content": tool_results})

        if (result.tool_calls >= caps.max_tool_calls
                or result.tool_output_chars >= caps.max_tool_output_chars):
            logger.info("[%s turn=%d] structural cap hit", agent_name, turn + 1)
            return _finalize("structural cap hit; terminating before next turn", budget_exhausted=True)

    result.max_turns_reached = True
    logger.warning("[%s] max_turns (%d) reached", agent_name, caps.max_turns)
    return _finalize(f"max_turns ({caps.max_turns}) reached", budget_exhausted=True)


def _run_commit_phase(bedrock_client, agent_name, system_prompt, messages,
                      commit_phase_user_prompt, tool_specs, caps, result,
                      pipeline_deadline, model_id: Optional[str] = None, tool_runner=None):
    """Run one legacy text-only or structured record-only final turn, retaining tool_specs for valid history."""
    if _out_of_time(pipeline_deadline):
        logger.warning(
            "[%s] commit phase skipped: pipeline wall-clock already past",
            agent_name,
        )
        return
    if getattr(tool_runner, "records_findings", False):
        concluded, finished = _record_only_turn(
            bedrock_client, agent_name, system_prompt, messages,
            commit_phase_user_prompt, tool_specs, caps, result,
            pipeline_deadline, tool_runner, model_id=model_id,
        )
        # A turn cut off after some records may have lost the rest, so the run stays incomplete.
        result.commit_phase_ran = finished and concluded
        return
    # Bedrock rejects two consecutive user messages, so merge into the trailing one.
    if messages and messages[-1].get("role") == "user":
        last_content = list(messages[-1].get("content", []))
        last_content.append({"text": commit_phase_user_prompt})
        messages[-1] = {"role": "user", "content": last_content}
    else:
        messages.append({"role": "user", "content": [{"text": commit_phase_user_prompt}]})

    try:
        resp = bedrock_client.converse_with_tools(
            system_prompt=system_prompt,
            messages=messages,
            tool_specs=tool_specs,
            max_tokens=caps.max_tokens_per_call,
            model_id=model_id,
            timeout_seconds=_time_left(pipeline_deadline),
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as e:  # same as the main loop
        logger.error("[%s] commit phase bedrock error: %s", agent_name, type(e).__name__)
        return
    if resp is None:
        logger.warning("[%s] commit phase returned None", agent_name)
        return

    usage = resp.get("usage") or {}
    result.input_tokens += usage.get("inputTokens") or 0
    result.output_tokens += usage.get("outputTokens") or 0
    result.cache_read_tokens += usage.get("cacheReadInputTokens") or 0
    result.cache_write_tokens += usage.get("cacheWriteInputTokens") or 0

    msg = resp.get("output", {}).get("message", {})
    if msg:
        messages.append(msg)
    logger.info("[%s] commit phase emitted %d output tokens", agent_name, usage.get("outputTokens") or 0)
    stop = resp.get("stopReason")
    if stop != "end_turn":
        logger.warning("[%s] commit phase stopped early: %s", agent_name, stop)
        result.error = stop or "missing stopReason"
    elif _extract_text(msg):
        result.commit_phase_ran = True


def _record_only_turn(bedrock_client, agent_name, system_prompt, messages,
                      user_prompt, tool_specs, caps, result, pipeline_deadline,
                      tool_runner, model_id: Optional[str] = None):
    """Run one turn where only record_finding tool calls execute. Returns (concluded, finished): whether the model
    recorded something or ended with text, and whether the turn ran to its own end."""
    if _out_of_time(pipeline_deadline):
        logger.warning("[%s] record-only turn skipped: pipeline wall-clock already past", agent_name)
        return False, False
    if messages and messages[-1].get("role") == "user":
        last_content = list(messages[-1].get("content", []))
        last_content.append({"text": user_prompt})
        messages[-1] = {"role": "user", "content": last_content}
    else:
        messages.append({"role": "user", "content": [{"text": user_prompt}]})

    try:
        resp = bedrock_client.converse_with_tools(
            system_prompt=system_prompt,
            messages=messages,
            tool_specs=tool_specs,
            max_tokens=caps.max_tokens_per_call,
            model_id=model_id,
            timeout_seconds=_time_left(pipeline_deadline),
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
        logger.error("[%s] record-only bedrock error: %s", agent_name, type(e).__name__)
        return False, False
    if resp is None:
        logger.warning("[%s] record-only turn returned None", agent_name)
        return False, False

    usage = resp.get("usage") or {}
    result.input_tokens += usage.get("inputTokens") or 0
    result.output_tokens += usage.get("outputTokens") or 0
    result.cache_read_tokens += usage.get("cacheReadInputTokens") or 0
    result.cache_write_tokens += usage.get("cacheWriteInputTokens") or 0

    msg = resp.get("output", {}).get("message", {})
    if msg:
        messages.append(msg)
    recorded = False
    tool_results = []
    for block in msg.get("content", []):
        if "toolUse" not in block:
            continue
        tool_use = block["toolUse"]
        if tool_use.get("name") == findings.NAME:
            text = _execute_or_budget(
                findings.NAME, tool_use.get("input") or {}, agent_name, result.turns + 1,
                tool_runner, caps, result, defaultdict(int),
            )
            recorded = True
        else:
            text = "IGNORED: only record_finding runs on this turn."
        tool_results.append({"toolResult": {
            "toolUseId": tool_use.get("toolUseId", ""),
            "content": [{"text": text}],
        }})
    if tool_results:
        messages.append({"role": "user", "content": tool_results})

    stop = resp.get("stopReason")
    if stop not in ("end_turn", "tool_use"):
        logger.warning("[%s] record-only turn stopped early: %s", agent_name, stop)
        result.error = stop or "missing stopReason"
    logger.info("[%s] record-only turn emitted %d output tokens", agent_name, usage.get("outputTokens") or 0)
    return recorded or (stop == "end_turn" and bool(_extract_text(msg))), stop in ("end_turn", "tool_use")


def _build_user_content(trusted, untrusted, *, has_guardrail):
    """Wrap only `untrusted` in guardContent; the diff stays in `trusted` because it exceeds the ~25K guardContent cap."""
    if untrusted and has_guardrail:
        return [
            {"text": trusted},
            {"guardContent": {"text": {"text": fit_for_guardrail(untrusted)}}},
        ]
    if untrusted:
        return [{"text": f"{trusted}\n{untrusted}"}]
    return [{"text": trusted}]


def _run_tool_calls(msg, agent_name, turn, tool_runner, caps, result, per_tool_calls):
    """Run every toolUse block in `msg` and return the toolResult blocks. Mutates `result` and `per_tool_calls`."""
    tool_results = []
    for block in msg.get("content", []):
        if "toolUse" not in block:
            continue
        tu = block["toolUse"]
        tool_name = tu.get("name", "")
        tool_args = tu.get("input") or {}
        tool_use_id = tu.get("toolUseId", "")
        tool_text = _execute_or_budget(
            tool_name, tool_args, agent_name, turn, tool_runner,
            caps, result, per_tool_calls,
        )
        tool_results.append({
            "toolResult": {
                "toolUseId": tool_use_id,
                "content": [{"text": tool_text}],
            },
        })
    return tool_results


def _execute_or_budget(tool_name, tool_args, agent_name, turn, tool_runner,
                       caps, result, per_tool_calls):
    """Run the tool, or return a budget-exhausted text the model will read."""
    if tool_name == findings.NAME and getattr(tool_runner, "records_findings", False):
        text = tool_runner.run(tool_name, tool_args)
        return _truncate(clean_code(text if isinstance(text, str) else str(text), tags=False))
    per_tool_cap = caps.per_tool_max_calls.get(tool_name)
    if per_tool_cap is not None and per_tool_calls[tool_name] >= per_tool_cap:
        logger.info("[%s turn=%d] %s budget exhausted", agent_name, turn, _log_safe(str(tool_name))[:60])
        return (
            f"BUDGET EXHAUSTED: tool '{tool_name}' has been called {per_tool_cap} "
            "times. Investigate with information already gathered, or use a "
            "different tool."
        )
    if result.tool_calls >= caps.max_tool_calls:
        logger.info("[%s turn=%d] total tool budget exhausted", agent_name, turn)
        return (
            f"BUDGET EXHAUSTED: total tool calls reached {caps.max_tool_calls}. "
            "Conclude investigation with information already gathered."
        )
    if result.tool_output_chars >= caps.max_tool_output_chars:
        logger.info("[%s turn=%d] tool output budget exhausted", agent_name, turn)
        return (
            f"BUDGET EXHAUSTED: total tool output {result.tool_output_chars} chars "
            f"reached cap {caps.max_tool_output_chars}. Conclude investigation."
        )

    t0 = time.monotonic()
    text = tool_runner.run(tool_name, tool_args)
    if not isinstance(text, str):
        text = str(text)
    text = _truncate(clean_code(text, tags=False))
    latency_ms = int((time.monotonic() - t0) * 1000)
    per_tool_calls[tool_name] += 1
    result.tool_calls += 1
    result.tool_output_chars += len(text)
    logger.info(
        "[%s turn=%d] %s(%s) → %d chars in %dms",
        agent_name, turn, _log_safe(str(tool_name))[:60], _summarize_args(tool_args), len(text), latency_ms,
    )
    result.tool_trace.append({
        "agent": agent_name,
        "turn": turn,
        "tool": tool_name,
        "args": _capped_args(tool_args),
        "result_summary": text[:200] + ("..." if len(text) > 200 else ""),
        "result_chars": len(text),
        "latency_ms": latency_ms,
    })
    return text


_MAX_TRACE_ARG_CHARS = 500


def _capped_args(args):
    """Return args with each long string value truncated for the tool trace."""
    if not isinstance(args, dict):
        return repr(args)[:_MAX_TRACE_ARG_CHARS]
    out = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) > _MAX_TRACE_ARG_CHARS:
            out[k] = v[:_MAX_TRACE_ARG_CHARS] + "...[truncated]"
        else:
            out[k] = v
    return out


def _extract_text(msg):
    """Join text blocks from an assistant message; "" if none."""
    return "\n".join(
        b.get("text", "") for b in msg.get("content", []) if "text" in b
    ).strip()


def _aggregate_all_assistant_text(messages):
    """Concatenate text from every assistant message in order, so mid-loop text survives a later tool-call turn."""
    parts = []
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        text = _extract_text(msg)
        if text:
            parts.append(text)
    return "\n\n".join(parts)


_LOG_BREAKS_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def _log_safe(s):
    # Scrub before truncating so a cut cannot hide a secret from the filter, then keep it on one line:
    # a model-written line break could start a forged "::error::" workflow command.
    scrubbed = sanitize(s)
    return _LOG_BREAKS_RE.sub(" ", scrubbed) if scrubbed is not None else "[redacted]"


def _summarize_args(args):
    """One-line repr of tool args, secret-scrubbed and truncated for log output; the model writes keys as well as values."""
    if not isinstance(args, dict):
        return _log_safe(repr(args))[:80]
    parts = []
    for k, v in args.items():
        key = _log_safe(str(k))[:40]
        if isinstance(v, str):
            parts.append(f"{key}={_log_safe(v)[:60]!r}")
        else:
            parts.append(f"{key}={_log_safe(repr(v))[:60]}")
    return ", ".join(parts)[:300]
