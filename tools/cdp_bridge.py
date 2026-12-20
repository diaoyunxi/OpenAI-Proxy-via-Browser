"""CDP 桥：用 Chrome DevTools Protocol 驱动 chat.deepseek.com，
模拟仓库中 Chrome 扩展（background.js + content.js）的行为，
与 OAP 网关（ws://127.0.0.1:8080/ws）完成端到端联调。

前置条件：
    1. 网关已启动：cd OpenAI-Proxy-via-Browser/server && python main.py（默认 8080）；
    2. Chrome 以远程调试模式启动且已登录 DeepSeek：
       google-chrome --user-data-dir=/tmp/oap-chrome-profile --remote-debugging-port=9222
                     --no-first-run --no-default-browser-check https://chat.deepseek.com

职责（对应 content.js 的核心逻辑，最小复现）：
    1. 连接 ws://127.0.0.1:8080/ws，发送 hello（对应 background.js 的握手）；
    2. 收到 execute 后：
       - 页面不在站点根路径时才导航回去（新对话页，对应 background.js 的会话重置）；
       - 通过 CDP 定位输入框（textarea[placeholder*="DeepSeek"]）原生 setter 写入提示词；
       - 按 Enter 触发发送（站点未配置 sendSelector 时的 content.js 回退行为）；
       - 轮询 DOM 文本：以「用户消息回显出现在页面」为回复区起点（基线之后会插入
         站点自动生成的会话标题行，因此不能直接以发送前基线做前缀剥离，需先定位
         用户消息的偏移量再切片）；「连续 10 次(约4s)无变化 + 最短观察 3s」判定完成；
       - 清洗噪音（会话标题 / 欢迎语 / 模式徽标 / <system>/<user> 包装标签回声 /
         免责声明）后，把干净的 AI 最终答案回传 done；
    3. 处理 ping（回 heartbeat）与 cancel。

用法：
    python3 -u cdp_bridge.py              # 常驻运行，等网关下发任务
    python3 -u cdp_bridge.py --self-test  # 连接网关后主动发起一次请求做端到端验证

发起请求：
    curl -s -X POST http://127.0.0.1:8080/v1/chat/completions \
      -H "Content-Type: application/json" -H "X-OAP-Host: chat.deepseek.com" \
      -d '{"model":"browser-proxy","messages":[{"role":"user","content":"你好"}]}'
"""
import argparse
import asyncio
import contextlib
import json
import logging
import re
import sys
import urllib.request
from typing import Any

try:
    import websockets
except ImportError:
    print("缺少 websockets 库，请先: pip install websockets", file=sys.stderr)
    sys.exit(1)

logger = logging.getLogger("oap.cdp_bridge")

GATEWAY_WS = "ws://127.0.0.1:8080/ws"
CDP_HTTP = "http://127.0.0.1:9222"
TARGET_HOST = "chat.deepseek.com"
SITE_ROOT = "https://chat.deepseek.com/"

# ---- 与 content.js CFG 对齐的稳定窗口参数 ----
POLL_MS = 400            # DOM 轮询间隔（与 content.js pollMs 一致）
STABLE_POLLS = 10        # 连续 10 次轮询(约4s)文本无变化判定完成
START_GRACE_MS = 3000    # 任务开始后的最短观察时间（与 content.js startGraceMs 一致）
ELEMENT_TIMEOUT_MS = 15000
HARD_STOP_MS = 300000    # 轮询硬上限，防止页面异常导致无限等待

# ---- 噪音清洗规则 ----
# DeepSeek 页面固定 UI 文案（欢迎语 / 模式徽标 / 页脚免责声明）
UI_NOISE = [
    "你好，让我们开始聊天吧",
    "晚上好，有什么我能帮你的吗？",
    "欢迎回来，随时开始吧",
    "深度思考",
    "智能搜索",
    "内容由 AI 生成，请仔细甄别",
    "AI-generated, for reference only",
    "内容由AI生成",
]
# 深度思考折叠块标题（DeepSeek 的 "Thought for N seconds" 中文版）
THOUGHT_RE = re.compile(r"已深度思考（用时[^）]*）")
# 网关 prompt_template 的包装标签回声：<system>…</system> / <user>…</user>
WRAPPER_RE = re.compile(r"<system>[\s\S]*?</system>|<user>[\s\S]*?</user>")


def extract_user_body(echo_prompt: str) -> str:
    """从网关包装后的 prompt 中取出 <user> 块正文（页面上会原样回显）。"""
    m = re.search(r"<user>\n?([\s\S]*?)\n?</user>", echo_prompt)
    return (m.group(1).strip() if m else "").strip()


def slice_response(new_region: str, echo_prompt: str) -> str:
    """从「发送后页面新增文本」中切出 AI 答案正文。

    结构（DeepSeek 实际渲染）：
        [会话标题行] <system>…</system> <user>\n正文\n</user> [空行] AI答案 … [页脚噪音]
    起点 = 用户消息正文之后的 </user> 闭合标签；标签缺失时退回用户正文起点
    （再由 clean_reply 兜底）。找不到任何包装标签时返回原文。
    """
    m = re.search(r"<user>\n?([\s\S]*?)\n?</user>", new_region)
    if m:
        return new_region[m.end():]
    user_body = extract_user_body(echo_prompt)
    if user_body:
        start = new_region.find(user_body)
        if start >= 0:
            tail = re.sub(r"^\s*(</user>)?\s*", "", new_region[start + len(user_body):])
            return tail
    return new_region


def clean_reply(new_region: str, echo_prompt: str = "") -> str:
    """把「发送后页面新增文本」清洗成干净的 AI 最终答案。

    处理顺序（与 content.js cleanReplyText 的思路一致）：
      1. 切出答案区（跳过会话标题 / 用户消息回显 / 包装标签）；
      2. 去 UI 噪音（欢迎语 / 模式徽标 / 免责声明 / 深度思考标题）；
      3. 去 <system>/<user> 包装标签回声（站点未渲染完整时兜底）；
      4. 压缩多余空行。
    """
    text = slice_response(new_region, echo_prompt)
    # 先整体删除「已深度思考（用时 N 秒）」标题，再删 UI 噪音里的「深度思考」
    # 徽标：顺序反了会先把标题拆成「已（用时 N 秒）」残留，THOUGHT_RE 再也匹配不上。
    text = THOUGHT_RE.sub("", text)
    for snippet in UI_NOISE:
        text = text.replace(snippet, "")
    text = WRAPPER_RE.sub("", text)
    text = re.sub(r"[ \t]*\n[ \t\n]+", "\n", text)
    return text.strip()


# ---------------------------------------------------------------- CDP 客户端
class CdpClient:
    """最小的 CDP over WebSocket 客户端：按 id 配对请求/响应，忽略事件推送。"""

    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self._ws = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None

    async def connect(self) -> None:
        self._ws = await websockets.connect(self.ws_url, max_size=None, open_timeout=15)
        self._reader_task = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            # 取消读循环时的 CancelledError / 关闭期异常均属正常收尾
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        await self._ws.close()

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._ws.recv()
                msg = json.loads(raw)
                mid = msg.get("id")
                # 无 id 的消息是 CDP 事件（Page.frameNavigated 等），忽略
                if mid is not None and mid in self._pending:
                    fut = self._pending.pop(mid)
                    if not fut.done():
                        fut.set_result(msg)
        except Exception:
            # WS 断开时读循环正常退出；此处不需要向上抛
            logger.debug("CDP 读循环结束")

    async def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self._next_id += 1
        mid = self._next_id
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[mid] = fut
        await self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        return await asyncio.wait_for(fut, timeout=timeout)

    async def evaluate(self, expression: str, timeout: float = 20.0) -> Any:
        msg = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        result = msg.get("result", {}).get("result", {})
        if result.get("type") == "undefined":
            return None
        return result.get("value")

    async def navigate(self, url: str) -> None:
        """跳转页面并等待新文档渲染就绪。"""
        await self.call("Page.navigate", {"url": url}, timeout=10.0)
        deadline = asyncio.get_event_loop().time() + 20.0
        while asyncio.get_event_loop().time() < deadline:
            state = await self.evaluate("document.readyState")
            if state == "complete":
                await asyncio.sleep(1.5)  # 给 React 首屏渲染留时间
                return
            await asyncio.sleep(0.4)
        raise TimeoutError("页面导航超时: " + url)


def find_tab_ws(host: str) -> str:
    with urllib.request.urlopen(CDP_HTTP + "/json", timeout=5) as resp:  # 固定本地 CDP 地址
        tabs = json.loads(resp.read())
    for tab in tabs:
        if tab.get("type") == "page" and host in tab.get("url", "") and tab.get("webSocketDebuggerUrl"):
            return tab["webSocketDebuggerUrl"]
    raise RuntimeError(f"CDP 中未找到 {host} 标签页（请先用 --remote-debugging-port=9222 启动 Chrome）")


async def sleep_ms(ms: int) -> None:
    await asyncio.sleep(ms / 1000.0)


# ---------------------------------------------------------------- 扩展侧逻辑
class FakeExtension:
    def __init__(self, cdp: CdpClient):
        self.cdp = cdp
        self.cancelled: set[str] = set()
        self._send_to_gateway = None  # 由 run_bridge 注入

    async def wait_for_input(self, timeout_ms: int) -> bool:
        deadline = asyncio.get_event_loop().time() + timeout_ms / 1000.0
        while asyncio.get_event_loop().time() < deadline:
            if await self.cdp.evaluate(
                "!!document.querySelector('textarea[placeholder*=\"DeepSeek\"], textarea')"
            ):
                return True
            await sleep_ms(300)
        return False

    async def handle_execute(self, msg: dict) -> None:
        rid = msg.get("request_id", "")
        self.cancelled.discard(rid)
        profile = msg.get("profile") or {}
        host = profile.get("host") or TARGET_HOST
        prompt = msg.get("prompt") or ""
        user_body = extract_user_body(prompt)
        loop = asyncio.get_event_loop()

        print(f"[cdp-ext] execute: request_id={rid} host={host} prompt长度={len(prompt)}", flush=True)
        print(f"[cdp-ext] user 消息前 40 字: {user_body[:40]!r}", flush=True)
        await self._send_to_gateway({"v": 1, "type": "accepted", "request_id": rid})

        try:
            # 1. 会话重置：页面不在站点根路径时导航回去（新对话页，对应 background.js）；
            #    清空残留输入框文本；拍摄发送前基线（用于计算「新回复区」）
            current_url = (await self.cdp.evaluate("location.href")) or ""
            root_url = SITE_ROOT if host == TARGET_HOST else f"https://{host}/"
            if current_url != root_url:
                await self.cdp.navigate(root_url)
            if not await self.wait_for_input(ELEMENT_TIMEOUT_MS):
                await self._send_to_gateway({"v": 1, "type": "error", "request_id": rid,
                                              "code": "selector_missing",
                                              "message": "未能识别输入框（等待 15s 后仍未出现）"})
                return
            old_value = await self.cdp.evaluate(
                "document.querySelector('textarea') && document.querySelector('textarea').value")
            if old_value:
                print(f"[cdp-ext] 清空残留输入框文本（{len(old_value)} 字符）", flush=True)
                await self.cdp.evaluate("document.querySelector('textarea').value = ''")
            pre_text = ((await self.cdp.evaluate("document.body.innerText")) or "").strip()

            # 2. 写入提示词（原生 setter + input 事件，绕过 React 受控组件拦截，
            #    与 content.js 的 getNativeSetter 思路一致）
            write_ok = await self.cdp.evaluate(f"""
              (() => {{
                const el = document.querySelector('textarea[placeholder*="DeepSeek"]')
                    || document.querySelector("textarea");
                if (!el) return "no-input";
                const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value");
                desc.set.call(el, {json.dumps(prompt)});
                el.dispatchEvent(new Event("input", {{ bubbles: true }}));
                return el.value.length === {len(prompt)};
              }})()
            """, timeout=15.0)
            print(f"[cdp-ext] 写入文本校验: {write_ok}", flush=True)
            if write_ok in (False, "no-input"):
                await self._send_to_gateway({"v": 1, "type": "error", "request_id": rid,
                                              "code": "write_failed", "message": "提示词写入输入框失败"})
                return

            # 3. 发送：DeepSeek 网页版默认 Enter 发送（未配置 sendSelector 时的回退行为）
            await sleep_ms(300)
            await self.cdp.evaluate("""(() => {
                const el = document.activeElement && document.activeElement.tagName === "TEXTAREA"
                    ? document.activeElement : document.querySelector("textarea");
                el.focus();
                el.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", code: "Enter",
                    keyCode: 13, which: 13, bubbles: true}));
                return true;
            })()""")

            # 4. 轮询 DOM：
            #    新回复区 = 当前全文去掉发送前基线前缀；基线前缀失效（如站点刷新）
            #    则回退取全文。完成判定 = 回复区非空（确认页面已渲染本轮 AI 答案）
            #    且连续 STABLE_POLLS 次无变化且过最短观察期。
            start = loop.time()
            last_text = ""
            stable = 0
            raw_now = ""
            while True:
                if rid in self.cancelled:
                    print(f"[cdp-ext] 任务 {rid} 已取消", flush=True)
                    await self._send_to_gateway({"v": 1, "type": "error", "request_id": rid,
                                                 "code": "canceled", "message": "任务已取消"})
                    return
                now = loop.time()
                raw_now = (await self.cdp.evaluate("document.body.innerText")) or ""
                new_region = raw_now[len(pre_text):] if raw_now.startswith(pre_text) else raw_now
                region = slice_response(new_region, prompt)
                if region.strip() and region != last_text:
                    last_text = region
                    stable = 0
                    print(f"[cdp-ext] 回复区增长：{len(region)} 字符", flush=True)
                else:
                    stable += 1
                stable_ms = stable * POLL_MS
                grace_passed = (now - start) * 1000 >= START_GRACE_MS
                if last_text.strip() and stable_ms >= STABLE_POLLS * POLL_MS and grace_passed:
                    print(f"[cdp-ext] 回复稳定 {stable_ms}ms，判定完成", flush=True)
                    break
                if (now - start) * 1000 > HARD_STOP_MS:
                    print("[cdp-ext] 等待 300s 未稳定，强制结束", flush=True)
                    break
                await sleep_ms(POLL_MS)

            # 5. 清洗噪音后回传（与 content.js 回传「干净文本」的约定一致）
            text = clean_reply(new_region, echo_prompt=prompt)
            if not text.strip():
                text = clean_reply(raw_now, echo_prompt=prompt)  # 页面结构异常兜底
            print(f"[cdp-ext] 回传 done：{len(text)} 字符，前 80 字: {text[:80]!r}", flush=True)
            await self._send_to_gateway({
                "v": 1, "type": "done", "request_id": rid,
                "text": text, "finish_reason": "stop",
            })
        except TimeoutError:
            await self._send_to_gateway({"v": 1, "type": "error", "request_id": rid,
                                         "code": "task_timeout", "message": "CDP 页面操作超时"})
        except Exception as exc:
            print(f"[cdp-ext] 任务 {rid} 异常: {exc}", file=sys.stderr, flush=True)
            await self._send_to_gateway({"v": 1, "type": "error", "request_id": rid,
                                         "code": "task_failed", "message": str(exc)})


async def run_bridge(cdp: CdpClient, self_test: bool = False) -> None:
    ext = FakeExtension(cdp)
    async with websockets.connect(GATEWAY_WS, max_size=None) as ws:
        async def send_gateway(payload: dict) -> None:
            await ws.send(json.dumps(payload))

        ext._send_to_gateway = send_gateway

        await send_gateway({"v": 1, "type": "hello", "client_id": "cdp-bridge-001",
                            "tab": {"url": SITE_ROOT, "title": "DeepSeek Chat"}})
        welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        print(f"[cdp-ext] 已连接网关，session={welcome.get('session_id')} type={welcome.get('type')}",
              flush=True)

        if self_test:
            import threading
            import urllib.request as ur

            def http_worker() -> None:
                payload = json.dumps({"model": "browser-proxy",
                                      "messages": [{"role": "user",
                                                   "content": "你好，请用一句话介绍你自己。"}]}).encode()
                req = ur.Request(
                    "http://127.0.0.1:8080/v1/chat/completions",
                    data=payload,
                    headers={"Content-Type": "application/json",
                             "X-OAP-Host": TARGET_HOST,
                             "X-OAP-Timeout": "120"},
                    method="POST",
                )
                with ur.urlopen(req, timeout=150) as resp:  # 自检请求固定指向本机网关
                    body = json.loads(resp.read())
                    print(f"\n[self-test] 非流式 HTTP {resp.status} 响应:", flush=True)
                    print(json.dumps(body, ensure_ascii=False, indent=2), flush=True)
                    content = (body.get("choices", [{}])[0].get("message", {})
                               .get("content") or "")
                    assert content.strip(), "回复内容为空！"  # 自检脚本
                    print("[self-test] 端到端验证通过 ✓", flush=True)

            threading.Thread(target=http_worker, daemon=True).start()

        exec_task: asyncio.Task | None = None
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                except TimeoutError:
                    continue
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "ping":
                    await send_gateway({"v": 1, "type": "heartbeat"})
                elif mtype == "execute":
                    if exec_task and not exec_task.done():
                        print("[cdp-ext] 浏览器忙，等待当前任务完成…", flush=True)
                        await exec_task
                    exec_task = asyncio.create_task(ext.handle_execute(msg))
                elif mtype == "cancel":
                    ext.cancelled.add(msg.get("request_id", ""))
                else:
                    print(f"[cdp-ext] 收到未处理消息: {mtype} -> {str(msg)[:120]}", flush=True)
        except websockets.exceptions.ConnectionClosed:
            print("[cdp-ext] 与网关的 ws 连接关闭", flush=True)
        finally:
            if exec_task and not exec_task.done():
                exec_task.cancel()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true",
                        help="连接网关后主动发起一次 chat.completions 请求做端到端验证")
    parser.add_argument("--host", default=TARGET_HOST)
    args = parser.parse_args()

    ws_url = find_tab_ws(args.host)
    print(f"[cdp-ext] CDP 目标标签页: {ws_url}", flush=True)
    cdp = CdpClient(ws_url)
    await cdp.connect()
    print(f"[cdp-ext] 页面状态: {await cdp.evaluate('document.readyState')}", flush=True)
    try:
        await run_bridge(cdp, self_test=args.self_test)
    finally:
        await cdp.close()


if __name__ == "__main__":
    asyncio.run(main())
