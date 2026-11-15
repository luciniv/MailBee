"""
Builds the per-moderator CSV: one row per (server x bucket x moderator), plus a
SERVER TOTAL row per bucket so every percentage can be checked against the file.

OWNERSHIP, SCORED TWO WAYS
    All work    reply + chat + close, each 1 point  -> "Majority Owned"
    User facing reply + close, each 1 point         -> "Reply Owned"

Internal 'Discussion' chat is excluded from the second because the user never
sees it, so it cannot have shaped their rating or their wait. Anything the user
experienced — satisfaction, duration — is attributed on Reply Owned. Raw
contribution stays on Majority Owned, where coordination work still counts.

Either way a moderator owns a ticket only with a STRICT majority of the points,
so a ticket has at most one owner and an exact tie belongs to nobody.

COHORTS
    Closed / Replies / Chats / Touched / First Responder / Activity
        bucketed by when the moderator acted
    Majority Owned / Solo / Collaborative / satisfaction / duration
        bucketed by the ticket's close date, since they are properties of a
        finished ticket rather than of a single action

PERCENTAGES
    Most sum to 100% across the moderators in a bucket. Three do not, by design:
    Touched, Solo and Collaborative are counted against the number of distinct
    tickets, and a ticket can involve several moderators.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta, timezone
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from utils import timeframes

HEADER = [
    # identity
    "Server ID",
    "Server Name",
    "Period Start",
    "Period End",
    "Timezone",
    "Bucket",
    "Row Level",
    "Mod ID",
    "Mod Name",
    # contribution
    "Tickets Closed",
    "Pct Of Server Closed",
    "Mod Replies",
    "Pct Of Server Replies",
    "Mod Chats",
    "Pct Of Server Chats",
    "Unique Tickets Touched",
    "Pct Of Server Touched",
    "First Responder",
    "Pct Of Server First Responder",
    "Activity Points",
    "Pct Of Server Activity",
    # ownership
    "Majority Owned Tickets",
    "Pct Of Server Majority Owned",
    "Reply Owned Tickets",
    "Pct Of Server Reply Owned",
    "Solo Tickets",
    "Pct Of Server Solo",
    "Collaborative Tickets",
    "Pct Of Server Collaborative",
    "Closed Without Replying",
    "Pct Of Server Closed Without Replying",
    # quality, reply-owned tickets only (internal chat excluded)
    "RO Satisfied",
    "RO Dissatisfied",
    "RO No Response",
    "RO Pct Satisfied",
    "RO Pct Dissatisfied",
    "RO Pct No Response",
    "RO Satisfaction Rate Rated Only",
    "RO Duration Median Mins",
    # speed
    "First Response Median Mins",
    "First Response P90 Mins",
    "First Response Mean Mins",
    "First Response Count",
    # share
    "Median Message Share",
    "Mean Message Share",
    # intensity
    "Pickup Rate",
    "Replies Per Close",
    # rhythm
    "Days Active",
    "Days In Range",
    "Pct Days Active",
    "Longest Streak",
    "Median Actions Per Active Day",
    "Median Closes Per Active Day",
    "Busiest Hour",
    "Pct Weekday Activity",
    "First Active Date",
    "Last Active Date",
]

LEVEL_MOD = "MOD"
LEVEL_TOTAL = "SERVER TOTAL"


@dataclass
class ModGroup:
    """Raw values for one (bucket, moderator) cell. Lists rather than running
    summaries so the SERVER TOTAL row gets a true median over pooled tickets."""

    closes: int = 0
    replies: int = 0
    chats: int = 0
    touched: Set[int] = field(default_factory=set)
    first_responses: int = 0
    response_mins: List[float] = field(default_factory=list)

    majority_owned: int = 0
    reply_owned: int = 0
    solo: int = 0
    collaborative: int = 0
    closed_without_replying: int = 0

    ro_satisfied: int = 0
    ro_dissatisfied: int = 0
    ro_unrated: int = 0
    ro_duration_mins: List[float] = field(default_factory=list)

    shares: List[float] = field(default_factory=list)

    day_actions: Dict[object, int] = field(default_factory=dict)
    day_closes: Dict[object, int] = field(default_factory=dict)
    hours: List[int] = field(default_factory=lambda: [0] * 24)
    weekday_actions: int = 0
    weekend_actions: int = 0

    @property
    def activity_points(self) -> int:
        return self.replies + self.chats + self.closes

    def note_action(self, local_dt, is_close: bool = False) -> None:
        day = local_dt.date()
        self.day_actions[day] = self.day_actions.get(day, 0) + 1
        if is_close:
            self.day_closes[day] = self.day_closes.get(day, 0) + 1
        self.hours[local_dt.hour] += 1
        if day.weekday() >= 5:
            self.weekend_actions += 1
        else:
            self.weekday_actions += 1


def _merge(target: ModGroup, other: ModGroup) -> None:
    target.closes += other.closes
    target.replies += other.replies
    target.chats += other.chats
    target.touched |= other.touched
    target.first_responses += other.first_responses
    target.response_mins.extend(other.response_mins)

    target.majority_owned += other.majority_owned
    target.reply_owned += other.reply_owned
    target.solo += other.solo
    target.collaborative += other.collaborative
    target.closed_without_replying += other.closed_without_replying

    target.ro_satisfied += other.ro_satisfied
    target.ro_dissatisfied += other.ro_dissatisfied
    target.ro_unrated += other.ro_unrated
    target.ro_duration_mins.extend(other.ro_duration_mins)
    target.shares.extend(other.shares)

    for day, count in other.day_actions.items():
        target.day_actions[day] = target.day_actions.get(day, 0) + count
    for day, count in other.day_closes.items():
        target.day_closes[day] = target.day_closes.get(day, 0) + count
    for hour in range(24):
        target.hours[hour] += other.hours[hour]
    target.weekday_actions += other.weekday_actions
    target.weekend_actions += other.weekend_actions

def collect(window, group_by: str, closed_rows, author_rows, message_rows,
            response_rows) -> tuple:
    """Fold raw rows into (bucket_label, mod_id) -> ModGroup.

    Also returns the distinct-ticket denominators per bucket, which cannot come
    from summing moderator counts, and the closerUN seen for each moderator.
    """
    zone = ZoneInfo(window.zone_name)
    groups: Dict[tuple, ModGroup] = {}
    names: Dict[int, str] = {}
    distinct: Dict[str, Dict[str, int]] = {}

    def local(stamp):
        return stamp.replace(tzinfo=timezone.utc).astimezone(zone)

    def bucket_of(stamp) -> Optional[str]:
        if stamp is None:
            return None
        day = local(stamp).date()
        if not (window.start_date <= day <= window.effective_end):
            return None
        return timeframes.bucket_label(day, group_by, window)

    def cell(bucket: str, mod_id: int) -> ModGroup:
        return groups.setdefault((bucket, mod_id), ModGroup())

    def counters(bucket: str) -> Dict[str, int]:
        return distinct.setdefault(
            bucket, {"touched": 0, "solo": 0, "collaborative": 0}
        )

    # messages: replies, chats, touched, activity, rhythm
    for channel_id, author_id, date, msg_type in message_rows or []:
        bucket = bucket_of(date)
        if bucket is None:
            continue
        group = cell(bucket, author_id)
        if msg_type == "Sent":
            group.replies += 1
        else:
            group.chats += 1
        group.touched.add(channel_id)
        group.note_action(local(date))

    # first responses
    for author_id, date, response_seconds in response_rows or []:
        bucket = bucket_of(date)
        if bucket is None:
            continue
        group = cell(bucket, author_id)
        group.first_responses += 1
        if response_seconds is not None and response_seconds >= 0:
            group.response_mins.append(response_seconds / 60)

    # per-ticket author counts, keyed by channel for the close pass
    per_ticket: Dict[int, Dict[int, tuple]] = {}
    for channel_id, author_id, reply_count, chat_count in author_rows or []:
        per_ticket.setdefault(channel_id, {})[author_id] = (
            int(reply_count or 0),
            int(chat_count or 0),
        )

    # closes, and everything that is a property of a finished ticket
    for channel_id, closer_id, closer_un, date_open, date_close, rating in (
        closed_rows or []
    ):
        bucket = bucket_of(date_close)
        if bucket is None:
            continue

        if closer_un:
            names.setdefault(closer_id, str(closer_un))

        authors = per_ticket.get(channel_id, {})
        closer_replies, closer_chats = authors.get(closer_id, (0, 0))
        closer_msgs = closer_replies + closer_chats
        total_msgs = sum(r + c for r, c in authors.values())
        total_replies = sum(r for r, _c in authors.values())
        total_points = total_msgs + 1
        visible_points = total_replies + 1

        closer_group = cell(bucket, closer_id)
        closer_group.closes += 1
        closer_group.note_action(local(date_close), is_close=True)
        if closer_msgs == 0:
            closer_group.closed_without_replying += 1
        if total_msgs > 0:
            closer_group.shares.append(closer_msgs / total_msgs)

        bucket_counts = counters(bucket)
        solo_ticket = len(authors) == 1 and closer_id in authors

        duration = None
        if date_open is not None:
            seconds = (date_close - date_open).total_seconds()
            if seconds >= 0:
                duration = seconds / 60

        label = (rating or "").strip().casefold()

        for author_id, (replies, chats) in authors.items():
            group = cell(bucket, author_id)
            closed_it = 1 if author_id == closer_id else 0

            points = replies + chats + closed_it
            if total_points and points / total_points > 0.5:
                group.majority_owned += 1

            visible = replies + closed_it
            if visible_points and visible / visible_points > 0.5:
                group.reply_owned += 1
                if label == "satisfied":
                    group.ro_satisfied += 1
                elif label == "dissatisfied":
                    group.ro_dissatisfied += 1
                else:
                    group.ro_unrated += 1
                if duration is not None:
                    group.ro_duration_mins.append(duration)

            if solo_ticket and author_id == closer_id:
                group.solo += 1
                bucket_counts["solo"] += 1
            elif author_id != closer_id:
                group.collaborative += 1
                bucket_counts["collaborative"] += 1

        if closer_id not in authors:
            group = cell(bucket, closer_id)
            if total_points and 1 / total_points > 0.5:
                group.majority_owned += 1
            if visible_points and 1 / visible_points > 0.5:
                group.reply_owned += 1
                if label == "satisfied":
                    group.ro_satisfied += 1
                elif label == "dissatisfied":
                    group.ro_dissatisfied += 1
                else:
                    group.ro_unrated += 1
                if duration is not None:
                    group.ro_duration_mins.append(duration)

    for bucket in {key[0] for key in groups}:
        seen: Set[int] = set()
        for (b, _mod), group in groups.items():
            if b == bucket:
                seen |= group.touched
        counters(bucket)["touched"] = len(seen)

    return groups, distinct, names

def _num(value, digits: int = 1):
    """Blank rather than zero when there is nothing to measure."""
    if value is None:
        return ""
    return round(float(value), digits)


def _pct(part, whole):
    if not whole:
        return ""
    return round((part / whole) * 100, 1)


def _streak(days) -> int:
    if not days:
        return 0
    ordered = sorted(days)
    best = run = 1
    for previous, current in zip(ordered, ordered[1:]):
        if (current - previous).days == 1:
            run += 1
            best = max(best, run)
        else:
            run = 1
    return best


def build_rows(guild_id, guild_name, window, buckets, groups, distinct,
               resolve_name) -> List[list]:
    """Emit rows for one guild: SERVER TOTAL first in each bucket, then each
    moderator by activity points descending."""
    rows: List[list] = []

    for bucket in buckets:
        in_bucket = {
            mod_id: group
            for (label, mod_id), group in groups.items()
            if label == bucket.label
        }

        totals = ModGroup()
        for group in in_bucket.values():
            _merge(totals, group)

        counts = distinct.get(bucket.label, {})
        denominators = {
            "closes": totals.closes,
            "replies": totals.replies,
            "chats": totals.chats,
            "touched": counts.get("touched", len(totals.touched)),
            "first": totals.first_responses,
            "activity": totals.activity_points,
            "owned": totals.majority_owned,
            "reply_owned": totals.reply_owned,
            "solo": counts.get("solo", totals.solo),
            "collaborative": counts.get("collaborative", totals.collaborative),
            "silent": totals.closed_without_replying,
        }

        days_in_range = (bucket.end - bucket.start).days + 1

        ordered = sorted(
            in_bucket.items(),
            key=lambda item: (-item[1].activity_points, item[0]),
        )

        rows.append(
            _row(guild_id, guild_name, bucket, window, LEVEL_TOTAL, "",
                 "All Moderators", totals, denominators, days_in_range,
                 override_touched=denominators["touched"],
                 override_solo=denominators["solo"],
                 override_collaborative=denominators["collaborative"])
        )

        for mod_id, group in ordered:
            rows.append(
                _row(guild_id, guild_name, bucket, window, LEVEL_MOD, mod_id,
                     resolve_name(mod_id), group, denominators, days_in_range)
            )

    return rows


def _row(guild_id, guild_name, bucket, window, level, mod_id, mod_name, group,
         denominators, days_in_range, override_touched=None, override_solo=None,
         override_collaborative=None) -> list:
    touched = override_touched if override_touched is not None else len(group.touched)
    solo = override_solo if override_solo is not None else group.solo
    collaborative = (
        override_collaborative
        if override_collaborative is not None
        else group.collaborative
    )

    ro_total = group.reply_owned
    ro_rated = group.ro_satisfied + group.ro_dissatisfied

    active_days = len(group.day_actions)
    busiest = max(range(24), key=lambda h: group.hours[h]) if any(group.hours) else None
    weekday_total = group.weekday_actions + group.weekend_actions
    dates = sorted(group.day_actions)

    return [
        guild_id,
        guild_name,
        bucket.start.isoformat(),
        bucket.end.isoformat(),
        window.tz_value,
        bucket.label,
        level,
        mod_id,
        mod_name,
        # contribution
        group.closes,
        _pct(group.closes, denominators["closes"]),
        group.replies,
        _pct(group.replies, denominators["replies"]),
        group.chats,
        _pct(group.chats, denominators["chats"]),
        touched,
        _pct(touched, denominators["touched"]),
        group.first_responses,
        _pct(group.first_responses, denominators["first"]),
        group.activity_points,
        _pct(group.activity_points, denominators["activity"]),
        # ownership
        group.majority_owned,
        _pct(group.majority_owned, denominators["owned"]),
        group.reply_owned,
        _pct(group.reply_owned, denominators["reply_owned"]),
        solo,
        _pct(solo, denominators["solo"]),
        collaborative,
        _pct(collaborative, denominators["collaborative"]),
        group.closed_without_replying,
        _pct(group.closed_without_replying, denominators["silent"]),
        # quality on reply-owned tickets
        group.ro_satisfied,
        group.ro_dissatisfied,
        group.ro_unrated,
        _pct(group.ro_satisfied, ro_total),
        _pct(group.ro_dissatisfied, ro_total),
        _pct(group.ro_unrated, ro_total),
        _pct(group.ro_satisfied, ro_rated),
        _num(timeframes.median(group.ro_duration_mins)),
        # speed
        _num(timeframes.median(group.response_mins)),
        _num(timeframes.percentile(group.response_mins, 90)),
        _num(timeframes.mean(group.response_mins)),
        len(group.response_mins),
        # share
        _num(timeframes.median(group.shares), 3),
        _num(timeframes.mean(group.shares), 3),
        # intensity
        _num(group.first_responses / touched, 3) if touched else "",
        _num(group.replies / group.closes, 2) if group.closes else "",
        # rhythm
        active_days,
        days_in_range,
        _pct(active_days, days_in_range),
        _streak(list(group.day_actions)),
        _num(timeframes.median(list(group.day_actions.values()))),
        _num(timeframes.median(list(group.day_closes.values()))),
        busiest if busiest is not None else "",
        _pct(group.weekday_actions, weekday_total),
        dates[0].isoformat() if dates else "",
        dates[-1].isoformat() if dates else "",
    ]