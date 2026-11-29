"""LP-86: cache-aside for the two busiest public pages.

Only these are cached, and both are the same for every visitor (they ignore
any token, see views.py):
- the public browse list (GET /api/listings), key "browse";
- one restaurant's public page (GET /api/shops/{id}), key "shop:{id}".

Never cached: anything that depends on who is asking (a customer's
favourites, peeks or orders, the owner's area, the admin API, the internal
stock API) and the single-offer read used at checkout (GET /api/listings/{id}
must always show the live price and stock).

How a read works (cache-aside):
1. look in Redis;
2. on a hit, answer from it;
3. on a miss, read the database as before and store the answer for 30-60
   seconds (CACHE_TTL_SECONDS plus up to CACHE_TTL_JITTER_SECONDS of random
   jitter, so keys stored together do not all expire together).

Every change to an offer, its stock, its restaurant or branch (publish,
edit, photo, take-down, sold out, stock adjustment, a reservation holding or
releasing units, approval, suspension, removal) deletes the browse key and
that restaurant's key once the change is committed (signals.py), so the next
read sees it.

Redis is optional. With REDIS_URL unset, or Redis down or slow (short
timeouts), every read goes to the database as if there were no cache, and
after a failure this process stops trying Redis for REDIS_RETRY_SECONDS so a
dead Redis does not slow every request down. Nothing here ever raises.
"""

import json
import logging
import random
import threading
import time

from django.conf import settings
from django.db import transaction

from config import demo_clock

logger = logging.getLogger("marketplace.cache")

PREFIX = "lastplate:marketplace:v1:"
BROWSE = "browse"
HIT, MISS, BYPASS = "HIT", "MISS", "BYPASS"

_lock = threading.Lock()
_shared = {"client": None, "url": None, "down_until": 0.0}


def shop_key(shop_id):
    return f"shop:{int(shop_id)}"


def _index(name):
    """The set of stored keys for one logical name (one per demo-clock offset)."""
    return f"{PREFIX}index:{name}"


def _full_key(name):
    # The demo clock moves "now", which changes what is visible, so a moved
    # clock never reads what was stored at another time.
    return f"{PREFIX}{name}:t{demo_clock.offset_seconds()}"


def enabled():
    return bool(getattr(settings, "PUBLIC_CACHE_ENABLED", False) and getattr(settings, "REDIS_URL", ""))


def _client():
    """The Redis client, or None when disabled or recently failed."""
    if not enabled() or time.monotonic() < _shared["down_until"]:
        return None
    url = settings.REDIS_URL
    with _lock:
        if _shared["client"] is None or _shared["url"] != url:
            factory = getattr(settings, "REDIS_CLIENT_FACTORY", None)
            if factory is not None:
                _shared["client"] = factory()
            else:
                import redis

                timeout = settings.REDIS_TIMEOUT_SECONDS
                _shared["client"] = redis.Redis.from_url(
                    url, socket_timeout=timeout, socket_connect_timeout=timeout)
            _shared["url"] = url
        return _shared["client"]


def _failed(action):
    _shared["down_until"] = time.monotonic() + settings.REDIS_RETRY_SECONDS
    logger.warning("Redis %s failed; using the database only for %ss.", action, settings.REDIS_RETRY_SECONDS)


def reset():
    """Forget the client and any failure (tests, or after settings change)."""
    with _lock:
        _shared.update(client=None, url=None, down_until=0.0)


def ttl_seconds():
    return settings.CACHE_TTL_SECONDS + random.randint(0, settings.CACHE_TTL_JITTER_SECONDS)


def cached(name, compute):
    """Return (data, outcome). compute() returns (data, cacheable)."""
    client = _client()
    if client is None:
        data, _ = compute()
        return data, BYPASS
    key = _full_key(name)
    try:
        raw = client.get(key)
    except Exception:  # noqa: BLE001 - any Redis problem means "no cache"
        _failed("read")
        data, _ = compute()
        return data, BYPASS
    if raw is not None:
        try:
            return json.loads(raw), HIT
        except ValueError:
            pass  # a broken entry is treated as a miss and replaced
    data, cacheable = compute()
    if cacheable:
        try:
            client.set(key, json.dumps(data, separators=(",", ":")), ex=ttl_seconds())
            client.sadd(_index(name), key)
            client.expire(_index(name), settings.CACHE_TTL_SECONDS + settings.CACHE_TTL_JITTER_SECONDS + 60)
        except Exception:  # noqa: BLE001
            _failed("write")
    return data, MISS


def delete_now(*names):
    """Delete every stored key for these names. Returns False if Redis failed."""
    client = _client()
    if client is None:
        return not enabled()
    try:
        for name in names:
            keys = [k.decode() if isinstance(k, bytes) else k for k in client.smembers(_index(name))]
            client.delete(_index(name), _full_key(name), *keys)
        return True
    except Exception:  # noqa: BLE001
        _failed("delete")
        return False


def invalidate(*names):
    """Delete these keys once the current transaction commits (at once if
    there is none), so the next reader cannot see the old data."""
    names = tuple(dict.fromkeys(names))
    transaction.on_commit(lambda: delete_now(*names))


def invalidate_shop(shop_id):
    """An offer, a branch or the restaurant itself changed."""
    if shop_id is None:
        invalidate(BROWSE)
    else:
        invalidate(BROWSE, shop_key(shop_id))
