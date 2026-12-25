"""SQLite-хранилище: схема и подключение."""
import os
import sqlite3
import threading

from config import DB_PATH, TZ_NAME, log

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS channels (
    channel_id     INTEGER PRIMARY KEY,
    guild_id       INTEGER NOT NULL,
    parent_id      INTEGER,
    name           TEXT NOT NULL,
    label          TEXT NOT NULL,
    last_synced_id INTEGER NOT NULL DEFAULT 0   -- водяной знак: последнее обработанное сообщение
);

CREATE TABLE IF NOT EXISTS users (
    guild_id     INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    display_name TEXT,
    username     TEXT,
    avatar_url   TEXT,
    is_bot       INTEGER NOT NULL DEFAULT 0,
    last_seen_ts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, uid)
);

CREATE TABLE IF NOT EXISTS messages (
    message_id  INTEGER PRIMARY KEY,
    guild_id    INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    author_id   INTEGER NOT NULL,
    ts          INTEGER NOT NULL,       -- UTC, секунды
    day         TEXT NOT NULL,          -- локальная дата YYYY-MM-DD (по TIMEZONE)
    hour        INTEGER NOT NULL,
    weekday     INTEGER NOT NULL,
    is_reply    INTEGER NOT NULL,
    reply_to    INTEGER,                -- автор исходного сообщения (если известен)
    reply_state INTEGER NOT NULL,       -- 0 не ответ, 1 адресат известен, 2 неизвестен
    has_text    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_day ON messages (guild_id, day);

CREATE TABLE IF NOT EXISTS mentions (
    message_id INTEGER NOT NULL,
    target_id  INTEGER NOT NULL,
    PRIMARY KEY (message_id, target_id)
);

CREATE TABLE IF NOT EXISTS emoji (
    message_id INTEGER NOT NULL,
    key        TEXT NOT NULL,           -- "c:<id>" или "u:<символ>"
    only       INTEGER NOT NULL,        -- сообщение состоит только из эмодзи
    PRIMARY KEY (message_id, key)
);

CREATE TABLE IF NOT EXISTS emoji_info (
    guild_id INTEGER NOT NULL,
    key      TEXT NOT NULL,
    name     TEXT,
    animated INTEGER NOT NULL,
    external INTEGER NOT NULL,
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS stickers (
    message_id INTEGER NOT NULL,
    key        TEXT NOT NULL,           -- "s:<id>"
    only       INTEGER NOT NULL,        -- у сообщения нет текста
    PRIMARY KEY (message_id, key)
);

CREATE TABLE IF NOT EXISTS sticker_info (
    guild_id INTEGER NOT NULL,
    key      TEXT NOT NULL,
    name     TEXT,
    format   TEXT,                      -- png / apng / gif / lottie
    external INTEGER NOT NULL,          -- 0 свой, 1 чужого сервера, 2 стандартный Discord
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS reactions (
    message_id INTEGER NOT NULL,
    key        TEXT NOT NULL,
    count      INTEGER NOT NULL,
    fetched    INTEGER NOT NULL DEFAULT 0,   -- сколько людей реально прочитано (режим «полный»)
    PRIMARY KEY (message_id, key)
);

CREATE TABLE IF NOT EXISTS reaction_users (
    message_id INTEGER NOT NULL,
    key        TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    PRIMARY KEY (message_id, key, user_id)
);

CREATE TABLE IF NOT EXISTS audit_entries (
    entry_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    ts       INTEGER NOT NULL,
    day      TEXT NOT NULL,
    action   TEXT NOT NULL,
    user_id  INTEGER NOT NULL,            -- 0 — автор неизвестен
    units    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_day ON audit_entries (guild_id, day);

CREATE TABLE IF NOT EXISTS audit_events (
    entry_id   INTEGER NOT NULL,
    guild_id   INTEGER NOT NULL,
    ts         INTEGER NOT NULL,
    day        TEXT NOT NULL,
    kind       TEXT NOT NULL,                 -- admin_grant / admin_revoke / owner_transfer
    subject_id INTEGER NOT NULL,              -- кому выдали / у кого сняли; при передаче: прежний основатель
    other_id   INTEGER NOT NULL DEFAULT 0,    -- кто выдал/снял (0 - неизвестно); при передаче: новый основатель
    role_name  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (entry_id, kind, role_name)
);
CREATE INDEX IF NOT EXISTS ix_audit_events_day ON audit_events (guild_id, day);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id       INTEGER NOT NULL,
    started_ts     INTEGER NOT NULL,
    finished_ts    INTEGER,
    status         TEXT,                  -- ok / partial / cancelled
    reactions_mode TEXT,
    messages_read  INTEGER
);

-- Снимки «живых» данных сервера: пишутся при -sync и -stats, читаются анализатором.
-- Правила игнора и слияния аккаунтов здесь не применяются (они применяются при чтении).
CREATE TABLE IF NOT EXISTS staff_snapshot (
    guild_id     INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    display_name TEXT,
    username     TEXT,
    kind         TEXT NOT NULL,                -- owner / admin
    roles        TEXT NOT NULL DEFAULT '[]',   -- JSON-список ролей из ADMIN_ROLES
    PRIMARY KEY (guild_id, uid)
);

CREATE TABLE IF NOT EXISTS presence (
    guild_id      INTEGER NOT NULL,
    uid           INTEGER NOT NULL,
    present       INTEGER NOT NULL DEFAULT 1,   -- 1 на сервере, 0 ушёл
    joined_ts     INTEGER,                      -- вступление по данным Discord (может быть NULL)
    first_seen_ts INTEGER NOT NULL,             -- когда бот впервые увидел человека на сервере
    last_seen_ts  INTEGER NOT NULL,
    left_ts       INTEGER,                      -- когда бот заметил, что человека нет (приблизительно)
    PRIMARY KEY (guild_id, uid)
);

CREATE TABLE IF NOT EXISTS member_roles (
    guild_id     INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    display_name TEXT,
    username     TEXT,
    is_bot       INTEGER NOT NULL DEFAULT 0,
    top_pos      INTEGER NOT NULL DEFAULT -1,   -- позиция высшей роли
    roles        TEXT NOT NULL DEFAULT '[]',    -- JSON-список названий от высшей к низшей
    PRIMARY KEY (guild_id, uid)
);

CREATE TABLE IF NOT EXISTS role_snapshot (
    guild_id    INTEGER NOT NULL,
    role_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    color       INTEGER NOT NULL DEFAULT 0,
    position    INTEGER NOT NULL DEFAULT 0,
    hoist       INTEGER NOT NULL DEFAULT 0,
    mentionable INTEGER NOT NULL DEFAULT 0,
    managed     INTEGER NOT NULL DEFAULT 0,
    perms       TEXT NOT NULL DEFAULT '',       -- имена включённых прав через запятую
    members     INTEGER NOT NULL DEFAULT 0,     -- участников с ролью (вместе с ботами)
    is_default  INTEGER NOT NULL DEFAULT 0,     -- 1 для @everyone
    PRIMARY KEY (guild_id, role_id)
);

-- Снимок каналов сервера: пишется при -sync и -stats. present=0 — канала уже нет в Discord.
CREATE TABLE IF NOT EXISTS channel_snapshot (
    guild_id      INTEGER NOT NULL,
    channel_id    INTEGER NOT NULL,
    parent_id     INTEGER,                    -- для веток: родительский канал
    kind          TEXT,
    name          TEXT,
    category_id   INTEGER,
    category_name TEXT,
    position      INTEGER,
    topic         TEXT,
    nsfw          INTEGER,
    slowmode      INTEGER,
    bitrate       INTEGER,
    user_limit    INTEGER,
    created_ts    INTEGER,
    synced        INTEGER,                    -- права синхронизированы с категорией (NULL — неприменимо)
    archived      INTEGER,
    locked        INTEGER,
    auto_archive  INTEGER,                    -- минуты
    owner_id      INTEGER,                    -- автор ветки
    overwrites    TEXT NOT NULL DEFAULT '[]', -- JSON: явные права ролей и участников в канале
    present       INTEGER NOT NULL DEFAULT 1,
    gone_ts       INTEGER,                    -- когда бот заметил, что канала нет (приблизительно)
    seen_ts       INTEGER,                    -- когда запись последний раз подтверждена
    PRIMARY KEY (guild_id, channel_id)
);

-- Каталог: все эмодзи и стикеры сервера (снимок). present=0 - уже удалён.
CREATE TABLE IF NOT EXISTS emoji_snapshot (
    guild_id   INTEGER NOT NULL,
    emoji_id   INTEGER NOT NULL,
    name       TEXT,
    animated   INTEGER,
    managed    INTEGER,
    available  INTEGER,
    created_ts INTEGER,
    author_id  INTEGER,
    present    INTEGER NOT NULL DEFAULT 1,
    gone_ts    INTEGER,
    seen_ts    INTEGER,
    PRIMARY KEY (guild_id, emoji_id)
);

CREATE TABLE IF NOT EXISTS sticker_snapshot (
    guild_id    INTEGER NOT NULL,
    sticker_id  INTEGER NOT NULL,
    name        TEXT,
    description TEXT,
    related     TEXT,
    format      TEXT,
    available   INTEGER,
    created_ts  INTEGER,
    author_id   INTEGER,
    present     INTEGER NOT NULL DEFAULT 1,
    gone_ts     INTEGER,
    seen_ts     INTEGER,
    PRIMARY KEY (guild_id, sticker_id)
);
"""

_con = None
_con_lock = threading.Lock()

# Длина и крупный контент сообщения. NULL = ещё не измерено.
LENGTH_COLS = ("chars", "links", "gifs", "images", "videos", "voices", "files", "stickers_n")

def _add_length_columns(con):
    have = {row[1] for row in con.execute("PRAGMA table_info(messages)")}
    for col in LENGTH_COLS:
        if col not in have:
            con.execute(f"ALTER TABLE messages ADD COLUMN {col} INTEGER")
    con.commit()

def get_db() -> sqlite3.Connection:
    """Основное подключение."""
    global _con
    if _con is not None:
        return _con
    with _con_lock:
        if _con is not None:
            return _con
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        con = sqlite3.connect(DB_PATH, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA)
        _add_length_columns(con)
        row = con.execute("SELECT value FROM meta WHERE key='tz'").fetchone()
        if row is None:
            con.execute("INSERT INTO meta VALUES ('tz', ?)", (TZ_NAME,))
            con.commit()
        elif row[0] != TZ_NAME:
            raise SystemExit(
                f"База создана с TIMEZONE={row[0]}, а сейчас задан {TZ_NAME}. "
                "Даты в базе хранятся по локальному времени, поэтому смена пояса испортит данные."
            )
        _con = con
        log.info("База данных: %s", DB_PATH)
        return con

def new_connection() -> sqlite3.Connection:
    """Отдельное подключение для фонового потока (сборка отчёта). Вызывать после get_db()."""
    get_db()                                  # гарантирует, что база и схема существуют
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("PRAGMA query_only=ON")
    return con

def get_meta(con, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default

def set_meta(con, key: str, value):
    con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
    con.commit()