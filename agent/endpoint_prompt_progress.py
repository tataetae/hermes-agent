"""Does this endpoint stream llama.cpp-style prompt-progress chunks?

The managed llama-server does (``return_progress: true`` in the request, a chunk with a
``prompt_progress`` field in the stream). A self-hosted engine can do the same: Strata prints
a PP line while it reads the prompt and turns it into exactly such a chunk when the client
asks. The answer is read from the endpoint's own ``/props`` — the capability endpoint — so a
server can advertise it instead of every client guessing.

Why it matters: a local engine prefilling a 250k-token context produces no token for minutes.
Without progress chunks the client's stall timer sees silence and kills a healthy request; with
them the read is provably alive AND the wait can be shown ("reading the prompt, 42 %").

The probe is cached for a few minutes: it must not sit in front of every request, and a server's
capabilities do not change under it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

_TTL_S = 300.0
_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, bool]] = {}


def _probe(base_url: str, api_key: str) -> bool | None:
    """True/False from the endpoint's /props; None when it could not be reached."""
    if not base_url:
        return None
    url = base_url.rstrip("/")
    if not url.endswith("/v1") and not url.endswith("/api"):
        url += "/v1"
    url = url[:-3].rstrip("/") + "/props" if url.endswith("/v1") else url + "/props"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + api_key} if api_key else {})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        # 401/403: the endpoint answered but wants auth - it is there, we just could not read it.
        return False if exc.code in (404, 405, 501) else None
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None
    return bool(data.get("prompt_progress"))


def supports_prompt_progress(base_url: str, api_key: str = "") -> bool:
    """Whether the endpoint at ``base_url`` streams prompt-progress chunks."""
    if not base_url:
        return False
    key = (base_url, bool(api_key))
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _TTL_S:
            return hit[1]
    answer = _probe(base_url, api_key)
    if answer is None:
        # Unreachable: fall back to the last known answer rather than guessing.
        with _lock:
            hit = _cache.get(key)
        return bool(hit[1]) if hit else False
    with _lock:
        _cache[key] = (now, answer)
    return answer


def forget(base_url: str = "") -> None:
    """Drop the cached answers (the endpoint's identity changed)."""
    with _lock:
        if not base_url:
            _cache.clear()
        else:
            for key in [k for k in _cache if k[0] == base_url]:
                _cache.pop(key, None)
