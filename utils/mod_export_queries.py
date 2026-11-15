"""
Query builders for the per-moderator CSV export.

Same approach as export_queries: pull per-ticket / per-message rows once for the
whole range, and bucket into days / ISO weeks / months in Python. Range filters
stay as plain indexed comparisons and CONVERT_TZ never touches a WHERE clause.

ticket_messages_v2.type is 'Sent' (moderator replying to the user), 'Discussion'
(internal staff chat) or 'Received' (the user's own message). Every query here
excludes 'Received': this file is about moderators, and counting the ticket's
opener as staff would corrupt every share in the export.
"""

from __future__ import annotations

from datetime import datetime
from typing import Tuple

MOD_TYPES = "('Sent', 'Discussion')"


def closed_tickets(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """Tickets closed in the range, with rating and the closer's stored name.

    closerUN is carried so a moderator who has left the guild still gets a name
    in the file without a Discord fetch.
    """
    query = """
        SELECT
            channelID,
            closerID,
            closerUN,
            dateOpen,
            dateClose,
            rating
        FROM tickets_v2
        WHERE guildID = %s
          AND state = 'closed'
          AND closerID IS NOT NULL
          AND dateClose >= %s
          AND dateClose < %s;
    """
    return query, (guild_id, start, end)


def closed_ticket_authors(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Per (ticket closed in range, moderator), how many replies and how many
    internal chats they wrote in it over the ticket's whole life.

    Lifetime rather than in-range because a ticket's conversation belongs to the
    ticket: work done last month still counts toward who owns it.

    'Sent' and 'Discussion' are returned separately because ownership is scored
    two ways — all work for contribution, and replies only for anything the
    user actually experienced, since they never see internal chat.
    """
    query = f"""
        WITH closed AS (
            SELECT channelID
            FROM tickets_v2
            WHERE guildID = %s
              AND state = 'closed'
              AND closerID IS NOT NULL
              AND dateClose >= %s
              AND dateClose < %s
        )
        SELECT
            m.channelID,
            m.authorID,
            COALESCE(SUM(m.type = 'Sent'), 0) AS reply_count,
            COALESCE(SUM(m.type = 'Discussion'), 0) AS chat_count
        FROM ticket_messages_v2 AS m
        INNER JOIN closed AS c
            ON c.channelID = m.channelID
        WHERE m.type IN {MOD_TYPES}
        GROUP BY m.channelID, m.authorID;
    """
    return query, (guild_id, start, end)


def messages_in_range(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Every staff message sent in the range.

    Returned per-message rather than pre-aggregated because each one has to be
    placed in a local-time bucket, an active day and an hour-of-day slot, and
    collapsing them in SQL would need CONVERT_TZ in the GROUP BY.
    """
    query = f"""
        SELECT
            m.channelID,
            m.authorID,
            m.date,
            m.type
        FROM ticket_messages_v2 AS m
        INNER JOIN tickets_v2 AS t
            ON t.channelID = m.channelID
        WHERE t.guildID = %s
          AND m.type IN {MOD_TYPES}
          AND m.date >= %s
          AND m.date < %s;
    """
    return query, (guild_id, start, end)


def first_responses(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    First-response events that happened in the range, with author, timestamp and
    the resulting wait.

    A ticket's first response is its earliest 'Sent' message over the ticket's
    whole life; only those landing in the range are kept. The ticket may have
    opened long before the range, which is correct — the moderator's action is
    what is being measured, so it is bucketed by when they acted.
    """
    query = """
        WITH candidates AS (
            SELECT DISTINCT m.channelID
            FROM ticket_messages_v2 AS m
            INNER JOIN tickets_v2 AS t
                ON t.channelID = m.channelID
            WHERE t.guildID = %s
              AND m.type = 'Sent'
              AND m.date >= %s
              AND m.date < %s
        ),
        ranked AS (
            SELECT
                m.channelID,
                m.authorID,
                m.date,
                ROW_NUMBER() OVER (
                    PARTITION BY m.channelID
                    ORDER BY m.date ASC, m.messageID ASC
                ) AS rn
            FROM ticket_messages_v2 AS m
            INNER JOIN candidates AS c
                ON c.channelID = m.channelID
            WHERE m.type = 'Sent'
        )
        SELECT
            r.authorID,
            r.date,
            TIMESTAMPDIFF(SECOND, t.dateOpen, r.date) AS response_seconds
        FROM ranked AS r
        INNER JOIN tickets_v2 AS t
            ON t.channelID = r.channelID
        WHERE r.rn = 1
          AND r.date >= %s
          AND r.date < %s;
    """
    return query, (guild_id, start, end, start, end)