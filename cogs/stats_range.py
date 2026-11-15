import inspect
from datetime import timedelta
from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from classes.embeds import Embeds
from classes.error_handler import *
from classes.paginator import Paginator
from utils import checks, range_queries, timeframes
from utils.helpers import *
from utils.logger import *

QUERY_TIMEOUT = 25


class StatsRange(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self._timeout_supported = None

    async def run_query(self, built):
        """Execute a (query, params) pair from range_queries."""
        query, params = built

        if self._timeout_supported is None:
            signature = inspect.signature(self.bot.data_manager.execute_query)
            self._timeout_supported = "timeout" in signature.parameters

        if self._timeout_supported:
            return await self.bot.data_manager.execute_query(
                query, True, False, params, timeout=QUERY_TIMEOUT
            )
        return await self.bot.data_manager.execute_query(query, True, False, params)

    @staticmethod
    def as_int(value) -> int:
        """SUM() comes back as Decimal, and as None over an empty set."""
        return int(value) if value is not None else 0


    async def collect_core(self, guild_id: int, mod_id: int, window) -> Dict:
        data = {
            "closes": 0,
            "guild_closes": 0,
            "sent": 0,
            "guild_sent": 0,
            "discussion": 0,
            "guild_discussion": 0,
            "touched": 0,
            "guild_touched": 0,
            "first_resp": 0,
            "guild_first_resp": 0,
            "frt_values": [],
            "guild_frt_values": [],
        }

        result = await self.run_query(
            range_queries.close_counts(
                guild_id, mod_id, window.start_utc, window.end_utc
            )
        )
        if result:
            data["guild_closes"] = self.as_int(result[0][0])
            data["closes"] = self.as_int(result[0][1])

        result = await self.run_query(
            range_queries.message_counts(
                guild_id, mod_id, window.start_utc, window.end_utc
            )
        )
        for msg_type, guild_count, mod_count in result or []:
            if msg_type == "Sent":
                data["guild_sent"] = self.as_int(guild_count)
                data["sent"] = self.as_int(mod_count)
            elif msg_type == "Discussion":
                data["guild_discussion"] = self.as_int(guild_count)
                data["discussion"] = self.as_int(mod_count)

        result = await self.run_query(
            range_queries.touched_counts(
                guild_id, mod_id, window.start_utc, window.end_utc
            )
        )
        if result:
            data["guild_touched"] = self.as_int(result[0][0])
            data["touched"] = self.as_int(result[0][1])

        result = await self.run_query(
            range_queries.first_responses(guild_id, window.start_utc, window.end_utc)
        )
        for author_id, response_seconds in result or []:
            # Guard against clock skew producing a negative interval
            if response_seconds is None or response_seconds < 0:
                continue
            data["guild_first_resp"] += 1
            data["guild_frt_values"].append(response_seconds)
            if author_id == mod_id:
                data["first_resp"] += 1
                data["frt_values"].append(response_seconds)

        return data

    async def collect_ownership(self, guild_id: int, mod_id: int, window) -> Dict:
        data = {
            "solo": 0,
            "guild_solo": 0,
            "collab": 0,
            "guild_collab": 0,
            "touched": 0,
            "guild_touched": 0,
        }

        result = await self.run_query(
            range_queries.touched_pairs(guild_id, window.start_utc, window.end_utc)
        )

        for _channel_id, author_id, closer_id, state, authors in result or []:
            is_collab = state == "closed" and closer_id != author_id
            is_solo = self.as_int(authors) == 1 and not is_collab

            data["guild_touched"] += 1
            data["guild_solo"] += 1 if is_solo else 0
            data["guild_collab"] += 1 if is_collab else 0

            if author_id == mod_id:
                data["touched"] += 1
                data["solo"] += 1 if is_solo else 0
                data["collab"] += 1 if is_collab else 0

        return data

    async def collect_close_quality(self, guild_id: int, mod_id: int, window) -> Dict:
        """
        How much of the conversation each closer wrote on the tickets they
        closed, for this mod and for the whole server.
        """
        data = {
            "pooled_share": None,
            "median_share": None,
            "guild_pooled_share": None,
            "guild_median_share": None,
            "silent_closes": 0,
            "guild_silent_closes": 0,
            "close_count": 0,
            "guild_close_count": 0,
        }

        result = await self.run_query(
            range_queries.close_message_share(
                guild_id, window.start_utc, window.end_utc
            )
        )

        mod_authored = mod_total = 0
        guild_authored = guild_total = 0
        mod_shares: List[float] = []
        guild_shares: List[float] = []

        for _channel_id, closer_id, closer_msgs, total_msgs in result or []:
            closer_msgs = self.as_int(closer_msgs)
            total_msgs = self.as_int(total_msgs)
            is_mod = closer_id == mod_id

            data["guild_close_count"] += 1
            guild_authored += closer_msgs
            guild_total += total_msgs
            if closer_msgs == 0:
                data["guild_silent_closes"] += 1
            if total_msgs > 0:
                guild_shares.append(closer_msgs / total_msgs)

            if is_mod:
                data["close_count"] += 1
                mod_authored += closer_msgs
                mod_total += total_msgs
                if closer_msgs == 0:
                    data["silent_closes"] += 1
                if total_msgs > 0:
                    mod_shares.append(closer_msgs / total_msgs)

        if mod_total:
            data["pooled_share"] = mod_authored / mod_total
        if guild_total:
            data["guild_pooled_share"] = guild_authored / guild_total
        data["median_share"] = timeframes.median(mod_shares)
        data["guild_median_share"] = timeframes.median(guild_shares)

        return data

    async def collect_rhythm(self, guild_id: int, mod_id: int, window) -> Dict:
        """Which days and hours they were actually working."""
        data = {
            "active_days": 0,
            "streak": 0,
            "median_per_day": None,
            "hours": [0] * 24,
            "weekday": 0,
            "weekend": 0,
        }

        result = await self.run_query(
            range_queries.activity_calendar(
                guild_id, mod_id, window.start_utc, window.end_utc, window.zone_name
            )
        )

        per_day = {}
        for local_day, local_hour, actions in result or []:
            actions = self.as_int(actions)
            per_day[local_day] = per_day.get(local_day, 0) + actions
            hour = self.as_int(local_hour)
            if 0 <= hour < 24:
                data["hours"][hour] += actions

        if not per_day:
            return data

        data["active_days"] = len(per_day)
        data["median_per_day"] = timeframes.median(list(per_day.values()))

        for day, actions in per_day.items():
            if day.weekday() >= 5:
                data["weekend"] += actions
            else:
                data["weekday"] += actions

        ordered = sorted(per_day.keys())
        best = run = 1
        for previous, current in zip(ordered, ordered[1:]):
            if (current - previous).days == 1:
                run += 1
                best = max(best, run)
            else:
                run = 1
        data["streak"] = best

        return data

    @staticmethod
    def base_embed(member: discord.Member, window, page: str) -> discord.Embed:
        embed = Embeds.success(
            title=f"Moderator Stats: {page}",
            description=f"{window.label}\n\u200b",
        )
        embed.set_author(
            name=f"{member.name} | {member.id}",
            icon_url=member.display_avatar.url,
        )
        return embed

    @staticmethod
    def own_rate(part: int, whole: int, noun: str) -> str:
        """The mod's internal rate, shown under a server comparison so both
        readings are available without confusing one for the other."""
        if not whole:
            return ""
        return f"\n*{(part / whole) * 100:.0f}% of your {noun}*"

    def page_volume(self, member, window, core, prior, ownership) -> discord.Embed:
        embed = self.base_embed(member, window, "Overview")

        pairs = [
            ("✅ Tickets Closed", "closes", "guild_closes"),
            ("📤 Replies Sent To Users", "sent", "guild_sent"),
            ("💬 Discussion Messages", "discussion", "guild_discussion"),
            ("🎫 Unique Tickets", "touched", "guild_touched"),
            ("⚡ First Responder", "first_resp", "guild_first_resp"),
        ]

        for name, key, guild_key in pairs:
            value = timeframes.ratio(core[key], core[guild_key])
            value += f"\n{timeframes.delta(core[key], prior[key] if prior else None)}"
            embed.add_field(name=name, value=value, inline=True)

        # Keeps the 3-per-row grid tidy.
        embed.add_field(name="\u200b", value="\u200b", inline=True)

        return embed

    def page_quality(self, member, window, quality, core, ownership) -> discord.Embed:
        embed = self.base_embed(member, window, "Tickets")

        theirs = core["frt_values"]
        guild = core["guild_frt_values"]
        their_median = timeframes.median(theirs)
        guild_median = timeframes.median(guild)

        embed.add_field(
            name="⏱️ First Response Time",
            value=(
                f"Median: **{timeframes.format_seconds(their_median)}**\n"
                f"Mean: **{timeframes.format_seconds(timeframes.mean(theirs))}**\n"
                f"{timeframes.compare_duration(their_median, guild_median)}"
            ),
            inline=True,
        )
        embed.add_field(
            name="🏠 Server First Response Time",
            value=(
                f"Median: **{timeframes.format_seconds(guild_median)}**\n"
                f"Mean: **{timeframes.format_seconds(timeframes.mean(guild))}**\n"
            ),
            inline=True,
        )
        embed.add_field(
            name="💬 Message Share",
            value=(
                f"Median: **{timeframes.percent(quality['median_share'])}**\n"
                f"Mean: **{timeframes.percent(quality['pooled_share'])}**\n"
                f"{timeframes.compare_rate(quality['median_share'], quality['guild_median_share'])}"
            ),
            inline=True,
        )
        embed.add_field(
            name="🤝 Collaborative Tickets",
            value=timeframes.ratio(ownership["collab"], ownership["guild_collab"])
            + self.own_rate(ownership["collab"], ownership["touched"], "tickets")
            + "\n*Sent messages but did not close*",
            inline=True,
        )
        embed.add_field(
            name="🐺 Solo Tickets",
            value=timeframes.ratio(ownership["solo"], ownership["guild_solo"])
            + self.own_rate(ownership["solo"], ownership["touched"], "tickets")
            + "\n*Handled entirely*",
            inline=True,
        )
        embed.add_field(
            name="🔇 Just Closed",
            value=timeframes.ratio(
                quality["silent_closes"], quality["guild_silent_closes"]
            )
            + self.own_rate(quality["silent_closes"], quality["close_count"], "closes")
            + "\n*Closed, sent no messages*",
            inline=True,
        )
        return embed

    def page_rhythm(self, member, window, rhythm) -> discord.Embed:
        embed = self.base_embed(member, window, "Activity")

        embed.add_field(
            name="📅 Days Active",
            value=timeframes.share(rhythm["active_days"], window.days),
            inline=True,
        )
        embed.add_field(
            name="🔥 Longest Streak",
            value=f"**{rhythm['streak']}** day(s)",
            inline=True,
        )
        median_actions = rhythm["median_per_day"]
        embed.add_field(
            name="📈 Actions Per Active Day",
            value=(
                f"**{median_actions:.0f}** (median)"
                if median_actions is not None
                else "No data"
            ),
            inline=True,
        )

        busiest = sorted(
            range(24), key=lambda hour: rhythm["hours"][hour], reverse=True
        )
        top = [
            f"**{hour:02d}:00** ({rhythm['hours'][hour]})"
            for hour in busiest[:3]
            if rhythm["hours"][hour] > 0
        ]
        embed.add_field(
            name="🕒 Busiest Hours",
            value=", ".join(top) if top else "No data",
            inline=False,
        )

        embed.add_field(
            name=f"🗓️ Activity By Hour ({window.tz_value})",
            value=timeframes.sparkline(rhythm["hours"]),
            inline=False,
        )

        total = rhythm["weekday"] + rhythm["weekend"]
        if total:
            weekday_pct = (rhythm["weekday"] / total) * 100
            embed.add_field(
                name="📆 Weekday / Weekend Split",
                value=f"**{weekday_pct:.0f}%** weekday · **{100 - weekday_pct:.0f}%** weekend",
                inline=False,
            )
        return embed

    @app_commands.command(
        name="mod_stats",
        description="A moderator's ticketing activity across a specific date range",
    )
    @checks.is_user_app()
    @checks.is_guild_app()
    @app_commands.describe(
        start_date="First day of the range, as YYYY-MM-DD",
        end_date="Last day of the range, as YYYY-MM-DD",
        member="Moderator to look up (defaults to you)",
        time_zone="Timezone used for day boundaries and hours (default UTC)",
    )
    @app_commands.choices(
        time_zone=[
            app_commands.Choice(name="UTC", value="UTC"),
            app_commands.Choice(name="US Eastern", value="US Eastern"),
            app_commands.Choice(name="US Pacific", value="US Pacific"),
            app_commands.Choice(name="UK", value="UK"),
        ]
    )
    async def mod_stats(
        self,
        interaction: discord.Interaction,
        start_date: str,
        end_date: str,
        member: Optional[discord.Member] = None,
        time_zone: Optional[discord.app_commands.Choice[str]] = None,
    ):
        try:
            await interaction.response.defer()
            await self.bot.data_manager.flush_messages()

            member = member or interaction.user
            tz_value = time_zone.value if time_zone else "UTC"
            guild_id = interaction.guild.id
            mod_id = member.id

            try:
                window = timeframes.build_window(start_date, end_date, tz_value)
            except timeframes.RangeError as e:
                await interaction.followup.send(
                    embed=discord.Embed(
                        description=f"❌ {e}",
                        color=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return

            core = await self.collect_core(guild_id, mod_id, window)

            prior = None
            previous = timeframes.previous_window(window)
            bounds = await self.run_query(range_queries.guild_data_bounds(guild_id))
            earliest = bounds[0][0] if bounds else None
            if earliest is not None and earliest <= previous.start_utc:
                prior = await self.collect_core(guild_id, mod_id, previous)

            ownership = await self.collect_ownership(guild_id, mod_id, window)
            quality = await self.collect_close_quality(guild_id, mod_id, window)
            rhythm = await self.collect_rhythm(guild_id, mod_id, window)

            touched_anything = (
                core["closes"]
                or core["sent"]
                or core["discussion"]
                or core["touched"]
            )
            if not touched_anything:
                empty = self.base_embed(member, window, "Overview")
                empty.add_field(
                    name="No activity found",
                    value="This moderator has no recorded activity in that range.",
                    inline=False,
                )
                await interaction.followup.send(embed=empty)
                return

            pages = [
                self.page_volume(member, window, core, prior, ownership),
                self.page_quality(member, window, quality, core, ownership),
                self.page_rhythm(member, window, rhythm),
            ]

            pages = add_footers(pages)
            view = Paginator(pages)
            view.message = await interaction.followup.send(embed=pages[0], view=view)

        except Exception as e:
            logger.exception(e)
            raise BotError(f"/mod_stats sent an error: {e}")


async def setup(bot):
    await bot.add_cog(StatsRange(bot))