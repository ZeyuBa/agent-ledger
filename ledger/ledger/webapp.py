"""本地 Web 面板：任务时间线 + 检索 + 归档 + 目录管理 + 人工任务操作 + 配置管理（E01）。

API（S04 增补，裁剪文档 §2.5 / 系统设计 v0.2 §4.5；E01 增补配置管理）：
- GET  /api/tasks/unclassified        未归类文件列表（弱信号产出）
- POST /api/tasks/merge               body {a, b} 合并任务（b 并入 a）
- POST /api/tasks/{id}/split          body {file_ids} 拆分（移出回未归类）
- POST /api/tasks/{id}/rename         body {title} 修改任务标题
- GET  /api/files/{id}                文件详情（含 detail 全文）
- GET  /api/files/{id}/rename         返回建议可读名（YYYY-MM-DD-语义）
- POST /api/files/{id}/rename         body {new_name} 重命名文件（前端二次确认）
- POST /api/files/{id}/open           用系统默认程序打开/定位文件（仅台账内文件）
- POST /api/dirs/{id}/toggle          启用/停用受管目录（停用后不参与扫描）
- GET  /api/config                    返回 LLM 配置非敏感视图（api_key 打码）
- POST /api/config                    body {provider?, base_url?, model?, api_key?, enabled?} 保存生效
- POST /api/config/test               测试 LLM 连接（返回 {ok, reply, error}，绝不 500）

降级纪律：LLM 未配置/失败 → 配置接口返回打码视图 + complete=False，测试接口返回 {ok:false, error}，
不向 UI 抛 500；扫描继续用规则引擎。
"""
from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import taskops
from .archive import archive_task
from .config import Config
from .db import ensure_db
from .llm_client import LLMClient
from .rename import apply as rename_apply
from .rename import suggest as rename_suggest
from .scanner import scan_all
from .search import search

INDEX_HTML = Path(__file__).parent / "web" / "index.html"


class AddDirBody(BaseModel):
    path: str


class MergeBody(BaseModel):
    a: int
    b: int


class SplitBody(BaseModel):
    file_ids: list[int]


class RenameTaskBody(BaseModel):
    title: str


class RenameFileBody(BaseModel):
    new_name: str


class ConfigBody(BaseModel):
    """LLM 配置更新体：所有字段可选；api_key 传空字符串 = 保持不变。"""

    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    enabled: bool | None = None


class DiscoverAddBody(BaseModel):
    """自动发现 add 请求体：paths 为候选路径字符串列表。"""

    paths: list[str]
    scan: bool = False  # 添加后是否立即扫描（LLM 模式下全量扫描慢，默认只 add）


class RemoveDirBody(BaseModel):
    """移除受管目录：keep_files=true 仅注销目录，保留已索引文件记录。"""

    keep_files: bool = False


class SessionImportBody(BaseModel):
    """批量入库 session 请求体：sessions 为 [{tool, session_id}, ...]。"""

    sessions: list[dict] = []


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """创建 FastAPI 应用。db_path 为空时使用环境变量/默认配置（演示隔离）。

    演示隔离（R6）：演示一律用 fixtures 专用全新 DB，可用 LEDGER_DB 环境变量
    或 `ledger serve --db` 指定，不触碰用户 ~/.ledger。
    """
    if db_path is None:
        db_path = Config.load().db_path

    app = FastAPI(title="产出台账 Ledger", docs_url=None, redoc_url=None)

    @contextmanager
    def conn():
        """每请求一个连接，用完即关（修复连接泄漏）。"""
        c = ensure_db(db_path)
        try:
            yield c
        finally:
            c.close()

    @app.get("/", response_class=HTMLResponse)
    def index():
        return INDEX_HTML.read_text(encoding="utf-8")

    @app.get("/api/stats")
    def stats():
        with conn() as c:
            total_files = c.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
            total_tasks = c.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"]
            archived = c.execute("SELECT COUNT(*) c FROM tasks WHERE archived=1").fetchone()["c"]
            dirs = c.execute("SELECT COUNT(*) c FROM dirs WHERE enabled=1").fetchone()["c"]
            unclassified = c.execute(
                "SELECT COUNT(*) c FROM files WHERE task_id IS NULL AND archived=0"
            ).fetchone()["c"]
            return {
                "files": total_files, "tasks": total_tasks,
                "archived_tasks": archived, "dirs": dirs, "unclassified": unclassified,
                "db_path": str(c.execute("PRAGMA database_list").fetchall()[0]["file"]),
            }

    @app.get("/api/dirs")
    def list_dirs():
        with conn() as c:
            rows = c.execute(
                """SELECT d.*, (SELECT COUNT(*) FROM files f WHERE f.dir_id=d.id) AS file_count
                   FROM dirs d ORDER BY d.id"""
            ).fetchall()
            return [dict(r) for r in rows]

    @app.post("/api/dirs")
    def add_dir(body: AddDirBody):
        p = Path(body.path).expanduser().resolve()
        if not p.is_dir():
            raise HTTPException(400, f"目录不存在：{p}")
        with conn() as c:
            try:
                cur = c.execute("INSERT INTO dirs(path) VALUES(?)", (str(p),))
                c.commit()
                return {"id": cur.lastrowid, "path": str(p)}
            except Exception:
                raise HTTPException(400, f"目录已登记：{p}")

    @app.post("/api/dirs/{dir_id}/toggle")
    def toggle_dir(dir_id: int):
        """启用/停用受管目录。停用后不参与扫描，但已索引记录保留（非破坏性）。"""
        with conn() as c:
            row = c.execute("SELECT id, enabled FROM dirs WHERE id=?", (dir_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"目录不存在: {dir_id}")
            new_enabled = 0 if row["enabled"] else 1
            c.execute("UPDATE dirs SET enabled=? WHERE id=?", (new_enabled, dir_id))
            c.commit()
            return {"id": dir_id, "enabled": bool(new_enabled)}

    @app.post("/api/dirs/{dir_id}/remove")
    def remove_dir(dir_id: int, body: RemoveDirBody):
        """移除受管目录。默认删除目录及其索引文件记录（彻底撤销）；keep_files=true 仅注销。"""
        with conn() as c:
            row = c.execute("SELECT id, path FROM dirs WHERE id=?", (dir_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"目录不存在: {dir_id}")
            path = row["path"]
            c.execute("DELETE FROM dirs WHERE id=?", (dir_id,))
            if not body.keep_files:
                c.execute("DELETE FROM files WHERE dir_id=?", (dir_id,))
                # 清除因此变空的自动任务（避免幽灵任务卡）
                c.execute(
                    """DELETE FROM tasks WHERE id NOT IN
                       (SELECT DISTINCT task_id FROM files WHERE task_id IS NOT NULL)"""
                )
            c.commit()
            return {"id": dir_id, "removed": True, "path": path, "keep_files": body.keep_files}

    @app.post("/api/scan")
    def run_scan():
        with conn() as c:
            result = scan_all(c)
            summary = {"tasks_created": result["tasks_created"], "dirs": {}}
            for path, st in result["dirs"].items():
                if isinstance(st, dict):
                    summary["dirs"][path] = {"error": st.get("error", "")}
                else:
                    summary["dirs"][path] = {
                        "scanned": st.scanned, "new": st.new,
                        "updated": st.updated, "skipped": st.skipped,
                    }
            return summary

    @app.get("/api/discover")
    def discover():
        """自动发现 workdir：扫描本机 agent 会话，返回候选目录列表（只读）。

        每个候选项含 path/agents/session_count/last_used/exists/
        already_registered/is_noise/noise_reason 字段。
        """
        from .agent_detect import TOOL_DISPLAY
        from .discover import discover_workdirs

        with conn() as c:
            registered = {
                r["path"] for r in c.execute("SELECT path FROM dirs").fetchall()
            }
        candidates = discover_workdirs(registered_paths=registered)
        return [
            {
                "path": str(c.path),
                "agents": sorted(
                    TOOL_DISPLAY.get(a, a) for a in c.agents
                ),
                "session_count": c.session_count,
                "last_used": c.last_used,
                "exists": c.exists,
                "already_registered": c.already_registered,
                "is_noise": c.is_noise,
                "noise_reason": c.noise_reason,
            }
            for c in candidates
        ]

    @app.get("/api/discover/sessions")
    def discover_sessions(workdir: str = "", tool: str = "", limit: int = 100):
        """session 候选卡片：等价 CLI `ledger discover` 主视图（只读，P2）。"""
        from .agent_detect import TOOL_DISPLAY
        from .discover import discover_sessions as discover_sessions_fn

        with conn() as c:
            registered = {
                r["path"] for r in c.execute("SELECT path FROM dirs").fetchall()
            }
            imported = {
                (r["tool"], r["session_id"])
                for r in c.execute("SELECT tool, session_id FROM sessions").fetchall()
            }
        candidates = discover_sessions_fn(
            registered_cwds=registered,
            imported_keys=imported,
            workdir=workdir or None,
            tool=tool or None,
            limit=limit,
        )
        return [
            {
                "tool": c.tool,
                "session_id": c.session_id,
                "cwd": str(c.cwd) if c.cwd is not None else "",
                "started_at": c.started_at,
                "ended_at": c.ended_at,
                "intents": c.intents,
                "prompt_count": c.prompt_count,
                "file_count": c.file_count,
                "source_file": c.source_file,
                "format": c.format,
                "exists": c.exists,
                "is_noise": c.is_noise,
                "noise_reason": c.noise_reason,
                "already_imported": c.already_imported,
                "workdir_registered": c.workdir_registered,
                "tool_display": TOOL_DISPLAY.get(c.tool, c.tool),
            }
            for c in candidates
        ]

    @app.get("/api/sessions")
    def list_sessions(status: str = "", tool: str = "", limit: int = 100):
        """已入库 sessions 列表（join 目录路径/文件数/任务数/intents，P2）。"""
        from .session_store import SessionStore

        with conn() as c:
            rows = SessionStore.list_all(
                c, status=status or None, tool=tool or None, limit=limit
            )
            return rows

    @app.post("/api/sessions/import")
    def import_sessions(body: SessionImportBody):
        """批量入库已发现的 session（按 (tool, session_id) 幂等，P2）。"""
        from .session_store import SessionStore

        imported = 0
        skipped = 0
        with conn() as c:
            for item in body.sessions or []:
                tool = str(item.get("tool") or "").strip()
                session_id = str(item.get("session_id") or "").strip()
                if not tool or not session_id:
                    continue
                if SessionStore.get_by_key(c, tool, session_id) is not None:
                    skipped += 1
                    continue
                c.execute(
                    "INSERT INTO sessions(tool, session_id) VALUES(?, ?)",
                    (tool, session_id),
                )
                imported += 1
            c.commit()
            SessionStore.attach_dir_ids(c)
        return {"imported": imported, "skipped": skipped}

    @app.post("/api/discover/add")
    def discover_add(body: DiscoverAddBody):
        """批量 add 发现的候选目录并扫描。返回每项结果。

        对每个 path 执行 add（label 自动取来源 agent）+ scan。
        - 已注册 → skipped
        - add 成功 → added
        - 异常 → error
        """
        from .agent_detect import TOOL_DISPLAY
        from .discover import discover_workdirs

        results: list[dict] = []
        # 先查所有候选，建立 path → label 映射
        with conn() as c:
            registered_paths = {
                r["path"] for r in c.execute("SELECT path FROM dirs").fetchall()
            }
        candidates = discover_workdirs(registered_paths=registered_paths)
        label_map = {str(c.path): c.label() for c in candidates}

        with conn() as c:
            for raw_path in body.paths:
                try:
                    p = Path(raw_path).expanduser().resolve()
                except (OSError, RuntimeError, ValueError):
                    results.append({"path": raw_path, "status": "error", "error": "路径无效"})
                    continue

                path_str = str(p)
                # 不存在的目录标记为 error
                if not p.is_dir():
                    results.append({"path": path_str, "status": "error", "error": "目录不存在"})
                    continue

                # 检查是否已注册
                existing = c.execute(
                    "SELECT id FROM dirs WHERE path=?", (path_str,)
                ).fetchone()
                if existing:
                    results.append({"path": path_str, "status": "exists"})
                    continue

                label = label_map.get(path_str, "")
                try:
                    cur = c.execute(
                        "INSERT INTO dirs(path, label) VALUES(?, ?)",
                        (path_str, label),
                    )
                    c.commit()
                    results.append({
                        "path": path_str, "status": "added",
                        "id": cur.lastrowid, "label": label,
                    })
                except Exception as e:
                    results.append({"path": path_str, "status": "error", "error": str(e)})

            # 扫描所有新 add 的目录（仅当请求要求立即扫描；LLM 模式下全量扫描慢）
            added_paths = [r["path"] for r in results if r["status"] == "added"]
            scan_summary = {"new": 0, "errors": 0, "scanned": False}
            if added_paths and body.scan:
                result = scan_all(c)
                scan_summary["scanned"] = True
                for path, st in result["dirs"].items():
                    if isinstance(st, dict):
                        scan_summary["errors"] += 1
                    else:
                        scan_summary["new"] += st.new

        return {"results": results, "scan": scan_summary}

    @app.get("/api/tasks")
    def list_tasks(limit: int = 30, archived: int = 0):
        with conn() as c:
            sql = """SELECT t.*, d.path AS dir_path FROM tasks t
                     LEFT JOIN dirs d ON d.id=t.dir_id WHERE t.archived=?
                     ORDER BY t.started_at DESC LIMIT ?"""
            tasks = c.execute(sql, (archived, limit)).fetchall()
            out = []
            for t in tasks:
                files = c.execute(
                    """SELECT id, name, path, summary, tags, category, archived, archived_to,
                              readable_name, size, ai_likely
                       FROM files WHERE task_id=? ORDER BY mtime""",
                    (t["id"],),
                ).fetchall()
                item = dict(t)
                item["files"] = [dict(f) for f in files]
                out.append(item)
            return out

    @app.get("/api/tasks/unclassified")
    def unclassified():
        """未归类文件列表（弱信号产出 + 人工拆分移出的文件）。"""
        with conn() as c:
            rows = c.execute(
                """SELECT id, name, path, summary, tags, category, readable_name, size, ai_likely, mtime
                   FROM files WHERE task_id IS NULL AND archived=0
                   ORDER BY mtime DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    @app.post("/api/tasks/merge")
    def merge_tasks(body: MergeBody):
        with conn() as c:
            try:
                info = taskops.merge_tasks(c, body.a, body.b)
            except ValueError as e:
                raise HTTPException(400, str(e))
            return info

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: int):
        with conn() as c:
            t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if t is None:
                raise HTTPException(404, "任务不存在")
            files = c.execute(
                "SELECT * FROM files WHERE task_id=? ORDER BY mtime", (task_id,)
            ).fetchall()
            item = dict(t)
            item["files"] = [dict(f) for f in files]
            return item

    @app.post("/api/tasks/{task_id}/split")
    def split_task(task_id: int, body: SplitBody):
        with conn() as c:
            try:
                info = taskops.split_task(c, task_id, body.file_ids)
            except ValueError as e:
                raise HTTPException(400, str(e))
            return info

    @app.post("/api/tasks/{task_id}/rename")
    def rename_task(task_id: int, body: RenameTaskBody):
        title = (body.title or "").strip() or "未命名任务"
        with conn() as c:
            try:
                taskops.rename_task(c, task_id, title)
            except ValueError as e:
                raise HTTPException(400, str(e))
            return {"task_id": task_id, "title": title}

    @app.post("/api/archive/{task_id}")
    def do_archive(task_id: int):
        with conn() as c:
            try:
                info = archive_task(c, task_id)
                return info
            except ValueError as e:
                raise HTTPException(400, str(e))

    @app.get("/api/files/{file_id}")
    def file_detail(file_id: int):
        """文件详情（含 detail 全文与来源推断），供前端详情面板使用。"""
        with conn() as c:
            r = c.execute(
                """SELECT f.*, t.title AS task_title, d.path AS dir_path
                   FROM files f
                   LEFT JOIN tasks t ON t.id = f.task_id
                   LEFT JOIN dirs d ON d.id = f.dir_id
                   WHERE f.id=?""",
                (file_id,),
            ).fetchone()
            if r is None:
                raise HTTPException(404, f"文件不存在: {file_id}")
            item = dict(r)
            item["tags"] = (r["tags"] or "").split(",") if r["tags"] else []
            item["archived"] = bool(r["archived"])
            return item

    @app.get("/api/files/{file_id}/rename")
    def file_rename_suggest(file_id: int):
        """返回建议可读名（YYYY-MM-DD-语义化名），供前端改名按钮预填。"""
        with conn() as c:
            try:
                suggested = rename_suggest(c, file_id)
            except ValueError as e:
                raise HTTPException(404, str(e))
            return {"file_id": file_id, "suggested": suggested}

    @app.post("/api/files/{file_id}/rename")
    def file_rename_apply(file_id: int, body: RenameFileBody):
        """重命名文件（写操作，前端二次 confirm 后调用）。"""
        with conn() as c:
            try:
                target = rename_apply(c, file_id, body.new_name, yes=True)
            except ValueError as e:
                raise HTTPException(400, str(e))
            return {"file_id": file_id, "new_path": str(target), "new_name": target.name}

    @app.post("/api/files/{file_id}/open")
    def file_open(file_id: int):
        """用系统默认程序打开文件（已归档文件打开 vault 内副本）。

        安全边界：只允许打开台账数据库中登记过的文件路径，拒绝任意路径。
        """
        with conn() as c:
            f = c.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
            if f is None:
                raise HTTPException(404, f"文件不存在: {file_id}")
            target = Path(f["archived_to"]) if f["archived_to"] else Path(f["path"])
            if not target.exists():
                raise HTTPException(404, f"文件不在磁盘上：{target}")
            try:
                if sys.platform.startswith("win"):
                    subprocess.Popen(["explorer", "/select,", str(target)])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", str(target)])
                else:
                    subprocess.Popen(["xdg-open", str(target.parent)])
            except OSError as e:
                raise HTTPException(500, f"打开失败：{e}")
            return {"opened": str(target)}

    @app.get("/api/search")
    def do_search(q: str, limit: int = 30, semantic: int = 0):
        if not q.strip():
            return []
        with conn() as c:
            return search(c, q, limit=limit, semantic=bool(semantic))

    # ---- E01：LLM 配置管理 ------------------------------------------------

    @app.get("/api/config")
    def get_config():
        """返回 LLM 配置非敏感视图（api_key 打码 sk-***）。"""
        cfg = Config.load()
        return {
            "llm": cfg.llm.masked(),
            "config_path": str(cfg.config_path),
            "complete": cfg.llm.is_complete(),
            "available": cfg.llm.available(),
        }

    @app.post("/api/config")
    def update_config(body: ConfigBody):
        """保存 LLM 配置并立即生效（api_key 空串 = 保持不变）。"""
        cfg = Config.load()
        llm = cfg.llm
        if body.provider is not None:
            llm.provider = (body.provider or "").strip() or llm.provider
        if body.base_url is not None:
            llm.base_url = (body.base_url or "").strip()
        if body.model is not None:
            llm.model = (body.model or "").strip()
        if body.api_key is not None:
            key = (body.api_key or "").strip()
            if key:
                llm.api_key = key
            # 空串 = 保持不变
        if body.enabled is not None:
            llm.enabled = bool(body.enabled)
        try:
            cfg.save()
        except OSError as e:
            raise HTTPException(500, f"保存配置失败：{e}")
        return {
            "llm": llm.masked(),
            "config_path": str(cfg.config_path),
            "complete": llm.is_complete(),
            "available": llm.available(),
        }

    @app.post("/api/config/test")
    def test_config():
        """测试 LLM 连接（一次 ping）。未配置/失败返回 {ok:false, error}，绝不抛 500。"""
        cfg = Config.load()
        client = LLMClient(cfg.llm)
        return client.ping()

    return app
