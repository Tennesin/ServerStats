"""Снимок «живых» данных сервера (администрация, роли, присутствие, каналы) в базу."""
import asyncio
import json
import time
from collections import defaultdict

import discord

from config import ADMIN_ROLES, CHANNEL_THREAD_CHECK_MAX, CHANNEL_THREAD_RECHECK_HOURS, log
from db import get_db, set_meta
from rules import looks_like_id, norm_name

_UPSERT_PRESENCE = (
    "INSERT INTO presence (guild_id, uid, present, joined_ts, first_seen_ts, last_seen_ts, left_ts) "
    "VALUES (?, ?, 1, ?, ?, ?, NULL) "
    "ON CONFLICT(guild_id, uid) DO UPDATE SET present=1, "
    "joined_ts=COALESCE(excluded.joined_ts, presence.joined_ts), "
    "last_seen_ts=excluded.last_seen_ts, left_ts=NULL"
)

def _admin_role_ids(guild: discord.Guild) -> set:
    """ID ролей сервера, которые входят в ADMIN_ROLES (по ID или по названию без учёта регистра)."""
    wanted_ids, wanted_names = set(), set()
    for item in ADMIN_ROLES.get(guild.id, ()):
        if isinstance(item, int) or looks_like_id(str(item)):
            wanted_ids.add(int(item))
        elif norm_name(item):
            wanted_names.add(norm_name(item))
    return {r.id for r in guild.roles
            if not r.is_default() and (r.id in wanted_ids or norm_name(r.name) in wanted_names)}

async def _save(guild: discord.Guild):
    db = get_db()
    gid = guild.id

    if not guild.chunked:
        try:
            await guild.chunk()
        except Exception as e:
            log.warning("[%s] Не удалось полностью загрузить участников для снимка: %s", guild.name, e)
    members = list(guild.members)
    owner_id = guild.owner_id
    if owner_id and not any(m.id == owner_id for m in members):
        try:
            members.append(await guild.fetch_member(owner_id))    # владельца может не быть в кэше
        except discord.HTTPException:
            pass

    # Если участники загрузились не все, ничего не удаляем и никого не помечаем «ушедшим»
    partial = bool(guild.member_count) and len(members) < guild.member_count
    now = int(time.time())
    admin_ids = _admin_role_ids(guild)

    staff, presence, member_rows = [], [], []
    counts: dict = defaultdict(int)
    for m in members:
        roles = sorted((r for r in m.roles if not r.is_default()), key=lambda r: -r.position)
        for r in roles:
            counts[r.id] += 1
        member_rows.append((gid, m.id, m.display_name, m.name, int(m.bot),
                            roles[0].position if roles else -1,
                            json.dumps([r.name for r in roles], ensure_ascii=False)))
        if m.bot:
            continue
        joined = int(m.joined_at.timestamp()) if m.joined_at else None
        presence.append((gid, m.id, joined, now, now))

        admin_names = [r.name for r in roles if r.id in admin_ids]
        if m.id == owner_id:
            kind = "owner"
        elif admin_names:
            kind = "admin"
        else:
            continue
        staff.append((gid, m.id, m.display_name, m.name, kind,
                      json.dumps(admin_names, ensure_ascii=False)))
    if owner_id and not any(row[1] == owner_id for row in staff):
        staff.append((gid, owner_id, "", "", "owner", "[]"))   # владелец известен только по ID

    role_rows = []
    for r in guild.roles:
        perms = ",".join(name for name, value in r.permissions if value)
        role_rows.append((gid, r.id, r.name, r.color.value, r.position, int(r.hoist),
                          int(r.mentionable), int(r.managed), perms, counts.get(r.id, 0),
                          int(r.is_default())))

    with db:                                                    # одна транзакция: снимок целиком или никак
        # Присутствие: временная метка present=2 отделяет «увидели сейчас» от «не увидели»
        db.execute("UPDATE presence SET present=2 WHERE guild_id=? AND present=1", (gid,))
        db.executemany(_UPSERT_PRESENCE, presence)
        if partial:
            db.execute("UPDATE presence SET present=1 WHERE guild_id=? AND present=2", (gid,))
        else:
            db.execute("UPDATE presence SET present=0, left_ts=? WHERE guild_id=? AND present=2",
                       (now, gid))

        if not partial:
            db.execute("DELETE FROM staff_snapshot WHERE guild_id=?", (gid,))
            db.execute("DELETE FROM member_roles WHERE guild_id=?", (gid,))
        db.executemany("INSERT OR REPLACE INTO staff_snapshot VALUES (?,?,?,?,?,?)", staff)
        db.executemany("INSERT OR REPLACE INTO member_roles VALUES (?,?,?,?,?,?,?)", member_rows)

        db.execute("DELETE FROM role_snapshot WHERE guild_id=?", (gid,))
        db.executemany("INSERT INTO role_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?)", role_rows)

    set_meta(db, f"snapshot_ts:{gid}", now)
    set_meta(db, f"guild_name:{gid}", guild.name)
    set_meta(db, f"snapshot_partial:{gid}", "1" if partial else "0")
    log.info("[%s] снимок сохранён: участников %d, ролей %d, администрации %d%s",
             guild.name, len(presence), len(role_rows), len(staff),
             " (список участников неполный)" if partial else "")

# ---------- Каналы ----------

CHANNEL_COLS = (
    "guild_id", "channel_id", "parent_id", "kind", "name", "category_id", "category_name", "position",
    "topic", "nsfw", "slowmode", "bitrate", "user_limit", "created_ts", "synced", "archived", "locked",
    "auto_archive", "owner_id", "overwrites", "present", "gone_ts", "seen_ts",
)
_CH_INSERT = ("INSERT OR REPLACE INTO channel_snapshot (" + ", ".join(CHANNEL_COLS) + ") VALUES ("
              + ", ".join("?" * len(CHANNEL_COLS)) + ")")

def _kind(ch) -> str:
    if isinstance(ch, discord.Thread):
        if ch.type == discord.ChannelType.private_thread:
            return "thread_private"
        if ch.type == discord.ChannelType.news_thread:
            return "thread_news"
        return "thread_public"
    if isinstance(ch, discord.CategoryChannel):
        return "category"
    if isinstance(ch, discord.StageChannel):
        return "stage"
    if isinstance(ch, discord.VoiceChannel):
        return "voice"
    if isinstance(ch, discord.ForumChannel):
        is_media = getattr(ch, "is_media", None)
        return "media" if (is_media and is_media()) else "forum"
    if isinstance(ch, discord.TextChannel):
        return "news" if ch.is_news() else "text"
    return "other"

def _overwrites(ch) -> list:
    """Явные права ролей и участников в канале: [{id, kind, name, allow, deny}]."""
    out = []
    for target, ow in (getattr(ch, "overwrites", None) or {}).items():
        allow, deny = ow.pair()
        is_role = isinstance(target, discord.Role)
        if is_role:
            name = "@everyone" if target.is_default() else target.name
        else:
            name = (getattr(target, "display_name", None) or getattr(target, "name", None)
                    or str(target.id))
        out.append({"id": target.id, "kind": "role" if is_role else "member", "name": str(name),
                    "allow": [n for n, v in allow if v], "deny": [n for n, v in deny if v]})
    out.sort(key=lambda o: (o["kind"] != "role", o["name"].casefold()))
    return out

def channel_fields(guild_id: int, ch, now: int) -> dict:
    """Все сведения об одном канале / ветке в виде словаря (ключи = CHANNEL_COLS)."""
    th = isinstance(ch, discord.Thread)
    cat = None if th else ch.category
    synced = None
    if cat is not None:
        try:
            synced = int(bool(ch.permissions_synced))
        except Exception:
            synced = None
    return {
        "guild_id": guild_id, "channel_id": ch.id,
        "parent_id": ch.parent_id if th else None,
        "kind": _kind(ch), "name": ch.name,
        "category_id": cat.id if cat else None, "category_name": cat.name if cat else None,
        "position": 0 if th else int(getattr(ch, "position", 0) or 0),
        "topic": getattr(ch, "topic", None) or "",
        "nsfw": int(bool(getattr(ch, "nsfw", False))),
        "slowmode": int(getattr(ch, "slowmode_delay", 0) or 0),
        "bitrate": int(getattr(ch, "bitrate", 0) or 0),
        "user_limit": int(getattr(ch, "user_limit", 0) or 0),
        "created_ts": int(ch.created_at.timestamp()),
        "synced": synced,
        "archived": int(bool(getattr(ch, "archived", False))) if th else 0,
        "locked": int(bool(getattr(ch, "locked", False))) if th else 0,
        "auto_archive": int(getattr(ch, "auto_archive_duration", 0) or 0) if th else 0,
        "owner_id": getattr(ch, "owner_id", None) if th else None,
        "overwrites": "[]" if th else json.dumps(_overwrites(ch), ensure_ascii=False),
        "present": 1, "gone_ts": None, "seen_ts": now,
    }

def _tuple(fields: dict) -> tuple:
    return tuple(fields.get(c) for c in CHANNEL_COLS)

async def _save_channels(guild: discord.Guild):
    db = get_db()
    gid = guild.id
    now = int(time.time())

    live = {c.id: c for c in guild.channels}
    if not live:                                               # кэш каналов пуст: судить об удалении нельзя
        log.warning("[%s] Список каналов пуст: снимок каналов пропущен", guild.name)
        return
    for t in guild.threads:
        live[t.id] = t
    rows = [_tuple(channel_fields(gid, c, now)) for c in live.values()]

    # Что бот знает о каналах: прежний снимок + таблица channels (в ней остаются и удалённые)
    srows = db.execute("SELECT channel_id, parent_id, present, seen_ts, name FROM channel_snapshot "
                       "WHERE guild_id=?", (gid,)).fetchall()
    snap = {r[0]: r for r in srows}
    cand = {r[0]: (r[1], r[4]) for r in srows}                 # id -> (родитель, название)
    for cid, pid, name in db.execute("SELECT channel_id, parent_id, name FROM channels WHERE guild_id=?",
                                     (gid,)):
        cand.setdefault(cid, (pid, name))

    fresh = now - CHANNEL_THREAD_RECHECK_HOURS * 3600
    gone, to_check = {}, []                                    # gone: id -> (родитель, название)
    for cid, (pid, name) in cand.items():
        if cid in live or (cid in snap and snap[cid][2] == 0):  # есть в Discord или уже помечен удалённым
            continue
        if pid is None or pid not in live:                     # обычный канал пропал либо удалён родитель ветки
            gone[cid] = (pid, name)
            continue
        s = snap.get(cid)
        if s and s[3] and s[3] >= fresh:                       # недавно проверяли
            continue
        to_check.append(cid)

    # Ветки вне кэша (архивные): спрашиваем у Discord, есть ли они ещё
    sem = asyncio.Semaphore(4)

    async def check(cid):
        async with sem:
            try:
                return cid, await guild.fetch_channel(cid)
            except discord.NotFound:
                return cid, None
            except discord.HTTPException:                      # нет доступа или сбой: состояние не меняем
                return cid, False

    for cid, res in await asyncio.gather(*(check(c) for c in to_check[:CHANNEL_THREAD_CHECK_MAX])):
        if res is None:
            gone[cid] = cand[cid]
        elif res is not False:
            rows.append(_tuple(channel_fields(gid, res, now)))

    with db:                                                   # одна транзакция
        db.executemany(_CH_INSERT, rows)
        for cid, (pid, name) in gone.items():
            cur = db.execute("UPDATE channel_snapshot SET present=0, gone_ts=COALESCE(gone_ts, ?), seen_ts=? "
                             "WHERE guild_id=? AND channel_id=?", (now, now, gid, cid))
            if cur.rowcount == 0:                              # снимка этого канала ещё не было
                blank = {c: None for c in CHANNEL_COLS}
                blank.update(
                    guild_id=gid, channel_id=cid, parent_id=pid, kind="thread" if pid else "unknown",
                    name=name or str(cid), nsfw=0, slowmode=0, overwrites="[]", present=0,
                    created_ts=((cid >> 22) + 1420070400000) // 1000, gone_ts=now, seen_ts=now)
                db.execute(_CH_INSERT, _tuple(blank))

    set_meta(db, f"channels_snapshot_ts:{gid}", now)
    log.info("[%s] снимок каналов сохранён: живых %d, удалённых отмечено %d", guild.name, len(rows), len(gone))

# ---------- Каталог: все эмодзи и стикеры сервера ----------

def _mark_gone(db, gid: int, table: str, id_col: str, live_ids: set, now: int):
    """Записи, которых больше нет в Discord, помечаются удалёнными (строка остаётся)."""
    old = [r[0] for r in db.execute(f"SELECT {id_col} FROM {table} WHERE guild_id=? AND present=1", (gid,))]
    db.executemany(
        f"UPDATE {table} SET present=0, gone_ts=COALESCE(gone_ts, ?), seen_ts=? "
        f"WHERE guild_id=? AND {id_col}=?",
        [(now, now, gid, x) for x in old if x not in live_ids])

async def _save_expressions(guild: discord.Guild):
    """Снимок всех эмодзи и стикеров сервера (в том числе тех, которыми никто не пользовался)."""
    db = get_db()
    gid = guild.id
    now = int(time.time())

    # None - узнать не удалось (тогда ничего не помечаем удалённым)
    try:
        emojis = list(await guild.fetch_emojis())
    except discord.HTTPException:
        emojis = list(guild.emojis) or None
    try:
        stickers = list(await guild.fetch_stickers())
    except discord.HTTPException:
        stickers = list(guild.stickers) or None

    def author(obj):
        return getattr(getattr(obj, "user", None), "id", None)

    e_rows = None
    if emojis is not None:
        e_rows = [(gid, e.id, e.name, int(e.animated), int(e.managed), int(e.available),
                   int(e.created_at.timestamp()), author(e), 1, None, now) for e in emojis]
    s_rows = None
    if stickers is not None:
        s_rows = [(gid, s.id, s.name, s.description or "", str(s.emoji or ""),
                   str(getattr(s.format, "name", s.format)), int(s.available),
                   int(s.created_at.timestamp()), author(s), 1, None, now) for s in stickers]

    with db:                                                   # одна транзакция
        if e_rows is not None:
            db.executemany(
                "INSERT OR REPLACE INTO emoji_snapshot (guild_id, emoji_id, name, animated, managed, "
                "available, created_ts, author_id, present, gone_ts, seen_ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", e_rows)
            _mark_gone(db, gid, "emoji_snapshot", "emoji_id", {r[1] for r in e_rows}, now)
        if s_rows is not None:
            db.executemany(
                "INSERT OR REPLACE INTO sticker_snapshot (guild_id, sticker_id, name, description, related, "
                "format, available, created_ts, author_id, present, gone_ts, seen_ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", s_rows)
            _mark_gone(db, gid, "sticker_snapshot", "sticker_id", {r[1] for r in s_rows}, now)

    if e_rows is not None or s_rows is not None:
        set_meta(db, f"expressions_snapshot_ts:{gid}", now)
    log.info("[%s] снимок эмодзи и стикеров сохранён: эмодзи %s, стикеров %s", guild.name,
             "?" if e_rows is None else len(e_rows), "?" if s_rows is None else len(s_rows))

async def save_snapshots(guild: discord.Guild, state) -> None:
    """Вызывается после синхронизации."""
    try:
        await _save(guild)
    except Exception:
        log.exception("[%s] Не удалось сохранить снимок администрации, ролей и присутствия", guild.name)
        state.notes.append("Снимок администрации, ролей и присутствия не сохранён "
                           "(подробности в консоли бота).")
    try:
        await _save_channels(guild)
    except Exception:
        log.exception("[%s] Не удалось сохранить снимок каналов", guild.name)
        state.notes.append("Снимок каналов не сохранён (подробности в консоли бота).")
    try:
        await _save_expressions(guild)
    except Exception:
        log.exception("[%s] Не удалось сохранить снимок эмодзи и стикеров", guild.name)
        state.notes.append("Снимок эмодзи и стикеров не сохранён (подробности в консоли бота).")