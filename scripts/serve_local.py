"""The API on the laptop, without the outbox worker.

    PYTHONPATH=. .venv/bin/python -m scripts.serve_local      # http://127.0.0.1:8000

There is one database, the live one. A second outbox worker on the Mac would
compete with Render's for reminders and automations (and run whatever branch
is checked out), so only the HTTP routes run here: enough for the dashboard's
Analist tab on `npm run dev`.
"""

import asyncio

import uvicorn

from app.events import bus


async def _idle(*args, **kwargs) -> None:
    await asyncio.Event().wait()


bus.run_forever = _idle

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, log_level="info")
