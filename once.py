"""Run one check and exit (for GitHub Actions)."""
import asyncio
import logging

import aiohttp
import discord

import bot


async def main():
    client = discord.Client(intents=discord.Intents.none())
    async with client:
        await client.login(bot.DISCORD_TOKEN)
        channel = await client.fetch_channel(bot.CHANNEL_ID)
        async with aiohttp.ClientSession(
                headers={"X-API-Key": bot.API_KEY}, timeout=aiohttp.ClientTimeout(total=30)) as session:
            await bot.check(session, lambda e: channel.send(embed=e))


logging.basicConfig(level=logging.INFO)
asyncio.run(main())
