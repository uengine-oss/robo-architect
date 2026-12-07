"""2026-12-07 SAST 점검에서 나온 것 — Claude Code 작업 공간 문 · 웹소켓 인증 · 작업 공간 폴더 · 계산기.

점검 결과: electron-test/2026-12-07/점검-결과-12-07.md §5-2 ①②③
"""

import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.platform import features
from api.platform.identity import auth_guard


def _enforce(monkeypatch, on: bool):
    monkeypatch.setattr(auth_guard, "auth_enforced", lambda: on)


# ── Claude Code 기능 문 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("value,enforced,on", [
    (None, False, True),    # 로컬 데스크톱 — 지금처럼
    (None, True, False),    # 서버 배포 — 비우면 닫힌다
    ("", True, False),
    ("true", True, True),   # 서버라도 이름으로 켜면 켜진다
    ("false", False, False),
    ("0", False, False),
])
def test_claude_code_flag(monkeypatch, value, enforced, on):
    if value is None:
        monkeypatch.delenv("ROBO_CLAUDE_CODE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ROBO_CLAUDE_CODE_ENABLED", value)
    _enforce(monkeypatch, enforced)
    assert features.claude_code_enabled() is on
    assert features.describe()["claudeCode"] is on


def _gate_app():
    app = FastAPI()
    app.add_middleware(features.FeatureGateMiddleware)

    @app.get("/api/claude-code/file")
    def f():
        return {"ok": True}

    @app.get("/api/claude-codex")       # 접두사만 같은 다른 경로는 막지 않는다
    def other():
        return {"ok": True}

    @app.websocket("/api/claude-code/terminal")
    async def term(sock: WebSocket):
        await sock.accept()
        await sock.send_text("shell")
        await sock.close()

    return TestClient(app)


def test_gate_blocks_claude_code_when_off(monkeypatch):
    monkeypatch.setenv("ROBO_CLAUDE_CODE_ENABLED", "false")
    c = _gate_app()
    assert c.get("/api/claude-code/file").status_code == 404
    assert c.get("/api/claude-codex").status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/api/claude-code/terminal") as ws:
            ws.receive_text()


def test_gate_passes_claude_code_when_on(monkeypatch):
    monkeypatch.setenv("ROBO_CLAUDE_CODE_ENABLED", "true")
    c = _gate_app()
    assert c.get("/api/claude-code/file").status_code == 200
    with c.websocket_connect("/api/claude-code/terminal") as ws:
        assert ws.receive_text() == "shell"


# ── 웹소켓 인증 ───────────────────────────────────────────────────────────────

def _ws_app():
    app = FastAPI()
    app.add_middleware(auth_guard.WebSocketAuthGuard)

    @app.websocket("/api/claude-code/terminal")
    async def term(sock: WebSocket):
        await sock.accept()
        await sock.send_text("in")
        await sock.close()

    return TestClient(app)


def _fake_verify(token):
    if token == "good":
        return {"sub": "u1", "approved": True}
    if token == "pending":
        return {"sub": "u2", "approved": False}
    if token == "plugin":
        return {"sub": "u3", "approved": True, "scope": "figma-plugin"}
    raise auth_guard.TokenError("bad")


@pytest.fixture
def enforced(monkeypatch):
    _enforce(monkeypatch, True)
    monkeypatch.setattr(auth_guard, "verify_token", _fake_verify)
    monkeypatch.setattr(auth_guard.SmartLogger, "log", lambda *a, **k: None)


@pytest.mark.parametrize("protocols", [None, ["robo.bearer"], ["robo.bearer", "nope"],
                                       ["robo.bearer", "pending"], ["robo.bearer", "plugin"]])
def test_ws_refused_without_valid_token(enforced, protocols):
    c = _ws_app()
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/api/claude-code/terminal", subprotocols=protocols or []) as ws:
            ws.receive_text()


def test_ws_accepted_with_token_and_protocol_echoed(enforced):
    c = _ws_app()
    with c.websocket_connect("/api/claude-code/terminal", subprotocols=["robo.bearer", "good"]) as ws:
        assert ws.accepted_subprotocol == "robo.bearer"
        assert ws.receive_text() == "in"


def test_ws_untouched_when_not_enforced(monkeypatch):
    _enforce(monkeypatch, False)
    with _ws_app().websocket_connect("/api/claude-code/terminal") as ws:
        assert ws.receive_text() == "in"


def test_http_untouched_by_ws_guard(enforced):
    app = FastAPI()
    app.add_middleware(auth_guard.WebSocketAuthGuard)

    @app.get("/x")
    def x():
        return {"ok": True}

    assert TestClient(app).get("/x").status_code == 200


# ── 작업 공간 폴더 ────────────────────────────────────────────────────────────

def test_workspace_root_inside_base(monkeypatch, tmp_path):
    from api.features.claude_code import workspace_fs as wf
    base = tmp_path / "ws"; (base / "p1").mkdir(parents=True)
    monkeypatch.setenv("ROBO_WORKSPACE_BASE", str(base))
    _enforce(monkeypatch, True)
    assert wf.check_workspace_root(str(base / "p1")) == str((base / "p1").resolve())
    for bad in ["/", str(tmp_path), str(base) + "-x", "/etc"]:
        with pytest.raises(HTTPException) as e:
            wf.check_workspace_root(bad)
        assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        wf.resolve_under_root("/", "etc/hostname")


def test_workspace_root_unset(monkeypatch, tmp_path):
    from api.features.claude_code import workspace_fs as wf
    monkeypatch.delenv("ROBO_WORKSPACE_BASE", raising=False)
    _enforce(monkeypatch, True)
    with pytest.raises(HTTPException) as e:
        wf.check_workspace_root(str(tmp_path))
    assert e.value.status_code == 403
    _enforce(monkeypatch, False)   # 로컬 데스크톱은 지금처럼
    assert wf.check_workspace_root(str(tmp_path)) == str(tmp_path.resolve())


# ── 계산기(eval 대신 AST) ─────────────────────────────────────────────────────

@pytest.mark.parametrize("expr,val", [("(1200-24*2)/3", 384.0), ("floor(1200/7)", 171), ("max(10,20)+min(3,4)", 23),
                                      ("ceil(2.1)", 3), ("-5+2", -3), ("2**10", 1024)])
def test_calc_ok(expr, val):
    from api.features.ai_design.wireframe_agent import _safe_calc
    assert _safe_calc(expr) == val


@pytest.mark.parametrize("expr", ["9**9**99", "(1).real", "1/0", "floor", "max", "1e400*1e400", "x" * 300])
def test_calc_refused(expr):
    from api.features.ai_design.wireframe_agent import _safe_calc
    with pytest.raises(ValueError):
        _safe_calc(expr)
