import asyncio
import time
from collections import OrderedDict

import discord

from utils.logger import *

MEMBER_UPDATE = 43200  # 12 hours
CHANNEL_UPDATE = 172800  # 48 hours
MESSAGE_UPDATE = 3600  # 1 hour

# Most entries each cache may hold. When full, the least recently used goes.
# A Member or Message object is a few KB, so these caps keep the whole cache
# to tens of MB however many servers and tickets the bot sees.
MAX_USERS = 5000
MAX_MEMBERS = 10000
MAX_CHANNELS = 5000
MAX_MESSAGES = 2000


class TTLCache:
    """
    A dict with a size cap and an age limit.

    An entry older than `ttl` is never returned, and is removed when it is
    read or when `sweep()` runs. When the cache is full, the entry used
    longest ago is removed. Nothing grows without limit.
    """

    def __init__(self, maxsize: int, ttl: int):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data = OrderedDict()

    def __len__(self):
        return len(self._data)

    def get(self, key):
        entry = self._data.get(key)
        if entry is None:
            return None
        value, stored = entry
        if time.monotonic() - stored > self.ttl:
            del self._data[key]
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key, value):
        self._data[key] = (value, time.monotonic())
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def sweep(self) -> int:
        """Remove every expired entry. Returns how many were removed."""
        cutoff = time.monotonic() - self.ttl
        expired = [k for k, (_, stored) in self._data.items() if stored < cutoff]
        for key in expired:
            del self._data[key]
        return len(expired)


class Cache:
    def __init__(self, bot):
        self.bot = bot
        self.user_cache = TTLCache(MAX_USERS, MEMBER_UPDATE)
        self.member_cache = TTLCache(MAX_MEMBERS, MEMBER_UPDATE)
        self.channel_cache = TTLCache(MAX_CHANNELS, CHANNEL_UPDATE)
        self.message_cache = TTLCache(MAX_MESSAGES, MESSAGE_UPDATE)

    def sweep(self) -> int:
        """Remove expired entries from every cache. Called by the heartbeat."""
        return sum(
            c.sweep()
            for c in (
                self.user_cache,
                self.member_cache,
                self.channel_cache,
                self.message_cache,
            )
        )

    def sizes(self) -> dict:
        return {
            "users": len(self.user_cache),
            "members": len(self.member_cache),
            "channels": len(self.channel_cache),
            "messages": len(self.message_cache),
        }

    async def store_user(self, user: discord.User):
        self.user_cache.set(user.id, user)

    async def get_user(self, user_id: int, timeout=10):
        try:
            user = self.user_cache.get(int(user_id))
            if user:
                return user

            try:
                user = await asyncio.wait_for(
                    self.bot.fetch_user(user_id), timeout=timeout
                )
            except Exception:
                return None

            self.user_cache.set(user.id, user)
            return user

        except Exception as e:
            logger.exception(f"get_user sent an error: {e}")
            return None

    async def store_guild_member(self, guild_id: int, member: discord.Member):
        self.member_cache.set((member.id, int(guild_id)), member)

    async def get_guild_member(self, guild: discord.Guild, member_id: int, timeout=10):
        try:
            member = self.member_cache.get((int(member_id), guild.id))
            if member:
                return member

            try:
                member = await asyncio.wait_for(
                    guild.fetch_member(member_id), timeout=timeout
                )
            except Exception as e:
                logger.error(f"Failed to fetch guild member using id {member_id}: {e}")
                return None

            self.member_cache.set((member.id, guild.id), member)
            return member

        except Exception as e:
            logger.exception(f"get_guild_member sent an error: {e}")
            return None

    async def store_channel(self, channel: discord.abc.GuildChannel):
        self.channel_cache.set(channel.id, channel)

    async def get_channel(self, channel_id: int, timeout=10):
        try:
            # discord.py already keeps every channel of every guild the bot is
            # in, so look there first; this cache only holds what it fetched.
            channel = self.bot.get_channel(int(channel_id))
            if channel:
                return channel

            channel = self.channel_cache.get(int(channel_id))
            if channel:
                return channel

            try:
                channel = await asyncio.wait_for(
                    self.bot.fetch_channel(channel_id), timeout=timeout
                )
            except Exception:
                return None

            self.channel_cache.set(channel.id, channel)
            return channel

        except Exception as e:
            logger.exception(f"get_channel sent an error: {e}")

    async def store_message(self, message: discord.Message):
        self.message_cache.set(message.id, message)

    async def get_message(
        self, channel: discord.TextChannel, message_id: int, timeout=10
    ):
        try:
            message = self.message_cache.get(int(message_id))
            if message:
                return message

            try:
                message = await asyncio.wait_for(
                    channel.fetch_message(message_id), timeout=timeout
                )
            except Exception as e:
                logger.error(f"Failed to fetch message using id {message_id}: {e}")
                return None

            self.message_cache.set(message.id, message)
            return message

        except Exception as e:
            logger.exception(f"get_message sent an error: {e}")
