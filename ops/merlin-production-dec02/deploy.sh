#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "Deployment failed at line $LINENO" >&2' ERR
umask 077
[[ ${RUNNER_NAME:-} == cace-oci-a1 && $(uname -m) == aarch64 ]]
[[ ${GITHUB_REPOSITORY:-} == morganaspim/Cace-app ]]
[[ ${GITHUB_REF:-} == refs/heads/ops/merlin-production-host-dec02 ]]
sudo -n true

revision=a8619e645b42bdfef18dc2537ac8a3919d91ca0c
model_root=/opt/merlin-model-provider/releases/3f432dc172cf06f1af75974dbc4ec2b9135a8a82bd1fa2bfc35c0e53fe69f33e
model="$model_root/qwen2.5-coder-1.5b-instruct-q4_k_m.gguf"
binary="$model_root/llama-server"
printf '%s  %s\n' \
    af4c10f1f4a1e7f0878dc9b3896bb742f65170861276ef04ddecdf2a9be3cd82 "$binary" \
    cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046 "$model" | sha256sum -c --status
echo 'Pinned OCI model verified.'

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
        sudo -n systemctl stop merlin-production-relay.service merlin-production-studio.service merlin-production-model.service || true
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
if ! sudo -n -u "$account" test -r "$model" || ! sudo -n -u "$account" test -x "$binary"; then
    sudo -n install -d -m 0755 "$root/inference"
    sudo -n install -m 0644 "$model" "$root/inference/model.gguf"
    sudo -n install -m 0755 "$binary" "$root/inference/llama-server"
    model="$root/inference/model.gguf"
    binary="$root/inference/llama-server"
fi
echo 'MODEL_FILES_READY=yes' 

lean_root="$root/lean-4.19.0"
if ! sudo -n test -x "$lean_root/bin/lean"; then
    if command -v zstd >/dev/null &&
       curl -fsSL --proto '=https' --proto-redir '=https' --retry 1 --max-time 120 \
         'https://github.com/leanprover/lean4/releases/download/v4.19.0/lean-4.19.0-linux_aarch64.tar.zst' -o "$scratch/lean.tar.zst" &&
       tar --zstd -xf "$scratch/lean.tar.zst" -C "$scratch" --no-same-owner &&
       "$scratch/lean-4.19.0-linux_aarch64/bin/lean" --version | grep -F 'version 4.19.0,'; then
        sudo -n chown -R root:root "$scratch/lean-4.19.0-linux_aarch64"
        sudo -n mv -- "$scratch/lean-4.19.0-linux_aarch64" "$lean_root"
    else
        echo 'ARM64 Lean installation is unavailable; Studio will report checker status.'
    fi
fi

cat >"$scratch/merlin-production-model.service" <<UNIT
[Unit]
Description=Merlin Production local inference model

[Service]
User=$account
Group=$group
WorkingDirectory=$state
ExecStart=$binary --model $model --alias merlin-oci-local --host 127.0.0.1 --port 18772 --ctx-size 4096 --threads 2 --threads-batch 2 --threads-http 2 --parallel 1 --n-gpu-layers 0 --offline --no-webui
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

cat >"$scratch/merlin-production-studio.service" <<UNIT
[Unit]
Description=Merlin Production Studio
After=merlin-production-model.service
Wants=merlin-production-model.service

[Service]
User=$account
Group=$group
WorkingDirectory=$release
Environment=PYTHONPATH=$release/python
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
Environment=MERLIN_MODEL_URL=http://127.0.0.1:18772/v1/chat/completions
Environment=MERLIN_MODEL_ID=merlin-oci-local
Environment=MERLIN_LEAN_ROOT=$lean_root
ExecStart=$py $release/portable/merlin_studio/server.py --port 8771 --data-dir $state/studio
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
ExecStart=$py $release/merlin_bridge.py --config $state/pairing/bridge.json run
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
sudo -n systemctl start merlin-production-model.service merlin-production-studio.service
for _ in $(seq 1 45); do
    if curl -fsS --max-time 2 http://127.0.0.1:18772/health >/dev/null 2>&1 &&
       curl -fsS --max-time 2 http://127.0.0.1:8771/api/status >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
curl -fsS --max-time 5 http://127.0.0.1:8765/health >/dev/null
"$py" - "$release" <<'PY'
import sys
import time
sys.path.insert(0, sys.argv[1])
from merlin_bridge import Studio
studio = Studio(8771)
status = studio.status()
assert status["studio_ready"] and status["text_chat_available"], "Studio plugin status failed"
assert studio.request("/api/model/probe", {})["reachable"], "OCI model probe failed"
for prompt, label in (
    ("Reply with a short greeting.", "OCI_MODEL_REPLY"),
    ("Is 2 + 2 = 3?", "OCI_LEAN_CHECK"),
):
    run = studio.start_chat({"message": prompt})
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        detail = studio.get_chat(run)
        if detail["status"] in ("failed", "cancelled", "interrupted"):
            raise RuntimeError(label + " failed")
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
sudo -n systemctl enable merlin-production-model.service merlin-production-studio.service merlin-production-relay.service
if sudo -n test -f "$state/pairing/bridge.json"; then
    sudo -n systemctl start merlin-production-relay.service
    echo 'PAIRING_CONFIGURED=yes'
else
    echo 'PAIRING_CONFIGURED=no'
fi
sudo -n systemctl is-active merlin-production-studio.service merlin-production-model.service
complete=1
