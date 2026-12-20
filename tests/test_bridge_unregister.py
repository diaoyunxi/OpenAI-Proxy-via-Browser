"""回归：断开非活动扩展连接不能误杀活动连接上的在途任务。

运行：pytest tests/test_bridge_unregister.py -q
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

# 本地若未安装 fastapi，用最小打桩保证 bridge 模块可导入（CI 装有真实依赖）
try:
    import fastapi  # noqa: F401
except ImportError:  # pragma: no cover - 仅本地精简环境
    fake = types.ModuleType("fastapi")
    fake.WebSocket = type("WebSocket", (), {})
    fake.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})
    sub = types.ModuleType("fastapi.websockets")
    sub.WebSocketState = types.SimpleNamespace(CONNECTED="connected")
    fake.websockets = sub
    sys.modules["fastapi"] = fake
    sys.modules["fastapi.websockets"] = sub

from bridge import BrowserBridge, TaskHandle  # noqa: E402
from config import GatewayConfig  # noqa: E402
from protocol import GW_ERR_NO_BROWSER  # noqa: E402


def _bridge_with_two_conns() -> tuple[BrowserBridge, str, str]:
    bridge = BrowserBridge(GatewayConfig.from_env())
    old = types.SimpleNamespace(session_id="old", websocket=object(), last_seen=0.0)
    active = types.SimpleNamespace(session_id="active", websocket=object(), last_seen=0.0)
    bridge._conns = {"old": old, "active": active}
    bridge._active = active
    return bridge, "old", "active"


def _add_pending(bridge: BrowserBridge) -> TaskHandle:
    handle = TaskHandle(request_id="req-1", model="m", created=0)
    bridge._tasks[handle.request_id] = handle
    return handle


def test_unregister_inactive_conn_keeps_pending_task():
    bridge, old, active = _bridge_with_two_conns()
    handle = _add_pending(bridge)
    asyncio.run(bridge.unregister(old))
    assert bridge._active is bridge._conns[active]
    assert handle.event.is_set() is False
    assert handle.error_code is None
    assert bridge._tasks == {"req-1": handle}


def test_unregister_active_conn_fails_pending_task_and_promotes_backup():
    bridge, old, _ = _bridge_with_two_conns()
    handle = _add_pending(bridge)
    asyncio.run(bridge.unregister(bridge._active.session_id))
    assert bridge._active is bridge._conns[old]
    assert handle.event.is_set() is True
    assert handle.error_code == GW_ERR_NO_BROWSER


def test_unregister_last_conn_leaves_no_active():
    bridge, _, _ = _bridge_with_two_conns()
    asyncio.run(bridge.unregister("old"))
    handle = _add_pending(bridge)
    asyncio.run(bridge.unregister("active"))
    assert bridge._active is None
    assert handle.error_code == GW_ERR_NO_BROWSER
