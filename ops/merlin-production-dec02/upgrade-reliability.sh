#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
[[ ${RUNNER_NAME:-} == cace-oci-a1 && $(uname -m) == aarch64 ]]
[[ ${GITHUB_REPOSITORY:-} == morganaspim/Cace-app ]]
[[ ${GITHUB_REF:-} == refs/heads/ops/merlin-production-host-dec02 ]]
sudo -n true

old_revision=a8619e645b42bdfef18dc2537ac8a3919d91ca0c
revision=7c4854d574dcf875e495cd32a16c4be62ff41fb6
root=/opt/merlin-production-studio
state=/var/lib/merlin-production-studio
old_release="$root/releases/$old_revision"
release="$root/releases/$revision"
studio=merlin-production-studio.service
worker=merlin-production-literature.service
unit_dir="/etc/systemd/system/$studio.d"
dropin="$unit_dir/reliability.conf"
worker_path="/etc/systemd/system/$worker"
scratch=$(mktemp -d "${RUNNER_TEMP:?}/merlin-reliability.XXXXXXXX")
activate=0
complete=0
cleanup() {
    local code=$?
    if (( activate && !complete )); then
        echo 'Restoring the previous Studio release.' >&2
        sudo -n systemctl disable --now "$worker" >/dev/null 2>&1 || true
        sudo -n rm -f -- "$dropin" "$worker_path"
        sudo -n systemctl daemon-reload
        sudo -n systemctl restart "$studio"
    fi
    rm -rf -- "$scratch"
    exit "$code"
}
trap cleanup EXIT
sudo -n test ! -e "$dropin"
sudo -n test ! -e "$worker_path"
systemctl is-active --quiet "$studio"
systemctl is-active --quiet merlin-model-provider.service
live=$(systemctl show "$studio" -p ExecStart --value)
[[ "$live" == *"$old_release/portable/merlin_studio/server.py"* ]]
[[ $(systemctl show "$studio" -p User --value) == merlin-studio ]]
py=$(systemctl show "$studio" -p ExecStart --value | sed -n 's/^{ path=\([^ ;]*\) .*/\1/p')
test -x "$py"

git init --quiet "$scratch/source"
git -C "$scratch/source" fetch --quiet --depth=1 https://github.com/Mannyspiro/expert-robot.git "$revision"
test "$(git -C "$scratch/source" rev-parse FETCH_HEAD)" = "$revision"
mkdir "$scratch/product"
git -C "$scratch/source" archive FETCH_HEAD portable/merlin_studio python | tar -xf - -C "$scratch/product"
(
    cd "$scratch/product"
    PYTHONPATH=python:portable/merlin_studio/tests "$py" -B -m unittest -q \
        test_studio.StudioHTTPTests.test_research_queue_persists_and_checks_provider_bytes \
        test_studio.StudioHTTPTests.test_raw_json_contract_does_not_rewrite_other_replies
)
if ! sudo -n test -e "$release"; then
    chmod -R a+rX "$scratch/product"
    sudo -n chown -R root:root "$scratch/product"
    sudo -n mv -- "$scratch/product" "$release"
fi
sudo -n install -d -o merlin-studio -g "$(id -gn merlin-studio)" -m 0700 "$state/studio/literature"
sudo -n -u merlin-studio "$py" -B "$release/portable/merlin_studio/research_queue.py" \
    --state-dir "$state/studio/literature" list >/dev/null

cat >"$scratch/reliability.conf" <<UNIT
[Service]
WorkingDirectory=$release
Environment=PYTHONPATH=$release/python
ExecStart=
ExecStart=$py $release/portable/merlin_studio/server.py --port 18771 --data-dir $state/studio --research-dir $state/studio/literature
UNIT
cat >"$scratch/$worker" <<UNIT
[Unit]
Description=Merlin public literature worker
Wants=network-online.target
After=network-online.target

[Service]
User=merlin-studio
Group=$(id -gn merlin-studio)
WorkingDirectory=$release
Environment=PYTHONPATH=$release/python
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$py $release/portable/merlin_studio/research_queue.py --state-dir $state/studio/literature work
Restart=on-failure
RestartSec=4
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$state/studio/literature
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

# Give in-flight chat a chance to complete before restarting Studio.
sudo -n -u merlin-studio "$py" -B - "$state/studio" <<'PY'
from pathlib import Path
import sqlite3
import sys
import time

deadline = time.monotonic() + 125
state = Path(sys.argv[1])
def active():
    for db in state.glob("registry/*.sqlite*"):
        if db.suffix not in (".sqlite", ".sqlite3"):
            continue
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='studio_runs'").fetchone():
                return conn.execute(
                    "SELECT 1 FROM studio_runs WHERE status IN ('running','waiting_approval') LIMIT 1"
                ).fetchone() is not None
    raise RuntimeError("Studio run database not found")
while active():
    if time.monotonic() >= deadline:
        raise RuntimeError("Studio still has active work")
    time.sleep(2)
PY
activate=1
sudo -n install -d -m 0755 "$unit_dir"
sudo -n install -m 0644 "$scratch/reliability.conf" "$dropin"
sudo -n install -m 0644 "$scratch/$worker" "$worker_path"
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now "$worker"
sudo -n systemctl restart "$studio"
for _ in $(seq 1 20); do
    if curl -fsS --max-time 2 http://127.0.0.1:18771/api/status >/dev/null 2>&1; then break; fi
    sleep 1
done
systemctl is-active --quiet "$worker"
PYTHONPATH="$old_release" "$py" -B - <<'PY'
import time
from merlin_bridge import Studio

studio = Studio(18771)
status = studio.status()
assert status["studio_ready"] and status["literature_queue_ready"], "Studio or queue unavailable"
assert studio.request("/api/model/probe", {})["reachable"], "Model endpoint unavailable"
run = studio.start_chat({"message": "Is 12 + 9 = 22?"})
for _ in range(80):
    detail = studio.get_chat(run)
    if detail["status"] == "completed":
        assert detail["lean_verification"]["status"] == "disproved"
        break
    time.sleep(.25)
else:
    raise RuntimeError("Lean did not finish")
print("STUDIO_QUEUE=ready")
print("STUDIO_MODEL=reachable")
print("STUDIO_LEAN=disproved")
PY
complete=1
echo "STUDIO_RELEASE=$revision"
