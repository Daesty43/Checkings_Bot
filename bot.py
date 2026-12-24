"""WarEra -> Discord: reports new players, new citizens and departures for one country."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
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


class Bot(commands.Bot):
    synced = False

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

    async def on_ready(self):
        if self.synced:
            return
        for guild in self.guilds:  # slash commands show up right away
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        self.synced = True
        log.info("Commands synced")

    async def close(self):
        await self.session.close()
        await super().close()


LOG_CHANNEL = "logs"
INVITE = re.compile(r"(discord\.gg/|discord(app)?\.com/invite/)", re.I)
db = sqlite3.connect(Path(__file__).with_name("bot.db"))
db.execute("CREATE TABLE IF NOT EXISTS xp (guild INT, user INT, xp INT, PRIMARY KEY (guild, user))")
db.execute("CREATE TABLE IF NOT EXISTS warns (guild INT, user INT, reason TEXT)")
db.commit()
last_xp = {}

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = Bot(command_prefix=commands.when_mentioned, intents=intents)


async def modlog(guild, text):
    channel = discord.utils.get(guild.text_channels, name=LOG_CHANNEL)
    if channel:
        await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())


def level_of(xp):
    return int((xp / 100) ** 0.5)


async def allowed(i, member):
    """Stop staff acting on people at or above their own role, or above the bot."""
    if member == i.guild.owner or member.top_role >= i.guild.me.top_role or (
        i.user != i.guild.owner and member.top_role >= i.user.top_role
    ):
        await i.response.send_message("That member's role is too high.", ephemeral=True)
        return False
    return True


# ---------- Moderation ----------
@bot.tree.command(description="Kick a member")
@app_commands.default_permissions(kick_members=True)
async def kick(i: discord.Interaction, member: discord.Member, reason: str = "No reason"):
    if await allowed(i, member):
        await member.kick(reason=reason)
        await i.response.send_message(f"Kicked {member}.")
        await modlog(i.guild, f"{i.user} kicked {member}: {reason}")


@bot.tree.command(description="Ban a member")
@app_commands.default_permissions(ban_members=True)
async def ban(i: discord.Interaction, member: discord.Member, reason: str = "No reason"):
    if await allowed(i, member):
        await member.ban(reason=reason)
        await i.response.send_message(f"Banned {member}.")
        await modlog(i.guild, f"{i.user} banned {member}: {reason}")


@bot.tree.command(description="Time out a member")
@app_commands.default_permissions(moderate_members=True)
async def timeout(i: discord.Interaction, member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason"):
    if await allowed(i, member):
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await i.response.send_message(f"Timed out {member} for {minutes} min.")
        await modlog(i.guild, f"{i.user} timed out {member}: {reason}")


@bot.tree.command(description="Delete recent messages")
@app_commands.default_permissions(manage_messages=True)
async def clear(i: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await i.response.defer(ephemeral=True)
    deleted = await i.channel.purge(limit=amount)
    await i.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)


@bot.tree.command(description="Warn a member")
@app_commands.default_permissions(moderate_members=True)
async def warn(i: discord.Interaction, member: discord.Member, reason: str):
    if await allowed(i, member):
        db.execute("INSERT INTO warns VALUES (?, ?, ?)", (i.guild.id, member.id, reason))
        db.commit()
        await i.response.send_message(f"Warned {member.mention}: {reason}")
        await modlog(i.guild, f"{i.user} warned {member}: {reason}")


@bot.tree.command(description="List a member's warnings")
@app_commands.default_permissions(moderate_members=True)
async def warnings(i: discord.Interaction, member: discord.Member):
    rows = db.execute("SELECT reason FROM warns WHERE guild=? AND user=?",
                      (i.guild.id, member.id)).fetchall()
    text = "\n".join(f"- {r[0]}" for r in rows) or "No warnings."
    await i.response.send_message(text[:2000], ephemeral=True)


# ---------- Levels ----------
@bot.tree.command(description="Show XP and level")
async def rank(i: discord.Interaction, member: discord.Member = None):
    member = member or i.user
    row = db.execute("SELECT xp FROM xp WHERE guild=? AND user=?",
                     (i.guild.id, member.id)).fetchone()
    xp = row[0] if row else 0
    await i.response.send_message(f"{member.display_name}: level {level_of(xp)}, {xp} XP")


@bot.tree.command(description="Top 10 members")
async def leaderboard(i: discord.Interaction):
    rows = db.execute("SELECT user, xp FROM xp WHERE guild=? ORDER BY xp DESC LIMIT 10",
                      (i.guild.id,)).fetchall()
    text = "\n".join(f"{n}. <@{u}>: {x} XP" for n, (u, x) in enumerate(rows, 1)) or "No XP yet."
    await i.response.send_message(text, allowed_mentions=discord.AllowedMentions.none())


# ---------- Events ----------
@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return
    if INVITE.search(message.content) and not message.author.guild_permissions.manage_messages:
        await message.delete()
        await message.channel.send(f"{message.author.mention}, invite links aren't allowed.",
                                   delete_after=5)
        return

    key = (message.guild.id, message.author.id)
    if time.time() - last_xp.get(key, 0) < 60:  # XP once a minute
        return
    last_xp[key] = time.time()
    row = db.execute("SELECT xp FROM xp WHERE guild=? AND user=?", key).fetchone()
    old = row[0] if row else 0
    new = old + 20
    db.execute("INSERT OR REPLACE INTO xp VALUES (?, ?, ?)", (*key, new))
    db.commit()
    if level_of(new) > level_of(old):
        await message.channel.send(f"{message.author.mention} reached level {level_of(new)}!")


@bot.event
async def on_member_join(member):
    if member.guild.system_channel:
        await member.guild.system_channel.send(f"Welcome, {member.mention}!")
    await modlog(member.guild, f"{member} joined.")


@bot.event
async def on_member_remove(member):
    await modlog(member.guild, f"{member} left.")


@bot.event
async def on_message_delete(message):
    if message.guild and not message.author.bot:
        await modlog(message.guild, f"Deleted in {message.channel.mention} by "
                                 f"{message.author}: {message.content}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not (DISCORD_TOKEN and CHANNEL_ID and API_KEY):
        raise SystemExit("Fill in DISCORD_TOKEN, CHANNEL_ID and WARERA_API_KEY in .env")
    bot.run(DISCORD_TOKEN, log_handler=None)
