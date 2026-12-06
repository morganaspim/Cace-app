"""Fail-closed qualification of one pinned local Production Merlin text profile.

This module makes no inference requests or mutations, creates no worker threads,
and performs no networking. The bridge supplies its already-fetched Studio status
and settings. File fingerprints cache only an already-verified full SHA-256; a
PID/start-time or file-identity change forces new hashing. Runtime MIT provenance
must be explicitly approved by the deployment owner before qualification succeeds.

This is an operational profile check, not reproducible-build or Titan attestation.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from decimal import Decimal
from urllib.parse import urlsplit


SCHEMA = "merlin-local-model-qualification/1"
PROFILE_ID = "qwen25-coder-15b-q4-oci-v1"
MODEL_ALIAS = "merlin-qwen-coder-1.5b-q4"
MODEL_BASENAME = "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf"
MODEL_SHA256 = "cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046"
MODEL_BYTES = 1117320768
RUNTIME_SHA256 = "af4c10f1f4a1e7f0878dc9b3896bb742f65170861276ef04ddecdf2a9be3cd82"
RUNTIME_BYTES = 14614984
MODEL_SERVICE = "merlin-model-provider.service"
MAX_COLLECTION_SECONDS = 6.0
_SERVICE_FIELDS = ("LoadState", "ActiveState", "SubState", "MainPID", "MemoryMax", "CPUQuotaPerSecUSec", "TasksMax")


class QualificationFailure(Exception):
    """A fixed public reason code; never attach paths, arguments, or raw errors."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _check_deadline(deadline, clock):
    if clock() >= deadline:
        raise QualificationFailure("COLLECTION_DEADLINE_EXCEEDED")


def _int(value):
    if type(value) is int:
        return value
    if type(value) is str and re.fullmatch(r"[0-9]{1,16}", value):
        return int(value)
    raise QualificationFailure("SERVICE_FIELDS_INVALID")


def _cpu_microseconds(value):
    if type(value) is int:
        return value
    if type(value) is not str or len(value) > 32:
        raise QualificationFailure("RESOURCE_LIMIT_MISMATCH")
    match = re.fullmatch(r"([0-9]{1,12}(?:\.[0-9]{1,6})?)(us|ms|s)?", value)
    if not match:
        raise QualificationFailure("RESOURCE_LIMIT_MISMATCH")
    scale = {None: 1, "us": 1, "ms": 1000, "s": 1000000}[match[2]]
    return Decimal(match[1]) * scale


def _service_identity(fields):
    if type(fields) is not dict or any(key not in fields for key in _SERVICE_FIELDS):
        raise QualificationFailure("SERVICE_FIELDS_INVALID")
    if fields["LoadState"] != "loaded" or fields["ActiveState"] != "active" or fields["SubState"] != "running":
        raise QualificationFailure("MODEL_SERVICE_NOT_RUNNING")
    if (_int(fields["MemoryMax"]) != 3221225472 or _int(fields["TasksMax"]) != 32
            or _cpu_microseconds(fields["CPUQuotaPerSecUSec"]) != 1500000):
        raise QualificationFailure("RESOURCE_LIMIT_MISMATCH")
    pid = _int(fields["MainPID"])
    if not 1 <= pid <= 2147483647:
        raise QualificationFailure("MODEL_PID_INVALID")
    return pid


def _exact_endpoint(value):
    if type(value) is not str or len(value) > 200:
        return False
    try:
        parts = urlsplit(value)
        return (parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port == 8080
                and parts.path == "/v1/chat/completions" and not parts.username and not parts.password
                and not parts.query and not parts.fragment and parts.netloc == "127.0.0.1:8080")
    except ValueError:
        return False


def _studio_limits(status, settings):
    if type(status) is not dict or status.get("ready") is not True:
        raise QualificationFailure("STUDIO_NOT_READY")
    model = status.get("model")
    if type(model) is not dict or model.get("configured") is not True or model.get("reachable") is not True:
        raise QualificationFailure("MODEL_NOT_READY")
    if model.get("model_id") != MODEL_ALIAS or not _exact_endpoint(model.get("endpoint")):
        raise QualificationFailure("STUDIO_MODEL_IDENTITY_MISMATCH")
    if type(settings) is dict and "settings" in settings:
        settings = settings["settings"]
    if type(settings) is not dict:
        raise QualificationFailure("STUDIO_SETTINGS_INVALID")
    # Raw /api/settings contains these identities; checking both responses detects
    # an endpoint/alias edit between the two GETs.
    if settings.get("model_id") != MODEL_ALIAS or not _exact_endpoint(settings.get("model_url")):
        raise QualificationFailure("STUDIO_SETTINGS_IDENTITY_MISMATCH")
    tokens, timeout = settings.get("max_output_tokens"), settings.get("model_timeout_seconds")
    if type(tokens) is not int or not 16 <= tokens <= 384:
        raise QualificationFailure("OUTPUT_BUDGET_MISMATCH")
    if type(timeout) is not int or not 10 <= timeout <= 120:
        raise QualificationFailure("TIMEOUT_BUDGET_MISMATCH")
    return tokens, timeout


def _model_arguments(raw):
    if type(raw) is not bytes or not raw or len(raw) > 65536:
        raise QualificationFailure("MODEL_ARGUMENTS_INVALID")
    args = raw.decode("utf-8", errors="strict").split("\0")
    executable = args[0]
    if not Path(executable).is_absolute() or Path(executable).name != "llama-server":
        raise QualificationFailure("RUNTIME_ARGUMENT_IDENTITY_MISMATCH")
    names = {"--model": "model", "-m": "model", "--ctx-size": "context_size", "-c": "context_size",
             "--threads": "threads", "-t": "threads", "--parallel": "parallel",
             "--host": "host", "--port": "port", "--alias": "alias", "-a": "alias"}
    values = {}
    index = 1
    while index < len(args):
        flag, equal, value = args[index].partition("=")
        if flag in {"--rpc", "--model-url", "-mu", "--hf-repo", "-hf"}:
            raise QualificationFailure("REMOTE_MODEL_ARGUMENT_NOT_ALLOWED")
        if flag in names:
            if not equal:
                index += 1
                if index >= len(args):
                    raise QualificationFailure("MODEL_ARGUMENTS_INVALID")
                value = args[index]
            key = names[flag]
            if key in values or not value:
                raise QualificationFailure("MODEL_ARGUMENTS_INVALID")
            values[key] = value
        index += 1
    if any(values.get(key) != value for key, value in (("context_size", "4096"), ("threads", "2"), ("parallel", "1"))):
        raise QualificationFailure("MODEL_RUNTIME_LIMIT_MISMATCH")
    for key, expected in (("host", "127.0.0.1"), ("port", "8080"), ("alias", MODEL_ALIAS)):
        if key in values and values[key] != expected:
            raise QualificationFailure("MODEL_LISTENER_ARGUMENT_MISMATCH")
    model = values.get("model")
    if type(model) is not str or not Path(model).is_absolute() or Path(model).name != MODEL_BASENAME:
        raise QualificationFailure("MODEL_PATH_IDENTITY_MISMATCH")
    return executable, model


class SystemProbe:
    """Read only the fixed unit and the unit's observed current MainPID."""
    def service(self, timeout):
        completed = subprocess.run(
            ["/usr/bin/systemctl", "show", MODEL_SERVICE, "--no-pager", "--property=" + ",".join(_SERVICE_FIELDS)],
            stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=timeout,
        )
        if completed.returncode or len(completed.stdout) > 8192:
            raise QualificationFailure("SERVICE_UNAVAILABLE")
        result = {}
        for line in completed.stdout.decode("utf-8", errors="strict").splitlines():
            key, separator, value = line.partition("=")
            if separator and key in _SERVICE_FIELDS:
                if key in result:
                    raise QualificationFailure("SERVICE_FIELDS_INVALID")
                result[key] = value
        return result

    @staticmethod
    def _read(path, maximum):
        with open(path, "rb") as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise QualificationFailure("PROCESS_METADATA_OVERSIZED")
        return raw

    def identity(self, pid):
        raw = self._read(Path("/proc") / str(pid) / "stat", 8192)
        try:
            start = int(raw.rsplit(b")", 1)[1].split()[19])
        except (IndexError, ValueError):
            raise QualificationFailure("PROCESS_IDENTITY_UNAVAILABLE") from None
        if start < 0:
            raise QualificationFailure("PROCESS_IDENTITY_UNAVAILABLE")
        return pid, start

    def command_line(self, pid):
        return self._read(Path("/proc") / str(pid) / "cmdline", 65536)

    def executable_path(self, pid, argv0):
        try:
            link = os.readlink(Path("/proc") / str(pid) / "exe")
        except PermissionError:
            # Cross-UID proc restrictions can deny exe while cmdline and the
            # root-owned, read-only deployed binary remain accessible.
            link = argv0
        if link.endswith(" (deleted)") or not Path(link).is_absolute() or Path(link).name != "llama-server":
            raise QualificationFailure("RUNTIME_PATH_IDENTITY_MISMATCH")
        return Path(link).resolve(strict=True)

    def model_path(self, value):
        return Path(value).resolve(strict=True)


class _PinnedHasher:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._cache = {}
        self._hashes_performed = 0

    def clear(self):
        self._cache.clear()

    @staticmethod
    def _fingerprint(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def verify(self, role, path, expected_sha256, expected_size, process_identity, deadline):
        _check_deadline(deadline, self._clock)
        # O_NONBLOCK prevents accidental FIFO/device open waits; fstat then
        # rejects everything except a regular file of the pinned exact size.
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != expected_size:
                raise QualificationFailure(role.upper() + "_FILE_IDENTITY_MISMATCH")
            fingerprint = self._fingerprint(before)
            key = (process_identity, fingerprint, expected_sha256)
            if self._cache.get(role) == key:
                _check_deadline(deadline, self._clock)
                if self._fingerprint(os.fstat(stream.fileno())) != fingerprint:
                    raise QualificationFailure(role.upper() + "_FILE_CHANGED")
                return
            h = hashlib.sha256()
            count = 0
            while True:
                _check_deadline(deadline, self._clock)
                block = stream.read(min(1024 * 1024, expected_size - count + 1))
                if not block:
                    break
                count += len(block)
                if count > expected_size:
                    raise QualificationFailure(role.upper() + "_FILE_CHANGED")
                h.update(block)
            _check_deadline(deadline, self._clock)
            if count != expected_size or self._fingerprint(os.fstat(stream.fileno())) != fingerprint:
                raise QualificationFailure(role.upper() + "_FILE_CHANGED")
            self._hashes_performed += 1
            if h.hexdigest() != expected_sha256:
                raise QualificationFailure(role.upper() + "_DIGEST_MISMATCH")
            self._cache[role] = key


class ModelQualifier:
    def __init__(self, *, runtime_license_verified=False, _probe=None, _hasher=None,
                 _clock=time.monotonic, _epoch=time.time):
        # An exact True must be supplied by the reviewed deployment integration,
        # never derived from model output, caller prompts, or public status JSON.
        self._runtime_license_verified = runtime_license_verified is True
        self._probe = _probe if _probe is not None else SystemProbe()
        self._clock, self._epoch = _clock, _epoch
        self._hasher = _hasher if _hasher is not None else _PinnedHasher(_clock)
        self._process_identity = None
        self._lock = threading.Lock()

    def _receipt(self):
        # Hash/license fields describe the pinned profile, even on a false receipt.
        # Only qualified=True means all checks completed against that profile.
        return {"schema": SCHEMA, "qualified": False, "reason_code": "NOT_CHECKED", "profile_id": PROFILE_ID,
                "model_sha256": MODEL_SHA256, "runtime_sha256": RUNTIME_SHA256,
                "model_license": "Apache-2.0", "runtime_license": "MIT",
                "endpoint_host": "127.0.0.1", "endpoint_port": 8080, "external_api_budget_usd": 0,
                "context_size": 4096, "parallel": 1, "threads": 2, "memory_max_bytes": 3221225472,
                "cpu_quota_percent": 150, "max_output_tokens": None, "timeout_seconds": None,
                "checked_at": int(self._epoch() * 1000)}

    def qualify(self, studio_status, studio_settings, budget_seconds=3.0):
        """Return only the strict fixed receipt; no raw failures escape this API.

        Collection is synchronous and checks its deadline between <=1 MiB reads.
        The known local regular-file I/O path is used; no remote filesystem or
        general-purpose execution path is introduced. At most one check runs.
        """
        receipt = self._receipt()
        if type(budget_seconds) not in (int, float) or not 0 < budget_seconds <= MAX_COLLECTION_SECONDS:
            receipt["reason_code"] = "COLLECTION_BUDGET_INVALID"
            return receipt
        if not self._lock.acquire(blocking=False):
            receipt["reason_code"] = "QUALIFICATION_BUSY"
            return receipt
        deadline = self._clock() + budget_seconds
        try:
            if not self._runtime_license_verified:
                raise QualificationFailure("RUNTIME_LICENSE_APPROVAL_PENDING")
            tokens, timeout = _studio_limits(studio_status, studio_settings)
            receipt["max_output_tokens"], receipt["timeout_seconds"] = tokens, timeout
            _check_deadline(deadline, self._clock)
            fields = self._probe.service(min(1.5, deadline - self._clock()))
            _check_deadline(deadline, self._clock)
            pid = _service_identity(fields)
            process_identity = self._probe.identity(pid)
            if process_identity != self._process_identity:
                self._hasher.clear()
                self._process_identity = process_identity
            raw = self._probe.command_line(pid)
            argv0, model_argument = _model_arguments(raw)
            runtime_path = self._probe.executable_path(pid, argv0)
            model_path = self._probe.model_path(model_argument)
            _check_deadline(deadline, self._clock)
            self._hasher.verify("runtime", runtime_path, RUNTIME_SHA256, RUNTIME_BYTES, process_identity, deadline)
            self._hasher.verify("model", model_path, MODEL_SHA256, MODEL_BYTES, process_identity, deadline)
            if self._probe.identity(pid) != process_identity:
                raise QualificationFailure("PROCESS_IDENTITY_CHANGED")
            if self._probe.command_line(pid) != raw:
                raise QualificationFailure("MODEL_ARGUMENTS_CHANGED")
            _check_deadline(deadline, self._clock)
            final_fields = self._probe.service(min(1.5, deadline - self._clock()))
            if _service_identity(final_fields) != pid:
                raise QualificationFailure("SERVICE_PID_CHANGED")
            _check_deadline(deadline, self._clock)
            receipt["qualified"] = True
            receipt["reason_code"] = "QUALIFIED"
        except QualificationFailure as exc:
            receipt["reason_code"] = exc.code
            self._hasher.clear()
        except PermissionError:
            receipt["reason_code"] = "ACCESS_DENIED"
            self._hasher.clear()
        except subprocess.TimeoutExpired:
            receipt["reason_code"] = "SERVICE_QUERY_TIMEOUT"
            self._hasher.clear()
        except (OSError, ValueError, TypeError, KeyError, UnicodeError):
            receipt["reason_code"] = "QUALIFICATION_EVIDENCE_UNAVAILABLE"
            self._hasher.clear()
        except Exception:
            receipt["reason_code"] = "QUALIFICATION_INTERNAL_FAILURE"
            self._hasher.clear()
        finally:
            receipt["checked_at"] = int(self._epoch() * 1000)
            self._lock.release()
        return receipt
