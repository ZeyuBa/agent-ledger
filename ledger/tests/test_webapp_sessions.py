"""T05 Web sessions API 测试：/api/sessions、/api/discover/sessions、/api/sessions/import。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ledger.db import ensure_db
from ledger.webapp import create_app


@pytest.fixture()
def client(tmp_path: Path):
    db_path = tmp_path / "web.db"
    conn = ensure_db(db_path)
    # 预置一个已入库 session + 一个受管目录
    conn.execute("INSERT INTO dirs(path) VALUES(?)", (str((tmp_path / "proj").resolve()),))
    conn.execute(
        """INSERT INTO sessions(tool, session_id, cwd, started_at, intents, status)
           VALUES('codex', 's1', ?, '2026-08-09 10:00:00', '抖音;清洗', 'imported')""",
        (str((tmp_path / "proj").resolve()),),
    )
    conn.commit()
    conn.close()
    app = create_app(db_path=db_path)
    return TestClient(app)


def test_api_sessions_list(client) -> None:
    resp = client.get("/api/sessions")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["tool"] == "codex"
    assert rows[0]["session_id"] == "s1"
    assert rows[0]["file_count"] == 0
    assert rows[0]["task_count"] == 0


def test_api_sessions_filter(client) -> None:
    resp = client.get("/api/sessions", params={"tool": "codex"})
    assert len(resp.json()) == 1
    resp = client.get("/api/sessions", params={"tool": "codebuddy"})
    assert resp.json() == []


def test_api_sessions_import_idempotent(client) -> None:
    body = {"sessions": [
        {"tool": "codebuddy", "session_id": "s2"},
        {"tool": "codebuddy", "session_id": "s2"},  # 重复 → skipped
        {"tool": "codex", "session_id": "s1"},       # 已存在 → skipped
    ]}
    resp = client.post("/api/sessions/import", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"imported": 1, "skipped": 2}

    rows = client.get("/api/sessions").json()
    ids = {(r["tool"], r["session_id"]) for r in rows}
    assert ("codebuddy", "s2") in ids
    assert len(rows) == 2  # 幂等：未重复插入


def test_api_discover_sessions(client, tmp_path: Path) -> None:
    """/api/discover/sessions：在假 home 下发现 session 候选（含已入库标注）。"""
    home = tmp_path / "fake_home"
    workdir = tmp_path / "proj2"
    workdir.mkdir(parents=True)
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True)
    (sdir / "d1.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": {"id": "d1", "cwd": str(workdir), "timestamp": "2026-08-09 10:00:00"}}),
            json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "把抖音订单清洗一下"}]}}),
        ]) + "\n",
        encoding="utf-8",
    )
    # 用 monkeypatch 不行（fixture 内），直接调用 create_app 以默认 home 会扫真实机器——
    # 因此这里通过 monkeypatch.setenv 把 USERPROFILE 指到假 home，再建独立 app
    import ledger.agent_detect as ad

    original = ad._user_profile_dirs
    ad._user_profile_dirs = lambda _home=None: [home]
    try:
        db_path = tmp_path / "web2.db"
        app = create_app(db_path=db_path)
        c2 = TestClient(app)
        resp = c2.get("/api/discover/sessions")
        assert resp.status_code == 200
        cands = resp.json()
        assert len(cands) >= 1
        cand = next(x for x in cands if x["session_id"] == "d1")
        assert cand["cwd"] == str(workdir.resolve())
        assert "抖音" in cand["intents"]
        assert cand["already_imported"] is False
    finally:
        ad._user_profile_dirs = original
