"""
Query builders for the date-range stats commands.

Every function returns (sql, params) for execute_query(sql, True, False, params).
Date bounds are naive UTC datetimes and are always compared as
`>= start AND < end`, which keeps them sargable against:

    tickets_v2            (guildID, dateOpen)
    tickets_v2            (guildID, dateClose, state)
    ticket_messages_v2    (channelID, type, date)

NOTE: because these run with bound parameters, any literal '%' in the SQL must
be written as '%%'. None of the queries below use one; keep it that way.

NOTE: ticket_messages_v2.type is one of 'Sent' (moderator replying to the user),
'Discussion' (internal staff chat) or 'Received' (the user's own message).
Anywhere the question is "which moderators were involved", 'Received' must be
excluded, or the ticket's opener is counted as a moderator.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Tuple


def guild_data_bounds(guild_id: int) -> Tuple[str, tuple]:
    """Earliest / latest ticket for a guild, to tell whether a comparison
    period predates the data entirely."""
    query = """
        SELECT MIN(dateOpen), MAX(dateOpen)
        FROM tickets_v2
        WHERE guildID = %s;
    """
    return query, (guild_id,)


def close_counts(
    guild_id: int, mod_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """Tickets closed in range: by this mod, and by the whole guild."""
    query = """
        SELECT
            COUNT(*) AS guild_closes,
            COALESCE(SUM(closerID = %s), 0) AS mod_closes
        FROM tickets_v2
        WHERE guildID = %s
          AND state = 'closed'
          AND dateClose >= %s
          AND dateClose < %s;
    """
    return query, (mod_id, guild_id, start, end)


def message_counts(
    guild_id: int, mod_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """Messages sent in range, split by message type, mod vs guild."""
    query = """
        SELECT
            m.type,
            COUNT(*) AS guild_count,
            COALESCE(SUM(m.authorID = %s), 0) AS mod_count
        FROM ticket_messages_v2 AS m
        INNER JOIN tickets_v2 AS t
            ON t.channelID = m.channelID
        WHERE t.guildID = %s
          AND m.date >= %s
          AND m.date < %s
        GROUP BY m.type;
    """
    return query, (mod_id, guild_id, start, end)


def touched_counts(
    guild_id: int, mod_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """Distinct tickets with at least one message in range: mod vs guild."""
    query = """
        SELECT
            COUNT(*) AS guild_touched,
            COALESCE(SUM(mod_msgs > 0), 0) AS mod_touched
        FROM (
            SELECT
                m.channelID,
                SUM(m.authorID = %s) AS mod_msgs
            FROM ticket_messages_v2 AS m
            INNER JOIN tickets_v2 AS t
                ON t.channelID = m.channelID
            WHERE t.guildID = %s
              AND m.date >= %s
              AND m.date < %s
            GROUP BY m.channelID
        ) AS touched;
    """
    return query, (mod_id, guild_id, start, end)


def touched_pairs(guild_id: int, start: datetime, end: datetime) -> Tuple[str, tuple]:
    """
    One row per (ticket, moderator who spoke in it) for every ticket touched in
    the range, server-wide, carrying who closed it and how many distinct people
    have *ever* spoken in it.

    Server-wide rather than mod-only so that solo / collaborative rates can be
    compared against the rest of the team from a single pass. The caller filters
    to one mod for their figures and aggregates every row for the server's.

    Lifetime authors (rather than in-range authors) is the right basis for
    "solo ticket" — the useful signal is that nobody else was ever involved,
    not that nobody else happened to speak this week.

    Only moderator message types count. Including 'Received' would make the
    ticket's opener an author of nearly every ticket, which drives the solo
    count to zero and inflates the server's touched total with non-staff.
    """
    query = """
        WITH touched AS (
            SELECT DISTINCT m.channelID
            FROM ticket_messages_v2 AS m
            INNER JOIN tickets_v2 AS t
                ON t.channelID = m.channelID
            WHERE t.guildID = %s
              AND m.type IN ('Sent', 'Discussion')
              AND m.date >= %s
              AND m.date < %s
        ),
        pairs AS (
            SELECT DISTINCT m.channelID, m.authorID
            FROM ticket_messages_v2 AS m
            INNER JOIN touched AS tc
                ON tc.channelID = m.channelID
            WHERE m.type IN ('Sent', 'Discussion')
              AND m.date >= %s
              AND m.date < %s
        ),
        lifetime AS (
            SELECT
                m.channelID,
                COUNT(DISTINCT m.authorID) AS lifetime_authors
            FROM ticket_messages_v2 AS m
            INNER JOIN touched AS tc
                ON tc.channelID = m.channelID
            WHERE m.type IN ('Sent', 'Discussion')
            GROUP BY m.channelID
        )
        SELECT
            p.channelID,
            p.authorID,
            t.closerID,
            t.state,
            l.lifetime_authors
        FROM pairs AS p
        INNER JOIN tickets_v2 AS t
            ON t.channelID = p.channelID
        INNER JOIN lifetime AS l
            ON l.channelID = p.channelID;
    """
    return query, (guild_id, start, end, start, end)


def close_message_share(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Every ticket closed in the range, server-wide, with how many of that
    ticket's messages its own closer wrote.

    Server-wide so the mod's "did they do the work they closed" figure has the
    rest of the team as a reference point. LEFT JOIN so a close with no messages
    at all still returns a row with zero.

    The denominator counts staff messages only. Including the user's own
    'Received' messages would mean a talkative user quietly lowers the share of
    a moderator who wrote every single staff reply.
    """
    query = """
        SELECT
            t.channelID,
            t.closerID,
            COALESCE(SUM(m.authorID = t.closerID), 0) AS closer_msgs,
            COUNT(m.messageID) AS total_msgs
        FROM tickets_v2 AS t
        LEFT JOIN ticket_messages_v2 AS m
            ON m.channelID = t.channelID
            AND m.type IN ('Sent', 'Discussion')
        WHERE t.guildID = %s
          AND t.state = 'closed'
          AND t.closerID IS NOT NULL
          AND t.dateClose >= %s
          AND t.dateClose < %s
        GROUP BY t.channelID, t.closerID;
    """
    return query, (guild_id, start, end)


def first_responses(
    guild_id: int, start: datetime, end: datetime
) -> Tuple[str, tuple]:
    """
    Every first-response event that happened in range, with its author and the
    resulting response time.

    A ticket's first response is its earliest 'Sent' message over the ticket's
    whole life; we then keep only those whose timestamp lands in the range. The
    ticket itself may have been opened long before the range started, which is
    correct: the mod's action is what is being measured.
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
            TIMESTAMPDIFF(SECOND, t.dateOpen, r.date) AS response_seconds
        FROM ranked AS r
        INNER JOIN tickets_v2 AS t
            ON t.channelID = r.channelID
        WHERE r.rn = 1
          AND r.date >= %s
          AND r.date < %s;
    """
    return query, (guild_id, start, end, start, end)


def activity_calendar(
    guild_id: int, mod_id: int, start: datetime, end: datetime, zone_name: str
) -> Tuple[str, tuple]:
    """
    This mod's actions (messages sent + tickets closed) bucketed by local date
    and local hour. CONVERT_TZ is safe here because the rows have already been
    narrowed by the indexed range filters.
    """
    query = """
        SELECT
            DATE(CONVERT_TZ(a.ts, 'UTC', %s)) AS local_day,
            HOUR(CONVERT_TZ(a.ts, 'UTC', %s)) AS local_hour,
            COUNT(*) AS actions
        FROM (
            SELECT m.date AS ts
            FROM ticket_messages_v2 AS m
            INNER JOIN tickets_v2 AS t
                ON t.channelID = m.channelID
            WHERE t.guildID = %s
              AND m.authorID = %s
              AND m.date >= %s
              AND m.date < %s

            UNION ALL

            SELECT t.dateClose AS ts
            FROM tickets_v2 AS t
            WHERE t.guildID = %s
              AND t.closerID = %s
              AND t.state = 'closed'
              AND t.dateClose >= %s
              AND t.dateClose < %s
        ) AS a
        GROUP BY local_day, local_hour
        ORDER BY local_day, local_hour;
    """
    params = (
        zone_name,
        zone_name,
        guild_id,
        mod_id,
        start,
        end,
        guild_id,
        mod_id,
        start,
        end,
    )
    return query, params