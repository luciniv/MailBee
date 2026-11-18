"""
Query builders for the scheduled Google Sheets ticket export.

Every function returns (sql, params) for execute_query(sql, True, False, params).
All dates in these tables are naive UTC.

Both queries are scoped by guildID, so passing a channel ID from another
server can never pull that server's data.
"""

from __future__ import annotations

from typing import Sequence, Tuple


def _placeholders(count: int) -> str:
    return ", ".join(["%s"] * count)


def ticket_rows(guild_id: int, channel_ids: Sequence[int]) -> Tuple[str, tuple]:
    """Open date and opener for each ticket channel."""
    query = f"""
        SELECT channelID, dateOpen, openerID
        FROM tickets_v2
        WHERE guildID = %s
          AND channelID IN ({_placeholders(len(channel_ids))});
    """
    return query, (guild_id, *channel_ids)


def last_mod_replies(guild_id: int, channel_ids: Sequence[int]) -> Tuple[str, tuple]:
    """
    Most recent moderator reply per ticket channel.

    Only 'Sent' counts (a mod replying to the user); 'Discussion' is internal
    staff chat and 'Received' is the user's own message.
    """
    query = f"""
        SELECT m.channelID, MAX(m.date)
        FROM ticket_messages_v2 AS m
        INNER JOIN tickets_v2 AS t ON t.channelID = m.channelID
        WHERE t.guildID = %s
          AND m.type = 'Sent'
          AND m.channelID IN ({_placeholders(len(channel_ids))})
        GROUP BY m.channelID;
    """
    return query, (guild_id, *channel_ids)
