"""In-process caches for the insight feed and Ask, cleared whenever a library changes."""

import hashlib
import json
import threading
import time

INSIGHT_CACHE_TTL = 2 * 60 * 60  # 2 hours in seconds

# Per-user insight cache: user_id -> {"payload": list, "ts": float}. Keyed by
# user so one account's feed is never served to another.
insight_cache: dict[str, dict] = {}


def invalidate_library_caches():
    """Call this any time a library changes (papers added/removed, new
    relationships) so the insight feed and cached answers reflect it
    immediately. Clears every user's entries (cheap to rebuild)."""
    insight_cache.clear()
    with ask_lock:
        ask_cache.clear()


ask_cache: dict[str, dict] = {}
ask_lock = threading.Lock()  # background asks write while requests read
ASK_CACHE_TTL = 3600  # 1 hour
_ASK_CACHE_MAX = 500   # hard cap so the cache can't grow without bound


def ask_cache_key(user_id: str, question: str, paper_id: str | None,
                  history: list[dict] | None) -> str:
    """The answer depends on the conversation too, so history is in the key —
    a follow-up must never be served an answer from a different thread."""
    raw = json.dumps([user_id, question.strip(), paper_id, history or []])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def prune_ask_cache() -> None:
    """Evict expired entries, then cap total size (oldest first). Without this
    the in-memory ask cache grows by one entry per unique question for the life
    of the process — a slow leak on the 512MB tier. Caller holds _ask_lock."""
    now = time.time()
    for k in [k for k, v in ask_cache.items() if now - v.get("ts", 0) > ASK_CACHE_TTL]:
        ask_cache.pop(k, None)
    if len(ask_cache) > _ASK_CACHE_MAX:
        oldest = sorted(ask_cache, key=lambda k: ask_cache[k].get("ts", 0))
        for k in oldest[: len(ask_cache) - _ASK_CACHE_MAX]:
            ask_cache.pop(k, None)
