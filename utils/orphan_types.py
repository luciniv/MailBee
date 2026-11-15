ORPHAN_TYPES = {
    43: {"name": "Other", "parent_type_id": 29, "guild_id": 1196293227976863806},
    46: {"name": "Security Concerns", "parent_type_id": 29, "guild_id": 1196293227976863806},
    49: {"name": "Test Type", "guild_id": 1196293227976863806},
    88: {"name": "Test Type", "guild_id": 714722808009064492},
    94: {"name": "Test Type", "guild_id": 714722808009064492},
    95: {"name": "Test Type", "guild_id": 714722808009064492},
    96: {"name": "Test Type", "guild_id": 714722808009064492},
    97: {"name": "Test Type", "guild_id": 714722808009064492},
    98: {"name": "Test Type", "guild_id": 714722808009064492},
    168: {"name": "Test Type", "guild_id": 714722808009064492},
    169: {"name": "In-game Exploiter Report", "parent_type_id": 429, "guild_id": 714722808009064492},
    170: {"name": "In-game Crosstrading Report", "parent_type_id": 429, "guild_id": 714722808009064492},
    171: {"name": "In-game Scam Report", "parent_type_id": 429, "guild_id": 714722808009064492},
    172: {"name": "In-game Impersonation Report", "parent_type_id": 429, "guild_id": 714722808009064492},
    173: {"name": "In-game Inappropriate Behavior Report", "parent_type_id": 429, "guild_id": 714722808009064492},
    174: {"name": "Other", "parent_type_id": 429, "guild_id": 714722808009064492},
    176: {"name": "In-Game Appeals", "guild_id": 714722808009064492},
    177: {"name": "In-Game Tradelock Appeal", "parent_type_id": 430, "guild_id": 714722808009064492},
    178: {"name": "In-Game Ban Appeal", "parent_type_id": 430, "guild_id": 714722808009064492},
    86: {"name": "Test Type", "guild_id": 346515443869286410},
    89: {"name": "DM Behavior Report", "parent_type_id": 498, "guild_id": 346515443869286410}, 
    90: {"name": "Server Behavior Report", "parent_type_id": 498, "guild_id": 346515443869286410}, 
    91: {"name": "Phishing / Hacking Report", "parent_type_id": 498, "guild_id": 346515443869286410}, 
    92: {"name": "Staff Impersonation Report", "parent_type_id": 498, "guild_id": 346515443869286410}, 
    93: {"name": "Other", "parent_type_id": 498, "guild_id": 346515443869286410},
    107: {"name": "Giveaway Setup Information", "guild_id": 346515443869286410}, 
    110: {"name": "Other", "guild_id": 346515443869286410}, 
    111: {"name": "In-game Impersonation Report", "parent_type_id": 499, "guild_id": 346515443869286410},
    112: {"name": "In-game Inappropriate Behavior Report", "parent_type_id": 499, "guild_id": 346515443869286410},
    113: {"name": "Discord Moderation Question", "parent_type_id": 501, "guild_id": 346515443869286410},
    114: {"name": "Discord Warning/Mute Appeal", "parent_type_id": 500, "guild_id": 346515443869286410},
    115: {"name": "Discord Ban Appeal", "parent_type_id": 500, "guild_id": 346515443869286410},
    116: {"name": "In-Game Moderation Question", "parent_type_id": 501, "guild_id": 346515443869286410},
    117: {"name": "In-Game Tradelock Appeal", "parent_type_id": 500, "guild_id": 346515443869286410},
    118: {"name": "In-Game Ban Appeal", "parent_type_id": 500, "guild_id": 346515443869286410},
    119: {"name": "Reimbursement Request", "parent_type_id": 501, "guild_id": 346515443869286410},
    120: {"name": "Major Game Issues", "parent_type_id": 501, "guild_id": 346515443869286410},
    121: {"name": "Security Concerns", "parent_type_id": 501, "guild_id": 346515443869286410}
}


def lookup(type_id: int):
    """Return the override for a type ID, or None."""
    entry = ORPHAN_TYPES.get(type_id)
    if not entry:
        return None

    name = entry.get("name")
    if not name:
        return None

    return {
        "name": str(name),
        "parent_type_id": entry.get("parent_type_id"),
        "guild_id": entry.get("guild_id"),
    }


def validate() -> list:
    """Cheap self-check, surfaced in the export's response embed.

    Catches the mistakes that are easy to make by hand: a missing name, a
    parent that points at itself, and a parent chain deeper than one level
    (the ticket system only ever supported parent -> subtype)."""
    problems = []

    for type_id, entry in ORPHAN_TYPES.items():
        if not isinstance(type_id, int):
            problems.append(f"key `{type_id}` is not an integer type ID")
            continue
        if not entry.get("name"):
            problems.append(f"`{type_id}` has no name")

        parent = entry.get("parent_type_id")
        if parent is None:
            continue
        if parent == type_id:
            problems.append(f"`{type_id}` is listed as its own parent")
            continue

        grandparent = ORPHAN_TYPES.get(parent, {}).get("parent_type_id")
        if grandparent is not None:
            problems.append(
                f"`{type_id}` -> `{parent}` -> `{grandparent}`:"
                " subtypes cannot themselves have subtypes"
            )

    return problems