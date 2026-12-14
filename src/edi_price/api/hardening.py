"""HTTP hardening for the API: body size limit, rate limits, security headers and plain error responses.

In-process limits suit one API instance. Behind a load balancer (AWS, later) the same limits move to the
gateway or WAF; these stay as a second layer.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable

from fastapi import Request
from fastapi.responses import JSONResponse

log = logging.getLogger("edi_price.api")

MAX_BODY_BYTES = int(os.environ.get("API_MAX_BODY_BYTES", 64 * 1024))   # the largest real body is ~6 KB

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",                                    # case data never sits in a shared cache
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",   # JSON only, never a page
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Resource-Policy": "same-site",
}
# Endpoints that call a model (cost money) or send something: a tighter limit per person.
COSTLY = {("POST", "/api/cases/{case_id}/analyze"), ("POST", "/api/cases/{case_id}/chat"),
          ("POST", "/api/cases/{case_id}/decision"), ("POST", "/api/drafts/{draft_id}/send"),
          ("PATCH", "/api/drafts/{draft_id}")}


class Buckets:
    """Token buckets: `per_minute` requests a minute per key, bursts up to the same number."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.rate, self.capacity, self.clock = per_minute / 60.0, float(per_minute), clock
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, key: str) -> float:
        """0 if allowed, else the seconds to wait."""
        with self._lock:
            now = self.clock()
            tokens, last = self._state.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens >= 1:
                self._state[key] = (tokens - 1, now)
                if len(self._state) > 50_000:                    # forget idle keys; never grows without bound
                    self._state = {k: v for k, v in self._state.items() if now - v[1] < 300}
                return 0.0
            self._state[key] = (tokens, now)
            return (1 - tokens) / self.rate


def _too_many(wait: float) -> JSONResponse:
    return JSONResponse({"detail": "Too many requests. Wait a moment and try again."}, status_code=429,
                        headers={"Retry-After": str(max(1, int(wait + 0.999)))})


def install(app, user_key: Callable[[Request], str | None]) -> None:
    """Add the hardening middleware to `app`. `user_key` returns a stable id for the signed-in caller, if any."""
    general = Buckets(int(os.environ.get("API_RATE_PER_MIN", 600)))           # per client address
    costly = Buckets(int(os.environ.get("API_COSTLY_RATE_PER_MIN", 20)))      # per person, model or send calls

    @app.middleware("http")
    async def harden(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            declared = request.headers.get("content-length")
            if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
                return JSONResponse({"detail": "Request body too large."}, status_code=413)
            body = await request.body()                       # chunked bodies: measured, not trusted
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"detail": "Request body too large."}, status_code=413)
        client = request.client.host if request.client else "unknown"
        wait = general.take(f"ip:{client}")
        if wait:
            return _too_many(wait)
        if request.method in ("POST", "PATCH"):
            route = next((r.path for r in app.router.routes
                          if getattr(r, "path_regex", None) and r.path_regex.match(request.url.path)), None)
            if (request.method, route) in COSTLY:
                who = user_key(request) or f"ip:{client}"
                wait = costly.take(who)
                if wait:
                    return _too_many(wait)
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.exception_handler(Exception)
    async def unexpected(request: Request, e: Exception):
        """No stack traces, SQL or file paths in responses: an id the team can find in the log."""
        error_id = uuid.uuid4().hex[:12]
        log.exception("unhandled error %s on %s %s", error_id, request.method, request.url.path)
        return JSONResponse({"detail": f"Something went wrong on our side (error {error_id}). Reload the page to "
                                       "see whether your change was saved, and tell IT the error id if it repeats."},
                            status_code=500)
