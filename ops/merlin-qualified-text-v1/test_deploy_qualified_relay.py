"""Local mocked activation/rollback checks; never invoke systemctl, sudo, or a model."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location(
    "deployment_under_test", Path(__file__).with_name("deploy_qualified_relay.py")
)
deployment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deployment)


class DeploymentChecks(unittest.TestCase):
    def fixture(self, directory):
        root = Path(directory)
        source = root / "source"
        source.mkdir()
        contents = {
            "merlin_bridge.py": b"# synthetic relay fixture\n",
            "model_qualification.py": b"# synthetic qualifier fixture\n",
            "qualify_probe.py": b"# synthetic probe fixture\n",
        }
        profile = {
            "schema": "merlin-qualified-text-deployment-profile/1",
            "profile_id": "qwen25-coder-15b-q4-oci-v1",
            "runtime_source_revision": "a" * 40,
            "files_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()},
        }
        for name, data in contents.items():
            (source / name).write_bytes(data)
        (source / "QUALIFIED_PROFILE.json").write_text(json.dumps(profile))
        return root, source

    @contextlib.contextmanager
    def environment(self, directory, *, probe_effect=None, restart_effect=None):
        root, source = self.fixture(directory)
        original = Path("/opt/merlin-production-studio/releases/" + "a" * 40 + "/merlin_bridge.py")
        original_small = deployment.small_file
        dropin = root / "dropins" / "qualified-text-v1.conf"

        def read(path, *args, **kwargs):
            return b"synthetic base fixture" if path == original else original_small(path, *args, **kwargs)

        def make(path, *, create=False):
            if create:
                path.mkdir(parents=True, exist_ok=True)

        properties = {
            "User": "merlin-studio", "NoNewPrivileges": "yes",
            "ProtectSystem": "strict", "ActiveState": "active",
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(deployment, "INSTALL_ROOT", root / "install"))
            stack.enter_context(patch.object(deployment, "DROPIN_DIR", dropin.parent))
            stack.enter_context(patch.object(deployment, "DROPIN", dropin))
            stack.enter_context(patch.object(deployment, "EXPECTED_BASE_SHA", hashlib.sha256(b"synthetic base fixture").hexdigest()))
            stack.enter_context(patch.object(deployment, "small_file", side_effect=read))
            stack.enter_context(patch.object(deployment, "root_directory", side_effect=make))
            stack.enter_context(patch.object(deployment, "property_of", side_effect=lambda unit, name: properties[name]))
            stack.enter_context(patch.object(deployment, "running_pid", side_effect=lambda unit: {
                deployment.RELAY: 100, deployment.STUDIO: 200, deployment.MODEL: 300,
            }[unit]))
            stack.enter_context(patch.object(deployment, "bridge_from_pid", return_value=original))
            probe = stack.enter_context(patch.object(deployment, "probe", side_effect=probe_effect))
            started = stack.enter_context(patch.object(deployment, "verify_relay_started", side_effect=restart_effect))
            command = stack.enter_context(patch.object(deployment, "command", return_value=b""))
            stdout = io.StringIO()
            stack.enter_context(contextlib.redirect_stdout(stdout))
            yield source, dropin, original, probe, started, command, stdout

    def test_success_only_restarts_relay_and_verifies_actual_command(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            deployment.deploy_revision(source, "b" * 40)
            self.assertTrue(dropin.exists())
            self.assertEqual(probe.call_count, 2)
            started.assert_called_once_with(source.parent / "install" / ("b" * 40) / "merlin_bridge.py", previous_pid=100)
            self.assertEqual([c.args[0] for c in command.call_args_list], [
                ["/usr/bin/systemctl", "daemon-reload"],
                ["/usr/bin/systemctl", "restart", deployment.RELAY],
            ])
            self.assertIn('"status": "activated"', stdout.getvalue())

    def test_unprivileged_preflight_failure_never_changes_service(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory, probe_effect=deployment.Failure("PROBE_FAILED")) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertFalse(dropin.exists())
            command.assert_not_called()
            started.assert_not_called()

    def test_wrong_execstart_rolls_back_and_verifies_old_process(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory, restart_effect=[deployment.Failure("WRONG_REVISION"), 100]) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertFalse(dropin.exists())
            self.assertEqual(started.call_count, 2)
            self.assertEqual(started.call_args.args, (original,))
            self.assertIn('"restored_previous_relay": true', stdout.getvalue())
            self.assertEqual(sum(c.args[0] == ["/usr/bin/systemctl", "restart", deployment.RELAY] for c in command.call_args_list), 2)

    def test_failed_rollback_does_not_claim_restored(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory, restart_effect=[deployment.Failure("WRONG_REVISION"), deployment.Failure("RESTORE_FAILED")]) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertIn('"restored_previous_relay": false', stdout.getvalue())
            self.assertNotIn('"restored_previous_relay": true', stdout.getvalue())

    def test_postactivation_probe_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory, probe_effect=[{}, deployment.Failure("PROBE_FAILED")]) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertFalse(dropin.exists())
            self.assertEqual(started.call_count, 2)
            self.assertIn('"restored_previous_relay": true', stdout.getvalue())

    def test_another_writer_replacement_is_not_deleted_by_rollback(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory) as parts:
            source, dropin, original, probe, started, command, stdout = parts

            def changed(*args, **kwargs):
                replacement = dropin.with_name("other-repair.conf")
                replacement.write_text("another repair")
                replacement.replace(dropin)
                raise deployment.Failure("WRONG_REVISION")

            started.side_effect = changed
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertEqual(dropin.read_text(), "another repair")
            self.assertIn('"restored_previous_relay": false', stdout.getvalue())

    def test_invalid_manifest_rejected_before_install(self):
        with tempfile.TemporaryDirectory() as directory, self.environment(directory) as parts:
            source, dropin, original, probe, started, command, stdout = parts
            (source / "QUALIFIED_PROFILE.json").write_text("[]")
            with self.assertRaises(deployment.Failure):
                deployment.deploy_revision(source, "b" * 40)
            self.assertFalse((source.parent / "install").exists())
            command.assert_not_called()

    def test_small_file_rejects_symlinks_and_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture"
            path.write_bytes(b"12345")
            self.assertEqual(deployment.small_file(path), b"12345")
            with self.assertRaises(deployment.Failure):
                deployment.small_file(path, limit=4)
            link = Path(directory) / "link"
            link.symlink_to(path)
            with self.assertRaises(deployment.Failure):
                deployment.small_file(link)

    def test_deployment_lock_excludes_concurrent_activation_and_releases(self):
        # Preserve real flock behavior while allowing this test to run without root.
        real_fstat = deployment.os.fstat

        def root_owned_metadata(fd):
            info = real_fstat(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)

        with tempfile.TemporaryDirectory() as directory, patch.object(deployment, "LOCK_FILE", Path(directory) / "deployment.lock"), patch.object(deployment.os, "fstat", side_effect=root_owned_metadata):
            with deployment.deployment_lock():
                with self.assertRaisesRegex(deployment.Failure, "ANOTHER_RELAY_DEPLOYMENT_IS_ACTIVE"):
                    with deployment.deployment_lock():
                        pass
            with deployment.deployment_lock():
                pass

    def test_process_verifier_rejects_overridden_command(self):
        with patch.object(deployment, "property_of", return_value="active"), patch.object(deployment, "running_pid", return_value=101), patch.object(deployment, "bridge_from_pid", return_value=Path("/wrong.py")):
            with self.assertRaisesRegex(deployment.Failure, "RELAY_RUNNING_WRONG_REVISION"):
                deployment.verify_relay_started(Path("/expected.py"), previous_pid=100)

    def test_probe_runs_as_exact_unprivileged_user(self):
        receipt = {"schema": "merlin-qualified-relay-probe/1", "qualified": True}
        with patch.object(deployment, "command", return_value=json.dumps(receipt).encode()) as command, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(deployment.probe(Path("/candidate")), receipt)
            self.assertEqual(command.call_args.args[0], [
                "/usr/bin/sudo", "-n", "-u", "merlin-studio", deployment.PYTHON,
                "-B", "/candidate/qualify_probe.py",
            ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
