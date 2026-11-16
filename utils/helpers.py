import asyncio
import os
import re
import time
from dataclasses import asdict, dataclass

import aiohttp
import discord
from discord import PartialEmoji

from classes.embeds import Embeds
from utils.logger import *

tenor_key = os.getenv("TENOR_KEY")
tenor_cache = {}

from dataclasses import dataclass, asdict
from datetime import datetime, timezone


@dataclass
class Ticket:
    user_id: int
    guild_id: int
    category_id: int
    type_id: int
    type_name: str
    data: dict
    time_taken: int
    ping_roles: list[int] = None
    nsfw: bool = False
    roblox_username: str = ""
    roblox_id: int = -1
    robux_spent: int = -1
    hours_played: float = -1
    submitted_at: int = int(time.time())
    dm_message_id: int | None = None
    is_new: bool = True
    is_queued: bool = False
    opening_began: bool = False

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        return cls(**data)

    @property
    def user_mention(self):
        return f"<@{self.user_id}>"


def safe_partial_emoji(e):
    try:
        return PartialEmoji.from_str(e) if e else None
    except Exception:
        return None


# Behold, Python's nightmare scoping
def clean_username_id(text: str):
    split = text.split("|")
    if len(split) >= 3:
        username = split[1].strip()
        user_id = split[2].strip() + " (Anonymous Profile)"
    else:
        username = split[0].strip()
        user_id = split[1].strip()
    return username, user_id


async def fetch_channel_message(channel: discord.TextChannel, message_id: int):
    try:
        message = await channel.fetch_message(int(message_id))

    except discord.NotFound:
        return None, "❌ Message ID must be from a valid message in the current channel"

    except Exception:
        return None, "❌ An error occurred while fetching the message"

    if not message:
        return None, "❌ Message not found, try re-entering the ID"

    return message, None


async def export_ticket_messages(channel: discord.TextChannel):
    try:
        transcript = []
        async for message in channel.history(oldest_first=True, limit=200):
            type = ""
            username = ""
            id = ""
            content = ""

            # Skip other bot messages
            if message.author.bot and message.author.id != 1333954467519004673:
                continue

            # Ticket embeds
            if message.embeds and message.embeds[0].title:
                embed = message.embeds[0]

                if len(message.embeds) == 2:
                    type = "USER"
                    form_embed = message.embeds[1]
                    username, id = clean_username_id(embed.footer.text)
                    for field in form_embed.fields:
                        content += f"{field.name}: {field.value}\n"

                elif "[MOD]" in embed.title:
                    type = "MOD"
                    if embed.description:
                        username, id = clean_username_id(embed.author.name)
                        content = embed.description

                    else:
                        continue

                elif "Received" in embed.title:
                    type = "USER"
                    if embed.description:
                        username, id = clean_username_id(embed.footer.text)
                        content = embed.description
                    else:
                        continue
                else:
                    continue

            # Staff comments
            elif message.author.id != 1333954467519004673:
                type = "COMMENT"
                username = message.author.name
                id = message.author.id
                content = message.content

            if not content or content.startswith(("+", "/")):
                continue

            timestamp = message.created_at.strftime("%d-%m-%Y %H:%M:%S")
            header = f"{timestamp} | {username} - {id} [{type}]:"
            transcript.append(f"{header} {content}")

        return "\n".join(transcript)

    except Exception as e:
        logger.exception(e)
        print(f"export_ticket_messages sent an error: {e}")
        return None


async def convert_mentions(bot, text: str, guild: discord.Guild):
    """
    Converts <#channel_id> mentions into clickable Discord links for embeds
    """
    pattern = re.compile(r"<#(\d+)>")
    result = ""
    last_end = 0

    for match in pattern.finditer(text):
        result += text[last_end : match.start()]
        channel_id = int(match.group(1))
        channel = await bot.cache.get_channel(channel_id)
        if channel:
            # Replace with link to the channel in this guild
            result += f"https://discord.com/channels/{guild.id}/{channel_id}"
        else:
            # Leave it unchanged if the channel doesn't exist
            result += match.group(0)

        last_end = match.end()

    result += text[last_end:]
    return result


async def verify_text(bot, guild: discord.Guild, text: str, limit: int = 3000):
    text = await convert_mentions(bot, text, guild)
    if not text:
        return None, "❌ No text provided."
    elif len(text) > limit:
        return None, f"❌ Text exceeds limit of {limit} characters."
    return text, None


def get_ticket_channel_info(channel: discord.TextChannel):
    id_list = (channel.topic).split()
    thread_id = id_list[-1]
    user_id = id_list[-2]
    return thread_id, user_id


def add_footers(pages):
    for page in range(len(pages)):
        pages[page].set_footer(
            text=f"Use the buttons below to navigate (Page {page + 1}/{len(pages)})"
        )
    return pages


def is_valid_image_url(url):
    image_extensions = (".jpg", ".jpeg", ".png", ".gif", ".webp")
    url_pattern = re.compile(r"^https://([a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(/[^\s]*)?$")
    if url_pattern.match(url) and url.lower().endswith(image_extensions):
        return True
    return False
