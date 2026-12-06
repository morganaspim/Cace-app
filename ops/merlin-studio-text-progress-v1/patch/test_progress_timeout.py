"""Synthetic timeout regressions; no real model, remote endpoint, or services."""
import contextlib
import http.client
import importlib.util
import json
from pathlib import Path
import re
import socket
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('progress_model', ROOT / 'model.py')
model = importlib.util.module_from_spec(spec)
spec.loader.exec_module(model)
SETTINGS = {'model_url': 'http://127.0.0.1:8080/v1/chat/completions', 'model_id': 'synthetic',
            'model_timeout_seconds': 120, 'max_output_tokens': 2048, 'tool_compatibility': 'native'}
MESSAGES = [{'role': 'user', 'content': 'Public synthetic timeout fixture.'}]


def event(delta, finish=None):
    return ('data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta,
                                               'finish_reason': finish}]}) + '\n\n').encode()


DONE = event({}, 'stop') + b'data: [DONE]\n\n'
USAGE = b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n'


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class InertWorker:
    def __init__(self, *args, **kwargs):
        self.daemon = False

    def start(self):
        pass

    def cancel(self):
        pass

    def join(self, timeout=None):
        pass


class ScriptedHTTP:
    """Deterministic accepted bytes and elapsed time, with no actual sockets."""
    def __init__(self, clock, script):
        self.clock, self.script = clock, list(script)
        self.connects = self.requests = self.closes = 0
        self.socket_timeout = None
        self.auto_open = 1
        self.sock = self
        self.status = 200
        self.payload = None

    def factory(self, host, port, timeout):
        self.timeout = timeout
        return self

    def connect(self):
        self.connects += 1

    def request(self, method, path, body, headers):
        self.requests += 1
        self.payload = json.loads(body)
        assert self.auto_open == 0

    def getresponse(self):
        return self

    def getheaders(self):
        return [('Content-Type', 'text/event-stream')]

    def isclosed(self):
        return False

    def settimeout(self, value):
        self.socket_timeout = value

    def read1(self, size):
        if not self.script:
            return b''
        delay, raw = self.script.pop(0)
        self.clock.now += delay
        if delay > self.socket_timeout:
            raise socket.timeout('synthetic socket timeout')
        assert len(raw) <= size
        return raw

    def shutdown(self, how):
        pass

    def close(self):
        self.closes += 1


@contextlib.contextmanager
def scripted(script):
    clock = Clock()
    fixture = ScriptedHTTP(clock, script)
    workers = types.SimpleNamespace(Event=threading.Event, Lock=threading.Lock,
                                    Timer=InertWorker, Thread=InertWorker)
    with patch.object(model, 'time', clock), patch.object(model, 'threading', workers), \
            patch.object(model.http.client, 'HTTPConnection', fixture.factory):
        yield fixture, clock


class SocketHTTP:
    """Socketpair HTTP/SSE fixture exercises actual reads and watcher closure."""
    def __init__(self, script):
        self.client, self.peer = socket.socketpair()
        self.script = script
        self.stop = threading.Event()
        self.peer_observed_close = threading.Event()
        self.connects = self.requests = 0
        self.auto_open = 1
        self.sock = self.client
        self.writer = threading.Thread(target=self.write, daemon=True, name='synthetic-sse-writer')

    def factory(self, host, port, timeout):
        self.timeout = timeout
        return self

    def connect(self):
        self.connects += 1
        self.client.settimeout(self.timeout)
        self.writer.start()

    def request(self, method, path, body, headers):
        self.requests += 1
        assert self.auto_open == 0

    def getresponse(self):
        response = http.client.HTTPResponse(self.client)
        response.begin()
        return response

    def write(self):
        try:
            self.peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n')
            for delay, raw in self.script:
                if self.stop.wait(delay):
                    return
                self.peer.sendall(raw)
            self.peer.settimeout(2)
            if self.peer.recv(1) == b'':
                self.peer_observed_close.set()
        except (BrokenPipeError, ConnectionResetError):
            self.peer_observed_close.set()
        except OSError:
            pass

    def close(self):
        self.client.close()

    def cleanup(self):
        self.stop.set()
        self.client.close()
        self.peer.close()
        self.writer.join(timeout=1)


class ProgressTimeoutTests(unittest.TestCase):
    def stream(self, fixture, *, progress=True, timeout=.1, cancelled=lambda: False):
        received = []
        local = model.LocalModel(dict(SETTINGS))
        call = local.stream_text_only if progress else local.stream
        reply = call(MESSAGES, [], on_delta=received.append, cancelled=cancelled, timeout=timeout)
        return reply, received

    def test_meaningful_progress_completes_beyond_original_window(self):
        script = [(.08, event({'content': ch})) for ch in 'abcd'] + [(.04, DONE)]
        with scripted(script) as (fixture, clock):
            reply, received = self.stream(fixture)
            self.assertEqual(reply['content'], 'abcd')
            self.assertEqual(received, list('abcd'))
            self.assertGreater(clock.now, .3)
            self.assertEqual(fixture.payload['max_tokens'], 384)
            self.assertEqual((fixture.connects, fixture.requests), (1, 1))
            self.assertGreater(fixture.closes, 0)

    def test_ordinary_stream_keeps_total_deadline_despite_progress(self):
        with scripted([(.08, event({'content': 'a'})), (.08, event({'content': 'b'})), (.01, DONE)]) as (fixture, _):
            with self.assertRaisesRegex(model.ModelError, 'total response deadline'):
                self.stream(fixture, progress=False)
            self.assertEqual((fixture.connects, fixture.requests), (1, 1))
            self.assertEqual(fixture.payload['max_tokens'], 2048)

    def test_no_progress_times_out_and_does_not_resubmit(self):
        with scripted([(.11, event({'content': 'too late'}))]) as (fixture, _):
            with self.assertRaisesRegex(model.ModelError, 'inactivity deadline'):
                self.stream(fixture)
            self.assertEqual((fixture.connects, fixture.requests), (1, 1))
            self.assertGreater(fixture.closes, 0)

    def test_cancellation_during_connect_prevents_first_submission(self):
        cancelled = threading.Event()
        with scripted([]) as (fixture, _):
            original_connect = fixture.connect
            def cancel_on_connect():
                original_connect()
                cancelled.set()
            fixture.connect = cancel_on_connect
            with self.assertRaises(InterruptedError):
                self.stream(fixture, cancelled=cancelled.is_set)
            self.assertEqual((fixture.connects, fixture.requests), (1, 0))
            self.assertGreater(fixture.closes, 0)

    def test_whitespace_role_usage_and_heartbeats_do_not_extend(self):
        for label, raw in [('whitespace', event({'content': ' \n\t'})),
                           ('role', event({'role': 'assistant'})), ('usage', USAGE),
                           ('heartbeat', b': keepalive\n\n')]:
            with self.subTest(label=label), scripted([(.04, raw)] * 4 + [(.01, DONE)]) as (fixture, _):
                with self.assertRaisesRegex(model.ModelError, 'inactivity deadline'):
                    self.stream(fixture)
                self.assertEqual(fixture.requests, 1)

    def test_whitespace_after_real_text_cannot_keep_stream_alive(self):
        sequence = [(.04, event({'content': 'start'}))] + [(.04, event({'content': ' '}))] * 4
        with scripted(sequence) as (fixture, _):
            with self.assertRaisesRegex(model.ModelError, 'inactivity deadline'):
                self.stream(fixture)

    def test_only_fully_accepted_text_frames_earn_progress(self):
        stream = model._ChatStream(lambda _: None)
        with self.assertRaisesRegex(model.ModelError, 'invalid chat stream'):
            stream.feed(event({'content': 'text'}, 'invalid-reason'))
        self.assertEqual(stream.text_progress_count, 0)
        with scripted([(.02, b'data: {broken}\n\n')]) as (fixture, _):
            with self.assertRaisesRegex(model.ModelError, 'invalid chat stream'):
                self.stream(fixture)
            self.assertEqual(fixture.requests, 1)

    def test_byte_frame_event_and_content_budgets_remain(self):
        self.assertEqual((model.MAX_MODEL_BYTES, model.MAX_STREAM_FRAME_BYTES, model.MAX_STREAM_FRAMES),
                         (2 * 1024 * 1024, 256 * 1024, 8192))
        for raw, expected in [(b'data: ' + b'x' * (256 * 1024), 'frame exceeded'),
                              (event({'content': 'x' * 65537}), 'invalid chat stream')]:
            with self.subTest(expected=expected), self.assertRaisesRegex(model.ModelError, expected):
                model._ChatStream(lambda _: None).feed(raw)
        stream = model._ChatStream(lambda _: None)
        with self.assertRaisesRegex(model.ModelError, 'event budget'):
            for _ in range(8193):
                stream.feed(USAGE)

    def test_token_cap_only_applies_to_text_only_and_never_exposes_tools(self):
        payloads = []
        def transport(method, path, payload, timeout):
            payloads.append(payload)
            return {'choices': [{'message': {'content': 'fixture'}}]}
        local = model.LocalModel(dict(SETTINGS), transport)
        local.complete(MESSAGES, [], timeout=120)
        local.stream(MESSAGES, [], on_delta=lambda _: None, cancelled=lambda: False, timeout=120)
        local.stream_text_only(MESSAGES, [], on_delta=lambda _: None, cancelled=lambda: False, timeout=120)
        self.assertEqual([p['max_tokens'] for p in payloads], [2048, 2048, 384])
        self.assertTrue(all('tools' not in p for p in payloads))
        with self.assertRaisesRegex(model.ModelError, 'cannot expose tools'):
            local.stream_text_only(MESSAGES, [{'function': {'name': 'write_file'}}],
                                   on_delta=lambda _: None, cancelled=lambda: False)
        with self.assertRaisesRegex(model.ModelError, 'configured deadline'):
            local.stream_text_only(MESSAGES, [], on_delta=lambda _: None, cancelled=lambda: False, timeout=121)
        self.assertEqual(len(payloads), 3)

    def test_real_watcher_tracks_extended_deadline_over_actual_socket(self):
        fixture = SocketHTTP([(.09, event({'content': ch})) for ch in 'abcd'] + [(.04, DONE)])
        self.addCleanup(fixture.cleanup)
        begin = time.monotonic()
        with patch.object(model.http.client, 'HTTPConnection', fixture.factory):
            reply, _ = self.stream(fixture, timeout=.3)
        self.assertEqual(reply['content'], 'abcd')
        self.assertGreater(time.monotonic() - begin, .3)
        self.assertTrue(fixture.peer_observed_close.wait(.5))
        self.assertEqual((fixture.connects, fixture.requests), (1, 1))

    def test_silent_socket_is_closed_at_inactivity_limit(self):
        fixture = SocketHTTP([])
        self.addCleanup(fixture.cleanup)
        begin = time.monotonic()
        with patch.object(model.http.client, 'HTTPConnection', fixture.factory):
            with self.assertRaisesRegex(model.ModelError, 'inactivity deadline'):
                self.stream(fixture, timeout=.1)
        self.assertLess(time.monotonic() - begin, 1)
        self.assertTrue(fixture.peer_observed_close.wait(.5))
        self.assertEqual(fixture.requests, 1)

    def test_cancellation_closes_socket_and_never_resubmits(self):
        fixture = SocketHTTP([(0, event({'content': 'partial'}))])
        self.addCleanup(fixture.cleanup)
        cancelled = threading.Event()
        timer = threading.Timer(.08, cancelled.set)
        timer.start()
        self.addCleanup(timer.cancel)
        begin = time.monotonic()
        with patch.object(model.http.client, 'HTTPConnection', fixture.factory):
            with self.assertRaises(InterruptedError):
                self.stream(fixture, timeout=1, cancelled=cancelled.is_set)
        self.assertLess(time.monotonic() - begin, .8)
        self.assertTrue(fixture.peer_observed_close.wait(.5))
        self.assertEqual((fixture.connects, fixture.requests), (1, 1))
        self.assertFalse(any(t.name == 'merlin-model-progress' for t in threading.enumerate()))


def load_engine():
    """Load exact engine code; replace only unrelated filesystem/tool imports."""
    stubs = {
        'model': model,
        'lean_check': types.SimpleNamespace(FENCE=re.compile(r'```lean\n(.*?)\n```', re.S),
                                            MATH_PROMPT=re.compile(r'\bmathematical\b'),
                                            MODEL_INSTRUCTION='', LeanVerifier=object, arithmetic=lambda _: None),
        'storage': types.SimpleNamespace(Store=object, bounded_preview=lambda x, **_: x, identity=lambda x: x),
        'tools': types.SimpleNamespace(ToolSet=object),
        'science_policy': types.SimpleNamespace(SCIENTIFIC_POLICY='', SCIENTIFIC_POLICY_VERSION='fixture'),
        'resources': types.SimpleNamespace(resource_snapshot=lambda *_, **__: {})
    }
    spec = importlib.util.spec_from_file_location('progress_engine', ROOT / 'engine.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


engine = load_engine()


class MemoryStore:
    def __init__(self):
        self.events, self.finished = [], None

    def run(self, run_id):
        return {'conversation_id': 'conversation'}

    def conversation(self, conversation_id):
        return {'messages': [{'role': 'user', 'content': 'Describe the synthetic scene.'}]}

    def event(self, run_id, name, **values):
        self.events.append((name, values))

    def finish(self, run_id, content='', **values):
        self.finished = {'status': 'completed', 'content': content, **values}


class EngineProgressRouteTests(unittest.TestCase):
    def exercise(self, adapter, text_only, clock):
        app = object.__new__(engine.Application)
        app.store = MemoryStore()
        settings = {**SETTINGS, 'max_steps': 8}
        app.current_settings = lambda: dict(settings)
        app.model_factory = lambda _: adapter
        app.tools = lambda: types.SimpleNamespace(capabilities=lambda: {'browser': False},
            schemas=lambda: [{'function': {'name': 'write_file'}}])
        app.cancelled = lambda _: False
        app.slots = threading.BoundedSemaphore(1)
        app.slots.acquire()
        app.threads_lock, app.threads = threading.Lock(), {'run': object()}
        app.lean_calls = []
        def claim(text, timeout):
            app.lean_calls.append((text, timeout))
            return {'status': 'unavailable'}
        app.lean = types.SimpleNamespace(claim=claim)
        with patch.object(engine, 'time', clock):
            app._work('run', 'Describe the synthetic scene.', text_only=text_only)
        self.assertEqual(app.threads, {})
        return app

    def test_text_only_has_one_response_no_180_second_limit_and_no_tools(self):
        clock = Clock()
        class Adapter:
            calls = 0
            def stream_text_only(self, messages, tools, *, on_delta, cancelled, timeout):
                self.calls += 1
                self.tools, self.timeout = tools, timeout
                clock.now = 241
                on_delta('finished')
                return {'content': 'finished', 'tool_calls': []}
            def stream(self, *args, **kwargs):
                raise AssertionError('Wrong route')
        adapter = Adapter()
        app = self.exercise(adapter, True, clock)
        self.assertEqual(app.store.finished['status'], 'completed')
        self.assertEqual((adapter.calls, adapter.tools, adapter.timeout), (1, [], 120.0))

    def test_non_text_work_budget_is_unchanged(self):
        clock = Clock()
        class Adapter:
            def stream(self, messages, tools, *, on_delta, cancelled, timeout):
                clock.now = 181
                return {'content': 'too late', 'tool_calls': []}
        app = self.exercise(Adapter(), False, clock)
        self.assertEqual(app.store.finished['status'], 'failed')
        self.assertIn('work budget expired', app.store.finished['error'])

    def test_legacy_stream_and_complete_adapters_keep_original_signatures(self):
        for method in ['stream', 'complete']:
            clock = Clock()
            class Adapter:
                pass
            def complete(self, messages, tools, *, timeout):
                clock.now = 241
                return {'content': 'legacy reply', 'tool_calls': []}
            def stream(self, messages, tools, *, on_delta, cancelled, timeout):
                return complete(self, messages, tools, timeout=timeout)
            setattr(Adapter, method, stream if method == 'stream' else complete)
            with self.subTest(method=method):
                app = self.exercise(Adapter(), True, clock)
                self.assertEqual(app.store.finished['status'], 'completed')

    def test_text_only_tool_call_is_rejected_before_execution(self):
        clock = Clock()
        class Adapter:
            def complete(self, messages, tools, *, timeout):
                return {'content': '', 'tool_calls': [{'id': 'x', 'function': {'name': 'write_file'}}]}
        app = self.exercise(Adapter(), True, clock)
        self.assertEqual(app.store.finished['status'], 'failed')
        self.assertIn('tool request in text-only', app.store.finished['error'])
        self.assertFalse(any(name == 'tool_started' for name, _ in app.store.events))

    def test_postresponse_lean_check_keeps_separate_eight_second_budget(self):
        clock = Clock()
        class Adapter:
            def complete(self, messages, tools, *, timeout):
                clock.now = 241
                return {'content': '```lean\nTrue\n```', 'tool_calls': []}
        app = self.exercise(Adapter(), True, clock)
        self.assertEqual(app.store.finished['status'], 'completed')
        self.assertEqual(app.lean_calls, [('True', 8)])


if __name__ == '__main__':
    unittest.main()
