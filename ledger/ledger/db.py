"""SQLite 存储层：schema v5（以 session 为粒度）、连接管理、幂等迁移。

schema v2 相对 v1 的增量（裁剪文档 §2.1 / 系统设计 v0.2 §4.1）：
- dirs  增列 max_depth / skip_hidden（扫描策略）
- files 增列 content_hash / ai_likely / is_final / summary_engine / source_hint
- tasks dir_id 可空（跨目录任务）+ 增列 goal / kind
- 新增 embeddings 表（file_id 主键 + 向量列）——建表但不使用（接口预留）
- 不建 scan_state 表（增量状态用 meta key 即可）

schema v5 相对 v4 的增量（session 模型重构设计 2026-08-09）：
- 新增 sessions 表（tool+session_id 唯一，会话为粒度的一等实体）
- files 增列 session_id（N:1 产出归属外键，弱外键语义）+ idx_files_session 索引
- tasks 不改列（task 的 session 集合由 files.session_id JOIN files.task_id 推导）
升级统一走 migrate()（幂等：PRAGMA table_info 查列 + CREATE TABLE IF NOT EXISTS），禁止手改库。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

DEFAULT_DB_DIR = Path.home() / ".ledger"
DEFAULT_DB_PATH = DEFAULT_DB_DIR / "ledger.db"
DEFAULT_VAULT_DIR = DEFAULT_DB_DIR / "vault"

SCHEMA_VERSION = "5"

# 基础表（v2 全列；对已存在的旧表 CREATE IF NOT EXISTS 为 no-op，由 migrate 增量补列）
_BASE_TABLES = """
CREATE TABLE IF NOT EXISTS dirs (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    max_depth INTEGER NOT NULL DEFAULT -1,
    skip_hidden INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    dir_id INTEGER NOT NULL REFERENCES dirs(id),
    path TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ext TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    mtime REAL NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL DEFAULT '',
    ai_likely INTEGER NOT NULL DEFAULT 0,
    is_final INTEGER NOT NULL DEFAULT 0,
    summary TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    readable_name TEXT DEFAULT '',
    category TEXT DEFAULT 'other',
    summary_engine TEXT NOT NULL DEFAULT '',
    source_hint TEXT NOT NULL DEFAULT '',
    task_id INTEGER,
    archived INTEGER NOT NULL DEFAULT 0,
    archived_to TEXT,
    first_seen TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    last_seen TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_files_dir ON files(dir_id);
CREATE INDEX IF NOT EXISTS idx_files_task ON files(task_id);
CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(mtime);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    title TEXT DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'auto',
    dir_id INTEGER,
    dir_path TEXT DEFAULT '',
    started_at TEXT,
    ended_at TEXT,
    file_count INTEGER DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    archived_to TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_tasks_started ON tasks(started_at);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# embeddings：独立向量表（保持 files 精简）；S01 仅建表不使用（接口预留）
EMBEDDINGS_TABLE = """
CREATE TABLE IF NOT EXISTS embeddings (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""

# FTS5 外部表 + 触发器沿用 v1 逻辑（索引列不变，新列不进 FTS，触发器兼容）
FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    path, name, summary, detail, tags,
    content='files', content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
    INSERT INTO files_fts(rowid, path, name, summary, detail, tags)
    VALUES (new.id, new.path, new.name, new.summary, new.detail, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, path, name, summary, detail, tags)
    VALUES ('delete', old.id, old.path, old.name, old.summary, old.detail, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE OF path, name, summary, detail, tags ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, path, name, summary, detail, tags)
    VALUES ('delete', old.id, old.path, old.name, old.summary, old.detail, old.tags);
    INSERT INTO files_fts(rowid, path, name, summary, detail, tags)
    VALUES (new.id, new.path, new.name, new.summary, new.detail, new.tags);
END;
"""

SCHEMA = _BASE_TABLES + EMBEDDINGS_TABLE + FTS_DDL

# v1 → v2 增量列（migrate 用；tasks.dir_id 在 v1 已可空，无需 ALTER）
_DIRS_V2_COLUMNS = [
    ("max_depth", "INTEGER NOT NULL DEFAULT -1"),
    ("skip_hidden", "INTEGER NOT NULL DEFAULT 1"),
]
_FILES_V2_COLUMNS = [
    ("content_hash", "TEXT NOT NULL DEFAULT ''"),
    ("ai_likely", "INTEGER NOT NULL DEFAULT 0"),
    ("is_final", "INTEGER NOT NULL DEFAULT 0"),
    ("summary_engine", "TEXT NOT NULL DEFAULT ''"),
    ("source_hint", "TEXT NOT NULL DEFAULT ''"),
]
_TASKS_V2_COLUMNS = [
    ("goal", "TEXT NOT NULL DEFAULT ''"),
    ("kind", "TEXT NOT NULL DEFAULT 'auto'"),
]

# v3 → v4 增量列（discover 功能：dirs 增加 label 标注来源 agent）
_DIRS_V4_COLUMNS = [
    ("label", "TEXT NOT NULL DEFAULT ''"),
]

# v5：sessions 表（会话为粒度的一等实体；tool+session_id 幂等键）
SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS sessions (
    id           INTEGER PRIMARY KEY,
    tool         TEXT NOT NULL,                          -- 工具名：codebuddy/codex/claude_code/...
    session_id   TEXT NOT NULL,                          -- agent 工具原生会话标识
    cwd          TEXT NOT NULL DEFAULT '',               -- 会话工作目录（workdir 归属，文本冗余）
    started_at   TEXT DEFAULT '',                        -- 会话开始时间 'YYYY-MM-DD HH:MM:SS'
    ended_at     TEXT DEFAULT '',                        -- 会话最后活动时间（可空）
    intents      TEXT NOT NULL DEFAULT '',               -- 意图关键词，';' 分隔（冗余，便于列表/检索）
    prompt_count INTEGER NOT NULL DEFAULT 0,             -- 用户输入条数
    file_count   INTEGER NOT NULL DEFAULT 0,             -- 实际关联产出文件数（scan/backfill 后刷新；discover 产出列=探测提及数，见 README）
    source_file  TEXT NOT NULL DEFAULT '',               -- 来源会话文件路径（溯源/损坏定位）
    format       TEXT NOT NULL DEFAULT 'jsonl',          -- json / jsonl / codebuddy_history
    status       TEXT NOT NULL DEFAULT 'imported',       -- imported=已入库 / error=源文件解析失败（占位）
    dir_id       INTEGER REFERENCES dirs(id),            -- 归属 workdir（cwd 已登记时回填，可空）
    raw_text     TEXT DEFAULT '',                        -- 采样文本（≤100k 字符，防膨胀）
    first_seen   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    last_seen    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(tool, session_id)                             -- 天然幂等键：同工具同会话只入库一次
);
CREATE INDEX IF NOT EXISTS idx_sessions_cwd ON sessions(cwd);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at);
"""


def get_db_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    return DEFAULT_DB_PATH


def get_conn(db_path: str | Path | None = None) -> sqlite3.Connection:
    """打开数据库连接（自动建目录）。WAL + 外键约束。"""
    path = get_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """初始化数据库 schema（v2）并迁移到最新版本，返回连接。

    对已存在的旧库同样安全：CREATE IF NOT EXISTS 不动旧表，
    migrate() 会按版本补齐 v2 增量列。
    """
    conn = get_conn(db_path)
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def ensure_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """确保数据库存在并迁移到最新 schema，返回连接。"""
    path = get_db_path(db_path)
    if not path.exists():
        return init_db(path)
    conn = get_conn(path)
    # 防御：文件存在但缺核心表（如空文件/半初始化）则重建
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='files'"
    ).fetchone()
    if row is None:
        conn.close()
        return init_db(path)
    migrate(conn)
    return conn


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """PRAGMA table_info 查列是否存在（migrate 幂等依据）。"""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def migrate(conn: sqlite3.Connection) -> int:
    """幂等迁移到最新 schema。读取 meta.schema_version 按序执行增量 DDL，写入新版本。

    返回迁移后的版本号。
    """
    # 确保基础表存在（对全新/旧库均为安全 no-op）
    conn.executescript(_BASE_TABLES)

    row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()
    current = int(row["value"]) if row and row["value"] and row["value"].strip().isdigit() else 0
    target = int(SCHEMA_VERSION)
    if current >= target:
        return current

    # v1 → v2 增量 DDL（幂等：逐列检查后再加）
    for col, ddl in _DIRS_V2_COLUMNS:
        _add_column_if_missing(conn, "dirs", col, ddl)
    for col, ddl in _FILES_V2_COLUMNS:
        _add_column_if_missing(conn, "files", col, ddl)
    for col, ddl in _TASKS_V2_COLUMNS:
        _add_column_if_missing(conn, "tasks", col, ddl)
    for col, ddl in _DIRS_V4_COLUMNS:
        _add_column_if_missing(conn, "dirs", col, ddl)

    # 新增表 / FTS5 虚拟表与触发器（IF NOT EXISTS 幂等）
    conn.executescript(EMBEDDINGS_TABLE)
    # v3：files_au 改为 AFTER UPDATE OF（仅索引列变更才同步 FTS）。
    # 旧库的 AFTER UPDATE 触发器会让每次 last_seen 刷新都空转 FTS delete+insert，
    # 因此无论新旧库都先 DROP 再按最新定义重建（幂等）。
    conn.execute("DROP TRIGGER IF EXISTS files_au")
    conn.executescript(FTS_DDL)

    # v4 → v5：sessions 表 + files.session_id（幂等增量）
    # - 老库 files 无 session_id 时全为 NULL → 聚类走兜底路径，行为不回归
    conn.executescript(SESSIONS_TABLE)
    _add_column_if_missing(conn, "files", "session_id", "INTEGER REFERENCES sessions(id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_session ON files(session_id)")

    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.commit()
    return target


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}
