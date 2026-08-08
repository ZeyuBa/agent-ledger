"""QA 场景补充测试：覆盖场景矩阵中未覆盖/未闭环的用户行为与体验场景。

场景依据：docs/acceptance/session-测试场景定义-2026-08-09.md
- A3  单 session 跨多 workdir → task.dir_id=NULL 跨目录聚合
- A5  无产出 session：入库不建 task、明确无产出
- A6  老库 v4→v5 迁移后原任务/文件不丢、老文件走兜底
- A7  端到端链路 discover→import→scan→link→find（A1 合一）
- B8  坏 JSON 行混合/坏文件不影响其余入库
- B9  无 cwd session 可正常入库
- B10 海量 session 限量保护（>300 文件、>100 候选）
- B12 中文路径/中文文件名/GBK 编码正常解析入库检索
- B13 提及文件不存在/已删除 → 不报错、合理处理
- B14 归档后 session 关系不破坏
- C15 CLI discover 输出可读性（工具/会话/时间/意图/目录/状态）
- C16 sessions rm 需 --yes 或确认；dry-run 无副作用（数据层已有，补 CLI 护栏）
- C18 配置开关 cluster.session_merge_enabled 持久化、重启生效
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

import ledger.db as db
from ledger import clustering
from ledger.config import ClusterConfig, Config
from ledger.db import ensure_db
from ledger.discover import CandidateSession, discover_sessions
from ledger.session_parser import SessionRecord
from ledger.session_store import SessionStore

T0 = 1750000000.0  # 固定基准 mtime（unix epoch 秒）


@pytest.fixture(autouse=True)
def _isolate_temp_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """避免 pytest 的 tmp_path 被误判为系统临时目录（与 test_discover_sessions 保持一致）。"""
    fake_temp = tmp_path / "_fake_system_tmp"
    fake_temp.mkdir()
    monkeypatch.setattr(
        "ledger.discover._temp_dirs",
        lambda: {fake_temp.resolve()},
    )


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _insert_session(
    conn: sqlite3.Connection,
    session_id: str,
    cwd: str = "/tmp/a",
    intents: str = "抖音;清洗",
    started_at: str = "2026-08-09 10:00:00",
    ended_at: str = "2026-08-09 11:00:00",
) -> int:
    cur = conn.execute(
        """INSERT INTO sessions(tool, session_id, cwd, started_at, ended_at, intents, status)
           VALUES('codex', ?, ?, ?, ?, ?, 'imported')""",
        (session_id, cwd, started_at, ended_at, intents),
    )
    conn.commit()
    return cur.lastrowid


def _set_session(conn: sqlite3.Connection, file_ids: list[int], session_id: int) -> None:
    placeholders = ",".join("?" * len(file_ids))
    conn.execute(
        f"UPDATE files SET session_id=? WHERE id IN ({placeholders})",
        [session_id] + list(file_ids),
    )
    conn.commit()


def _make_codex_session(
    home: Path,
    cwd: str,
    session_id: str,
    started_at: str,
    prompts: list[str],
    files: list[str] | None = None,
) -> None:
    """写一个 Codex rollout jsonl（含 session_meta + 用户消息 + 可选 tool_use 文件）。"""
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": cwd, "timestamp": started_at},
        }),
    ]
    for i, prompt in enumerate(prompts):
        lines.append(json.dumps({
            "type": "response_item",
            "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        }))
        if files and i < len(files):
            lines.append(json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "function_call", "name": "apply_patch",
                    "arguments": json.dumps({"file_path": files[i]}),
                },
            }))
    (sdir / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# A3 单 session 跨多 workdir → task.dir_id=NULL
# ---------------------------------------------------------------------------


def test_session_across_workdirs_task_dir_id_null(conn, add_dir, add_file) -> None:
    """单 session 产出文件分布在两个受管目录 → 仍同簇，task.dir_id=NULL 跨目录聚合。"""
    d1 = add_dir(Path("/tmp/qa_a"))
    d2 = add_dir(Path("/tmp/qa_b"))
    sid = _insert_session(conn, "s1", "/tmp/qa_a", intents="迁移;整理")
    # 注意：add_file 默认 path=/tmp/{name} 会导致两文件父目录相同（非跨目录），
    # 显式传不同子目录路径以构造真实跨目录场景
    f1 = add_file(d1, "a.csv", T0, path="/tmp/qa_a/a.csv")
    f2 = add_file(d2, "b.csv", T0 + 60, path="/tmp/qa_b/b.csv")
    _set_session(conn, [f1, f2], sid)

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task["dir_id"] is None       # 跨目录任务无单一主目录
    assert task["dir_path"] == ""
    cnt = conn.execute(
        "SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)
    ).fetchone()["c"]
    assert cnt == 2
    # 文件各自保留 session_id
    rows = conn.execute("SELECT session_id FROM files ORDER BY id").fetchall()
    assert all(r["session_id"] == sid for r in rows)


# ---------------------------------------------------------------------------
# A5 无产出 session：入库不建 task
# ---------------------------------------------------------------------------


def test_session_no_output_no_task(conn) -> None:
    """session 只对话没写文件 → 入库成功、不建 task、list 显示 file_count=0（无产出）。"""
    sid = _insert_session(conn, "s1", "/tmp/qa_x", intents="调研;方案")
    # 无任何文件关联

    created = clustering.cluster_all(conn)
    assert created == 0
    assert conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"] == 0

    rows = SessionStore.list_all(conn)
    assert len(rows) == 1
    assert rows[0]["id"] == sid
    assert rows[0]["file_count"] == 0  # 无产出
    assert rows[0]["task_count"] == 0


# ---------------------------------------------------------------------------
# A6 老库 v4→v5 迁移：原任务/文件不丢
# ---------------------------------------------------------------------------


def test_migrate_v4_keeps_tasks(tmp_path: Path) -> None:
    """v4 老库已有任务/文件 → 升级 v5 后原任务与文件归属不丢。"""
    path = tmp_path / "v4b.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(db._BASE_TABLES)
    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '4')")
    conn.execute("INSERT INTO dirs(path) VALUES('/tmp/qa_old')")
    conn.execute(
        "INSERT INTO tasks(title, kind, dir_path, file_count) "
        "VALUES('旧任务','auto','/tmp/qa_old',1)"
    )
    conn.execute(
        """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
           summary, tags, summary_engine)
           VALUES(1, '/tmp/qa_old/old.csv', 'old.csv', '.csv', 10, 1.0, 'h', '旧任务产出', '', 'rule')"""
    )
    conn.execute("UPDATE files SET task_id=1 WHERE id=1")
    conn.commit()
    conn.close()

    conn = db.ensure_db(path)
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()["value"]
    assert version == "5"
    # 原任务不丢
    task = conn.execute("SELECT * FROM tasks WHERE id=1").fetchone()
    assert task is not None and task["title"] == "旧任务"
    # 原文件与任务归属保留；session_id 为 NULL（老库走兜底）
    row = conn.execute("SELECT task_id, session_id FROM files WHERE id=1").fetchone()
    assert row["task_id"] == 1
    assert row["session_id"] is None
    conn.close()


# ---------------------------------------------------------------------------
# A7 + A1 端到端：同 workdir 两 session（不同任务）
# ---------------------------------------------------------------------------


def test_e2e_multiple_sessions_same_workdir(tmp_path: Path) -> None:
    """端到端：discover 各自成行 → import → scan 各自成 task → link 意图互不污染 → find 命中。"""
    from ledger.config import Config
    from ledger.link_sessions import link_sessions
    from ledger.scanner import scan_all
    from ledger.search import search

    now = datetime.now()
    started = now.strftime("%Y-%m-%d %H:%M:%S")

    home = tmp_path / "home"
    workdir = tmp_path / "proj"
    workdir.mkdir(parents=True)
    # 真实产出文件（tool_use 提及的文件名与磁盘一致）
    (workdir / "clean_v2.py").write_text("# 抖音订单清洗脚本\nprint('ok')\n", encoding="utf-8")
    (workdir / "report.csv").write_text("月份,金额\n1月,100\n", encoding="utf-8")

    _make_codex_session(
        home, str(workdir.resolve()), "s1", started,
        ["把抖音订单清洗一下"], files=[str(workdir / "clean_v2.py")],
    )
    _make_codex_session(
        home, str(workdir.resolve()), "s2", started,
        ["生成月度报表看板"], files=[str(workdir / "report.csv")],
    )

    conn = ensure_db(tmp_path / "e2e.db")
    conn.execute("INSERT INTO dirs(path) VALUES(?)", (str(workdir.resolve()),))
    conn.commit()

    # 1) discover：同 workdir 两 session 各自成行、意图互不污染
    cands = discover_sessions(home=home, registered_cwds={str(workdir.resolve())})
    assert len(cands) == 2
    by_sid = {c.session_id: c for c in cands}
    assert "抖音" in by_sid["s1"].intents
    assert "报表" in by_sid["s2"].intents

    # 2) import 入库
    stats = SessionStore.import_candidates(conn, cands)
    assert stats == {"imported": 2, "skipped": 0}

    # 3) scan：索引 + 保守关联 + 按 session 聚类 → 2 个独立 task
    result = scan_all(conn, cfg=Config())
    assert result["tasks_created"] == 2
    tasks = conn.execute("SELECT id, title FROM tasks ORDER BY id").fetchall()
    assert len(tasks) == 2
    titles = " | ".join(t["title"] for t in tasks)
    assert "抖音" in titles and "报表" in titles  # 标题含各自意图词

    # 4) link：意图互不污染
    link_sessions(conn)
    hint1 = conn.execute(
        "SELECT source_hint FROM files WHERE name='clean_v2.py'"
    ).fetchone()["source_hint"]
    hint2 = conn.execute(
        "SELECT source_hint FROM files WHERE name='report.csv'"
    ).fetchone()["source_hint"]
    assert "抖音" in hint1 and "报表" not in hint1
    assert "报表" in hint2 and "抖音" not in hint2

    # 5) find：凭意图词可检索到各自产出
    hits1 = search(conn, "抖音")
    assert any(r["name"] == "clean_v2.py" for r in hits1)
    hits2 = search(conn, "报表")
    assert any(r["name"] == "report.csv" for r in hits2)
    conn.close()


# ---------------------------------------------------------------------------
# B8 损坏/坏行 session 文件：跳过不中断、其余正常入库
# ---------------------------------------------------------------------------


def test_partial_corrupt_jsonl_line_skipped(tmp_path: Path) -> None:
    """同一 jsonl 内混有坏行 + 好行 → 坏行跳过、好行正常解析（prompts 完整）。"""
    home = tmp_path / "home"
    w = tmp_path / "proj"
    w.mkdir(parents=True)
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True)
    (sdir / "s1.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": {"id": "s1", "cwd": str(w.resolve()), "timestamp": "2026-08-09 10:00:00"}}),
            "this-is-not-json{{{",
            json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "把抖音订单清洗一下"}]}}),
        ]) + "\n",
        encoding="utf-8",
    )
    cands = discover_sessions(home=home)
    assert len(cands) == 1
    assert cands[0].session_id == "s1"
    assert cands[0].prompt_count == 1  # 坏行被跳过，好行保留


def test_corrupt_jsonl_lines_skipped_rest_imported(tmp_path: Path, conn) -> None:
    """坏文件不影响其余正常 session 的发现与入库。"""
    home = tmp_path / "home"
    w = tmp_path / "proj"
    w.mkdir(parents=True)
    _make_codex_session(home, str(w.resolve()), "good1", "2026-08-09 10:00:00", ["把抖音订单清洗一下"])
    sdir = home / ".codex" / "sessions"
    (sdir / "broken.jsonl").write_text("not-json{{{}\n{{{{broken\n", encoding="utf-8")

    cands = discover_sessions(home=home)
    assert len(cands) == 1
    assert cands[0].session_id == "good1"
    stats = SessionStore.import_candidates(conn, cands)
    assert stats == {"imported": 1, "skipped": 0}
    assert SessionStore.get_by_key(conn, "codex", "good1") is not None


# ---------------------------------------------------------------------------
# B9 无 cwd session：不崩、可入库
# ---------------------------------------------------------------------------


def test_no_cwd_session_importable(tmp_path: Path, conn) -> None:
    """无 cwd 的 session（cursor/chatgpt 常见）→ discover 不崩、可正常入库。"""
    home = tmp_path / "home"
    home.mkdir()
    _make_codex_session(home, "", "n1", "2026-08-09 10:00:00", ["调研方案"])

    cands = discover_sessions(home=home)
    assert len(cands) == 1
    c = cands[0]
    assert c.cwd is None
    assert c.is_noise is False
    assert c.workdir_registered is False

    stats = SessionStore.import_candidates(conn, cands)
    assert stats == {"imported": 1, "skipped": 0}
    row = SessionStore.get_by_key(conn, "codex", "n1")
    assert row is not None
    assert row["cwd"] == ""  # 无 cwd 存空串，入库不崩


# ---------------------------------------------------------------------------
# B10 海量 session 限量保护
# ---------------------------------------------------------------------------


def test_collect_files_max_limit(tmp_path: Path) -> None:
    """>300 文件/目录 → 探测限量（MAX_FILES_PER_DIR=300），不拖垮 CLI。"""
    from ledger.agent_detect import _collect_files

    d = tmp_path / "many"
    d.mkdir(parents=True)
    for i in range(350):
        (d / f"s{i:04d}.jsonl").write_text("{}\n", encoding="utf-8")
    files = _collect_files(d, ("*.jsonl",))
    assert len(files) <= 300


def test_discover_default_limit_100(tmp_path: Path) -> None:
    """>100 候选 session → discover_sessions 默认 limit=100，返回最多 100 条。"""
    home = tmp_path / "home"
    w = tmp_path / "proj"
    w.mkdir(parents=True)
    for i in range(120):
        _make_codex_session(home, str(w.resolve()), f"s{i}", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home)
    assert len(cands) == 100  # 默认上限，CLI 不卡死


# ---------------------------------------------------------------------------
# B12 中文路径 / 中文文件名 / GBK 编码
# ---------------------------------------------------------------------------


def test_chinese_path_and_gbk_file(conn, tmp_path: Path) -> None:
    """中文目录 + 中文文件名 + GBK 编码内容 → 正常扫描入库、中文检索命中。"""
    from ledger.scanner import scan_dir
    from ledger.search import search

    workdir = tmp_path / "中文项目"
    workdir.mkdir(parents=True)
    (workdir / "抖音清洗结果.csv").write_bytes(
        "订单号,金额\nA001,100\nA002,200\n".encode("gbk")
    )
    d = conn.execute(
        "INSERT INTO dirs(path) VALUES(?)", (str(workdir.resolve()),)
    ).lastrowid
    conn.commit()

    stats = scan_dir(conn, d, workdir)
    assert stats.new == 1
    row = conn.execute("SELECT name, summary, category FROM files").fetchone()
    assert row["name"] == "抖音清洗结果.csv"   # 中文文件名完整
    assert row["summary"] != ""               # GBK 内容经 gb18030 兜底正常摘要
    hits = search(conn, "抖音")
    assert any(r["name"] == "抖音清洗结果.csv" for r in hits)


# ---------------------------------------------------------------------------
# B13 提及文件不存在/已删除 → 不报错、合理处理
# ---------------------------------------------------------------------------


def test_mentioned_file_missing_no_crash(conn, tmp_path: Path) -> None:
    """会话提及的文件已删除（磁盘/库中均无）→ link/backfill 不崩、合理返回 0。"""
    from ledger.link_sessions import link_sessions

    sid = _insert_session(conn, "s1", "/tmp/qa_missing", intents="清洗;订单")
    src = tmp_path / "src.jsonl"
    src.write_text(
        '{"type":"assistant","message":{"role":"assistant","content":['
        '{"type":"tool_use","name":"Write","input":{"file_path":"/tmp/qa_missing/deleted.csv"}}]}}\n',
        encoding="utf-8",
    )
    conn.execute("UPDATE sessions SET source_file=? WHERE id=?", (str(src), sid))
    conn.commit()

    result = link_sessions(conn)
    assert result["files_updated"] == 0  # 无文件可注入，不崩
    result2 = SessionStore.backfill_file_sessions(conn)
    assert result2["matched"] == 0       # 无可回填文件，不崩
    assert result2["dry_run"] is False


# ---------------------------------------------------------------------------
# B14 归档后 session 关系不破坏
# ---------------------------------------------------------------------------


def test_archive_keeps_session_relation(conn, add_dir, add_file, tmp_path: Path) -> None:
    """归档任务后：files.session_id 保留、sessions 视图 file_count 仍统计。"""
    from ledger.archive import archive_task

    d = add_dir(Path("/tmp/qa_arch"))
    sid = _insert_session(conn, "s1", "/tmp/qa_arch", intents="归档;清理")
    workdir = tmp_path / "qa_arch"
    workdir.mkdir(parents=True)
    real = workdir / "a.csv"
    real.write_text("x\n", encoding="utf-8")
    fid = add_file(d, "a.csv", 1.0, path=str(real))
    tid = conn.execute(
        "INSERT INTO tasks(title, kind, file_count) VALUES('归档任务','auto',1)"
    ).lastrowid
    conn.execute("UPDATE files SET session_id=?, task_id=? WHERE id=?", (sid, tid, fid))
    conn.commit()

    info = archive_task(conn, tid, vault_dir=tmp_path / "vault")
    assert info["moved"] == 1

    row = conn.execute("SELECT session_id, task_id, archived FROM files WHERE id=?", (fid,)).fetchone()
    assert row["session_id"] == sid  # 归档后 session 关系保留
    assert row["task_id"] == tid
    assert row["archived"] == 1

    # sessions 视图仍正常（file_count 统计含已归档文件）
    rows = SessionStore.list_all(conn)
    assert len(rows) == 1
    assert rows[0]["file_count"] == 1


# ---------------------------------------------------------------------------
# C15 CLI discover 输出可读性
# ---------------------------------------------------------------------------


def test_cli_discover_output_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI `ledger discover --yes`：session 卡片信息完整（工具/会话/时间/意图/产出/目录/状态）。

    其中产出列标注「无产出」：探测阶段会话涉及文件数（tool_use 提及）为 0 时可见（设计 §1.2）。
    """
    from typer.testing import CliRunner

    import ledger.cli as cli_mod
    from ledger.cli import app

    conn = ensure_db(tmp_path / "cli.db")
    monkeypatch.setattr(cli_mod, "_db_conn", lambda: conn)
    # 固定控制台宽度：rich 在非 tty 下默认 80 列，会把状态列截断；
    # COLUMNS=160 让"目录未登记 / 无产出"等完整字符串可稳定断言
    monkeypatch.setenv("COLUMNS", "160")
    monkeypatch.setattr(
        "ledger.discover.discover_sessions",
        lambda **kw: [
            CandidateSession(
                tool="codex", session_id="s1", cwd=Path("/tmp/w"),
                started_at="2026-08-09 10:00:00", intents=["抖音", "清洗"],
                prompt_count=1, file_count=2, workdir_registered=True,
            ),
            CandidateSession(
                tool="codebuddy", session_id="s2", cwd=Path("/tmp/w"),
                started_at="2026-08-09 11:30:00", intents=["报表", "看板"],
                prompt_count=1, file_count=1, workdir_registered=False,
            ),
            CandidateSession(
                tool="claude_code", session_id="s3", cwd=Path("/tmp/w"),
                started_at="2026-08-09 12:00:00", intents=["调研", "方案"],
                prompt_count=2, file_count=0, workdir_registered=True,
            ),
        ],
    )
    runner = CliRunner()
    result = runner.invoke(app, ["discover", "--yes"])
    assert result.exit_code == 0
    out = result.stdout
    # 表头完整（含产出列）
    for col in ("工具", "会话", "时间", "意图", "产出", "所属目录", "状态"):
        assert col in out
    # 内容：意图词 / 目录未登记标注 / 无产出标注 / 入库结果
    assert "抖音" in out and "报表" in out
    assert "无产出" in out  # s3 无产出 session 行标注
    assert "目录未登记" in out
    assert "入库" in out
    conn.close()


# ---------------------------------------------------------------------------
# C16 sessions rm 需 --yes 或确认（写操作安全）
# ---------------------------------------------------------------------------


def test_cli_sessions_rm_requires_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI `ledger sessions rm`：无 --yes 且确认取消 → 不删除；--yes → 删除。"""
    from typer.testing import CliRunner

    import ledger.cli as cli_mod
    from ledger.cli import app

    conn = ensure_db(tmp_path / "cli2.db")
    conn.execute("INSERT INTO sessions(tool, session_id, cwd) VALUES('codex','s1','/tmp/w')")
    conn.commit()
    sid = conn.execute("SELECT id FROM sessions").fetchone()["id"]
    monkeypatch.setattr(cli_mod, "_db_conn", lambda: conn)
    monkeypatch.setattr(cli_mod.typer, "confirm", lambda *a, **k: False)
    runner = CliRunner()

    result = runner.invoke(app, ["sessions", "rm", str(sid)])
    assert result.exit_code == 0
    assert conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"] == 1  # 未删除

    result2 = runner.invoke(app, ["sessions", "rm", str(sid), "--yes"])
    assert result2.exit_code == 0
    assert conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"] == 0  # 已删除
    conn.close()


# ---------------------------------------------------------------------------
# C18 配置开关持久化
# ---------------------------------------------------------------------------


def test_config_session_merge_persist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cluster.session_merge_enabled/similarity 持久化，重新 load 生效。"""
    from ledger.cli import _set_config_value

    monkeypatch.setenv("LEDGER_HOME", str(tmp_path / "ledger_home"))
    cfg = Config.load()
    _set_config_value(cfg, "cluster.session_merge_enabled", "true")
    _set_config_value(cfg, "cluster.session_merge_similarity", "0.42")
    cfg.save()

    cfg2 = Config.load()
    assert cfg2.cluster.session_merge_enabled is True
    assert cfg2.cluster.session_merge_similarity == 0.42
    # 序列化含两键（config.json 可复查）
    data = cfg2._to_dict()
    assert data["cluster"]["session_merge_enabled"] is True
    assert data["cluster"]["session_merge_similarity"] == 0.42

    # 非法键有明确报错
    with pytest.raises(ValueError):
        _set_config_value(cfg2, "cluster.no_such_key", "1")
