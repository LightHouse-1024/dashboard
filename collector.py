"""SVN 数据采集器。

职责：
1. 用 svn log --xml -v 增量采集提交元数据（提交人、时间、备注、变更文件）；
2. 用 svn diff -c 逐版本统计新增/删除行，支持并发、失败重试、断点续跑；
3. 统计进度保存在 SQLite，随时中断、重启后继续。

命令行用法：
    python collector.py --init     只采集提交元数据
    python collector.py --lines    只回填增删行（可配合 --limit 试跑）
    python collector.py            元数据 + 增删行
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from textutil import repair_mojibake

import yaml

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.yml"
DEFAULT_DB_PATH = BASE_DIR / "data" / "svn_stats.db"

# 属性页面不展示的技术属性，避免几十万条 mime-type 淹没页面
HIDDEN_PROPERTY_NAMES = {"svn:mime-type", "svn:mergeinfo"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    url TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'svn',
    branch TEXT,
    last_external_id TEXT,
    last_rev INTEGER NOT NULL DEFAULT 0,
    last_collected_at TEXT,
    working_copy TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS revisions (
    repo_id INTEGER NOT NULL,
    rev INTEGER NOT NULL,
    external_id TEXT,
    author TEXT,
    commit_date TEXT,
    message TEXT,
    files_changed INTEGER NOT NULL DEFAULT 0,
    branch TEXT,
    top_dir TEXT,
    added_lines INTEGER,
    deleted_lines INTEGER,
    line_status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    line_error TEXT,
    PRIMARY KEY (repo_id, rev)
);

CREATE INDEX IF NOT EXISTS idx_revisions_date ON revisions(commit_date);
CREATE INDEX IF NOT EXISTS idx_revisions_author ON revisions(author);
CREATE INDEX IF NOT EXISTS idx_revisions_status ON revisions(line_status);

CREATE TABLE IF NOT EXISTS revision_paths (
    repo_id INTEGER NOT NULL,
    rev INTEGER NOT NULL,
    path TEXT NOT NULL,
    action TEXT,
    kind TEXT,
    branch TEXT,
    top_dir TEXT,
    PRIMARY KEY (repo_id, rev, path)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def load_config(path: str | Path | None = None) -> dict:
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(config_path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def make_timezone(config: dict):
    name = config.get("timezone") or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=8))


def detect_branch(path: str) -> str:
    """从变更路径识别分支；扁平仓库统一归为主干。"""
    parts = [p for p in path.strip().strip("/").split("/") if p]
    if not parts:
        return "主干"
    head = parts[0]
    if head.lower() == "trunk":
        return "trunk"
    if head.lower() in ("branches", "tags") and len(parts) > 1:
        return f"{head}/{parts[1]}"
    return "主干"


def detect_top_dir(path: str) -> str:
    """取路径的一级目录，作为目录维度统计口径。"""
    parts = [p for p in path.strip().strip("/").split("/") if p]
    if len(parts) <= 1:
        return "(根目录)"
    return parts[0]


def parse_local_date(value: str, tz) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value[:19].replace("T", " ")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


class SVNError(RuntimeError):
    pass


def should_exclude(path: str, exclude_paths: list[str], exclude_exts: list[str]) -> bool:
    lower = path.lower()
    for part in exclude_paths:
        if part and part in lower:
            return True
    for ext in exclude_exts:
        if ext and lower.endswith(ext):
            return True
    return False


def normalize_repo_path(path: str) -> str:
    """统一成仓库根路径形式：/a/b。根目录返回 /。"""
    raw = (path or "").strip().strip("/")
    if not raw or raw == ".":
        return "/"
    return f"/{raw}"


def property_relative_path(target_path: str, base: str) -> str:
    """把 proplist 返回的 URL / 本地路径转换成仓库内相对路径。"""
    target = (target_path or "").replace("\\", "/")
    base_normalized = (base or "").replace("\\", "/").rstrip("/")
    if base_normalized and target.lower().startswith(base_normalized.lower()):
        target = target[len(base_normalized):]
    target = target.strip()
    if not target or target == ".":
        return "/"
    if not target.startswith("/"):
        target = f"/{target}"
    return target


class IgnoreRules:
    """仓库自身的 svn:ignore / svn:global-ignores 规则。

    svn:ignore 只作用于所在目录的直接子项；
    svn:global-ignores 作用于所在目录下的所有层级。
    """

    def __init__(self):
        self.local: dict[str, list[str]] = {}
        self.global_rules: list[tuple[str, str]] = []

    def add(self, target_path: str, prop_name: str, value: str) -> None:
        patterns = [
            line.strip()
            for line in (value or "").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if not patterns:
            return
        base = normalize_repo_path(target_path)
        if prop_name == "svn:ignore":
            self.local.setdefault(base, []).extend(patterns)
        else:
            self.global_rules.extend((base, pattern) for pattern in patterns)

    def matches(self, path: str) -> bool:
        target = normalize_repo_path(path).lower()

        for base, pattern in self.global_rules:
            base_lower = base.lower()
            if base_lower != "/" and not (
                target == base_lower or target.startswith(base_lower + "/")
            ):
                continue
            relative = (
                target[len(base_lower):].lstrip("/") if base_lower != "/" else target.lstrip("/")
            )
            if any(
                fnmatch.fnmatch(segment, pattern.lower())
                for segment in relative.split("/")
                if segment
            ):
                return True

        for base, patterns in self.local.items():
            base_lower = base.lower()
            if base_lower == "/":
                relative = target.lstrip("/")
            elif target.startswith(base_lower + "/"):
                relative = target[len(base_lower) + 1:]
            else:
                continue
            child = relative.split("/")[0]
            if child and any(fnmatch.fnmatch(child, pattern.lower()) for pattern in patterns):
                return True

        return False

    def to_dict(self) -> dict:
        return {"local": self.local, "global_rules": self.global_rules}

    @classmethod
    def from_dict(cls, data: dict) -> "IgnoreRules":
        rules = cls()
        rules.local = dict(data.get("local") or {})
        rules.global_rules = [tuple(item) for item in (data.get("global_rules") or [])]
        return rules


def parse_diff_stats(
    raw: bytes,
    exclude_paths: list[str],
    exclude_exts: list[str],
    ignore_rules: "IgnoreRules | None" = None,
) -> tuple[int, int]:
    """从 unified diff 中统计 + / - 行数，跳过二进制、二进制提示与排除路径。"""
    added = 0
    deleted = 0
    skip = False
    for line in raw.split(b"\n"):
        if line.startswith(b"Index: "):
            path = line[7:].decode("utf-8", "replace").strip()
            skip = should_exclude(path, exclude_paths, exclude_exts) or (
                ignore_rules is not None and ignore_rules.matches(path)
            )
            continue
        if skip:
            continue
        # 文件头 --- / +++ 不算增删行
        if line.startswith(b"+++") or line.startswith(b"---"):
            continue
        if line.startswith(b"+"):
            added += 1
        elif line.startswith(b"-"):
            deleted += 1
    return added, deleted


class Database:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def init(self) -> None:
        with closing(self.connect()) as conn, conn:
            conn.executescript(SCHEMA)
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(repositories)").fetchall()
            }
            if "working_copy" not in columns:
                conn.execute("ALTER TABLE repositories ADD COLUMN working_copy TEXT")
            if "enabled" not in columns:
                conn.execute(
                    "ALTER TABLE repositories ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"
                )
            if "updated_at" not in columns:
                conn.execute("ALTER TABLE repositories ADD COLUMN updated_at TEXT")
            if "provider" not in columns:
                conn.execute(
                    "ALTER TABLE repositories ADD COLUMN provider TEXT NOT NULL DEFAULT 'svn'"
                )
            if "branch" not in columns:
                conn.execute("ALTER TABLE repositories ADD COLUMN branch TEXT")
            if "last_external_id" not in columns:
                conn.execute("ALTER TABLE repositories ADD COLUMN last_external_id TEXT")
            revision_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(revisions)").fetchall()
            }
            if "external_id" not in revision_columns:
                conn.execute("ALTER TABLE revisions ADD COLUMN external_id TEXT")

    def upsert_repo(
        self,
        name: str,
        url: str,
        working_copy: str | None = None,
        enabled: int = 1,
        provider: str = "svn",
        branch: str | None = None,
    ) -> dict:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with closing(self.connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO repositories(name, url, working_copy, enabled, provider, branch, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    url=excluded.url,
                    working_copy=COALESCE(excluded.working_copy, repositories.working_copy),
                    enabled=excluded.enabled,
                    provider=excluded.provider,
                    branch=COALESCE(excluded.branch, repositories.branch),
                    updated_at=excluded.updated_at
                """,
                (name, url, working_copy, enabled, provider, branch, now),
            )
            row = conn.execute(
                """
                SELECT id, name, url, provider, branch, last_external_id,
                       working_copy, enabled, last_rev, last_collected_at
                FROM repositories WHERE name=?
                """,
                (name,),
            ).fetchone()
            return dict(row)

    def list_repos(self, enabled_only: bool = False) -> list[dict]:
        sql = (
            "SELECT id, name, url, provider, branch, last_external_id, working_copy, "
            "enabled, last_rev, last_collected_at FROM repositories"
        )
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id"
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def list_repos_with_counts(self) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT r.id, r.name, r.url, r.provider, r.branch, r.last_external_id,
                       r.working_copy, r.enabled, r.last_rev, r.last_collected_at,
                       COUNT(v.rev) AS revisions
                FROM repositories r
                LEFT JOIN revisions v ON v.repo_id = r.id
                GROUP BY r.id
                ORDER BY r.id
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_repo(
        self, repo_id: int | None = None, name: str | None = None, url: str | None = None
    ) -> dict | None:
        conditions = []
        params: list = []
        if repo_id is not None:
            conditions.append("id=?")
            params.append(repo_id)
        if name is not None:
            conditions.append("name=?")
            params.append(name)
        if url is not None:
            conditions.append("url=?")
            params.append(url)
        if not conditions:
            return None
        sql = (
            "SELECT id, name, url, provider, branch, last_external_id, working_copy, "
            "enabled, last_rev, last_collected_at FROM repositories WHERE "
            + " AND ".join(conditions)
        )
        with closing(self.connect()) as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def create_repo(
        self,
        name: str,
        url: str,
        working_copy: str | None = None,
        enabled: int = 1,
        provider: str = "svn",
        branch: str | None = None,
    ) -> int:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with closing(self.connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO repositories(name, url, working_copy, enabled, provider, branch, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (name, url, working_copy, enabled, provider, branch, now),
            )
            return int(cursor.lastrowid)

    def update_repo(
        self,
        repo_id: int,
        name: str,
        url: str,
        working_copy: str | None,
        enabled: int,
        provider: str = "svn",
        branch: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE repositories SET name=?, url=?, working_copy=?, enabled=?, "
                "provider=?, branch=?, updated_at=? WHERE id=?",
                (name, url, working_copy, enabled, provider, branch, now, repo_id),
            )

    def set_repo_enabled(self, repo_id: int, enabled: int) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE repositories SET enabled=?, updated_at=? WHERE id=?",
                (enabled, now, repo_id),
            )

    def revision_count(self, repo_id: int) -> int:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total FROM revisions WHERE repo_id=?", (repo_id,)
            ).fetchone()
            return int(row["total"] or 0)

    def purge_repo(self, repo_id: int) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM revision_paths WHERE repo_id=?", (repo_id,))
            conn.execute("DELETE FROM revisions WHERE repo_id=?", (repo_id,))
            conn.execute("DELETE FROM repositories WHERE id=?", (repo_id,))

    def purge_revisions(self, repo_id: int) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM revision_paths WHERE repo_id=?", (repo_id,))
            conn.execute("DELETE FROM revisions WHERE repo_id=?", (repo_id,))

    def max_rev(self, repo_id: int) -> int:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(rev), 0) AS max_rev FROM revisions WHERE repo_id=?",
                (repo_id,),
            ).fetchone()
            return int(row["max_rev"] or 0)

    def save_github_revisions(
        self,
        repo_id: int,
        entries: list[dict],
        last_rev: int,
        last_external_id: str | None,
        collected_at: str,
    ) -> None:
        if entries:
            with closing(self.connect()) as conn, conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO revisions(
                        repo_id, rev, external_id, author, commit_date, message,
                        files_changed, branch, top_dir, added_lines, deleted_lines, line_status
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'done')
                    """,
                    [
                        (
                            repo_id,
                            item["rev"],
                            item["external_id"],
                            item["author"],
                            item["date"],
                            item["message"],
                            item["files_changed"],
                            item["branch"],
                            item["top_dir"],
                            item["added_lines"],
                            item["deleted_lines"],
                        )
                        for item in entries
                    ],
                )
                for item in entries:
                    conn.execute(
                        "DELETE FROM revision_paths WHERE repo_id=? AND rev=?",
                        (repo_id, item["rev"]),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO revision_paths(repo_id, rev, path, action, kind, branch, top_dir) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                repo_id,
                                item["rev"],
                                path,
                                "M",
                                "file",
                                item["branch"],
                                item["top_dir"],
                            )
                            for path in item["paths"]
                        ],
                    )
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE repositories SET last_rev=?, last_external_id=?, last_collected_at=? WHERE id=?",
                (last_rev, last_external_id, collected_at, repo_id),
            )

    def set_repo_last_rev(self, repo_id: int, last_rev: int) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE repositories SET last_rev=? WHERE id=?", (last_rev, repo_id))

    def set_repo_state(self, repo_id: int, last_rev: int, collected_at: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE repositories SET last_rev=?, last_collected_at=? WHERE id=?",
                (last_rev, collected_at, repo_id),
            )

    def save_revisions(self, repo_id: int, entries: list[dict]) -> None:
        if not entries:
            return
        with closing(self.connect()) as conn, conn:
            conn.executemany(
                """
                INSERT INTO revisions(repo_id, rev, author, commit_date, message, files_changed, branch, top_dir)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, rev) DO UPDATE SET
                    author=excluded.author,
                    commit_date=excluded.commit_date,
                    message=excluded.message,
                    files_changed=excluded.files_changed,
                    branch=excluded.branch,
                    top_dir=excluded.top_dir
                """,
                [
                    (
                        repo_id,
                        item["rev"],
                        item["author"],
                        item["date"],
                        item["message"],
                        item["files_changed"],
                        item["branch"],
                        item["top_dir"],
                    )
                    for item in entries
                ],
            )
            for item in entries:
                conn.execute(
                    "DELETE FROM revision_paths WHERE repo_id=? AND rev=?",
                    (repo_id, item["rev"]),
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO revision_paths(repo_id, rev, path, action, kind, branch, top_dir) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            repo_id,
                            item["rev"],
                            path["path"],
                            path["action"],
                            path["kind"],
                            path["branch"],
                            path["top_dir"],
                        )
                        for path in item["paths"]
                    ],
                )

    def pending_revisions(self, limit: int, max_retries: int) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT v.repo_id, v.rev, r.url, r.name
                FROM revisions v
                JOIN repositories r ON r.id = v.repo_id
                WHERE v.line_status = 'pending'
                   OR (v.line_status = 'failed' AND v.retry_count < ?)
                ORDER BY v.commit_date DESC, v.rev DESC
                LIMIT ?
                """,
                (max_retries, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def set_line_result(
        self,
        repo_id: int,
        rev: int,
        added: int | None,
        deleted: int | None,
        status: str,
        error: str | None,
        retry_inc: int,
    ) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                """
                UPDATE revisions
                SET added_lines=?, deleted_lines=?, line_status=?, line_error=?,
                    retry_count=retry_count + ?
                WHERE repo_id=? AND rev=?
                """,
                (added, deleted, status, error, retry_inc, repo_id, rev),
            )

    def reset_line_stats(self) -> int:
        """重置所有提交的增删行统计，下次采集会重新计算。"""
        with closing(self.connect()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE revisions
                SET added_lines=NULL,
                    deleted_lines=NULL,
                    line_status='pending',
                    retry_count=0,
                    line_error=NULL
                """
            )
            return cursor.rowcount

    def line_coverage(self) -> dict:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN line_status IN ('done', 'skipped') THEN 1 ELSE 0 END), 0) AS done,
                       COALESCE(SUM(CASE WHEN line_status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
                       COALESCE(SUM(CASE WHEN line_status = 'failed' THEN 1 ELSE 0 END), 0) AS failed
                FROM revisions
                """
            ).fetchone()
            return dict(row)

    def repo_states(self) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT id, name, url, provider, branch, last_external_id, working_copy, "
                "enabled, last_rev, last_collected_at FROM repositories ORDER BY name"
            ).fetchall()
            return [dict(row) for row in rows]

    def get_meta(self, key: str) -> str | None:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def clear_meta_prefix(self, prefix: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM meta WHERE key LIKE ?", (f"{prefix}%",))

    def delete_meta(self, key: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM meta WHERE key=?", (key,))


def bootstrap_repositories(db: Database, config: dict) -> int:
    """首次启动时把 config.yml 中的 repos 导入数据库，之后以数据库为准。"""
    if db.get_meta("repo_config_seeded") == "1":
        return 0
    imported = 0
    for repo in config.get("repos") or []:
        name = str(repo.get("name") or "").strip()
        url = str(repo.get("url") or "").strip()
        if not name or not url:
            continue
        working_copy = str(repo.get("working_copy") or "").strip() or None
        provider = str(repo.get("provider") or "svn").strip().lower()
        branch = str(repo.get("branch") or "").strip() or None
        db.upsert_repo(name, url, working_copy, enabled=1, provider=provider, branch=branch)
        imported += 1
    db.set_meta("repo_config_seeded", "1")
    return imported


class SVNClient:
    def __init__(self, config: dict):
        svn_cfg = config.get("svn") or {}
        self.binary = svn_cfg.get("binary") or "svn"
        self.username = os.environ.get("SVN_USERNAME") or svn_cfg.get("username") or ""
        self.password = os.environ.get("SVN_PASSWORD") or svn_cfg.get("password") or ""
        self.timeout = int(svn_cfg.get("timeout_seconds") or 600)

    def _auth_args(self) -> list[str]:
        args = ["--non-interactive"]
        if self.username:
            args += [
                "--username",
                str(self.username),
                "--password",
                str(self.password),
                "--no-auth-cache",
            ]
        return args

    def _run(self, args: list[str], timeout: int | None = None) -> bytes:
        cmd = [self.binary] + args
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout or self.timeout)
        except FileNotFoundError as exc:
            raise SVNError("找不到 svn 命令，请确认已安装 SVN 客户端并加入 PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise SVNError(f"svn 命令超时（{timeout or self.timeout} 秒）：{' '.join(args)}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
            raise SVNError(f"svn 执行失败（退出码 {proc.returncode}）：{detail or ' '.join(cmd)}")
        return proc.stdout

    def head_rev(self, url: str, timeout: int | None = None) -> int:
        out = self._run(["info", "--show-item", "revision", *self._auth_args(), url], timeout=timeout)
        return int(out.decode("ascii", "ignore").strip())

    def log_xml(self, url: str, start_rev: int) -> ET.Element:
        out = self._run(
            ["log", "--xml", "--verbose", *self._auth_args(), "-r", f"{start_rev}:HEAD", url]
        )
        return ET.fromstring(out)

    def diff_line_stats(
        self,
        url: str,
        rev: int,
        exclude_paths: list[str],
        exclude_exts: list[str],
        ignore_rules: IgnoreRules | None = None,
    ) -> tuple[int, int]:
        out = self._run(
            ["diff", "-c", str(rev), "--ignore-properties", *self._auth_args(), url]
        )
        return parse_diff_stats(out, exclude_paths, exclude_exts, ignore_rules)

    def read_ignore_rules(self, url: str) -> IgnoreRules:
        """读取仓库当前版本的所有 svn:ignore / svn:global-ignores 属性。"""
        out = self._run(["proplist", "-R", "--xml", "-v", *self._auth_args(), url])
        root = ET.fromstring(out)
        rules = IgnoreRules()
        base = url.rstrip("/\\")
        for target in root.iter("target"):
            target_path = property_relative_path(target.get("path") or "", base)
            for prop in target.findall("property"):
                name = prop.get("name") or ""
                if name in ("svn:ignore", "svn:global-ignores"):
                    rules.add(target_path, name, prop.text or "")
        return rules

    def read_properties(self, url: str) -> list[dict]:
        """读取仓库所有目录/文件的属性（只读），用于属性展示页面。"""
        out = self._run(["proplist", "-R", "--xml", "-v", *self._auth_args(), url])
        root = ET.fromstring(out)
        base = url.rstrip("/\\")
        targets: list[dict] = []
        for target in root.iter("target"):
            target_path = property_relative_path(target.get("path") or "", base)
            properties: list[dict] = []
            for prop in target.findall("property"):
                name = prop.get("name") or ""
                if not name or name in HIDDEN_PROPERTY_NAMES:
                    continue
                value = (prop.text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
                properties.append({"name": name, "value": value})
            if properties:
                targets.append({"path": target_path, "properties": properties})
        targets.sort(key=lambda item: (item["path"] != "/", item["path"].lower()))
        return targets


class GitError(RuntimeError):
    pass


class GitClient:
    """本地 bare clone + git log --numstat，用于 GitHub 公开仓库统计。"""

    def __init__(self, config: dict):
        git_cfg = config.get("git") or {}
        self.binary = git_cfg.get("binary") or "git"
        self.timeout = int(git_cfg.get("timeout_seconds") or 1800)

    def _run(self, args: list[str], timeout: int | None = None) -> bytes:
        cmd = [self.binary] + args
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=timeout or self.timeout, env=env
            )
        except FileNotFoundError as exc:
            raise GitError("找不到 git 命令，请确认已安装 Git 并加入 PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git 命令超时（{timeout or self.timeout} 秒）：{' '.join(args)}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
            raise GitError(f"git 执行失败（退出码 {proc.returncode}）：{detail or ' '.join(cmd)}")
        return proc.stdout

    def ensure_repo(self, url: str, path: Path) -> None:
        if (path / "HEAD").exists():
            self._run(
                ["-C", str(path), "fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"]
            )
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._run(["clone", "--bare", "--no-tags", url, str(path)])

    def existing_repo_path(self, url: str) -> Path | None:
        """本地 Git 仓库直接读取，避免重复 clone 一份。"""
        if "://" in url or url.startswith("git@"):
            return None
        path = Path(url).expanduser()
        if path.exists() and ((path / ".git").exists() or (path / "HEAD").exists()):
            return path
        return None

    def resolve_branch(self, path: Path, branch: str | None = None) -> str:
        if branch:
            return branch
        try:
            out = self._run(
                ["-C", str(path), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
            )
            branch_name = out.decode("utf-8", "ignore").strip()
            if branch_name:
                return branch_name
        except GitError:
            pass
        out = self._run(["-C", str(path), "symbolic-ref", "--short", "HEAD"])
        return out.decode("utf-8", "ignore").strip() or "main"

    def head_sha(self, path: Path, branch: str) -> str:
        out = self._run(["-C", str(path), "rev-parse", branch])
        return out.decode("ascii", "ignore").strip()

    def has_commit(self, path: Path, sha: str) -> bool:
        try:
            self._run(["-C", str(path), "cat-file", "-e", f"{sha}^{{commit}}"])
            return True
        except GitError:
            return False

    def log(self, path: Path, branch: str, since_sha: str | None = None) -> bytes:
        revision_range = f"{since_sha}..{branch}" if since_sha else branch
        return self._run(
            [
                "-C",
                str(path),
                "-c",
                "core.quotePath=false",
                "log",
                revision_range,
                "--no-merges",
                "--numstat",
                "--date=iso-strict",
                "--pretty=format:%x1e%H%x1f%an%x1f%ae%x1f%aI%x1f%s",
            ]
        )

    def ls_remote(self, url: str) -> str:
        out = self._run(["ls-remote", "--symref", url, "HEAD"], timeout=60)
        return out.decode("utf-8", "replace")


class Collector:
    def __init__(self, config: dict, db: Database, tz):
        self.config = config
        self.db = db
        self.tz = tz
        self.client = SVNClient(config)
        self.git = GitClient(config)
        self.git_root = BASE_DIR / "data" / "git"
        self.collect_cfg = config.get("collect") or {}
        self.line_cfg = self.collect_cfg.get("line_stats") or {}
        self.exclude_paths = [str(p).lower() for p in (self.line_cfg.get("exclude_paths") or [])]
        self.exclude_exts = [str(p).lower() for p in (self.line_cfg.get("exclude_extensions") or [])]
        self.use_svn_ignores = bool(self.line_cfg.get("use_svn_ignores", True))
        self.ignore_cache_minutes = max(1, int(self.line_cfg.get("ignore_cache_minutes") or 60))
        self._ignore_cache: dict[str, tuple[float, IgnoreRules | None, float]] = {}
        self._ignore_lock = threading.Lock()
        self.status = {
            "running": False,
            "phase": "idle",
            "message": "等待采集",
            "current_repo": "",
            "metadata_total": 0,
            "metadata_done": 0,
            "lines_total": 0,
            "lines_done": 0,
            "lines_failed": 0,
            "last_finished": None,
            "last_error": None,
        }
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------- 状态 ----------
    def _update(self, **kwargs) -> None:
        with self._lock:
            self.status.update(kwargs)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.status)

    def _now(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S")

    # ---------- 线程控制 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="svn-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def request_refresh(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        interval = max(1, int(self.collect_cfg.get("interval_minutes") or 60))
        while not self._stop.is_set():
            try:
                self.run_cycle()
            except Exception as exc:  # 单轮失败不退出线程
                self._update(
                    running=False,
                    phase="error",
                    message=f"采集异常：{exc}",
                    last_error=str(exc),
                    last_finished=self._now(),
                )
            self._wake.wait(interval * 60)
            self._wake.clear()

    def run_cycle(self) -> None:
        if self._stop.is_set():
            self._update(running=False, phase="idle", message="采集已停止")
            return
        self._update(running=True, phase="metadata", last_error=None, message="开始采集")
        if self.collect_cfg.get("metadata", True):
            self.collect_metadata()
        if self.line_cfg.get("enabled", True):
            self.backfill_lines()
        self._update(
            running=False,
            phase="idle",
            current_repo="",
            message="采集完成",
            last_finished=self._now(),
        )

    # ---------- 元数据 ----------
    def collect_metadata(self) -> None:
        repos = self.db.list_repos(enabled_only=True)
        self._update(
            phase="metadata",
            metadata_total=len(repos),
            metadata_done=0,
            message="采集提交元数据",
        )
        errors: list[str] = []
        for index, repo in enumerate(repos, start=1):
            if self._stop.is_set():
                return
            name = repo["name"]
            self._update(current_repo=name, message=f"读取 {name} 的提交记录")
            try:
                if (repo.get("provider") or "svn").lower() == "github":
                    self._collect_github_repo(repo)
                else:
                    self._collect_svn_repo(repo)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
                self._update(last_error="; ".join(errors))
            self._update(metadata_done=index)
        if errors:
            self._update(message=f"元数据采集完成，{len(errors)} 个仓库失败")

    def _collect_svn_repo(self, repo: dict) -> None:
        name = repo["name"]
        url = repo["url"]
        row = self.db.upsert_repo(name, url)
        last_rev = int(row.get("last_rev") or 0)
        head = self.client.head_rev(url)
        new_last = last_rev
        if head > last_rev:
            root = self.client.log_xml(url, last_rev + 1)
            entries = self._parse_log(root)
            if entries:
                self.db.save_revisions(row["id"], entries)
                new_last = max(item["rev"] for item in entries)
            self._update(message=f"{name} 新增 {len(entries)} 个提交")
        self.db.set_repo_state(row["id"], new_last, self._now())

    def _collect_github_repo(self, repo: dict) -> None:
        repo_id = int(repo["id"])
        name = repo["name"]
        local_path = self.git.existing_repo_path(repo["url"])
        if local_path:
            git_dir = local_path
            self._update(message=f"同步本地 Git 仓库 {name}")
        else:
            git_dir = self.git_root / f"{repo_id}.git"
            self._update(message=f"同步 GitHub 仓库 {name}")
            self.git.ensure_repo(repo["url"], git_dir)
        try:
            branch = self.git.resolve_branch(git_dir, repo.get("branch"))
            head_sha = self.git.head_sha(git_dir, branch)
        except GitError as exc:
            message = str(exc)
            if "does not have any commits" in message or "unknown revision" in message or "not a git repository" in message:
                self.db.save_github_revisions(
                    repo_id, [], int(repo.get("last_rev") or 0), None, self._now()
                )
                self._update(message=f"{name} 暂无有效提交")
                return
            raise
        last_sha = repo.get("last_external_id")
        since = last_sha if last_sha and self.git.has_commit(git_dir, last_sha) else None
        if since is None and self.db.revision_count(repo_id) > 0:
            self.db.purge_revisions(repo_id)
        raw = self.git.log(git_dir, branch, since)
        entries = self._parse_git_log(raw, branch, self.db.max_rev(repo_id))
        last_rev = max((item["rev"] for item in entries), default=self.db.max_rev(repo_id))
        self.db.save_github_revisions(repo_id, entries, last_rev, head_sha, self._now())
        self._update(message=f"{name} 新增 {len(entries)} 个 GitHub 提交")

    def _parse_git_log(self, raw: bytes, branch: str, max_rev: int) -> list[dict]:
        text = raw.decode("utf-8", "replace")
        entries: list[dict] = []
        for record in text.split("\x1e"):
            if not record.strip():
                continue
            lines = record.splitlines()
            header = lines[0].split("\x1f")
            if len(header) < 5:
                continue
            sha, author, email, date_raw, subject = header[:5]
            added = 0
            deleted = 0
            paths: list[str] = []
            for line in lines[1:]:
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                added_raw, deleted_raw, path = parts[0], parts[1], "\t".join(parts[2:]).strip()
                if not path or should_exclude(path, self.exclude_paths, self.exclude_exts):
                    continue
                try:
                    added_value = int(added_raw)
                    deleted_value = int(deleted_raw)
                except ValueError:
                    continue
                added += added_value
                deleted += deleted_value
                paths.append(path)
            dir_counter = Counter(detect_top_dir(path) for path in paths)
            entries.append(
                {
                    "external_id": sha,
                    "author": author or email or "(未知)",
                    "date": parse_local_date(date_raw, self.tz),
                    "message": repair_mojibake(subject),
                    "files_changed": len(paths),
                    "branch": branch,
                    "top_dir": dir_counter.most_common(1)[0][0] if dir_counter else "(根目录)",
                    "added_lines": added,
                    "deleted_lines": deleted,
                    "paths": paths,
                }
            )
        entries.sort(key=lambda item: item["date"])
        for index, item in enumerate(entries):
            item["rev"] = max_rev + index + 1
        return entries

    def _parse_log(self, root: ET.Element) -> list[dict]:
        entries: list[dict] = []
        for node in root.findall("logentry"):
            rev = int(node.get("revision"))
            author = (node.findtext("author") or "").strip() or "(未知)"
            date_raw = (node.findtext("date") or "").strip()
            message = repair_mojibake((node.findtext("msg") or "").strip())
            paths: list[dict] = []
            branch_counter: Counter = Counter()
            dir_counter: Counter = Counter()
            files_changed = 0
            for path_node in node.findall("paths/path"):
                path = (path_node.text or "").strip()
                if not path:
                    continue
                kind = path_node.get("kind") or ""
                branch = detect_branch(path)
                top_dir = detect_top_dir(path)
                paths.append(
                    {
                        "path": path,
                        "action": path_node.get("action") or "",
                        "kind": kind,
                        "branch": branch,
                        "top_dir": top_dir,
                    }
                )
                branch_counter[branch] += 1
                dir_counter[top_dir] += 1
                if kind != "dir":
                    files_changed += 1
            entries.append(
                {
                    "rev": rev,
                    "author": author,
                    "date": parse_local_date(date_raw, self.tz),
                    "message": message,
                    "files_changed": files_changed,
                    "branch": branch_counter.most_common(1)[0][0] if branch_counter else "主干",
                    "top_dir": dir_counter.most_common(1)[0][0] if dir_counter else "(根目录)",
                    "paths": paths,
                }
            )
        entries.sort(key=lambda item: item["rev"])
        return entries

    # ---------- 增删行 ----------
    def backfill_lines(self, limit: int | None = None) -> None:
        concurrency = max(1, int(self.line_cfg.get("concurrency") or 4))
        max_retries = max(1, int(self.line_cfg.get("max_retries") or 3))
        coverage = self.db.line_coverage()
        self._update(
            phase="lines",
            lines_total=coverage["total"],
            lines_done=coverage["done"],
            lines_failed=coverage["failed"],
            message="统计增删行",
        )
        processed = 0
        while not self._stop.is_set():
            rows = self.db.pending_revisions(concurrency * 2, max_retries)
            if not rows:
                break
            if limit is not None:
                remaining = limit - processed
                if remaining <= 0:
                    break
                rows = rows[:remaining]
            # 提前读取本批涉及仓库的忽略属性，避免并发线程重复请求
            if self.use_svn_ignores:
                for url in {row["url"] for row in rows}:
                    with self._ignore_lock:
                        cached = self._ignore_cache.get(url)
                    if not (cached and time.time() < cached[0] + cached[2]):
                        self._update(message="读取仓库忽略属性")
                    self._ignore_rules_for(url)
                self._update(message="统计增删行")
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = {pool.submit(self._diff_one, row): row for row in rows}
                for future in as_completed(futures):
                    row = futures[future]
                    try:
                        added, deleted, error = future.result()
                    except Exception as exc:
                        added, deleted, error = None, None, str(exc)
                    if error:
                        self.db.set_line_result(
                            row["repo_id"], row["rev"], None, None, "failed", error, retry_inc=1
                        )
                    else:
                        self.db.set_line_result(
                            row["repo_id"], row["rev"], added, deleted, "done", None, retry_inc=0
                        )
                    processed += 1
            coverage = self.db.line_coverage()
            self._update(
                lines_total=coverage["total"],
                lines_done=coverage["done"],
                lines_failed=coverage["failed"],
                message=f"增删行统计 {coverage['done']}/{coverage['total']}",
            )
        coverage = self.db.line_coverage()
        self._update(
            lines_total=coverage["total"],
            lines_done=coverage["done"],
            lines_failed=coverage["failed"],
            message=f"增删行统计 {coverage['done']}/{coverage['total']}",
        )

    def reset_git_clone(self, repo_id: int) -> None:
        path = self.git_root / f"{repo_id}.git"
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)

    def source_for(self, url: str) -> str:
        """属性读取优先使用配置的本地工作副本，路径不存在时回退到仓库 URL。"""
        repo = self.db.get_repo(url=url)
        working_copy = (repo or {}).get("working_copy")
        if working_copy:
            path = Path(str(working_copy)).expanduser()
            if path.exists():
                return str(path)
        return url

    def _ignore_rules_for(self, url: str) -> IgnoreRules | None:
        if not self.use_svn_ignores:
            return None
        now = time.time()
        ttl = self.ignore_cache_minutes * 60
        with self._ignore_lock:
            cached = self._ignore_cache.get(url)
        if cached and now < cached[0] + cached[2]:
            return cached[1]

        # 进程重启后优先复用数据库里的缓存，避免重复遍历整个仓库属性
        cache_key = f"ignore_rules:{url}"
        try:
            raw = self.db.get_meta(cache_key)
            if raw:
                payload = json.loads(raw)
                if now - float(payload.get("fetched_at") or 0) < ttl:
                    rules = IgnoreRules.from_dict(payload.get("rules") or {})
                    with self._ignore_lock:
                        self._ignore_cache[url] = (now, rules, ttl)
                    return rules
        except Exception:
            pass

        try:
            rules = self.client.read_ignore_rules(url)
            cache_ttl = ttl
            try:
                self.db.set_meta(
                    cache_key,
                    json.dumps(
                        {"fetched_at": now, "rules": rules.to_dict()}, ensure_ascii=False
                    ),
                )
            except Exception:
                pass
        except Exception:
            rules = None
            cache_ttl = 300
        with self._ignore_lock:
            self._ignore_cache[url] = (now, rules, cache_ttl)
        return rules

    def _diff_one(self, row: dict) -> tuple[int | None, int | None, str | None]:
        try:
            added, deleted = self.client.diff_line_stats(
                row["url"],
                row["rev"],
                self.exclude_paths,
                self.exclude_exts,
                self._ignore_rules_for(row["url"]),
            )
            return added, deleted, None
        except Exception as exc:
            return None, None, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="SVN 统计采集器")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--init", action="store_true", help="只采集提交元数据")
    parser.add_argument("--lines", action="store_true", help="只回填增删行")
    parser.add_argument("--limit", type=int, default=None, help="本次最多处理的版本数，用于试跑")
    parser.add_argument(
        "--refresh-ignores",
        action="store_true",
        help="清除忽略属性缓存，下次采集重新读取各仓库的 svn:ignore / svn:global-ignores",
    )
    parser.add_argument(
        "--reset-lines",
        action="store_true",
        help="重置所有提交的增删行统计，下次采集按当前忽略规则重新计算",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    tz = make_timezone(config)
    db = Database()
    db.init()
    bootstrap_repositories(db, config)
    if args.refresh_ignores:
        db.clear_meta_prefix("ignore_rules:")
        db.clear_meta_prefix("repo_properties:")
        print("已清除忽略属性和属性页面缓存，下次采集/打开属性页面会重新读取。")
        return 0
    if args.reset_lines:
        count = db.reset_line_stats()
        print(f"已重置 {count} 个提交的增删行统计，启动 app.py 后会自动重新计算。")
        if not args.lines and not args.init:
            return 0
    collector = Collector(config, db, tz)

    started = time.time()
    try:
        if args.init:
            collector.collect_metadata()
        elif args.lines:
            collector.backfill_lines(limit=args.limit)
        else:
            collector.collect_metadata()
            collector.backfill_lines(limit=args.limit)
    except KeyboardInterrupt:
        print("\n已中断，进度已保存，下次运行会继续。")
        return 130

    coverage = db.line_coverage()
    print(
        f"完成，用时 {time.time() - started:.1f} 秒；"
        f"提交总数 {coverage['total']}，增删行已统计 {coverage['done']}，失败 {coverage['failed']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
