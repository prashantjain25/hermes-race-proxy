#!/usr/bin/env python3
"""
hermes-race-proxy: core
========================

The HTTP mechanics: making a request to a backend, racing several
backends in parallel, and serving an OpenAI-compatible
``/v1/chat/completions`` endpoint that fronts them.

This module deliberately knows NOTHING about why a particular backend's
response might be broken, or how to fix it, that knowledge lives in
``repairs.py`` behind the :class:`~repairs.RepairStrategy` interface.
``Backend.call()`` below asks its :class:`~repairs.RepairRegistry` "given
this failed/unusable result, what should I retry with?" and does not
itself contain a single if/elif chain about status codes, error strings,
or response shapes. That split is intentional: this file is the part
that's the same for everyone, and ``repairs.py`` (plus whatever a user
adds via ``custom_repairs_module``) is the part that varies per vendor.

Two resource pools, shared process-wide instead of created per request
(same reasoning a database client uses for connection pooling, pay
setup cost once at startup, not per query):

- HTTP connections to each backend (``connection_pool.py``,
  ``pooled_request``): avoids a fresh DNS+TCP+TLS handshake on every
  single chat-completion call.
- The thread pool that races backends in parallel
  (``_get_shared_executor`` below): created once on first use, reused
  for the life of the process, instead of a new ``ThreadPoolExecutor``
  spun up inside every ``race()`` call.

Importable as a library (``from race_proxy_core import Backend, race,
run_server, build_backends_from_config, load_config``) if you want to
embed the proxy in something else instead of running it standalone.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from repairs import DEFAULT_REGISTRY, RepairRegistry, load_custom_repairs
from response_contracts import DEFAULT_CONTRACT_REGISTRY as CONTRACT_REGISTRY
from discovery import load_and_run_discovery
from connection_pool import GLOBAL_POOL_MANAGER, pooled_request
from callers.base import Caller
from callers.http_caller import HttpCaller
import wire_format

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

logger = logging.getLogger("race_proxy")

DEFAULT_TIMEOUT = 90
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8977
MIN_PER_ATTEMPT_TIMEOUT = 5.0
"""Floor on the time budget given to any single HTTP attempt (including
repair retries), regardless of how many rungs are queued up. Prevents a
registry with many strategies from slicing the overall race timeout into
attempts too short to ever succeed."""

BACKEND_COOLDOWN_SECONDS = 15 * 60
"""Cooldown applied after an upstream endpoint returns HTTP 401 or 503."""
BACKEND_COOLDOWN_STATUS_CODES = frozenset({401, 503})
_BACKEND_COOLDOWNS: dict[tuple[str, bytes], float] = {}
_BACKEND_COOLDOWNS_LOCK = threading.Lock()

MAX_CONCURRENT_RACE_WORKERS = 32
"""Ceiling on the SHARED thread pool's worker count (see _SHARED_EXECUTOR
below), not a per-request limit. A DB connection pool is sized once for
the whole application, not re-created per query; this is the same idea
applied to the thread pool that runs backend racing. Sized generously
above any realistic backend count (racing 4-8 backends per request,
possibly several concurrent requests) rather than tied 1:1 to
len(backends), because the pool is now shared across every request the
proxy serves, not scoped to one."""

_SHARED_EXECUTOR: Optional["concurrent.futures.ThreadPoolExecutor"] = None
_SHARED_EXECUTOR_LOCK = threading.Lock()


def _get_shared_executor() -> "concurrent.futures.ThreadPoolExecutor":
    """Process-wide ThreadPoolExecutor, created ONCE on first use and
    reused for every race() call for the life of the process.

    This is the thread-pool equivalent of a database connection pool
    created once at application startup rather than opened fresh for
    every query, the old code built a brand-new ThreadPoolExecutor
    inside every single race() call, paying thread-creation overhead on
    every incoming HTTP request instead of once at proxy startup.
    """
    global _SHARED_EXECUTOR
    if _SHARED_EXECUTOR is None:
        with _SHARED_EXECUTOR_LOCK:
            if _SHARED_EXECUTOR is None:  # re-check inside the lock
                _SHARED_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=MAX_CONCURRENT_RACE_WORKERS,
                    thread_name_prefix="race-proxy-worker",
                )
                logger.info(
                    "Created shared race worker pool (max_workers=%d)",
                    MAX_CONCURRENT_RACE_WORKERS,
                )
    return _SHARED_EXECUTOR


class Backend:
    """One upstream OpenAI-compatible chat-completions endpoint.

    Owns request assembly (headers, auth) and delegates the actual
    fetch to ``self.caller`` (see ``callers/base.py``) and all
    retry/repair decisions to its ``repairs`` registry (see
    ``repairs.py``). Swap in a different registry, via the ``repairs``
    constructor argument, or per-backend in config, to change which
    repairs run for this backend without touching this class. Swap in
    a different ``caller`` (e.g. ``callers.cli_caller.CliCaller``
    instead of the default ``callers.http_caller.HttpCaller``) to
    reach a backend that has no HTTP API at all, without touching this
    class either, that split is the whole point: HOW to fetch bytes
    (caller) and WAS the fetch usable (repairs / response_contracts)
    are independent axes, see callers/base.py's docstring.
    """

    __slots__ = ("name", "base_url", "model", "api_key", "headers", "repairs", "caller", "extra_body", "_cooldown_key")

    def __init__(
        self, name: str, base_url: str, model: str, api_key: str = "",
        headers: Optional[dict] = None, repairs: Optional[RepairRegistry] = None,
        caller: Optional[Caller] = None, extra_body: Optional[dict] = None,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or ""
        # Backends sharing an endpoint and credential are one upstream API
        # for cooldown purposes, even when they serve different models.
        self._cooldown_key = (
            self.base_url,
            hashlib.sha256(self.api_key.encode("utf-8")).digest(),
        )
        self.headers = headers or {}
        # Fixed fields merged into every outbound request body for this
        # backend specifically (e.g. a vendor-specific reasoning/thinking
        # knob like {"reasoning_effort": "minimal"}), applied BEFORE
        # "model"/"stream" are force-set in call() below so a caller
        # can't accidentally override those two via extra_body. Generic
        # mechanism, this class has no idea what any given key means,
        # that's each provider's concern (see providers/http/*.py).
        self.extra_body = extra_body or {}
        # Defaults to every registered strategy (DEFAULT_REGISTRY plus
        # anything a custom_repairs_module added to it at startup). Pass
        # an empty RepairRegistry() to disable all repairs for this
        # backend, or registry.select([...]) to opt into a subset.
        self.repairs = repairs if repairs is not None else DEFAULT_REGISTRY
        # Defaults to pooled HTTP (today's behavior, unchanged) — pass
        # a callers.cli_caller.CliCaller (or your own Caller subclass)
        # to reach a backend that isn't an HTTP endpoint at all.
        self.caller = caller if caller is not None else HttpCaller(self.base_url)

    def cooldown_remaining(self) -> float:
        """Seconds until this endpoint/credential may re-enter a race."""
        with _BACKEND_COOLDOWNS_LOCK:
            disabled_until = _BACKEND_COOLDOWNS.get(self._cooldown_key, 0.0)
        return max(0.0, disabled_until - time.monotonic())

    def health_status(self) -> dict:
        remaining = self.cooldown_remaining()
        return {
            "name": self.name,
            "available": remaining <= 0,
            "cooldown_remaining_seconds": round(remaining, 1),
        }

    def _disable_after_http_failure(self, status_code: Optional[int]) -> None:
        if status_code not in BACKEND_COOLDOWN_STATUS_CODES:
            return
        now = time.monotonic()
        with _BACKEND_COOLDOWNS_LOCK:
            disabled_until = max(
                _BACKEND_COOLDOWNS.get(self._cooldown_key, 0.0),
                now + BACKEND_COOLDOWN_SECONDS,
            )
            _BACKEND_COOLDOWNS[self._cooldown_key] = disabled_until
        logger.warning(
            "backend-temporarily-disabled endpoint=%s model=%s status=%d cooldown=%.0fs",
            self.base_url, self.model, status_code, BACKEND_COOLDOWN_SECONDS,
        )

    def _do_request(self, body: dict, timeout: float) -> dict:
        """One fetch attempt against this backend, via ``self.caller``
        (pooled HTTP by default, see connection_pool.py; a CLI
        subprocess if a CliCaller was configured, see
        callers/cli_caller.py — this method does not know or care
        which).

        Returns a dict: {"ok": bool, "backend": name, "latency": float,
        "data": <parsed json or None>, "error": <str or None>,
        "status_code": <int or None>}. This is the ONLY method in this
        file that knows how to talk to a backend at all, everything
        above it (repair ladders, racing) operates on this dict shape
        only, regardless of transport.
        """
        headers = {"Content-Type": "application/json"}
        headers.update(self.headers)
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            # Some keyless free tiers (e.g. OpenCode Zen free) 401 on ANY
            # Authorization header, even an empty bearer. Explicitly send
            # an empty string to override any client default.
            headers["Authorization"] = ""

        payload_bytes = json.dumps(body).encode()
        t0 = time.time()
        try:
            status, raw = self.caller.call(payload_bytes, headers, timeout)
            latency = time.time() - t0
            logger.debug(
                "request backend=%s req_bytes=%d status=%d resp_bytes=%d latency=%.2fs timeout=%.1fs",
                self.name, len(payload_bytes), status, len(raw), latency, timeout,
            )
            if status == 200:
                # HTTP 200 is necessary but NOT sufficient for "this
                # backend actually answered" — a 200 can wrap SSE bytes
                # that leaked through, a reasoning model that burned its
                # whole budget and returned blank content, or a
                # safety-filtered candidate. Delegate that judgment to
                # this backend's vendor-specific ProviderContract
                # (response_contracts.py) instead of a bare json.loads +
                # generic status check — see that module's docstring for
                # why this is an Adapter (translate N vendor wire
                # formats into one canonical shape), not a Visitor.
                contract = CONTRACT_REGISTRY.get(self.name)
                parsed = contract.parse(raw, status, requested_model=body.get("model"))
                if not parsed.ok:
                    logger.warning(
                        "contract-reject backend=%s contract=%s bytes=%d %s",
                        self.name, contract.version, len(raw), parsed.error,
                    )
                    return {"ok": False, "backend": self.name, "latency": latency, "data": parsed.data,
                             "error": parsed.error, "status_code": 200}
                return {"ok": True, "backend": self.name, "latency": latency, "data": parsed.data,
                         "error": None, "status_code": 200}
            err_body = raw.decode(errors="replace")[:500]
            logger.warning("http-error backend=%s status=%d latency=%.2fs body=%s",
                           self.name, status, latency, err_body)
            return {"ok": False, "backend": self.name, "latency": latency, "data": None,
                     "error": f"HTTP {status}: {err_body}", "status_code": status}
        except Exception as e:
            latency = time.time() - t0
            logger.debug("attempt-failed backend=%s latency=%.2fs error=%s", self.name, latency, e)
            return {"ok": False, "backend": self.name, "latency": latency, "data": None,
                     "error": str(e), "status_code": None}

    def call(self, payload: dict, timeout: float) -> dict:
        """Issue the chat-completions request, applying this backend's
        repair registry to any fixable failure before giving up.

        The original attempt and every possible repair retry share one
        overall *timeout* budget, tracked as a deadline rather than
        divided into fixed slices upfront, some repairs (a boosted
        max_tokens against a slow reasoning model, observed 20-30s for
        nemotron-3.5-lightning-free) legitimately need more of the
        budget than a naive 1/N split would give them. See
        ``repairs.RepairRegistry.attempt`` for the deadline-tracking
        logic.

        Returns a dict shaped like :meth:`_do_request`'s, plus
        ``"repaired_rung"``: None if the first attempt just worked, or a
        ``"+"``-joined list of ``"<strategy>:<rung>"`` tags for whatever
        actually fixed it. See ``repairs.RepairRegistry.attempt``.
        """
        body = dict(payload)
        body.update(self.extra_body)
        body["model"] = self.model
        # Upstream input concern: normalize the outbound request shape
        # before it reaches a vendor backend. A streamed upstream
        # response is unusable here no matter what: raw SSE text
        # ("data: {...}\n\n...") fails json.loads() on every single
        # attempt, guaranteeing a failure after burning the full race
        # timeout. Force non-streaming upstream unconditionally,
        # regardless of what the inbound client requested. The inbound
        # client's own stream preference is handled entirely
        # separately, downstream, in wire_format.py.
        body["stream"] = False

        t_start = time.monotonic()
        deadline = t_start + timeout

        first_attempt_timeout = max(timeout, MIN_PER_ATTEMPT_TIMEOUT)
        result = self._do_request(body, first_attempt_timeout)
        result["repaired_rung"] = None

        result, _final_body = self.repairs.attempt(
            do_request=lambda b, t: self._do_request(b, max(t, MIN_PER_ATTEMPT_TIMEOUT)),
            body=body,
            result=result,
            deadline=deadline,
            backend_name=self.name,
        )

        self._disable_after_http_failure(result.get("status_code"))

        result["latency"] = time.monotonic() - t_start
        return result


def _response_is_usable(data: dict, require_finish_reason: Optional[str]) -> bool:
    """Race-level usability gate: does this WINNING candidate have real
    content and (optionally) the expected finish_reason?

    This is deliberately simpler than anything in repairs.py, it's the
    bar a response has to clear to WIN the race, not a diagnosis of why a
    losing response failed. A backend that comes back empty here just
    loses the race silently; the repair lader inside Backend.call()
    already had its chance to fix that before the result ever reaches
    here.
    """
    try:
        choice = data["choices"][0]
        msg = choice.get("message", {})
        content = msg.get("content") or ""
        if not content.strip():
            return False
        if require_finish_reason and choice.get("finish_reason") != require_finish_reason:
            return False
        return True
    except (KeyError, IndexError, TypeError):
        return False


def race(backends: list[Backend], payload: dict, timeout: float, require_finish_reason: Optional[str]) -> dict:
    """Fire all backends in parallel; return the first USABLE result.

    Each backend has already run its own repair ladder internally (see
    Backend.call) before its result ever reaches this function, so a
    backend that "wins" here already survived both its own retries AND
    this race-level usability check.

    Returns as soon as a winner is found, does NOT wait for slower
    losing backends to finish their own (possibly much longer, e.g. a
    repair-ladder retry against a slow model) attempts.

    Uses the process-wide shared executor (_get_shared_executor) rather
    than creating a new ThreadPoolExecutor per call, same reasoning as
    a database connection pool created once at startup rather than
    opened fresh per query. Because the pool is shared and long-lived,
    we must NOT call its `.shutdown()` here (that would tear down the
    pool for every other in-flight or future request); losing futures
    for this call are simply left to finish on their own in the shared
    pool's worker threads, same as a DB pool leaves an in-flight query
    running on its own connection after a caller times out waiting on
    it.
    """
    t_start = time.time()
    results_seen = []
    available_backends = []
    cooling_backends = []
    for backend in backends:
        remaining = backend.cooldown_remaining()
        if remaining > 0:
            cooling_backends.append((backend.name, remaining))
            logger.info(
                "race-skip backend=%s cooldown_remaining=%.1fs",
                backend.name, remaining,
            )
        else:
            available_backends.append(backend)

    if not available_backends:
        if cooling_backends:
            details = ", ".join(
                f"{name} ({remaining:.1f}s)" for name, remaining in cooling_backends
            )
            error = f"All configured backends are temporarily disabled; retry after: {details}"
        else:
            error = "No backends are configured."
        return {
            "ok": False,
            "backend": None,
            "latency": time.time() - t_start,
            "data": None,
            "error": error,
        }

    ex = _get_shared_executor()
    futures = {ex.submit(b.call, payload, timeout): b for b in available_backends}
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=timeout + 5):
            b = futures[fut]
            r = fut.result()
            results_seen.append(r)
            if r["ok"] and not _response_is_usable(r["data"], require_finish_reason):
                # Parsed fine but failed the usability gate (blank content /
                # wrong finish_reason). Log WHY, with a content preview, so
                # extraction-shape failures are visible instead of silent.
                try:
                    _ch = r["data"]["choices"][0]
                    _content = (_ch.get("message") or {}).get("content") or ""
                    _fr = _ch.get("finish_reason")
                    _reasoning = (_ch.get("message") or {}).get("reasoning_content")
                    logger.warning(
                        "race-reject backend=%s finish_reason=%r content_chars=%d "
                        "has_reasoning=%s preview=%r",
                        b.name, _fr, len(_content), bool(_reasoning),
                        _content[:200],
                    )
                except Exception:
                    logger.warning("race-reject backend=%s data-shape-unexpected keys=%s",
                                   b.name, list(r["data"].keys()) if isinstance(r.get("data"), dict) else type(r.get("data")))
            if r["ok"] and _response_is_usable(r["data"], require_finish_reason):
                r["race_wall_clock"] = time.time() - t_start
                logger.info(
                    "race winner=%s latency=%.2fs wall_clock=%.2fs repaired_rung=%s",
                    b.name, r["latency"], r["race_wall_clock"], r.get("repaired_rung"),
                )
                return r
    except concurrent.futures.TimeoutError:
        pass

    # No usable winner, surface the most informative failure.
    wall_clock = time.time() - t_start
    logger.warning("race: no usable winner after %.2fs, %d attempt(s) seen", wall_clock, len(results_seen))
    return {
        "ok": False,
        "backend": None,
        "latency": wall_clock,
        "data": None,
        "error": f"No backend returned a usable response within {timeout}s. "
                 f"Attempts: {[(r['backend'], r['ok'], r.get('error')) for r in results_seen]}",
    }


class RaceProxyHandler(BaseHTTPRequestHandler):
    backends: list[Backend] = []
    timeout: float = DEFAULT_TIMEOUT
    require_finish_reason: Optional[str] = "stop"
    compaction_memory: dict = {}

    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse_chunk_response(self, data: dict) -> None:
        """Answer a ``stream: true`` request over SSE. Framing/shaping
        logic lives in ``wire_format.py`` (output-concern module,
        mirrors providers/ for input and callers/ for transport) —
        core only knows it has a final answer and needs to hand it
        back in whatever wire shape was requested, not how that shape
        is built.
        """
        body = wire_format.build_sse_body(data)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/health", "/v1/health"):
            self._send_json(200, {
                "status": "ok",
                "backends": [b.name for b in self.backends],
                "backend_health": [b.health_status() for b in self.backends],
                "timeout": self.timeout,
                # Connection-pool stats per host, same shape a DB pool's
                # metrics endpoint typically exposes (active/idle
                # counts), useful for spotting exhaustion before it
                # surfaces as a client-visible TimeoutError.
                "connection_pools": GLOBAL_POOL_MANAGER.stats(),
            })
            return
        if self.path == "/v1/models":
            self._send_json(200, {
                "object": "list",
                "data": [{"id": "race-proxy", "object": "model", "owned_by": "hermes-race-proxy"}],
            })
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_json(404, {"error": "not found"})
            return
        raw = b""
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw)
        except Exception as e:
            logger.warning("client-bad-request bytes=%d error=%s", len(raw) if raw else 0, e)
            self._send_json(400, {"error": f"invalid JSON body: {e}"})
            return

        # Client-side request context, so a slow/failing race can be tied
        # back to what was asked of the proxy (compaction calls are huge;
        # a small chat ping is not).
        try:
            _nmsgs = len(payload.get("messages", []))
            _last = (payload.get("messages") or [{}])[-1]
            _ctx = f"in_bytes={length} messages={_nmsgs} stream={payload.get('stream')} max_tokens={payload.get('max_tokens')} last_role={_last.get('role')!r}"
        except Exception:
            _ctx = f"in_bytes={length} (message summary failed)"
        logger.info("race-start %s", _ctx)

        # Optional memory-block augmentation (compaction intent). Appends only;
        # never replaces the caller's summarization contract.
        _cm = getattr(self, "compaction_memory", None)
        if _cm and _cm.get("enabled"):
            payload = augment_compaction_payload(payload, _cm)
            logger.info("compaction-memory format=%s target_model=%r",
                        select_memory_format(_cm), _cm.get("target_model") or "")

        _t = time.time()
        result = race(self.backends, payload, self.timeout, self.require_finish_reason)
        logger.info("race-done ok=%s backend=%s wall=%.2fs", result["ok"], result.get("backend"), time.time() - _t)
        if result["ok"]:
            data = result["data"]
            # Tag which backend actually served this, for observability
            # (non-standard field, harmless to OpenAI-compatible clients).
            data["_race_proxy"] = {
                "winner": result["backend"],
                "latency": round(result["latency"], 3),
                "repaired_rung": result.get("repaired_rung"),
            }
            # Downstream output concern: honor the inbound client's own
            # stream preference independently of the upstream leg
            # (which always forces stream:false to the real backend,
            # see Backend._do_request above). Any OpenAI-compatible
            # client that requested stream:true expects SSE framing
            # back and decodes accordingly; wire_format.py owns that
            # shaping so this stays a plain dispatch, not a place
            # where consumer-specific knowledge accumulates.
            if wire_format.wants_streaming_response(payload):
                self._send_sse_chunk_response(data)
            else:
                self._send_json(200, data)
        else:
            self._send_json(502, {"error": {"message": result["error"], "type": "race_proxy_all_backends_failed"}})


def _pool_token(pool_file: Optional[str], provider: str) -> str:
    """Fetch an API key for ``provider`` from Hermes's credential pool
    (~/.hermes/auth.json -> credential_pool.<provider>), returning the
    lowest-priority entry with a non-empty access_token. Returns '' when the
    pool is absent, unparseable, or lacks the provider, so callers can fall
    back to a secrets map or env var."""
    try:
        path = os.path.expanduser(pool_file or "~/.hermes/auth.json")
        with open(path, "r") as f:
            auth = json.load(f)
        entries = (auth.get("credential_pool") or {}).get(provider) or []
        ranked = sorted(entries, key=lambda e: (e.get("priority", 0), e.get("id", "")))
        for e in ranked:
            tok = (e.get("access_token") or "").strip()
            if tok:
                return tok
    except Exception as exc:  # missing/corrupt pool -> no key, caller falls back
        logger.debug("no credential-pool token for %r: %s", provider, exc)
    return ""


def build_backends_from_models_file(models_file: str, intent: Optional[str], secrets: Optional[dict] = None, pool_file: Optional[str] = None) -> list[dict]:
    """Resolve a ``models_file`` (race-models.yaml) into backend config dicts.

    Two top-level maps:
      providers: { name: { base_url, [api_key_ref|api_key_env|api_key], headers, [alias_of] } }  # endpoint registry
      intents:   { <anchor>: { <provider>: [models...] } }            # anchors first, providers as sub-keys

    A model under a provider binds to that provider's endpoint (anchors are
    the top-level "what the proxy is for", providers are sub-keys). API keys
    are NOT stored inline in the models doc: a provider references one via
    ``api_key_ref`` (a name looked up in the ``secrets`` map, e.g. from a
    user-supplied secrets file) or ``api_key_env`` (an environment variable),
    so keys are supplied separately/manually and never committed. ``alias_of``
    lets two provider names share one endpoint, e.g. a vendor API that is the
    same as another provider's. If ``intent`` is set, only that anchor is
    expanded; otherwise all anchors are. Identical (model, endpoint) entries
    are deduped so a model shared across anchors isn't raced twice. Returns
    plain backend config dicts for the normal build path.
    """
    data = load_config(models_file) or {}
    providers = data.get("providers", {}) or {}
    intents = data.get("intents") or {}
    if not isinstance(intents, dict):
        raise ValueError(f"models_file {models_file}: expected top-level `intents:` (anchor -> provider -> models)")

    def resolve(name: str) -> dict:
        seen: set = set()
        cur = name
        while isinstance(providers.get(cur), dict) and providers[cur].get("alias_of"):
            if cur in seen:
                break
            seen.add(cur)
            cur = providers[cur]["alias_of"]
        return providers.get(cur, {})

    seen_key: set = set()
    backends: list[dict] = []
    for iname, prov_map in intents.items():
        if intent and iname != intent:
            continue
        if not isinstance(prov_map, dict):
            continue
        for pname, models in prov_map.items():
            pconf = resolve(pname)
            if not isinstance(pconf, dict):
                raise ValueError(f"models_file {models_file}: provider '{pname}' (intent '{iname}') has no entry in `providers:`")
            base_url = (pconf.get("base_url") or "").rstrip("/")
            api_key = (pconf.get("api_key") or "").strip()
            if not api_key and pconf.get("api_key_ref"):
                ref = pconf["api_key_ref"]
                # Prefer Hermes's credential pool for the reference; fall back
                # to the secrets map (e.g. a local secrets file), so keys stay
                # out of the source-of-truth doc.
                api_key = _pool_token(pool_file, ref) or (secrets or {}).get(ref, "")
            if not api_key and pconf.get("api_key_env"):
                api_key = os.environ.get(pconf["api_key_env"], "")
            if pconf.get("requires_api_key") and not api_key:
                logger.warning(
                    "skipping provider=%s intent=%s because its required credential is unavailable",
                    pname, iname,
                )
                continue
            headers = pconf.get("headers", {})
            if isinstance(models, str):
                models = [models]
            for m in models:
                extra_body = pconf.get("extra_body")
                if isinstance(m, dict):
                    extra_body = m.get("extra_body", extra_body)
                    m = m.get("model") or ""
                key = (m, base_url)
                if key in seen_key:
                    continue
                seen_key.add(key)
                backends.append({
                    "name": m, "base_url": base_url, "model": m,
                    "api_key": api_key, "headers": headers,
                    "extra_body": extra_body,
                })
    return backends


_MEMORY_MARKER = "## MEMORY SNAPSHOT"

_MEMORY_INSTRUCTIONS = {
    "kv": (
        'After the structured summary, append one final section titled "## MEMORY SNAPSHOT".\n'
        'Inside it emit ONLY lines of the form `key = value`, one fact per line, no prose and no bullets.\n'
        'Use stable keys in this order: goal, constraint.N, decision.N, artifact.N, error.N, open_loop.N, next_action.\n'
        'N is a zero-based index (constraint.0, constraint.1, ...).\n'
        'Preserve exact identifiers verbatim: file paths, commands, config keys, provider ids, error strings, URLs. '
        'Write secrets as [REDACTED]. Omit any key that has no value.\n'
    ),
    "json": (
        'After the structured summary, append one final section titled "## MEMORY SNAPSHOT" containing a single '
        'fenced ```json block with this shape: {"goal": str, "constraints": [str], "decisions": [str], '
        '"artifacts": [str], "errors": [str], "open_loops": [str], "next_action": str}.\n'
        'Every array item is one self-contained fact. Preserve exact identifiers verbatim (paths, commands, '
        'config keys, provider ids, error strings, URLs); write secrets as [REDACTED]. Omit empty fields.\n'
    ),
    "xml": (
        'After the structured summary, append one final section titled "## MEMORY SNAPSHOT" containing only:\n'
        '<memory_snapshot><goal>...</goal><constraints><item>...</item></constraints>'
        '<decisions><item>...</item></decisions><artifacts><item>...</item></artifacts>'
        '<errors><item>...</item></errors><open_loops><item>...</item></open_loops>'
        '<next_action>...</next_action></memory_snapshot>\n'
        'One fact per item. Preserve exact identifiers verbatim; write secrets as [REDACTED]. Omit empty elements.\n'
    ),
}

# Substring -> the text shape that family is most used to reading. Evidence says
# the delimiter itself moves accuracy by well under a point for frontier models;
# the value here is the stable-key memory block, not the wrapper syntax.
_FAMILY_FORMATS = (
    (("claude", "anthropic"), "xml"),
    (("gpt", "openai", "codex"), "json"),
    (("gemini", "google"), "json"),
    (("deepseek", "qwen", "glm", "kimi", "minimax", "mimo", "llama", "mistral"), "kv"),
)


def select_memory_format(rules: dict) -> str:
    """Pick a memory-block shape: explicit ``format`` wins, else target-model family, else default."""
    fmt = str(rules.get("format") or "auto").strip().lower()
    if fmt in _MEMORY_INSTRUCTIONS:
        return fmt
    target = str(rules.get("target_model") or "").strip().lower()
    for needles, mapped in _FAMILY_FORMATS:
        if any(n in target for n in needles):
            return mapped
    default = str(rules.get("default_format") or "kv").strip().lower()
    return default if default in _MEMORY_INSTRUCTIONS else "kv"


def augment_compaction_payload(payload: dict, rules: Optional[dict]) -> dict:
    """Append a memory-block output requirement to the summarizer's system message.

    This is the closest a black-box proxy can get to "native memory": a stable
    key/value text block the target model reads like recalled state, appended to
    (never replacing) the caller's own summarization contract. The summary stays
    plain text, so any consumer that treats it as an assistant message is
    unaffected. No-op when disabled, when there is no system message, or when
    the marker is already present (idempotent across retries).
    """
    if not isinstance(payload, dict) or not rules or not rules.get("enabled"):
        return payload
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return payload
    messages = list(messages)
    idx = next((i for i, m in enumerate(messages)
                if isinstance(m, dict) and m.get("role") == "system"), None)
    if idx is None:
        return payload
    msg = messages[idx]
    content = msg.get("content")
    if isinstance(content, str):
        if _MEMORY_MARKER in content:
            return payload
        messages[idx] = {**msg, "content": content.rstrip() + "\n\n" + _MEMORY_INSTRUCTIONS[select_memory_format(rules)]}
    elif isinstance(content, list):
        if any(isinstance(p, dict) and _MEMORY_MARKER in str(p.get("text") or "") for p in content):
            return payload
        messages[idx] = {**msg, "content": [*content, {"type": "text", "text": _MEMORY_INSTRUCTIONS[select_memory_format(rules)]}]}
    return {**payload, "messages": messages}


def load_config(path: Optional[str]) -> dict:
    if path is None:
        return {}
    with open(path, "r") as f:
        text = f.read()
    if path.endswith((".yaml", ".yml")):
        if yaml is None:
            print("PyYAML not installed; install with `pip install pyyaml` or use a .json config", file=sys.stderr)
            sys.exit(1)
        cfg = yaml.safe_load(text) or {}
    else:
        cfg = json.loads(text)
    cfg_dir = os.path.dirname(os.path.abspath(path)) if path else "."

    def _abspath(p: str) -> str:
        # ``$HERMES_HOME`` / ``${HERMES_HOME}`` keeps machine-local files
        # (secrets_file, pool_file) portable across users and custom Hermes
        # roots; when the variable is unset it falls back to the conventional
        # ~/.hermes, so no absolute home path is ever baked into a committed
        # config. Other env vars still expand via expandvars.
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        p = p.replace("${HERMES_HOME}", home).replace("$HERMES_HOME", home)
        p = os.path.expanduser(os.path.expandvars(p))
        return p if os.path.isabs(p) else os.path.join(cfg_dir, p)

    # Single-file model source of truth: a ``models_file`` pointer replaces
    # the inline ``backends:`` list entirely (dedupes endpoints per provider,
    # binds each model to its provider under an intent). Inline ``backends:``
    # still works unchanged when no ``models_file`` is set. Relative paths in
    # ``models_file``/``secrets_file`` resolve against the config file's dir,
    # so the whole ``config/`` can move or be cloned anywhere.
    mf = cfg.get("models_file")
    if mf and not cfg.get("backends"):
        _secrets: dict = {}
        sf = cfg.get("secrets_file")
        if sf:
            try:
                _secrets = load_config(_abspath(sf)) or {}
            except Exception as e:
                logger.warning("could not load secrets_file %s: %s", sf, e)
        cfg["backends"] = build_backends_from_models_file(
            _abspath(mf), cfg.get("intent"), _secrets,
            _abspath(cfg["pool_file"]) if cfg.get("pool_file") else None,
        )
    return cfg


def build_registry(cfg: dict) -> RepairRegistry:
    """Build the master repair registry for this run: the built-in
    strategies (structured-output relaxation, token-starvation boost)
    plus anything loaded from ``custom_repairs_module`` in config.

    Per-backend selection (``backends[].repairs: [...]``) happens later,
    in :func:`build_backends_from_config`, by filtering this master
    registry with :meth:`RepairRegistry.select`.
    """
    custom_module = cfg.get("custom_repairs_module")
    if custom_module:
        load_custom_repairs(custom_module, DEFAULT_REGISTRY)
    return DEFAULT_REGISTRY


def build_backends_from_config(cfg: dict, registry: Optional[RepairRegistry] = None) -> list[Backend]:
    """Builds every configured backend, including CLI-only ones.

    Each ``backends[]`` entry defaults to HTTP (today's only behavior,
    unchanged): ``base_url`` + ``model`` + optional ``api_key``/
    ``headers``. An entry can instead set ``"caller": "cli"`` with a
    ``"command": [...]`` list to reach a backend through its own CLI
    (see callers/cli_caller.py) instead of HTTP — that entry needs no
    ``base_url`` at all, since there is no HTTP endpoint to point at.
    """
    registry = registry if registry is not None else build_registry(cfg)
    backends = []
    for entry in cfg.get("backends", []):
        repair_names = entry.get("repairs")
        backend_registry = (
            registry.select(repair_names) if repair_names is not None else registry
        )
        caller_kind = (entry.get("caller") or "http").lower()
        if caller_kind == "cli":
            from callers.cli_caller import CliCaller
            caller = CliCaller(command_template=entry["command"], cwd=entry.get("cwd"))
            base_url = entry.get("base_url", f"cli://{entry['name']}")
        else:
            caller = None  # Backend.__init__ defaults to HttpCaller(base_url)
            base_url = entry["base_url"]
        backends.append(Backend(
            name=entry["name"],
            base_url=base_url,
            model=entry["model"],
            api_key=entry.get("api_key", ""),
            headers=entry.get("headers", {}),
            repairs=backend_registry,
            caller=caller,
            extra_body=entry.get("extra_body"),
        ))
    return backends


def run_server(cfg: dict, host: Optional[str] = None, port: Optional[int] = None,
                timeout: Optional[float] = None) -> ThreadingHTTPServer:
    """Build and start the proxy's HTTP server from a config dict.

    Backend selection: if ``cfg['custom_discovery_module']`` is set, its
    ``discover_backends(cfg)`` runs ONCE here (see ``discovery.py``) and
    its result is used; otherwise (or on any failure in a custom
    module) the static ``backends:`` list from config is used, exactly
    as before this feature existed. Discovery is a startup-time cost
    only, it never runs per-request, so an exhaustive probe of a dozen
    candidate models to pick the fastest few is a reasonable thing to do
    there.

    Returns the (already-``serve_forever``-ready but not yet serving)
    server object, callers own the run loop, so this is usable both by
    the CLI entrypoint (``race_proxy.py``) and by anything embedding the
    proxy as a library.
    """
    host = host or cfg.get("host", DEFAULT_HOST)
    port = port or cfg.get("port", DEFAULT_PORT)
    timeout = timeout or cfg.get("timeout", DEFAULT_TIMEOUT)
    require_finish_reason = cfg.get("require_finish_reason", "stop")

    backends = load_and_run_discovery(
        cfg, build_static_backends=lambda: build_backends_from_config(cfg),
    )
    if not backends:
        raise RuntimeError(
            "No backends configured. Provide a config with a `backends:` list, "
            "or a working `custom_discovery_module`."
        )

    RaceProxyHandler.backends = backends
    RaceProxyHandler.timeout = timeout
    RaceProxyHandler.require_finish_reason = require_finish_reason
    RaceProxyHandler.compaction_memory = cfg.get("compaction_memory") or {}

    server = ThreadingHTTPServer((host, port), RaceProxyHandler)
    logger.info(
        "hermes-race-proxy listening on http://%s:%s, racing backends: %s (timeout=%ss)",
        host, port, ", ".join(b.name for b in backends), timeout,
    )
    return server
