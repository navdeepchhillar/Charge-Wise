"""Reliable calls to free public APIs (Nominatim, Photon, OSRM, Overpass, Open Charge Map).

Free public servers are shared and rate-limited, so every outbound call goes through `get_json()` which adds:

  * a TTL cache (in memory, per process) so the same question is asked once;
  * stale-on-error: if a refresh fails, the last good answer is returned (flagged `stale`) instead of an error;
  * polite per-host pacing (e.g. Nominatim's 1 request/second policy);
  * retries with exponential backoff for timeouts / 429 / 5xx, honouring `Retry-After`;
  * a circuit breaker: after repeated failures a host is skipped for a cool-down, so a dead server costs
    nothing and the caller moves straight to its fallback.

No API keys are needed for any of the default services.
"""
from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

UA = "chargewise/3.0 (EV trip planner; open-source demo)"

# minimum seconds between two requests to the same host (public usage policies)
MIN_INTERVAL_S: Dict[str, float] = {
    "nominatim.openstreetmap.org": 1.05,
    "photon.komoot.io": 0.3,
    "router.project-osrm.org": 0.2,
}
BREAKER_FAILS = 3          # consecutive failures that open the circuit
BREAKER_COOLDOWN_S = 60.0  # how long a host is skipped once the circuit is open
CACHE_MAX = 512


class UpstreamError(RuntimeError):
    """A free upstream service failed (after retries) or is temporarily skipped (circuit open)."""

    def __init__(self, host: str, reason: str):
        super().__init__(f"{host}: {reason}")
        self.host, self.reason = host, reason


@dataclass
class Result:
    data: Any
    cached: bool = False
    stale: bool = False


_cache: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
_last_call: Dict[str, float] = {}
_fails: Dict[str, Tuple[int, float]] = {}   # host -> (consecutive failures, time of last failure)
_lock = threading.Lock()
_host_locks: Dict[str, threading.Lock] = {}

# indirection so tests can replace the network
def _open(req: urllib.request.Request, timeout: float):
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def reset() -> None:
    """Forget cache, pacing and breaker state (tests)."""
    with _lock:
        _cache.clear(); _last_call.clear(); _fails.clear()


def breaker_open(host: str) -> bool:
    with _lock:
        n, t = _fails.get(host, (0, 0.0))
    return n >= BREAKER_FAILS and time.time() - t < BREAKER_COOLDOWN_S


def status() -> Dict[str, Dict]:
    """Per-host health for /api/health."""
    with _lock:
        items = dict(_fails)
    now = time.time()
    return {h: {"consecutive_failures": n, "circuit_open": n >= BREAKER_FAILS and now - t < BREAKER_COOLDOWN_S,
                "last_error": _last_err.get(h)} for h, (n, t) in items.items()}


_last_err: Dict[str, str] = {}


def _error_text(e: "urllib.error.HTTPError") -> str:
    """HTTP code + the API's own error message (e.g. "Invalid API Key"), never request headers or keys."""
    msg = ""
    try:
        j = json.loads(e.read().decode(errors="ignore") or "{}")
        err = j.get("error") if isinstance(j, dict) else None
        msg = (err.get("message") if isinstance(err, dict) else err) or ""
    except Exception:  # noqa: BLE001
        pass
    return f"HTTP {e.code}" + (f": {str(msg)[:160]}" if msg else "")


def _pace(host: str) -> None:
    gap = MIN_INTERVAL_S.get(host)
    if not gap:
        return
    with _lock:
        lk = _host_locks.setdefault(host, threading.Lock())
    with lk:
        wait = _last_call.get(host, 0.0) + gap - time.time()
        if wait > 0:
            time.sleep(min(wait, 3.0))
        _last_call[host] = time.time()


def _record(host: str, ok: bool) -> None:
    with _lock:
        if ok:
            _fails.pop(host, None)
        else:
            n, _ = _fails.get(host, (0, 0.0))
            _fails[host] = (n + 1, time.time())


def _cache_get(key: str, ttl: float) -> Tuple[Optional[Any], bool]:
    with _lock:
        hit = _cache.get(key)
        if not hit:
            return None, False
        _cache.move_to_end(key)
        return hit[1], time.time() - hit[0] < ttl


def _cache_put(key: str, value: Any) -> None:
    with _lock:
        _cache[key] = (time.time(), value)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)


def get_json(url: str, *, params: Optional[Dict] = None, body: Optional[bytes] = None, ttl: float = 600,
             timeout: float = 8.0, retries: int = 2, headers: Optional[Dict[str, str]] = None) -> Result:
    """GET (or POST when `body` is given) JSON with cache, pacing, retries and a circuit breaker.

    Raises UpstreamError only when there is no usable answer at all (no fresh call and nothing stale cached).
    """
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    key = url + ("|" + body.decode(errors="ignore") if body else "")
    cached, fresh = _cache_get(key, ttl)
    if cached is not None and fresh:
        return Result(cached, cached=True)
    host = urllib.parse.urlparse(url).netloc
    if breaker_open(host):
        if cached is not None:
            return Result(cached, cached=True, stale=True)
        raise UpstreamError(host, "temporarily skipped after repeated failures")
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    hdrs.update(headers or {})
    last: Optional[str] = None
    for attempt in range(retries + 1):
        _pace(host)
        try:
            data = _open(urllib.request.Request(url, data=body, headers=hdrs), timeout)
            _record(host, True)
            _cache_put(key, data)
            return Result(data)
        except urllib.error.HTTPError as e:
            last = _error_text(e)
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries:
                break
            ra = e.headers.get("Retry-After") if e.headers else None
            delay = float(ra) if ra and ra.isdigit() else 0.6 * 2 ** attempt
            time.sleep(min(delay, 4.0) + random.uniform(0, 0.2))
        except Exception as e:  # noqa: BLE001 - timeouts, DNS, bad JSON
            last = type(e).__name__
            if attempt == retries:
                break
            time.sleep(0.4 * 2 ** attempt + random.uniform(0, 0.2))
    _record(host, False)
    _last_err[host] = last or "failed"
    if cached is not None:
        return Result(cached, cached=True, stale=True)
    raise UpstreamError(host, last or "failed")
