"""Add measured text-model qualification while preserving the installed relay.

The existing browser relay, imported bridge, Titan Python environment, transport
headers, pairing file and all original commands remain in use. This module does
not replace media tools or claim Titan qualification.
"""
import hashlib
import importlib.util
from pathlib import Path
import sys

from model_qualification import ModelQualifier

BROWSER_RELAY = Path('/opt/merlin-production-studio/browser_relay.py')
BROWSER_SHA256 = '2a8c5a0c896ef7fba4245aca0df6750af74bec9213efe6d6bb76f34a70028d7c'
BASE_BRIDGE = Path('/opt/merlin-production-studio/releases/a8619e645b42bdfef18dc2537ac8a3919d91ca0c/merlin_bridge.py')
BASE_SHA256 = '3c2e1c11c4cf6ddf0952c89048834cc8aa0b502dfbf823e544deca25f51122c7'
MODEL_QUALIFIER = ModelQualifier(runtime_license_verified=True)
_current_bridge = None


def install_qualification(bridge, qualifier):
    """Decorate the existing class without replacing its transport or methods."""
    original_status = bridge.Studio.status
    original_start = bridge.Studio.start_chat

    def qualification(studio, budget_seconds):
        try:
            detail = studio.request('/api/status')
            settings = studio.request('/api/settings')
        except bridge.BridgeError:
            return qualifier.qualify({}, {}, budget_seconds=budget_seconds)
        return qualifier.qualify(detail, settings, budget_seconds=budget_seconds)

    def status(studio):
        result = original_status(studio)
        result['model_qualification'] = qualification(studio, 3.0)
        return result

    def start_chat(studio, args):
        message = args.get('message')
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 8000 or message.lstrip().startswith('/'):
            raise bridge.BridgeError('Enter a text-model prompt of 1–8000 characters.')
        if qualification(studio, 6.0).get('qualified') is not True:
            raise bridge.BridgeError('The local model does not currently match its qualified runtime profile.')
        return original_start(studio, args)

    bridge.Studio.status = status
    bridge.Studio.start_chat = start_chat
    return bridge


def _verify_source(path, expected, maximum):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        raise RuntimeError('Existing relay source identity is unavailable.')
    with path.open('rb') as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum or hashlib.sha256(raw).hexdigest() != expected:
        raise RuntimeError('Existing relay source identity changed.')


def load_current_bridge():
    global _current_bridge
    if _current_bridge is not None:
        return _current_bridge
    _verify_source(BROWSER_RELAY, BROWSER_SHA256, 4096)
    _verify_source(BASE_BRIDGE, BASE_SHA256, 65536)
    # Use the exact pre-existing release even in the read-only preflight, where
    # systemd's PYTHONPATH is not inherited by the diagnostic subprocess.
    sys.path.insert(0, str(BASE_BRIDGE.parent))
    spec = importlib.util.spec_from_file_location('merlin_existing_browser_relay', BROWSER_RELAY)
    wrapper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper)
    bridge = wrapper.merlin_bridge
    if Path(bridge.__file__).resolve() != BASE_BRIDGE or not callable(getattr(bridge, 'main', None)):
        raise RuntimeError('Existing relay import did not match its pinned release.')
    _current_bridge = install_qualification(bridge, MODEL_QUALIFIER)
    return _current_bridge


def make_studio(port=18771):
    return load_current_bridge().Studio(port)


if __name__ == '__main__':
    load_current_bridge().main()
