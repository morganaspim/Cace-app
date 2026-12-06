#!/usr/bin/env python3
"""Refresh only Studio's volatile local-model metadata after startup.

No inference, settings write, credential file, model download, or worker is used.
The only POST is the existing empty /api/model/probe request, whose pinned Studio
implementation performs GET /v1/models. A failed refresh leaves qualification
closed; the additive systemd hook ignores its nonzero exit so research can run.
"""
from __future__ import annotations

import http.client
import json
import re
import signal
import sys
import time


HOST = "127.0.0.1"
STUDIO_PORT = 18771
MODEL_ENDPOINT = "http://127.0.0.1:8080/v1/chat/completions"
MODEL_ALIAS = "merlin-qwen-coder-1.5b-q4"
SCHEMA = "merlin-model-metadata-refresh/1"
STARTUP_WINDOW_SECONDS = 35
MAX_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 65536
ALLOWED = frozenset({("GET", "/api/status"), ("GET", "/api/settings"),
                     ("POST", "/api/model/probe")})


class RefreshFailure(Exception):
    def __init__(self, code, *, retry=False):
        self.code = code
        self.retry = retry
        super().__init__(code)


def require(condition, code, *, retry=False):
    if not condition:
        raise RefreshFailure(code, retry=retry)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def request(method, path, deadline, *, token=None):
    require((method, path) in ALLOWED, "REQUEST_NOT_ALLOWED")
    remaining = deadline - time.monotonic()
    require(remaining > 0, "STARTUP_WINDOW_EXPIRED")
    headers = {"Host": HOST + ":" + str(STUDIO_PORT), "User-Agent": "Merlin-Metadata-Refresh/1.0"}
    body = None
    if method == "POST":
        require(type(token) is str and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token),
                "STUDIO_SESSION_UNAVAILABLE", retry=True)
        headers.update({"X-Merlin-Token": token, "Content-Type": "application/json"})
        body = b"{}"
    else:
        require(token is None, "UNEXPECTED_SESSION_FIELD")
    # Direct loopback HTTPConnection does not use proxies or follow redirects.
    connection = http.client.HTTPConnection(HOST, STUDIO_PORT, timeout=min(12 if body else 3, remaining))
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        require(response.status == 200, "STUDIO_HTTP_UNAVAILABLE",
                retry=response.status in {401, 403, 408, 429, 500, 502, 503, 504})
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        require(content_type == "application/json", "STUDIO_RESPONSE_INVALID")
        data = response.read(MAX_RESPONSE_BYTES + 1)
        require(len(data) <= MAX_RESPONSE_BYTES, "STUDIO_RESPONSE_TOO_LARGE")
        value = json.loads(data, object_pairs_hook=unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite")))
        require(type(value) is dict, "STUDIO_RESPONSE_INVALID")
        return value
    except (OSError, http.client.HTTPException):
        raise RefreshFailure("STUDIO_HTTP_UNAVAILABLE", retry=True) from None
    except (ValueError, UnicodeError):
        raise RefreshFailure("STUDIO_RESPONSE_INVALID") from None
    finally:
        connection.close()


def validate_configuration(status, response):
    require(type(status) is dict and status.get("ready") is True, "STUDIO_NOT_READY", retry=True)
    model = status.get("model")
    require(type(model) is dict and model.get("configured") is True
            and model.get("endpoint") == MODEL_ENDPOINT and model.get("model_id") == MODEL_ALIAS,
            "MODEL_CONFIGURATION_MISMATCH")
    settings = response.get("settings") if type(response) is dict else None
    require(type(settings) is dict and settings.get("model_url") == MODEL_ENDPOINT
            and settings.get("model_id") == MODEL_ALIAS, "MODEL_CONFIGURATION_MISMATCH")
    tokens, timeout = settings.get("max_output_tokens"), settings.get("model_timeout_seconds")
    require(type(tokens) is int and 16 <= tokens <= 384
            and type(timeout) is int and 10 <= timeout <= 120, "MODEL_LIMITS_MISMATCH")
    return tokens, timeout


def validate_models(models):
    require(type(models) is list and len(models) == 1 and type(models[0]) is dict
            and models[0].get("id") == MODEL_ALIAS, "MODEL_METADATA_IDENTITY_MISMATCH")


def prepare(deadline):
    status = request("GET", "/api/status", deadline)
    settings = request("GET", "/api/settings", deadline)
    validate_configuration(status, settings)
    token = status.get("session_token")
    require(type(token) is str and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token),
            "STUDIO_SESSION_UNAVAILABLE", retry=True)
    return status, settings


def refresh_once(deadline, prepared=None):
    status, settings = prepared if prepared is not None else prepare(deadline)
    caps = validate_configuration(status, settings)
    # This session value remains in memory only, and is never included in output.
    result = request("POST", "/api/model/probe", deadline, token=status.get("session_token"))
    require(result.get("reachable") is True, "MODEL_METADATA_UNAVAILABLE", retry=True)
    validate_models(result.get("models"))
    after_status = request("GET", "/api/status", deadline)
    after_settings = request("GET", "/api/settings", deadline)
    require(validate_configuration(after_status, after_settings) == caps, "MODEL_LIMITS_CHANGED")
    require(after_status["model"].get("reachable") is True, "MODEL_CACHE_NOT_READY", retry=True)
    validate_models(after_settings.get("models"))
    return caps


def receipt(code, *, refreshed=False, attempts=0):
    return {"schema": SCHEMA, "code": code, "metadata_refreshed": refreshed,
            "model_reachable": refreshed, "model_alias": MODEL_ALIAS, "attempts": attempts,
            "inference_calls": 0, "settings_mutations": 0, "credential_values_emitted": False}


def refresh():
    deadline = time.monotonic() + STARTUP_WINDOW_SECONDS
    attempts = 0
    while time.monotonic() < deadline:
        try:
            prepared = prepare(deadline)
        except RefreshFailure as error:
            if not error.retry:
                return receipt(error.code, attempts=attempts)
            # A listener that has not opened yet consumes no metadata attempts.
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            continue
        attempts += 1
        try:
            refresh_once(deadline, prepared)
            return receipt("MODEL_METADATA_REFRESHED", refreshed=True, attempts=attempts)
        except RefreshFailure as error:
            if not error.retry or attempts == MAX_ATTEMPTS:
                return receipt(error.code, attempts=attempts)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    return receipt("STARTUP_WINDOW_EXPIRED", attempts=attempts)


def main():
    # A process alarm bounds the whole startup observation, including a peer
    # that drips HTTP headers/body. It is unrelated to any chat/project budget.
    def expired(_number, _frame):
        raise RefreshFailure("STARTUP_WINDOW_EXPIRED")
    def interrupted(_number, _frame):
        raise RefreshFailure("METADATA_REFRESH_INTERRUPTED")
    signal.signal(signal.SIGALRM, expired)
    signal.signal(signal.SIGTERM, interrupted)
    signal.setitimer(signal.ITIMER_REAL, STARTUP_WINDOW_SECONDS)
    try:
        result = refresh()
    except RefreshFailure as error:
        result = receipt(error.code)
    except Exception:
        result = receipt("METADATA_REFRESH_LOCAL_ERROR")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result["metadata_refreshed"] else 2


if __name__ == "__main__":
    sys.exit(main())
