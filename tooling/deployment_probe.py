"""Синтетический интеграционный сценарий для одноразовой Ubuntu VM."""
import asyncio
from base64 import b64decode, b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import pwd
import runpy
import socket
import sqlite3
import struct
import sys
from time import perf_counter, sleep
from urllib.request import urlopen

ROOT = Path("/opt/tg-number-cleaner")
CONFIG = Path("/etc/tg-number-cleaner")
DB = Path("/var/lib/tg-number-cleaner/catalog.sqlite3")
LAB = Path(__file__).resolve().parent
OWNER, ADMIN, ACTIVE, REVOKED = 901001, 901002, 901003, 901004
MARKER = "ТЕКСТ SAMPLE 071"


class TelegramFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if size > 65536:
            self.send_error(413)
            return
        self.rfile.read(size)
        method = self.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result = {"id": 123456, "is_bot": True, "first_name": "CI Fixture", "username": "SyntheticHelperBot"}
        elif method == "getUpdates":
            sleep(.25)
            result = []
        elif method in {"setMyName", "setMyCommands"}:
            result = True
        else:
            self.send_error(404)
            return
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # URI Telegram содержит даже тестовый токен.


def run_bot():
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    version = (ROOT / "VERSION").read_text().strip()
    if (LAB / "fail-candidate").exists() and version == "3.2.3":
        raise SystemExit("CI_SYNTHETIC_START_FAILURE")
    if (LAB / "fail-recovery").exists() and version == "3.2.2":
        raise SystemExit("CI_SYNTHETIC_RECOVERY_FAILURE")
    init = Bot.__init__

    def local_session(self, token, **options):
        api = TelegramAPIServer.from_base("http://127.0.0.1:18766")
        return init(self, token, session=AiohttpSession(api=api), **options)

    Bot.__init__ = local_session
    runpy.run_path(str(ROOT / "bot.py"), run_name="__main__")


def deny():
    assert pwd.getpwuid(os.getuid()).pw_name == "cugambuild" and os.getuid() != 0
    for path in (CONFIG / "bot.env", CONFIG / "barcodes.json", CONFIG / "settings.json",
                 CONFIG / "features.json", CONFIG / "document-limits.json", DB,
                 Path("/var/backups/tg-number-cleaner/synthetic")):
        try:
            path.read_bytes()
        except PermissionError:
            continue
        raise AssertionError(f"Закрытый файл доступен сборщику: {path}")
    print("CUGAMBUILD_PRODUCTION_PATHS_DENIED")


def data(action):
    assert os.getuid() != 0
    from catalog import Catalog
    from settings import load_settings

    before = load_settings(CONFIG / "settings.json")
    assert before.owner_telegram_id == OWNER and before.barcode_mode == "document"
    repo = Catalog(DB, OWNER)
    try:
        if action == "seed":
            repo.set_admin(OWNER, ADMIN, True)
            repo.change_employee(ADMIN, ACTIVE, "give", name="CI synthetic")
            repo.change_employee(ADMIN, REVOKED, "give")
            repo.change_employee(ADMIN, REVOKED, "disable", 1)
            repo.save(ADMIN, "CI synthetic", "0007-CI")
        assert repo.by_value("SYNTHETIC-LOCAL") is not None
        assert repo.by_value("0007-CI").name == "CI synthetic"
        assert repo.is_admin(ADMIN) and repo.allowed(ACTIVE) and not repo.allowed(REVOKED)
        assert repo.db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        if action == "migrated":
            assert repo.db.execute("SELECT 1 FROM infra_meta WHERE key='bot_username'").fetchone()
            backup = DB.with_name(DB.name + ".pre-infrastructure.bak")
            with sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True) as conn:
                assert conn.execute("SELECT name FROM barcodes WHERE value='0007-CI'").fetchone()
        print("SQLITE_CATALOG_SETTINGS_ACCESS_OK", action)
    finally:
        repo.close()


async def workers():
    from PIL import Image, ImageDraw, ImageFont
    from pypdf import PdfReader
    from document_media import FONT
    from document_ipc import exchange

    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(8)
        conn.connect("/run/cugam-document.sock")
        conn.sendall(b"H\x00\x00\x00\x011")
        with conn.makefile("rb") as reader:
            size = struct.unpack(">I", reader.read(4))[0]
            assert json.loads(reader.read(size)) == {"status": "ok"}
    with Image.new("RGB", (1300, 150), "white") as frame:
        ImageDraw.Draw(frame).text((25, 35), MARKER, font=ImageFont.truetype(str(FONT), 66), fill="black")
        jpeg, png = BytesIO(), BytesIO()
        frame.save(jpeg, "JPEG")
        frame.save(png, "PNG")
    for request, source in (({"op": "photo_pdf"}, jpeg),
                            ({"op": "ocr_pdf", "options": {"lang": "rus+eng"}}, png)):
        result = await exchange(request, [source.getvalue()], 38)
        assert result.get("format") == "pdf", result.get("error")
        pages = PdfReader(BytesIO(b64decode(result["content"]))).pages
        assert len(pages) == 1
        if request["op"] == "ocr_pdf":
            found = " ".join(pages[0].extract_text().split())
            assert "SAMPLE 071" in found, repr(found)  # Только синтетические данные.
        await asyncio.sleep(.5)
    print("INSTALLED_BOTH_WORKERS_PDF_AND_OCR_OK")

    def sort_document():
        numbers = [f"{value:05}" for value in range(1499, -1, -1)]
        payload = json.dumps({"items": [{"kind": "text", "opts": {},
                              "data": b64encode("\n".join(numbers).encode()).decode()}],
                              "mode": "asc", "limit": len(numbers), "expected": None}).encode()
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(12)
            conn.connect("/run/cugam-document.sock")
            conn.sendall(b"D" + struct.pack(">I", len(payload)) + payload)
            with conn.makefile("rb") as reader:
                size = struct.unpack(">I", reader.read(4))[0]
                response = json.loads(reader.read(size))
        values = response["outputs"][0]["data"][0]
        assert values == list(reversed(numbers))

    def poll_api():
        samples = []
        for _ in range(24):
            start = perf_counter()
            with urlopen("http://localhost:8765/api/v1/health", timeout=3) as response:
                assert response.read() == b'{"status":"ok"}'
            samples.append((perf_counter() - start) * 1000)
            sleep(.025)
        return sorted(samples)[22]

    started = perf_counter()
    _, outcome, p95 = await asyncio.gather(
        asyncio.to_thread(sort_document),
        exchange({"op":"ocr_txt", "options":{"lang":"rus+eng"}}, [png.getvalue()], 38),
        asyncio.to_thread(poll_api),
    )
    assert outcome.get("format") == "txt" and b"SAMPLE 071" in b64decode(outcome["content"])
    await asyncio.sleep(.5)
    assert "capabilities" in await exchange({"op": "capabilities"}, [], 8)
    print(f"CONCURRENT_WORKERS_OK wall_seconds={perf_counter() - started:.3f} http_health_p95_ms={p95:.2f} requests=24")


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "telegram":
        with ThreadingHTTPServer(("127.0.0.1", 18766), TelegramFixture) as server:
            server.serve_forever()
    elif command == "deny":
        deny()
    else:
        sys.path.insert(0, str(ROOT))
        if command == "bot":
            run_bot()
        elif command == "workers":
            asyncio.run(workers())
        else:
            data(command)
