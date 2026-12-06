#!/usr/bin/env python3
"""Install the reviewed text-progress source patch, restarting only idle Studio.

This installer never submits or cancels work, reads pairing/model configuration,
copies runtime state, or restarts the relay, model provider, or literature worker.
It preserves the actual running interpreter spelling and server arguments. The
only service edit is its exclusively created drop-in; rollback checks ownership
and content before deleting that drop-in. Failure output contains fixed codes.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time


STUDIO = "merlin-production-studio.service"
PRESERVED = (
    "merlin-production-relay.service",
    "merlin-model-provider.service",
    "merlin-production-literature.service",
)
UPSTREAM = "7c4854d574dcf875e495cd32a16c4be62ff41fb6"
BASE = Path("/opt/merlin-production-studio/releases") / UPSTREAM
SERVER_REL = Path("portable/merlin_studio/server.py")
PATCH_REL = {name: Path("portable/merlin_studio") / name for name in ("engine.py", "model.py")}
BASE_SHA = {
    "server.py": "4703da6f7668419d8ab96f8a406b8d0a8b630e44da8926451b132de6c53ee15e",
    "engine.py": "8b6491e9b9589bad44b072d80a6c7a94f6843c4028500cffbcfd9e1a1e49ba3b",
    "model.py": "21c6e168e0ad5352bb40e8df21571b778c8529c842a433ff7f502588d0ec6557",
}
PATCH_SHA = {
    "engine.py": "7ed4cfd7af226d21303800ebbbc9e7f52f27a3f794f0fe4ad4dc02cc05956a6d",
    "model.py": "251f034559111c979f5b64f4426d06ebfa510b5f2f2dc466197169f3794cd0c8",
}
PYTHON_SHA = "f53c112756a06959fd532fa70e3108f89b90550c71f5c1afc26f8985c772a121"
PYTHON_BYTES = 22131576
STATE = Path("/var/lib/merlin-production-studio/studio")
RESEARCH = STATE / "literature"
PORT = 18771
INSTALL_ROOT = Path("/opt/merlin-production-studio/progress-releases")
DROPIN_DIR = Path("/etc/systemd/system/merlin-production-studio.service.d")
DROPIN = DROPIN_DIR / "zz-qualified-text-progress.conf"
LOCK_FILE = Path("/run/lock/merlin-studio-text-progress.lock")
PROC = Path("/proc")
MAX_TREE_BYTES = 64 * 1024 * 1024
MAX_TREE_FILES = 10000
SOURCE_DIRS = (Path("portable/merlin_studio"), Path("python"))
# Canonical Git tree at UPSTREAM, retrieved read-only from the repository API.
# Only these 140 source blobs (2,025,115 bytes) may enter the new release.
# models/README.md is documentation; no model, settings, credentials or state
# file appears in this allowlist. Deployment performs no network source fetch.
SOURCE_BLOBS = {
    "portable/merlin_studio/MODEL_SETUP.md": ("f039c7225409163cfb4416dede73c2c23e62bb31", 10499, "100644"),
    "portable/merlin_studio/README.md": ("392671e3f0b547f569e6b05a437b77a4bed1a02b", 13466, "100644"),
    "portable/merlin_studio/START.bat": ("1ba59334150c3ea45328ee2d83c9abb12d059195", 1117, "100644"),
    "portable/merlin_studio/START.command": ("d651dbc33102f2aee65c131ca305a656cf00074d", 124, "100755"),
    "portable/merlin_studio/START.sh": ("4a2526d637b89b17fe7387c36aee6b49a9a33da5", 2220, "100755"),
    "portable/merlin_studio/airllm_sidecar.py": ("18399011ed62e88c8ba4b7f86c7d09a086157086", 9695, "100644"),
    "portable/merlin_studio/bin/README.md": ("89e9a29b3f09684cf5afea10177ce43e36906ff5", 1081, "100644"),
    "portable/merlin_studio/browser_bridge.py": ("ab20c2ba39579d3231cb55a66ec90c32dc3ebd53", 15024, "100644"),
    "portable/merlin_studio/engine.py": ("ade58676e2fd02cf8167d3e037a341c14a36bd8e", 29176, "100644"),
    "portable/merlin_studio/lean_check.py": ("a030e9063d3375b2562033ba86666ff71a54e11d", 9662, "100644"),
    "portable/merlin_studio/linux_preflight.py": ("b40a469e8008da1248157f19ccde09b0fd75d3ee", 13608, "100644"),
    "portable/merlin_studio/merlin_claim.lean": ("1dbde572a4e8b3f03bed1a003a4546ffc457608b", 469, "100644"),
    "portable/merlin_studio/model.py": ("9d34543f08e94a51baa6de18828ec1270698b763", 27169, "100644"),
    "portable/merlin_studio/models/README.md": ("ae60a63c45a3e7c7b1c04cd53311c8c93a00de0a", 1320, "100644"),
    "portable/merlin_studio/public_web.py": ("390734531c977c478b99f0aba34714536ad7dcef", 19805, "100644"),
    "portable/merlin_studio/research_queue.py": ("ecfdfb2d2cb5ee4a90fbced9e9c122cb5ccdb032", 6014, "100644"),
    "portable/merlin_studio/resources.py": ("a911641d7c7c7fd4153573e6285693f252f56850", 6188, "100644"),
    "portable/merlin_studio/science_policy.py": ("808c5d5c8adab44ecad753174a909d0c96eb5633", 1573, "100644"),
    "portable/merlin_studio/second_brain.py": ("dc244cd9dd6196e9061126271eef074c9db51505", 8491, "100644"),
    "portable/merlin_studio/server.py": ("2ef232a0e73506c6259a803ec1a335090b8293f0", 20864, "100644"),
    "portable/merlin_studio/storage.py": ("097d8186fba09de2a393ee221043cf7642eb5599", 15369, "100644"),
    "portable/merlin_studio/tests/test_lean_verification.py": ("c58977a778cc88fb3ddb7178d1598954ad957249", 4429, "100644"),
    "portable/merlin_studio/tests/test_studio.py": ("9bc4e046ebea57e1237b329aad47f140ff703bf6", 38514, "100644"),
    "portable/merlin_studio/tools.py": ("c4da3b66b54c5903be6ddd96c49eea419641497a", 16271, "100644"),
    "portable/merlin_studio/web/index.html": ("1a943a0fd594d33a047028457b21533ff8f1fbb9", 113624, "100644"),
    "portable/merlin_studio/web/second-brain.html": ("3a9a163979c52a64aaae811810145ffa703f3a19", 9910, "100644"),
    "portable/merlin_studio/worker.py": ("f87fa6fd6c6b4d1b80afaec781841318211e8345", 777, "100644"),
    "portable/merlin_studio/zai_bridge.py": ("c07290dd46599a1e5c95e96f2dde11ad329ab543", 10174, "100644"),
    "python/dot_ai_os/__init__.py": ("78666698d33f10703883542945526d931ad578c0", 103, "100644"),
    "python/dot_ai_os/bridge.py": ("2f2d13d0368ec0eeca98545a38f74c924f8bd49f", 23013, "100644"),
    "python/dot_ai_os/dual_coder.py": ("3f292cf4fe0f2195f25507af6dc8bcf51077149e", 34506, "100644"),
    "python/dot_ai_os/fixed_solver_worker.py": ("a9a3f6619f6689879e6d1df8a0d0c841627f97ca", 4236, "100644"),
    "python/dot_ai_os/job_inbox.py": ("61e6a4b8186df4e52ba781fbf6eed3cfcf2edece", 14758, "100644"),
    "python/dot_ai_os/local_research.py": ("916ffa093e3648d2b092b265a57193d26d377f47", 45784, "100644"),
    "python/dot_ai_os/math_lenses.py": ("3173df34c930578cba6eee631a5fda26bccbcead", 6932, "100644"),
    "python/dot_ai_os/private_runtime.py": ("89729259c8c824728d8bd3894f09d29f4b940833", 24381, "100644"),
    "python/dot_ai_os/research_protocol.py": ("8a7db9e9e3b255b602acacd7435942276fe9e429", 49950, "100644"),
    "python/dot_ai_os/research_tools.py": ("a04514e96a14edb959afc07f8e66d86679bf908f", 1072, "100644"),
    "python/dot_ai_os/simulation_research.py": ("de65b7613d464b8a76f44c0c4fcb9e96535865d2", 20654, "100644"),
    "python/experimental_fault_advisory.py": ("426d2ee328fb40dc7a68cf4e43fc825b34bae0f5", 1197, "100644"),
    "python/experimental_self_healing.py": ("48480832a8ee64788ccc572e7481252d792565e0", 10126, "100644"),
    "python/merlin/__init__.py": ("0ad35f52071fb1537c1ffcb918a9a7148b411661", 275, "100644"),
    "python/merlin/academic_source_store.py": ("600c4a66109cf69742da663d3bef85976e28e5b5", 9931, "100644"),
    "python/merlin/app.py": ("9757dc83c0d19357f5b146e3f817e8d7aa808c69", 133536, "100644"),
    "python/merlin/artifact_ref.py": ("aa3ce66edc8286668f4a01a0ee5e3f4c61fa0fd3", 2542, "100644"),
    "python/merlin/bounded_research_loop.py": ("4e13fec7e5da170f0f0b7c79c472343b0153a8ec", 12034, "100644"),
    "python/merlin/branch_registry.py": ("a5bb39e857a407c04812a12d1d3349b4ac42f939", 22674, "100644"),
    "python/merlin/branch_research.py": ("120dfcb9a607281e24a141eb5dd87f90d7d5f80b", 7372, "100644"),
    "python/merlin/branch_task_recovery.py": ("0b343a019cc6f829fbdfb5703eb93043d10d46f1", 15798, "100644"),
    "python/merlin/browser_client.py": ("5af4bd8807b972565fe8fcd3440c651e63d43ba7", 3218, "100644"),
    "python/merlin/browser_egress.py": ("08d9fb0080942a0ee346c80f1c3605029daa794c", 16013, "100644"),
    "python/merlin/browser_ingest.py": ("688334659bd1b87f9967a62082be419c0aee81f9", 20341, "100644"),
    "python/merlin/browser_policy.py": ("a346be5c7b6c18721eb1239af1399c2a85678805", 6300, "100644"),
    "python/merlin/browser_research_handoff.py": ("1b0d4d026f781741d5f46f5d7ceff89df380c9a1", 34674, "100644"),
    "python/merlin/browser_service.py": ("3c772a2f130d3daf930a874e80f12c8f15678835", 20782, "100644"),
    "python/merlin/build_admission.py": ("e9ad34dcfe857569285f797a530e2101e0fbd7f0", 32240, "100644"),
    "python/merlin/build_loop.py": ("1190a198f32807fd6d8ee10900acdb40ec5f9e6c", 21325, "100644"),
    "python/merlin/cace_adapter.py": ("a0626eea1783484c877e5ad66d865381194bcdfd", 21101, "100644"),
    "python/merlin/cace_attestation.py": ("c85580a3a4bf9aca00b11cb6b518d5aded44993e", 9709, "100644"),
    "python/merlin/capability_registry.py": ("8e623bde76bac5ade5591cd49b5b993cf9790f3e", 6610, "100644"),
    "python/merlin/council.py": ("5bac74770d1512c2bf05022c62a335d4914ed25b", 10450, "100644"),
    "python/merlin/council_runtime.py": ("a3400fe0b6aeb9901db89bd8c7fe811e7031aff4", 7290, "100644"),
    "python/merlin/engineering/__init__.py": ("e69de29bb2d1d6434b8b29ae775ad8c2e48c5391", 0, "100644"),
    "python/merlin/engineering/geometry.py": ("fccfab900fe325ee7b5c35363e745dfda694ddcb", 5282, "100644"),
    "python/merlin/engineering/netlist.py": ("8ffdb001eb95692377ea9f729907ca691cdde3d5", 4987, "100644"),
    "python/merlin/engineering_ir.py": ("0eadcdb5c240486ec7dcc336ba4f3d82752d6d04", 14586, "100644"),
    "python/merlin/event_outbox.py": ("14cd094db04d1a31d050129eb31b5cbd793d5457", 16960, "100644"),
    "python/merlin/hermes_claim_routing.py": ("c803112a2d066f53067109e00e3ac8061e615376", 2914, "100644"),
    "python/merlin/hermes_outbox.py": ("36c816e896d94be4d5ce581006c52504828a4ddd", 2178, "100644"),
    "python/merlin/hermes_process.py": ("fab0efbdd0ead95b5a6bda0ddccfc51ddf199092", 2151, "100644"),
    "python/merlin/hermes_proof_orchestrator.py": ("32e42b3102ba70455bf884906c13dd47494b6cbb", 4185, "100644"),
    "python/merlin/hermes_stage_handlers.py": ("ee0da8e6d6072805a7130e395690ba2adc605f1a", 39079, "100644"),
    "python/merlin/hermes_stage_journal.py": ("abe028f0510a8a2f3232ebfbd451fd0291abe41e", 6912, "100644"),
    "python/merlin/hermes_systemd.py": ("9a001e7d062cb7f884940cfd126af3863be0ed0e", 13044, "100644"),
    "python/merlin/hermes_worker.py": ("c55338378899ffbda220c92d88c9882e11ba8868", 19892, "100644"),
    "python/merlin/hud_activity.py": ("14337b34cceec35168b8cff44fd70e1439dfb7c3", 8115, "100644"),
    "python/merlin/hud_http.py": ("1cf1983441b5d70c94fe43b2d06112e947364bb6", 12617, "100644"),
    "python/merlin/hud_objects.py": ("140f660829e26b2b4948f8b1d0fca136ae0b6b95", 3814, "100644"),
    "python/merlin/hud_runtime.py": ("2f58388a39788e55380bad92bd18f28c6890b5a1", 4590, "100644"),
    "python/merlin/hypothesis_ledger.py": ("989b87bb4c12722f5a354a06c92dc995f338676a", 10627, "100644"),
    "python/merlin/identity.py": ("03be7ac244c4b45d51f52a5218980f2c6344e177", 15104, "100644"),
    "python/merlin/ideonomy.py": ("1e07153af43312b973598f58e518c80bab42fb8e", 31124, "100644"),
    "python/merlin/intent_compiler.py": ("900ef2ae62867f22897c449fae0eaa664d2ff107", 5384, "100644"),
    "python/merlin/interaction_learning.py": ("2c9a9e4bf3888f9c2b9e97a810361a779e3121b2", 15978, "100644"),
    "python/merlin/knowledge_compression.py": ("ff82ef778026ac82583787e0b336356162ad7227", 10396, "100644"),
    "python/merlin/knowledge_graph.py": ("2d0490e2635bdff703729d043d44c71856d3b509", 7746, "100644"),
    "python/merlin/knowledge_reconstruction.py": ("9f74cdcc20465b85a46f2de27dde28867a6bd825", 10257, "100644"),
    "python/merlin/learner_model.py": ("9a7440f6de94d0a2c6c130b63408031569683714", 31480, "100644"),
    "python/merlin/learning_evidence.py": ("b3dcdca59215e200c28b13a3827015abf2cbad04", 17009, "100644"),
    "python/merlin/learning_evidence_eval.py": ("8d4675f40e317882bb55638852105dca622e0148", 17957, "100644"),
    "python/merlin/learning_lab_bridge.py": ("d4a9eeacf22a2b26a1567a09f9afe82d62b922ee", 16179, "100644"),
    "python/merlin/learning_platform.py": ("dd1cc66091fb1d1977f6f8014a785da3398c476a", 53342, "100644"),
    "python/merlin/learning_research_api.py": ("0d6c68eddb83e78010825c1a318f6e2935ca76bc", 10823, "100644"),
    "python/merlin/learning_research_config.py": ("006aae08abe8fc125ca696093acdd2088f472f69", 4900, "100644"),
    "python/merlin/learning_titan_course.py": ("12cc4bed3de2939087ecb431f8da6b6b4046bdd1", 15845, "100644"),
    "python/merlin/linear_simulation.py": ("7d7b6523c61c9b5f9bae0faf05b38f9256348d1f", 5220, "100644"),
    "python/merlin/logos_review.py": ("e423743bb687ded67b502b56131899ed9f2725c7", 24603, "100644"),
    "python/merlin/mamba_complex_state_reference.py": ("82663b414074b6117e6d9fd2169ce3a90af513f3", 3389, "100644"),
    "python/merlin/math_algebra_functions_course.py": ("6bfa976beca451899994c06d195db05f65839ccd", 1005, "100644"),
    "python/merlin/math_calculus_probability_course.py": ("47c84b89e6982c9e1a700271ad84ff2083b0758f", 1063, "100644"),
    "python/merlin/math_foundations_course.py": ("923b90d0fb91a8655e25fa1fe74ef87c512a1f7b", 15400, "100644"),
    "python/merlin/math_logic_discrete_course.py": ("015aa1e11d6f88411f24c373e81cae61f4cc5c4f", 10938, "100644"),
    "python/merlin/math_numerical_scientific_computing_course.py": ("fd7c8cdf32098a7ac99d51385bb07ce9e1aeab85", 1126, "100644"),
    "python/merlin/math_transfer.py": ("f5378064e94eb681720be5cd6106d53f832a0a08", 10305, "100644"),
    "python/merlin/memory_vault.py": ("b7ccbe859f00196a0d7bef26e296964df6d645a0", 6527, "100644"),
    "python/merlin/ngspice_engine.py": ("3cfa717799657bdcb74636d45ee418c0bd67208d", 7220, "100644"),
    "python/merlin/obsidian_fts5.py": ("b0bb706846f59c2f4ea6eb0c3566bbbeff7bfb02", 4146, "100644"),
    "python/merlin/obsidian_promotion.py": ("8512b9dae40a5f74074296ef03e6450529d1f62a", 12423, "100644"),
    "python/merlin/obsidian_vault_bridge.py": ("ff65be4d731bb998271cf7ddfad0c508e47b2138", 13478, "100644"),
    "python/merlin/packet_process.py": ("d3967ab5dbed1cdd6b2242b1fad9eb03dc835183", 27114, "100644"),
    "python/merlin/paradox_preflight.py": ("12a651ea66483708fc7228bb6c9e3656105f8852", 6136, "100644"),
    "python/merlin/parallax_local_linear_reference.py": ("ad3b37265ad168eb015a0a5f393c8142ef6c36ee", 4288, "100644"),
    "python/merlin/parrondo.py": ("8e2c028fcfd0f41ac83a642603c7df8c3e922ff3", 4817, "100644"),
    "python/merlin/project_registry.py": ("4a6fe5498c3e5a5462e30f831571b80dba26fc13", 45240, "100644"),
    "python/merlin/prompt_contract.py": ("fcaf37afe9df94dbeaf4c56094d292093f544e0e", 26142, "100644"),
    "python/merlin/public_browser.py": ("c05e2299652698eb6b1003f71b15d8bfb8badd47", 29083, "100644"),
    "python/merlin/public_literature.py": ("f348990cdc1bcae7ec280e4d962c8a584a084a6b", 10234, "100644"),
    "python/merlin/registry_queries.py": ("85e101233910319e48abe5276529eb02446f4d87", 7498, "100644"),
    "python/merlin/research.py": ("8ea2fa7fca3bd1ea72014a7e95e43d4f3f1b78a8", 9132, "100644"),
    "python/merlin/research_curriculum.py": ("ee962ec09c0d50e11a33358c36676f568431ca4f", 16462, "100644"),
    "python/merlin/research_evidence.py": ("62dccdff4f27946f1b1b07e4f064e63c043a4b73", 8427, "100644"),
    "python/merlin/research_lifecycle.py": ("05ebbc40bd3b3fa47aff95d3facc38393742cd1c", 3072, "100644"),
    "python/merlin/review_context.py": ("cb1a3f3af897479e48a7fd5f42cf6b84bc79e88d", 12673, "100644"),
    "python/merlin/scientific_loop.py": ("43a69eb8891f96d65a815e0f091c2df505fa64e6", 18845, "100644"),
    "python/merlin/simulated_parallax_models.py": ("9f2e61d2f9e7f8e0270aa96cc0bb8e40b02ca44f", 4835, "100644"),
    "python/merlin/simulation.py": ("addffe1fe14849097e6809f03703a12b1dbead05", 10213, "100644"),
    "python/merlin/skeptical_scientist_policy.py": ("808c5d5c8adab44ecad753174a909d0c96eb5633", 1573, "100644"),
    "python/merlin/ssd_parallax_reference.py": ("b6f5150d49ffeafea09b4bc7ce7163c429d9a0f5", 15750, "100644"),
    "python/merlin/telemetry.py": ("5e05f0de306e9b55db81ebd26f8446e3fef35c8d", 7791, "100644"),
    "python/merlin/telemetry_graph.py": ("c8adecad0ad10cfb336db9bfc44ffbe1fea46e47", 2236, "100644"),
    "python/merlin/text_extractor.py": ("48f9925ae503c566c2f93878b35e3827846c5663", 9742, "100644"),
    "python/merlin/titan_crypto_lab.py": ("71ea80458a00d1b194075134f1d4fe33271a187c", 9666, "100644"),
    "python/merlin/titan_protocol_model.py": ("16cc631e7430cbcd6318080d268091ea23fcf40d", 10848, "100644"),
    "python/merlin/virtual_repository.py": ("8e142fca2708cdd97fdc9f0b881612f059fa38af", 67831, "100644"),
    "python/merlin/virtual_repository_seed.py": ("51aebe00a5caca6da45a3e29ed83b31690e6e742", 6154, "100644"),
    "python/merlin/weight_binding.py": ("45e841a4882bf8f5815fd70bb6f65295da5409ca", 15856, "100644"),
    "python/merlin_release_gate.py": ("ec4191076244f149a0329d4b6c0216e2bf560005", 6311, "100644"),
    "python/merlin_research_browser.py": ("f564732b4ea54d2a301092e340e8ec2422fa56d1", 3747, "100644"),
    "python/orchestrator.py": ("453cfd5831cdb144dbc132b95ba9ce18cb24b726", 8184, "100644"),
    "python/runtime_supervisor.py": ("95c47d91283deefe823cd2db2fa9468b1e5d7f89", 5355, "100644"),
}
SAFE_ARGUMENT = re.compile(r"[A-Za-z0-9_./:=,+@-]+\Z")


class Failure(Exception):
    pass


def require(condition, code):
    if not condition:
        raise Failure(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def command(args, timeout=15):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                check=False, timeout=timeout, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        raise Failure("COMMAND_UNAVAILABLE_OR_TIMED_OUT") from None
    require(result.returncode == 0, "COMMAND_FAILED")
    require(len(result.stdout) <= 65536, "COMMAND_OUTPUT_TOO_LARGE")
    return result.stdout


def property_of(unit, name):
    return command(["/usr/bin/systemctl", "show", unit, "-p", name, "--value"]).decode().strip()


def running_pid(unit):
    require(property_of(unit, "ActiveState") == "active", "SERVICE_NOT_ACTIVE")
    text = property_of(unit, "MainPID")
    require(text.isdecimal() and int(text) > 1, "SERVICE_PID_INVALID")
    return int(text)


def small_file(path, limit=MAX_TREE_BYTES, *, root_owned=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Failure("FILE_UNAVAILABLE_OR_SYMLINK") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "FILE_TYPE_OR_SIZE_INVALID")
        if root_owned:
            require(info.st_uid == 0 and not info.st_mode & 0o022 and info.st_nlink == 1,
                    "SOURCE_NOT_ROOT_CONTROLLED")
        data = stream.read(limit + 1)
    require(len(data) <= limit, "FILE_TOO_LARGE")
    return data


def root_directory(path, *, create=False):
    require(path.is_absolute() and ".." not in path.parts, "DIRECTORY_INVALID")
    if path.parent != path:
        root_directory(path.parent)
    if not path.exists():
        require(create and not path.is_symlink(), "DIRECTORY_MISSING_OR_SYMLINK")
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    require(not path.is_symlink(), "DIRECTORY_SYMLINK")
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "DIRECTORY_NOT_ROOT_CONTROLLED")
    require(info.st_mode & 0o005 == 0o005, "DIRECTORY_NOT_TRAVERSABLE")


@contextmanager
def deployment_lock():
    lock_directory()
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
            raise Failure("ANOTHER_STUDIO_PROGRESS_DEPLOYMENT_IS_ACTIVE") from None
        yield


def lock_directory():
    # /run/lock may legitimately be root-owned mode 1777. The sticky bit
    # protects our root-owned lock inode from other users' unlink/replace.
    root_directory(LOCK_FILE.parent.parent)
    info = LOCK_FILE.parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and (not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX),
            "DEPLOYMENT_LOCK_DIRECTORY_INVALID")


@contextmanager
def defer_interrupts():
    """Keep the exclusively created drop-in and its ownership record together."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def process_arguments(pid):
    try:
        with (PROC / str(pid) / "cmdline").open("rb") as stream:
            raw = stream.read(32769)
        require(0 < len(raw) <= 32768 and raw.endswith(b"\0"), "STUDIO_ARGUMENTS_INVALID")
        args = raw[:-1].decode("utf-8").split("\0")
    except (OSError, UnicodeError):
        raise Failure("STUDIO_ARGUMENTS_UNAVAILABLE") from None
    require(all(arg and SAFE_ARGUMENT.fullmatch(arg) for arg in args), "STUDIO_ARGUMENTS_UNSUPPORTED")
    return args


def verify_python(pid, launcher, expected=None):
    """Preserve argv[0], verifying its target against the actual proc executable."""
    require(Path(launcher).is_absolute(), "STUDIO_INTERPRETER_NOT_ABSOLUTE")
    try:
        executable = (PROC / str(pid) / "exe").resolve(strict=True)
        resolved_launcher = Path(launcher).resolve(strict=True)
    except OSError:
        raise Failure("STUDIO_INTERPRETER_UNAVAILABLE") from None
    require(resolved_launcher == executable, "STUDIO_INTERPRETER_TARGET_CHANGED")
    try:
        fd = os.open(resolved_launcher, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Failure("STUDIO_INTERPRETER_UNAVAILABLE") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size == PYTHON_BYTES
                and not info.st_mode & 0o022 and info.st_mode & 0o111,
                "STUDIO_INTERPRETER_MODE_OR_SIZE_CHANGED")
        binary = stream.read(PYTHON_BYTES + 1)
        current = os.fstat(stream.fileno())
    proc_info = (PROC / str(pid) / "exe").stat()
    require((info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode, info.st_size,
             info.st_mtime_ns, info.st_ctime_ns) ==
            (current.st_dev, current.st_ino, current.st_uid, current.st_gid, current.st_mode, current.st_size,
             current.st_mtime_ns, current.st_ctime_ns)
            and (current.st_dev, current.st_ino) == (proc_info.st_dev, proc_info.st_ino),
            "STUDIO_INTERPRETER_CHANGED_DURING_READ")
    require(len(binary) == PYTHON_BYTES and digest(binary) == PYTHON_SHA, "STUDIO_INTERPRETER_HASH_CHANGED")
    # This already-used pinned binary is not root-owned. Preserve and record its
    # existing owner instead of changing ownership or substituting an interpreter.
    identity = {"resolved_path": str(resolved_launcher), "device": info.st_dev, "inode": info.st_ino,
                "uid": info.st_uid, "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode),
                "bytes": info.st_size, "sha256": PYTHON_SHA,
                "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns}
    require(expected is None or identity == expected, "STUDIO_INTERPRETER_IDENTITY_CHANGED")
    return identity


def server_arguments(args, expected_server):
    require(args.count(str(expected_server)) == 1, "STUDIO_SERVER_LOCATION_CHANGED")
    index = args.index(str(expected_server))
    require(index >= 1 and all(flag in {"-B", "-u", "-s", "-S", "-E", "-I"}
                               for flag in args[1:index]), "STUDIO_INTERPRETER_FLAGS_UNSUPPORTED")
    values = {}
    flags = set()
    i = index + 1
    while i < len(args):
        arg = args[i]
        if arg in {"--open", "--second-brain-import"}:
            require(arg not in flags, "STUDIO_DUPLICATE_ARGUMENT")
            flags.add(arg)
            i += 1
            continue
        option, separator, value = arg.partition("=")
        require(option in {"--port", "--data-dir", "--research-dir", "--second-brain-vault"}
                and option not in values, "STUDIO_SERVER_ARGUMENT_UNSUPPORTED")
        if not separator:
            i += 1
            require(i < len(args), "STUDIO_ARGUMENT_VALUE_MISSING")
            value = args[i]
        require(bool(value), "STUDIO_ARGUMENT_VALUE_MISSING")
        values[option] = value
        i += 1
    require(values.get("--port") == str(PORT), "STUDIO_PORT_CHANGED")
    require(values.get("--data-dir") == str(STATE), "STUDIO_DATA_LOCATION_CHANGED")
    require(values.get("--research-dir") == str(RESEARCH), "STUDIO_RESEARCH_LOCATION_CHANGED")
    if "--second-brain-vault" in values:
        vault = Path(values["--second-brain-vault"])
        require(vault.is_absolute() and ".." not in vault.parts and not vault.is_relative_to(BASE),
                "STUDIO_VAULT_LOCATION_UNSUPPORTED")
    return index


def current_command(pid):
    args = process_arguments(pid)
    index = server_arguments(args, BASE / SERVER_REL)
    python_identity = verify_python(pid, args[0])
    try:
        cwd = (PROC / str(pid) / "cwd").resolve(strict=True)
    except OSError:
        raise Failure("STUDIO_WORKING_DIRECTORY_UNAVAILABLE") from None
    require(cwd == BASE, "STUDIO_WORKING_DIRECTORY_CHANGED")
    return args, index, python_identity


def assert_preserved(pids):
    require(all(running_pid(unit) == pid for unit, pid in pids.items()),
            "PRESERVED_SERVICE_PROCESS_CHANGED")


def assert_idle(state=STATE):
    """SELECT-only scan of every original registry; never cancel or recover runs."""
    registry = state / "registry"
    require(registry.is_dir() and not registry.is_symlink(), "STUDIO_REGISTRY_UNAVAILABLE")
    try:
        paths = sorted(p for p in registry.iterdir() if p.suffix in {".sqlite", ".sqlite3"})
        require(0 < len(paths) <= 128, "STUDIO_REGISTRY_COUNT_INVALID")
        found = False
        for path in paths:
            require(not path.is_symlink() and path.is_file(), "STUDIO_REGISTRY_FILE_INVALID")
            deadline = time.monotonic() + 5
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                table = conn.execute("SELECT type FROM sqlite_master WHERE name='studio_runs'").fetchone()
                if table is None:
                    continue
                require(table == ("table",), "STUDIO_RUNS_TABLE_INVALID")
                found = True
                busy = conn.execute(
                    "SELECT 1 FROM studio_runs WHERE status IN "
                    "('active','running','queued','waiting_approval') LIMIT 1"
                ).fetchone()
                require(busy is None, "STUDIO_HAS_ACTIVE_OR_QUEUED_WORK")
        require(found, "STUDIO_RUN_DATABASE_NOT_FOUND")
    except (OSError, sqlite3.Error):
        raise Failure("STUDIO_IDLE_CHECK_UNAVAILABLE") from None


def patch_payloads(source):
    try:
        receipt = json.loads(small_file(source / "PATCH_RECEIPT.json", 65536))
    except (ValueError, TypeError):
        raise Failure("PATCH_RECEIPT_INVALID") from None
    require(type(receipt) is dict and receipt.get("schema") == "merlin-studio-progress-patch/1"
            and receipt.get("upstream_commit") == UPSTREAM, "PATCH_RECEIPT_IDENTITY_INVALID")
    entries = receipt.get("files")
    require(type(entries) is dict and set(entries) == set(PATCH_REL), "PATCH_FILES_INVALID")
    payloads = {}
    for name, entry in entries.items():
        require(type(entry) is dict and entry.get("original_sha256") == BASE_SHA[name],
                "PATCH_ORIGINAL_PIN_INVALID")
        sha = entry.get("patched_sha256")
        size = entry.get("bytes")
        require(isinstance(sha, str) and sha == PATCH_SHA[name]
                and type(size) is int and 0 < size <= 1024 * 1024, "PATCH_PIN_INVALID")
        data = small_file(source / name, 1024 * 1024)
        require(len(data) == size and digest(data) == sha, "PATCH_SOURCE_HASH_MISMATCH")
        try:
            compile(data, name, "exec")
        except (SyntaxError, ValueError):
            raise Failure("PATCH_SYNTAX_INVALID") from None
        payloads[PATCH_REL[name]] = data
    return payloads


def source_snapshot():
    """Only root-controlled regular source files; no models, state or config."""
    root_directory(BASE)
    result = {}
    total = 0
    directories = 0
    approved = {Path(path) for path in SOURCE_BLOBS}
    approved_directories = {parent for path in approved for parent in path.parents}
    def visit(relative):
        nonlocal total, directories
        directory = BASE / relative
        root_directory(directory)
        directories += 1
        require(directories <= MAX_TREE_FILES, "SOURCE_DIRECTORY_LIMIT_EXCEEDED")
        for entry in sorted(directory.iterdir()):
            require(not entry.is_symlink(), "SOURCE_SYMLINK_REJECTED")
            rel = entry.relative_to(BASE)
            if entry.is_dir():
                require(rel in approved_directories, "SOURCE_RUNTIME_DIRECTORY_REJECTED")
                visit(rel)
                continue
            require(rel in approved, "SOURCE_UNAPPROVED_FILE_REJECTED")
            require(len(result) < MAX_TREE_FILES, "SOURCE_FILE_LIMIT_EXCEEDED")
            data = small_file(entry, MAX_TREE_BYTES - total, root_owned=True)
            total += len(data)
            require(total <= MAX_TREE_BYTES, "SOURCE_BYTE_LIMIT_EXCEEDED")
            sha, size, _mode = SOURCE_BLOBS[str(rel)]
            git_blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
            require(len(data) == size and git_blob == sha, "SOURCE_CANONICAL_BLOB_CHANGED")
            result[rel] = data
    for source_dir in SOURCE_DIRS:
        visit(source_dir)
    require(set(result) == approved, "SOURCE_CANONICAL_FILES_MISSING")
    for name, sha in BASE_SHA.items():
        relative = Path("portable/merlin_studio") / name
        require(relative in result and digest(result[relative]) == sha, "LIVE_BASE_SOURCE_HASH_CHANGED")
    return result


def write_candidate(candidate, original, patches):
    root_directory(INSTALL_ROOT, create=True)
    require(not candidate.exists() and not candidate.is_symlink(), "CANDIDATE_ALREADY_EXISTS")
    root_directory(candidate, create=True)
    files = {**original, **patches}
    require(sum(len(data) for data in files.values()) <= MAX_TREE_BYTES and len(files) <= MAX_TREE_FILES,
            "PATCHED_SOURCE_LIMIT_EXCEEDED")
    for relative, data in sorted(files.items()):
        target = candidate / relative
        for parent in reversed(target.parent.relative_to(candidate).parents):
            if str(parent) != ".":
                root_directory(candidate / parent, create=True)
        root_directory(target.parent, create=True)
        mode = 0o555 if SOURCE_BLOBS[str(relative)][2] == "100755" else 0o444
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    for directory in sorted((p for p in candidate.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        directory.chmod(0o555)
    candidate.chmod(0o555)
    return {path: digest(data) for path, data in files.items()}


def verify_sources(root, expected):
    for relative, sha in expected.items():
        require(digest(small_file(root / relative, root_owned=True)) == sha, "INSTALLED_SOURCE_CHANGED")


def get_local_json(path):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
    try:
        conn.request("GET", path, headers={"Host": "127.0.0.1:" + str(PORT)})
        response = conn.getresponse()
        require(response.status == 200, "STUDIO_READINESS_HTTP_FAILED")
        body = response.read(262145)
        require(len(body) <= 262144, "STUDIO_READINESS_RESPONSE_TOO_LARGE")
        value = json.loads(body)
        require(type(value) is dict, "STUDIO_READINESS_RESPONSE_INVALID")
        return value
    except (OSError, http.client.HTTPException, ValueError):
        raise Failure("STUDIO_READINESS_UNAVAILABLE") from None
    finally:
        conn.close()


def readiness():
    health = get_local_json("/api/health")
    status = get_local_json("/api/status")
    research = get_local_json("/api/research/jobs")
    require(health.get("ready") is True and health.get("service") == "merlin-studio"
            and status.get("ready") is True and status.get("plugin_text_chat") is True
            and status.get("research_queue") is True and isinstance(research.get("jobs"), list),
            "STUDIO_OR_RESEARCH_QUEUE_NOT_READY")
    return {"studio_ready": True, "research_queue_ready": True, "inference_calls": 0}


def verify_started(expected_args, expected_cwd, *, previous_pid=None, python_identity=None):
    """Bounded restart verification, not a job or project execution deadline."""
    deadline = time.monotonic() + 35
    stable_pid = None
    while True:
        if property_of(STUDIO, "ActiveState") == "active":
            pid = running_pid(STUDIO)
            require(previous_pid is None or pid != previous_pid, "STUDIO_PID_NOT_REPLACED")
            require(process_arguments(pid) == expected_args, "STUDIO_RUNNING_WRONG_COMMAND")
            verify_python(pid, expected_args[0], expected=python_identity)
            try:
                cwd = (PROC / str(pid) / "cwd").resolve(strict=True)
            except OSError:
                raise Failure("STUDIO_WORKING_DIRECTORY_UNAVAILABLE") from None
            require(cwd == expected_cwd, "STUDIO_RUNNING_WRONG_DIRECTORY")
            if stable_pid == pid:
                try:
                    readiness()
                    return pid
                except Failure:
                    # The process may be active before its loopback listener is
                    # ready. Retry only this bounded startup observation.
                    pass
            stable_pid = pid
        else:
            stable_pid = None
        require(time.monotonic() < deadline, "STUDIO_DID_NOT_RESTART")
        time.sleep(0.5)


def create_dropin(content):
    root_directory(DROPIN_DIR, create=True)
    fd = os.open(DROPIN, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    with os.fdopen(fd, "wb") as stream:
        info = os.fstat(stream.fileno())
        identity = (info.st_dev, info.st_ino)
        try:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            current = DROPIN.lstat()
            if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity:
                DROPIN.unlink()
            raise
    return identity


def remove_owned_dropin(identity, content_sha):
    info = DROPIN.lstat()
    require(stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity
            and digest(small_file(DROPIN, 65536, root_owned=True)) == content_sha,
            "ROLLBACK_DROPIN_CHANGED_BY_ANOTHER_WRITER")
    DROPIN.unlink()


def deploy_revision(source, revision):
    require(property_of(STUDIO, "User") == "merlin-studio", "STUDIO_USER_CHANGED")
    require(property_of(STUDIO, "NoNewPrivileges") == "yes", "STUDIO_PRIVILEGES_CHANGED")
    require(property_of(STUDIO, "ProtectSystem") == "strict", "STUDIO_SANDBOX_CHANGED")
    original_pid = running_pid(STUDIO)
    preserved = {unit: running_pid(unit) for unit in PRESERVED}
    original_args, server_index, python_identity = current_command(original_pid)
    require(not DROPIN.exists() and not DROPIN.is_symlink(), "PROGRESS_DROPIN_ALREADY_EXISTS")
    patches = patch_payloads(source)
    original = source_snapshot()
    original_hashes = {path: digest(data) for path, data in original.items()}
    readiness()
    assert_idle(STATE)
    candidate = INSTALL_ROOT / revision
    candidate_hashes = write_candidate(candidate, original, patches)
    verify_sources(candidate, candidate_hashes)
    verify_sources(BASE, original_hashes)
    require(running_pid(STUDIO) == original_pid, "STUDIO_CHANGED_DURING_PREFLIGHT")
    require(current_command(original_pid) == (original_args, server_index, python_identity),
            "STUDIO_COMMAND_CHANGED_DURING_PREFLIGHT")
    assert_preserved(preserved)
    assert_idle(STATE)
    new_args = list(original_args)
    new_args[server_index] = str(candidate / SERVER_REL)
    # Restricted actual arguments cannot contain systemd substitutions/quoting.
    require(all(SAFE_ARGUMENT.fullmatch(arg) for arg in new_args), "DROPIN_ARGUMENT_UNSUPPORTED")
    content = ("[Service]\nWorkingDirectory=" + str(candidate)
               + "\nEnvironment=PYTHONPATH=" + str(candidate / "python")
               + "\nExecStart=\nExecStart=" + " ".join(new_args) + "\n").encode()
    changed = False
    restart_attempted = False
    identity = None
    try:
        with defer_interrupts():
            identity = create_dropin(content)
            changed = True
        command(["/usr/bin/systemctl", "daemon-reload"])
        require(running_pid(STUDIO) == original_pid, "STUDIO_CHANGED_BEFORE_RESTART")
        assert_preserved(preserved)
        verify_sources(candidate, candidate_hashes)
        assert_idle(STATE)
        restart_attempted = True
        command(["/usr/bin/systemctl", "restart", STUDIO], timeout=30)
        verify_started(new_args, candidate, previous_pid=original_pid, python_identity=python_identity)
        assert_preserved(preserved)
        verify_sources(candidate, candidate_hashes)
        verify_sources(BASE, original_hashes)
        print(json.dumps({"schema": "merlin-studio-progress-deployment/1", "status": "activated",
                          "revision": revision, "source_revision": UPSTREAM,
                          "studio_restarted": True, "preserved_service_processes_unchanged": True,
                          "data_paths_unchanged": True, "inference_calls": 0,
                          "interpreter_owner_unchanged": True,
                          "interpreter_uid": python_identity["uid"],
                          "interpreter_gid": python_identity["gid"],
                          "interpreter_mode": oct(python_identity["mode"]),
                          "interpreter_sha256": python_identity["sha256"],
                          "source_files": len(candidate_hashes),
                          "patch_sha256": {path.name: digest(data) for path, data in patches.items()}},
                         sort_keys=True), flush=True)
    except BaseException:
        if changed:
            # Complete one rollback attempt even if another SIGTERM arrives.
            with defer_interrupts():
                try:
                    if restart_attempted:
                        assert_idle(STATE)
                    verify_sources(BASE, original_hashes)
                    remove_owned_dropin(identity, digest(content))
                    command(["/usr/bin/systemctl", "daemon-reload"])
                    if restart_attempted:
                        try:
                            assert_idle(STATE)
                        except Failure:
                            # Work can arrive after removal but before restart.
                            # Retain the candidate's future configuration too;
                            # exclusive creation refuses another writer's file.
                            create_dropin(content)
                            command(["/usr/bin/systemctl", "daemon-reload"])
                            raise
                        command(["/usr/bin/systemctl", "restart", STUDIO], timeout=30)
                    verify_started(original_args, BASE, python_identity=python_identity)
                    assert_preserved(preserved)
                    print(json.dumps({"schema": "merlin-studio-progress-rollback/1",
                                      "restored_previous_studio": True,
                                      "studio_restart_attempted": restart_attempted}, sort_keys=True), flush=True)
                except BaseException as rollback_error:
                    code = str(rollback_error) if isinstance(rollback_error, Failure) else "ROLLBACK_LOCAL_ERROR"
                    print(json.dumps({"schema": "merlin-studio-progress-rollback/1",
                                      "restored_previous_studio": False, "code": code}, sort_keys=True), flush=True)
        raise


def deploy():
    require(os.geteuid() == 0, "DEPLOYMENT_REQUIRES_EXISTING_ADMIN_RUNNER")
    require(len(sys.argv) == 3, "INVALID_ARGUMENTS")
    source, revision = Path(sys.argv[1]), sys.argv[2]
    require(source.is_absolute() and ".." not in source.parts
            and re.fullmatch(r"[0-9a-f]{40}", revision), "INVALID_SOURCE_REVISION")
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
        print(json.dumps({"schema": "merlin-studio-progress-deployment/1", "status": "failed",
                          "code": "DEPLOYMENT_INTERRUPTED"}), flush=True)
        sys.exit(1)
    except Failure as exc:
        print(json.dumps({"schema": "merlin-studio-progress-deployment/1", "status": "failed",
                          "code": str(exc)}), flush=True)
        sys.exit(1)
    except Exception:
        print(json.dumps({"schema": "merlin-studio-progress-deployment/1", "status": "failed",
                          "code": "UNEXPECTED_LOCAL_ERROR"}), flush=True)
        sys.exit(1)
