"""Chat history in Redis. Every key is built from the caller's Principal, so a user only ever touches their
own tenant's and their own sessions (I5)."""

import json
import re
import time
from typing import Any

from redis.asyncio import Redis

from common.security import Principal

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_SESSION_ID = re.compile(SESSION_ID_PATTERN)
TITLE_CHARS = 60
DEFAULT_TTL_S = 7 * 24 * 3600


def _now() -> float:
    """Unix time in seconds, to the millisecond (a function, so tests can control it)."""
    return round(time.time(), 3)


def _check_sid(sid: str) -> str:
    """Session IDs go into Redis keys: refuse anything but the allowed characters (defence in depth)."""
    if not isinstance(sid, str) or not _SESSION_ID.match(sid):
        raise ValueError("invalid session id")
    return sid


def _title(question: str) -> str:
    return " ".join(question.split())[:TITLE_CHARS]


class ChatMemory:
    """Per-user chat sessions: a message list, a sorted set of sessions, and a meta hash per session."""

    def __init__(self, redis: Redis, max_messages: int, ttl_s: int = DEFAULT_TTL_S) -> None:
        """`max_messages` is how much history the pipeline loads; the list keeps 4× that."""
        self.redis = redis
        self.max_messages = max_messages
        self.ttl_s = ttl_s

    @staticmethod
    def chat_key(p: Principal, sid: str) -> str:
        """`t:{tid}:chat:{uid}:{sid}`: the session's messages (a list of JSON strings)."""
        return f"t:{p.tenant_id}:chat:{p.user_id}:{_check_sid(sid)}"

    @staticmethod
    def sessions_key(p: Principal) -> str:
        """`t:{tid}:sessions:{uid}`: the user's sessions, scored by last activity (unix time)."""
        return f"t:{p.tenant_id}:sessions:{p.user_id}"

    @staticmethod
    def meta_key(p: Principal, sid: str) -> str:
        """`t:{tid}:session:{uid}:{sid}`: title, created_at, updated_at."""
        return f"t:{p.tenant_id}:session:{p.user_id}:{_check_sid(sid)}"

    async def load(self, p: Principal, sid: str) -> list[dict]:
        """The last `max_messages` messages of the session (oldest first); [] for a new session."""
        raw = await self.redis.lrange(self.chat_key(p, sid), -self.max_messages, -1)
        return [json.loads(m) for m in raw]

    async def append_exchange(
        self, p: Principal, sid: str, question: str, answer: str, sources: list[dict], cached: bool
    ) -> None:
        """Save a question and its answer; refresh the session's place, title and expiry (one transaction).

        `sources` are the cited sources; only `n`, `source` and `page` are kept with the answer.
        """
        now = _now()
        chat, meta, sessions = self.chat_key(p, sid), self.meta_key(p, sid), self.sessions_key(p)
        user_msg = {"role": "user", "content": question, "ts": now}
        assistant_msg = {
            "role": "assistant",
            "content": answer,
            "ts": now,
            "sources": [{"n": s.get("n"), "source": s.get("source"), "page": s.get("page")} for s in sources],
            "cached": cached,
        }
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.rpush(
                chat, json.dumps(user_msg, ensure_ascii=False), json.dumps(assistant_msg, ensure_ascii=False)
            )
            pipe.ltrim(chat, -4 * self.max_messages, -1)
            pipe.zadd(sessions, {sid: now})
            pipe.hsetnx(meta, "title", _title(question))
            pipe.hsetnx(meta, "created_at", now)
            pipe.hset(meta, "updated_at", now)
            for key in (chat, meta, sessions):
                pipe.expire(key, self.ttl_s)
            await pipe.execute()

    async def list_sessions(self, p: Principal, limit: int = 50) -> list[dict]:
        """`[{session_id, title, updated_at}]`, newest first. Sessions whose messages expired are dropped."""
        sessions = self.sessions_key(p)
        ranked = await self.redis.zrevrange(sessions, 0, limit - 1, withscores=True)
        if not ranked:
            return []
        async with self.redis.pipeline(transaction=False) as pipe:
            for sid, _ in ranked:
                pipe.exists(self.chat_key(p, sid))
                pipe.hget(self.meta_key(p, sid), "title")
            replies = await pipe.execute()
        items: list[dict[str, Any]] = []
        expired: list[str] = []
        for i, (sid, score) in enumerate(ranked):
            exists, title = replies[2 * i], replies[2 * i + 1]
            if not exists:
                expired.append(sid)
                continue
            items.append({"session_id": sid, "title": title or "", "updated_at": score})
        if expired:
            await self.redis.zrem(sessions, *expired)
        return items

    async def get_messages(self, p: Principal, sid: str) -> list[dict] | None:
        """All stored messages of the session, or None if it doesn't exist (the route answers 404)."""
        raw = await self.redis.lrange(self.chat_key(p, sid), 0, -1)
        if not raw:
            return None
        return [json.loads(m) for m in raw]

    async def delete_session(self, p: Principal, sid: str) -> None:
        """Delete the session's messages and meta, and remove it from the user's list."""
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.delete(self.chat_key(p, sid), self.meta_key(p, sid))
            pipe.zrem(self.sessions_key(p), sid)
            await pipe.execute()

    @staticmethod
    def as_llm_messages(history: list[dict]) -> list[dict]:
        """History as LLM turns: only {role, content}, strictly alternating, starting with a user turn.

        Leading assistant messages are dropped, consecutive same-role messages are merged, empty ones are
        skipped, and a trailing user message (a question whose answer was never saved) is dropped, so the
        pipeline can append the new question as the next user turn.
        """
        turns: list[dict] = []
        for m in history:
            role, content = m.get("role"), m.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
                continue
            if not turns and role == "assistant":
                continue
            if turns and turns[-1]["role"] == role:
                turns[-1]["content"] += "\n\n" + content
            else:
                turns.append({"role": role, "content": content})
        if turns and turns[-1]["role"] == "user":
            turns.pop()
        return turns
