# -*- coding: utf-8 -*-
"""模拟 Chrome 扩展侧，与运行中的 OAP 网关做端到端联调。

用法：
    python3 fake_extension.py                # 以 chat.deepseek.com 模拟扩展连接
    python3 fake_extension.py --test-stream   # 非流式验证通过后再测 SSE 流式

模拟扩展行为：
    1. 连接 ws://127.0.0.1:8080/ws，发送 hello（模拟 background.js）；
    2. 处理 welcome / ping / execute / cancel；
    3. execute 时模拟 content.js 的抓取结果：把「DeepSeek 会回显的页面文本」
       （含思考标题、UI 噪音、<system>/<user> 包装标签回声）作为 DONE 一次性回传，
       验证网关侧对增量/收尾帧的包装是否正确。

设计说明：
    - HTTP 客户端（urllib）运行在独立线程，避免阻塞事件循环导致 ws 收包失败；
    - ws 侧用 recv-with-timeout 循环替代「单一 recv 任务」，避免连接关闭后
      挂起任务报 ConnectionClosedError。
"""
import argparse
import asyncio
import json
import re
import sys
import threading
import urllib.request

try:
    import websockets
except ImportError:
    print("缺少 websockets 库，请先: pip install websockets")
    sys.exit(1)

GATEWAY = "ws://127.0.0.1:8080/ws"

# 模拟 DeepSeek 页面在回复后渲染出的「回复区文本」：
# 含思考标题、正文、模式徽标、免责声明等噪音，最终答案在末尾。
FAKE_PAGE_TEXT = (
    "已深度思考（用时 3 秒）\n"
    "让我分析一下这个问题，答案应该是一个简单的问候回复。\n"
    "Instant\n"
    "<system>\n"
    "你是一个有用的智能助手。\n"
    "</system>\n"
    "<user>\n"
    "你好\n"
    "</user>\n"
    "你好！很高兴见到你。有什么我可以帮助你的吗？\n"
    "AI-generated, for reference only"
)


def strip_noise(raw: str) -> str:
    """模拟 content.js 的 cleanReplyText：剔除思考块、UI 噪音与标签回声。"""
    text = raw
    text = re.sub(r"已深度思考（用时[^）]*）", "", text)
    text = re.sub(r"让我分析一下.*?问候回复。", "", text, flags=re.S)
    text = re.sub(r"<system>.*?</system>", "", text, flags=re.S)
    text = re.sub(r"<user>.*?</user>", "", text, flags=re.S)
    text = re.sub(r"^Instant$", "", text, flags=re.M)
    text = re.sub(r"AI-generated, for reference only", "", text)
    return text.strip()


def run_http_nonstream(host: str) -> None:
    """在独立线程中执行非流式 HTTP 请求。"""
    payload = json.dumps({
        "model": "browser-proxy",
        "messages": [{"role": "user", "content": "你好"}],
    }).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8080/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json",
                 "X-OAP-Host": host},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read())
            print(f"\n[http] 非流式 HTTP {resp.status} 响应:")
            print(json.dumps(body, ensure_ascii=False, indent=2))
            assert body["choices"][0]["message"]["content"], "回复内容为空！"
            print("[http] 非流式验证通过 ✓")
    except Exception as exc:
        print(f"\n[http] 非流式请求失败：{exc}", file=sys.stderr)
        raise


def run_sse(host: str) -> None:
    """在独立线程中执行流式（SSE）HTTP 请求。"""
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
    conn.request("POST", "/v1/chat/completions",
                 body=json.dumps({
                     "model": "browser-proxy",
                     "stream": True,
                     "messages": [{"role": "user", "content": "讲个笑话"}],
                 }).encode(),
                 headers={"Content-Type": "application/json",
                          "X-OAP-Host": host})
    resp = conn.getresponse()
    print(f"\n[sse] 流式响应 HTTP {resp.status}:")
    while True:
        line = resp.readline()
        if not line:
            break
        sys.stdout.write(line.decode(errors="replace"))
        sys.stdout.flush()
    conn.close()
    print("\n[sse] 流式验证完成")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-stream", action="store_true", help="额外测试流式（SSE）请求")
    parser.add_argument("--host", default="chat.deepseek.com")
    args = parser.parse_args()

    async with websockets.connect(GATEWAY) as ws:
        # ---- 1. hello 握手 ----
        await ws.send(json.dumps({
            "v": 1,
            "type": "hello",
            "client_id": "fake-ext-001",
            "tab": {"url": f"https://{args.host}/", "title": "DeepSeek Chat"},
        }))
        welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        assert welcome.get("type") == "welcome", f"未收到 welcome: {welcome}"
        print(f"[ext] 已连接，session={welcome.get('session_id')}")

        # ---- 2. 先发起非流式 HTTP 请求（独立线程，不阻塞事件循环）----
        http_done = threading.Event()

        def http_worker():
            run_http_nonstream(args.host)
            http_done.set()

        t = threading.Thread(target=http_worker, daemon=True)
        t.start()

        # ---- 3. ws 侧循环收包，处理 execute ----
        try:
            while not http_done.is_set():
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                except asyncio.TimeoutError:
                    continue
                mtype = msg.get("type")
                if mtype == "ping":
                    await ws.send(json.dumps({"v": 1, "type": "heartbeat"}))
                    print("[ext] ping -> heartbeat")
                elif mtype == "execute":
                    rid = msg.get("request_id")
                    profile = msg.get("profile") or {}
                    target = profile.get("host") or "(默认)"
                    prompt = msg.get("prompt") or ""
                    print(f"[ext] execute: request_id={rid} host={target} prompt长度={len(prompt)}")
                    print(f"[ext] prompt 前 80 字: {prompt[:80]!r}")
                    await ws.send(json.dumps({"v": 1, "type": "accepted", "request_id": rid}))
                    await asyncio.sleep(0.5)  # 模拟抓取耗时
                    reply = strip_noise(FAKE_PAGE_TEXT)
                    print(f"[ext] 回传 done，清洗后文本: {reply!r}")
                    await ws.send(json.dumps({
                        "v": 1, "type": "done", "request_id": rid,
                        "text": reply, "finish_reason": "stop",
                    }))
                elif mtype == "cancel":
                    print(f"[ext] cancel: {msg.get('request_id')}")
                else:
                    print(f"[ext] 收到未处理消息: {mtype}")
        except websockets.exceptions.ConnectionClosed:
            print("[ext] ws 连接关闭（正常结束）")

        http_done.wait(timeout=30)

        if args.test_stream:
            print("\n[ext] 开始流式（SSE）测试...")
            sse_done = threading.Event()

            def sse_worker():
                run_sse(args.host)
                sse_done.set()

            t2 = threading.Thread(target=sse_worker, daemon=True)
            t2.start()
            # 流式期间 ws 可能收到 execute（流式请求复用同一任务通道）
            try:
                while not sse_done.is_set():
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    except asyncio.TimeoutError:
                        continue
                    mtype = msg.get("type")
                    if mtype == "ping":
                        await ws.send(json.dumps({"v": 1, "type": "heartbeat"}))
                    elif mtype == "execute":
                        rid = msg.get("request_id")
                        prompt = msg.get("prompt") or ""
                        print(f"[ext] execute(stream): request_id={rid} prompt长度={len(prompt)}")
                        await ws.send(json.dumps({"v": 1, "type": "accepted", "request_id": rid}))
                        await asyncio.sleep(0.5)
                        reply = strip_noise(FAKE_PAGE_TEXT)
                        print(f"[ext] 回传 done(stream)：{reply!r}")
                        await ws.send(json.dumps({
                            "v": 1, "type": "done", "request_id": rid,
                            "text": reply, "finish_reason": "stop",
                        }))
            except websockets.exceptions.ConnectionClosed:
                print("[ext] ws 连接关闭（正常结束）")
            sse_done.wait(timeout=30)


if __name__ == "__main__":
    asyncio.run(main())
