"""流式响应回归：扩展既发增量又发完整文本时，不得把内容重复下发给客户端。

stream_response 保留了「逐块透传增量」的防御分支（扩展旧版本会发送
C2G_CHUNK），但之后又无条件把 handle.text 作为单个 delta 再发一次。
若真的收到过增量，handle.text 就是这些增量的拼接，客户端会拿到两遍正文。
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import main  # noqa: E402
from bridge import TaskHandle  # noqa: E402


class _FakeBridge:
    """用预置的 TaskHandle 替代真实桥接层，不依赖 WebSocket / 扩展。"""

    def __init__(self, handle: TaskHandle) -> None:
        self.handle = handle

    @asynccontextmanager
    async def task_session(self, **_kwargs):
        async def _noop() -> None:
            return None

        waiter = asyncio.create_task(_noop())
        try:
            yield self.handle, waiter
        finally:
            if not waiter.done():
                waiter.cancel()


def _frames_with(handle: TaskHandle) -> list[str]:
    async def _collect() -> list[str]:
        frames: list[str] = []
        async for frame in main.stream_response(
            profile={},
            prompt="问题",
            model="browser-model",
            timeout=30.0,
            completion_id="chatcmpl-test",
            created=1700000000,
            disconnect_checker=lambda: False,
        ):
            frames.append(frame)
        return frames

    original = main.bridge
    main.bridge = _FakeBridge(handle)
    try:
        return asyncio.run(_collect())
    finally:
        main.bridge = original


def _delta_content(frames: list[str]) -> str:
    text = ""
    for frame in frames:
        if not frame.startswith("data: "):
            continue
        raw = frame[len("data: "):].strip()
        if raw == "[DONE]":
            continue
        payload = json.loads(raw)
        for choice in payload.get("choices", []):
            text += choice.get("delta", {}).get("content") or ""
    return text


def _handle() -> TaskHandle:
    return TaskHandle(request_id="req-test", model="browser-model", created=1700000000)


def test_incremental_chunks_are_not_repeated():
    handle = _handle()
    handle.feed("你好")
    handle.feed("，世界")
    handle.finish()  # text = "".join(chunks)

    frames = _frames_with(handle)
    assert _delta_content(frames) == "你好，世界"
    assert frames[-1] == "data: [DONE]\n\n"


def test_full_text_only_is_still_sent_once():
    handle = _handle()
    handle.finish("完整回答")

    frames = _frames_with(handle)
    assert _delta_content(frames) == "完整回答"
    assert frames[-1] == "data: [DONE]\n\n"


def test_done_text_different_from_chunks_keeps_streamed_content():
    """DONE 携带的完整文本与增量不一致时，仍以已发出的增量为准。"""
    handle = _handle()
    handle.feed("增量A")
    handle.feed("增量B")
    handle.finish("另一份完整文本")

    frames = _frames_with(handle)
    assert _delta_content(frames) == "增量A增量B"


def test_tool_calls_stream_keeps_single_terminal_frame():
    """工具调用分支不应在 tool_calls 帧之后再补一份带 finish_reason 的空帧。"""
    handle = _handle()
    handle.tool_calls = [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "f", "arguments": "{}"},
        }
    ]
    handle.finish("", finish_reason="tool_calls")

    frames = _frames_with(handle)
    reasons = []
    role_frames = 0
    tool_call_frames = 0
    for frame in frames:
        if not frame.startswith("data: "):
            continue
        raw = frame[len("data: "):].strip()
        if raw == "[DONE]":
            continue
        payload = json.loads(raw)
        for choice in payload.get("choices", []):
            if choice.get("finish_reason") is not None:
                reasons.append(choice["finish_reason"])
            delta = choice.get("delta", {})
            if delta.get("role") == "assistant":
                role_frames += 1
            if delta.get("tool_calls"):
                tool_call_frames += 1
    assert reasons == ["tool_calls"]
    assert role_frames == 1
    assert tool_call_frames == 1
