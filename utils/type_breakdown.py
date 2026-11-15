from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from utils import orphan_types, timeframes

HEADER = [
    "Server ID",
    "Server Name",
    "Period Start",
    "Period End",
    "Timezone",
    "Bucket",
    "Row Level",
    "Type ID",
    "Type Name",
    "Parent Type Name",
    "Type Status",
    "Opened",
    "Pct Of Server Opened",
    "Opened Still Open",
    "Opened And Closed",
    "Never Answered",
    "Closed In Range",
    "Pct Of Server Closed",
    "Duration Median Mins",
    "Duration P90 Mins",
    "Duration Mean Mins",
    "First Response Median Mins",
    "First Response P90 Mins",
    "First Response Mean Mins",
    "First Response Count",
    "Median Mod Replies Per Ticket",
    "Mean Mod Replies Per Ticket",
    "Median Mod Chats Per Ticket",
    "Mean Mod Chats Per Ticket",
    "Median User Replies Per Ticket",
    "Mean User Replies Per Ticket",
    "Median Total Messages Per Ticket",
    "Mean Total Messages Per Ticket",
    "Unique Mods",
    "Satisfied",
    "Dissatisfied",
    "Unrated",
    "Satisfaction Rate",
    "Rated Coverage",
    "Median Form Fill Secs",
]

LEVEL_TYPE = "TYPE"
LEVEL_SUBTYPE = "SUBTYPE"
LEVEL_ORPHAN = "ORPHAN"
LEVEL_TOTAL = "SERVER TOTAL"


@dataclass
class Group:
    """Raw values for one (server, bucket, type) cell.

    Raw lists rather than running medians, because a parent's median has to be
    computed over its children's tickets pooled together — a median of medians
    is not a median.
    """

    opened: int = 0
    still_open: int = 0
    opened_and_closed: int = 0
    never_answered: int = 0
    response_mins: List[float] = field(default_factory=list)
    form_secs: List[float] = field(default_factory=list)

    closed: int = 0
    duration_mins: List[float] = field(default_factory=list)
    mod_replies: List[int] = field(default_factory=list)      # 'Sent'
    mod_chats: List[int] = field(default_factory=list)        # 'Discussion'
    user_replies: List[int] = field(default_factory=list)     # 'Received'
    total_messages: List[int] = field(default_factory=list)
    mods: Set[int] = field(default_factory=set)
    satisfied: int = 0
    dissatisfied: int = 0
    unrated: int = 0

    def merge(self, other: "Group") -> None:
        self.opened += other.opened
        self.still_open += other.still_open
        self.opened_and_closed += other.opened_and_closed
        self.never_answered += other.never_answered
        self.response_mins.extend(other.response_mins)
        self.form_secs.extend(other.form_secs)

        self.closed += other.closed
        self.duration_mins.extend(other.duration_mins)
        self.mod_replies.extend(other.mod_replies)
        self.mod_chats.extend(other.mod_chats)
        self.user_replies.extend(other.user_replies)
        self.total_messages.extend(other.total_messages)
        self.mods |= other.mods
        self.satisfied += other.satisfied
        self.dissatisfied += other.dissatisfied
        self.unrated += other.unrated


@dataclass
class TypeNode:
    type_id: int
    name: str
    level: str
    status: str
    parent_id: Optional[int] = None
    parent_name: Optional[str] = None
    order: int = 0
    children: List[int] = field(default_factory=list)


def build_tree(type_rows, observed_ids: Set[int], guild_id: int) -> Dict[int, TypeNode]:
    """
    Resolve the guild's type tree, folding in any manual orphan overrides.

    `type_rows` is (typeID, categoryID, typeName, subType, orderID).
    `observed_ids` is every type value actually present on tickets in the range,
    which is what surfaces orphans: a ticket type with no ticket_types row.
    """
    nodes: Dict[int, TypeNode] = {}
    category_owner: Dict[int, int] = {}
    live: Dict[int, tuple] = {}

    for type_id, category_id, type_name, sub_type, order_id in type_rows or []:
        type_id = int(type_id)
        live[type_id] = (category_id, type_name, sub_type, order_id)

        if int(sub_type) == -1 and int(category_id) not in (0, -1):
            category_owner[int(category_id)] = type_id

    for type_id, (category_id, type_name, sub_type, order_id) in live.items():
        is_redirect = int(category_id) == 0

        if is_redirect and type_id not in observed_ids:
            continue

        status = "redirect" if is_redirect else "active"
        order = int(order_id) if order_id is not None else 0

        if int(sub_type) == -1:
            nodes[type_id] = TypeNode(
                type_id=type_id,
                name=str(type_name),
                level=LEVEL_TYPE,
                status=status,
                order=order,
            )
        else:
            parent_id = category_owner.get(int(sub_type))
            nodes[type_id] = TypeNode(
                type_id=type_id,
                name=str(type_name),
                level=LEVEL_SUBTYPE if parent_id else LEVEL_TYPE,
                status=status,
                parent_id=parent_id,
                order=order,
            )

    for type_id in sorted(observed_ids):
        if type_id in nodes or type_id in live:
            continue

        override = orphan_types.lookup(type_id)
        if override is None:
            nodes[type_id] = TypeNode(
                type_id=type_id,
                name=f"Deleted Type ({type_id})",
                level=LEVEL_ORPHAN,
                status="deleted",
                order=10_000 + type_id,
            )
            continue

        parent_id = override.get("parent_type_id")
        nodes[type_id] = TypeNode(
            type_id=type_id,
            name=override["name"],
            level=LEVEL_SUBTYPE if parent_id else LEVEL_TYPE,
            status="recovered",
            parent_id=parent_id,
            order=10_000 + type_id,
        )

    for node in nodes.values():
        if node.level != LEVEL_SUBTYPE:
            continue
        parent = nodes.get(node.parent_id) if node.parent_id else None
        if parent is None or parent.level == LEVEL_SUBTYPE:
            node.level = LEVEL_TYPE
            node.parent_id = None
            continue
        node.parent_name = parent.name
        parent.children.append(node.type_id)

    for node in nodes.values():
        node.children.sort(key=lambda cid: (nodes[cid].order, cid))

    return nodes


def collect(
    guild_id: int,
    window,
    group_by: str,
    opened_rows,
    closed_rows,
    mod_rows,
) -> tuple:
    """
    Fold per-ticket rows into (bucket_label, type_id) -> Group.

    Volume uses the open date and throughput uses the close date, so one ticket
    can land in different buckets for different columns. That is intentional:
    "how much arrived" and "how fast we finished" are different questions.
    """
    zone = ZoneInfo(window.zone_name)
    groups: Dict[tuple, Group] = {}
    observed: Set[int] = set()

    def bucket_of(stamp) -> Optional[str]:
        if stamp is None:
            return None
        local = stamp.replace(tzinfo=timezone.utc).astimezone(zone).date()
        if not (window.start_date <= local <= window.effective_end):
            return None
        return timeframes.bucket_label(local, group_by, window)

    def cell(bucket: str, type_id: int) -> Group:
        return groups.setdefault((bucket, type_id), Group())

    # opened cohort
    for channel_id, type_id, date_open, _date_close, state, form_time, first_sent in (
        opened_rows or []
    ):
        type_id = int(type_id) if type_id is not None else -1
        observed.add(type_id)

        bucket = bucket_of(date_open)
        if bucket is None:
            continue

        group = cell(bucket, type_id)
        group.opened += 1
        if state == "closed":
            group.opened_and_closed += 1
        else:
            group.still_open += 1

        if first_sent is None:
            group.never_answered += 1
        else:
            seconds = (first_sent - date_open).total_seconds()
            if seconds >= 0:
                group.response_mins.append(seconds / 60)

        if form_time is not None and form_time >= 0:
            group.form_secs.append(float(form_time))

    # closed cohort
    channel_to_cell = {}
    for (
        channel_id,
        type_id,
        date_open,
        date_close,
        rating,
        mod_reply_count,
        mod_chat_count,
        user_reply_count,
        message_count,
    ) in (closed_rows or []):
        type_id = int(type_id) if type_id is not None else -1
        observed.add(type_id)

        bucket = bucket_of(date_close)
        if bucket is None:
            continue

        group = cell(bucket, type_id)
        group.closed += 1
        channel_to_cell[channel_id] = (bucket, type_id)

        if date_open is not None:
            seconds = (date_close - date_open).total_seconds()
            if seconds >= 0:
                group.duration_mins.append(seconds / 60)

        group.mod_replies.append(int(mod_reply_count or 0))
        group.mod_chats.append(int(mod_chat_count or 0))
        group.user_replies.append(int(user_reply_count or 0))
        group.total_messages.append(int(message_count or 0))

        label = (rating or "").strip().casefold()
        if label == "satisfied":
            group.satisfied += 1
        elif label == "dissatisfied":
            group.dissatisfied += 1
        else:
            group.unrated += 1

    for channel_id, author_id in mod_rows or []:
        located = channel_to_cell.get(channel_id)
        if located:
            groups[located].mods.add(author_id)

    return groups, observed


def _num(value, digits: int = 1):
    """Blank rather than zero when there is nothing to measure — zero minutes
    is a real value, and conflating the two makes the file lie."""
    if value is None:
        return ""
    return round(float(value), digits)


def _pct(part: int, whole: int):
    if not whole:
        return ""
    return round((part / whole) * 100, 1)


def _stats_columns(group: Group) -> list:
    rated = group.satisfied + group.dissatisfied
    return [
        _num(timeframes.median(group.duration_mins)),
        _num(timeframes.percentile(group.duration_mins, 90)),
        _num(timeframes.mean(group.duration_mins)),
        _num(timeframes.median(group.response_mins)),
        _num(timeframes.percentile(group.response_mins, 90)),
        _num(timeframes.mean(group.response_mins)),
        len(group.response_mins),
        _num(timeframes.median(group.mod_replies)),
        _num(timeframes.mean(group.mod_replies)),
        _num(timeframes.median(group.mod_chats)),
        _num(timeframes.mean(group.mod_chats)),
        _num(timeframes.median(group.user_replies)),
        _num(timeframes.mean(group.user_replies)),
        _num(timeframes.median(group.total_messages)),
        _num(timeframes.mean(group.total_messages)),
        len(group.mods),
        group.satisfied,
        group.dissatisfied,
        group.unrated,
        _pct(group.satisfied, rated),
        _pct(rated, group.closed),
        _num(timeframes.median(group.form_secs), 0),
    ]


def _row(guild_id, guild_name, bucket, window, node, level, group, totals) -> list:
    return [
        guild_id,
        guild_name,
        bucket.start.isoformat(),
        bucket.end.isoformat(),
        window.tz_value,
        bucket.label,
        level,
        node.type_id if node else "",
        node.name if node else "All Types",
        (node.parent_name or "") if node else "",
        (node.status or "") if node else "",
        group.opened,
        _pct(group.opened, totals.opened),
        group.still_open,
        group.opened_and_closed,
        group.never_answered,
        group.closed,
        _pct(group.closed, totals.closed),
        *_stats_columns(group),
    ]


def build_rows(guild_id, guild_name, window, buckets, nodes, groups) -> List[list]:
    """Emit the rows for one guild, ordered SERVER TOTAL, then each parent
    followed by its own subtypes, then unresolved orphans."""
    rows: List[list] = []

    parents = sorted(
        (n for n in nodes.values() if n.level == LEVEL_TYPE),
        key=lambda n: (n.order, n.type_id),
    )
    orphans = sorted(
        (n for n in nodes.values() if n.level == LEVEL_ORPHAN),
        key=lambda n: n.type_id,
    )

    for bucket in buckets:
        def group_for(type_id: int) -> Group:
            return groups.get((bucket.label, type_id), Group())

        totals = Group()
        for node in nodes.values():
            totals.merge(group_for(node.type_id))

        rows.append(
            _row(guild_id, guild_name, bucket, window, None, LEVEL_TOTAL,
                 totals, totals)
        )

        for parent in parents:
            rolled = Group()
            rolled.merge(group_for(parent.type_id))
            for child_id in parent.children:
                rolled.merge(group_for(child_id))

            rows.append(
                _row(guild_id, guild_name, bucket, window, parent, LEVEL_TYPE,
                     rolled, totals)
            )

            for child_id in parent.children:
                child = nodes[child_id]
                rows.append(
                    _row(guild_id, guild_name, bucket, window, child,
                         LEVEL_SUBTYPE, group_for(child_id), totals)
                )

        for orphan in orphans:
            rows.append(
                _row(guild_id, guild_name, bucket, window, orphan, LEVEL_ORPHAN,
                     group_for(orphan.type_id), totals)
            )

    return rows