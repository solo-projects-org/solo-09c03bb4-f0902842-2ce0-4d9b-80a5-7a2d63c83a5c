"""SQLite 连接管理与表结构。

设计要点：
- 每个请求一个连接（flask.g），isolation_level=None 进入自动提交模式，
  所有写操作由代码显式 BEGIN IMMEDIATE / COMMIT / ROLLBACK 控制，便于保证
  “退回整笔、不落任何数据”。
- 版本号（versions.id）全局单调递增；写事务都很短，靠 SQLite 串行化。
- 每个卷型一把内存锁（单进程部署），换表重算只阻塞本卷型，其他卷型的
  报送/发布不受影响。
"""
import os
import sqlite3
import threading

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS mapping_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_type    TEXT NOT NULL,
    uploaded_at   TEXT NOT NULL,
    filename      TEXT,
    active        INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS mapping_rows (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    mapping_version_id INTEGER NOT NULL REFERENCES mapping_versions(id),
    paper_qno          TEXT NOT NULL,
    paper_option       TEXT NOT NULL,
    bank_qno           TEXT NOT NULL,
    bank_option        TEXT NOT NULL,
    UNIQUE (mapping_version_id, paper_qno, paper_option)
);
-- 换表流程中“已写入、尚未发布”的对照版本。发布事务成功后删除；
-- 进程中断会在重启时按此表清理，确保重启后仍沿用最后一次发布的对照。
CREATE TABLE IF NOT EXISTS staged_mappings (
    mapping_version_id INTEGER PRIMARY KEY REFERENCES mapping_versions(id)
);
CREATE TABLE IF NOT EXISTS reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    site         TEXT NOT NULL,
    paper_type   TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    filename     TEXT
);
CREATE TABLE IF NOT EXISTS report_rows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id    INTEGER NOT NULL REFERENCES reports(id),
    paper_qno    TEXT NOT NULL,
    paper_option TEXT NOT NULL,
    count        INTEGER NOT NULL
);
-- 同一考点同一卷型只有一行：指向最后生效的那次报送（重报即整表替换）。
CREATE TABLE IF NOT EXISTS effective_reports (
    site       TEXT NOT NULL,
    paper_type TEXT NOT NULL,
    report_id  INTEGER NOT NULL REFERENCES reports(id),
    PRIMARY KEY (site, paper_type)
);
-- 每个卷型最近一次重算出的“按题库题号/选项”的贡献与警告，发布版本时直接汇总。
CREATE TABLE IF NOT EXISTS paper_state (
    paper_type        TEXT PRIMARY KEY,
    mapping_version_id INTEGER,
    contribution_json TEXT NOT NULL DEFAULT '[]',
    warnings_json     TEXT NOT NULL DEFAULT '[]',
    computed_at       TEXT
);
-- 每次成功提交/换表发布一行：当时的汇总 CSV 快照，下载时直接取用、不重算。
CREATE TABLE IF NOT EXISTS versions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    trigger_type   TEXT NOT NULL,           -- 'submission' | 'mapping'
    trigger_detail TEXT NOT NULL,           -- JSON
    csv_text       TEXT NOT NULL,
    meta_json      TEXT NOT NULL,
    warnings_json  TEXT NOT NULL DEFAULT '[]'
);
"""


class PaperLockRegistry:
    """按卷型划分的互斥锁注册表（单进程内有效）。"""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks = {}

    def get(self, paper_type):
        with self._guard:
            lock = self._locks.get(paper_type)
            if lock is None:
                lock = threading.Lock()
                self._locks[paper_type] = lock
            return lock


def get_db():
    if "db" not in g:
        path = current_app.config["DATABASE"]
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_schema():
    conn = get_db()
    conn.executescript(SCHEMA)
    repair_mapping_state(conn)


def repair_mapping_state(conn):
    """启动时修复换表一致性，保证重启后处理“最后一次发布的对照”。

    1) 清理上次运行中未完成发布即中断的换表（staged_mappings）。
    2) 若生效对照与各卷型已发布状态（paper_state）不一致（旧版遗留的中断数据），
       以 paper_state 记录的对照为准回退生效标记。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        for (mvid,) in conn.execute(
            "SELECT mapping_version_id FROM staged_mappings"
        ).fetchall():
            conn.execute(
                "DELETE FROM staged_mappings WHERE mapping_version_id = ?", (mvid,)
            )
            conn.execute(
                "DELETE FROM mapping_rows WHERE mapping_version_id = ?", (mvid,)
            )
            conn.execute(
                "DELETE FROM mapping_versions WHERE id = ? AND active = 0", (mvid,)
            )
        conn.execute("DELETE FROM staged_mappings")
        for state in conn.execute(
            "SELECT paper_type, mapping_version_id FROM paper_state"
            " WHERE mapping_version_id IS NOT NULL"
        ).fetchall():
            pt, published = state["paper_type"], state["mapping_version_id"]
            active = conn.execute(
                "SELECT id FROM mapping_versions WHERE paper_type = ? AND active = 1",
                (pt,),
            ).fetchone()
            if active is not None and active["id"] == published:
                continue
            conn.execute(
                "UPDATE mapping_versions SET active = 0 WHERE paper_type = ?", (pt,)
            )
            conn.execute(
                "UPDATE mapping_versions SET active = 1 WHERE id = ? AND paper_type = ?",
                (published, pt),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_app(app):
    app.teardown_appcontext(close_db)
    app.extensions["paper_locks"] = PaperLockRegistry()
