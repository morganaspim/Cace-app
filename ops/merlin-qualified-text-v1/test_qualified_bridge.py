import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).parent / "host_bundle"
sys.path.insert(0, str(BUNDLE))
spec = importlib.util.spec_from_file_location("qualified_bridge_under_test", Path(__file__).parent / "fixtures" / "merlin_bridge_base.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
wrapper_spec = importlib.util.spec_from_file_location("qualified_wrapper_under_test", BUNDLE / "qualified_relay.py")
wrapper = importlib.util.module_from_spec(wrapper_spec)
wrapper_spec.loader.exec_module(wrapper)
preserved_methods = {name: getattr(bridge.Studio, name) for name in ("request", "submit_research", "get_research", "get_chat", "cancel_chat")}
preserved_transport = bridge.relay_request
preserved_opener = bridge.build_opener
wrapper.install_qualification(bridge, wrapper.MODEL_QUALIFIER)
bridge.MODEL_QUALIFIER = wrapper.MODEL_QUALIFIER


class FakeStudio(bridge.Studio):
    def __init__(self):
        super().__init__(18771)
        self.calls = []

    def request(self, path, payload=None, **kwargs):
        self.calls.append((path, payload))
        if path == "/api/status":
            return {"ready": True, "plugin_text_chat": True, "research_queue": True,
                    "model": {"configured": True, "reachable": True}, "session_token": "fixture-only"}
        if path == "/api/settings":
            return {"settings": {"max_output_tokens": 384}}
        if path == "/api/research/jobs":
            return {"jobs": []}
        if path == "/api/plugin/chat":
            return {"run_id": "a" * 32}
        raise AssertionError("unexpected request")


class BridgeQualificationTests(unittest.TestCase):
    def test_existing_transport_research_and_retained_run_methods_are_preserved(self):
        self.assertIs(bridge.relay_request, preserved_transport)
        self.assertIs(bridge.build_opener, preserved_opener)
        for name, method in preserved_methods.items():
            self.assertIs(getattr(bridge.Studio, name), method)

    def test_status_adds_receipt_preserves_research_and_drops_private_status(self):
        studio = FakeStudio()
        with patch.object(bridge.MODEL_QUALIFIER, "qualify", return_value={"qualified": True}) as gate:
            status = studio.status()
        self.assertTrue(status["studio_ready"])
        self.assertTrue(status["literature_queue_ready"])
        self.assertEqual(status["model_qualification"], {"qualified": True})
        self.assertNotIn("session_token", status)
        gate.assert_called_once()
        self.assertFalse(any(path == "/api/plugin/chat" for path, _ in studio.calls))

    def test_failed_qualification_cannot_start_generation(self):
        studio = FakeStudio()
        with patch.object(bridge.MODEL_QUALIFIER, "qualify", return_value={"qualified": False}):
            with self.assertRaisesRegex(bridge.BridgeError, "qualified runtime profile"):
                studio.start_chat({"message": "Synthetic test"})
        self.assertFalse(any(path == "/api/plugin/chat" for path, _ in studio.calls))

    def test_qualified_chat_is_submitted_once_after_fresh_check(self):
        studio = FakeStudio()
        with patch.object(bridge.MODEL_QUALIFIER, "qualify", return_value={"qualified": True}) as gate:
            receipt = studio.start_chat({"message": "Synthetic test", "conversation_id": "b" * 32})
        self.assertEqual(receipt, {"run_id": "a" * 32})
        self.assertEqual([path for path, _ in studio.calls], ["/api/status", "/api/settings", "/api/plugin/chat"])
        self.assertEqual(studio.calls[-1][1], {"message": "Synthetic test", "conversation_id": "b" * 32})
        self.assertEqual(gate.call_args.kwargs["budget_seconds"], 6.0)

    def test_invalid_messages_do_not_collect_or_generate(self):
        studio = FakeStudio()
        for message in ("", "/shell no", "x" * 8001):
            with self.assertRaises(bridge.BridgeError):
                studio.start_chat({"message": message})
        self.assertEqual(studio.calls, [])

if __name__ == "__main__":
    unittest.main()
