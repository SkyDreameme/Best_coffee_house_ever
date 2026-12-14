"""Run a single long-polling process alongside the API."""
import os
import time

import httpx

from web.guest import respond


def handle(api, telegram, update):
    callback = update.get("callback_query", {})
    message = callback.get("message") or update.get("message", {})
    if message.get("chat", {}).get("type") != "private":
        return
    sender = (callback or message)["from"]
    uid = sender["id"]
    allowed = {x.strip() for x in os.getenv("GUEST_TG_IDS", "").split(",") if x.strip()}
    if allowed and str(uid) not in allowed:
        return
    payload = {"chat_id": uid}
    if callback:
        telegram.post("answerCallbackQuery", json={"callback_query_id": callback["id"]})
        payload["message_id"] = message["message_id"]
        action = callback.get("data", "")
    else:
        action = "/start" if message.get("text", "").split()[:1] == ["/start"] else "help"
    payload.update(respond(api, uid, sender["first_name"], action))
    if callback:
        result = telegram.post("editMessageText", json=payload)
        if result.is_success or "message is not modified" in result.text:
            return
        del payload["message_id"]
    telegram.post("sendMessage", json=payload).raise_for_status()


def main():
    if not os.getenv("SECRET_KEY") or not os.getenv("BOT_TOKEN"):
        raise SystemExit("Заполните SECRET_KEY и BOT_TOKEN в .env")
    offset = 0
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as api, \
            httpx.Client(base_url=f'https://api.telegram.org/bot{os.environ["BOT_TOKEN"]}/', timeout=35) as tg:
        while True:
            try:
                response = tg.post("getUpdates", json={"offset": offset, "timeout": 25,
                                   "allowed_updates": ["message", "callback_query"]})
                for update in response.raise_for_status().json()["result"]:
                    offset = update["update_id"] + 1
                    handle(api, tg, update)
            except httpx.HTTPError:
                print("Ошибка связи. Проверьте запуск API, доступ к Telegram и токен.")
                time.sleep(3)


if __name__ == "__main__":
    main()
