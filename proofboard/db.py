"""SQLite 持久化层：建表、连接、示例课堂引导。

所有课堂状态（课堂、步骤、前提依赖、操作事件）都保存在 SQLite 中。
每次状态变更都会往 ``events`` 表追加一条带单调版本号与“操作后公开板书
快照”的记录，SSE 与断线重连都以它为准。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

DEMO_CODE = "demo"

SCHEMA = """
CREATE TABLE IF NOT EXISTS classrooms (
    code        TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS steps (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    classroom_code  TEXT NOT NULL REFERENCES classrooms(code) ON DELETE CASCADE,
    pos             INTEGER NOT NULL,
    content         TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'hidden'
                    CHECK (state IN ('hidden', 'revealed', 'collapsed')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (classroom_code, pos)
);

-- 一行表示：step_id 这一步在证明中用到 prereq_id 这一前提步骤。
CREATE TABLE IF NOT EXISTS dependencies (
    step_id     INTEGER NOT NULL REFERENCES steps(id) ON DELETE CASCADE,
    prereq_id   INTEGER NOT NULL REFERENCES steps(id) ON DELETE CASCADE,
    PRIMARY KEY (step_id, prereq_id)
);

CREATE INDEX IF NOT EXISTS idx_steps_room      ON steps(classroom_code, pos);
CREATE INDEX IF NOT EXISTS idx_dep_prereq      ON dependencies(prereq_id);

-- 操作事件流：seq 单调递增；payload_json 内带 version 与操作后的公开快照。
CREATE TABLE IF NOT EXISTS events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    classroom_code  TEXT NOT NULL,
    version         INTEGER NOT NULL,
    type            TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_events_room_seq ON events(classroom_code, seq);

-- 批量揭开请求的幂等记录：客户端为每组连点生成 batch_id；
-- 回包丢失后按原 batch_id 重试时直接返回当时处理的结果，不重复写入。
CREATE TABLE IF NOT EXISTS reveal_batches (
    batch_id        TEXT PRIMARY KEY,
    classroom_code  TEXT NOT NULL,
    step_ids_json   TEXT NOT NULL,
    results_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def default_db_path() -> str:
    return os.environ.get("DB_PATH", "data/board.db")


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """打开一个配置好的 SQLite 连接。

    每个请求 / 每条 SSE 流各自持有连接，避免跨线程共享。
    """
    path = db_path or default_db_path()
    parent = Path(path).parent
    parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 8000")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def ensure_demo(db_path: Optional[str] = None) -> None:
    """首次启动时放入一个可直接演示的示例课堂（代码固定为 ``demo``）。"""
    path = db_path or default_db_path()
    init_db(path)
    if os.environ.get("DEMO_SEED", "1") == "0":
        return
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT code FROM classrooms WHERE code = ?", (DEMO_CODE,)
        ).fetchone()
        if row is None:
            from .seed import seed_sample

            conn.execute(
                "INSERT INTO classrooms(code, title) VALUES (?, ?)",
                (DEMO_CODE, "几何证明示例 · 等腰三角形两底角相等"),
            )
            seed_sample(conn, DEMO_CODE)
            conn.commit()
    finally:
        conn.close()
