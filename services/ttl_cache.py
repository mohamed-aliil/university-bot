import asyncio
import time
from functools import wraps

# Tiny TTL cache for hot DB reads executed on every user message.
# Avoiding 3-5 Supabase round-trips per message makes normal users as fast
# as admins (who skip these checks).

_registry: dict[tuple, tuple[float, object]] = {}
_inflight: dict[tuple, asyncio.Lock] = {}


def ttl_cache(name: str, ttl: float = 10.0, max_size: int = 2048):
    """Decorator: cache an async function result for `ttl` seconds by args with stampede protection."""
    def deco(fn):
        key_prefix = name

        @wraps(fn)
        async def wrapper(*args, **kwargs):
            key = (key_prefix, args, frozenset(kwargs.items()))
            now = time.monotonic()
            entry = _registry.get(key)
            if entry is not None and now - entry[0] < ttl:
                return entry[1]

            key_lock = _inflight.get(key)
            if key_lock is None:
                key_lock = asyncio.Lock()
                _inflight[key] = key_lock

            try:
                async with key_lock:
                    now = time.monotonic()
                    entry = _registry.get(key)
                    if entry is not None and now - entry[0] < ttl:
                        return entry[1]
                    result = await fn(*args, **kwargs)
                    _registry[key] = (time.monotonic(), result)
                    if len(_registry) > max_size:
                        sorted_items = sorted(_registry.items(), key=lambda kv: kv[1][0])
                        for k, _ in sorted_items[: max_size // 3]:
                            _registry.pop(k, None)
                    return result
            finally:
                if not key_lock.locked():
                    _inflight.pop(key, None)

        return wrapper
    return deco


def invalidate_cache(name: str | None = None) -> None:
    """Drop all cached entries, or only those for the given cache name."""
    global _registry
    if name is None:
        _registry = {}
        return
    for k in [k for k in list(_registry.keys()) if k[0] == name]:
        _registry.pop(k, None)


def invalidate_cache_key(name: str, *args, **kwargs) -> None:
    """Drop a single specific cached entry without flushing other keys."""
    _registry.pop((name, args, frozenset(kwargs.items())), None)


def set_cache_key(name: str, value, *args, **kwargs) -> None:
    """Directly populate/update a specific cache entry in memory (0 DB round-trips)."""
    _registry[(name, args, frozenset(kwargs.items()))] = (time.monotonic(), value)


def peek_cache(name: str):
    """Return the currently-cached value for the first entry named `name`
    (any args), or None when not cached."""
    for k, entry in list(_registry.items()):
        if k[0] == name:
            return entry[1]
    return None


def patch_cache(name: str, value) -> None:
    """Atomically replace the cached value for all entries named `name`."""
    now = time.monotonic()
    for k in list(_registry.keys()):
        if k[0] == name:
            _registry[k] = (now, value)
