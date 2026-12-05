"""Offline regressions for both fixed read-only OCI health probe entry points."""
from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import textwrap
import types
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
HELPER = "ops/oci_mcp/health_probe.py"
GATEWAY = ".github/workflows/merlin-oci-job-gateway.yml"
TOOLS = (
    "get_control_capabilities",
    "get_cace_runtime_status",
    "get_github_runner_status",
)
FAILURES = (
    (1, 400, "initialize"),
    (2, 403, "notifications/initialized"),
    (3, 500, "tools/list"),
    (4, 401, "tools/call:get_control_capabilities"),
)


def source_text(path):
    return (ROOT / path).read_text(encoding="utf-8")


class Response:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode() if payload is not None else b""
        self.headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, maximum):
        return self.body[:maximum]


def load_probe(path, fake_urlopen):
    source = source_text(path)
    if path == HELPER:
        namespace = {}
        exec(compile(source, path, "exec"), namespace)
        namespace["urlopen"] = fake_urlopen
        return namespace["probe_local_mcp"]

    # Exercise the actual inline function without executing gateway top-level IO.
    code = textwrap.dedent(
        source.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    )
    functions = [
        node for node in ast.parse(code).body
        if isinstance(node, ast.FunctionDef) and node.name == "probe_local_mcp"
    ]
    if len(functions) != 1:
        raise AssertionError("expected exactly one inline gateway health probe")
    namespace = {
        "json": json,
        "urllib": types.SimpleNamespace(
            error=urllib.error,
            request=types.SimpleNamespace(
                Request=urllib.request.Request, urlopen=fake_urlopen
            ),
        ),
    }
    exec(
        compile(ast.Module(body=functions, type_ignores=[]), path, "exec"),
        namespace,
    )
    return namespace["probe_local_mcp"]


def exercise(path, fail_at=None, status=403, transport_error=False):
    calls = []

    def fake_urlopen(request, timeout):
        payload = json.loads(request.data)
        method = payload["method"]
        calls.append((method, (payload.get("params") or {}).get("name")))
        if len(calls) == fail_at:
            # Synthetic markers detect accidental disclosure of response details.
            if transport_error:
                raise urllib.error.URLError("PRIVATE_CANARY")
            raise urllib.error.HTTPError(
                "https://PRIVATE_CANARY.invalid/?token=PRIVATE_CANARY",
                status,
                "PRIVATE_CANARY",
                {"Authorization": "PRIVATE_CANARY"},
                io.BytesIO(b"PRIVATE_CANARY"),
            )
        if method == "initialize":
            return Response({
                "jsonrpc": "2.0", "id": 1,
                "result": {"protocolVersion": "2025-03-26",
                           "serverInfo": {"name": "synthetic"}},
            })
        if method == "notifications/initialized":
            return Response(None)
        if method == "tools/list":
            return Response({
                "jsonrpc": "2.0", "id": 2,
                "result": {"tools": [{"name": name} for name in TOOLS]},
            })
        return Response({
            "jsonrpc": "2.0", "id": payload["id"],
            "result": {"isError": False, "structuredContent": {"synthetic": True}},
        })

    probe = load_probe(path, fake_urlopen)
    try:
        return probe(), calls
    except RuntimeError as error:
        return str(error), calls


class HealthDiagnosticsTests(unittest.TestCase):
    def test_helper_and_gateway_agree(self):
        for fail_at, status, _ in FAILURES:
            with self.subTest(fail_at=fail_at):
                self.assertEqual(
                    exercise(HELPER, fail_at, status),
                    exercise(GATEWAY, fail_at, status),
                )
        self.assertEqual(exercise(HELPER)[1], exercise(GATEWAY)[1])


def http_case(path, fail_at, status, stage):
    def test(self):
        result, calls = exercise(path, fail_at, status)
        self.assertEqual(
            result, f"MCP HTTP request failed at {stage}: HTTP {status}"
        )
        self.assertNotIn("PRIVATE_CANARY", result)
        self.assertEqual(len(calls), fail_at)
    return test


def transport_case(path):
    def test(self):
        result, calls = exercise(path, 1, transport_error=True)
        self.assertEqual(result, "MCP HTTP request failed at initialize: URLError")
        self.assertNotIn("PRIVATE_CANARY", result)
        self.assertEqual(len(calls), 1)
    return test


def success_case(path):
    def test(self):
        result, calls = exercise(path)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(calls, [
            ("initialize", None),
            ("notifications/initialized", None),
            ("tools/list", None),
            *[("tools/call", name) for name in TOOLS],
        ])
    return test


for label, path in (("helper", HELPER), ("gateway", GATEWAY)):
    for fail_at, status, stage in FAILURES:
        setattr(HealthDiagnosticsTests, f"test_{label}_http_{status}",
                http_case(path, fail_at, status, stage))
    setattr(HealthDiagnosticsTests, f"test_{label}_transport", transport_case(path))
    setattr(HealthDiagnosticsTests, f"test_{label}_success", success_case(path))


if __name__ == "__main__":
    unittest.main()
