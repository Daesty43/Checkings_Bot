"""WarEra -> Discord: reports new players, new citizens and departures for one country."""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
CHANNEL_ID = int(os.getenv("CHANNEL_ID") or 0)
API_KEY = os.getenv("WARERA_API_KEY", "")
COUNTRY_NAME = os.getenv("COUNTRY_NAME", "Ethiopia")
POLL_MINUTES = float(os.getenv("POLL_MINUTES") or 5)
NEW_PLAYER_HOURS = float(os.getenv("NEW_PLAYER_HOURS") or 48)

API = "https://api2.warera.io/trpc"
STATE_FILE = Path(__file__).with_name("state.json")
log = logging.getLogger("warera-bot")


async def api(session, procedure, **params):
    query = {"input": json.dumps(params)} if params else None
    for attempt in range(4):
        async with session.get(f"{API}/{procedure}", params=query) as r:
            if r.status == 429 or r.status >= 500:
                await asyncio.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            return (await r.json())["result"]["data"]
    raise RuntimeError(f"{procedure} kept failing")


async def find_countries(session):
    data = await api(session, "country.getAllCountries")
    items = data.values() if isinstance(data, dict) else data
    return {c["_id"]: c["name"] for c in items}


async def member_ids(session, country_id):
    ids, cursor = set(), None
    while True:
        params = {"countryId": country_id, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = await api(session, "user.getUsersByCountry", **params)
        ids.update(u["_id"] for u in page["items"])
        cursor = page.get("nextCursor")
        if not cursor:
            return ids


def is_new_player(user, now=None):
    created = user.get("createdAt")
    if not created:
        return False
    created = datetime.fromisoformat(created.replace("Z", "+00:00"))
    return (now or datetime.now(timezone.utc)) - created <= timedelta(hours=NEW_PLAYER_HOURS)


def make_embed(title, colour, user, uid, note):
    name = discord.utils.escape_markdown(user.get("username") or uid)
    embed = discord.Embed(
        title=title,
        description=f"**[{name}](https://app.warera.io/user/{uid})** {note}",
        colour=colour,
        timestamp=datetime.now(timezone.utc),
    )
    level = (user.get("leveling") or {}).get("level")
    if level is not None:
        embed.add_field(name="Level", value=str(level))
    if user.get("avatarUrl"):
        embed.set_thumbnail(url=user["avatarUrl"])
    return embed


async def check(session, send, state_file=STATE_FILE):
    countries = await find_countries(session)
    home = next((i for i, n in countries.items() if n.lower() == COUNTRY_NAME.lower()), None)
    if not home:
        raise RuntimeError(f"Country {COUNTRY_NAME!r} not found")
    current = await member_ids(session, home)

    if not state_file.exists():  # first run: remember everyone, announce nothing
        state_file.write_text(json.dumps(sorted(current)))
        log.info("Baseline saved: %d players", len(current))
        return
    known = set(json.loads(state_file.read_text()))

    for uid in (current - known) | (known - current):
        try:
            user = await api(session, "user.getUserById", userId=uid)
            now_in = user.get("country")
            if uid in current and uid not in known:
                if is_new_player(user):
                    await send(make_embed("🆕 New player", 0x2ECC71, user, uid, f"just joined {COUNTRY_NAME}!"))
                else:
                    await send(make_embed("🛂 New citizen", 0x3498DB, user, uid, f"became a citizen of {COUNTRY_NAME}."))
                known.add(uid)
            elif uid not in current:
                if now_in == home:  # still a citizen: the list was incomplete
                    continue
                where = countries.get(now_in, "an unknown country")
                await send(make_embed("👋 Citizen left", 0xE74C3C, user, uid, f"left {COUNTRY_NAME} for {where}."))
                known.discard(uid)
        except Exception:
            log.exception("Could not process %s; will retry next round", uid)
            continue
        state_file.write_text(json.dumps(sorted(known)))
        await asyncio.sleep(1)


class Bot(discord.Client):
    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            headers={"X-API-Key": API_KEY}, timeout=aiohttp.ClientTimeout(total=30))
        self.poll.start()

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll(self):
        try:
            channel = self.get_channel(CHANNEL_ID) or await self.fetch_channel(CHANNEL_ID)
            await check(self.session, lambda e: channel.send(embed=e))
        except Exception:
            log.exception("Check failed; trying again next round")

    @poll.before_loop
    async def before_poll(self):
        await self.wait_until_ready()

    async def close(self):
        await self.session.close()
        await super().close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not (DISCORD_TOKEN and CHANNEL_ID and API_KEY):
        raise SystemExit("Fill in DISCORD_TOKEN, CHANNEL_ID and WARERA_API_KEY in .env")
    Bot(intents=discord.Intents.default()).run(DISCORD_TOKEN, log_handler=None)
