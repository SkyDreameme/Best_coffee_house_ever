"""Local, disposable rehearsal environment. Never connects to Telegram."""
import os
import secrets
import tempfile
from pathlib import Path

import uvicorn
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient
from starlette.middleware.trustedhost import TrustedHostMiddleware


def run(folder):
    os.environ.update(DATABASE_PATH=str(Path(folder) / "preview.db"), BOT_TOKEN="",
                      SECRET_KEY=secrets.token_hex(32), MANAGER_PASSWORD=secrets.token_hex(4),
                      BARISTA_PASSWORD=secrets.token_hex(4), DEMO_TIME="2026-11-03T08:20:00")
    from core.storage import ROOT, demo, seed
    from web.api import app, guest_notifications
    from web.guest import respond

    seed()
    guests = demo("users")["guests"]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.get("/preview")
    def preview():
        return FileResponse(ROOT / "scripts/preview.html")

    @app.post("/preview/{index}")
    def interact(index: int, body: dict):
        person = guests[index]
        return respond(TestClient(app, base_url="http://127.0.0.1"), person["tg_id"], person["name"], body["action"])

    @app.get("/preview/{index}/events")
    def events(index: int, after: int = 0):
        from fastapi import HTTPException
        try:
            return guest_notifications(guests[index]["tg_id"], after)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            return []

    print("Панель http://127.0.0.1:8000/")
    for role in ("manager", "barista"):
        print(role, os.environ[role.upper()+"_PASSWORD"], flush=True)
    print("Гость  http://127.0.0.1:8000/preview")
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        run(folder)
