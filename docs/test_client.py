"""Контролируемый клиент Android-контракта. Использует только синтетические строки."""

import argparse
from hashlib import sha256
from secrets import token_urlsafe
from time import sleep

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("origin")
    parser.add_argument("telegram_id", type=int)
    args = parser.parse_args()
    if not args.origin.startswith(("https://", "http://localhost:")):
        parser.error("Укажи HTTPS или localhost через SSH-туннель.")
    verifier = token_urlsafe(32)
    with httpx.Client(base_url=args.origin.rstrip("/") + "/api/v1/", timeout=12) as client:
        link = client.post("auth/link/start", json={
            "telegram_id": args.telegram_id, "device_name": "Клиент синтетической проверки",
            "app_version": "test-client", "proof_sha256": sha256(verifier.encode("ascii")).hexdigest(),
        })
        link.raise_for_status()
        body = link.json()
        print(body["telegram_url"])
        input("Подтверди подключение в Telegram и нажми Enter. ")
        response = client.post("auth/link/exchange", json={"challenge": body["challenge"], "verifier": verifier})
        response.raise_for_status()
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        try:
            for endpoint in ("auth/me", "catalog", "features", "sync"):
                reply = client.get(endpoint)
                reply.raise_for_status()
                print(endpoint, reply.status_code)
            key = token_urlsafe(18)
            payload = {
                "request_id": key, "mode": "pairs",
                "report": {"matched": 2, "expected": 2, "missing_count": 0, "extra_count": 0},
                "first": ["DEMO-001", "DEMO-002", "DEMO-001", "DEMO-002"],
            }
            try:
                client.post("telegram/exports", json=payload).raise_for_status()
            except httpx.TransportError:
                print("Ответ при отправке потерян. Проверяю статус исходного задания.")
            terminal = {"delivered", "partially_delivered", "failed", "delivery_unknown", "cancelled", "expired"}
            confirmed = None
            for _ in range(64):
                try:
                    reply = client.get("telegram/exports/" + key)
                except httpx.TransportError:
                    sleep(2)
                    continue
                if reply.status_code == 404:
                    print("Статус доставки неизвестен. Проверьте сообщения в Telegram перед ручным повтором.")
                    if confirmed is not None:
                        print(f"Последнее известное число подтверждённых частей — {confirmed}.")
                    return 1
                reply.raise_for_status()
                state = reply.json()
                confirmed = state["confirmed_parts"]
                if state["status"] in terminal:
                    print(state)
                    if state["status"] in {"delivery_unknown", "partially_delivered"}:
                        print("Проверьте Telegram перед ручным повтором.")
                    return state["status"] != "delivered"
                sleep(2)
            print("Время ожидания истекло. Проверьте Telegram перед ручным повтором.")
            return 1
        finally:
            client.post("auth/logout").raise_for_status()


if __name__ == "__main__":
    raise SystemExit(main())
