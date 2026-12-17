import asyncio
import time

from services.ttl_cache import invalidate_cache

# Shared in-memory cache for the AI static context (QA, materials tree,
# articles, prerequisites, aliases). Rebuilt at most every CONTEXT_TTL seconds
# instead of on every user question. Uses immutable dict replacement rather than
# in-place clear/update to prevent concurrent read races.
_CONTEXT_TTL = 300  # seconds

_context_lock = asyncio.Lock()
_context_cache: dict = {}
_context_ts: float = 0.0

_ADMIN_CONTEXT_CACHES = (
    "get_all_qa",
    "get_all_articles",
    "get_all_sheet_indices",
    "get_all_prerequisites",
    "get_all_aliases",
    "get_all_materials",
    "get_folders",
    "get_content_items",
    "get_content_links",
)


def clear_ai_context() -> None:
    """Force the static AI context to be rebuilt on the next question (atomic reference swap)."""
    global _context_ts, _context_cache
    _context_ts = 0.0
    _context_cache = {}
    for cache_name in _ADMIN_CONTEXT_CACHES:
        invalidate_cache(cache_name)


async def get_cached_context(builder) -> dict:
    """Return cached context snapshot, calling builder() at most once per TTL window."""
    global _context_ts, _context_cache
    now = time.monotonic()
    snap = _context_cache
    if _context_ts and snap and now - _context_ts < _CONTEXT_TTL:
        return snap
    async with _context_lock:
        now = time.monotonic()
        snap = _context_cache
        if _context_ts and snap and now - _context_ts < _CONTEXT_TTL:
            return snap
        data = await builder()
        new_snap = dict(data)
        _context_cache = new_snap
        _context_ts = time.monotonic()
        return new_snap
