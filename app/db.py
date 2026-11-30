"""SQLite 访问层：单文件数据库、WAL、外键、显式事务。

设计要点：
- 所有写操作在 `write_tx()` 事务内完成；提交失败整体回滚，不接受半成品。
  "撤销旧课 + 改配免修单" 在一个事务里落库，保证一并生效。
- 有效单的占用关系落在 `occupancy` 表：旧课主键唯一 + 必修课部分唯一索引，
  从数据库层面兜住两条硬约束。
- 时间戳一律由应用层生成（UTC ISO8601）。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get("EXEMPTION_DB", "/data/exemptions.sqlite3")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS student (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL DEFAULT '',
    major           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

-- 旧课（原专业已通过的课程）。status: active（认定中）/ revoked（认定已撤销）
CREATE TABLE IF NOT EXISTS legacy_course (
    id              TEXT PRIMARY KEY,
    student_id      TEXT NOT NULL REFERENCES student(id),
    code            TEXT NOT NULL,
    title           TEXT NOT NULL,
    credits         REAL,
    grade           TEXT,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'revoked')),
    revoked_at      TEXT,
    revoke_reason   TEXT,
    created_at      TEXT NOT NULL,
    UNIQUE (student_id, code)
);

-- 新专业必修课。每门必修为一个 target。
CREATE TABLE IF NOT EXISTS target_course (
    id              TEXT PRIMARY KEY,
    student_id      TEXT NOT NULL REFERENCES student(id),
    code            TEXT NOT NULL,
    title           TEXT NOT NULL,
    credits         REAL,
    created_at      TEXT NOT NULL,
    UNIQUE (student_id, code)
);

-- 等效组合：一门必修课的一种"旧课组合"。
-- 改配组合时旧组合只退休（active=0），不物理删除，历史单仍可回查。
CREATE TABLE IF NOT EXISTS equiv_group (
    id              TEXT PRIMARY KEY,
    target_id       TEXT NOT NULL REFERENCES target_course(id),
    label           TEXT,
    priority        INTEGER NOT NULL DEFAULT 0,  -- 录入顺序，用于自动选取的确定性
    active          INTEGER NOT NULL DEFAULT 1,
    retire_reason   TEXT,
    retired_at      TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_equiv_group_target ON equiv_group(target_id, active);

CREATE TABLE IF NOT EXISTS equiv_group_member (
    group_id        TEXT NOT NULL REFERENCES equiv_group(id) ON DELETE CASCADE,
    legacy_id       TEXT NOT NULL REFERENCES legacy_course(id),
    PRIMARY KEY (group_id, legacy_id)
);
CREATE INDEX IF NOT EXISTS ix_equiv_member_legacy ON equiv_group_member(legacy_id);

-- 免修单。id 即单号（EX-000001），全局递增、作废后不复用。
-- status: valid / voided
-- issued_basis_json 是签发时的依据快照；当前依据由 group 现算，查验时并列展示。
CREATE TABLE IF NOT EXISTS exemption (
    id                  TEXT PRIMARY KEY,
    student_id          TEXT NOT NULL REFERENCES student(id),
    target_id           TEXT NOT NULL REFERENCES target_course(id),
    group_id            TEXT NOT NULL REFERENCES equiv_group(id),
    status              TEXT NOT NULL DEFAULT 'valid'
                        CHECK (status IN ('valid', 'voided')),
    issued_at           TEXT NOT NULL,
    issued_seq          INTEGER NOT NULL,
    issued_basis_json   TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    voided_at           TEXT,
    void_reason         TEXT,
    reissued_from       TEXT REFERENCES exemption(id)  -- 作废后重办时指向原单
);
CREATE INDEX IF NOT EXISTS ix_exemption_target ON exemption(target_id, status);
CREATE INDEX IF NOT EXISTS ix_exemption_student ON exemption(student_id, status);

-- 数据库级兜底：同一门必修课最多一张有效单。
CREATE UNIQUE INDEX IF NOT EXISTS ux_exemption_valid_target
    ON exemption(target_id) WHERE status = 'valid';

-- 有效单对旧课的占用：旧课主键唯一 => 一门旧课只能支撑一张有效单。
CREATE TABLE IF NOT EXISTS occupancy (
    legacy_id       TEXT PRIMARY KEY REFERENCES legacy_course(id),
    exemption_id    TEXT NOT NULL REFERENCES exemption(id),
    target_id       TEXT NOT NULL REFERENCES target_course(id)
);
CREATE INDEX IF NOT EXISTS ix_occupancy_exemption ON occupancy(exemption_id);

-- 所有签发/改配/作废动作的审计流水
CREATE TABLE IF NOT EXISTS event (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL,
    kind            TEXT NOT NULL,
    student_id      TEXT,
    exemption_id    TEXT,
    target_id       TEXT,
    detail_json     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_event_student ON event(student_id, id);

CREATE TABLE IF NOT EXISTS meta (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Database:
    def __init__(self, path: str | os.PathLike[str] = DEFAULT_DB_PATH):
        self.path = str(path)
        self._memory = self.path == ":memory:"
        if not self._memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._persistent: sqlite3.Connection | None = None
        self._initialized: set[str] = set()

    @property
    def is_memory(self) -> bool:
        return self._memory

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        if not self._memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
        return conn

    def connect(self) -> sqlite3.Connection:
        """返回当前请求使用的连接（依赖注入用）。"""
        if self._memory:
            if self._persistent is None:
                self._persistent = self._new_conn()
                self._persistent.executescript(SCHEMA)
            return self._persistent
        conn = self._new_conn()
        # 兜底：连接首次失败前先确保表结构存在（幂等，同一路径只做一次）
        if self.path not in self._initialized:
            conn.executescript(SCHEMA)
            self._initialized.add(self.path)
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            if not self._memory:
                conn.close()

    @contextmanager
    def read_tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """只读快照事务：BEGIN DEFERRED -> 读取 -> COMMIT（只读提交即释放快照）。

        一次查单内的多条 SELECT 跑在同一个事务里，SQLite 保证它们读到同一个
        已提交状态：查单期间即使有撤销/改配提交，本次返回的单据状态、依据和
        流水仍彼此一致；下一次查单自然看到提交后的新状态。
        """
        conn.execute("BEGIN DEFERRED")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    @contextmanager
    def write_tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """显式写事务：BEGIN IMMEDIATE -> 业务 -> COMMIT；异常即 ROLLBACK。

        写库或提交失败会向上抛出，调用方据此保证"旧课状态与免修单照旧"。
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
