"""回归用例：多扩展连接时任务必须与其派发连接绑定。

运行：pytest tests/test_bridge_session_isolation.py -q
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from bridge import BrowserBridge, GW_ERR_NO_BROWSER  # noqa: E402
from config import CONFIG  # noqa: E402
from fastapi.websockets import WebSocketState  # noqa: E402
from protocol import C2G_DONE, C2G_HELLO, PROTOCOL_VERSION  # noqa: E402


class FakeWS:
    def __init__(self):
        self.client_state = WebSocketState.CONNECTED
        self.sent: list[dict] = []

    async def receive_text(self) -> str:
        return json.dumps({"v": PROTOCOL_VERSION, "type": C2G_HELLO, "tab": {"url": "https://example.com"}})

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


def _scenario(coro):
    return asyncio.run(coro)


async def _two_connections():
    bridge = BrowserBridge(CONFIG)
    sid1 = await bridge.register(FakeWS())
    sid2 = await bridge.register(FakeWS())
    assert sid1 and sid2 and sid1 != sid2
    return bridge, sid1, sid2


def test_idle_connection_disconnect_does_not_fail_active_task():
    async def run():
        bridge, sid1, sid2 = await _two_connections()
        async with bridge.task_session(
            profile={"host": ""}, prompt="hi", model="m", timeout=60,
        ) as (handle, _waiter):
            assert handle.session_id == sid2
            await bridge.unregister(sid1)
            assert handle.error_code is None, "空闲连接断开不应终止活动连接上的在途任务"
            # 活动连接仍能正常回传结果
            await bridge.handle_message(sid2, json.dumps({
                "v": PROTOCOL_VERSION, "type": C2G_DONE,
                "request_id": handle.request_id, "text": "done",
            }))
            assert handle.text == "done"

    _scenario(run())


def test_active_connection_disconnect_fails_its_task():
    async def run():
        bridge, sid1, sid2 = await _two_connections()
        async with bridge.task_session(
            profile={"host": ""}, prompt="hi", model="m", timeout=60,
        ) as (handle, _waiter):
            await bridge.unregister(sid2)
            assert handle.error_code == GW_ERR_NO_BROWSER

    _scenario(run())


def test_other_connection_cannot_feed_or_finish_task():
    async def run():
        bridge, sid1, sid2 = await _two_connections()
        async with bridge.task_session(
            profile={"host": ""}, prompt="hi", model="m", timeout=60,
        ) as (handle, _waiter):
            frame = json.dumps({
                "v": PROTOCOL_VERSION, "type": C2G_DONE,
                "request_id": handle.request_id, "text": "hijacked",
            })
            await bridge.handle_message(sid1, frame)
            assert not handle.event.is_set(), "其它连接不能结束该任务"
            assert handle.chunks == []
            await bridge.handle_message(sid2, frame)
            assert handle.event.is_set()
            assert handle.text == "hijacked"

    _scenario(run())
