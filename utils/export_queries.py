from __future__ import annotations

from datetime import datetime
from typing import Tuple

MOD_MESSAGE_TYPES = ("Sent", "Discussion")

def guild_types(guild_id: int) -> Tuple[str, tuple]:
    """The guild's current ticket type tree.

    subType = -1 marks a parent; anything else holds the parent's categoryID.
    categoryID = 0 marks a redirect, which never creates a ticket.
    """
    query = """
        SELECT typeID, categoryID, typeName, subType, orderID
        FROM ticket_types
        WHERE guildID = %s
        ORDER BY orderID, typeID;
    """
    return query, (guild_id,)


def opened_tickets(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Every ticket opened in the range, with the timestamp of its first reply.

    Volume, first response time and form fill time all use this cohort: they are
    questions about the work that arrived, so they belong to the open date.
    A NULL first_sent means nobody ever replied to that ticket.
    """
    query = """
        WITH opened AS (
            SELECT channelID, type, dateOpen, dateClose, state, time
            FROM tickets_v2
            WHERE guildID = %s
              AND dateOpen >= %s
              AND dateOpen < %s
        )
        SELECT
            o.channelID,
            o.type,
            o.dateOpen,
            o.dateClose,
            o.state,
            o.time,
            fr.first_sent
        FROM opened AS o
        LEFT JOIN (
            SELECT m.channelID, MIN(m.date) AS first_sent
            FROM ticket_messages_v2 AS m
            INNER JOIN opened AS o2
                ON o2.channelID = m.channelID
            WHERE m.type = 'Sent'
            GROUP BY m.channelID
        ) AS fr
            ON fr.channelID = o.channelID;
    """
    return query, (guild_id, start, end)


def closed_tickets(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Every ticket closed in the range, with its message counts and rating.

    Duration, engagement and satisfaction use this cohort because it is the only
    one where every ticket actually has a finished conversation to measure.
    Message counts are lifetime, since a ticket's conversation is its own.

    Messages are split three ways: 'Sent' is a moderator replying to the user,
    'Discussion' is internal staff chat, and 'Received' is the user's own reply.
    """
    query = """
        WITH closed AS (
            SELECT channelID, type, dateOpen, dateClose, rating
            FROM tickets_v2
            WHERE guildID = %s
              AND state = 'closed'
              AND dateClose >= %s
              AND dateClose < %s
        )
        SELECT
            c.channelID,
            c.type,
            c.dateOpen,
            c.dateClose,
            c.rating,
            COALESCE(SUM(m.type = 'Sent'), 0) AS mod_reply_count,
            COALESCE(SUM(m.type = 'Discussion'), 0) AS mod_chat_count,
            COALESCE(SUM(m.type = 'Received'), 0) AS user_reply_count,
            COUNT(m.messageID) AS message_count
        FROM closed AS c
        LEFT JOIN ticket_messages_v2 AS m
            ON m.channelID = c.channelID
        GROUP BY c.channelID, c.type, c.dateOpen, c.dateClose, c.rating;
    """
    return query, (guild_id, start, end)


def closed_ticket_mods(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    One row per (closed ticket, moderator who spoke in it).

    Needed because "unique mods on this type" is a union across the group's
    tickets, which cannot be reconstructed from per-ticket distinct counts.

    Restricted to moderator message types — without that filter the ticket's
    own opener is counted as a moderator on every ticket they replied to.
    """
    query = """
        WITH closed AS (
            SELECT channelID
            FROM tickets_v2
            WHERE guildID = %s
              AND state = 'closed'
              AND dateClose >= %s
              AND dateClose < %s
        )
        SELECT DISTINCT
            m.channelID,
            m.authorID
        FROM ticket_messages_v2 AS m
        INNER JOIN closed AS c
            ON c.channelID = m.channelID
        WHERE m.type IN ('Sent', 'Discussion');
    """
    return query, (guild_id, start, end)

def known_guild_ids() -> Tuple[str, tuple]:
    """Every guild that has ever had a ticket.

    Used to tell a typo'd guild ID apart from a real one that simply had no
    activity in the requested range. Membership is deliberately not consulted:
    the data belongs to the database, not to whichever bot process is asking,
    so a test bot can export production guilds it was never invited to.
    """
    query = """
        SELECT DISTINCT guildID
        FROM tickets_v2;
    """
    return query, ()


def guilds_in_range(start: datetime, end: datetime) -> Tuple[str, tuple]:
    """Guilds with any ticket activity inside the range, for `servers: all`.

    Opened-or-closed rather than opened-only, so a guild that spent the range
    working through a backlog still shows up.
    """
    query = """
        SELECT DISTINCT guildID FROM tickets_v2
        WHERE dateOpen >= %s AND dateOpen < %s
        UNION
        SELECT DISTINCT guildID FROM tickets_v2
        WHERE dateClose >= %s AND dateClose < %s;
    """
    return query, (start, end, start, end)