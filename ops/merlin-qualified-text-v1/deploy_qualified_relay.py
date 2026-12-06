#!/usr/bin/env python3
"""Install only the qualified relay revision; retain existing Studio/model processes.

Executed once by the existing cace-oci-a1 workflow. No credentials are read or
printed here. The existing relay reads its existing pairing file after restart.
All failures are emitted as fixed codes, and activation failures restore the old
relay unit before returning failure.
"""
from __future__ import annotations
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

RELAY = "merlin-production-relay.service"
STUDIO = "merlin-production-studio.service"
MODEL = "merlin-model-provider.service"
EXPECTED_BASE_SHA = "3a0e13670ed0a39d2558c29ebd27a9ea1ff562e6db9719b5bb2854fecc125b37"
PYTHON = "/opt/cace-web/python/cpython-3.13.15-linux-aarch64-gnu/bin/python3.13"
PAIRING = "/var/lib/merlin-production-studio/pairing/bridge.json"
INSTALL_ROOT = Path("/opt/merlin-production-studio/relay-qualifications")
DROPIN_DIR = Path("/etc/systemd/system/merlin-production-relay.service.d")
DROPIN = DROPIN_DIR / "qualified-text-v1.conf"
LOCK_FILE = Path("/run/lock/merlin-relay-qualified-text-v1.lock")
FILES = ("merlin_bridge.py", "model_qualification.py", "qualify_probe.py", "QUALIFIED_PROFILE.json")

class Failure(Exception):
    pass

def require(value, code):
    if not value:
        raise Failure(code)

def command(args, timeout=10):
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, check=False, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("COMMAND_UNAVAILABLE_OR_TIMED_OUT") from None
    require(done.returncode == 0, "COMMAND_FAILED")
    require(len(done.stdout) <= 65536, "COMMAND_OUTPUT_TOO_LARGE")
    return done.stdout

def property_of(unit, name):
    return command(["/usr/bin/systemctl", "show", unit, "-p", name, "--value"]).decode().strip()

def running_pid(unit):
    require(property_of(unit, "ActiveState") == "active", "SERVICE_NOT_ACTIVE")
    value = property_of(unit, "MainPID")
    require(value.isdecimal() and int(value) > 1, "SERVICE_PID_INVALID")
    return int(value)

def small_file(path, limit=262144):
    # Validate the same opened inode we read, instead of stat/open races.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Failure("FILE_UNAVAILABLE_OR_SYMLINK") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "FILE_TYPE_OR_SIZE_INVALID")
        data = stream.read(limit + 1)
    require(len(data) <= limit, "FILE_TOO_LARGE")
    return data

def root_directory(path, *, create=False):
    """Never install executable root-managed code below writable/symlink parents."""
    require(path.is_absolute() and ".." not in path.parts, "INSTALL_DIRECTORY_INVALID")
    if path.parent != path:
        root_directory(path.parent)
    if not path.exists():
        require(create, "INSTALL_PARENT_MISSING")
        path.mkdir(mode=0o755)
        # mkdir observes the runner's umask; the probe user must traverse it.
        path.chmod(0o755)
    require(not path.is_symlink(), "INSTALL_DIRECTORY_SYMLINK")
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "INSTALL_DIRECTORY_NOT_ROOT_CONTROLLED")
    require(info.st_mode & 0o005 == 0o005, "INSTALL_DIRECTORY_NOT_TRAVERSABLE")

@contextmanager
def deployment_lock():
    """Serialize this installer's activation and rollback, not the whole project."""
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise Failure("DEPLOYMENT_LOCK_UNAVAILABLE") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022, "DEPLOYMENT_LOCK_INVALID")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("ANOTHER_RELAY_DEPLOYMENT_IS_ACTIVE") from None
        yield

def bridge_from_pid(pid):
    with (Path("/proc") / str(pid) / "cmdline").open("rb") as stream:
        raw = stream.read(32769)
    require(len(raw) <= 32768, "RELAY_ARGUMENTS_TOO_LARGE")
    args = raw.rstrip(b"\0").decode("utf-8").split("\0")
    require(args and args[0] == PYTHON, "RELAY_PYTHON_CHANGED")
    normalized = args[1:]
    if normalized and normalized[0] == "-B":
        normalized = normalized[1:]
    require(len(normalized) == 6 and normalized[1:] == ["--config", PAIRING, "--studio-port", "18771", "run"],
            "RELAY_COMMAND_CHANGED")
    return Path(normalized[0])

def verify_relay_started(expected_bridge, *, previous_pid=None):
    """Check the actual process command; another drop-in may override ExecStart."""
    deadline = time.monotonic() + 12
    stable_pid = None
    while True:
        if property_of(RELAY, "ActiveState") == "active":
            pid = running_pid(RELAY)
            require(previous_pid is None or pid != previous_pid, "RELAY_PID_NOT_REPLACED")
            require(bridge_from_pid(pid) == expected_bridge, "RELAY_RUNNING_WRONG_REVISION")
            if stable_pid == pid:
                return pid
            stable_pid = pid
        else:
            stable_pid = None
        require(time.monotonic() < deadline, "RELAY_DID_NOT_RESTART")
        time.sleep(0.5)

def probe(candidate):
    raw = command(["/usr/bin/sudo", "-n", "-u", "merlin-studio", PYTHON, "-B",
                   str(candidate / "qualify_probe.py")], timeout=18)
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise Failure("QUALIFICATION_PROBE_INVALID") from None
    # The probe deliberately contains no user conversations or credential fields.
    require(type(data) is dict and data.get("schema") == "merlin-qualified-relay-probe/1",
            "QUALIFICATION_PROBE_SCHEMA_INVALID")
    print(json.dumps(data, sort_keys=True), flush=True)
    require(data.get("qualified") is True, "UNPRIVILEGED_QUALIFICATION_FAILED")
    return data

def deploy_revision(source, revision):
    require(property_of(RELAY, "User") == "merlin-studio", "RELAY_USER_CHANGED")
    require(property_of(RELAY, "NoNewPrivileges") == "yes", "RELAY_PRIVILEGES_CHANGED")
    require(property_of(RELAY, "ProtectSystem") == "strict", "RELAY_SANDBOX_CHANGED")
    relay_pid, studio_pid, model_pid = (running_pid(unit) for unit in (RELAY, STUDIO, MODEL))
    original_bridge = bridge_from_pid(relay_pid)
    require(str(original_bridge).startswith("/opt/merlin-production-studio/releases/") and original_bridge.name == "merlin_bridge.py",
            "RELAY_SOURCE_LOCATION_CHANGED")
    require(hashlib.sha256(small_file(original_bridge)).hexdigest() == EXPECTED_BASE_SHA,
            "RELAY_SOURCE_HASH_CHANGED")
    require(not DROPIN.exists() and not DROPIN.is_symlink(), "QUALIFICATION_DROPIN_ALREADY_EXISTS")
    payloads = {name: small_file(source / name) for name in FILES}
    profile = json.loads(payloads["QUALIFIED_PROFILE.json"])
    require(type(profile) is dict and profile.get("schema") == "merlin-qualified-text-deployment-profile/1", "PROFILE_INVALID")
    require(profile.get("profile_id") == "qwen25-coder-15b-q4-oci-v1"
            and isinstance(profile.get("runtime_source_revision"), str)
            and re.fullmatch(r"[0-9a-f]{40}", profile["runtime_source_revision"]), "PROFILE_IDENTITY_INVALID")
    expected = profile.get("files_sha256", {})
    require(type(expected) is dict and set(expected) == set(FILES) - {"QUALIFIED_PROFILE.json"}, "PROFILE_FILES_INVALID")
    for name, digest in expected.items():
        require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                and hashlib.sha256(payloads[name]).hexdigest() == digest, "SOURCE_HASH_MISMATCH")
    root_directory(INSTALL_ROOT, create=True)
    candidate = INSTALL_ROOT / revision
    require(not candidate.exists() and not candidate.is_symlink(), "CANDIDATE_ALREADY_EXISTS")
    root_directory(candidate, create=True)
    for name, data in payloads.items():
        target = candidate / name
        with target.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    # Read-only preflight uses precisely the existing relay's unprivileged user.
    # A failure here leaves all service definitions and running processes intact.
    probe(candidate)
    require(running_pid(RELAY) == relay_pid and running_pid(STUDIO) == studio_pid and running_pid(MODEL) == model_pid,
            "SERVICE_CHANGED_DURING_PREFLIGHT")
    changed = False
    dropin_identity = None
    try:
        root_directory(DROPIN_DIR, create=True)
        content = ("[Service]\nWorkingDirectory=" + str(candidate) + "\nExecStart=\nExecStart=" + PYTHON + " -B "
                   + str(candidate / "merlin_bridge.py") + " --config " + PAIRING + " --studio-port 18771 run\n")
        # Exclusive creation prevents silently replacing another repair.
        with DROPIN.open("x") as stream:
            changed = True
            info = os.fstat(stream.fileno())
            dropin_identity = (info.st_dev, info.st_ino)
            os.fchmod(stream.fileno(), 0o644)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        command(["/usr/bin/systemctl", "daemon-reload"])
        command(["/usr/bin/systemctl", "restart", RELAY], timeout=20)
        verify_relay_started(candidate / "merlin_bridge.py", previous_pid=relay_pid)
        require(running_pid(STUDIO) == studio_pid and running_pid(MODEL) == model_pid,
                "STUDIO_OR_MODEL_PROCESS_CHANGED")
        probe(candidate)
        print(json.dumps({"schema":"merlin-qualified-relay-deployment/1", "status":"activated",
                          "revision":revision,"relay_restarted":True,"studio_process_unchanged":True,
                          "model_process_unchanged":True,"pairing_credential_changed":False,
                          "runtime_source_revision":profile["runtime_source_revision"],
                          "profile_id":profile["profile_id"]}, sort_keys=True), flush=True)
    except BaseException:
        if changed:
            try:
                info = DROPIN.lstat()
                require(stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == dropin_identity,
                        "ROLLBACK_DROPIN_CHANGED_BY_ANOTHER_WRITER")
                DROPIN.unlink()
                command(["/usr/bin/systemctl", "daemon-reload"])
                command(["/usr/bin/systemctl", "restart", RELAY], timeout=20)
                verify_relay_started(original_bridge)
                require(hashlib.sha256(small_file(original_bridge)).hexdigest() == EXPECTED_BASE_SHA,
                        "ROLLBACK_SOURCE_CHANGED")
                require(running_pid(STUDIO) == studio_pid and running_pid(MODEL) == model_pid,
                        "ROLLBACK_STUDIO_OR_MODEL_PROCESS_CHANGED")
                print(json.dumps({"schema":"merlin-qualified-relay-rollback/1","restored_previous_relay":True}), flush=True)
            except Exception:
                print(json.dumps({"schema":"merlin-qualified-relay-rollback/1","restored_previous_relay":False}), flush=True)
        raise

def deploy():
    require(os.geteuid() == 0, "DEPLOYMENT_REQUIRES_EXISTING_ADMIN_RUNNER")
    require(len(sys.argv) == 3, "INVALID_ARGUMENTS")
    source = Path(sys.argv[1])
    revision = sys.argv[2]
    require(source.is_absolute() and re.fullmatch(r"[0-9a-f]{40}", revision), "INVALID_SOURCE_REVISION")
    require(os.uname().machine == "aarch64", "WRONG_ARCHITECTURE")
    with deployment_lock():
        deploy_revision(source, revision)

if __name__ == "__main__":
    def interrupted(_signum, _frame):
        raise Failure("DEPLOYMENT_INTERRUPTED")
    signal.signal(signal.SIGTERM, interrupted)
    try:
        deploy()
    except KeyboardInterrupt:
        print(json.dumps({"schema":"merlin-qualified-relay-deployment/1","status":"failed","code":"DEPLOYMENT_INTERRUPTED"}), flush=True)
        sys.exit(1)
    except Failure as exc:
        print(json.dumps({"schema":"merlin-qualified-relay-deployment/1","status":"failed","code":str(exc)}), flush=True)
        sys.exit(1)
    except Exception:
        print(json.dumps({"schema":"merlin-qualified-relay-deployment/1","status":"failed","code":"UNEXPECTED_LOCAL_ERROR"}), flush=True)
        sys.exit(1)
