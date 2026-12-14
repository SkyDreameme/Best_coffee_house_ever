import asyncio
import json
import time
from urllib.request import Request, urlopen

from core.storage import transaction

POLL_SECONDS = 1
LEASE_SECONDS = 30
BATCH_SIZE = 10

PENDING = """
    SELECT id, guest, message, attempts, kind, order_id FROM guest_events
    WHERE delivered_at IS NULL AND retry_after<=? ORDER BY id LIMIT ?
"""


def claim_events():
    now = int(time.time())
    with transaction() as db:
        if not db.execute(PENDING, (now, 1)).fetchone():
            return []
    with transaction(True) as db:
        events = db.execute(PENDING, (now, BATCH_SIZE)).fetchall()
        db.executemany("UPDATE guest_events SET retry_after=? WHERE id=?",
                       [(now + LEASE_SECONDS, event["id"]) for event in events])
        return events


def send_message(token, guest, message, order_id=None):
    body = {"chat_id": guest, "text": message}
    if order_id is not None:
        body["reply_markup"] = {"inline_keyboard": [[
            {"text": "Выбрать другое время", "callback_data": f"move:{order_id}"}
        ]]}
    payload = json.dumps(body).encode("utf-8")
    request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                      headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=2) as response:
            return json.load(response).get("ok") is True
    except (OSError, ValueError):
        return False


def deliver(token, event):
    args = [token, event["guest"], event["message"]]
    if event["kind"] == "slot.closed":
        args.append(event["order_id"])
    sent = send_message(*args)
    now = int(time.time())
    with transaction(True) as db:
        if sent:
            db.execute("UPDATE guest_events SET delivered_at=? WHERE id=?", (now, event["id"]))
        else:
            delay = min(300, 2 ** min(event["attempts"] + 1, 9))
            db.execute("UPDATE guest_events SET attempts=attempts+1,retry_after=? WHERE id=?",
                       (now + delay, event["id"]))


async def delivery_worker(stop, token):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            events = await asyncio.to_thread(claim_events)
            await asyncio.gather(*(asyncio.to_thread(deliver, token, event) for event in events))
