"""Query planner: decides whether to search, rewrites follow-ups and splits multi-part questions."""

import json
import logging
from dataclasses import dataclass, field

from gateway_service.llm import LLM
from gateway_service.prompts import PLANNER_SYSTEM

log = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 2000
MAX_SUB_QUERIES = 3
MAX_SUB_QUERY_CHARS = 300
HISTORY_MESSAGES = 6
HISTORY_MESSAGE_CHARS = 600
PLANNER_MAX_TOKENS = 300


@dataclass
class Plan:
    """What the pipeline does with a message."""

    needs_retrieval: bool
    standalone_question: str
    sub_queries: list[str] = field(default_factory=list)


def _fallback(question: str) -> Plan:
    """Search with the message as it is: always safe, just less clever."""
    return Plan(True, question[:MAX_QUESTION_CHARS], [])


def _first_json_object(raw: str) -> dict | None:
    """The first `{...}` in the reply that parses as a JSON object (prose and code fences are ignored)."""
    decoder = json.JSONDecoder()
    start = raw.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(raw, start)
        except ValueError:
            pass
        else:
            if isinstance(value, dict):
                return value
        start = raw.find("{", start + 1)
    return None


def _rejected(reason: str, fallback_question: str) -> Plan:
    log.warning("planner reply rejected, searching with the raw message", extra={"reason": reason})
    return _fallback(fallback_question)


def parse_plan(raw: str, fallback_question: str) -> Plan:
    """Parse and validate the planner's reply; any problem gives Plan(True, fallback_question, [])."""
    data = _first_json_object(raw or "")
    if data is None:
        return _rejected("no JSON object", fallback_question)
    needs = data.get("needs_retrieval")
    question = data.get("standalone_question")
    subs = data.get("sub_queries", [])
    if not isinstance(needs, bool) or not isinstance(question, str) or not isinstance(subs, list):
        return _rejected("wrong field types", fallback_question)
    if not all(isinstance(s, str) for s in subs):
        return _rejected("sub_queries must be strings", fallback_question)
    question = question.strip()
    if not question:
        return _rejected("empty standalone_question", fallback_question)
    cleaned: list[str] = []
    for s in subs:
        s = s.strip()[:MAX_SUB_QUERY_CHARS]
        if s and s not in cleaned:
            cleaned.append(s)
    return Plan(needs, question[:MAX_QUESTION_CHARS], cleaned[:MAX_SUB_QUERIES])


def _planner_prompt(message: str, history: list[dict]) -> str:
    """The recent turns (each cut to 600 characters) and the latest message, as one user message."""
    lines = []
    for m in history[-HISTORY_MESSAGES:]:
        role = m.get("role")
        if role in ("user", "assistant"):
            lines.append(f"{role}: {str(m.get('content') or '')[:HISTORY_MESSAGE_CHARS]}")
    conversation = "\n".join(lines) if lines else "(no earlier messages)"
    return (
        f"<conversation>\n{conversation}\n</conversation>\n\n"
        f"<latest_message>\n{message}\n</latest_message>\n\n"
        "Reply with the JSON plan for the latest message."
    )


async def plan_query(llm: LLM, message: str, history: list[dict], *, enabled: bool) -> Plan:
    """Ask the planner model for a Plan. Disabled, failing or unparseable planners fall back to search."""
    if not enabled:
        return _fallback(message)
    try:
        raw = await llm.complete(
            PLANNER_SYSTEM,
            [{"role": "user", "content": _planner_prompt(message, history)}],
            max_tokens=PLANNER_MAX_TOKENS,
        )
    except Exception as exc:
        log.warning("planner failed, searching with the raw message", extra={"error": type(exc).__name__})
        return _fallback(message)
    return parse_plan(raw, message)
