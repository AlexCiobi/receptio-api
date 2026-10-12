"""Connect a LiveKit phone number to our own voice agent, for one business.

    .venv-phone/bin/python -m scripts.phone_line            # the only number, DentPlus
    .venv-phone/bin/python -m scripts.phone_line --number +1... --slug dentplus

Idempotent. It makes sure there is one dispatch rule that opens a room per
call and sends the agent `settings.phone_agent_name` into it, assigns the
number to that rule (through the `lk` CLI: the Python SDK has no phone-number
API yet), and writes the number to the business's `own_voice_number`, which
is how the agent knows whose line it is answering. The Vapi number is not
touched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess

import certifi

os.environ.setdefault("SSL_CERT_FILE", certifi.where())

import asyncpg  # noqa: E402
from livekit import api  # noqa: E402

from app.config import settings

RULE_NAME = "receptio-phone"


def _lk(*args: str) -> str:
    env = {
        **os.environ,
        "LIVEKIT_URL": settings.livekit_url,
        "LIVEKIT_API_KEY": settings.livekit_api_key,
        "LIVEKIT_API_SECRET": settings.livekit_api_secret,
    }
    return subprocess.run(["lk", *args], env=env, capture_output=True, text=True, check=True).stdout


async def _rule(lk: api.LiveKitAPI) -> str:
    rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
    for r in rules.items:
        if r.name == RULE_NAME:
            return r.sip_dispatch_rule_id
    rule = await lk.sip.create_dispatch_rule(
        api.CreateSIPDispatchRuleRequest(
            dispatch_rule=api.SIPDispatchRuleInfo(
                name=RULE_NAME,
                rule=api.SIPDispatchRule(dispatch_rule_individual=api.SIPDispatchRuleIndividual(room_prefix="call-")),
                room_config=api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=settings.phone_agent_name)]),
            )
        )
    )
    return rule.sip_dispatch_rule_id


def _numbers() -> list[dict]:
    data = json.loads(_lk("number", "list", "--json") or "{}")
    items = data.get("items") or data.get("phone_numbers") or data.get("phoneNumbers") or (data if isinstance(data, list) else [])
    return items


async def main(number: str | None, slug: str) -> None:
    lk = api.LiveKitAPI(settings.livekit_url, settings.livekit_api_key, settings.livekit_api_secret)
    try:
        rule_id = await _rule(lk)
    finally:
        await lk.aclose()
    print("dispatch rule:", RULE_NAME, rule_id)

    numbers = _numbers()
    def e164(n: dict) -> str:
        return n.get("e164_format") or n.get("e164Format") or n.get("number") or n.get("phone_number") or ""
    print("numbers on the project:", [e164(n) for n in numbers])
    if number is None:
        if len(numbers) != 1:
            raise SystemExit("pass --number: the project has %d numbers" % len(numbers))
        number = e164(numbers[0])
    assigned = next((n for n in numbers if e164(n) == number), {})
    if rule_id in json.dumps(assigned):
        print("already assigned", number, "->", rule_id)
    else:
        try:
            _lk("number", "update", "--number", number, "--sip-dispatch-rule-id", rule_id)
            print("assigned", number, "->", rule_id)
        except subprocess.CalledProcessError:
            # 12 Oct: `lk number update` answered "invalid_argument" for a
            # number the dashboard then assigned without complaint.
            print(f"could not assign through the CLI: in the dashboard, Telephony > Phone Numbers > {number} > "
                  f"Configure with existing dispatch rules > {RULE_NAME}")

    conn = await asyncpg.connect(settings.database_url, statement_cache_size=0)
    try:
        await conn.execute("update businesses set own_voice_number = null where own_voice_number = $1 and slug <> $2", number, slug)
        row = await conn.fetchrow(
            "update businesses set own_voice_number = $1 where slug = $2 returning slug, voice_number, own_voice_number",
            number,
            slug,
        )
    finally:
        await conn.close()
    print("business:", dict(row) if row else f"no business with slug {slug!r}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--number")
    p.add_argument("--slug", default="dentplus")
    a = p.parse_args()
    asyncio.run(main(a.number, a.slug))
