"""
Scheduled Google Sheets export of open tickets for ONE server.

Runs four times a day (04:00, 10:00, 16:00, 22:00 America/New_York) and
overwrites two tabs in the spreadsheet set by TICKET_SHEET_ID:

    Summary  - ticket count per tracked category
    Tickets  - every ticket channel with a link, days open, and time since
               the last moderator ('Sent') reply

Everything is hard-scoped to GUILD_ID; no other server is ever read.
Needs GOOGLE_SERVICE_ACCOUNT_FILE and TICKET_SHEET_ID in .env. If either is
missing the cog still loads (so startup isn't blocked) and the export is
skipped with a warning.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, time, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from utils import checks, sheets_queries
from utils.google_sheets import SheetsClient
from utils.logger import *

GUILD_ID = 549701425958223895
CATEGORY_IDS = (1365727768393945119, 1380676461857345628)

ET = ZoneInfo("America/New_York")
RUN_TIMES = [time(hour=h, tzinfo=ET) for h in (4, 10, 16, 22)]

SUMMARY_TAB = "Summary"
TICKETS_TAB = "Tickets"
QUERY_TIMEOUT = 30


def _text(value) -> str:
    """Force a cell to plain text (keeps 18-digit IDs from becoming numbers)."""
    return f"'{value}"


def _et(dt: datetime) -> str:
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M")


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _as_utc(value) -> Optional[datetime]:
    """DB timestamps are naive UTC; Redis-era rows may come back as strings."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return value.replace(tzinfo=timezone.utc)


class SheetsExport(commands.Cog):
    """Ticket snapshot export to Google Sheets for a single server."""

    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.user_names: Dict[int, str] = {}
        self.client: Optional[SheetsClient] = None

    async def cog_load(self):
        # Never raise here: a failed cog load aborts the whole bot's startup.
        sa_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")
        sheet_id = os.getenv("TICKET_SHEET_ID")

        if not sa_file or not sheet_id:
            logger.warning(
                "Sheets export disabled: GOOGLE_SERVICE_ACCOUNT_FILE or "
                "TICKET_SHEET_ID is not set"
            )
            return

        # Relative paths are taken from the repo root, not the launch folder.
        if not os.path.isabs(sa_file):
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            sa_file = os.path.join(repo_root, sa_file)

        try:
            self.client = SheetsClient(sa_file, sheet_id)
        except Exception as e:
            logger.error(f"Sheets export disabled: could not load service account: {e}")
            return

        self.scheduled_export.start()

    async def cog_unload(self):
        self.scheduled_export.cancel()

    # ------------------------------------------------------------- schedule

    @tasks.loop(time=RUN_TIMES)
    async def scheduled_export(self):
        try:
            await self.run_export()
        except Exception as e:
            # Swallow so one bad run doesn't stop the loop for good.
            logger.exception(f"Scheduled sheets export failed: {e}")

    @scheduled_export.before_loop
    async def before_scheduled_export(self):
        await self.bot.wait_until_ready()

    # --------------------------------------------------------------- export

    async def run_export(self) -> int:
        """Build and upload both tabs. Returns the number of tickets exported."""
        if self.client is None:
            raise RuntimeError("Sheets export is not configured")

        async with self.lock:
            guild = self.bot.get_guild(GUILD_ID)
            if guild is None:
                logger.warning(f"Sheets export skipped: bot is not in guild {GUILD_ID}")
                return 0

            categories: List[discord.CategoryChannel] = []
            for category_id in CATEGORY_IDS:
                category = guild.get_channel(category_id)
                if not isinstance(category, discord.CategoryChannel):
                    logger.warning(f"Sheets export: category {category_id} not found")
                    continue
                if category.guild.id != GUILD_ID:
                    continue
                categories.append(category)

            channels = [c for cat in categories for c in cat.text_channels]
            channel_ids = [c.id for c in channels]

            tickets = {}
            last_replies = {}
            if channel_ids:
                # Recent messages sit in Redis until 20 build up; write them
                # out so the latest mod replies are counted.
                await self.bot.data_manager.flush_messages_v2()

                for row in await self._query(
                    sheets_queries.ticket_rows(GUILD_ID, channel_ids)
                ) or []:
                    tickets[int(row[0])] = (_as_utc(row[1]), int(row[2]))

                for row in await self._query(
                    sheets_queries.last_mod_replies(GUILD_ID, channel_ids)
                ) or []:
                    last_replies[int(row[0])] = _as_utc(row[1])

            now = datetime.now(timezone.utc)
            summary = await self._summary_rows(categories, now)
            ticket_rows = await self._ticket_rows(
                guild, categories, tickets, last_replies, now
            )

            await self.client.replace_tabs(
                {SUMMARY_TAB: summary, TICKETS_TAB: ticket_rows}
            )
            logger.success(f"Sheets export complete: {len(channels)} tickets")
            return len(channels)

    async def _query(self, built):
        query, params = built
        return await self.bot.data_manager.execute_query(
            query, True, False, params, timeout=QUERY_TIMEOUT
        )

    async def _summary_rows(self, categories, now) -> List[list]:
        rows = [["Category", "Category ID", "Open tickets"]]
        total = 0
        for category in categories:
            count = len(category.text_channels)
            total += count
            rows.append([category.name, _text(category.id), count])
        rows.append(["Total", "", total])
        rows.append([])
        rows.append(["Last updated (ET)", _et(now)])
        return rows

    async def _ticket_rows(self, guild, categories, tickets, last_replies, now):
        header = [
            "Category",
            "Ticket",
            "Opener",
            "Days open",
            "Last mod reply (ET)",
            "Time since mod reply",
        ]
        body = []

        for category in categories:
            rows = []
            for channel in category.text_channels:
                opened, opener_id = tickets.get(channel.id, (None, None))
                if opened is None:
                    # Not tracked in tickets_v2: fall back to channel creation.
                    opened = channel.created_at

                days_open = round((now - opened).total_seconds() / 86400, 1)
                url = f"https://discord.com/channels/{guild.id}/{channel.id}"
                link = f'=HYPERLINK("{url}", "#{channel.name.replace(chr(34), chr(34) * 2)}")'
                opener = await self._user_name(opener_id) if opener_id else "Unknown"

                replied = last_replies.get(channel.id)
                if replied:
                    last_reply = _et(replied)
                    since = _duration((now - replied).total_seconds())
                else:
                    last_reply = "No mod reply"
                    since = "No mod reply"

                rows.append(
                    [category.name, link, opener, days_open, last_reply, since]
                )

            # Oldest tickets first within each category.
            rows.sort(key=lambda r: -r[3])
            body.extend(rows)

        return [header] + body

    async def _user_name(self, user_id: int) -> str:
        if user_id in self.user_names:
            return self.user_names[user_id]

        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.HTTPException:
                return _text(user_id)

        self.user_names[user_id] = user.name
        return user.name

    # -------------------------------------------------------------- command

    @commands.command(name="sheetexport")
    @checks.is_owner()
    async def sheet_export(self, ctx):
        """Run the Google Sheets ticket export now (owner only, home server only)."""
        if ctx.guild is None or ctx.guild.id != GUILD_ID:
            return

        if self.client is None:
            await ctx.send(
                "❌ Sheets export is not configured "
                "(set GOOGLE_SERVICE_ACCOUNT_FILE and TICKET_SHEET_ID)"
            )
            return

        message = await ctx.send("⏳ Exporting tickets to Google Sheets...")
        try:
            count = await self.run_export()
        except Exception as e:
            logger.exception(f"Manual sheets export failed: {e}")
            await message.edit(content=f"❌ Export failed: {e}")
            return

        await message.edit(content=f"✅ Exported {count} tickets to Google Sheets")


async def setup(bot):
    await bot.add_cog(SheetsExport(bot))
