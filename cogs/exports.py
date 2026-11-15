import inspect
from typing import List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from classes.embeds import Embeds
from classes.error_handler import *
from utils import checks, csv_write, export_queries, orphan_types, timeframes
from utils import mod_breakdown, mod_export_queries, type_breakdown
from utils.helpers import *
from utils.logger import *

QUERY_TIMEOUT = 45
MAX_ROWS = 60000


class Exports(commands.Cog):
    """CSV exports built on date ranges."""

    def __init__(self, bot):
        self.bot = bot
        self._timeout_supported = None

    async def run_query(self, built):
        query, params = built

        if self._timeout_supported is None:
            signature = inspect.signature(self.bot.data_manager.execute_query)
            self._timeout_supported = "timeout" in signature.parameters

        if self._timeout_supported:
            return await self.bot.data_manager.execute_query(
                query, True, False, params, timeout=QUERY_TIMEOUT
            )
        return await self.bot.data_manager.execute_query(query, True, False, params)

    async def resolve_guilds(self, servers, current, window):
        """Turn the servers argument into guild IDs."""
        unknown = []

        if not servers or not servers.strip():
            return [current.id], unknown

        text = servers.strip()

        if text.casefold() == "all":
            result = await self.run_query(
                export_queries.guilds_in_range(window.start_utc, window.end_utc)
            )
            return [int(row[0]) for row in result or []], unknown

        result = await self.run_query(export_queries.known_guild_ids())
        known = {int(row[0]) for row in result or []}

        guild_ids = []
        for piece in text.replace(" ", ",").split(","):
            if not piece:
                continue
            try:
                guild_id = int(piece)
            except ValueError:
                unknown.append(piece)
                continue
            if guild_id not in known:
                unknown.append(piece)
                continue
            if guild_id not in guild_ids:
                guild_ids.append(guild_id)

        return guild_ids, unknown

    def guild_name(self, guild_id: int) -> str:
        """Names come from the cache when this bot shares the guild, and fall
        back to the ID when it does not. There is no guild name in the schema."""
        guild = self.bot.get_guild(guild_id)
        return guild.name if guild else str(guild_id)


    @app_commands.command(
        name="export_type_stats",
        description="CSV of per-ticket-type statistics across a date range",
    )
    @checks.is_admin_app()
    @checks.is_guild_app()
    @app_commands.describe(
        start_date="First day of the range, as YYYY-MM-DD",
        end_date="Last day of the range, as YYYY-MM-DD",
        group_by="Split the range into buckets (default: one row per type)",
        time_zone="Timezone used for day and week boundaries (default UTC)",
        servers="Comma separated guild IDs, or 'all' for every server with"
        " data. Defaults to this server.",
    )
    @app_commands.choices(
        group_by=[
            app_commands.Choice(name="Whole range", value="None"),
            app_commands.Choice(name="Week (ISO)", value="Week"),
            app_commands.Choice(name="Month", value="Month"),
            app_commands.Choice(name="Day", value="Day"),
        ],
        time_zone=[
            app_commands.Choice(name="UTC", value="UTC"),
            app_commands.Choice(name="US Eastern", value="US Eastern"),
            app_commands.Choice(name="US Pacific", value="US Pacific"),
            app_commands.Choice(name="UK", value="UK"),
        ],
    )
    async def export_type_stats(
        self,
        interaction: discord.Interaction,
        start_date: str,
        end_date: str,
        group_by: Optional[discord.app_commands.Choice[str]] = None,
        time_zone: Optional[discord.app_commands.Choice[str]] = None,
        servers: Optional[str] = None,
    ):
        try:
            await interaction.response.defer()
            await self.bot.data_manager.flush_messages()

            tz_value = time_zone.value if time_zone else "UTC"
            bucket_mode = group_by.value if group_by else "None"

            try:
                window = timeframes.build_window(start_date, end_date, tz_value)
                buckets = timeframes.iter_buckets(window, bucket_mode)
            except timeframes.RangeError as e:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description=f"❌ {e}", color=discord.Color.red()
                    ),
                    ephemeral=True,
                )
                return

            guild_ids, unknown = await self.resolve_guilds(
                servers, interaction.guild, window
            )
            if not guild_ids:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description="❌ No valid servers to export."
                        " Pass guild IDs with ticket data, or `all`.",
                        color=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return

            rows: List[list] = []
            unresolved: List[str] = []
            total_opened = 0
            total_closed = 0

            for guild_id in guild_ids:
                opened = await self.run_query(
                    export_queries.opened_tickets(
                        guild_id, window.start_utc, window.end_utc
                    )
                )
                closed = await self.run_query(
                    export_queries.closed_tickets(
                        guild_id, window.start_utc, window.end_utc
                    )
                )
                mods = await self.run_query(
                    export_queries.closed_ticket_mods(
                        guild_id, window.start_utc, window.end_utc
                    )
                )

                groups, observed = type_breakdown.collect(
                    guild_id, window, bucket_mode, opened, closed, mods
                )

                type_rows = await self.run_query(
                    export_queries.guild_types(guild_id)
                )
                nodes = type_breakdown.build_tree(type_rows, observed, guild_id)

                for node in nodes.values():
                    if node.level == type_breakdown.LEVEL_ORPHAN:
                        unresolved.append(f"`{node.type_id}` ({self.guild_name(guild_id)})")

                total_opened += len(opened or [])
                total_closed += len(closed or [])

                rows.extend(
                    type_breakdown.build_rows(
                        guild_id,
                        self.guild_name(guild_id),
                        window,
                        buckets,
                        nodes,
                        groups,
                    )
                )

            if len(rows) > MAX_ROWS:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description=f"❌ That would produce {len(rows):,} rows,"
                        f" over the {MAX_ROWS:,} limit. Narrow the range,"
                        " use a coarser grouping, or fewer servers.",
                        color=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return

            statsEmbed = Embeds.success(
                title="Ticket Type Statistics Export",
                description=f"{window.label}\n\u200b",
            )
            statsEmbed.set_author(
                name=interaction.guild.name,
                icon_url=interaction.guild.icon.url if interaction.guild.icon else None,
            )

            if not rows:
                statsEmbed.add_field(name="No data found", value="", inline=False)
                await interaction.followup.send(embed=statsEmbed)
                return

            file = csv_write.make_file(type_breakdown.HEADER, rows)

            statsEmbed.add_field(
                name="📊 Output",
                value=f"**{len(rows):,}** rows · **{len(type_breakdown.HEADER)}** columns",
                inline=True,
            )
            statsEmbed.add_field(
                name="🏠 Servers",
                value=f"**{len(guild_ids)}**",
                inline=True,
            )
            statsEmbed.add_field(
                name="🗓️ Buckets",
                value=f"**{len(buckets)}** ({bucket_mode.lower()})",
                inline=True,
            )
            statsEmbed.add_field(
                name="🎫 Tickets Covered",
                value=f"**{total_opened:,}** opened · **{total_closed:,}** closed",
                inline=False,
            )

            if unresolved:
                shown = ", ".join(sorted(set(unresolved))[:10])
                statsEmbed.add_field(
                    name="⚠️ Unresolved Orphan Types",
                    value=f"{shown}\n*Add them to `utils/orphan_types.py`"
                    " to give them names and a place in the tree.*",
                    inline=False,
                )

            problems = orphan_types.validate()
            if problems:
                statsEmbed.add_field(
                    name="⚠️ Orphan File Problems",
                    value="\n".join(f"• {p}" for p in problems[:5]),
                    inline=False,
                )

            if unknown:
                statsEmbed.add_field(
                    name="⚠️ Skipped Servers",
                    value=", ".join(f"`{u}`" for u in unknown[:10]),
                    inline=False,
                )

            await interaction.followup.send(embed=statsEmbed, file=file)

        except Exception as e:
            logger.exception(e)
            raise BotError(f"/export_type_stats sent an error: {e}")


    async def name_resolver(self, guild_id: int, mod_ids, fallbacks):
        """Resolve moderator names."""
        names = {}
        for mod_id in mod_ids:
            resolved = None
            try:
                user = await self.bot.cache.get_user(mod_id)
                if user is not None:
                    resolved = getattr(user, "name", None) or str(user)
            except Exception as e:
                logger.warning(f"cache.get_user failed for {mod_id}: {e}")

            names[mod_id] = resolved or fallbacks.get(mod_id) or str(mod_id)
        return names

    @app_commands.command(
        name="export_mod_stats",
        description="CSV of per-moderator ticketing statistics across a date range",
    )
    @checks.is_admin_app()
    @checks.is_guild_app()
    @app_commands.describe(
        start_date="First day of the range, as YYYY-MM-DD",
        end_date="Last day of the range, as YYYY-MM-DD",
        group_by="Split the range into buckets (default: one row per mod)",
        time_zone="Timezone used for day and week boundaries (default UTC)",
        servers="Comma separated guild IDs, or 'all' for every server with"
        " data. Defaults to this server.",
    )
    @app_commands.choices(
        group_by=[
            app_commands.Choice(name="Whole range", value="None"),
            app_commands.Choice(name="Week (ISO)", value="Week"),
            app_commands.Choice(name="Month", value="Month"),
            app_commands.Choice(name="Day", value="Day"),
        ],
        time_zone=[
            app_commands.Choice(name="UTC", value="UTC"),
            app_commands.Choice(name="US Eastern", value="US Eastern"),
            app_commands.Choice(name="US Pacific", value="US Pacific"),
            app_commands.Choice(name="UK", value="UK"),
        ],
    )
    async def export_mod_stats(
        self,
        interaction: discord.Interaction,
        start_date: str,
        end_date: str,
        group_by: Optional[discord.app_commands.Choice[str]] = None,
        time_zone: Optional[discord.app_commands.Choice[str]] = None,
        servers: Optional[str] = None,
    ):
        try:
            await interaction.response.defer()
            await self.bot.data_manager.flush_messages()

            tz_value = time_zone.value if time_zone else "UTC"
            bucket_mode = group_by.value if group_by else "None"

            try:
                window = timeframes.build_window(start_date, end_date, tz_value)
                buckets = timeframes.iter_buckets(window, bucket_mode)
            except timeframes.RangeError as e:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description=f"\u274c {e}", color=discord.Color.red()
                    ),
                    ephemeral=True,
                )
                return

            guild_ids, unknown = await self.resolve_guilds(
                servers, interaction.guild, window
            )
            if not guild_ids:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description="\u274c No valid servers to export."
                        " Pass guild IDs with ticket data, or `all`.",
                        color=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return

            rows = []
            mod_ids = set()

            for guild_id in guild_ids:
                closed = await self.run_query(
                    mod_export_queries.closed_tickets(
                        guild_id, window.start_utc, window.end_utc
                    )
                )
                authors = await self.run_query(
                    mod_export_queries.closed_ticket_authors(
                        guild_id, window.start_utc, window.end_utc
                    )
                )
                messages = await self.run_query(
                    mod_export_queries.messages_in_range(
                        guild_id, window.start_utc, window.end_utc
                    )
                )
                responses = await self.run_query(
                    mod_export_queries.first_responses(
                        guild_id, window.start_utc, window.end_utc
                    )
                )

                groups, distinct, fallbacks = mod_breakdown.collect(
                    window, bucket_mode, closed, authors, messages, responses
                )

                found = {mod_id for _bucket, mod_id in groups}
                mod_ids |= found
                names = await self.name_resolver(guild_id, found, fallbacks)

                rows.extend(
                    mod_breakdown.build_rows(
                        guild_id,
                        self.guild_name(guild_id),
                        window,
                        buckets,
                        groups,
                        distinct,
                        lambda mod_id: names.get(mod_id, str(mod_id)),
                    )
                )

            if len(rows) > MAX_ROWS:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description=f"\u274c That would produce {len(rows):,} rows,"
                        f" over the {MAX_ROWS:,} limit. Narrow the range,"
                        " use a coarser grouping, or fewer servers.",
                        color=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return

            statsEmbed = Embeds.success(
                title="Moderator Statistics Export",
                description=f"{window.label}\n\u200b",
            )
            statsEmbed.set_author(
                name=interaction.guild.name,
                icon_url=interaction.guild.icon.url if interaction.guild.icon else None,
            )

            if not rows:
                statsEmbed.add_field(name="No data found", value="", inline=False)
                await interaction.followup.send(embed=statsEmbed)
                return

            file = csv_write.make_file(mod_breakdown.HEADER, rows)

            statsEmbed.add_field(
                name="\U0001f4ca Output",
                value=f"**{len(rows):,}** rows \u00b7 **{len(mod_breakdown.HEADER)}** columns",
                inline=True,
            )
            statsEmbed.add_field(
                name="\U0001f465 Moderators",
                value=f"**{len(mod_ids)}**",
                inline=True,
            )
            statsEmbed.add_field(
                name="\U0001f5d3\ufe0f Buckets",
                value=f"**{len(buckets)}** ({bucket_mode.lower()})",
                inline=True,
            )

            if unknown:
                statsEmbed.add_field(
                    name="\u26a0\ufe0f Skipped Servers",
                    value=", ".join(f"`{u}`" for u in unknown[:10]),
                    inline=False,
                )

            await interaction.followup.send(embed=statsEmbed, file=file)

        except Exception as e:
            logger.exception(e)
            raise BotError(f"/export_mod_stats sent an error: {e}")


async def setup(bot):
    await bot.add_cog(Exports(bot))