"""Focused metadata-only request, startup, additive-hook and rollback checks.

All HTTP, sudo, systemd and production process observations are mocked. No model
inference, external service, real restart, or persistent settings change occurs.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load("metadata_helper_tested", "refresh_model_metadata.py")
installer = load("metadata_installer_tested", "deploy_model_metadata.py")
TOKEN = "fixture_session_value_" + "x" * 24


def status(*, warm=False):
    return {"ready": True, "session_token": TOKEN,
            "model": {"configured": True, "reachable": warm,
                      "endpoint": helper.MODEL_ENDPOINT, "model_id": helper.MODEL_ALIAS}}


def settings(*, warm=False):
    return {"settings": {"model_url": helper.MODEL_ENDPOINT, "model_id": helper.MODEL_ALIAS,
                         "max_output_tokens": 384, "model_timeout_seconds": 120},
            "models": [{"id": helper.MODEL_ALIAS}] if warm else []}


def probe():
    return {"reachable": True, "models": [{"id": helper.MODEL_ALIAS}]}


class HelperChecks(unittest.TestCase):
    def test_exact_metadata_sequence_has_only_one_allowed_post(self):
        replies = [status(), settings(), probe(), status(warm=True), settings(warm=True)]
        with patch.object(helper, "request", side_effect=replies) as request:
            self.assertEqual(helper.refresh_once(123), (384, 120))
        self.assertEqual([call.args[:2] for call in request.call_args_list], [
            ("GET", "/api/status"), ("GET", "/api/settings"), ("POST", "/api/model/probe"),
            ("GET", "/api/status"), ("GET", "/api/settings"),
        ])
        self.assertEqual(request.call_args_list[2].kwargs, {"token": TOKEN})

    def test_configuration_and_caps_rejected_before_any_post(self):
        for field, value in (("model_url", "http://localhost:8080/v1/chat/completions"),
                             ("model_id", "different-model"), ("max_output_tokens", 385),
                             ("max_output_tokens", True), ("model_timeout_seconds", 121)):
            with self.subTest(field=field, value=value):
                changed = settings()
                changed["settings"][field] = value
                with patch.object(helper, "request", side_effect=[status(), changed]) as request:
                    with self.assertRaises(helper.RefreshFailure):
                        helper.refresh_once(123)
                self.assertFalse(any(call.args[0] == "POST" for call in request.call_args_list))

    def test_wrong_returned_model_is_rejected(self):
        with patch.object(helper, "request", side_effect=[status(), settings(),
                {"reachable": True, "models": [{"id": "wrong-alias"}]}]):
            with self.assertRaisesRegex(helper.RefreshFailure, "MODEL_METADATA_IDENTITY_MISMATCH"):
                helper.refresh_once(123)

    def test_changed_post_probe_limits_fail_closed(self):
        changed = settings(warm=True)
        changed["settings"]["max_output_tokens"] = 128
        with patch.object(helper, "request", side_effect=[status(), settings(), probe(), status(warm=True), changed]):
            with self.assertRaisesRegex(helper.RefreshFailure, "MODEL_LIMITS_CHANGED"):
                helper.refresh_once(123)

    def test_delayed_listener_uses_startup_window_without_spending_probe_attempts(self):
        clock = SimpleNamespace(now=0.0)
        calls = []
        warmed = False
        def request(method, path, deadline, **kwargs):
            nonlocal warmed
            calls.append((method, path, clock.now))
            if clock.now < 7:
                raise helper.RefreshFailure("STUDIO_HTTP_UNAVAILABLE", retry=True)
            if method == "POST":
                warmed = True
                return probe()
            return status(warm=warmed) if path == "/api/status" else settings(warm=warmed)
        def sleep(seconds):
            clock.now += seconds
        with patch.object(helper.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(helper.time, "sleep", side_effect=sleep), \
                patch.object(helper, "request", side_effect=request):
            result = helper.refresh()
        self.assertTrue(result["metadata_refreshed"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(sum(method == "POST" for method, _, _ in calls), 1)
        self.assertEqual(clock.now, 7)

    def test_listener_never_ready_expires_without_any_probe(self):
        clock = SimpleNamespace(now=0.0)
        def sleep(seconds):
            clock.now += seconds
        with patch.object(helper.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(helper.time, "sleep", side_effect=sleep), \
                patch.object(helper, "prepare", side_effect=helper.RefreshFailure("STUDIO_NOT_READY", retry=True)), \
                patch.object(helper, "refresh_once") as refresh_once:
            result = helper.refresh()
        self.assertEqual(clock.now, helper.STARTUP_WINDOW_SECONDS)
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(result["code"], "STARTUP_WINDOW_EXPIRED")
        refresh_once.assert_not_called()

    def test_model_unavailable_is_limited_to_three_probe_attempts(self):
        with patch.object(helper, "prepare", return_value=(status(), settings())), \
                patch.object(helper, "refresh_once", side_effect=helper.RefreshFailure("MODEL_METADATA_UNAVAILABLE", retry=True)) as refresh_once, \
                patch.object(helper.time, "sleep"):
            result = helper.refresh()
        self.assertFalse(result["metadata_refreshed"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(refresh_once.call_count, 3)

    def test_request_is_direct_loopback_empty_json_and_never_follows_redirects(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.getheader.return_value = "application/json; charset=utf-8"
        response.read.return_value = json.dumps(probe()).encode()
        with patch.object(helper.http.client, "HTTPConnection", return_value=connection) as factory, \
                patch.object(helper.time, "monotonic", return_value=0):
            self.assertEqual(helper.request("POST", "/api/model/probe", 35, token=TOKEN), probe())
            self.assertEqual(factory.call_args.args, ("127.0.0.1", 18771))
            call = connection.request.call_args
            self.assertEqual(call.args, ("POST", "/api/model/probe"))
            self.assertEqual(call.kwargs["body"], b"{}")
            self.assertEqual(call.kwargs["headers"]["X-Merlin-Token"], TOKEN)
            response.status = 302
            with self.assertRaisesRegex(helper.RefreshFailure, "STUDIO_HTTP_UNAVAILABLE"):
                helper.request("GET", "/api/status", 35)
        self.assertEqual(connection.request.call_count, 2)

    def test_disallowed_posts_and_invalid_token_never_connect(self):
        with patch.object(helper.http.client, "HTTPConnection") as factory, \
                patch.object(helper.time, "monotonic", return_value=0):
            for path in ("/api/settings", "/api/chat", "/api/plugin/chat", "/v1/chat/completions"):
                with self.assertRaisesRegex(helper.RefreshFailure, "REQUEST_NOT_ALLOWED"):
                    helper.request("POST", path, 35, token=TOKEN)
            with self.assertRaisesRegex(helper.RefreshFailure, "STUDIO_SESSION_UNAVAILABLE"):
                helper.request("POST", "/api/model/probe", 35, token="header\ninjection")
            factory.assert_not_called()

    def test_oversize_and_duplicate_response_keys_are_rejected(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.getheader.return_value = "application/json"
        with patch.object(helper.http.client, "HTTPConnection", return_value=connection), \
                patch.object(helper.time, "monotonic", return_value=0):
            for body in (b"x" * (helper.MAX_RESPONSE_BYTES + 1), b'{"ready":true,"ready":false}'):
                response.read.return_value = body
                with self.assertRaises(helper.RefreshFailure):
                    helper.request("GET", "/api/status", 35)

    def test_cli_has_deterministic_unavailable_exit_and_does_not_log_errors_or_token(self):
        output = io.StringIO()
        with patch.object(helper.signal, "signal"), patch.object(helper.signal, "setitimer") as timer, \
                patch.object(helper, "refresh", side_effect=RuntimeError("DO_NOT_LOG_" + TOKEN)), \
                contextlib.redirect_stdout(output):
            self.assertEqual(helper.main(), 2)
        result = json.loads(output.getvalue())
        self.assertEqual(result["code"], "METADATA_REFRESH_LOCAL_ERROR")
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertNotIn("DO_NOT_LOG", output.getvalue())
        self.assertEqual([call.args[1] for call in timer.call_args_list], [35, 0])


class InstallerChecks(unittest.TestCase):
    @contextlib.contextmanager
    def environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / installer.HELPER_NAME).write_bytes(Path(helper.__file__).read_bytes())
            dropin = root / "dropins/zz-qualified-model-metadata.conf"
            install_root = root / "releases"
            guard = installer.load_guard()
            guard.DROPIN = dropin
            guard.DROPIN_DIR = dropin.parent
            before = {"pid": 200, "arguments": ["/opt/existing/bin/python", "/existing/server.py"],
                      "interpreter": {"uid": 1001}, "cwd": str(installer.CURRENT)}
            pids = {guard.STUDIO: 200, **dict(zip(guard.PRESERVED, (100, 300, 400)))}
            candidate = install_root / ("a" * 40)
            helper_path = candidate / installer.HELPER_NAME
            hook = ("{ path=/opt/existing/bin/python ; argv[]=/opt/existing/bin/python -B "
                    + str(helper_path) + " ; ignore_errors=yes ; pid=0 ; code=(null) ; status=0/0 }")
            properties = {"User": "merlin-studio", "NoNewPrivileges": "yes", "ProtectSystem": "strict",
                          "DropInPaths": str(dropin), "ExecStartPost": hook}
            real_small_file = guard.small_file
            def read(path, limit=65536, *, root_owned=False):
                return real_small_file(path, limit, root_owned=False)
            def mkdir(path, *, create=False):
                if create:
                    path.mkdir(parents=True, exist_ok=True)
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(installer, "DROPIN", dropin))
                stack.enter_context(patch.object(installer, "INSTALL_ROOT", install_root))
                current = stack.enter_context(patch.object(installer, "current_identity", return_value=before))
                stack.enter_context(patch.object(guard, "small_file", side_effect=read))
                stack.enter_context(patch.object(guard, "root_directory", side_effect=mkdir))
                stack.enter_context(patch.object(guard, "running_pid", side_effect=lambda unit: pids[unit]))
                stack.enter_context(patch.object(guard, "property_of", side_effect=lambda unit, name: properties[name]))
                ready = stack.enter_context(patch.object(guard, "readiness"))
                command = stack.enter_context(patch.object(guard, "command", return_value=b""))
                warm = stack.enter_context(patch.object(installer, "verify_warm"))
                refresh = stack.enter_context(patch.object(installer, "run_refresh"))
                output = io.StringIO()
                stack.enter_context(contextlib.redirect_stdout(output))
                yield SimpleNamespace(root=root, source=source, dropin=dropin, install_root=install_root,
                                      guard=guard, before=before, pids=pids, helper=helper_path, properties=properties,
                                      current=current, ready=ready, command=command, warm=warm, refresh=refresh, output=output)

    def deploy(self, env):
        installer.deploy_revision(env.source, "a" * 40, env.guard)

    def assert_reload_only(self, env):
        self.assertTrue(all(call.args[0] == ["/usr/bin/systemctl", "daemon-reload"]
                            for call in env.command.call_args_list))

    def test_success_adds_ignored_failure_hook_without_resetting_or_restarting(self):
        with self.environment() as env:
            self.deploy(env)
            text = env.dropin.read_text()
            self.assertEqual(text, "[Service]\nExecStartPost=-/opt/existing/bin/python -B " + str(env.helper) + "\n")
            self.assertNotIn("ExecStartPost=\n", text)
            self.assertNotIn("ExecStart=", text)
            self.assert_reload_only(env)
            self.assertEqual(env.refresh.call_count, 1)
            self.assertEqual(env.warm.call_count, 1)
            self.assertIn('"status": "installed_and_warm"', env.output.getvalue())
            self.assertNotIn("arguments", env.output.getvalue())

    def test_unavailable_refresh_rolls_back_only_owned_dropin_without_restart(self):
        with self.environment() as env:
            env.refresh.side_effect = installer.Failure("METADATA_REFRESH_NOT_READY")
            with self.assertRaisesRegex(installer.Failure, "METADATA_REFRESH_NOT_READY"):
                self.deploy(env)
            self.assertFalse(env.dropin.exists())
            self.assertTrue(env.helper.exists())
            self.assert_reload_only(env)
            self.assertIn('"restored_previous_startup_hooks": true', env.output.getvalue())

    def test_wrong_loaded_hook_rolls_back_before_refresh(self):
        with self.environment() as env:
            env.properties["ExecStartPost"] = "{ path=/wrong/python ; argv[]=/wrong/python /wrong.py ; ignore_errors=yes }"
            with self.assertRaisesRegex(installer.Failure, "HOOK_COMMAND_MISMATCH"):
                self.deploy(env)
            env.refresh.assert_not_called()
            self.assertFalse(env.dropin.exists())
            self.assert_reload_only(env)

    def test_hook_that_would_fail_service_is_rejected(self):
        with self.environment() as env:
            env.properties["ExecStartPost"] = env.properties["ExecStartPost"].replace("ignore_errors=yes", "ignore_errors=no")
            with self.assertRaisesRegex(installer.Failure, "HOOK_COMMAND_MISMATCH"):
                self.deploy(env)
            env.refresh.assert_not_called()

    def test_other_hooks_are_preserved_and_not_printed(self):
        with self.environment() as env:
            env.properties["ExecStartPost"] = "{ path=/other/hook ; argv[]=/other/hook PRIVATE_ARGUMENT ; ignore_errors=no } " + env.properties["ExecStartPost"]
            self.deploy(env)
            self.assertNotIn("PRIVATE_ARGUMENT", env.output.getvalue())
            self.assert_reload_only(env)

    def test_foreign_replacement_is_not_deleted_by_rollback(self):
        with self.environment() as env:
            def replace(*args):
                other = env.dropin.with_name("other.conf")
                other.write_text("another owner\n")
                other.replace(env.dropin)
                raise installer.Failure("METADATA_REFRESH_NOT_READY")
            env.refresh.side_effect = replace
            with self.assertRaises(installer.Failure):
                self.deploy(env)
            self.assertEqual(env.dropin.read_text(), "another owner\n")
            self.assertIn('"restored_previous_startup_hooks": false', env.output.getvalue())
            self.assert_reload_only(env)

    def test_same_inode_changed_content_is_not_deleted(self):
        with self.environment() as env:
            def replace(*args):
                env.dropin.write_text("changed in place\n")
                raise installer.Failure("METADATA_REFRESH_NOT_READY")
            env.refresh.side_effect = replace
            with self.assertRaises(installer.Failure):
                self.deploy(env)
            self.assertEqual(env.dropin.read_text(), "changed in place\n")
            self.assertIn('"restored_previous_startup_hooks": false', env.output.getvalue())

    def test_failed_health_verification_never_claims_restored(self):
        with self.environment() as env:
            env.refresh.side_effect = installer.Failure("METADATA_REFRESH_NOT_READY")
            env.ready.side_effect = [None, installer.Failure("HEALTH_UNAVAILABLE")]
            with self.assertRaises(installer.Failure):
                self.deploy(env)
            self.assertIn('"restored_previous_startup_hooks": false', env.output.getvalue())
            self.assertNotIn('"restored_previous_startup_hooks": true', env.output.getvalue())

    def test_current_process_change_aborts_before_dropin(self):
        with self.environment() as env:
            changed = {**env.before, "pid": 201}
            env.current.side_effect = [env.before, changed]
            with self.assertRaisesRegex(installer.Failure, "CURRENT_STUDIO_PROCESS_CHANGED"):
                self.deploy(env)
            self.assertFalse(env.dropin.exists())
            env.command.assert_not_called()

    def test_tampered_helper_and_existing_hook_fail_before_activation(self):
        with self.environment() as env:
            (env.source / installer.HELPER_NAME).write_text("unreviewed helper")
            with self.assertRaisesRegex(installer.Failure, "PINNED_FILE_HASH_CHANGED"):
                self.deploy(env)
            env.command.assert_not_called()
        with self.environment() as env:
            env.dropin.parent.mkdir()
            env.dropin.write_text("existing startup hook")
            with self.assertRaisesRegex(installer.Failure, "DROPIN_ALREADY_EXISTS"):
                self.deploy(env)
            self.assertEqual(env.dropin.read_text(), "existing startup hook")
            env.command.assert_not_called()

    def test_helper_runs_as_existing_user_and_safe_unavailable_receipt_is_not_success(self):
        contract = helper
        successful = SimpleNamespace(returncode=0, stdout=json.dumps(helper.receipt("MODEL_METADATA_REFRESHED", refreshed=True, attempts=1)).encode(), stderr=b"")
        with patch.object(installer.subprocess, "run", return_value=successful) as run:
            installer.run_refresh(None, contract, "/opt/current/bin/python", Path("/opt/current/helper.py"))
            self.assertEqual(run.call_args.args[0], ["/usr/bin/sudo", "-n", "-u", "merlin-studio", "--", "/opt/current/bin/python", "-B", "/opt/current/helper.py"])
            successful.returncode = 2
            successful.stdout = json.dumps(helper.receipt("MODEL_METADATA_UNAVAILABLE", attempts=3)).encode()
            with self.assertRaisesRegex(installer.Failure, "METADATA_REFRESH_NOT_READY"):
                installer.run_refresh(None, contract, "/opt/current/bin/python", Path("/opt/current/helper.py"))

    def test_warm_verification_rechecks_exact_alias_and_current_caps(self):
        guard = Mock()
        guard.get_local_json.side_effect = [status(warm=True), settings(warm=True)]
        installer.verify_warm(guard, helper)
        wrong = settings(warm=True)
        wrong["settings"]["model_url"] = "http://127.0.0.1:9090/v1/chat/completions"
        guard.get_local_json.side_effect = [status(warm=True), wrong]
        with self.assertRaises(helper.RefreshFailure):
            installer.verify_warm(guard, helper)


if __name__ == "__main__":
    unittest.main(verbosity=2)
