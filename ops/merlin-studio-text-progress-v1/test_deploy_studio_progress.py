"""Mocked deployment recovery and real temporary-file/SQLite guard checks.

No systemctl, sudo, browser, model, production state, or external service is used.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


_spec = importlib.util.spec_from_file_location(
    "studio_progress_deployment_under_test", Path(__file__).with_name("deploy_studio_progress.py")
)
deployment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deployment)


class DeploymentChecks(unittest.TestCase):
    @contextlib.contextmanager
    def environment(self, *, idle_effect=None, started_effect=None, readiness_effect=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "base"
            studio = base / "portable/merlin_studio"
            studio.mkdir(parents=True)
            (base / "python").mkdir()
            (base / "python/__init__.py").write_text("# unchanged source\n")
            originals = {name: ("# original " + name + "\n").encode()
                         for name in ("server.py", "engine.py", "model.py")}
            for name, data in originals.items():
                (studio / name).write_bytes(data)
            patches = {name: ("# patched " + name + "\n").encode() for name in ("engine.py", "model.py")}
            source_blobs = {}
            for path in base.rglob("*"):
                if path.is_file():
                    data = path.read_bytes()
                    sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                    source_blobs[str(path.relative_to(base))] = (sha, len(data), "100644")
            source = root / "patch"
            source.mkdir()
            receipt = {"schema": "merlin-studio-progress-patch/1", "upstream_commit": deployment.UPSTREAM,
                       "files": {name: {"original_sha256": deployment.digest(originals[name]),
                                        "patched_sha256": deployment.digest(data), "bytes": len(data)}
                                 for name, data in patches.items()}}
            for name, data in patches.items():
                (source / name).write_bytes(data)
            (source / "PATCH_RECEIPT.json").write_text(json.dumps(receipt))
            dropin = root / "dropins/zz-qualified-text-progress.conf"
            state = root / "state"
            args = ["/opt/existing-venv/bin/python", "-B", "-u", str(studio / "server.py"),
                    "--port", "18771", "--data-dir", str(state), "--research-dir", str(state / "literature")]
            real_read = deployment.small_file

            def read(path, limit=deployment.MAX_TREE_BYTES, *, root_owned=False):
                return real_read(path, limit=limit, root_owned=False)

            def make(path, *, create=False):
                if create:
                    path.mkdir(parents=True, exist_ok=True)

            properties = {"User": "merlin-studio", "NoNewPrivileges": "yes", "ProtectSystem": "strict"}
            pids = {deployment.STUDIO: 200, **dict(zip(deployment.PRESERVED, (100, 300, 400)))}
            python_identity = {"uid": 1001, "gid": 1001, "mode": 0o755, "sha256": deployment.PYTHON_SHA}
            with contextlib.ExitStack() as stack:
                for name, value in {
                    "BASE": base, "BASE_SHA": {n: deployment.digest(b) for n, b in originals.items()},
                    "PATCH_SHA": {n: deployment.digest(b) for n, b in patches.items()}, "SOURCE_BLOBS": source_blobs,
                    "STATE": state, "RESEARCH": state / "literature", "INSTALL_ROOT": root / "install",
                    "DROPIN_DIR": dropin.parent, "DROPIN": dropin,
                }.items():
                    stack.enter_context(patch.object(deployment, name, value))
                stack.enter_context(patch.object(deployment, "root_directory", side_effect=make))
                stack.enter_context(patch.object(deployment, "small_file", side_effect=read))
                stack.enter_context(patch.object(deployment, "property_of", side_effect=lambda unit, name: properties[name]))
                pid = stack.enter_context(patch.object(deployment, "running_pid", side_effect=lambda unit: pids[unit]))
                current = stack.enter_context(patch.object(deployment, "current_command", return_value=(list(args), 3, python_identity)))
                idle = stack.enter_context(patch.object(deployment, "assert_idle", side_effect=idle_effect))
                ready = stack.enter_context(patch.object(deployment, "readiness", side_effect=readiness_effect))
                started = stack.enter_context(patch.object(deployment, "verify_started", side_effect=started_effect))
                command = stack.enter_context(patch.object(deployment, "command", return_value=b""))
                output = io.StringIO()
                stack.enter_context(contextlib.redirect_stdout(output))
                yield SimpleNamespace(root=root, base=base, source=source, originals=originals, patches=patches,
                                      dropin=dropin, args=args, current=current, idle=idle, ready=ready,
                                      started=started, command=command, output=output, pids=pids, pid=pid,
                                      python_identity=python_identity)

    def run_deploy(self, env):
        return deployment.deploy_revision(env.source, "b" * 40)

    def restart_calls(self, env):
        return [call.args[0] for call in env.command.call_args_list if call.args[0][1:2] == ["restart"]]

    def test_success_preserves_interpreter_flags_state_and_only_restarts_studio(self):
        with self.environment() as env:
            self.run_deploy(env)
            candidate = env.root / "install" / ("b" * 40)
            expected = list(env.args)
            expected[3] = str(candidate / deployment.SERVER_REL)
            env.started.assert_called_once_with(expected, candidate, previous_pid=200,
                                                python_identity=env.python_identity)
            self.assertIn("ExecStart=" + " ".join(expected) + "\n", env.dropin.read_text())
            self.assertIn("Environment=PYTHONPATH=" + str(candidate / "python"), env.dropin.read_text())
            self.assertEqual(self.restart_calls(env), [["/usr/bin/systemctl", "restart", deployment.STUDIO]])
            for name, data in env.originals.items():
                self.assertEqual((env.base / "portable/merlin_studio" / name).read_bytes(), data)
            for name, data in env.patches.items():
                self.assertEqual((candidate / "portable/merlin_studio" / name).read_bytes(), data)
            self.assertEqual(env.idle.call_count, 3)
            self.assertIn('"status": "activated"', env.output.getvalue())

    def test_busy_initial_gate_never_installs_or_restarts(self):
        with self.environment(idle_effect=deployment.Failure("STUDIO_HAS_ACTIVE_OR_QUEUED_WORK")) as env:
            with self.assertRaisesRegex(deployment.Failure, "ACTIVE_OR_QUEUED"):
                self.run_deploy(env)
            self.assertFalse(env.dropin.exists())
            self.assertFalse((env.root / "install").exists())
            env.command.assert_not_called()

    def test_work_arriving_before_restart_removes_only_unactivated_dropin(self):
        with self.environment(idle_effect=[None, None, deployment.Failure("STUDIO_HAS_ACTIVE_OR_QUEUED_WORK")]) as env:
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            self.assertFalse(env.dropin.exists())
            self.assertEqual(self.restart_calls(env), [])
            env.started.assert_called_once_with(env.args, env.base, python_identity=env.python_identity)
            self.assertIn('"restored_previous_studio": true', env.output.getvalue())

    def test_wrong_active_command_rolls_back_and_verifies_original(self):
        with self.environment(started_effect=[deployment.Failure("STUDIO_RUNNING_WRONG_COMMAND"), 201]) as env:
            with self.assertRaisesRegex(deployment.Failure, "WRONG_COMMAND"):
                self.run_deploy(env)
            self.assertFalse(env.dropin.exists())
            self.assertEqual(env.started.call_args.args, (env.args, env.base))
            self.assertEqual(self.restart_calls(env), [["/usr/bin/systemctl", "restart", deployment.STUDIO]] * 2)
            self.assertIn('"restored_previous_studio": true', env.output.getvalue())

    def test_activation_interruption_rolls_back(self):
        with self.environment(started_effect=[deployment.Failure("DEPLOYMENT_INTERRUPTED"), 201]) as env:
            with self.assertRaisesRegex(deployment.Failure, "INTERRUPTED"):
                self.run_deploy(env)
            self.assertFalse(env.dropin.exists())
            self.assertIn('"restored_previous_studio": true', env.output.getvalue())

    def test_rollback_failure_does_not_claim_recovered(self):
        with self.environment(started_effect=[deployment.Failure("NEW_NOT_READY"), deployment.Failure("OLD_NOT_READY")]) as env:
            with self.assertRaisesRegex(deployment.Failure, "NEW_NOT_READY"):
                self.run_deploy(env)
            self.assertIn('"restored_previous_studio": false', env.output.getvalue())
            self.assertNotIn('"restored_previous_studio": true', env.output.getvalue())

    def test_new_work_blocks_rollback_without_removing_candidate_dropin(self):
        idle = [None, None, None, deployment.Failure("STUDIO_HAS_ACTIVE_OR_QUEUED_WORK")]
        with self.environment(idle_effect=idle, started_effect=deployment.Failure("NEW_NOT_READY")) as env:
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            self.assertTrue(env.dropin.exists())
            self.assertEqual(len(self.restart_calls(env)), 1)
            self.assertIn('"restored_previous_studio": false', env.output.getvalue())

    def test_work_racing_rollback_restores_candidate_configuration_without_restart(self):
        idle = [None, None, None, None, deployment.Failure("STUDIO_HAS_ACTIVE_OR_QUEUED_WORK")]
        with self.environment(idle_effect=idle, started_effect=deployment.Failure("NEW_NOT_READY")) as env:
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            self.assertTrue(env.dropin.exists())
            self.assertIn("progress", env.dropin.name)
            self.assertEqual(len(self.restart_calls(env)), 1)
            self.assertIn('"restored_previous_studio": false', env.output.getvalue())

    def test_another_writer_dropin_is_not_removed(self):
        with self.environment() as env:
            def replacement(*args, **kwargs):
                other = env.dropin.with_name("other.conf")
                other.write_text("another repair\n")
                other.replace(env.dropin)
                raise deployment.Failure("WRONG_COMMAND")
            env.started.side_effect = replacement
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            self.assertEqual(env.dropin.read_text(), "another repair\n")
            self.assertEqual(len(self.restart_calls(env)), 1)
            self.assertIn("ROLLBACK_DROPIN_CHANGED_BY_ANOTHER_WRITER", env.output.getvalue())

    def test_same_inode_changed_content_is_not_removed(self):
        with self.environment() as env:
            def replacement(*args, **kwargs):
                env.dropin.write_text("another repair in the same inode\n")
                raise deployment.Failure("WRONG_COMMAND")
            env.started.side_effect = replacement
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            self.assertEqual(env.dropin.read_text(), "another repair in the same inode\n")
            self.assertEqual(len(self.restart_calls(env)), 1)

    def test_changed_preserved_service_aborts_before_activation(self):
        with self.environment() as env:
            calls = 0
            def pid(unit):
                nonlocal calls
                if unit == deployment.PRESERVED[0]:
                    calls += 1
                    return 100 if calls == 1 else 101
                return env.pids[unit]
            env.pid.side_effect = pid
            with self.assertRaisesRegex(deployment.Failure, "PRESERVED_SERVICE"):
                self.run_deploy(env)
            self.assertFalse(env.dropin.exists())
            env.command.assert_not_called()

    def test_tampered_patch_is_rejected_before_service_changes(self):
        with self.environment() as env:
            (env.source / "engine.py").write_text("# unreviewed edit\n")
            with self.assertRaisesRegex(deployment.Failure, "PATCH_SOURCE_HASH_MISMATCH"):
                self.run_deploy(env)
            self.assertFalse((env.root / "install").exists())
            env.command.assert_not_called()

    def test_changed_base_is_rejected_before_service_changes(self):
        with self.environment() as env:
            (env.base / deployment.SERVER_REL).write_text("# changed live source\n")
            with self.assertRaisesRegex(deployment.Failure, "SOURCE_CANONICAL_BLOB_CHANGED"):
                self.run_deploy(env)
            env.command.assert_not_called()

    def test_existing_dropin_is_never_overwritten(self):
        with self.environment() as env:
            env.dropin.parent.mkdir()
            env.dropin.write_text("pre-existing repair\n")
            with self.assertRaisesRegex(deployment.Failure, "DROPIN_ALREADY_EXISTS"):
                self.run_deploy(env)
            self.assertEqual(env.dropin.read_text(), "pre-existing repair\n")
            env.command.assert_not_called()

    def test_source_symlink_and_runtime_data_are_rejected(self):
        with self.environment() as env:
            link = env.base / "python/linked.py"
            link.symlink_to(env.source / "engine.py")
            with self.assertRaisesRegex(deployment.Failure, "SOURCE_SYMLINK_REJECTED"):
                self.run_deploy(env)
            link.unlink()
            (env.base / "portable/merlin_studio/data").mkdir()
            with self.assertRaisesRegex(deployment.Failure, "SOURCE_RUNTIME_DIRECTORY_REJECTED"):
                self.run_deploy(env)
            env.command.assert_not_called()

    def test_unapproved_runtime_file_is_rejected_without_reading_it(self):
        with self.environment() as env:
            secret = env.base / "python/private-config.json"
            secret.write_text("synthetic fixture only\n")
            with self.assertRaisesRegex(deployment.Failure, "SOURCE_UNAPPROVED_FILE_REJECTED"):
                self.run_deploy(env)
            self.assertFalse((env.root / "install").exists())
            env.command.assert_not_called()

    def test_source_file_limit_is_enforced(self):
        with self.environment() as env, patch.object(deployment, "MAX_TREE_FILES", 3):
            with self.assertRaisesRegex(deployment.Failure, "SOURCE_FILE_LIMIT_EXCEEDED"):
                self.run_deploy(env)
            env.command.assert_not_called()

    def test_source_bytes_limit_is_enforced(self):
        with self.environment() as env, patch.object(deployment, "MAX_TREE_BYTES", 30):
            with self.assertRaises(deployment.Failure):
                self.run_deploy(env)
            env.command.assert_not_called()


class GuardChecks(unittest.TestCase):
    def test_existing_nonroot_interpreter_is_pinned_without_chown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "python3.13"
            binary = b"synthetic pinned interpreter fixture\n"
            executable.write_bytes(binary)
            executable.chmod(0o755)
            launcher = root / "venv/bin/python"
            launcher.parent.mkdir(parents=True)
            launcher.symlink_to(executable)
            proc = root / "proc/123"
            proc.mkdir(parents=True)
            (proc / "exe").symlink_to(executable)
            real_fstat = deployment.os.fstat
            owner = [1007, 1008]
            def observed_metadata(fd):
                info = real_fstat(fd)
                names = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
                return SimpleNamespace(**{n: getattr(info, n) for n in names}, st_uid=owner[0], st_gid=owner[1])
            with patch.object(deployment, "PROC", root / "proc"), \
                    patch.object(deployment, "PYTHON_BYTES", len(binary)), \
                    patch.object(deployment, "PYTHON_SHA", deployment.digest(binary)), \
                    patch.object(deployment.os, "fstat", side_effect=observed_metadata), \
                    patch.object(deployment, "root_directory") as root_control:
                identity = deployment.verify_python(123, str(launcher))
                self.assertEqual((identity["uid"], identity["gid"]), (1007, 1008))
                self.assertEqual(deployment.verify_python(123, str(launcher), expected=identity), identity)
                root_control.assert_not_called()
                owner[0] = 1009
                with self.assertRaisesRegex(deployment.Failure, "INTERPRETER_IDENTITY_CHANGED"):
                    deployment.verify_python(123, str(launcher), expected=identity)
                executable.chmod(0o775)
                with self.assertRaisesRegex(deployment.Failure, "INTERPRETER_MODE_OR_SIZE_CHANGED"):
                    deployment.verify_python(123, str(launcher))

    def test_idle_gate_scans_all_databases_and_preserves_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            registry = state / "registry"
            registry.mkdir()
            first = registry / "a.sqlite"
            second = registry / "b.sqlite3"
            for path, status in ((first, "completed"), (second, "queued")):
                with sqlite3.connect(path) as conn:
                    conn.execute("CREATE TABLE studio_runs (status TEXT)")
                    conn.execute("INSERT INTO studio_runs VALUES (?)", (status,))
            before = {p: p.read_bytes() for p in (first, second)}
            with self.assertRaisesRegex(deployment.Failure, "ACTIVE_OR_QUEUED"):
                deployment.assert_idle(state)
            self.assertEqual(before, {p: p.read_bytes() for p in (first, second)})
            for status in ("active", "running", "waiting_approval"):
                with sqlite3.connect(second) as conn:
                    conn.execute("UPDATE studio_runs SET status=?", (status,))
                with self.assertRaisesRegex(deployment.Failure, "ACTIVE_OR_QUEUED"):
                    deployment.assert_idle(state)
            with sqlite3.connect(second) as conn:
                conn.execute("UPDATE studio_runs SET status='failed'")
            deployment.assert_idle(state)

    def test_missing_run_table_and_symlink_database_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            registry = state / "registry"
            registry.mkdir()
            path = registry / "a.sqlite"
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE unrelated (value TEXT)")
            with self.assertRaisesRegex(deployment.Failure, "RUN_DATABASE_NOT_FOUND"):
                deployment.assert_idle(state)
            (registry / "b.sqlite").symlink_to(path)
            with self.assertRaisesRegex(deployment.Failure, "REGISTRY_FILE_INVALID"):
                deployment.assert_idle(state)

    def test_server_arguments_preserve_flags_and_require_explicit_original_state(self):
        args = ["/opt/actual/venv/bin/python", "-B", "-u", str(deployment.BASE / deployment.SERVER_REL),
                "--port=18771", "--data-dir", str(deployment.STATE),
                "--research-dir=" + str(deployment.RESEARCH)]
        self.assertEqual(deployment.server_arguments(args, deployment.BASE / deployment.SERVER_REL), 3)
        args[-2] = "/wrong/state"
        with self.assertRaisesRegex(deployment.Failure, "DATA_LOCATION_CHANGED"):
            deployment.server_arguments(args, deployment.BASE / deployment.SERVER_REL)

    def test_process_arguments_reject_systemd_substitution(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(deployment, "PROC", Path(directory)):
            path = Path(directory) / "123"
            path.mkdir()
            (path / "cmdline").write_bytes(b"/opt/python\0/path/$UNEXPECTED/server.py\0")
            with self.assertRaisesRegex(deployment.Failure, "ARGUMENTS_UNSUPPORTED"):
                deployment.process_arguments(123)

    def test_process_verifier_checks_actual_command(self):
        with patch.object(deployment, "property_of", return_value="active"), \
                patch.object(deployment, "running_pid", return_value=201), \
                patch.object(deployment, "process_arguments", return_value=["/wrong/python", "/wrong/server.py"]):
            with self.assertRaisesRegex(deployment.Failure, "STUDIO_RUNNING_WRONG_COMMAND"):
                deployment.verify_started(["/expected/python", "/expected/server.py"], Path("/expected"), previous_pid=200)

    def test_lock_excludes_concurrent_install_and_releases(self):
        real_fstat = deployment.os.fstat
        def root_metadata(fd):
            info = real_fstat(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(deployment, "LOCK_FILE", Path(directory) / "installer.lock"), \
                patch.object(deployment, "lock_directory"), \
                patch.object(deployment.os, "fstat", side_effect=root_metadata):
            with deployment.deployment_lock():
                with self.assertRaisesRegex(deployment.Failure, "ANOTHER_STUDIO_PROGRESS"):
                    with deployment.deployment_lock():
                        pass
            with deployment.deployment_lock():
                pass

    def test_root_sticky_lock_directory_is_supported_but_unsafe_writable_is_not(self):
        import stat
        with patch.object(deployment, "root_directory"), \
                patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o1777, st_uid=0)):
            deployment.lock_directory()
        with patch.object(deployment, "root_directory"), \
                patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o0777, st_uid=0)):
            with self.assertRaisesRegex(deployment.Failure, "LOCK_DIRECTORY_INVALID"):
                deployment.lock_directory()


if __name__ == "__main__":
    unittest.main(verbosity=2)
