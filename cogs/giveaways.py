"""Giveaways for B_Media Community Bot: button entry, captcha, presets, schedules.

- /giveaway start: mods start a giveaway (from a preset or from scratch), now or later
  (`starts_in`). The bot posts a card with an **Enter** button. Everything lives in the
  database, so cards, buttons and timers survive restarts.
- Entering: the Enter button opens a tiny math captcha ("7 + 5 = ?") in a pop-up. The slash
  commands /giveaway enter + /giveaway answer still work as a fallback.
- Drawing: the ticker draws automatically when time runs out. Mods can draw early, reroll
  everyone, or reroll a single winner. Bonus-entry roles give extra tickets (weighted draw).
- Presets (/giveaway preset): mods save a whole giveaway setup per server and edit it in a
  panel (buttons, pop-up forms and role/channel pickers). Presets can repeat on a schedule,
  e.g. a weekly giveaway that starts itself.

Eligibility rules: required roles (any or all of them), excluded roles, minimum account age.
They're checked on entry and again at draw time. Winners get announced (pinged) in the
channel, DMed their prize, and optionally given a winner role.

No message content or members intent needed.
"""

import asyncio
import json
import logging
import random
import re
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.moderation import fmt_duration, parse_duration
from cogs.setups import DB_PATH
from cogs.style import BAD, GOLD, OK, WARN, brand_footer, check

log = logging.getLogger("B_Media Community Bot")

# Giveaway limits
MIN_DURATION = 60              # 1 minute
MAX_DURATION = 90 * 86400      # 90 days
MAX_START_DELAY = 30 * 86400   # a scheduled giveaway starts at most 30 days out
MIN_REPEAT = 3600              # recurring presets: at most once an hour
MAX_WINNERS = 20
MAX_ROLE_LIST = 10             # roles per required/excluded/bonus list
MAX_BONUS = 10                 # most tickets one member can have (1 + up to 9 extra)
MAX_CAPTCHA_TTL = 600          # seconds a captcha stays valid
MAX_CAPTCHA_TRIES = 5          # wrong answers before a short lockout
CAPTCHA_LOCKOUT = 60           # seconds locked out after too many wrong answers
MAX_PRESETS = 25
MAX_PRESET_NAME = 40
MAX_DESC = 1000
MAX_PRIZE = 256
DEFAULT_EMOJI = "🎉"
DEFAULT_WINNERS = 1
DEFAULT_DURATION = 86400
FETCH_BATCH = 25               # members fetched in parallel when re-checking eligibility
FETCH_LIMIT = 500              # most members re-checked per draw (the rest are kept as entered)
REFRESH_DELAY = 3              # seconds to batch card updates when many people enter at once

CAPTCHA_OPS = ("+", "-", "×")
PLACES = ("🥇", "🥈", "🥉")

MENTION_RE = re.compile(r"<@&(\d{15,21})>")
ROLE_REF_RE = re.compile(r"<@&(\d{15,21})>|(\d{15,21})")
BONUS_RE = re.compile(r"^(.+?)\s*(?:[=:]|\s)\s*\+?(\d{1,2})$")


# ---------- Small helpers ----------

def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def now_ts() -> int:
    return int(time.time())


def load_json(text, default):
    if not text:
        return default
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def make_captcha() -> tuple[str, int]:
    """A math question and its answer. Single-digit numbers only (1-9)."""
    op = random.choice(CAPTCHA_OPS)
    if op == "+":
        a, b = random.randint(1, 9), random.randint(1, 9)
        answer = a + b
    elif op == "-":
        a, b = sorted((random.randint(1, 9), random.randint(1, 9)), reverse=True)
        answer = a - b
    else:
        a, b = random.randint(2, 9), random.randint(2, 9)
        answer = a * b
    return f"{a} {op} {b} = ?", answer


def guild_member(user: discord.abc.User) -> discord.Member | None:
    """The user as a guild member, or None if they're not in the server."""
    if getattr(user, "guild", None) is not None and hasattr(user, "roles"):
        return user
    return None


def place_label(i: int) -> str:
    return PLACES[i] if i < len(PLACES) else f"**#{i + 1}**"


def weighted_pick(pool: list[tuple[int, int]], k: int) -> list[int]:
    """Pick k distinct user IDs; each (user_id, tickets) entry is weighted by its tickets.

    Efraimidis–Spirakis: key = u^(1/w), keep the k largest. Uses the OS RNG.
    """
    rng = random.SystemRandom()
    keyed = sorted(pool, key=lambda e: rng.random() ** (1 / max(e[1], 1)), reverse=True)
    return [uid for uid, _ in keyed[:k]]


# ---------- Role text parsing (pop-up forms and slash options) ----------

def split_items(text: str | None) -> list[str]:
    """One item per line. Bullets ('- ', '• ') are ignored."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("-•*").strip()
        if line:
            out.append(line)
    return out


def find_role(guild: discord.Guild, text: str) -> discord.Role | None:
    """A role from a mention, an ID, or its exact name (case-insensitive, '@' optional)."""
    text = text.strip()
    m = ROLE_REF_RE.fullmatch(text)
    if m:
        return guild.get_role(int(m.group(1) or m.group(2)))
    name = text.lstrip("@").strip().lower()
    return discord.utils.find(lambda r: r.name.lower() == name, guild.roles)


def resolve_chunks(guild: discord.Guild, item: str) -> list[tuple[str, discord.Role | None]]:
    """One line → roles. A line can be one role, several mentions, or comma-separated names."""
    role = find_role(guild, item)
    if role is not None:
        return [(item, role)]
    mentions = MENTION_RE.findall(item)
    if mentions:
        return [(f"<@&{m}>", guild.get_role(int(m))) for m in mentions]
    parts = [p.strip() for p in item.split(",") if p.strip()]
    return [(p, find_role(guild, p)) for p in parts]


def parse_role_list(guild: discord.Guild, text: str | None) -> tuple[list[int], list[str]]:
    """Roles, one per line (or comma-separated in a slash option). → (role IDs, unknown items)."""
    ids, bad = [], []
    for item in split_items(text):
        for raw, role in resolve_chunks(guild, item):
            if role is None:
                bad.append(raw)
            elif role.id not in ids:
                ids.append(role.id)
    return ids, bad


def parse_bonus_roles(guild: discord.Guild, text: str | None) -> tuple[dict[int, int], list[str]]:
    """'Server Booster = 1' per line (or comma-separated) → ({role_id: total tickets}, problems).

    The number is EXTRA entries on top of the normal one; a role with no number gets +1.
    Stored as total tickets (extra + 1).
    """
    out, bad = {}, []
    items = []
    for line in split_items(text):
        items.extend(p.strip() for p in line.split(",") if p.strip())
    for item in items:
        role = find_role(guild, item)  # whole line is a role (names like "Level 10" stay intact)
        extra = 1
        if role is None:
            m = BONUS_RE.match(item)
            if not m:
                bad.append(f"couldn't find role `{clip(item, 40)}`")
                continue
            role = find_role(guild, m.group(1))
            extra = int(m.group(2))
            if role is None:
                bad.append(f"couldn't find role `{clip(m.group(1), 40)}`")
                continue
        if not 1 <= extra <= MAX_BONUS - 1:
            bad.append(f"{role.name}: extra entries must be 1–{MAX_BONUS - 1} (got {extra})")
        else:
            out[role.id] = extra + 1
    return out, bad


def role_label(guild: discord.Guild, rid: int) -> str:
    """How a role is written back into a form: its name, or its ID if the name is ambiguous/unknown."""
    role = guild.get_role(rid)
    if role is None:
        return str(rid)
    if sum(1 for r in guild.roles if r.name.lower() == role.name.lower()) > 1:
        return str(rid)
    return role.name


def role_lines(guild: discord.Guild, ids: list[int]) -> str:
    return "\n".join(role_label(guild, rid) for rid in ids)


def sorted_bonus(bonus: dict[int, int], guild: discord.Guild | None = None) -> list[tuple[int, int]]:
    """Bonus roles, fewest extra entries first; ties follow the server's role order (lowest role first)."""
    def key(kv):
        role = guild.get_role(kv[0]) if guild else None
        return kv[1], role.position if role else float("inf")
    return sorted(bonus.items(), key=key)


def bonus_lines(guild: discord.Guild, bonus: dict[int, int]) -> str:
    return "\n".join(f"{role_label(guild, rid)} = {n - 1}" for rid, n in sorted_bonus(bonus, guild))


def mentions(ids) -> str:
    return " ".join(f"<@&{rid}>" for rid in ids)


# ---------- Settings (shared shape for presets and giveaways) ----------

# Columns a preset and a giveaway both have. `required_role_id` is the old single required
# role; it's still read (merged into required_role_ids) but no longer written.
SETTING_COLS = ("title", "description", "prize", "prizes", "duration_seconds", "winners", "emoji",
                "channel_id", "ping_role_id", "winner_role_id", "required_role_id", "required_role_ids",
                "required_mode", "excluded_role_ids", "bonus_roles", "min_account_days")


def default_settings() -> dict:
    return {
        "title": None, "description": None, "prize": None, "prizes": [],
        "duration_seconds": DEFAULT_DURATION, "winners": DEFAULT_WINNERS, "emoji": DEFAULT_EMOJI,
        "channel_id": None, "ping_role_id": None, "winner_role_id": None,
        "required_role_ids": [], "required_mode": "any", "excluded_role_ids": [], "bonus_roles": {},
        "min_account_days": 0,
    }


def row_settings(row: dict) -> dict:
    """A preset or giveaway row → settings dict (lists decoded, defaults filled)."""
    required = [int(r) for r in load_json(row.get("required_role_ids"), [])]
    legacy = row.get("required_role_id")
    if legacy and legacy not in required:
        required.insert(0, legacy)
    bonus = {}
    for k, v in load_json(row.get("bonus_roles"), {}).items():
        try:
            bonus[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return {
        "title": row.get("title"),
        "description": row.get("description"),
        "prize": row.get("prize"),
        "prizes": [str(p) for p in load_json(row.get("prizes"), [])],
        "duration_seconds": row.get("duration_seconds") or DEFAULT_DURATION,
        "winners": row.get("winners") or DEFAULT_WINNERS,
        "emoji": row.get("emoji") or DEFAULT_EMOJI,
        "channel_id": row.get("channel_id"),
        "ping_role_id": row.get("ping_role_id"),
        "winner_role_id": row.get("winner_role_id"),
        "required_role_ids": required,
        "required_mode": row.get("required_mode") if row.get("required_mode") in ("any", "all") else "any",
        "excluded_role_ids": [int(r) for r in load_json(row.get("excluded_role_ids"), [])],
        "bonus_roles": bonus,
        "min_account_days": row.get("min_account_days") or 0,
    }


def settings_columns(s: dict) -> dict:
    """Settings dict → DB column values (lists as JSON)."""
    return {
        "title": s.get("title"),
        "description": s.get("description"),
        "prize": s.get("prize"),
        "prizes": json.dumps(s.get("prizes") or []),
        "duration_seconds": s["duration_seconds"],
        "winners": s["winners"],
        "emoji": s.get("emoji") or DEFAULT_EMOJI,
        "channel_id": s.get("channel_id"),
        "ping_role_id": s.get("ping_role_id"),
        "winner_role_id": s.get("winner_role_id"),
        "required_role_id": None,
        "required_role_ids": json.dumps(s.get("required_role_ids") or []),
        "required_mode": s.get("required_mode") or "any",
        "excluded_role_ids": json.dumps(s.get("excluded_role_ids") or []),
        "bonus_roles": json.dumps({str(k): v for k, v in (s.get("bonus_roles") or {}).items()}),
        "min_account_days": s.get("min_account_days") or 0,
    }


def validate_settings(s: dict, guild: discord.Guild) -> str | None:
    """Why these settings can't be used, or None if they're fine."""
    if not MIN_DURATION <= s["duration_seconds"] <= MAX_DURATION:
        return "Duration must be between 1 minute and 90 days, e.g. `1 week`, `2 days` or `1h30m`."
    if not 1 <= s["winners"] <= MAX_WINNERS:
        return f"Winners must be between 1 and {MAX_WINNERS}."
    if len(s["prizes"]) > MAX_WINNERS:
        return f"At most {MAX_WINNERS} per-place prizes."
    for key, what in (("ping_role_id", "ping role"), ("winner_role_id", "winner role")):
        role = guild.get_role(s[key]) if s.get(key) else None
        if role is not None and role.is_default():
            return f"The {what} can't be @everyone."
        if key == "winner_role_id" and role is not None and role.managed:
            return f"**{role.name}** is managed by an integration, so I can't give it out."
    lists = (("required_role_ids", "required roles"), ("excluded_role_ids", "excluded roles"),
             ("bonus_roles", "bonus-entry roles"))
    for key, what in lists:
        ids = list(s[key])
        if len(ids) > MAX_ROLE_LIST:
            return f"At most {MAX_ROLE_LIST} {what}."
        if guild.default_role.id in ids:
            return f"@everyone can't be one of the {what}."
    clash = set(s["required_role_ids"]) & set(s["excluded_role_ids"])
    if clash:
        return f"{mentions(clash)} is both required and excluded."
    if not 0 <= (s["min_account_days"] or 0) <= 3650:
        return "Minimum account age must be between 0 and 3650 days."
    return None


def prize_for(s: dict, place: int) -> str | None:
    """The prize for a winner at this place (0-based). Per-place prizes first, then the main prize."""
    if place < len(s["prizes"]):
        return s["prizes"][place]
    return s.get("prize")


def prize_block(s: dict) -> str | None:
    """Prize text for the card: per-place lines, or the single prize."""
    if s["prizes"]:
        lines = [f"{place_label(i)} {clip(p, 100)}" for i, p in enumerate(s["prizes"])]
        if s.get("prize") and s["winners"] > len(s["prizes"]):
            lines.append(f"Everyone else: {clip(s['prize'], 100)}")
        return clip("\n".join(lines), 1024)
    return clip(s["prize"], MAX_PRIZE) if s.get("prize") else None


# ---------- Storage ----------

# Column → SQLite type. CREATE TABLE uses these; columns missing from an older DB are added.
PRESET_SCHEMA = {
    "guild_id": "INTEGER", "name": "TEXT", "title": "TEXT", "description": "TEXT", "prize": "TEXT",
    "prizes": "TEXT", "duration_seconds": "INTEGER", "winners": "INTEGER", "emoji": "TEXT",
    "channel_id": "INTEGER", "ping_role_id": "INTEGER", "winner_role_id": "INTEGER",
    "required_role_id": "INTEGER", "required_role_ids": "TEXT", "required_mode": "TEXT",
    "excluded_role_ids": "TEXT", "bonus_roles": "TEXT", "min_account_days": "INTEGER",
    "repeat_every": "INTEGER", "next_run": "INTEGER", "created_by": "INTEGER", "created_at": "INTEGER",
    "updated_at": "INTEGER",
}
GIVEAWAY_SCHEMA = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "guild_id": "INTEGER", "channel_id": "INTEGER",
    "message_id": "INTEGER", "title": "TEXT", "description": "TEXT", "prize": "TEXT", "prizes": "TEXT",
    "winners": "INTEGER", "duration_seconds": "INTEGER", "start_at": "INTEGER", "ends_at": "INTEGER",
    "emoji": "TEXT", "ping_role_id": "INTEGER", "winner_role_id": "INTEGER", "required_role_id": "INTEGER",
    "required_role_ids": "TEXT", "required_mode": "TEXT", "excluded_role_ids": "TEXT", "bonus_roles": "TEXT",
    "min_account_days": "INTEGER", "status": "TEXT", "created_by": "INTEGER", "created_at": "INTEGER",
    "ended_at": "INTEGER", "winner_ids": "TEXT", "entries": "INTEGER DEFAULT 0", "preset_name": "TEXT",
}
ENTRY_SCHEMA = {"giveaway_id": "INTEGER", "user_id": "INTEGER", "joined_at": "INTEGER",
                "weight": "INTEGER DEFAULT 1"}
CAPTCHA_SCHEMA = {"user_id": "INTEGER PRIMARY KEY", "question": "TEXT", "answer": "INTEGER",
                  "expires_at": "INTEGER", "tries": "INTEGER DEFAULT 0", "giveaway_id": "INTEGER"}


class GiveawayDB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        c = self.conn

        def cols(schema: dict) -> str:
            return ", ".join(f"{k} {v}" for k, v in schema.items())

        c.execute(f"CREATE TABLE IF NOT EXISTS giveaway_presets ({cols(PRESET_SCHEMA)}, PRIMARY KEY (guild_id, name))")
        c.execute(f"CREATE TABLE IF NOT EXISTS giveaways ({cols(GIVEAWAY_SCHEMA)})")
        c.execute(f"CREATE TABLE IF NOT EXISTS giveaway_entries ({cols(ENTRY_SCHEMA)},"
                  " PRIMARY KEY (giveaway_id, user_id))")
        c.execute(f"CREATE TABLE IF NOT EXISTS giveaway_captchas ({cols(CAPTCHA_SCHEMA)})")

        # Auto-migrate: add any column an older database doesn't have yet
        added: dict[str, set] = {}
        for table, schema in (("giveaway_presets", PRESET_SCHEMA), ("giveaways", GIVEAWAY_SCHEMA),
                              ("giveaway_entries", ENTRY_SCHEMA), ("giveaway_captchas", CAPTCHA_SCHEMA)):
            existing = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for col, typ in schema.items():
                if col not in existing and "PRIMARY KEY" not in typ:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                    added.setdefault(table, set()).add(col)
        # Older presets kept the prize in `description`; move it to the new `prize` column
        if "prize" in added.get("giveaway_presets", set()):
            c.execute("UPDATE giveaway_presets SET prize = description, description = NULL")
        c.execute("CREATE INDEX IF NOT EXISTS giveaways_status ON giveaways (status, ends_at)")
        c.execute("CREATE INDEX IF NOT EXISTS giveaways_message ON giveaways (message_id)")
        c.commit()

    # ----- presets -----

    def preset(self, guild_id: int, name: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM giveaway_presets WHERE guild_id = ? AND name = ? COLLATE NOCASE",
                                (guild_id, name.strip())).fetchone()
        return dict(row) if row else None

    def presets(self, guild_id: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM giveaway_presets WHERE guild_id = ? ORDER BY name COLLATE NOCASE",
                                 (guild_id,)).fetchall()
        return [dict(r) for r in rows]

    def preset_count(self, guild_id: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM giveaway_presets WHERE guild_id = ?", (guild_id,)).fetchone()[0]

    def create_preset(self, guild_id: int, name: str, columns: dict, created_by: int):
        data = {"guild_id": guild_id, "name": name, **columns, "created_by": created_by,
                "created_at": now_ts(), "updated_at": now_ts()}
        keys = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        self.conn.execute(f"INSERT INTO giveaway_presets ({keys}) VALUES ({marks})", tuple(data.values()))
        self.conn.commit()

    def update_preset(self, guild_id: int, name: str, **fields):
        fields["updated_at"] = now_ts()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE giveaway_presets SET {cols} WHERE guild_id = ? AND name = ? COLLATE NOCASE",
                          (*fields.values(), guild_id, name))
        self.conn.commit()

    def rename_preset(self, guild_id: int, old: str, new: str):
        self.conn.execute("UPDATE giveaway_presets SET name = ?, updated_at = ? WHERE guild_id = ?"
                          " AND name = ? COLLATE NOCASE", (new, now_ts(), guild_id, old))
        self.conn.commit()

    def delete_preset(self, guild_id: int, name: str) -> bool:
        cur = self.conn.execute("DELETE FROM giveaway_presets WHERE guild_id = ? AND name = ? COLLATE NOCASE",
                                (guild_id, name.strip()))
        self.conn.commit()
        return cur.rowcount > 0

    def due_presets(self, now: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM giveaway_presets WHERE repeat_every > 0 AND next_run <= ?",
                                 (now,)).fetchall()
        return [dict(r) for r in rows]

    # ----- giveaways -----

    def create(self, guild_id: int, channel_id: int, columns: dict, *, created_by: int, status: str,
               start_at: int, ends_at: int, preset_name: str | None) -> int:
        data = {**columns, "guild_id": guild_id, "channel_id": channel_id, "status": status,
                "start_at": start_at, "ends_at": ends_at, "created_by": created_by, "created_at": now_ts(),
                "entries": 0, "preset_name": preset_name}
        keys = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        cur = self.conn.execute(f"INSERT INTO giveaways ({keys}) VALUES ({marks})", tuple(data.values()))
        self.conn.commit()
        return cur.lastrowid

    def giveaway(self, giveaway_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,)).fetchone()
        return dict(row) if row else None

    def set_giveaway(self, giveaway_id: int, **fields):
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE giveaways SET {cols} WHERE id = ?", (*fields.values(), giveaway_id))
        self.conn.commit()

    def with_status(self, guild_id: int, *statuses: str) -> list[dict]:
        marks = ", ".join("?" for _ in statuses)
        rows = self.conn.execute(f"SELECT * FROM giveaways WHERE guild_id = ? AND status IN ({marks})"
                                 " ORDER BY id DESC", (guild_id, *statuses)).fetchall()
        return [dict(r) for r in rows]

    def running(self, guild_id: int) -> list[dict]:
        return self.with_status(guild_id, "running")

    def due(self, now: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM giveaways WHERE status = 'running' AND ends_at <= ?", (now,)).fetchall()
        return [dict(r) for r in rows]

    def due_scheduled(self, now: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM giveaways WHERE status = 'scheduled' AND start_at <= ?",
                                 (now,)).fetchall()
        return [dict(r) for r in rows]

    def by_message(self, message_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM giveaways WHERE message_id = ?", (message_id,)).fetchone()
        return dict(row) if row else None

    def recent(self, guild_id: int, limit: int = 10) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM giveaways WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
                                 (guild_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # ----- entries -----

    def enter(self, giveaway_id: int, user_id: int, weight: int = 1) -> bool:
        """Join a giveaway. False if already entered."""
        cur = self.conn.execute("INSERT OR IGNORE INTO giveaway_entries (giveaway_id, user_id, joined_at, weight)"
                                " VALUES (?, ?, ?, ?)", (giveaway_id, user_id, now_ts(), weight))
        if cur.rowcount:
            self.conn.execute("UPDATE giveaways SET entries = entries + 1 WHERE id = ?", (giveaway_id,))
        self.conn.commit()
        return bool(cur.rowcount)

    def leave(self, giveaway_id: int, user_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?",
                                (giveaway_id, user_id))
        if cur.rowcount:
            self.conn.execute("UPDATE giveaways SET entries = MAX(entries - 1, 0) WHERE id = ?", (giveaway_id,))
        self.conn.commit()
        return bool(cur.rowcount)

    def entry(self, giveaway_id: int, user_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?",
                                (giveaway_id, user_id)).fetchone()
        return dict(row) if row else None

    def entries(self, giveaway_id: int) -> list[tuple[int, int]]:
        """[(user_id, tickets)] in join order."""
        rows = self.conn.execute("SELECT user_id, weight FROM giveaway_entries WHERE giveaway_id = ?"
                                 " ORDER BY joined_at", (giveaway_id,)).fetchall()
        return [(r[0], r[1] or 1) for r in rows]

    def entry_count(self, giveaway_id: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id = ?",
                                 (giveaway_id,)).fetchone()[0]

    # ----- captchas -----

    def set_captcha(self, user_id: int, question: str, answer: int, ttl: int, giveaway_id: int):
        self.conn.execute(
            "INSERT OR REPLACE INTO giveaway_captchas (user_id, question, answer, expires_at, tries, giveaway_id)"
            " VALUES (?, ?, ?, ?, 0, ?)", (user_id, question, answer, now_ts() + ttl, giveaway_id))
        self.conn.commit()

    def captcha(self, user_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM giveaway_captchas WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def clear_captcha(self, user_id: int):
        self.conn.execute("DELETE FROM giveaway_captchas WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def bump_captcha_tries(self, user_id: int) -> int:
        self.conn.execute("UPDATE giveaway_captchas SET tries = tries + 1 WHERE user_id = ?", (user_id,))
        self.conn.commit()
        row = self.conn.execute("SELECT tries FROM giveaway_captchas WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else 0

    def lock_captcha(self, user_id: int, seconds: int):
        """Too many wrong answers: keep the row (tries maxed) so no new captcha is issued for a bit."""
        self.conn.execute("UPDATE giveaway_captchas SET expires_at = ? WHERE user_id = ?",
                          (now_ts() + seconds, user_id))
        self.conn.commit()

    def prune_captchas(self):
        self.conn.execute("DELETE FROM giveaway_captchas WHERE expires_at < ?", (now_ts(),))
        self.conn.commit()


# ---------- Eligibility ----------

def eligibility_problem(member: discord.Member, s: dict) -> str | None:
    """Why this member can't enter, or None if they can."""
    required = [r for r in (member.guild.get_role(rid) for rid in s["required_role_ids"]) if r]
    if s["required_role_ids"] and not required:
        return "This giveaway's required role(s) no longer exist, so nobody can enter. Let a mod know."
    if required:
        has = [r for r in required if member.get_role(r.id)]
        names = ", ".join(f"**{r.name}**" for r in required)
        if s["required_mode"] == "all" and len(has) < len(required):
            missing = ", ".join(f"**{r.name}**" for r in required if r not in has)
            return f"You need all of these roles to enter: {names} (missing {missing})."
        if s["required_mode"] != "all" and not has:
            return (f"You need the {names} role to enter this giveaway." if len(required) == 1
                    else f"You need one of these roles to enter: {names}.")
    for rid in s["excluded_role_ids"]:
        role = member.get_role(rid)
        if role is not None:
            return f"The **{role.name}** role can't enter this giveaway."
    min_days = s["min_account_days"] or 0
    if min_days:
        age = (discord.utils.utcnow() - member.created_at).days
        if age < min_days:
            return f"Your account must be at least **{min_days} day(s)** old to enter (yours is {age})."
    return None


def tickets_for(member: discord.Member, s: dict) -> int:
    """Entries this member gets: the best bonus among their roles, else 1."""
    return max([n for rid, n in s["bonus_roles"].items() if member.get_role(rid)], default=1)


def eligibility_summary(s: dict) -> str:
    """'Who can enter' lines for the card."""
    lines = []
    if s["required_role_ids"]:
        joiner = " **and** " if s["required_mode"] == "all" else " **or** "
        lines.append("✅ Must have " + joiner.join(f"<@&{r}>" for r in s["required_role_ids"]))
    if s["excluded_role_ids"]:
        lines.append("🚫 Can't have " + mentions(s["excluded_role_ids"]))
    if s["min_account_days"]:
        lines.append(f"🎂 Account at least {s['min_account_days']} day(s) old")
    return clip("\n".join(lines), 1024)


def bonus_summary(s: dict, guild: discord.Guild | None = None) -> str:
    return clip("\n".join(f"<@&{rid}> · **+{n - 1}** extra {'entry' if n == 2 else 'entries'}"
                          for rid, n in sorted_bonus(s["bonus_roles"], guild)), 1024)


# ---------- Embeds ----------

STATUS_LABEL = {"running": "🟢 running", "scheduled": "🕒 scheduled", "ended": "🏁 ended",
                "cancelled": "⛔ cancelled"}


def giveaway_embed(g: dict, entries: int, guild: discord.Guild | None = None) -> discord.Embed:
    """The public giveaway card. Rebuilt from the DB so it always matches the stored state."""
    s = row_settings(g)
    status = g["status"]
    color = {"running": GOLD, "ended": OK, "cancelled": BAD}.get(status, GOLD)
    title = f"{s['emoji']} {g['title']}"
    if status == "ended":
        title += " · ended"
    elif status == "cancelled":
        title += " · cancelled"
    e = discord.Embed(title=clip(title, 256), color=color, description=s["description"] or None)
    if prizes := prize_block(s):
        e.add_field(name="🎁 Prizes" if s["prizes"] else "🎁 Prize", value=prizes, inline=False)
    e.add_field(name="🏆 Winners", value=f"**{s['winners']}**", inline=True)
    e.add_field(name="👥 Entries", value=f"**{entries}**", inline=True)
    if status == "running":
        e.add_field(name="⏰ Ends", value=f"<t:{g['ends_at']}:R>", inline=True)
    elif status == "ended":
        winners = load_json(g.get("winner_ids"), [])
        e.add_field(name="⏰ Ended", value=f"<t:{g.get('ended_at') or g['ends_at']}:R>", inline=True)
        e.add_field(name="🎉 Winners" if len(winners) != 1 else "🎉 Winner",
                    value="\n".join(f"{place_label(i)} <@{uid}>" for i, uid in enumerate(winners))
                    or "Nobody (no eligible entries)", inline=False)
    else:
        e.add_field(name="⏰ Status", value=STATUS_LABEL.get(status, status), inline=True)
    if g.get("created_by"):
        e.add_field(name="🙋 Hosted by", value=f"<@{g['created_by']}>", inline=True)
    if rules := eligibility_summary(s):
        e.add_field(name="📋 Who can enter", value=rules, inline=False)
    if s["bonus_roles"]:
        e.add_field(name="🎟️ Bonus entries", value=bonus_summary(s, guild), inline=False)
    if status == "running":
        e.add_field(name="How to enter", value="Click **🎉 Enter** below (or run `/giveaway enter`).", inline=False)
    return brand_footer(e, f"Giveaway ID {g['id']}")


def preset_embed(p: dict, guild: discord.Guild) -> discord.Embed:
    """One preset's full settings."""
    s = row_settings(p)

    def role_or(rid, fallback):
        return f"<@&{rid}>" if rid and guild.get_role(rid) else fallback

    e = discord.Embed(title=f"🎛️ Preset: {p['name']}", color=GOLD)
    e.add_field(name="🏷️ Title", value=clip(s["title"] or p["name"], 256), inline=False)
    if prizes := prize_block(s):
        e.add_field(name="🎁 Prizes" if s["prizes"] else "🎁 Prize", value=prizes, inline=False)
    e.add_field(name="⏱️ Duration", value=fmt_duration(s["duration_seconds"]), inline=True)
    e.add_field(name="🏆 Winners", value=str(s["winners"]), inline=True)
    e.add_field(name="😀 Emoji", value=s["emoji"], inline=True)
    channel = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
    e.add_field(name="📢 Channel", value=channel.mention if channel else "where the command runs", inline=True)
    e.add_field(name="🔔 Ping role", value=role_or(s["ping_role_id"], "none"), inline=True)
    e.add_field(name="🏅 Winner role", value=role_or(s["winner_role_id"], "none (announce only)"), inline=True)
    e.add_field(name="📋 Who can enter", value=eligibility_summary(s) or "Everyone", inline=False)
    e.add_field(name="🎟️ Bonus entries", value=bonus_summary(s, guild) or "none", inline=False)
    if s["description"]:
        e.add_field(name="📝 Card text", value=clip(s["description"], 1024), inline=False)
    if p.get("repeat_every"):
        e.add_field(name="🔁 Repeats", value=f"every **{fmt_duration(p['repeat_every'])}** · next <t:{p['next_run']}:R>",
                    inline=False)
    return brand_footer(e, f"Start it: /giveaway preset apply name:{p['name']}")


def presets_embed(presets: list[dict]) -> discord.Embed:
    e = discord.Embed(title="🎛️ Giveaway presets", color=GOLD)
    if not presets:
        e.description = "No presets yet.\nMake one with `/giveaway preset create`."
        return brand_footer(e)
    lines = []
    for p in presets:
        s = row_settings(p)
        bits = [f"⏱️ {fmt_duration(s['duration_seconds'])}", f"🏆 {s['winners']}"]
        prize = s["prize"] or (s["prizes"][0] if s["prizes"] else None)
        if prize:
            bits.append(f"🎁 {clip(prize, 40)}")
        if s["required_role_ids"] or s["excluded_role_ids"] or s["min_account_days"]:
            bits.append("📋 rules")
        if s["bonus_roles"]:
            bits.append("🎟️ bonus")
        if p.get("repeat_every"):
            bits.append(f"🔁 every {fmt_duration(p['repeat_every'])}")
        lines.append(f"**{p['name']}** · " + " · ".join(bits))
    e.description = "\n".join(lines)
    return brand_footer(e, f"{len(presets)}/{MAX_PRESETS} preset(s)")


def entries_embed(g: dict, entries: list[tuple[int, int]]) -> discord.Embed:
    e = discord.Embed(title=f"{g['emoji'] or DEFAULT_EMOJI} {clip(g['title'], 200)} · entries", color=GOLD)
    lines = [f"<@{uid}>" + (f" · +{w - 1} bonus" if w > 1 else "") for uid, w in entries[:100]]
    if len(entries) > 100:
        lines.append(f"…and {len(entries) - 100} more")
    e.description = "\n".join(lines) or "No entries yet."
    e.add_field(name="👥 Members", value=f"**{len(entries)}**", inline=True)
    e.add_field(name="🎟️ Tickets", value=f"**{sum(w for _, w in entries)}**", inline=True)
    return brand_footer(e, f"Giveaway ID {g['id']}")


# ---------- Buttons and pop-up forms ----------

class EntryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gw:(?P<action>enter|leave):(?P<id>\d+)"):
    """Enter (on the card) and Leave (in the private reply). Persistent across restarts."""

    def __init__(self, action: str, giveaway_id: int):
        enter = action == "enter"
        super().__init__(discord.ui.Button(
            label="Enter" if enter else "Leave giveaway", emoji="🎉" if enter else "👋",
            style=discord.ButtonStyle.success if enter else discord.ButtonStyle.secondary,
            custom_id=f"gw:{action}:{giveaway_id}",
        ))
        self.action = action
        self.giveaway_id = giveaway_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("Giveaways")
        if cog is None:
            return
        if self.action == "enter":
            await cog.button_enter(interaction, self.giveaway_id)
        else:
            await cog.button_leave(interaction, self.giveaway_id)


def card_view(giveaway_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(EntryButton("enter", giveaway_id))
    return view


def leave_view(giveaway_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(EntryButton("leave", giveaway_id))
    return view


class CaptchaModal(discord.ui.Modal):
    def __init__(self, cog: "Giveaways", giveaway_id: int, question: str):
        super().__init__(title="Quick check before you enter")
        self.cog = cog
        self.giveaway_id = giveaway_id
        self.answer = discord.ui.TextInput(label=clip(f"What is {question.removesuffix(' = ?')}?", 45),
                                           placeholder="Type the number", max_length=6, required=True)
        self.add_item(self.answer)

    async def on_submit(self, interaction: discord.Interaction):
        member = guild_member(interaction.user)
        try:
            answer = int(self.answer.value.strip())
        except ValueError:
            await interaction.response.send_message("🧮 Please type a number. Click **Enter** to try again.",
                                                    ephemeral=True)
            return
        msg, entered = await self.cog.solve_captcha(member, answer, giveaway_id=self.giveaway_id, via_button=True)
        await interaction.response.send_message(msg, ephemeral=True,
                                                view=leave_view(self.giveaway_id) if entered else discord.utils.MISSING)


class PresetModal(discord.ui.Modal):
    """One section of a preset, edited in a pop-up. Saves, then refreshes the panel it came from."""

    SECTIONS = {
        "basics": "Preset basics",
        "prizes": "Preset prizes",
        "rules": "Preset entry rules",
    }

    def __init__(self, cog: "Giveaways", guild: discord.Guild, name: str, section: str, owner_id: int):
        super().__init__(title=clip(f"{self.SECTIONS[section]}: {name}", 45))
        self.cog, self.guild, self.name, self.section, self.owner_id = cog, guild, name, section, owner_id
        p = cog.db.preset(guild.id, name) or {}
        s = row_settings(p)
        self.inputs: dict[str, discord.ui.TextInput] = {}

        def add(key, label, default, placeholder, *, paragraph=False, max_length=None):
            ti = discord.ui.TextInput(
                label=label, default=(default or None), placeholder=clip(placeholder, 100), required=False,
                style=discord.TextStyle.paragraph if paragraph else discord.TextStyle.short,
                max_length=max_length,
            )
            self.add_item(ti)
            self.inputs[key] = ti

        if section == "basics":
            add("title", "Giveaway title", s["title"] or name, "e.g. Weekly IEM giveaway", max_length=256)
            add("duration", "Duration", fmt_duration(s["duration_seconds"]), "e.g. 1 week, 2 days, 1 hour 30 minutes",
                max_length=40)
            add("winners", "Number of winners", str(s["winners"]), f"1–{MAX_WINNERS}", max_length=2)
            add("emoji", "Card emoji", s["emoji"], "e.g. 🎉", max_length=8)
            add("description", "Card text (optional)", s["description"], "Shown on the giveaway card",
                paragraph=True, max_length=MAX_DESC)
        elif section == "prizes":
            add("prize", "Prize", s["prize"], "e.g. A pair of HD 800 S", max_length=MAX_PRIZE)
            add("prizes", "Prize per place (optional)", "\n".join(s["prizes"]),
                "One per line, e.g.\nHD 800 S\nMoondrop Aria\n$20 gift card", paragraph=True, max_length=2000)
        else:
            add("required", "Required roles (optional)", role_lines(guild, s["required_role_ids"]),
                "One per line, e.g.\nVerified\nLevel 10", paragraph=True, max_length=1000)
            add("mode", "Required roles: any or all?", s["required_mode"], "any = one of them is enough",
                max_length=3)
            add("excluded", "Excluded roles (optional)", role_lines(guild, s["excluded_role_ids"]),
                "One per line, e.g.\nMuted\nPast winner", paragraph=True, max_length=1000)
            add("bonus", "Bonus roles = extra entries", bonus_lines(guild, s["bonus_roles"]),
                "Pick roles in the panel, or one per line, e.g.\nServer Booster = 1\nPatron = 2",
                paragraph=True, max_length=1000)
            add("age", "Minimum account age in days", str(s["min_account_days"] or 0), "0 = no minimum",
                max_length=4)

    async def on_submit(self, interaction: discord.Interaction):
        p = self.cog.db.preset(self.guild.id, self.name)
        if p is None:
            await interaction.response.send_message("❌ That preset no longer exists.", ephemeral=True)
            return
        s = row_settings(p)
        v = {k: ti.value.strip() for k, ti in self.inputs.items()}
        problems = []
        if self.section == "basics":
            s["title"] = clip(v["title"], 256) or p["name"]
            seconds = parse_duration(v["duration"]) if v["duration"] else None
            if not seconds:
                problems.append(f"Duration `{clip(v['duration'], 20)}` isn't valid. Try `1 week`, `2 days` or `1h30m`.")
            else:
                s["duration_seconds"] = seconds
            if not v["winners"].isdigit():
                problems.append("Winners must be a number.")
            else:
                s["winners"] = int(v["winners"])
            s["emoji"] = v["emoji"] or DEFAULT_EMOJI
            s["description"] = v["description"] or None
        elif self.section == "prizes":
            s["prize"] = v["prize"] or None
            s["prizes"] = [clip(x, MAX_PRIZE) for x in split_items(v["prizes"])]
            if len(s["prizes"]) > s["winners"]:
                s["winners"] = min(len(s["prizes"]), MAX_WINNERS)
        else:
            s["required_role_ids"], bad_req = parse_role_list(self.guild, v["required"])
            s["excluded_role_ids"], bad_exc = parse_role_list(self.guild, v["excluded"])
            s["bonus_roles"], bad_bonus = parse_bonus_roles(self.guild, v["bonus"])
            mode = (v["mode"] or "any").lower()
            if mode not in ("any", "all"):
                problems.append("Required roles mode must be `any` or `all`.")
            s["required_mode"] = mode if mode in ("any", "all") else "any"
            if v["age"] and not v["age"].isdigit():
                problems.append("Minimum account age must be a number of days.")
            else:
                s["min_account_days"] = int(v["age"] or 0)
            for label, bad in (("required", bad_req), ("excluded", bad_exc)):
                if bad:
                    problems.append(f"Unknown {label} role(s): " + ", ".join(clip(b, 60) for b in bad[:5]))
            if bad_bonus:
                problems.append("Bonus entries: " + "; ".join(bad_bonus[:5]))
        if not problems and (error := validate_settings(s, self.guild)):
            problems.append(error)
        if problems:
            await interaction.response.send_message(
                "❌ Nothing saved:\n" + "\n".join(f"• {x}" for x in problems), ephemeral=True)
            return
        self.cog.db.update_preset(self.guild.id, p["name"], **settings_columns(s))
        embed, view = self.cog.preset_panel(self.guild, p["name"], self.owner_id)
        await interaction.response.edit_message(content="✅ Saved.", embed=embed, view=view)


class PresetPanel(discord.ui.View):
    """Editor for one preset: pop-up forms for text, pickers for channel and roles."""

    def __init__(self, cog: "Giveaways", guild: discord.Guild, name: str, owner_id: int):
        super().__init__(timeout=900)
        self.cog, self.guild, self.name, self.owner_id = cog, guild, name, owner_id
        p = cog.db.preset(guild.id, name) or {}
        s = row_settings(p)

        for section, label, emoji in (("basics", "Basics", "📝"), ("prizes", "Prizes", "🎁"),
                                      ("rules", "Entry rules", "📋")):
            button = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary, row=0)
            button.callback = self._open(section)
            self.add_item(button)
        start = discord.ui.Button(label="Start now", emoji="🚀", style=discord.ButtonStyle.success, row=0)
        start.callback = self._start
        self.add_item(start)

        channel = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
        self.channel_select = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news], min_values=0, max_values=1,
            placeholder="📢 Channel (empty = where the command runs)", row=1,
            default_values=[channel] if channel else [],
        )
        self.channel_select.callback = self._pick_channel
        self.add_item(self.channel_select)

        self.role_selects: dict[str, discord.ui.RoleSelect] = {}
        for row, key, placeholder in ((2, "ping_role_id", "🔔 Role to ping when it starts (optional)"),
                                      (3, "winner_role_id", "🏅 Role to give winners (optional)")):
            role = guild.get_role(s[key]) if s[key] else None
            select = discord.ui.RoleSelect(min_values=0, max_values=1, placeholder=placeholder, row=row,
                                           default_values=[role] if role else [])
            select.callback = self._pick_role(key)
            self.add_item(select)
            self.role_selects[key] = select

        bonus_roles = [r for r in (guild.get_role(rid) for rid in s["bonus_roles"]) if r]
        self.bonus_select = discord.ui.RoleSelect(
            min_values=0, max_values=MAX_ROLE_LIST, row=4, default_values=bonus_roles,
            placeholder="🎟️ Bonus roles: +1 entry each (change amounts in Entry rules)",
        )
        self.bonus_select.callback = self._pick_bonus
        self.add_item(self.bonus_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This panel isn't yours. Open your own with "
                                                    "`/giveaway preset edit`.", ephemeral=True)
            return False
        return True

    def _open(self, section: str):
        async def callback(interaction: discord.Interaction):
            if self.cog.db.preset(self.guild.id, self.name) is None:
                await interaction.response.send_message("❌ That preset no longer exists.", ephemeral=True)
                return
            await interaction.response.send_modal(
                PresetModal(self.cog, self.guild, self.name, section, self.owner_id))
        return callback

    async def _start(self, interaction: discord.Interaction):
        await self.cog.start_giveaway(interaction, preset=self.name)

    async def _pick_channel(self, interaction: discord.Interaction):
        values = self.channel_select.values
        channel_id = values[0].id if values else None
        if channel_id:
            channel = self.guild.get_channel(channel_id)
            problem = self.cog.channel_problem(channel) if channel else "I can't see that channel."
            if problem:
                await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
                return
        await self._save(interaction, channel_id=channel_id)

    async def _pick_bonus(self, interaction: discord.Interaction):
        p = self.cog.db.preset(self.guild.id, self.name)
        if p is None:
            await interaction.response.send_message("❌ That preset no longer exists.", ephemeral=True)
            return
        roles = self.bonus_select.values
        if any(r.is_default() for r in roles):
            await interaction.response.send_message("❌ @everyone can't be a bonus role.", ephemeral=True)
            return
        current = row_settings(p)["bonus_roles"]
        # Keep amounts already set; newly picked roles get +1 (2 tickets)
        bonus = {r.id: current.get(r.id, 2) for r in roles}
        await self._save(interaction, bonus_roles=json.dumps({str(k): v for k, v in bonus.items()}))

    def _pick_role(self, key: str):
        async def callback(interaction: discord.Interaction):
            values = self.role_selects[key].values
            role = values[0] if values else None
            if role is not None:
                if role.is_default():
                    await interaction.response.send_message("❌ Pick a real role, not @everyone.", ephemeral=True)
                    return
                if key == "winner_role_id" and (problem := self.cog.winner_role_problem(self.guild, role)):
                    await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
                    return
            await self._save(interaction, **{key: role.id if role else None})
        return callback

    async def _save(self, interaction: discord.Interaction, **fields):
        if self.cog.db.preset(self.guild.id, self.name) is None:
            await interaction.response.send_message("❌ That preset no longer exists.", ephemeral=True)
            return
        self.cog.db.update_preset(self.guild.id, self.name, **fields)
        embed, view = self.cog.preset_panel(self.guild, self.name, self.owner_id)
        self.stop()
        await interaction.response.edit_message(content="✅ Saved.", embed=embed, view=view)


# ---------- Cog ----------

class Giveaways(commands.Cog):
    giveaway = app_commands.Group(name="giveaway", description="Giveaways: start one, join, draw, manage presets",
                                  guild_only=True)
    preset_group = app_commands.Group(name="preset", description="Mods: reusable giveaway presets",
                                      parent=giveaway)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = GiveawayDB(DB_PATH)
        self.draw_lock = asyncio.Lock()
        self.captcha_lock = asyncio.Lock()
        self.pending_refresh: set[int] = set()
        self.bg_tasks: set[asyncio.Task] = set()

    async def cog_load(self):
        self.bot.add_dynamic_items(EntryButton)
        self.ticker.start()

    async def cog_unload(self):
        self.ticker.cancel()
        self.bot.remove_dynamic_items(EntryButton)
        for task in self.bg_tasks:
            task.cancel()
        self.db.conn.close()

    # ----- helpers -----

    def is_mod(self, member: discord.Member) -> bool:
        mod = self.bot.get_cog("Moderation")
        return mod.is_mod(member) if mod else member.guild_permissions.manage_guild

    async def require_mod(self, interaction: discord.Interaction) -> bool:
        """Mods-only commands. Replies + returns False if the caller isn't a mod."""
        if self.is_mod(interaction.user):
            return True
        await interaction.response.send_message(
            "Only moderators can do that (Administrators, Manage Server, or a mod role).", ephemeral=True)
        return False

    def target_giveaway(self, guild_id: int, giveaway_id: int | None) -> dict | None:
        g = self.db.giveaway(giveaway_id) if giveaway_id else None
        if g is None or g["guild_id"] != guild_id:
            return None
        return g

    async def channel_by_id(self, channel_id: int | None):
        """Cached channel, else fetched. None if it's gone."""
        if not channel_id:
            return None
        ch = self.bot.get_channel(channel_id)
        if ch is None:
            try:
                ch = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        return ch

    @staticmethod
    def channel_problem(channel) -> str | None:
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return "Giveaways need a text channel."
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return f"I need **View Channel**, **Send Messages** and **Embed Links** in {channel.mention} first."
        return None

    @staticmethod
    def winner_role_problem(guild: discord.Guild, role: discord.Role) -> str | None:
        if role.managed:
            return f"**{role.name}** is managed by an integration, so I can't give it out."
        if not guild.me.guild_permissions.manage_roles:
            return "I need the **Manage Roles** permission to give a winner role."
        if guild.me.top_role <= role:
            return (f"My role is below **{role.name}**, so I can't give it to winners. "
                    "Move my role higher in Server Settings → Roles.")
        return None

    def request_refresh(self, giveaway_id: int):
        """Update the card soon. Many entries in a few seconds become one edit."""
        if giveaway_id in self.pending_refresh:
            return
        self.pending_refresh.add(giveaway_id)

        async def later():
            try:
                await asyncio.sleep(REFRESH_DELAY)
            finally:
                self.pending_refresh.discard(giveaway_id)
            await self.refresh_card(giveaway_id)

        task = asyncio.create_task(later())
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)

    def parse_overrides(self, guild: discord.Guild, *, duration: str | None = None, prize: str | None = None,
                        description: str | None = None, winners: int | None = None, emoji: str | None = None,
                        channel: discord.abc.GuildChannel | None = None, ping_role: discord.Role | None = None,
                        winner_role: discord.Role | None = None, required_role: discord.Role | None = None,
                        excluded_roles: str | None = None, bonus_roles: str | None = None,
                        min_account_days: int | None = None, title: str | None = None) -> tuple[dict, str | None]:
        """Slash-command options → settings overrides (only the ones given). (overrides, error)."""
        o: dict = {}
        if title:
            o["title"] = clip(title.strip(), 256)
        if duration:
            seconds = parse_duration(duration)
            if not seconds:
                return {}, f"Duration `{clip(duration, 20)}` isn't valid. Try `1 week`, `2 days` or `1h30m`."
            o["duration_seconds"] = seconds
        if prize:
            o["prize"] = clip(prize, MAX_PRIZE)
        if description:
            o["description"] = clip(description, MAX_DESC)
        if winners is not None:
            o["winners"] = winners
        if emoji:
            o["emoji"] = emoji.strip()[:8] or DEFAULT_EMOJI
        if channel is not None:
            o["channel_id"] = channel.id
        if ping_role is not None:
            o["ping_role_id"] = ping_role.id
        if winner_role is not None:
            o["winner_role_id"] = winner_role.id
        if required_role is not None:
            o["required_role_ids"] = [required_role.id]
        if excluded_roles:
            ids, bad = parse_role_list(guild, excluded_roles)
            if bad:
                return {}, "Unknown excluded role(s): " + ", ".join(clip(b, 40) for b in bad[:5])
            o["excluded_role_ids"] = ids
        if bonus_roles:
            bonus, bad = parse_bonus_roles(guild, bonus_roles)
            if bad:
                return {}, "Couldn't read bonus roles: " + ", ".join(bad[:5])
            o["bonus_roles"] = bonus
        if min_account_days is not None:
            o["min_account_days"] = min_account_days
        return o, None

    async def preset_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.lower()
        return [app_commands.Choice(name=p["name"], value=p["name"])
                for p in self.db.presets(interaction.guild_id) if current in p["name"].lower()][:25]

    async def giveaway_autocomplete(self, interaction: discord.Interaction, current: str):
        """'ID 5 · Monthly giveaway · running' suggestions: live ones first, then recent."""
        order = {"running": 0, "scheduled": 1, "ended": 2, "cancelled": 3}
        rows = sorted(self.db.recent(interaction.guild_id, 50), key=lambda g: (order.get(g["status"], 4), -g["id"]))
        q = current.strip().lower().removeprefix("id").strip()
        out = []
        for g in rows:
            if q and not (str(g["id"]).startswith(q) or q in (g["title"] or "").lower()):
                continue
            label = f"ID {g['id']} · {clip(g['title'] or '', 60)} · {STATUS_LABEL.get(g['status'], g['status'])}"
            out.append(app_commands.Choice(name=clip(label, 100), value=g["id"]))
        return out[:25]

    def preset_panel(self, guild: discord.Guild, name: str, owner_id: int) -> tuple[discord.Embed, discord.ui.View]:
        p = self.db.preset(guild.id, name)
        embed = preset_embed(p, guild)
        embed.set_author(name="Editing — use the buttons and pickers below")
        return embed, PresetPanel(self, guild, p["name"], owner_id)

    # ===== Starting =====

    async def launch(self, guild: discord.Guild, channel, s: dict, created_by: int, *,
                     start_at: int | None = None, preset_name: str | None = None) -> tuple[int | None, str | None]:
        """Create a giveaway (scheduled or live). (giveaway id, error)."""
        now = now_ts()
        columns = settings_columns(s)
        if start_at and start_at > now + 30:
            gid = self.db.create(guild.id, channel.id, columns, created_by=created_by, status="scheduled",
                                 start_at=start_at, ends_at=start_at + s["duration_seconds"], preset_name=preset_name)
            return gid, None
        gid = self.db.create(guild.id, channel.id, columns, created_by=created_by, status="pending",
                             start_at=now, ends_at=now + s["duration_seconds"], preset_name=preset_name)
        error = await self.post_card(gid)
        return (None, error) if error else (gid, None)

    async def post_card(self, giveaway_id: int) -> str | None:
        """Post the card for a pending/scheduled giveaway and start its timer. Error text on failure."""
        g = self.db.giveaway(giveaway_id)
        guild = self.bot.get_guild(g["guild_id"])
        channel = await self.channel_by_id(g["channel_id"])
        problem = ("I'm not in that server anymore." if guild is None
                   else "The giveaway channel is gone." if channel is None
                   else self.channel_problem(channel))
        if problem:
            self.db.set_giveaway(giveaway_id, status="cancelled", ended_at=now_ts())
            return problem

        now = now_ts()
        self.db.set_giveaway(giveaway_id, status="running", start_at=now, ends_at=now + g["duration_seconds"])
        g = self.db.giveaway(giveaway_id)
        content, allowed = None, discord.AllowedMentions.none()
        role = guild.get_role(g["ping_role_id"]) if g.get("ping_role_id") else None
        if role:
            content = role.mention
            allowed = discord.AllowedMentions(roles=[role], users=False, everyone=False)
        try:
            msg = await channel.send(content=content, embed=giveaway_embed(g, 0, guild), view=card_view(giveaway_id),
                                     allowed_mentions=allowed)
        except discord.HTTPException as exc:
            self.db.set_giveaway(giveaway_id, status="cancelled", ended_at=now_ts())
            return f"Couldn't post in {channel.mention}: {exc}"
        self.db.set_giveaway(giveaway_id, message_id=msg.id)
        log.info("Giveaway #%s started in guild %s", giveaway_id, guild.id)
        return None

    async def start_giveaway(self, interaction: discord.Interaction, *, preset: str | None = None,
                             overrides: dict | None = None, starts_in: str | None = None):
        """Start (or schedule) a giveaway. Shared by /giveaway start, preset apply and the panel."""
        if not await self.require_mod(interaction):
            return
        guild = interaction.guild

        async def fail(msg):
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)

        preset_name = None
        if preset:
            p = self.db.preset(guild.id, preset)
            if p is None:
                return await fail(f"No preset called **{clip(preset, 40)}** here. See `/giveaway preset list`.")
            s = row_settings(p)
            s["title"] = s["title"] or p["name"]
            preset_name = p["name"]
        else:
            s = default_settings()
            if not (overrides or {}).get("duration_seconds"):
                return await fail("Give it a duration, e.g. `1 day` or `1 week` (or use a preset).")
        s.update(overrides or {})
        if not s.get("title"):
            return await fail("Give it a title.")
        if error := validate_settings(s, guild):
            return await fail(error)
        winner_role = guild.get_role(s["winner_role_id"]) if s["winner_role_id"] else None
        if winner_role and (problem := self.winner_role_problem(guild, winner_role)):
            return await fail(problem)

        channel = guild.get_channel(s["channel_id"]) if s["channel_id"] else interaction.channel
        if channel is None:
            return await fail("The preset's channel is gone. Pick another one.")
        if problem := self.channel_problem(channel):
            return await fail(problem)

        start_at = None
        if starts_in:
            delay = parse_duration(starts_in)
            if not delay or delay > MAX_START_DELAY:
                return await fail("`starts_in` must be a duration up to 30 days, e.g. `2 hours` or `1 day`.")
            start_at = now_ts() + delay

        await interaction.response.defer(ephemeral=True, thinking=True)
        gid, error = await self.launch(guild, channel, s, interaction.user.id, start_at=start_at,
                                       preset_name=preset_name)
        if error:
            await interaction.followup.send(f"❌ {error}", ephemeral=True)
            return
        if start_at:
            await interaction.followup.send(
                f"🕒 Giveaway **ID {gid}** scheduled in {channel.mention}: starts <t:{start_at}:R> and runs "
                f"{fmt_duration(s['duration_seconds'])}. Cancel it with `/giveaway cancel giveaway:{gid}`.",
                ephemeral=True)
        else:
            await interaction.followup.send(
                f"🎉 Giveaway **ID {gid}** started in {channel.mention}: {fmt_duration(s['duration_seconds'])}, "
                f"{s['winners']} winner(s). Members join with the **Enter** button.", ephemeral=True)

    # ===== /giveaway start =====

    @giveaway.command(name="start", description="Mods: start a giveaway (now or later)")
    @app_commands.describe(
        title="Giveaway title, e.g. 'HD 800 S giveaway' (optional with a preset)",
        duration="How long it runs, e.g. 1 week, 2 days, 1 hour 30 minutes, 1h30m",
        prize="What the winner gets",
        description="Extra text shown on the card",
        winners="How many winners (default 1)",
        emoji="Card emoji (default 🎉)",
        channel="Where to post it (default: this channel)",
        ping_role="Role to ping when it starts",
        winner_role="Role to give the winners",
        required_role="Members must have this role to enter",
        excluded_roles="Roles that can't enter, e.g. @Muted, @Past winner",
        bonus_roles="Extra entries per role, e.g. @Server Booster=1, @Patron=2",
        min_account_days="Account must be this many days old to enter",
        starts_in="Start later instead of now, e.g. 2 hours or 1 day",
        preset="Use a saved preset (other options override it)",
    )
    @app_commands.autocomplete(preset=preset_autocomplete)
    async def giveaway_start(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 256] | None = None,
        duration: str | None = None,
        prize: app_commands.Range[str, 1, MAX_PRIZE] | None = None,
        description: app_commands.Range[str, 1, MAX_DESC] | None = None,
        winners: app_commands.Range[int, 1, MAX_WINNERS] | None = None,
        emoji: str | None = None,
        channel: discord.TextChannel | None = None,
        ping_role: discord.Role | None = None,
        winner_role: discord.Role | None = None,
        required_role: discord.Role | None = None,
        excluded_roles: str | None = None,
        bonus_roles: str | None = None,
        min_account_days: app_commands.Range[int, 0, 3650] | None = None,
        starts_in: str | None = None,
        preset: str | None = None,
    ):
        overrides, error = self.parse_overrides(
            interaction.guild, title=title, duration=duration, prize=prize, description=description, winners=winners,
            emoji=emoji, channel=channel, ping_role=ping_role, winner_role=winner_role, required_role=required_role,
            excluded_roles=excluded_roles, bonus_roles=bonus_roles, min_account_days=min_account_days,
        )
        if error:
            await interaction.response.send_message(f"❌ {error}", ephemeral=True)
            return
        await self.start_giveaway(interaction, preset=preset, overrides=overrides, starts_in=starts_in)

    # ===== Entering =====

    def entry_problem(self, member: discord.Member, g: dict | None) -> str | None:
        if g is None:
            return "That giveaway is no longer available."
        if g["status"] == "scheduled":
            return f"🕒 That giveaway hasn't started yet. It opens <t:{g['start_at']}:R>."
        if g["status"] != "running" or g["ends_at"] <= now_ts():
            return "⛔ That giveaway has already ended."
        if problem := eligibility_problem(member, row_settings(g)):
            return f"🚫 {problem}"
        return None

    async def issue_captcha(self, user_id: int, giveaway_id: int) -> tuple[str | None, str | None]:
        """(question, error). Reuses a live captcha for the same giveaway so wrong tries add up."""
        async with self.captcha_lock:
            cap = self.db.captcha(user_id)
            if cap and cap["expires_at"] > now_ts():
                if cap["tries"] >= MAX_CAPTCHA_TRIES:
                    return None, f"⏳ Too many wrong answers. Try again <t:{cap['expires_at']}:R>."
                if cap["giveaway_id"] == giveaway_id:
                    return cap["question"], None
            question, answer = make_captcha()
            self.db.set_captcha(user_id, question, answer, MAX_CAPTCHA_TTL, giveaway_id)
            return question, None

    async def solve_captcha(self, member: discord.Member, answer: int, *, giveaway_id: int | None = None,
                            via_button: bool = False) -> tuple[str, bool]:
        """Check an answer and enter on success. (message, entered)."""
        retry = "Click **Enter** to try again." if via_button else "Run `/giveaway enter` to get a new one."
        cap = self.db.captcha(member.id)
        if cap is None or cap["expires_at"] < now_ts():
            self.db.clear_captcha(member.id)
            return f"⌛ That check expired. {retry}", False
        if cap["tries"] >= MAX_CAPTCHA_TRIES:
            return f"⏳ Too many wrong answers. Try again <t:{cap['expires_at']}:R>.", False
        if giveaway_id is not None and cap["giveaway_id"] != giveaway_id:
            return f"That check was for a different giveaway. {retry}", False
        if answer != cap["answer"]:
            tries = self.db.bump_captcha_tries(member.id)
            if tries >= MAX_CAPTCHA_TRIES:
                self.db.lock_captcha(member.id, CAPTCHA_LOCKOUT)
                return f"❌ Too many wrong answers. Try again in {fmt_duration(CAPTCHA_LOCKOUT)}.", False
            again = "Click **Enter** to answer again." if via_button else "Answer again with `/giveaway answer`."
            return (f"❌ Not quite — {MAX_CAPTCHA_TRIES - tries} attempt(s) left. "
                    f"The question is still **{cap['question']}**. {again}"), False

        self.db.clear_captcha(member.id)
        g = self.target_giveaway(member.guild.id, cap["giveaway_id"])
        if problem := self.entry_problem(member, g):
            return problem, False
        tickets = tickets_for(member, row_settings(g))
        if not self.db.enter(g["id"], member.id, tickets):
            return "✅ You're already in this giveaway. Good luck!", True
        self.request_refresh(g["id"])
        extra = f"\n🎟️ Your roles give you **{tickets}** entries." if tickets > 1 else ""
        return (f"🎉 You're in! **{self.db.entry_count(g['id'])}** entries so far.{extra}\n"
                f"Winners are drawn <t:{g['ends_at']}:R>."), True

    async def button_enter(self, interaction: discord.Interaction, giveaway_id: int):
        member = guild_member(interaction.user)
        if member is None:
            await interaction.response.send_message("This only works in a server.", ephemeral=True)
            return
        g = self.heal_channel(self.target_giveaway(interaction.guild_id, giveaway_id), interaction)
        if g and (e := self.db.entry(giveaway_id, member.id)):
            extra = f" with **{e['weight']}** entries" if (e["weight"] or 1) > 1 else ""
            await interaction.response.send_message(f"✅ You're already in{extra}. Good luck!", ephemeral=True,
                                                    view=leave_view(giveaway_id) if g["status"] == "running"
                                                    else discord.utils.MISSING)
            return
        if problem := self.entry_problem(member, g):
            await interaction.response.send_message(problem, ephemeral=True)
            return
        question, error = await self.issue_captcha(member.id, giveaway_id)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await interaction.response.send_modal(CaptchaModal(self, giveaway_id, question))

    def heal_channel(self, g: dict | None, interaction: discord.Interaction) -> dict | None:
        """Older giveaways could be saved without their channel. A click on the card tells us where it is."""
        if g and not g.get("channel_id") and interaction.message and interaction.message.id == g.get("message_id"):
            self.db.set_giveaway(g["id"], channel_id=interaction.channel_id)
            g["channel_id"] = interaction.channel_id
            log.info("Giveaway #%s: recovered its channel %s", g["id"], interaction.channel_id)
        return g

    async def button_leave(self, interaction: discord.Interaction, giveaway_id: int):
        g = self.target_giveaway(interaction.guild_id, giveaway_id)
        await self.leave_giveaway(interaction, g)

    async def leave_giveaway(self, interaction: discord.Interaction, g: dict | None):
        if g is None:
            await interaction.response.send_message("That giveaway is no longer available.", ephemeral=True)
            return
        if g["status"] != "running":
            await interaction.response.send_message("That giveaway already ended.", ephemeral=True)
            return
        if not self.db.leave(g["id"], interaction.user.id):
            await interaction.response.send_message("You weren't in that giveaway.", ephemeral=True)
            return
        await interaction.response.send_message("👋 You've left the giveaway.", ephemeral=True)
        self.request_refresh(g["id"])

    @giveaway.command(name="enter", description="Join a giveaway (or just click its Enter button)")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest here)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_enter(self, interaction: discord.Interaction,
                             giveaway: app_commands.Range[int, 1] | None = None):
        member = guild_member(interaction.user)
        if member is None:
            await interaction.response.send_message("This only works in a server.", ephemeral=True)
            return
        g, error = self.find_giveaway(interaction, giveaway)
        if g is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        if problem := self.entry_problem(member, g):
            await interaction.response.send_message(problem, ephemeral=True)
            return
        if self.db.entry(g["id"], member.id):
            await interaction.response.send_message("✅ You're already in this giveaway. Good luck!", ephemeral=True)
            return
        question, error = await self.issue_captcha(member.id, g["id"])
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await interaction.response.send_message(
            f"🧮 **Captcha:** {question}\nAnswer with `/giveaway answer <number>`. "
            f"It expires in {fmt_duration(MAX_CAPTCHA_TTL)}.", ephemeral=True)

    @giveaway.command(name="answer", description="Answer the captcha from /giveaway enter")
    @app_commands.describe(answer="The number you were asked for")
    async def giveaway_answer(self, interaction: discord.Interaction,
                              answer: app_commands.Range[int, -1000, 1000]):
        member = guild_member(interaction.user)
        if member is None:
            await interaction.response.send_message("This only works in a server.", ephemeral=True)
            return
        if self.db.captcha(member.id) is None:
            await interaction.response.send_message("🧮 No captcha yet. Run `/giveaway enter` first.", ephemeral=True)
            return
        msg, _ = await self.solve_captcha(member, answer)
        await interaction.response.send_message(msg, ephemeral=True)

    @giveaway.command(name="leave", description="Leave a giveaway you joined")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest here)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_leave(self, interaction: discord.Interaction,
                             giveaway: app_commands.Range[int, 1] | None = None):
        g, error = self.find_giveaway(interaction, giveaway)
        if g is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await self.leave_giveaway(interaction, g)

    # ----- giveaway lookup -----

    def find_giveaway(self, interaction: discord.Interaction, giveaway_id: int | None, *,
                      statuses: tuple[str, ...] = ("running",),
                      exact: bool = False) -> tuple[dict | None, str | None]:
        """By ID, else the giveaway in this channel (then in the server). (giveaway, error).

        exact=True (mod actions like draw/cancel): if more than one giveaway could be meant,
        refuse and list them instead of guessing the newest one.
        """
        guild = interaction.guild
        if giveaway_id is not None:
            g = self.target_giveaway(guild.id, giveaway_id)
            return (g, None) if g else (None, f"❌ No giveaway with ID {giveaway_id} in this server.")
        live = self.db.with_status(guild.id, *statuses)
        candidates = [g for g in live if g["channel_id"] == interaction.channel_id] or live
        if not candidates:
            return None, "❌ There's no giveaway running here. Pass a giveaway ID to pick an older one."
        if exact and len(candidates) > 1:
            listed = "\n".join(f"• `ID {g['id']}` {clip(g['title'], 60)} · {STATUS_LABEL.get(g['status'], g['status'])}"
                               for g in candidates[:10])
            return None, f"❓ More than one giveaway could be meant. Pick one with the `giveaway` option:\n{listed}"
        return candidates[0], None

    # ===== Mod controls =====

    @giveaway.command(name="draw", description="Mods: end a giveaway now and draw the winners")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest here)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_draw(self, interaction: discord.Interaction,
                            giveaway: app_commands.Range[int, 1] | None = None):
        if not await self.require_mod(interaction):
            return
        g, error = self.find_giveaway(interaction, giveaway, exact=True)
        if g is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        winners, error = await self.draw(g["id"])
        if error:
            await interaction.followup.send(f"❌ {error}", ephemeral=True)
            return
        await interaction.followup.send(
            f"🎉 Winner(s) drawn for giveaway **ID {g['id']}**: " + ", ".join(f"<@{uid}>" for uid in winners), ephemeral=True)

    @giveaway.command(name="reroll", description="Mods: redraw all winners, or replace one winner")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest ended one here)",
                           winner="Replace only this winner (e.g. they didn't claim the prize)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_reroll(self, interaction: discord.Interaction,
                              giveaway: app_commands.Range[int, 1] | None = None,
                              winner: discord.User | None = None):
        if not await self.require_mod(interaction):
            return
        g, error = self.find_giveaway(interaction, giveaway, statuses=("ended",), exact=True)
        if g is None:
            await interaction.response.send_message(
                "❌ No ended giveaway to reroll." if error and error.startswith("❌ There's no") else error,
                ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        winners, error = await self.draw(g["id"], reroll=True, replace=winner.id if winner else None)
        if error:
            await interaction.followup.send(f"❌ {error}", ephemeral=True)
            return
        what = f"replaced {winner.mention} with" if winner else "new winner(s):"
        await interaction.followup.send(
            f"🎲 Rerolled giveaway **ID {g['id']}**, {what} " + ", ".join(f"<@{uid}>" for uid in winners), ephemeral=True)

    @giveaway.command(name="cancel", description="Mods: cancel a running or scheduled giveaway")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest here)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_cancel(self, interaction: discord.Interaction,
                              giveaway: app_commands.Range[int, 1] | None = None):
        if not await self.require_mod(interaction):
            return
        g, error = self.find_giveaway(interaction, giveaway, statuses=("running", "scheduled"), exact=True)
        if g is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        if g["status"] not in ("running", "scheduled"):
            await interaction.response.send_message("That giveaway already ended.", ephemeral=True)
            return
        # Acknowledge first: if this interaction is already dead (e.g. another bot process
        # answered it), stop here instead of changing state nobody gets told about.
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Wait for a draw that may be running right now, so it can't post winners after this
        async with self.draw_lock:
            g = self.db.giveaway(g["id"])
            if g["status"] not in ("running", "scheduled"):
                await interaction.followup.send(f"Giveaway **ID {g['id']}** already ended.", ephemeral=True)
                return
            self.db.set_giveaway(g["id"], status="cancelled", ended_at=now_ts())
        await self.refresh_card(g["id"])
        await interaction.followup.send(f"⛔ Giveaway **ID {g['id']}** **{clip(g['title'], 80)}** cancelled.",
                                        ephemeral=True)

    @giveaway.command(name="list", description="Show this server's giveaways")
    @app_commands.describe(limit="How many to show (default 10)")
    async def giveaway_list(self, interaction: discord.Interaction,
                            limit: app_commands.Range[int, 1, 25] = 10):
        rows = self.db.recent(interaction.guild.id, limit)
        if not rows:
            await interaction.response.send_message("No giveaways in this server yet.", ephemeral=True)
            return
        lines = []
        for g in rows:
            status = STATUS_LABEL.get(g["status"], g["status"])
            when = (f"starts <t:{g['start_at']}:R>" if g["status"] == "scheduled"
                    else f"<t:{g.get('ended_at') or g['ends_at']}:R>")
            winners = load_json(g.get("winner_ids"), [])
            win = " · 🏆 " + ", ".join(f"<@{uid}>" for uid in winners) if winners else ""
            lines.append(f"`ID {g['id']}` {g['emoji'] or DEFAULT_EMOJI} **{clip(g['title'], 50)}** · {status} · "
                         f"{g['entries']} entries · {when}{win}")
        e = discord.Embed(title="🎉 Giveaways in this server", description=clip("\n".join(lines), 4096), color=GOLD)
        await interaction.response.send_message(embed=brand_footer(e), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @giveaway.command(name="entries", description="Show who's in a giveaway")
    @app_commands.describe(giveaway="Giveaway ID (optional, defaults to the newest here)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def giveaway_entries(self, interaction: discord.Interaction,
                               giveaway: app_commands.Range[int, 1] | None = None):
        g, error = self.find_giveaway(interaction, giveaway)
        if g is None:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await interaction.response.send_message(embed=entries_embed(g, self.db.entries(g["id"])), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    # ===== Drawing =====

    async def draw(self, giveaway_id: int, *, reroll: bool = False,
                   replace: int | None = None) -> tuple[list[int], str | None]:
        """Pick winners, announce them, grant any winner role. (newly picked IDs, error)."""
        async with self.draw_lock:
            g = self.db.giveaway(giveaway_id)
            if g is None:
                return [], "That giveaway doesn't exist."
            if g["status"] == "scheduled":
                return [], "That giveaway hasn't started yet."
            if g["status"] == "cancelled":
                return [], "That giveaway was cancelled."
            if not reroll and g["status"] != "running":
                return [], "That giveaway already ended. Use `/giveaway reroll` to draw again."
            if reroll and g["status"] != "ended":
                return [], "That giveaway is still running. Use `/giveaway draw` to end it."
            s = row_settings(g)
            previous = load_json(g.get("winner_ids"), [])
            if replace is not None and replace not in previous:
                return [], "That member isn't one of this giveaway's winners."
            if not reroll and await self.card_deleted(g):
                self.db.set_giveaway(giveaway_id, status="cancelled", ended_at=now_ts())
                log.info("Giveaway #%s: card was deleted, cancelled instead of drawing", giveaway_id)
                return [], "Its giveaway card was deleted, so it was cancelled instead of drawn."

            entries = self.db.entries(giveaway_id)
            if reroll:
                entries = [(uid, w) for uid, w in entries if uid not in previous]
            pool = await self.filter_eligible(g, s, entries) if entries else []
            # Checking members can take a while; make sure nothing changed meanwhile
            if self.db.giveaway(giveaway_id)["status"] != g["status"]:
                return [], "That giveaway changed while drawing (cancelled?). Nothing was drawn."
            if not pool:
                if not reroll:
                    self.db.set_giveaway(giveaway_id, status="ended", ended_at=now_ts(), winner_ids="[]")
                    await self.refresh_card(giveaway_id)
                    await self.announce(self.db.giveaway(giveaway_id), [])
                return [], ("Nobody entered, so there's no winner." if not entries
                            else "No entries left that still meet the rules.")

            if replace is not None:
                picked = weighted_pick(pool, 1)
                winners = [picked[0] if uid == replace else uid for uid in previous]
            else:
                picked = weighted_pick(pool, min(s["winners"], len(pool)))
                winners = picked
            fields = {"status": "ended", "winner_ids": json.dumps(winners)}
            if not reroll:
                fields["ended_at"] = now_ts()
            self.db.set_giveaway(giveaway_id, **fields)
            g = self.db.giveaway(giveaway_id)
            await self.announce(g, picked, rerolled=reroll)
            await self.grant_roles(g, picked)
            await self.refresh_card(giveaway_id)
            log.info("Giveaway #%s in guild %s: winners %s (reroll=%s)", giveaway_id, g["guild_id"], picked, reroll)
            return picked, None

    async def filter_eligible(self, g: dict, s: dict, entries: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Keep entries that still meet the rules; tickets are recounted from current roles.

        Without the members intent the cache is sparse, so members are fetched (in parallel
        batches). Members who left the server are dropped; anyone we can't check is kept.
        """
        guild = self.bot.get_guild(g["guild_id"])
        if guild is None:
            return entries  # guild unreachable; don't punish entrants for it

        members: dict[int, discord.Member | None] = {}
        missing = [uid for uid, _ in entries if guild.get_member(uid) is None][:FETCH_LIMIT]
        for i in range(0, len(missing), FETCH_BATCH):
            batch = missing[i:i + FETCH_BATCH]
            results = await asyncio.gather(*(guild.fetch_member(uid) for uid in batch), return_exceptions=True)
            for uid, result in zip(batch, results):
                if isinstance(result, discord.Member):
                    members[uid] = result
                elif isinstance(result, discord.NotFound):
                    members[uid] = None  # left the server

        out = []
        for uid, weight in entries:
            member = guild.get_member(uid) or members.get(uid, ...)
            if member is None:
                continue  # left the server
            if member is ...:
                out.append((uid, weight))  # couldn't check; keep the entry as it was
            elif eligibility_problem(member, s) is None:
                out.append((uid, tickets_for(member, s)))
        return out

    async def announce(self, g: dict, winners: list[int], *, rerolled: bool = False):
        """Post the winner(s) under the card, ping them, and DM their prize."""
        channel = await self.channel_by_id(g["channel_id"])
        if channel is None:
            log.warning("Giveaway #%s: channel %s is gone, can't announce", g["id"], g["channel_id"])
            return
        s = row_settings(g)
        all_winners = load_json(g.get("winner_ids"), [])
        if not winners:
            content = f"😶 **{clip(g['title'], 200)}** ended with no eligible entries, so there's no winner."
        else:
            lines = []
            for uid in winners:
                place = all_winners.index(uid) if uid in all_winners else 0
                prize = prize_for(s, place)
                label = f"{place_label(place)} " if s["winners"] > 1 else ""
                lines.append(f"{label}<@{uid}>" + (f" · {clip(prize, 100)}" if prize else ""))
            head = (f"🎲 **Reroll** for **{clip(g['title'], 200)}**!" if rerolled
                    else f"🎉 **{clip(g['title'], 200)}** is over. Congratulations!")
            content = head + "\n" + "\n".join(lines) + "\n-# Check your DMs for details."
        reference = (channel.get_partial_message(g["message_id"]).to_reference(fail_if_not_exists=False)
                     if g.get("message_id") else None)
        try:
            await channel.send(content=clip(content, 2000), reference=reference,
                               allowed_mentions=discord.AllowedMentions(users=[discord.Object(u) for u in winners],
                                                                        roles=False, everyone=False,
                                                                        replied_user=False))
        except discord.HTTPException:
            log.warning("Giveaway #%s: couldn't announce in channel %s", g["id"], g["channel_id"])

        guild = self.bot.get_guild(g["guild_id"])
        for uid in winners:
            place = all_winners.index(uid) if uid in all_winners else 0
            await self.dm_winner(guild, g, uid, prize_for(s, place))

    async def dm_winner(self, guild: discord.Guild | None, g: dict, user_id: int, prize: str | None):
        if guild is None:
            return
        try:
            user = guild.get_member(user_id) or await guild.fetch_member(user_id)
        except discord.HTTPException:
            return
        e = discord.Embed(title=f"🎉 You won: {clip(g['title'], 200)}", color=OK)
        e.description = f"Congratulations! You won **{clip(g['title'], 200)}** in **{guild.name}**."
        e.add_field(name="🎁 Prize", value=clip(prize or g.get("description") or "See the giveaway channel", 1024),
                    inline=False)
        if g.get("winner_role_id") and (role := guild.get_role(g["winner_role_id"])):
            e.add_field(name="🏅 Role", value=role.name)
        if g.get("message_id"):
            e.add_field(name="🔗 Giveaway",
                        value=f"https://discord.com/channels/{guild.id}/{g['channel_id']}/{g['message_id']}")
        e.set_footer(text=f"Giveaway ID {g['id']} · contact a mod to claim your prize")
        try:
            await user.send(embed=e)
        except discord.HTTPException:
            log.info("Giveaway #%s: couldn't DM winner %s", g["id"], user_id)

    async def grant_roles(self, g: dict, winners: list[int]):
        """Give the winner role, if the giveaway has one and the bot can assign it."""
        guild = self.bot.get_guild(g["guild_id"])
        role = guild.get_role(g["winner_role_id"]) if guild and g.get("winner_role_id") else None
        if role is None or not winners:
            return
        if problem := self.winner_role_problem(guild, role):
            log.warning("Giveaway #%s: can't grant %s: %s", g["id"], role.name, problem)
            return
        for uid in winners:
            try:
                member = guild.get_member(uid) or await guild.fetch_member(uid)
                await member.add_roles(role, reason=f"Giveaway #{g['id']} winner")
            except discord.HTTPException:
                log.warning("Giveaway #%s: couldn't give %s to %s", g["id"], role.name, uid)

    async def card_deleted(self, g: dict) -> bool:
        """True only if the card message is definitely gone (deleted, or its channel deleted)."""
        if not g.get("message_id") or not g.get("channel_id"):
            return False  # no card, or an old giveaway saved without its channel: can't tell
        channel = await self.channel_by_id(g["channel_id"])
        if channel is None:
            return True
        try:
            await channel.fetch_message(g["message_id"])
        except discord.NotFound:
            return True
        except discord.HTTPException:
            return False  # e.g. no Read Message History: can't tell, so assume it's there
        return False

    def cancel_deleted(self, g: dict | None):
        """A running giveaway's card was deleted: nobody can enter anymore, so cancel it."""
        if g and g["status"] == "running":
            self.db.set_giveaway(g["id"], status="cancelled", ended_at=now_ts())
            log.info("Giveaway #%s: card deleted, giveaway cancelled", g["id"])

    async def refresh_card(self, giveaway_id: int):
        """Update the giveaway message in place. The Enter button goes away once it's over."""
        g = self.db.giveaway(giveaway_id)
        if g is None or not g.get("message_id"):
            return
        channel = await self.channel_by_id(g["channel_id"])
        if channel is None:
            return
        view = card_view(giveaway_id) if g["status"] == "running" else None
        try:
            await channel.get_partial_message(g["message_id"]).edit(
                embed=giveaway_embed(g, self.db.entry_count(giveaway_id), self.bot.get_guild(g["guild_id"])), view=view)
        except discord.NotFound:
            self.cancel_deleted(g)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        self.cancel_deleted(self.db.by_message(payload.message_id))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        for message_id in payload.message_ids:
            self.cancel_deleted(self.db.by_message(message_id))

    # ===== Ticker =====

    @tasks.loop(minutes=1)
    async def ticker(self):
        for job in (self.start_scheduled, self.run_recurring, self.finish_due):
            try:
                await job()
            except Exception:
                log.exception("Giveaway ticker: %s failed", job.__name__)
        try:
            self.db.prune_captchas()
        except sqlite3.Error:
            log.exception("Giveaway ticker: pruning captchas failed")

    @ticker.before_loop
    async def before_ticker(self):
        await self.bot.wait_until_ready()

    async def start_scheduled(self):
        """Post the card for every scheduled giveaway whose start time has come."""
        for g in self.db.due_scheduled(now_ts()):
            if error := await self.post_card(g["id"]):
                log.warning("Giveaway #%s: scheduled start failed: %s", g["id"], error)

    async def run_recurring(self):
        """Start a giveaway from every recurring preset that's due, then book the next one."""
        now = now_ts()
        for p in self.db.due_presets(now):
            every = p["repeat_every"]
            next_run = p["next_run"]
            while next_run <= now:
                next_run += every
            self.db.update_preset(p["guild_id"], p["name"], next_run=next_run)
            guild = self.bot.get_guild(p["guild_id"])
            if guild is None:
                continue
            s = row_settings(p)
            s["title"] = s["title"] or p["name"]
            channel = await self.channel_by_id(s["channel_id"])
            problem = (validate_settings(s, guild) or ("its channel is gone" if channel is None
                       else self.channel_problem(channel)))
            if problem:
                log.warning("Recurring preset %r in guild %s skipped: %s", p["name"], guild.id, problem)
                continue
            gid, error = await self.launch(guild, channel, s, p.get("created_by") or self.bot.user.id,
                                           preset_name=p["name"])
            if error:
                log.warning("Recurring preset %r in guild %s failed: %s", p["name"], guild.id, error)
            else:
                log.info("Recurring preset %r started giveaway #%s", p["name"], gid)

    async def finish_due(self):
        """Draw every giveaway whose time is up."""
        for g in self.db.due(now_ts()):
            try:
                await self.draw(g["id"])
            except Exception:
                log.exception("Giveaway #%s: draw failed", g["id"])

    # ===== /giveaway preset =====

    async def get_preset(self, interaction: discord.Interaction, name: str) -> dict | None:
        """Mods only + the preset must exist. Replies and returns None otherwise."""
        if not await self.require_mod(interaction):
            return None
        p = self.db.preset(interaction.guild.id, name)
        if p is None:
            await interaction.response.send_message(
                f"❌ No preset called **{clip(name, 40)}** here. See `/giveaway preset list`.", ephemeral=True)
        return p

    async def name_problem(self, guild_id: int, name: str) -> str | None:
        if not name or len(name) > MAX_PRESET_NAME:
            return f"Preset names are 1–{MAX_PRESET_NAME} characters."
        if self.db.preset(guild_id, name):
            return f"There's already a preset called **{name}**."
        if self.db.preset_count(guild_id) >= MAX_PRESETS:
            return f"This server already has {MAX_PRESETS} presets. Delete one first."
        return None

    @preset_group.command(name="create", description="Make a new preset and open its editor")
    @app_commands.describe(name="Preset name, e.g. 'weekly'", title="Giveaway title (default: the preset name)",
                           duration="Default duration, e.g. 2 days or 1 week", winners="Default number of winners",
                           prize="What the winner gets")
    async def preset_create(self, interaction: discord.Interaction,
                            name: app_commands.Range[str, 1, MAX_PRESET_NAME],
                            title: app_commands.Range[str, 1, 256] | None = None,
                            duration: str | None = None,
                            winners: app_commands.Range[int, 1, MAX_WINNERS] | None = None,
                            prize: app_commands.Range[str, 1, MAX_PRIZE] | None = None):
        if not await self.require_mod(interaction):
            return
        name = name.strip()
        guild = interaction.guild
        if problem := await self.name_problem(guild.id, name):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
        overrides, error = self.parse_overrides(guild, title=title, duration=duration, winners=winners, prize=prize)
        s = default_settings()
        s.update(overrides)
        s["title"] = s["title"] or name
        if error or (error := validate_settings(s, guild)):
            await interaction.response.send_message(f"❌ {error}", ephemeral=True)
            return
        self.db.create_preset(guild.id, name, settings_columns(s), interaction.user.id)
        embed, view = self.preset_panel(guild, name, interaction.user.id)
        await interaction.response.send_message(
            f"🎛️ Preset **{name}** created. Fill in the rest below; every change saves right away.",
            embed=embed, view=view, ephemeral=True)

    @preset_group.command(name="edit", description="Open a preset's editor")
    @app_commands.describe(name="Preset name")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_edit(self, interaction: discord.Interaction, name: str):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        embed, view = self.preset_panel(interaction.guild, p["name"], interaction.user.id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @preset_group.command(name="save", description="Save an existing giveaway's settings as a preset")
    @app_commands.describe(name="Preset name", giveaway="Giveaway ID (default: the newest here)",
                           overwrite="Replace a preset with the same name")
    @app_commands.autocomplete(name=preset_autocomplete, giveaway=giveaway_autocomplete)
    async def preset_save(self, interaction: discord.Interaction,
                          name: app_commands.Range[str, 1, MAX_PRESET_NAME],
                          giveaway: app_commands.Range[int, 1] | None = None, overwrite: bool = False):
        if not await self.require_mod(interaction):
            return
        guild = interaction.guild
        name = name.strip()
        if giveaway is not None:
            g = self.target_giveaway(guild.id, giveaway)
        else:
            recent = [r for r in self.db.recent(guild.id, 25) if r["channel_id"] == interaction.channel_id]
            g = recent[0] if recent else None
        if g is None:
            await interaction.response.send_message("❌ Couldn't find that giveaway. Pass its ID.", ephemeral=True)
            return
        columns = settings_columns(row_settings(g))
        existing = self.db.preset(guild.id, name)
        if existing:
            if not overwrite:
                await interaction.response.send_message(
                    f"❌ Preset **{existing['name']}** already exists. Add `overwrite:True` to replace it.",
                    ephemeral=True)
                return
            self.db.update_preset(guild.id, existing["name"], **columns)
            name = existing["name"]
        elif problem := await self.name_problem(guild.id, name):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
        else:
            self.db.create_preset(guild.id, name, columns, interaction.user.id)
        embed, view = self.preset_panel(guild, name, interaction.user.id)
        await interaction.response.send_message(f"🎛️ Saved giveaway **ID {g['id']}** as preset **{name}**.",
                                                embed=embed, view=view, ephemeral=True)

    @preset_group.command(name="list", description="List this server's presets")
    async def preset_list(self, interaction: discord.Interaction):
        if not await self.require_mod(interaction):
            return
        await interaction.response.send_message(embed=presets_embed(self.db.presets(interaction.guild.id)),
                                                ephemeral=True)

    @preset_group.command(name="view", description="Show one preset")
    @app_commands.describe(name="Preset name")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_view(self, interaction: discord.Interaction, name: str):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        await interaction.response.send_message(embed=preset_embed(p, interaction.guild), ephemeral=True)

    @preset_group.command(name="rename", description="Rename a preset")
    @app_commands.describe(name="Current name", new_name="New name")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_rename(self, interaction: discord.Interaction, name: str,
                            new_name: app_commands.Range[str, 1, MAX_PRESET_NAME]):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        new_name = new_name.strip()
        clash = self.db.preset(interaction.guild.id, new_name)
        if clash and clash["name"] != p["name"]:
            await interaction.response.send_message(f"❌ There's already a preset called **{clash['name']}**.",
                                                    ephemeral=True)
            return
        self.db.rename_preset(interaction.guild.id, p["name"], new_name)
        await interaction.response.send_message(f"✏️ Renamed **{p['name']}** to **{new_name}**.", ephemeral=True)

    @preset_group.command(name="duplicate", description="Copy a preset under a new name")
    @app_commands.describe(name="Preset to copy", new_name="Name for the copy")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_duplicate(self, interaction: discord.Interaction, name: str,
                               new_name: app_commands.Range[str, 1, MAX_PRESET_NAME]):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        new_name = new_name.strip()
        if problem := await self.name_problem(interaction.guild.id, new_name):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
        self.db.create_preset(interaction.guild.id, new_name, settings_columns(row_settings(p)), interaction.user.id)
        embed, view = self.preset_panel(interaction.guild, new_name, interaction.user.id)
        await interaction.response.send_message(f"📄 Copied **{p['name']}** to **{new_name}**.", embed=embed,
                                                view=view, ephemeral=True)

    @preset_group.command(name="delete", description="Delete a preset (and its schedule)")
    @app_commands.describe(name="Preset name")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_delete(self, interaction: discord.Interaction, name: str):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        self.db.delete_preset(interaction.guild.id, p["name"])
        await interaction.response.send_message(f"🗑️ Deleted preset **{p['name']}**.", ephemeral=True)

    @preset_group.command(name="apply", description="Start a giveaway from a preset")
    @app_commands.describe(
        name="Preset name",
        title="Override the preset's title",
        duration="Override the preset's duration",
        prize="Override the preset's prize",
        winners="Override the preset's winner count",
        channel="Override the preset's channel",
        starts_in="Start later instead of now, e.g. 2 hours or 1 day",
    )
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_apply(
        self,
        interaction: discord.Interaction,
        name: str,
        title: app_commands.Range[str, 1, 256] | None = None,
        duration: str | None = None,
        prize: app_commands.Range[str, 1, MAX_PRIZE] | None = None,
        winners: app_commands.Range[int, 1, MAX_WINNERS] | None = None,
        channel: discord.TextChannel | None = None,
        starts_in: str | None = None,
    ):
        overrides, error = self.parse_overrides(interaction.guild, title=title, duration=duration, prize=prize,
                                                winners=winners, channel=channel)
        if error:
            await interaction.response.send_message(f"❌ {error}", ephemeral=True)
            return
        await self.start_giveaway(interaction, preset=name, overrides=overrides, starts_in=starts_in)

    @preset_group.command(name="schedule", description="Repeat a preset automatically, e.g. every 7 days")
    @app_commands.describe(name="Preset name", every="How often, e.g. 1 week or 1 day (at least 1 hour)",
                           first_in="When the first one starts, e.g. 2 hours (default: within a minute)",
                           channel="Where to post (default: the preset's channel)")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_schedule(self, interaction: discord.Interaction, name: str, every: str,
                              first_in: str | None = None, channel: discord.TextChannel | None = None):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        guild = interaction.guild
        s = row_settings(p)
        seconds = parse_duration(every)
        if not seconds or not MIN_REPEAT <= seconds <= MAX_DURATION:
            await interaction.response.send_message("❌ `every` must be between 1 hour and 90 days, e.g. `1 week`.", ephemeral=True)
            return
        if seconds < s["duration_seconds"]:
            await interaction.response.send_message(
                f"❌ Each giveaway runs {fmt_duration(s['duration_seconds'])}, so it can't repeat every "
                f"{fmt_duration(seconds)}. Use a longer interval or a shorter duration.", ephemeral=True)
            return
        delay = parse_duration(first_in) if first_in else 0
        if first_in and (not delay or delay > MAX_START_DELAY):
            await interaction.response.send_message("❌ `first_in` must be a duration up to 30 days.", ephemeral=True)
            return
        target = channel or (guild.get_channel(s["channel_id"]) if s["channel_id"] else None)
        if target is None:
            await interaction.response.send_message("❌ Pick a `channel` (or set one on the preset).", ephemeral=True)
            return
        if problem := self.channel_problem(target) or validate_settings(s, guild):
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
        if s["winner_role_id"] and (role := guild.get_role(s["winner_role_id"])):
            if problem := self.winner_role_problem(guild, role):
                await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
                return
        next_run = now_ts() + delay
        self.db.update_preset(guild.id, p["name"], repeat_every=seconds, next_run=next_run, channel_id=target.id,
                              created_by=interaction.user.id)
        await interaction.response.send_message(
            f"🔁 **{p['name']}** now runs every **{fmt_duration(seconds)}** in {target.mention}. "
            f"First one <t:{next_run}:R>.\nStop it with `/giveaway preset unschedule name:{p['name']}`.",
            ephemeral=True)

    @preset_group.command(name="unschedule", description="Stop a preset from repeating")
    @app_commands.describe(name="Preset name")
    @app_commands.autocomplete(name=preset_autocomplete)
    async def preset_unschedule(self, interaction: discord.Interaction, name: str):
        if (p := await self.get_preset(interaction, name)) is None:
            return
        if not p.get("repeat_every"):
            await interaction.response.send_message(f"**{p['name']}** isn't scheduled.", ephemeral=True)
            return
        self.db.update_preset(interaction.guild.id, p["name"], repeat_every=None, next_run=None)
        await interaction.response.send_message(f"⏹️ **{p['name']}** won't repeat anymore. Running giveaways "
                                                "keep going.", ephemeral=True)

    # ===== Health check =====

    @giveaway.command(name="check", description="Show giveaway settings and check my permissions")
    async def giveaway_check(self, interaction: discord.Interaction):
        guild = interaction.guild
        me = guild.me
        problems = 0
        lines = []

        running = self.db.running(guild.id)
        scheduled = self.db.with_status(guild.id, "scheduled")
        presets = self.db.presets(guild.id)
        recurring = [p for p in presets if p.get("repeat_every")]
        lines.append(f"🎉 Running: **{len(running)}** · 🕒 Scheduled: **{len(scheduled)}**")
        lines.append(f"🎛️ Presets: **{len(presets)}/{MAX_PRESETS}** · 🔁 Repeating: **{len(recurring)}**")
        for g in running[:5]:
            lines.append(f"- `ID {g['id']}` {clip(g['title'], 40)} · {g['entries']} entries · <t:{g['ends_at']}:R>")
        for p in recurring[:5]:
            lines.append(f"- 🔁 **{p['name']}** every {fmt_duration(p['repeat_every'])} · next <t:{p['next_run']}:R>")

        # Winner roles: running giveaways and presets
        roles = {g["winner_role_id"] for g in running + scheduled + presets if g.get("winner_role_id")}
        lines.append(f"{check(me.guild_permissions.manage_roles)} **Manage Roles** (only needed for winner roles)")
        if roles and not me.guild_permissions.manage_roles:
            problems += 1
        for rid in roles:
            role = guild.get_role(rid)
            if role is None:
                lines.append(f"⚠️ A winner role (`{rid}`) no longer exists")
                problems += 1
            elif me.top_role <= role:
                lines.append(f"⚠️ My role is below **{role.name}**, so I can't give it to winners")
                problems += 1

        # Channels giveaways live in (or will)
        channel_ids = {g["channel_id"] for g in running + scheduled} | {p["channel_id"] for p in recurring}
        for cid in channel_ids:
            channel = guild.get_channel(cid)
            if channel is None:
                lines.append(f"⚠️ A giveaway channel (`{cid}`) is gone")
                problems += 1
            elif problem := self.channel_problem(channel):
                lines.append(f"⚠️ {problem}")
                problems += 1

        e = discord.Embed(
            title="🎉 Giveaway setup",
            description=("All good! ✅" if problems == 0 else f"**{problems}** thing(s) to fix below."),
            color=OK if problems == 0 else WARN,
        )
        e.add_field(name="📋 Status", value=clip("\n".join(lines), 1024), inline=False)
        e.add_field(name="ℹ️ How it works", value=(
            "• Members click **🎉 Enter** on the card and answer a quick math question.\n"
            "• Winners are drawn automatically when the timer runs out (bonus roles get extra entries).\n"
            "• Mods: `/giveaway draw` to end early, `/giveaway reroll` to redraw (or replace one winner).\n"
            "• Mods: `/giveaway preset create` saves a reusable setup; `preset schedule` repeats it."
        ), inline=False)
        await interaction.response.send_message(embed=brand_footer(e), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(Giveaways(bot))
