"""SVN 统计看板 Web 服务。"""

from __future__ import annotations

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import csv
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from xml.etree import ElementTree as ET

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

from collector import (
    Collector,
    Database,
    bootstrap_repositories,
    load_config,
    make_timezone,
)
from textutil import repair_mojibake
from ai_personal import (
    AIError,
    chat_completion,
    load_ai_settings,
    save_ai_settings,
    settings_for_client,
)

BASE_JOIN = "FROM revisions v JOIN repositories r ON r.id = v.repo_id"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def asset_url(filename: str) -> str:
    """静态资源版本号，避免浏览器继续使用旧 JS/CSS。"""
    try:
        version = int((STATIC_DIR / filename).stat().st_mtime)
    except OSError:
        version = 1
    return f"/static/{filename}?v={version}"


def resolve_range(preset: str, start_raw: str | None, end_raw: str | None, tz):
    """把快捷时间范围转换成起止日期（本地时区，含首尾）。"""
    today = datetime.now(tz).date()
    start: date | None
    end: date | None = today
    if preset == "today":
        start = today
    elif preset == "week":
        start = today - timedelta(days=today.weekday())
    elif preset == "lastweek":
        start = today - timedelta(days=today.weekday() + 7)
        end = start + timedelta(days=6)
    elif preset == "month":
        start = today.replace(day=1)
    elif preset == "lastmonth":
        last_month_end = today.replace(day=1) - timedelta(days=1)
        start = last_month_end.replace(day=1)
        end = last_month_end
    elif preset == "30d":
        start = today - timedelta(days=29)
    elif preset == "90d":
        start = today - timedelta(days=89)
    elif preset == "quarter":
        quarter_month = (today.month - 1) // 3 * 3 + 1
        start = today.replace(month=quarter_month, day=1)
    elif preset == "year":
        start = today.replace(month=1, day=1)
    elif preset == "custom":
        try:
            start = date.fromisoformat(start_raw) if start_raw else today - timedelta(days=29)
            end = date.fromisoformat(end_raw) if end_raw else today
        except ValueError:
            start = today - timedelta(days=29)
    else:  # all
        start = None
        end = None
    return (start.isoformat() if start else None, end.isoformat() if end else None)


def _is_local_request() -> bool:
    """个人 AI 功能只允许本机访问，代理转发时以真实来源为准。"""
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    real_ip = (request.headers.get("X-Real-IP") or "").strip()
    addr = forwarded or real_ip or (request.remote_addr or "")
    return addr in ("127.0.0.1", "::1")


def build_filters(tz, scope_only=False):
    args = request.args
    conditions: list[str] = []
    params: list = []

    repos = [name for name in args.getlist("repo") if name]
    if repos:
        conditions.append("r.name IN (%s)" % ",".join(["?"] * len(repos)))
        params.extend(repos)

    provider = (args.get("provider") or "").strip().lower()
    if provider in ("svn", "github"):
        conditions.append("r.provider = ?")
        params.append(provider)

    if scope_only:
        where = " AND ".join(conditions) if conditions else "1=1"
        return where, params, {"preset": "all", "start": None, "end": None, "month": ""}

    author = (args.get("author") or "").strip()
    if author and author != "all":
        conditions.append("v.author = ?")
        params.append(author)

    branch = (args.get("branch") or "").strip()
    if branch and branch != "all":
        conditions.append("v.branch = ?")
        params.append(branch)

    top_dir = (args.get("dir") or "").strip()
    if top_dir and top_dir != "all":
        conditions.append("v.top_dir = ?")
        params.append(top_dir)

    preset = args.get("range") or "all"
    start, end = resolve_range(preset, args.get("start"), args.get("end"), tz)
    if start:
        conditions.append("date(v.commit_date) >= date(?)")
        params.append(start)
    if end:
        conditions.append("date(v.commit_date) <= date(?)")
        params.append(end)

    month = (args.get("month") or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", month):
        conditions.append("substr(v.commit_date, 1, 7) = ?")
        params.append(month)

    keyword = (args.get("q") or "").strip()
    if keyword:
        conditions.append(
            "(v.message LIKE ? OR v.author LIKE ? OR r.name LIKE ? OR CAST(v.rev AS TEXT) LIKE ?)"
        )
        params.extend([f"%{keyword}%"] * 4)

    where = " AND ".join(conditions) if conditions else "1=1"
    range_info = {"preset": preset, "start": start, "end": end, "month": month}
    return where, params, range_info


DISCOVER_SKIP_DIRS = {
    ".git",
    ".svn",
    ".hg",
    "node_modules",
    "target",
    "dist",
    "build",
    ".venv",
    "venv",
    "__pycache__",
    ".idea",
    ".vscode",
}


def _run_command(cmd: list[str], cwd: Path, timeout: int = 15) -> str | None:
    """执行本地命令并返回标准输出，失败时返回 None。"""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip()


def _path_key(value: str | None) -> str:
    return (value or "").replace("\\", "/").rstrip("/").lower()


def _svn_info(directory: Path) -> tuple[str | None, int | None]:
    """一次 svn info 读取工作副本 URL 和版本号。"""
    raw = _run_command(["svn", "info", "--xml"], directory)
    if not raw:
        return None, None
    try:
        entry = ET.fromstring(raw.encode("utf-8")).find("entry")
    except (ET.ParseError, ValueError):
        return None, None
    if entry is None:
        return None, None
    url = entry.findtext("url")
    rev_raw = entry.get("revision")
    return url, int(rev_raw) if rev_raw and rev_raw.isdigit() else None


def _resolve_dir(value: str | None) -> str | None:
    if not value:
        return None
    try:
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.is_dir():
            return None
        return str(path.resolve())
    except OSError:
        return None


def _discover_roots(
    config: dict, repos: list[dict], stored_roots: list[str] | None = None
) -> list[str]:
    """扫描目录优先级：页面保存 > 配置文件 > 已配置仓库的上级目录。"""
    roots: list[str] = []
    seen: set[str] = set()

    def add(value: str | None) -> None:
        resolved = _resolve_dir(value)
        if not resolved:
            return
        key = _path_key(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)

    custom_roots = stored_roots or []
    if custom_roots:
        for root in custom_roots:
            add(str(root))
    else:
        discover_cfg = config.get("discover") or {}
        configured_roots = discover_cfg.get("roots") or []
        if isinstance(configured_roots, str):
            configured_roots = [configured_roots]
        for root in configured_roots:
            add(str(root))

    if not roots:
        for repo in repos:
            if repo.get("working_copy"):
                add(str(Path(repo["working_copy"]).expanduser().parent))
            url = (repo.get("url") or "").strip()
            if (
                repo.get("provider") == "github"
                and url
                and "://" not in url
                and not url.startswith("git@")
            ):
                add(str(Path(url).expanduser().parent))
    return roots


def _stored_discover_roots(db: Database) -> list[str]:
    raw = db.get_meta("discover_roots")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item).strip()]


def _discover_depth(config: dict, db: Database) -> int:
    raw = db.get_meta("discover_max_depth")
    if raw is None:
        raw = (config.get("discover") or {}).get("max_depth", 3)
    try:
        depth = int(raw)
    except (TypeError, ValueError):
        depth = 3
    return max(0, min(depth, 6))


def repair_stored_messages(db: Database) -> None:
    """一次性修复历史提交信息里的乱码，并写入标记避免重复扫描。"""
    key = "mojibake_repair_v1"
    if db.get_meta(key):
        return
    with closing(db.connect()) as conn:
        rows = conn.execute(
            "SELECT repo_id, rev, message FROM revisions "
            "WHERE message IS NOT NULL AND message <> ''"
        ).fetchall()
        updates = []
        for row in rows:
            fixed = repair_mojibake(row["message"])
            if fixed != row["message"]:
                updates.append((fixed, row["repo_id"], row["rev"]))
        if updates:
            conn.executemany(
                "UPDATE revisions SET message=? WHERE repo_id=? AND rev=?", updates
            )
            conn.commit()
    db.set_meta(key, "1")


def _fs_roots() -> list[dict]:
    """返回可浏览的根目录：Windows 为各盘符，其他系统为 / 和主目录。"""
    roots: list[dict] = []
    seen: set[str] = set()

    def add(name: str, path: str | Path) -> None:
        key = _path_key(str(path))
        if key in seen:
            return
        seen.add(key)
        roots.append({"name": name, "path": str(path)})

    if os.name == "nt":
        try:
            drives = list(os.listdrives())
        except AttributeError:
            drives = [
                f"{letter}:\\"
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                if Path(f"{letter}:\\").exists()
            ]
        for drive in drives:
            add(drive.rstrip("\\"), drive)
    else:
        add("/", "/")

    home = Path.home()
    if home.is_dir():
        add("主目录", home)
    return roots


_PICK_DIR_LOCK = threading.Lock()
_PICK_HELPER_GUARD = threading.Lock()
_pick_helper: subprocess.Popen | None = None

_PICK_HELPER_SCRIPT = """
import json
import os
import sys
import tkinter as tk
from tkinter import filedialog

root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)

while True:
    line = sys.stdin.readline()
    if not line:
        break
    try:
        payload = json.loads(line)
    except Exception:
        payload = {}
    initial = payload.get("initial") or ""
    kwargs = {"title": "选择目录", "parent": root}
    if initial and os.path.isdir(initial):
        kwargs["initialdir"] = initial
    try:
        path = filedialog.askdirectory(**kwargs)
    except Exception:
        path = ""
    print(json.dumps({"path": path or ""}), flush=True)

root.destroy()
"""


def _start_pick_helper() -> subprocess.Popen | None:
    """启动常驻的目录选择进程，避免每次点击都重新加载 tkinter。"""
    global _pick_helper
    with _PICK_HELPER_GUARD:
        if _pick_helper is not None and _pick_helper.poll() is None:
            return _pick_helper
        if os.name != "nt":
            _pick_helper = None
            return None
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", _PICK_HELPER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                env=env,
                creationflags=flags,
            )
        except OSError:
            _pick_helper = None
            return None
        _pick_helper = proc
        return proc


def _reset_pick_helper() -> None:
    global _pick_helper
    with _PICK_HELPER_GUARD:
        proc, _pick_helper = _pick_helper, None
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def warm_pick_helper() -> None:
    """打开仓库配置页时预热，保证首次点击也能立即弹出。"""
    if os.name == "nt":
        _start_pick_helper()


def pick_native_directory(initial: str = "") -> str | None:
    """在运行服务的本机弹出系统目录选择窗口，取消时返回 None。"""
    if os.name != "nt":
        raise RuntimeError("当前系统不支持系统目录选择窗口")
    if not _PICK_DIR_LOCK.acquire(blocking=False):
        raise RuntimeError("已有目录选择窗口正在打开，请先完成或关闭")
    try:
        proc = _start_pick_helper()
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("无法打开系统目录选择窗口")
        try:
            proc.stdin.write(json.dumps({"initial": initial}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
        except (BrokenPipeError, OSError):
            line = ""
        if not line:
            _reset_pick_helper()
            raise RuntimeError("系统目录选择窗口不可用，请重试")
        try:
            data = json.loads(line)
        except ValueError:
            _reset_pick_helper()
            raise RuntimeError("系统目录选择窗口返回异常")
        return str(data.get("path") or "").strip() or None
    finally:
        _PICK_DIR_LOCK.release()


def discover_local_repos(
    config: dict,
    db: Database,
    request_roots: list[str] | None = None,
    request_depth: int | None = None,
) -> dict:
    """扫描本机目录，返回发现的 SVN 工作副本和 Git 仓库。"""
    repos = db.list_repos()
    stored_roots = _stored_discover_roots(db)
    invalid_roots: list[str] = []
    if request_roots is not None:
        requested = [str(item).strip() for item in request_roots if str(item).strip()]
        valid_roots: list[str] = []
        seen_roots: set[str] = set()
        for item in requested:
            resolved = _resolve_dir(item)
            if resolved:
                key = _path_key(resolved)
                if key not in seen_roots:
                    seen_roots.add(key)
                    valid_roots.append(resolved)
            else:
                invalid_roots.append(item)
        if valid_roots:
            db.set_meta("discover_roots", json.dumps(valid_roots, ensure_ascii=False))
            stored_roots = valid_roots
        elif not requested:
            db.delete_meta("discover_roots")
            stored_roots = []
    roots = _discover_roots(config, repos, stored_roots)
    if request_depth is not None:
        try:
            depth = int(request_depth)
        except (TypeError, ValueError):
            depth = _discover_depth(config, db)
        max_depth = max(0, min(depth, 6))
        db.set_meta("discover_max_depth", str(max_depth))
    else:
        max_depth = _discover_depth(config, db)
    app_key = _path_key(str(Path(__file__).resolve().parent))

    existing_urls: set[str] = set()
    existing_paths: set[str] = set()
    used_names: set[str] = set()
    for repo in repos:
        url = (repo.get("url") or "").strip().rstrip("/")
        if url and ("://" in url or url.startswith("git@")):
            existing_urls.add(url.lower())
        if repo.get("working_copy"):
            existing_paths.add(_path_key(repo["working_copy"]))
        if repo.get("provider") == "github" and url and "://" not in url and not url.startswith("git@"):
            existing_paths.add(_path_key(url))
        used_names.add((repo.get("name") or "").lower())

    candidates: list[tuple[str, Path, str, str]] = []
    discovered: set[str] = set()
    visited = 0
    truncated = False

    def scan(directory: Path, depth: int) -> None:
        nonlocal visited, truncated
        if truncated:
            return
        try:
            resolved = str(directory.resolve())
        except OSError:
            return
        key = _path_key(resolved)
        if key in discovered:
            return
        discovered.add(key)
        visited += 1
        if visited > 20000:
            truncated = True
            return

        try:
            is_svn = (directory / ".svn").is_dir()
            git_marker = directory / ".git"
            is_git = git_marker.is_dir() or git_marker.is_file()
        except OSError:
            return

        if is_svn:
            candidates.append(("svn", directory, resolved, key))
            return

        if is_git:
            candidates.append(("github", directory, resolved, key))
            return

        if depth >= max_depth:
            return
        try:
            with os.scandir(directory) as entries:
                children = sorted(entries, key=lambda entry: entry.name.lower())
        except OSError:
            return
        for entry in children:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = entry.name
            if name.startswith(".") or name.lower() in DISCOVER_SKIP_DIRS:
                continue
            child = Path(entry.path)
            if _path_key(str(child)) == app_key:
                continue
            scan(child, depth + 1)

    for root in roots:
        scan(Path(root), 0)

    def build_item(candidate: tuple[str, Path, str, str]) -> dict:
        provider, directory, resolved, key = candidate
        if provider == "svn":
            url, rev = _svn_info(directory)
            return {
                "key": f"svn:{key}",
                "name": directory.name or "repository",
                "dir_name": directory.name or "repository",
                "provider": "svn",
                "url": url or "",
                "working_copy": resolved,
                "branch": None,
                "path": resolved,
                "last_rev": rev,
                "exists": False,
                "existing_name": None,
                "error": None if url else "无法读取 SVN 地址（svn info 失败）",
            }
        url = _run_command(["git", "-C", resolved, "remote", "get-url", "origin"], directory)
        branch = _run_command(
            ["git", "-C", resolved, "rev-parse", "--abbrev-ref", "HEAD"], directory
        )
        if branch == "HEAD":
            branch = ""
        return {
            "key": f"github:{key}",
            "name": directory.name or "repository",
            "dir_name": directory.name or "repository",
            "provider": "github",
            "url": (url or "").rstrip("/") or resolved,
            "working_copy": None,
            "branch": branch or None,
            "path": resolved,
            "last_rev": None,
            "exists": False,
            "existing_name": None,
            "error": None,
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(build_item, candidates))

    # 同一个仓库的多个工作副本只保留一个（优先保留先扫描到的路径）
    unique_items: list[dict] = []
    seen_repo_keys: set[str] = set()
    for item in items:
        url_key = (item["url"] or "").strip().rstrip("/").lower()
        if url_key and ("://" in url_key or url_key.startswith("git@")):
            dedupe_key = f"url:{url_key}"
        else:
            dedupe_key = f"path:{_path_key(item['path'])}"
        if dedupe_key in seen_repo_keys:
            continue
        seen_repo_keys.add(dedupe_key)
        unique_items.append(item)
    items = unique_items

    for item in items:
        url_key = (item["url"] or "").strip().rstrip("/").lower()
        path_key = _path_key(item["path"])
        match = None
        if url_key and url_key in existing_urls:
            match = next(
                (
                    repo
                    for repo in repos
                    if (repo.get("url") or "").strip().rstrip("/").lower() == url_key
                ),
                None,
            )
        if match is None and path_key in existing_paths:
            match = next(
                (
                    repo
                    for repo in repos
                    if _path_key(repo.get("working_copy")) == path_key
                    or _path_key(repo.get("url")) == path_key
                ),
                None,
            )
        if match:
            item["exists"] = True
            item["existing_name"] = match.get("name")
            item["name"] = match.get("name") or item["name"]
        else:
            base = item["dir_name"]
            name = base
            index = 2
            while name.lower() in used_names:
                name = f"{base}-{index}"
                index += 1
            item["name"] = name
            used_names.add(name.lower())

    items.sort(key=lambda item: (item["provider"] != "svn", item["name"].lower()))
    return {
        "items": items,
        "roots": roots,
        "invalid_roots": invalid_roots,
        "max_depth": max_depth,
        "scanned": visited,
        "truncated": truncated,
    }


def _csv_safe(value):
    """避免 CSV 公式注入，同时保持数字原样。"""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_response(filename: str, header: list[str], rows):
    """流式返回带 UTF-8 BOM 的 CSV，Excel 可直接打开中文。"""

    def generate():
        buffer = io.StringIO()
        buffer.write("\ufeff")
        writer = csv.writer(buffer)
        writer.writerow(header)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        for row in rows:
            writer.writerow([_csv_safe(value) for value in row])
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

    return Response(
        stream_with_context(generate()),
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


COMMIT_EXPORT_HEADER = [
    "仓库",
    "类型",
    "版本/提交",
    "作者",
    "提交时间",
    "分支",
    "目录",
    "文件数",
    "新增行",
    "删除行",
    "统计状态",
    "提交说明",
]
AUTHOR_EXPORT_HEADER = [
    "作者",
    "总提交数",
    "新增行",
    "删除行",
    "影响行数",
    "变更文件",
    "活跃天数",
    "最近提交",
]
AUTHOR_REPO_EXPORT_HEADER = [
    "作者",
    "项目",
    "提交数",
    "新增行",
    "删除行",
    "影响行数",
    "活跃天数",
    "最近提交",
]


def commit_export_rows(db: Database, where: str, params: list):
    def rows():
        with closing(db.connect()) as conn:
            cursor = conn.execute(
                f"""
                SELECT r.name AS repo,
                       r.provider AS provider,
                       v.rev AS rev,
                       v.external_id AS external_id,
                       v.author AS author,
                       v.commit_date AS date,
                       v.branch AS branch,
                       v.top_dir AS top_dir,
                       v.files_changed AS files,
                       v.added_lines AS added,
                       v.deleted_lines AS deleted,
                       v.line_status AS line_status,
                       v.message AS message
                {BASE_JOIN}
                WHERE {where}
                ORDER BY v.commit_date DESC, v.rev DESC
                """,
                params,
            )
            for row in cursor:
                provider = "Git" if row["provider"] == "github" else "SVN"
                version = (
                    row["external_id"]
                    if row["provider"] == "github" and row["external_id"]
                    else f"r{row['rev']}"
                )
                status = {
                    "done": "已统计",
                    "pending": "待统计",
                    "failed": "失败",
                }.get(row["line_status"], row["line_status"] or "")
                yield [
                    row["repo"],
                    provider,
                    version,
                    row["author"] or "",
                    row["date"] or "",
                    row["branch"] or "",
                    row["top_dir"] or "",
                    row["files"] or 0,
                    "" if row["added"] is None else row["added"],
                    "" if row["deleted"] is None else row["deleted"],
                    status,
                    repair_mojibake(row["message"] or ""),
                ]

    return rows()


def author_export_rows(db: Database, where: str, params: list):
    def rows():
        with closing(db.connect()) as conn:
            cursor = conn.execute(
                f"""
                SELECT v.author AS author,
                       COUNT(*) AS commits,
                       COALESCE(SUM(v.added_lines), 0) AS added,
                       COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                       COALESCE(SUM(v.added_lines), 0)
                           + COALESCE(SUM(v.deleted_lines), 0) AS total,
                       COALESCE(SUM(v.files_changed), 0) AS files,
                       COUNT(DISTINCT date(v.commit_date)) AS active_days,
                       MAX(v.commit_date) AS last_date
                {BASE_JOIN}
                WHERE {where}
                GROUP BY v.author
                ORDER BY commits DESC, total DESC
                """,
                params,
            )
            for row in cursor:
                yield [
                    row["author"] or "",
                    row["commits"],
                    row["added"],
                    row["deleted"],
                    row["total"],
                    row["files"],
                    row["active_days"],
                    row["last_date"] or "",
                ]

    return rows()


def author_repo_export_rows(db: Database, where: str, params: list):
    def rows():
        with closing(db.connect()) as conn:
            cursor = conn.execute(
                f"""
                SELECT v.author AS author,
                       r.name AS repo,
                       COUNT(*) AS commits,
                       COALESCE(SUM(v.added_lines), 0) AS added,
                       COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                       COALESCE(SUM(v.added_lines), 0)
                           + COALESCE(SUM(v.deleted_lines), 0) AS total,
                       COUNT(DISTINCT date(v.commit_date)) AS active_days,
                       MAX(v.commit_date) AS last_date
                {BASE_JOIN}
                WHERE {where}
                GROUP BY v.author, r.name
                ORDER BY v.author, commits DESC, repo
                """,
                params,
            )
            for row in cursor:
                yield [
                    row["author"] or "",
                    row["repo"],
                    row["commits"],
                    row["added"],
                    row["deleted"],
                    row["total"],
                    row["active_days"],
                    row["last_date"] or "",
                ]

    return rows()


def _text_width(value) -> int:
    text = str(value or "")
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _write_sheet(sheet, header: list[str], rows, wrap_column: int | None = None) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet.append(header)
    widths = [_text_width(item) for item in header]
    row_index = 1
    for row in rows:
        row_index += 1
        values = [_csv_safe(value) for value in row]
        sheet.append(values)
        for index, value in enumerate(values):
            width = _text_width(value)
            if width > widths[index]:
                widths[index] = width
        if wrap_column and len(values) >= wrap_column:
            text = str(values[wrap_column - 1] or "")
            if text:
                lines = max(1, (_text_width(text) + 54) // 55) + text.count("\n")
                sheet.row_dimensions[row_index].height = min(15 * lines, 90)

    header_fill = PatternFill("solid", fgColor="EEF2FF")
    header_font = Font(bold=True, color="1F2937")
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for index, width in enumerate(widths, start=1):
        if wrap_column and index == wrap_column:
            width = min(max(width + 2, 30), 60)
        else:
            width = min(max(width + 2, 12), 45)
        sheet.column_dimensions[get_column_letter(index)].width = width

    if wrap_column:
        for row_cells in sheet.iter_rows(min_row=2):
            if len(row_cells) >= wrap_column:
                row_cells[wrap_column - 1].alignment = Alignment(vertical="top", wrap_text=True)

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def xlsx_response(
    filename: str,
    sheet_title: str,
    header: list[str],
    rows,
    wrap_column: int | None = None,
    extra_sheets: list | None = None,
):
    """生成带列宽、表头样式和冻结首行的 Excel 文件，可附加多个 sheet。"""
    from openpyxl import Workbook

    workbook = Workbook()
    _write_sheet(workbook.active, header, rows, wrap_column)
    workbook.active.title = sheet_title
    for title, sheet_header, sheet_rows in extra_sheets or []:
        _write_sheet(workbook.create_sheet(title), sheet_header, sheet_rows)

    buffer = io.BytesIO()
    workbook.save(buffer)
    return Response(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _export_filename(prefix: str, extension: str, tz, author: str | None = None) -> str:
    timestamp = datetime.now(tz).strftime("%Y%m%d-%H%M%S")
    suffix = ""
    author = (author or "").strip()
    if author and author != "all":
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", author).strip("_")[:40]
        if safe:
            suffix = f"-{safe}"
    return f"{prefix}{suffix}-{timestamp}.{extension}"


def create_app() -> Flask:
    config = load_config()
    tz = make_timezone(config)
    db = Database()
    db.init()
    repair_stored_messages(db)
    bootstrap_repositories(db, config)
    collector = Collector(config, db, tz)
    collector.start()
    warm_pick_helper()

    app = Flask(__name__)
    app.jinja_env.globals["asset_url"] = asset_url
    app.json.ensure_ascii = False
    web_cfg = config.get("web") or {}
    default_page_size = int(web_cfg.get("page_size") or 20)

    def query_all(sql: str, params: list) -> list[dict]:
        with closing(db.connect()) as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def query_one(sql: str, params: list) -> dict:
        with closing(db.connect()) as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else {}

    properties_cache_minutes = max(1, int(web_cfg.get("properties_cache_minutes") or 60))

    def get_repo_properties(name: str, refresh: bool = False) -> dict | None:
        repo = query_one(
            "SELECT name, url, last_rev, last_collected_at FROM repositories WHERE name=?",
            [name],
        )
        if not repo:
            return None
        source = collector.source_for(repo["url"])
        source_type = "working_copy" if source != repo["url"] else "url"
        now = time.time()
        ttl = properties_cache_minutes * 60
        cache_key = f"repo_properties:{source}"
        if not refresh:
            raw = db.get_meta(cache_key)
            if raw:
                try:
                    payload = json.loads(raw)
                    fetched_at = float(payload.get("fetched_at") or 0)
                    if now - fetched_at < ttl:
                        return {
                            "repo": repo,
                            "targets": payload.get("targets") or [],
                            "fetched_at": datetime.fromtimestamp(fetched_at, tz).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            ),
                            "cached": True,
                            "source": source,
                            "source_type": source_type,
                        }
                except Exception:
                    pass
        targets = collector.client.read_properties(source)
        db.set_meta(
            cache_key,
            json.dumps({"fetched_at": now, "targets": targets}, ensure_ascii=False),
        )
        return {
            "repo": repo,
            "targets": targets,
            "fetched_at": datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
            "source": source,
            "source_type": source_type,
        }

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/properties")
    def properties_page():
        return render_template("properties.html")

    @app.get("/api/repo-properties")
    def api_repo_properties():
        name = (request.args.get("repo") or "").strip()
        if not name:
            return jsonify({"error": "缺少 repo 参数"}), 400
        repo_meta = query_one("SELECT provider FROM repositories WHERE name=?", [name])
        if not repo_meta:
            return jsonify({"error": "仓库不存在"}), 404
        if repo_meta.get("provider") == "github":
            return jsonify({"error": "GitHub 仓库不支持 SVN 属性"}), 400
        try:
            data = get_repo_properties(name, request.args.get("refresh") == "1")
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        if data is None:
            return jsonify({"error": "仓库不存在"}), 404
        data["counts"] = {
            "targets": len(data["targets"]),
            "properties": sum(len(target["properties"]) for target in data["targets"]),
        }
        return jsonify(data)

    @app.route("/repos", methods=["GET"])
    def repos_page():
        warm_pick_helper()
        return render_template("repos.html")

    def clear_repo_caches(repo: dict) -> None:
        if not repo:
            return
        for source in {repo.get("url"), repo.get("working_copy")}:
            if source:
                db.delete_meta(f"repo_properties:{source}")
        if repo.get("url"):
            db.delete_meta(f"ignore_rules:{repo['url']}")

    def read_repo_form(
        existing: dict | None = None,
    ) -> tuple[str, str, str | None, int, str, str | None]:
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name", existing["name"] if existing else "")).strip()
        url = str(payload.get("url", existing["url"] if existing else "")).strip().rstrip("/")
        provider = str(
            payload.get("provider", existing.get("provider", "svn") if existing else "svn")
        ).strip().lower()
        branch_raw = payload.get("branch", existing.get("branch", "") if existing else "")
        branch = str(branch_raw or "").strip() or None
        working_copy_raw = (
            payload.get("working_copy", existing.get("working_copy") if existing else "") or ""
        )
        working_copy = str(working_copy_raw).strip() or None
        if provider == "github":
            working_copy = None
        enabled_raw = payload.get("enabled", existing.get("enabled", 1) if existing else 1)
        enabled = 1 if enabled_raw else 0
        return name, url, working_copy, enabled, provider, branch

    def validate_repo(
        name: str,
        url: str,
        working_copy: str | None,
        provider: str = "svn",
        repo_id: int | None = None,
    ) -> str | None:
        if not name:
            return "仓库名称不能为空"
        if provider not in ("svn", "github"):
            return "仓库类型不正确"
        if provider == "github":
            is_remote = (
                url.startswith("git@")
                or url.startswith("http://")
                or url.startswith("https://")
                or url.startswith("ssh://")
            )
            is_local = bool(url) and Path(url).expanduser().exists()
            if not (is_remote or is_local):
                return "GitHub / Git 仓库请填写 clone 地址或本地仓库路径"
        else:
            if not url or "://" not in url:
                return "仓库 URL 格式不正确"
            if working_copy and not Path(working_copy).expanduser().exists():
                return "工作副本路径不存在"
        same_name = db.get_repo(name=name)
        if same_name and same_name["id"] != repo_id:
            return "仓库名称已存在"
        same_url = db.get_repo(url=url)
        if same_url and same_url["id"] != repo_id:
            return "该仓库 URL 已存在"
        return None

    @app.get("/api/repos")
    def api_repos():
        return jsonify({"items": db.list_repos_with_counts()})

    @app.post("/api/repos")
    def api_create_repo():
        name, url, working_copy, enabled, provider, branch = read_repo_form()
        error = validate_repo(name, url, working_copy, provider)
        if error:
            return jsonify({"error": error}), 400
        try:
            repo_id = db.create_repo(
                name, url, working_copy, enabled, provider=provider, branch=branch
            )
        except sqlite3.IntegrityError:
            return jsonify({"error": "仓库名称已存在"}), 409
        if enabled:
            collector.request_refresh()
        return jsonify({"repo": db.get_repo(repo_id=repo_id)}), 201

    @app.get("/api/repos/discover")
    def api_discover_settings():
        repos = db.list_repos()
        stored = _stored_discover_roots(db)
        return jsonify(
            {
                "roots": _discover_roots(config, repos, stored),
                "max_depth": _discover_depth(config, db),
            }
        )

    @app.post("/api/repos/discover")
    def api_discover_repos():
        payload = request.get_json(silent=True) or {}
        request_roots = payload.get("roots")
        if request_roots is not None and not isinstance(request_roots, list):
            return jsonify({"error": "roots 必须是数组"}), 400
        request_depth = payload.get("max_depth")
        if request_depth is not None:
            try:
                request_depth = int(request_depth)
            except (TypeError, ValueError):
                return jsonify({"error": "max_depth 必须是 0-6 的整数"}), 400
            if request_depth < 0 or request_depth > 6:
                return jsonify({"error": "max_depth 必须是 0-6 的整数"}), 400
        try:
            return jsonify(discover_local_repos(config, db, request_roots, request_depth))
        except Exception as exc:
            return jsonify({"error": f"扫描本地仓库失败：{exc}"}), 500

    @app.post("/api/repos/import")
    def api_import_repos():
        payload = request.get_json(silent=True) or {}
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return jsonify({"error": "没有需要导入的仓库"}), 400
        added: list[str] = []
        skipped: list[dict] = []
        for raw in items[:200]:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            url = str(raw.get("url") or "").strip().rstrip("/")
            provider = str(raw.get("provider") or "svn").strip().lower()
            working_copy = str(raw.get("working_copy") or "").strip() or None
            branch = str(raw.get("branch") or "").strip() or None
            if provider == "github":
                working_copy = None
            error = validate_repo(name, url, working_copy, provider)
            if error:
                skipped.append({"name": name, "reason": error})
                continue
            try:
                repo_id = db.create_repo(
                    name, url, working_copy, 1, provider=provider, branch=branch
                )
            except sqlite3.IntegrityError:
                skipped.append({"name": name, "reason": "仓库名称已存在"})
                continue
            added.append(db.get_repo(repo_id=repo_id)["name"])
        if added:
            collector.request_refresh()
        return jsonify({"added": added, "skipped": skipped})

    @app.put("/api/repos/<int:repo_id>")
    def api_update_repo(repo_id: int):
        existing = db.get_repo(repo_id=repo_id)
        if not existing:
            return jsonify({"error": "仓库不存在"}), 404
        name, url, working_copy, enabled, provider, branch = read_repo_form(existing)
        error = validate_repo(name, url, working_copy, provider, repo_id)
        if error:
            return jsonify({"error": error}), 400
        source_changed = url != existing["url"] or provider != existing["provider"]
        branch_changed = provider == "github" and (branch or "") != (existing.get("branch") or "")
        if (source_changed or branch_changed) and db.revision_count(repo_id) > 0:
            return jsonify(
                {"error": "该仓库已有统计数据，不能直接修改地址、类型或分支；请新建仓库或先清理数据"}
            ), 409

        db.update_repo(
            repo_id,
            name,
            url,
            working_copy,
            enabled,
            provider=provider,
            branch=branch,
        )
        if source_changed:
            db.set_repo_last_rev(repo_id, 0)
            collector.reset_git_clone(repo_id)
        clear_repo_caches(existing)
        clear_repo_caches({"url": url, "working_copy": working_copy})
        if enabled:
            collector.request_refresh()
        return jsonify({"repo": db.get_repo(repo_id=repo_id)})

    @app.post("/api/repos/<int:repo_id>/toggle")
    def api_toggle_repo(repo_id: int):
        repo = db.get_repo(repo_id=repo_id)
        if not repo:
            return jsonify({"error": "仓库不存在"}), 404
        enabled = 0 if repo["enabled"] else 1
        db.set_repo_enabled(repo_id, enabled)
        if enabled:
            collector.request_refresh()
        return jsonify({"repo": db.get_repo(repo_id=repo_id)})

    @app.delete("/api/repos/<int:repo_id>")
    def api_delete_repo(repo_id: int):
        repo = db.get_repo(repo_id=repo_id)
        if not repo:
            return jsonify({"error": "仓库不存在"}), 404
        if request.args.get("purge") == "1":
            clear_repo_caches(repo)
            collector.reset_git_clone(repo_id)
            db.purge_repo(repo_id)
            return jsonify({"purged": True})
        db.set_repo_enabled(repo_id, 0)
        return jsonify({"disabled": True, "repo": db.get_repo(repo_id=repo_id)})

    def git_connection_info(url: str) -> dict:
        output = collector.git.ls_remote(url)
        branch = ""
        head_sha = ""
        for line in output.splitlines():
            parts = line.split()
            if line.startswith("ref: ") and len(parts) >= 2:
                branch = parts[1].replace("refs/heads/", "")
            elif len(parts) >= 2 and parts[1] == "HEAD":
                head_sha = parts[0]
        return {"provider": "github", "branch": branch, "head_sha": head_sha}

    @app.post("/api/repos/<int:repo_id>/test")
    def api_test_repo(repo_id: int):
        repo = db.get_repo(repo_id=repo_id)
        if not repo:
            return jsonify({"error": "仓库不存在"}), 404
        try:
            if repo.get("provider") == "github":
                data = git_connection_info(repo["url"])
            else:
                head_rev = collector.client.head_rev(repo["url"], timeout=20)
                data = {"provider": "svn", "head_rev": head_rev}
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502
        data.update({"last_rev": repo["last_rev"], "url": repo["url"]})
        return jsonify(data)

    @app.post("/api/repos/test")
    def api_test_repo_url():
        payload = request.get_json(silent=True) or {}
        url = str(payload.get("url") or "").strip().rstrip("/")
        provider = str(payload.get("provider") or "svn").strip().lower()
        if not url:
            return jsonify({"error": "仓库地址不能为空"}), 400
        try:
            if provider == "github":
                data = git_connection_info(url)
            else:
                if "://" not in url:
                    return jsonify({"error": "仓库 URL 格式不正确"}), 400
                head_rev = collector.client.head_rev(url, timeout=20)
                data = {"provider": "svn", "head_rev": head_rev}
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502
        data["url"] = url
        return jsonify(data)

    @app.get("/api/filters")
    def api_filters():
        where, params, _ = build_filters(tz, scope_only=True)
        with closing(db.connect()) as conn:
            authors = [
                row["author"]
                for row in conn.execute(
                    "SELECT DISTINCT v.author " + BASE_JOIN
                    + f" WHERE {where} AND v.author IS NOT NULL ORDER BY v.author",
                    params,
                )
            ]
            branches = [
                row["branch"]
                for row in conn.execute(
                    "SELECT DISTINCT v.branch " + BASE_JOIN
                    + f" WHERE {where} AND v.branch IS NOT NULL ORDER BY v.branch",
                    params,
                )
            ]
            dirs = [
                row["top_dir"]
                for row in conn.execute(
                    "SELECT DISTINCT v.top_dir " + BASE_JOIN
                    + f" WHERE {where} AND v.top_dir IS NOT NULL ORDER BY v.top_dir",
                    params,
                )
            ]
            months = [
                row["month"]
                for row in conn.execute(
                    "SELECT DISTINCT substr(v.commit_date, 1, 7) AS month " + BASE_JOIN
                    + f" WHERE {where} AND v.commit_date IS NOT NULL AND v.commit_date != '' "
                    "ORDER BY month DESC",
                    params,
                )
            ]
        return jsonify(
            {
                "repos": db.repo_states(),
                "authors": authors,
                "branches": branches,
                "dirs": dirs,
                "months": months,
            }
        )

    @app.get("/api/ai/status")
    def api_ai_status():
        if not _is_local_request():
            return jsonify({"error": "未找到"}), 404
        return jsonify(settings_for_client(load_ai_settings()))

    @app.post("/api/ai/settings")
    def api_ai_settings():
        if not _is_local_request():
            return jsonify({"error": "未找到"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            settings = save_ai_settings(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(settings_for_client(settings))

    @app.post("/api/ai/test")
    def api_ai_test():
        if not _is_local_request():
            return jsonify({"error": "未找到"}), 404
        settings = load_ai_settings()
        try:
            answer = chat_completion(
                settings,
                [{"role": "user", "content": "请只回复：连接正常"}],
                max_tokens=64,
            )
        except AIError as exc:
            return jsonify({"error": str(exc)}), 502
        return jsonify({"answer": answer})

    @app.post("/api/ai/analyze")
    def api_ai_analyze():
        if not _is_local_request():
            return jsonify({"error": "未找到"}), 404
        payload = request.get_json(silent=True) or {}
        prompt = str(payload.get("prompt") or "").strip()
        snapshot = payload.get("snapshot")
        if not prompt:
            return jsonify({"error": "请输入分析指令"}), 400
        if len(prompt) > 4000:
            return jsonify({"error": "指令过长，请控制在 4000 字以内"}), 400
        if not isinstance(snapshot, (dict, list)):
            return jsonify({"error": "缺少统计数据"}), 400
        context = json.dumps(snapshot, ensure_ascii=False)
        if len(context) > 120000:
            context = context[:120000] + "..."
        history_raw = payload.get("history")
        history: list[dict] = []
        if isinstance(history_raw, list):
            for item in history_raw[-20:]:
                if not isinstance(item, dict):
                    continue
                role = item.get("role")
                content = str(item.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    history.append({"role": role, "content": content[:8000]})
        settings = load_ai_settings()
        messages = [
            {
                "role": "system",
                "content": (
                    "你是研发效能分析助手。只根据用户提供的 JSON 数据回答，"
                    "不要编造数据中不存在的信息；使用中文，先给结论，再列依据，"
                    "引用具体数字；数据不足时明确说明。"
                    "当用户要求修改此前回答时，直接输出修改后的完整内容。"
                ),
            },
            {"role": "user", "content": f"SVN 统计数据（JSON）：\n{context}"},
        ]
        messages.extend(history)
        messages.append({"role": "user", "content": f"分析指令：{prompt}"})
        try:
            answer = chat_completion(settings, messages)
        except AIError as exc:
            return jsonify({"error": str(exc)}), 502
        return jsonify({"answer": answer, "model": settings.get("model", "")})

    @app.get("/api/fs/list")
    def api_fs_list():
        raw = (request.args.get("path") or "").strip()
        roots = _fs_roots()
        if raw:
            target = _resolve_dir(raw)
            if not target:
                return jsonify({"error": "目录不存在或不可访问"}), 400
        else:
            home = Path.home()
            target = str(home) if home.is_dir() else (roots[0]["path"] if roots else None)
        if not target:
            return jsonify({"error": "没有可浏览的目录"}), 400

        entries: list[dict] = []
        truncated = False
        try:
            with os.scandir(target) as it:
                for entry in it:
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                    entries.append({"name": entry.name, "path": entry.path})
                    if len(entries) >= 500:
                        truncated = True
                        break
        except OSError as exc:
            return jsonify({"error": f"无法读取目录：{exc}"}), 400

        entries.sort(key=lambda item: item["name"].lower())
        path = Path(target)
        parent = path.parent
        return jsonify(
            {
                "path": str(path),
                "parent": None if parent == path else str(parent),
                "entries": entries,
                "roots": roots,
                "truncated": truncated,
            }
        )

    @app.post("/api/fs/pick-directory")
    def api_pick_directory():
        remote = (request.remote_addr or "").strip()
        if remote and remote not in {"127.0.0.1", "::1"} and not remote.startswith("::ffff:127.0.0.1"):
            return jsonify({"error": "远程访问时无法调起服务器上的目录窗口"}), 409
        payload = request.get_json(silent=True) or {}
        initial = str(payload.get("initial") or "").strip()
        try:
            chosen = pick_native_directory(initial)
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 500
        if not chosen:
            return jsonify({"cancelled": True})
        return jsonify({"path": chosen})

    @app.get("/api/summary")
    def api_summary():
        where, params, range_info = build_filters(tz)
        row = query_one(
            f"""
            SELECT COUNT(*) AS commits,
                   COALESCE(SUM(v.added_lines), 0) AS added,
                   COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                   COALESCE(SUM(v.files_changed), 0) AS files,
                   COUNT(DISTINCT v.author) AS authors,
                   COALESCE(SUM(CASE WHEN v.line_status IN ('done', 'skipped') THEN 1 ELSE 0 END), 0)
                       AS lines_done
            {BASE_JOIN}
            WHERE {where}
            """,
            params,
        )
        return jsonify(
            {"summary": row, "coverage": db.line_coverage(), "range": range_info}
        )

    @app.get("/api/trend")
    def api_trend():
        where, params, _ = build_filters(tz)
        granularity = request.args.get("granularity") or "day"
        expressions = {
            "day": "substr(v.commit_date, 1, 10)",
            "week": "strftime('%Y-W%W', v.commit_date)",
            "month": "substr(v.commit_date, 1, 7)",
        }
        bucket_expr = expressions.get(granularity, expressions["day"])
        items = query_all(
            f"""
            SELECT {bucket_expr} AS bucket,
                   COUNT(*) AS commits,
                   COALESCE(SUM(v.added_lines), 0) AS added,
                   COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                   COALESCE(SUM(v.files_changed), 0) AS files
            {BASE_JOIN}
            WHERE {where}
            GROUP BY bucket
            ORDER BY bucket
            """,
            params,
        )
        return jsonify({"granularity": granularity, "items": items})

    @app.get("/api/heatmap")
    def api_heatmap():
        where, params, _ = build_filters(tz)
        with closing(db.connect()) as conn:
            years = [
                row["year"]
                for row in conn.execute(
                    "SELECT DISTINCT substr(commit_date, 1, 4) AS year FROM revisions "
                    "WHERE commit_date IS NOT NULL AND commit_date != '' "
                    "ORDER BY year DESC"
                )
            ]
        year_raw = (request.args.get("year") or "").strip()
        if re.fullmatch(r"\d{4}", year_raw):
            year = int(year_raw)
        elif years:
            year = int(years[0])
        else:
            year = datetime.now(tz).year
        if str(year) not in years:
            years.insert(0, str(year))
        items = query_all(
            f"""
            SELECT substr(v.commit_date, 1, 10) AS day, COUNT(*) AS commits
            {BASE_JOIN}
            WHERE {where} AND date(v.commit_date) BETWEEN date(?) AND date(?)
            GROUP BY day
            ORDER BY day
            """,
            params + [f"{year}-01-01", f"{year}-12-31"],
        )
        return jsonify(
            {
                "year": year,
                "years": years,
                "total": sum(item["commits"] for item in items),
                "items": items,
            }
        )

    @app.get("/api/authors")
    def api_authors():
        where, params, _ = build_filters(tz)
        items = query_all(
            f"""
            SELECT v.author AS author,
                   COUNT(*) AS commits,
                   COALESCE(SUM(v.added_lines), 0) AS added,
                   COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                   COALESCE(SUM(v.added_lines), 0) + COALESCE(SUM(v.deleted_lines), 0) AS total,
                   COALESCE(SUM(v.files_changed), 0) AS files,
                   COUNT(DISTINCT date(v.commit_date)) AS active_days,
                   MAX(v.commit_date) AS last_date
            {BASE_JOIN}
            WHERE {where}
            GROUP BY v.author
            ORDER BY commits DESC, total DESC
            LIMIT 100
            """,
            params,
        )

        # 作者在各仓库的提交数与影响行数，用于多项目对比
        repo_rows = query_all(
            f"""
            SELECT v.author AS author,
                   r.name AS repo,
                   COUNT(*) AS commits,
                   COALESCE(SUM(v.added_lines), 0) AS added,
                   COALESCE(SUM(v.deleted_lines), 0) AS deleted,
                   COALESCE(SUM(v.added_lines), 0) + COALESCE(SUM(v.deleted_lines), 0) AS total
            {BASE_JOIN}
            WHERE {where}
            GROUP BY v.author, r.name
            """,
            params,
        )
        repo_map: dict[str, dict[str, dict]] = {}
        for row in repo_rows:
            repo_map.setdefault(row["author"], {})[row["repo"]] = {
                "commits": row["commits"],
                "added": row["added"],
                "deleted": row["deleted"],
                "total": row["total"],
            }

        selected_repos = [name for name in request.args.getlist("repo") if name]
        if selected_repos:
            repo_columns = selected_repos
        else:
            repo_columns = [
                row["name"]
                for row in query_all("SELECT name FROM repositories ORDER BY id", [])
            ]

        for item in items:
            item["repo_stats"] = repo_map.get(item["author"], {})

        return jsonify({"items": items, "repos": repo_columns})

    @app.get("/api/branches")
    def api_branches():
        where, params, _ = build_filters(tz)
        items = query_all(
            f"""
            SELECT COALESCE(v.branch, '未知') AS branch,
                   COUNT(*) AS commits,
                   COALESCE(SUM(v.files_changed), 0) AS files
            {BASE_JOIN}
            WHERE {where}
            GROUP BY v.branch
            ORDER BY commits DESC
            LIMIT 20
            """,
            params,
        )
        return jsonify({"items": items})

    @app.get("/api/dirs")
    def api_dirs():
        where, params, _ = build_filters(tz)
        items = query_all(
            f"""
            SELECT COALESCE(v.top_dir, '(根目录)') AS name,
                   COUNT(*) AS commits,
                   COALESCE(SUM(v.files_changed), 0) AS files
            {BASE_JOIN}
            WHERE {where}
            GROUP BY v.top_dir
            ORDER BY commits DESC
            LIMIT 15
            """,
            params,
        )
        return jsonify({"items": items})

    @app.get("/api/commits")
    def api_commits():
        where, params, _ = build_filters(tz)
        try:
            page = max(1, int(request.args.get("page") or 1))
            size = min(200, max(5, int(request.args.get("size") or default_page_size)))
        except ValueError:
            page, size = 1, default_page_size

        total = query_one(f"SELECT COUNT(*) AS total {BASE_JOIN} WHERE {where}", params).get(
            "total", 0
        )
        items = query_all(
            f"""
            SELECT r.name AS repo,
                   r.provider AS provider,
                   v.rev AS rev,
                   v.external_id AS external_id,
                   v.author AS author,
                   v.commit_date AS date,
                   v.message AS message,
                   v.files_changed AS files,
                   v.added_lines AS added,
                   v.deleted_lines AS deleted,
                   v.line_status AS line_status,
                   v.branch AS branch,
                   v.top_dir AS top_dir
            {BASE_JOIN}
            WHERE {where}
            ORDER BY v.commit_date DESC, v.rev DESC
            LIMIT ? OFFSET ?
            """,
            params + [size, (page - 1) * size],
        )
        for item in items:
            item["message"] = repair_mojibake(item.get("message"))
        return jsonify({"total": total, "page": page, "size": size, "items": items})

    @app.get("/api/export/commits.csv")
    def api_export_commits():
        where, params, _ = build_filters(tz)
        filename = _export_filename("commits", "csv", tz, request.args.get("author"))
        return csv_response(
            filename, COMMIT_EXPORT_HEADER, commit_export_rows(db, where, params)
        )

    @app.get("/api/export/commits.xlsx")
    def api_export_commits_xlsx():
        where, params, _ = build_filters(tz)
        filename = _export_filename("commits", "xlsx", tz, request.args.get("author"))
        return xlsx_response(
            filename,
            "提交记录",
            COMMIT_EXPORT_HEADER,
            commit_export_rows(db, where, params),
            wrap_column=12,
        )

    @app.get("/api/export/authors.csv")
    def api_export_authors():
        where, params, _ = build_filters(tz)
        filename = _export_filename("authors", "csv", tz)
        return csv_response(
            filename, AUTHOR_EXPORT_HEADER, author_export_rows(db, where, params)
        )

    @app.get("/api/export/authors.xlsx")
    def api_export_authors_xlsx():
        where, params, _ = build_filters(tz)
        filename = _export_filename("authors", "xlsx", tz)
        return xlsx_response(
            filename,
            "作者统计",
            AUTHOR_EXPORT_HEADER,
            author_export_rows(db, where, params),
            extra_sheets=[
                (
                    "项目明细",
                    AUTHOR_REPO_EXPORT_HEADER,
                    author_repo_export_rows(db, where, params),
                )
            ],
        )

    @app.get("/api/status")
    def api_status():
        return jsonify(
            {
                "collector": collector.snapshot(),
                "coverage": db.line_coverage(),
                "repos": db.repo_states(),
            }
        )

    @app.post("/api/collect")
    def api_collect():
        collector.request_refresh()
        return jsonify({"ok": True, "collector": collector.snapshot()})

    return app


app = create_app()


if __name__ == "__main__":
    config = load_config()
    web_cfg = config.get("web") or {}
    host = web_cfg.get("host") or "0.0.0.0"
    port = int(web_cfg.get("port") or 8088)
    print(f"SVN 统计看板已启动：http://127.0.0.1:{port}")
    app.run(host=host, port=port, threaded=True, use_reloader=False)
