#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "Deployment failed at line $LINENO" >&2' ERR
umask 077
[[ ${RUNNER_NAME:-} == cace-oci-a1 && $(uname -m) == aarch64 ]]
[[ ${GITHUB_REPOSITORY:-} == morganaspim/Cace-app ]]
[[ ${GITHUB_REF:-} == refs/heads/ops/merlin-production-host-dec02 ]]
sudo -n true

revision=a8619e645b42bdfef18dc2537ac8a3919d91ca0c
studio_port=18771

py=
for candidate in /usr/bin/python3.13 /usr/bin/python3.12 /usr/bin/python3.11 \
    /opt/cace-web/python/cpython-3.13.15-linux-aarch64-gnu/bin/python3.13 /usr/bin/python3; do
    if [[ -x "$candidate" ]] && "$candidate" -c 'import sqlite3; import sys; sys.exit(sys.version_info < (3, 10))'; then
        py=$candidate
        break
    fi
done
[[ -n "$py" ]] || { echo 'Python 3.10 or newer is required.' >&2; exit 1; }

echo "PYTHON_VERSION=$("$py" -c 'import platform; print(platform.python_version())')"
package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
scratch=$(mktemp -d "${RUNNER_TEMP:?}/merlin-studio-deploy.XXXXXXXX")
active=0
complete=0
preserve() {
    local code=$?
    if (( active && !complete )); then
        sudo -n systemctl stop merlin-production-relay.service merlin-production-studio.service || true
    fi
    rm -rf -- "$scratch"
    exit "$code"
}
trap preserve EXIT
git init -q "$scratch/source"
git -C "$scratch/source" fetch --quiet --depth=1 https://github.com/Mannyspiro/expert-robot.git "$revision"
[[ $(git -C "$scratch/source" rev-parse FETCH_HEAD) == "$revision" ]]
mkdir -p "$scratch/product"
git -C "$scratch/source" archive FETCH_HEAD portable/merlin_studio python | tar -xf - -C "$scratch/product"
install -m 0644 "$package_dir/merlin_bridge.py" "$scratch/product/merlin_bridge.py"
echo "STUDIO_SOURCE_VERIFIED=$revision"

account=merlin-studio
if ! id -u "$account" >/dev/null 2>&1; then
    sudo -n useradd --system --home-dir /var/lib/merlin-production-studio --shell /sbin/nologin "$account"
fi
group=$(id -gn "$account")
root=/opt/merlin-production-studio
state=/var/lib/merlin-production-studio
release="$root/releases/$revision"
sudo -n install -d -m 0755 "$root" "$root/releases"
sudo -n install -d -o "$account" -g "$group" -m 0700 "$state" "$state/studio" "$state/pairing"
if ! sudo -n test -e "$release"; then
    chmod -R a+rX "$scratch/product"
    sudo -n chown -R root:root "$scratch/product"
    sudo -n mv -- "$scratch/product" "$release"
fi
read -r model_port model_id < <("$py" - <<'PY2'
import json
import re
import subprocess
from urllib.request import urlopen

unit = subprocess.check_output(
    ["systemctl", "show", "merlin-model-provider", "-p", "ExecStart", "--value"], text=True)
port = re.search(r"--port(?:=|\s+)([0-9]{2,5})(?:\s|;)", unit)
assert port and re.search(r"--host(?:=|\s+)127\.0\.0\.1(?:\s|;)", unit), "Model is not on loopback"
with urlopen(f"http://127.0.0.1:{port[1]}/v1/models", timeout=5) as response:
    models = json.load(response)["data"]
model_id = models[0]["id"]
assert re.fullmatch(r"[a-zA-Z0-9_./:+-]{1,200}", model_id), "Unexpected model ID"
print(port[1], model_id)
PY2
)
echo 'EXISTING_MODEL_ENDPOINT=ready'

lean_root="$root/lean-4.19.0"
if ! sudo -n test -x "$lean_root/bin/lean"; then
    echo 'ARM64 Lean is absent; Studio will report verification unavailable.'
fi

cat >"$scratch/merlin-production-studio.service" <<UNIT
[Unit]
Description=Merlin Production Studio
After=merlin-model-provider.service
Wants=merlin-model-provider.service

[Service]
User=$account
Group=$group
WorkingDirectory=$release
Environment=PYTHONPATH=$release/python
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
Environment=MERLIN_MODEL_URL=http://127.0.0.1:$model_port/v1/chat/completions
Environment=MERLIN_MODEL_ID=$model_id
Environment=MERLIN_LEAN_ROOT=$lean_root
ExecStart=$py $release/portable/merlin_studio/server.py --port $studio_port --data-dir $state/studio
Restart=on-failure
RestartSec=4
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$state/studio
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

cat >"$scratch/merlin-production-relay.service" <<UNIT
[Unit]
Description=Merlin Production private ChatGPT relay
After=network-online.target merlin-production-studio.service
Wants=network-online.target merlin-production-studio.service
ConditionPathExists=$state/pairing/bridge.json

[Service]
User=$account
Group=$group
WorkingDirectory=$release
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$py $release/merlin_bridge.py --config $state/pairing/bridge.json --studio-port $studio_port run
Restart=on-failure
RestartSec=4
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

sudo -n install -m 0644 "$scratch/"*.service /etc/systemd/system/
sudo -n systemctl daemon-reload
active=1
sudo -n systemctl start merlin-production-studio.service
for _ in $(seq 1 45); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$studio_port/api/status" >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
curl -fsS --max-time 5 http://127.0.0.1:8765/health >/dev/null
"$py" - "$release" "$studio_port" <<'PY'
import sys
import time
sys.path.insert(0, sys.argv[1])
from merlin_bridge import Studio
studio = Studio(int(sys.argv[2]))
status = studio.status()
assert status["studio_ready"] and status["text_chat_available"], "Studio plugin status failed"
assert studio.request("/api/model/probe", {})["reachable"], "OCI model probe failed"
studio.request("/api/settings", {"model_timeout_seconds": 120, "max_output_tokens": 384})
for prompt, label in (
    ("Reply with one word: Hello.", "OCI_MODEL_REPLY"),
    ("Is 2 + 2 = 3?", "OCI_LEAN_CHECK"),
):
    run = studio.start_chat({"message": prompt})
    deadline = time.monotonic() + 145
    while time.monotonic() < deadline:
        detail = studio.get_chat(run)
        if detail["status"] in ("failed", "cancelled", "interrupted"):
            run_error = studio.request("/api/runs/" + run["run_id"])["run"].get("error", "")
            if "time" in run_error.lower():
                failure = "timeout"
            elif "context" in run_error.lower():
                failure = "context-limit"
            elif "HTTP" in run_error:
                failure = "provider-http-error"
            else:
                failure = "model-response-error"
            raise RuntimeError(label + " failed: " + failure)
        if detail["status"] == "completed":
            assert detail["answer"].strip(), label + " produced no reply"
            if label == "OCI_LEAN_CHECK":
                verdict = detail["lean_verification"]["status"]
                print(label + "=" + verdict, flush=True)
                assert verdict in {"disproved", "unavailable"}, "Unexpected Lean result"
            else:
                print(label + "=passed", flush=True)
            break
        time.sleep(.5)
    else:
        raise TimeoutError(label + " timed out")
PY
sudo -n systemctl enable merlin-production-studio.service merlin-production-relay.service
if sudo -n test -f "$state/pairing/bridge.json"; then
    sudo -n systemctl start merlin-production-relay.service
    echo 'PAIRING_CONFIGURED=yes'
else
    echo 'PAIRING_CONFIGURED=no'
fi
sudo -n systemctl is-active merlin-production-studio.service merlin-model-provider.service
complete=1
