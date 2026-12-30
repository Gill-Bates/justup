#!/usr/bin/env python3
#
# app/middleware/csrf.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""CSRF protection middleware for UI routes."""

from __future__ import annotations

import posixpath
import secrets
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..utils.auth_helpers import session_cookie_name
from ..utils.client_ip import request_is_https
from ..utils.constants import SESSION_MAX_DAYS_MAX
from .security_headers import CSP_REPORT_PATH

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_DEFAULT_PORTS = {"http": 80, "https": 443}

# UI paths and the cookie-authenticated /me routes require CSRF protection.
UI_PREFIXES = ("/ui/", "/login")
# The token must outlive the longest session; a shorter cookie would make writes of a still valid session fail with 403.
CSRF_COOKIE_MAX_AGE = SESSION_MAX_DAYS_MAX * 24 * 3600


_NORMALIZED_UI_PREFIXES = tuple(posixpath.normpath(prefix).lower() for prefix in UI_PREFIXES)
_CSRF_ROTATION_PATHS = frozenset({"/login", "/me/password", "/me/complete-required-change", "/logout"})


class CSRFMiddleware(BaseHTTPMiddleware):
    """
    Double-Submit-Cookie CSRF Protection.

    1. Generates a random token and sets it as a cookie (HttpOnly=False).
    2. On state-changing methods (POST, etc.), validates that the
       header 'X-CSRF-Token' matches the cookie.
    3. Rejects state-changing requests whose Origin header does not match the Host.
    """

    def _requires_csrf(self, path: str) -> bool:
        """Check if path requires CSRF protection."""
        # Normalize path to prevent bypass via //ui/, /UI/, /ui/../ui/, etc.
        normalized = posixpath.normpath(path).lower()

        if normalized in {"/me/theme", "/me/complete-required-change", "/me/dashboard-layout", "/logout"}:
            return True

        for norm_prefix in _NORMALIZED_UI_PREFIXES:
            if normalized.startswith(norm_prefix + "/") or normalized == norm_prefix:
                return True
        return False

    def _check_origin(self, request: Request, *, required: bool = False) -> bool:
        """
        Validate that the Origin header matches the Host header (Host itself is client-controlled, see below).

        Returns True if valid or no Origin header present.
        Note: Only uses Host header (not X-Forwarded-Host) to prevent
        client-side spoofing. Trust X-Forwarded-Host only if set by
        a verified reverse proxy with proper firewall rules.
        """
        origin = request.headers.get("Origin")
        if not origin:
            return not required

        # The Host header is set by the client and can be forged; this comparison only ties Origin to
        # whatever Host the request carries. It is a defence in depth on top of the CSRF token. It relies on
        # the deployment to validate Host (a reverse proxy with a fixed server name or trusted-host rules).
        host = request.headers.get("Host", "")

        try:
            o = urlsplit(origin)
            h = urlsplit(f"//{host}")
            if o.scheme not in _DEFAULT_PORTS or not o.hostname or not h.hostname:
                return False
            if o.hostname.lower() != h.hostname.lower():
                return False
            # A Host header without a port is ambiguous; assume the origin scheme's default.
            origin_port = o.port or _DEFAULT_PORTS[o.scheme]
            host_port = h.port or _DEFAULT_PORTS[o.scheme]
            if origin_port != host_port:
                return False
            # Reject plain-http origins on HTTPS requests; https origins behind an
            # untrusted TLS-terminating proxy stay allowed (scheme is not visible there).
            return not (o.scheme == "http" and request_is_https(request))
        except ValueError:
            return False

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        csrf_token = request.cookies.get("csrf_token")
        new_token = False
        if not csrf_token:
            csrf_token = secrets.token_urlsafe(32)
            new_token = True

        request.state.csrf_token = csrf_token

        normalized_path = posixpath.normpath(request.url.path).lower()
        cookie_name = session_cookie_name(request)
        # The CSP report sink ignores the session; browsers send reports with cookies but never with a CSRF header.
        cookie_auth = (
            bool(request.cookies.get(cookie_name))
            and not request.headers.get("Authorization", "").strip()
            and normalized_path != CSP_REPORT_PATH
        )
        if request.method not in SAFE_METHODS and (self._requires_csrf(request.url.path) or cookie_auth):
            if not self._check_origin(request, required=cookie_auth):
                return JSONResponse(content={"detail": "Cross-origin request blocked"}, status_code=403)

            submitted_token = request.headers.get("X-CSRF-Token")
            if not submitted_token or not secrets.compare_digest(submitted_token.encode(), csrf_token.encode()):
                return JSONResponse(content={"detail": "CSRF Token mismatch or missing"}, status_code=403)

        response = await call_next(request)

        if (
            request.method not in SAFE_METHODS
            and normalized_path in _CSRF_ROTATION_PATHS
            and response.status_code < 400
        ):
            csrf_token = secrets.token_urlsafe(32)
            new_token = True
            request.state.csrf_token = csrf_token

        if new_token:
            # HttpOnly=False so JS/HTMX can read it to set the header
            # Secure=True for HTTPS (X-Forwarded-Proto only from trusted proxies)
            is_secure = request_is_https(request)
            response.set_cookie(
                "csrf_token", csrf_token, max_age=CSRF_COOKIE_MAX_AGE, httponly=False, samesite="lax", secure=is_secure
            )

        return response
