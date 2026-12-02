#!/bin/bash
# Только одноразовая GitHub-hosted Ubuntu VM. Все БД и настройки синтетические.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "$(ps -p 1 -o comm=)" = systemd
test "$(id -u)" -ne 0
bundle=$(realpath "$1")
baseline=$(realpath "$2")
grep '^PRETTY_NAME=' /etc/os-release
systemctl --version | head -n 1
/usr/bin/python3 --version
sha256sum "$bundle"/Cugam-Helper.zip
legacy_revision=61481419841e8e65e86de8b7bdfd6269871a7bb2
app=/opt/tg-number-cleaner
releases=/opt/tg-number-cleaner-releases
cfg=/etc/tg-number-cleaner
data=/var/lib/tg-number-cleaner
lab=/opt/cugam-deployment-ci
for path in "$app" "$releases" "$cfg" "$data" "$lab" /var/backups/tg-number-cleaner /run/tg-number-cleaner /usr/local/bin/numberbot; do
    test ! -e "$path" && test ! -L "$path"
done
trap 'sudo journalctl --no-pager -n 60 -u tg-number-cleaner.service -u cugam-api.service || true' ERR

git fetch --depth=1 origin "$legacy_revision"
git archive --format=tar "$legacy_revision" > "$RUNNER_TEMP/cugam-legacy.tar"
sudo install -d -m 0755 "$lab" "$releases" "$releases/release-legacy"
sudo tar xf "$RUNNER_TEMP/cugam-legacy.tar" --no-same-owner -C "$releases/release-legacy"
sudo install -m 0644 tooling/deployment_probe.py build_release.py secure_release.py requirements.lock "$lab/"
sudo ln -s "$releases/release-legacy" "$app"
sudo chmod 0755 "$app/cli.py"
sudo ln -s "$app/cli.py" /usr/local/bin/numberbot
for user in tgnumclean cugamwork cugambuild; do
    sudo useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
done
sudo install -d -m 0750 -o root -g tgnumclean "$cfg"
sudo install -d -m 0700 -o tgnumclean -g tgnumclean "$data"
sudo install -d -m 0700 /var/backups/tg-number-cleaner
sudo touch /var/backups/tg-number-cleaner/synthetic
write_cfg() {
    printf '%s\n' "$2" | sudo install -m 0640 -o root -g tgnumclean /dev/stdin "$cfg/$1"
}
write_cfg bot.env 'BOT_TOKEN=123456:SYNTHETIC_DO_NOT_USE_CUGAM_TEST'
write_cfg settings.json '{"owner_telegram_id":901001,"barcode_mode":"document"}'
write_cfg barcodes.json '["SYNTHETIC-LOCAL"]'
write_cfg features.json '{"data_sort": false}'
write_cfg document-limits.json '{"images": 3}'
sudo install -d -m 0700 "$cfg/release-trust/keys"
key=$(python secure_release.py key-id "$bundle/TEST-PUBLIC.pem")
sudo install -m 0600 "$bundle/TEST-PUBLIC.pem" "$cfg/release-trust/keys/$key.pem"

sudo install -d -m 0700 -o cugambuild -g cugambuild "$app/.venv"
sudo /usr/bin/python3 - "$lab" "$app/.venv" <<'PY'
from pathlib import Path
import sys
lab, venv = map(Path, sys.argv[1:])
sys.path.insert(0, str(lab))
from build_release import isolated_build, freeze_tree
isolated_build("cugambuild", ["/usr/bin/python3", "-m", "venv", "--copies", venv], writable=venv)
isolated_build("cugambuild", [venv / "bin/python", "-m", "pip", "--isolated", "install",
                             "--require-hashes", "--only-binary=:all:", "--no-cache-dir",
                             "-r", lab / "requirements.lock"], writable=venv)
freeze_tree(venv)
PY
sudo systemd-run --quiet --unit=cugam-ci-telegram --uid=tgnumclean --gid=tgnumclean \
    /usr/bin/python3 "$lab/deployment_probe.py" telegram
sudo install -m 0644 "$app/tg-number-cleaner.service" /etc/systemd/system/
sudo tee /run/systemd/system/cugamcilab.slice >/dev/null <<'EOF'
[Slice]
CPUQuota=100%
MemoryMax=2G
MemorySwapMax=512M
EOF
for unit in tg-number-cleaner.service cugam-api.service cugam-document@.service cugam-convert@.service; do
    sudo install -d "/run/systemd/system/$unit.d"
    printf '[Service]\nSlice=cugamcilab.slice\n' | sudo tee "/run/systemd/system/$unit.d/ci-limits.conf" >/dev/null
done
sudo install -d /etc/systemd/system/tg-number-cleaner.service.d
sudo tee /etc/systemd/system/tg-number-cleaner.service.d/ci-telegram.conf >/dev/null <<EOF
[Service]
ExecStart=
ExecStart=$app/.venv/bin/python $lab/deployment_probe.py bot
Restart=no
IPAddressDeny=any
IPAddressAllow=localhost
EOF
sudo systemctl daemon-reload
sudo systemctl start tg-number-cleaner.service
test "$(cat "$app/VERSION")" = 2.7.6
sudo systemctl is-active tg-number-cleaner.service
sudo -u tgnumclean "$app/.venv/bin/python" "$lab/deployment_probe.py" seed
sudo /usr/bin/python3 - "$lab" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from build_release import isolated_build
isolated_build("cugambuild", ["/usr/bin/python3", sys.argv[1] + "/deployment_probe.py", "deny"])
PY
sudo sha256sum "$cfg"/{bot.env,settings.json,barcodes.json,features.json,document-limits.json} > "$RUNNER_TEMP/cugam-config.sha256"
sudo stat -c '%a %u %g %n' "$cfg" "$cfg"/{bot.env,settings.json,barcodes.json,features.json,document-limits.json} "$data" "$data/catalog.sqlite3" > "$RUNNER_TEMP/cugam-permissions.before"
echo LEGACY_V2_7_6_RUNNING

install_signed() {
    sudo /usr/bin/python3 -I "$lab/secure_release.py" install \
        "$1/Cugam-Helper.zip" "$1/Cugam-Helper.manifest.json" "$1/Cugam-Helper.manifest.sig"
}

install_signed "$baseline"
test "$(cat "$app/VERSION")" = 3.2.2
test "$(cat "$app/REVISION")" = de9a28494a33f8f4a0b75bddcbf1b2c45bc66e4f
old_live=$(readlink -f "$app")
sudo systemctl is-active tg-number-cleaner.service cugam-api.service cugam-document.socket cugam-convert.socket
sudo test -s "$data/catalog.sqlite3.pre-infrastructure.bak"
sudo -u tgnumclean "$app/.venv/bin/python" "$lab/deployment_probe.py" migrated
echo SIGNED_V3_2_2_BASELINE_RUNNING

probe_rollback() {
    local marker="$1"
    if install_signed "$bundle" > "$RUNNER_TEMP/cugam-rollback.log" 2>&1; then
        cat "$RUNNER_TEMP/cugam-rollback.log"
        return 1
    fi
    cat "$RUNNER_TEMP/cugam-rollback.log"
    grep -F "$marker" "$RUNNER_TEMP/cugam-rollback.log"
    test "$(cat "$app/VERSION")" = 3.2.2
    test "$(readlink -f "$app")" = "$old_live"
    sudo cmp "$app/tg-number-cleaner.service" /etc/systemd/system/tg-number-cleaner.service
    sudo systemctl is-active cugam-api.service cugam-document.socket cugam-convert.socket
    test "$(curl -fsS --max-time 8 http://localhost:8765/api/v1/health)" = '{"status":"ok"}'
    sudo sha256sum --check "$RUNNER_TEMP/cugam-config.sha256"
    sudo -u tgnumclean "$app/.venv/bin/python" "$lab/deployment_probe.py" restored
}

sudo touch "$lab/fail-candidate"
probe_rollback 'Восстановлена предыдущая установка'
sudo systemctl is-active tg-number-cleaner.service
echo AUTOMATIC_ROLLBACK_TO_RUNNING_V3_2_2_OK
sudo touch "$lab/fail-recovery"
probe_rollback 'Не подтверждён запуск tg-number-cleaner.service'
if systemctl is-active --quiet tg-number-cleaner.service; then exit 1; fi
sudo rm "$lab/fail-recovery"
sudo systemctl start tg-number-cleaner.service
sudo systemctl is-active tg-number-cleaner.service
echo COMBINED_ROLLBACK_FAILURE_API_AND_WORKERS_RECOVERED_BOT_RESTORED_BY_OPERATOR
sudo rm "$lab/fail-candidate"
install_signed "$bundle"
test "$(cat "$app/VERSION")" = 3.2.3
test "$(cat "$app/REVISION")" = "$(git rev-parse HEAD)"
test "$(readlink "$releases/previous")" = "$old_live"
sudo systemctl is-active tg-number-cleaner.service cugam-api.service cugam-document.socket cugam-convert.socket
test "$(curl -fsS --max-time 8 http://localhost:8765/api/v1/health)" = '{"status":"ok"}'
sudo -u tgnumclean "$app/.venv/bin/python" "$lab/deployment_probe.py" migrated
sudo -u tgnumclean "$app/.venv/bin/python" "$lab/deployment_probe.py" workers
group=/sys/fs/cgroup/cugamcilab.slice
test "$(cut -d ' ' -f1 "$group/cpu.max")" = "$(cut -d ' ' -f2 "$group/cpu.max")"
test "$(cat "$group/memory.max")" = 2147483648
test "$(cat "$group/memory.swap.max")" = 536870912
for field in cpu.max cpu.stat memory.peak memory.events memory.swap.max; do
    printf '%s\n' "$field"
    cat "$group/$field"
done
awk '$1 ~ /^(oom|oom_kill)$/ && $2 != 0 {exit 1}' "$group/memory.events"
sudo sha256sum --check "$RUNNER_TEMP/cugam-config.sha256"
sudo stat -c '%a %u %g %n' "$cfg" "$cfg"/{bot.env,settings.json,barcodes.json,features.json,document-limits.json} "$data" "$data/catalog.sqlite3" | diff - "$RUNNER_TEMP/cugam-permissions.before"
sudo /usr/bin/python3 - "$lab" <<'PY'
from dataclasses import replace
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from secure_release import MANIFEST, SIGNATURE, TRUST, ReleaseError, check_floor, validate_manifest
app = Path("/opt/tg-number-cleaner")
release = validate_manifest(app / MANIFEST, app / SIGNATURE, TRUST)
for invalid in (replace(release, version="2.7.6"), replace(release, checksum="0" * 64)):
    try:
        check_floor(invalid, TRUST / "floor.json")
    except ReleaseError:
        continue
    raise AssertionError("Порог версии не сработал")
print("ROLLBACK_FLOOR_REJECTS_DOWNGRADE_AND_SUBSTITUTION")
PY
echo SIGNED_V3_2_3_INSTALLED_OVER_V3_2_2_OK
