#!/bin/bash
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "$(ps -p 1 -o comm=)" = systemd
for path in /opt/tg-number-cleaner /etc/tg-number-cleaner /var/lib/tg-number-cleaner /var/backups/tg-number-cleaner /run/tg-number-cleaner; do
    test ! -e "$path"
done
for user in tgnumclean cugamwork cugambuild; do
    sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
done
sudo install -d -m 0755 /opt/tg-number-cleaner /opt/tg-number-cleaner/.venv/bin
sudo ln -s "$(command -v python)" /opt/tg-number-cleaner/.venv/bin/python
sudo install -m 0644 tooling/isolation_probe.py /opt/tg-number-cleaner/isolated_worker.py
for spec in "/etc/tg-number-cleaner bot.env" "/var/lib/tg-number-cleaner catalog.sqlite3" "/var/backups/tg-number-cleaner synthetic" "/run/tg-number-cleaner admin-session"; do
    read -r dir file <<< "$spec"
    sudo install -d -m 0755 "$dir"
    printf '%s\n' 'SYNTHETIC-DENIAL-PROBE' | sudo tee "$dir/$file" >/dev/null
    sudo chmod 0644 "$dir/$file"
done
sudo install -m 0644 cugam-document.socket cugam-document@.service /etc/systemd/system/
sudo mkdir -p /etc/systemd/system/cugam-document@.service.d
printf '[Service]\nStandardError=journal\n' | sudo tee /etc/systemd/system/cugam-document@.service.d/diagnostic.conf >/dev/null
trap 'sudo journalctl --no-pager -n 45 -g "cugam-document|cugam-convert|OS_ISOLATION|Traceback" || true' ERR
sudo systemctl daemon-reload
sudo systemctl start cugam-document.socket
sudo -u tgnumclean python - <<'PY'
import socket
with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(10)
    connection.connect("/run/cugam-document.sock")
    with connection.makefile("rb") as reader:
        assert reader.readline().strip() == b"OS_ISOLATION_OK"
PY
sudo systemctl stop cugam-document.socket
sudo install -m 0644 isolated_worker.py warehouse_worker.py warehouse_files.py warehouse.py private_process.py features.py document_spec.py /opt/tg-number-cleaner/
sudo systemctl start cugam-document.socket
sudo -u tgnumclean python - <<'PY'
import base64
import json
import socket
import struct

payload = json.dumps({"items":[{"kind":"text","opts":{},"data":base64.b64encode(b"009\n001").decode()}],
                      "mode":"asc","limit":10,"expected":None}).encode()
with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(10)
    connection.connect("/run/cugam-document.sock")
    connection.sendall(b"D"+struct.pack(">I", len(payload))+payload)
    with connection.makefile("rb") as result:
        size = struct.unpack(">I", result.read(4))[0]
        message = json.loads(result.read(size))
        assert message["outputs"][0]["data"] == [["001", "009"]], message
print("WORKER_SOCKET_IPC_OK")
PY
sudo systemctl stop cugam-document.socket
sudo install -m 0644 cugam-convert.socket cugam-convert@.service /etc/systemd/system/
sudo install -m 0644 tooling/isolation_probe.py /opt/tg-number-cleaner/document_ipc.py
sudo mkdir -p /etc/systemd/system/cugam-convert@.service.d
printf '[Service]\nStandardError=journal\nExecStart=\nExecStart=/opt/tg-number-cleaner/.venv/bin/python -EsB /opt/tg-number-cleaner/document_ipc.py 1152\n' |
    sudo tee /etc/systemd/system/cugam-convert@.service.d/diagnostic.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl start cugam-convert.socket
sudo -u tgnumclean python - <<'PY'
import socket
with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(10)
    connection.connect("/run/cugam-convert.sock")
    with connection.makefile("rb") as reader:
        assert reader.readline().strip() == b"OS_ISOLATION_OK"
print("CONVERT_OS_ISOLATION_OK")
PY
sudo systemctl stop cugam-convert.socket
sudo rm /etc/systemd/system/cugam-convert@.service.d/diagnostic.conf
sudo install -m 0644 document_ipc.py document_engine.py document_media.py document_office.py document_validation.py /opt/tg-number-cleaner/
sudo systemctl daemon-reload
sudo systemctl start cugam-convert.socket
test "$(stat -c '%U %a' /run/cugam-convert.sock)" = 'tgnumclean 600'
# Доступ к сокету только для тестового клиента в одноразовой VM. Раннер не открывает свой checkout системным UID.
sudo chown "$(id -u)" /run/cugam-convert.sock
python - <<'PY'
import asyncio
from base64 import b64decode
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
from document_ipc import exchange
from document_media import FONT
from test_document_center import office_samples

async def main():
    img = BytesIO()
    Image.new("RGB", (120, 100), "blue").save(img, "JPEG")
    answer = await exchange({"op": "photo_pdf"}, [img.getvalue()])
    assert answer.get("format") == "pdf", answer.get("error")
    assert len(PdfReader(BytesIO(b64decode(answer["content"]))).pages) == 1
    for kind, source in office_samples().items():
        await asyncio.sleep(0.4)
        answer = await exchange({"op": "office_pdf"}, [source], 40)
        assert answer.get("format") == "pdf", (kind, answer.get("error"))
        pages = PdfReader(BytesIO(b64decode(answer["content"]))).pages
        assert len(pages) == 1 and "SYNTHETIC" in pages[0].extract_text(), kind
    print("CONVERT_SOCKET_IPC_AND_OFFICE_OK")
    await asyncio.sleep(0.4)
    scan = BytesIO()
    with Image.new("RGB", (1300, 150), "white") as frame:
        ImageDraw.Draw(frame).text((25, 35), "ТЕКСТ SAMPLE 071", fill="black",
                                  font=ImageFont.truetype(str(FONT), 66))
        frame.save(scan, "PNG")
    answer = await exchange({"op":"ocr_pdf", "options":{"lang":"rus+eng"}}, [scan.getvalue()], 40)
    assert answer.get("format") == "pdf", answer.get("error")
    pages = PdfReader(BytesIO(b64decode(answer["content"]))).pages
    assert len(pages) == 1 and "SAMPLE 071" in pages[0].extract_text(), "OCR text layer"
    print("CONVERT_ISOLATED_OCR_OK")

asyncio.run(main())
PY
sudo systemctl stop cugam-convert.socket
sudo systemd-run --wait --pipe --collect --quiet --uid=cugambuild --gid=cugambuild \
    --property=ProtectSystem=strict --property=NoNewPrivileges=yes \
    --property=InaccessiblePaths='/etc/tg-number-cleaner /var/lib/tg-number-cleaner /var/backups/tg-number-cleaner /run/tg-number-cleaner' \
    /bin/sh -ec 'test "$(id -u)" -ne 0 && test ! -r /etc/tg-number-cleaner/bot.env && test ! -r /var/lib/tg-number-cleaner/catalog.sqlite3 && printf "BUILD_USER_ISOLATION_OK\n"'
