"""Synthetic guard tests. No production service, model or network is invoked."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import model_qualification as q


def status():
    return {"ready": True, "model": {"configured": True, "reachable": True,
            "model_id": q.MODEL_ALIAS, "endpoint": "http://127.0.0.1:8080/v1/chat/completions"}}


def settings():
    return {"settings": {"model_id": q.MODEL_ALIAS, "model_url": "http://127.0.0.1:8080/v1/chat/completions",
                         "max_output_tokens": 384, "model_timeout_seconds": 120}}


class FixtureProbe:
    def __init__(self):
        self.fields = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running",
                       "MainPID": "1669", "MemoryMax": "3221225472", "TasksMax": "32", "CPUQuotaPerSecUSec": "1.500000s"}
        self.argv = ["/fixture/llama-server", "-m", "/fixture/" + q.MODEL_BASENAME,
                     "-c", "4096", "-t", "2", "--parallel", "1",
                     "--host", "127.0.0.1", "--port", "8080", "--alias", q.MODEL_ALIAS]
        self.identity_calls = self.service_calls = self.command_calls = 0
        self.change_identity = self.change_pid = self.change_arguments = False

    def service(self, timeout):
        self.service_calls += 1
        fields = dict(self.fields)
        if self.change_pid and self.service_calls > 1:
            fields["MainPID"] = "1770"
        return fields

    def identity(self, pid):
        self.identity_calls += 1
        return (pid, 200 if self.change_identity and self.identity_calls > 1 else 100)

    def command_line(self, pid):
        self.command_calls += 1
        args = self.argv + (["--threads=8"] if self.change_arguments and self.command_calls > 1 else [])
        return ("\0".join(args) + "\0").encode()

    def executable_path(self, pid, argv0):
        return Path(argv0)

    def model_path(self, value):
        return Path(value)


class FixtureHasher:
    def __init__(self):
        self.calls = []
        self.fail_role = None
        self.clears = 0

    def clear(self):
        self.clears += 1

    def verify(self, role, path, expected_sha256, expected_size, process_identity, deadline):
        self.calls.append(role)
        if role == self.fail_role:
            raise q.QualificationFailure(role.upper() + "_DIGEST_MISMATCH")


class QualificationTests(unittest.TestCase):
    def make(self, **kwargs):
        probe = FixtureProbe()
        hasher = FixtureHasher()
        guard = q.ModelQualifier(runtime_license_verified=True, _probe=probe, _hasher=hasher, **kwargs)
        return guard, probe, hasher

    def test_profile_fixture_qualifies_with_strict_receipt(self):
        guard, probe, hasher = self.make(_epoch=lambda: 123.5)
        result = guard.qualify(status(), settings(), 3)
        self.assertTrue(result["qualified"])
        self.assertEqual(result["checked_at"], 123500)
        self.assertEqual(result["model_sha256"], q.MODEL_SHA256)
        self.assertEqual(result["runtime_sha256"], q.RUNTIME_SHA256)
        self.assertEqual(result["reason_code"], "QUALIFIED")
        self.assertEqual(hasher.calls, ["runtime", "model"])
        self.assertEqual(probe.service_calls, 2)
        self.assertEqual(set(result), {"schema", "qualified", "reason_code", "profile_id", "model_sha256", "runtime_sha256",
                        "model_license", "runtime_license", "endpoint_host", "endpoint_port", "external_api_budget_usd",
                        "context_size", "parallel", "threads", "memory_max_bytes", "cpu_quota_percent",
                        "max_output_tokens", "timeout_seconds", "checked_at"})

    def test_pending_runtime_license_never_calls_host(self):
        probe = FixtureProbe()
        guard = q.ModelQualifier(_probe=probe, _hasher=FixtureHasher())
        result = guard.qualify(status(), settings())
        self.assertEqual(result["reason_code"], "RUNTIME_LICENSE_APPROVAL_PENDING")
        self.assertFalse(result["qualified"])
        self.assertEqual(probe.service_calls, 0)

    def test_nonloopback_credentialed_or_wrong_alias_rejected(self):
        for endpoint in ("http://remote.example:8080/v1/chat/completions", "http://localhost:8080/v1/chat/completions",
                         "http://user:secret@127.0.0.1:8080/v1/chat/completions", "http://127.0.0.1:8080/v1/chat/completions?token=secret"):
            guard, probe, _ = self.make()
            value = status(); value["model"]["endpoint"] = endpoint
            self.assertFalse(guard.qualify(value, settings())["qualified"])
            self.assertEqual(probe.service_calls, 0)
        guard, _, _ = self.make(); value = status(); value["model"]["model_id"] = "another"
        self.assertEqual(guard.qualify(value, settings())["reason_code"], "STUDIO_MODEL_IDENTITY_MISMATCH")

    def test_settings_identity_and_output_time_limits(self):
        for key, value in (("model_id", "other"), ("model_url", "http://remote.example/v1/chat/completions"),
                           ("max_output_tokens", 385), ("max_output_tokens", True), ("max_output_tokens", 0),
                           ("model_timeout_seconds", 121), ("model_timeout_seconds", 9)):
            guard, probe, _ = self.make(); data = settings(); data["settings"][key] = value
            self.assertFalse(guard.qualify(status(), data)["qualified"])
            self.assertEqual(probe.service_calls, 0)

    def test_exact_service_resource_caps(self):
        for key, value in (("MemoryMax", "infinity"), ("MemoryMax", "6442450944"), ("TasksMax", "33"),
                           ("CPUQuotaPerSecUSec", "2s"), ("ActiveState", "inactive")):
            guard, probe, _ = self.make(); probe.fields[key] = value
            self.assertFalse(guard.qualify(status(), settings())["qualified"])
        self.assertEqual(q._cpu_microseconds("1500ms"), 1500000)

    def test_process_pid_start_and_argument_changes_fail_closed(self):
        for attribute, reason in (("change_identity", "PROCESS_IDENTITY_CHANGED"), ("change_pid", "SERVICE_PID_CHANGED"),
                                  ("change_arguments", "MODEL_ARGUMENTS_CHANGED")):
            guard, probe, _ = self.make(); setattr(probe, attribute, True)
            result = guard.qualify(status(), settings())
            self.assertFalse(result["qualified"])
            self.assertEqual(result["reason_code"], reason)

    def test_wrong_runtime_flags_and_duplicate_model_arguments(self):
        for added in (["--threads=4"], ["--parallel=2"], ["--model=/fixture/another.gguf"], ["--rpc=remote"]):
            guard, probe, _ = self.make(); probe.argv.extend(added)
            self.assertFalse(guard.qualify(status(), settings())["qualified"])
        guard, probe, _ = self.make(); probe.argv[6] = "8"
        self.assertFalse(guard.qualify(status(), settings())["qualified"])

    def test_permission_error_is_only_fixed_reason_no_private_message(self):
        guard, probe, hasher = self.make()
        probe.command_line = lambda _pid: (_ for _ in ()).throw(PermissionError("/private/key token=never-emit"))
        result = guard.qualify(status(), settings())
        self.assertEqual(result["reason_code"], "ACCESS_DENIED")
        self.assertFalse(result["qualified"])
        self.assertNotIn("never-emit", json.dumps(result))
        self.assertGreater(hasher.clears, 0)

    def test_wrong_binary_or_model_hash_rejected(self):
        for role in ("runtime", "model"):
            guard, _, hasher = self.make(); hasher.fail_role = role
            self.assertEqual(guard.qualify(status(), settings())["reason_code"], role.upper() + "_DIGEST_MISMATCH")

    def test_deadline_and_nonoverlap(self):
        class Clock:
            now = 0.0
            def __call__(self): return self.now
        clock = Clock(); guard, probe, _ = self.make(_clock=clock)
        original = probe.service
        def slow(timeout):
            value = original(timeout); clock.now = 10; return value
        probe.service = slow
        self.assertEqual(guard.qualify(status(), settings(), 3)["reason_code"], "COLLECTION_DEADLINE_EXCEEDED")
        guard._lock.acquire()
        try:
            self.assertEqual(guard.qualify(status(), settings())["reason_code"], "QUALIFICATION_BUSY")
        finally:
            guard._lock.release()
        for budget in (0, 7, True, float("inf"), float("nan")):
            self.assertEqual(guard.qualify(status(), settings(), budget)["reason_code"], "COLLECTION_BUDGET_INVALID")


class FingerprintCacheTests(unittest.TestCase):
    def test_first_full_hash_cache_hit_changed_fingerprint_and_pid(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture.gguf"; path.write_bytes(b"fixture")
            expected = hashlib.sha256(b"fixture").hexdigest()
            hasher = q._PinnedHasher(); deadline = time.monotonic() + 5
            hasher.verify("model", path, expected, 7, (1669, 100), deadline)
            hasher.verify("model", path, expected, 7, (1669, 100), deadline)
            self.assertEqual(hasher._hashes_performed, 1)
            os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1000000))
            hasher.verify("model", path, expected, 7, (1669, 100), deadline)
            self.assertEqual(hasher._hashes_performed, 2)
            hasher.verify("model", path, expected, 7, (1669, 101), deadline)
            self.assertEqual(hasher._hashes_performed, 3)
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(q.QualificationFailure, "MODEL_DIGEST_MISMATCH"):
                hasher.verify("model", path, expected, 7, (1669, 101), deadline)

    def test_cache_does_not_bypass_permissions_size_or_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture.gguf"; path.write_bytes(b"fixture")
            expected = hashlib.sha256(b"fixture").hexdigest(); deadline = time.monotonic() + 5
            hasher = q._PinnedHasher(); hasher.verify("model", path, expected, 7, (1, 2), deadline)
            with patch.object(q.os, "open", side_effect=PermissionError("private")):
                with self.assertRaises(PermissionError): hasher.verify("model", path, expected, 7, (1, 2), deadline)
            with self.assertRaisesRegex(q.QualificationFailure, "FILE_IDENTITY_MISMATCH"):
                hasher.verify("model", path, expected, 6, (1, 2), deadline)
            link = Path(temporary) / "link.gguf"; link.symlink_to(path)
            with self.assertRaises(OSError): hasher.verify("model", link, expected, 7, (1, 2), deadline)

    def test_process_executable_cross_uid_fallback_is_specific(self):
        probe = q.SystemProbe()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "llama-server"; path.write_bytes(b"fixture")
            with patch.object(q.os, "readlink", side_effect=PermissionError("cross UID")):
                self.assertEqual(probe.executable_path(1669, str(path)), path.resolve())
            with patch.object(q.os, "readlink", side_effect=FileNotFoundError("process exited")):
                with self.assertRaises(FileNotFoundError): probe.executable_path(1669, str(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
