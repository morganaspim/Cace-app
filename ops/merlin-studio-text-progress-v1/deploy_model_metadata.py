#!/usr/bin/env python3
"""Add the model-metadata startup hook and warm its cache without any restart.

The reviewed progress installer supplies pinned filesystem/process guards only;
its deployment routine is never called. Existing ExecStartPost hooks are retained.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from types import ModuleType


GUARD_SHA = "8d56b399b70aa64f8159df682ce72d0f62737361799bc83b52f7395f88ca8f6b"
HELPER_NAME = "refresh_model_metadata.py"
HELPER_SHA = "263daa6051bb927a03c210d67067201fb7253b2be9622e5d18c1df790ca3e790"
CURRENT_REVISION = "b26ad0a933bd57d7a2b03d6d3ff2f22677a95091"
CURRENT = Path("/opt/merlin-production-studio/progress-releases") / CURRENT_REVISION
SOURCE_SHA = {
    "server.py": "4703da6f7668419d8ab96f8a406b8d0a8b630e44da8926451b132de6c53ee15e",
    "engine.py": "7ed4cfd7af226d21303800ebbbc9e7f52f27a3f794f0fe4ad4dc02cc05956a6d",
    "model.py": "251f034559111c979f5b64f4426d06ebfa510b5f2f2dc466197169f3794cd0c8",
}
INSTALL_ROOT = Path("/opt/merlin-production-studio/model-metadata-releases")
DROPIN = Path("/etc/systemd/system/merlin-production-studio.service.d/zz-qualified-model-metadata.conf")
RESULT_SCHEMA = "merlin-model-metadata-installation/1"


class Failure(Exception):
    pass


def require(condition, code):
    if not condition:
        raise Failure(code)


def pinned_bytes(path, expected):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_size <= 65536, "PINNED_FILE_INVALID")
            data = stream.read(65537)
    except OSError:
        raise Failure("PINNED_FILE_UNAVAILABLE") from None
    require(len(data) <= 65536 and hashlib.sha256(data).hexdigest() == expected, "PINNED_FILE_HASH_CHANGED")
    return data


def pinned_module(path, expected, name):
    data = pinned_bytes(path, expected)
    module = ModuleType(name)
    module.__file__ = str(path)
    # Execute exactly the bytes verified in memory, with no second path lookup.
    exec(compile(data, str(path), "exec"), module.__dict__)
    return module


def load_guard():
    guard = pinned_module(Path(__file__).with_name("deploy_studio_progress.py"), GUARD_SHA,
                          "merlin_metadata_installation_guards")
    # These functions own only this new additive drop-in in this private module.
    guard.DROPIN = DROPIN
    guard.DROPIN_DIR = DROPIN.parent
    return guard


def current_identity(guard):
    guard.root_directory(CURRENT / "portable/merlin_studio")
    pid = guard.running_pid(guard.STUDIO)
    args = guard.process_arguments(pid)
    guard.server_arguments(args, CURRENT / guard.SERVER_REL)
    interpreter = guard.verify_python(pid, args[0])
    cwd = (guard.PROC / str(pid) / "cwd").resolve(strict=True)
    require(cwd == CURRENT, "CURRENT_STUDIO_DIRECTORY_CHANGED")
    for name, expected in SOURCE_SHA.items():
        data = guard.small_file(CURRENT / "portable/merlin_studio" / name, root_owned=True)
        require(guard.digest(data) == expected, "CURRENT_STUDIO_SOURCE_CHANGED")
    return {"pid": pid, "arguments": args, "interpreter": interpreter, "cwd": str(cwd)}


def unchanged(guard, previous, pids):
    require(current_identity(guard) == previous, "CURRENT_STUDIO_PROCESS_CHANGED")
    guard.assert_preserved(pids)


def run_refresh(guard, contract, interpreter, helper):
    try:
        result = subprocess.run(["/usr/bin/sudo", "-n", "-u", "merlin-studio", "--",
                                 interpreter, "-B", str(helper)], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=42, check=False, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("METADATA_HELPER_UNAVAILABLE") from None
    require(len(result.stdout) <= 8192 and len(result.stderr) <= 8192, "METADATA_HELPER_OUTPUT_INVALID")
    try:
        receipt = json.loads(result.stdout, object_pairs_hook=contract.unique_object)
    except (ValueError, UnicodeError):
        raise Failure("METADATA_HELPER_OUTPUT_INVALID") from None
    expected = set(contract.receipt("MODEL_METADATA_REFRESHED"))
    require(type(receipt) is dict and set(receipt) == expected and receipt.get("schema") == contract.SCHEMA,
            "METADATA_HELPER_OUTPUT_INVALID")
    require(result.returncode == 0 and receipt.get("code") == "MODEL_METADATA_REFRESHED"
            and receipt.get("metadata_refreshed") is True and receipt.get("model_reachable") is True
            and receipt.get("model_alias") == contract.MODEL_ALIAS
            and type(receipt.get("attempts")) is int and 1 <= receipt["attempts"] <= contract.MAX_ATTEMPTS
            and type(receipt.get("inference_calls")) is int and receipt["inference_calls"] == 0
            and type(receipt.get("settings_mutations")) is int and receipt["settings_mutations"] == 0
            and receipt.get("credential_values_emitted") is False, "METADATA_REFRESH_NOT_READY")


def verify_warm(guard, contract):
    status = guard.get_local_json("/api/status")
    settings = guard.get_local_json("/api/settings")
    contract.validate_configuration(status, settings)
    require(status["model"].get("reachable") is True, "MODEL_CACHE_NOT_READY")
    contract.validate_models(settings.get("models"))


def verify_loaded_hook(guard, interpreter, helper):
    require(str(DROPIN) in guard.property_of(guard.STUDIO, "DropInPaths").split(),
            "METADATA_HOOK_NOT_LOADED")
    # Other hooks can contain private arguments. Inspect this property in memory
    # only, and emit neither it nor partial commands in errors or receipts.
    raw = guard.property_of(guard.STUDIO, "ExecStartPost")
    matches = 0
    for record in re.findall(r"\{([^{}]*)\}", raw):
        fields = {}
        for item in record.split(" ; "):
            key, separator, value = item.strip().partition("=")
            if separator:
                fields[key] = value
        if (fields.get("path") == interpreter
                and fields.get("argv[]") == interpreter + " -B " + str(helper)
                and fields.get("ignore_errors") == "yes"):
            matches += 1
    require(matches == 1, "METADATA_HOOK_COMMAND_MISMATCH")


def deploy_revision(source, revision, guard):
    require(guard.property_of(guard.STUDIO, "User") == "merlin-studio", "STUDIO_USER_CHANGED")
    require(guard.property_of(guard.STUDIO, "NoNewPrivileges") == "yes", "STUDIO_PRIVILEGES_CHANGED")
    require(guard.property_of(guard.STUDIO, "ProtectSystem") == "strict", "STUDIO_SANDBOX_CHANGED")
    before = current_identity(guard)
    pids = {unit: guard.running_pid(unit) for unit in (guard.STUDIO, *guard.PRESERVED)}
    require(not DROPIN.exists() and not DROPIN.is_symlink(), "METADATA_DROPIN_ALREADY_EXISTS")
    payload = pinned_bytes(source / HELPER_NAME, HELPER_SHA)
    contract = pinned_module(source / HELPER_NAME, HELPER_SHA, "merlin_metadata_refresh_contract")
    guard.readiness()
    guard.root_directory(INSTALL_ROOT, create=True)
    candidate = INSTALL_ROOT / revision
    require(not candidate.exists() and not candidate.is_symlink(), "METADATA_RELEASE_ALREADY_EXISTS")
    guard.root_directory(candidate, create=True)
    helper = candidate / HELPER_NAME
    fd = os.open(helper, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o444)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o444)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    candidate.chmod(0o555)
    require(guard.digest(guard.small_file(helper, root_owned=True)) == HELPER_SHA, "INSTALLED_HELPER_CHANGED")
    unchanged(guard, before, pids)
    interpreter = before["arguments"][0]
    require(guard.SAFE_ARGUMENT.fullmatch(interpreter) and guard.SAFE_ARGUMENT.fullmatch(str(helper)),
            "METADATA_HOOK_ARGUMENT_UNSUPPORTED")
    # No empty ExecStartPost reset: all existing startup hooks remain in place.
    # '-' ignores refresh failure so an offline model cannot fail Studio/research.
    content = ("[Service]\nExecStartPost=-" + interpreter + " -B " + str(helper) + "\n").encode()
    changed = False
    identity = None
    try:
        with guard.defer_interrupts():
            identity = guard.create_dropin(content)
            changed = True
        guard.command(["/usr/bin/systemctl", "daemon-reload"])
        verify_loaded_hook(guard, interpreter, helper)
        unchanged(guard, before, pids)
        run_refresh(guard, contract, interpreter, helper)
        verify_warm(guard, contract)
        unchanged(guard, before, pids)
        require(guard.digest(guard.small_file(helper, root_owned=True)) == HELPER_SHA, "INSTALLED_HELPER_CHANGED")
        print(json.dumps({"schema": RESULT_SCHEMA, "status": "installed_and_warm", "revision": revision,
                          "studio_source_revision": CURRENT_REVISION, "helper_sha256": HELPER_SHA,
                          "model_alias": contract.MODEL_ALIAS, "model_reachable": True,
                          "all_service_processes_unchanged": True, "service_restarts": 0,
                          "inference_calls": 0, "settings_mutations": 0,
                          "existing_startup_hooks_preserved": True}, sort_keys=True), flush=True)
    except BaseException:
        if changed:
            with guard.defer_interrupts():
                try:
                    guard.remove_owned_dropin(identity, guard.digest(content))
                    guard.command(["/usr/bin/systemctl", "daemon-reload"])
                    unchanged(guard, before, pids)
                    guard.readiness()
                    print(json.dumps({"schema": "merlin-model-metadata-rollback/1",
                                      "restored_previous_startup_hooks": True, "service_restarts": 0},
                                     sort_keys=True), flush=True)
                except BaseException:
                    print(json.dumps({"schema": "merlin-model-metadata-rollback/1",
                                      "restored_previous_startup_hooks": False, "service_restarts": 0},
                                     sort_keys=True), flush=True)
        raise


def main():
    guard = None
    try:
        require(os.geteuid() == 0 and os.uname().machine == "aarch64", "EXISTING_ADMIN_RUNNER_REQUIRED")
        require(len(sys.argv) == 3, "INVALID_ARGUMENTS")
        source, revision = Path(sys.argv[1]), sys.argv[2]
        require(source.is_absolute() and ".." not in source.parts and re.fullmatch(r"[0-9a-f]{40}", revision),
                "INVALID_SOURCE_REVISION")
        guard = load_guard()
        with guard.deployment_lock():
            deploy_revision(source, revision, guard)
        return 0
    except BaseException as error:
        known = isinstance(error, Failure) or (guard is not None and isinstance(error, guard.Failure))
        code = str(error) if known and re.fullmatch(r"[A-Z0-9_]{1,100}", str(error)) else "METADATA_INSTALLATION_FAILED"
        print(json.dumps({"schema": RESULT_SCHEMA, "status": "failed", "code": code}, sort_keys=True), flush=True)
        return 1


if __name__ == "__main__":
    def interrupted(_number, _frame):
        raise Failure("DEPLOYMENT_INTERRUPTED")
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
