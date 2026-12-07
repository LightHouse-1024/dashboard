"""SVN 统计看板 Web 服务。"""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
import time

from flask import Flask, jsonify, render_template, request

from collector import (
    Collector,
    Database,
    bootstrap_repositories,
    load_config,
    make_timezone,
)

BASE_JOIN = "FROM revisions v JOIN repositories r ON r.id = v.repo_id"


def resolve_range(preset: str, start_raw: str | None, end_raw: str | None, tz):
    """把快捷时间范围转换成起止日期（本地时区，含首尾）。"""
    today = datetime.now(tz).date()
    start: date | None
    end: date | None = today
    if preset == "today":
        start = today
    elif preset == "week":
        start = today - timedelta(days=today.weekday())
    elif preset == "month":
        start = today.replace(day=1)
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


def build_filters(tz):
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


def create_app() -> Flask:
    config = load_config()
    tz = make_timezone(config)
    db = Database()
    db.init()
    bootstrap_repositories(db, config)
    collector = Collector(config, db, tz)
    collector.start()

    app = Flask(__name__)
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
        with closing(db.connect()) as conn:
            authors = [
                row["author"]
                for row in conn.execute(
                    "SELECT DISTINCT author FROM revisions WHERE author IS NOT NULL ORDER BY author"
                )
            ]
            branches = [
                row["branch"]
                for row in conn.execute(
                    "SELECT DISTINCT branch FROM revisions WHERE branch IS NOT NULL ORDER BY branch"
                )
            ]
            dirs = [
                row["top_dir"]
                for row in conn.execute(
                    "SELECT DISTINCT top_dir FROM revisions WHERE top_dir IS NOT NULL "
                    "ORDER BY top_dir"
                )
            ]
            months = [
                row["month"]
                for row in conn.execute(
                    "SELECT DISTINCT substr(commit_date, 1, 7) AS month FROM revisions "
                    "WHERE commit_date IS NOT NULL AND commit_date != '' "
                    "ORDER BY month DESC"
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
        return jsonify({"total": total, "page": page, "size": size, "items": items})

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
