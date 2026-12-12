# -*- coding: utf-8 -*-
"""通过 Chrome DevTools Protocol 探查 chat.deepseek.com 的 DOM。

用于在写/调试扩展选择器前，快速确认：
    - 页面是否已渲染（document.readyState / body 文本长度）；
    - 输入框候选（textarea / contenteditable 的类名、placeholder、可见性与尺寸）；
    - 按钮候选（前 20 个可见 button / role=button）。

用法：
    python3 cdp_probe.py                        # 查看输入框/按钮候选与页面状态
    python3 cdp_probe.py --expr "document.title" # 执行自定义 JS 并返回 JSON 化结果
"""
import argparse
import asyncio
import json
import sys
import urllib.request

try:
    import websockets
except ImportError:
    print("缺少 websockets 库，请先: pip install websockets", file=sys.stderr)
    sys.exit(1)


def list_tabs():
    with urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=5) as resp:
        return json.loads(resp.read())


PROBE_JS = r"""
(() => {
  const vis = el => {
    const s = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  };
  const inputs = Array.from(document.querySelectorAll(
    'textarea, input[type="text"], input[type="search"], [contenteditable="true"], [contenteditable=""]'))
    .filter(el => vis(el) && !el.disabled)
    .map(el => ({
      tag: el.tagName.toLowerCase(),
      ce: el.isContentEditable ? (el.getAttribute('contenteditable') ?? 'true') : null,
      cls: (el.className || '').toString().slice(0, 120),
      id: el.id || '',
      ph: el.getAttribute('placeholder') || '',
      aria: el.getAttribute('aria-label') || '',
      role: el.getAttribute('role') || '',
      rect: (() => { const r = el.getBoundingClientRect(); return {w: Math.round(r.width), h: Math.round(r.height), t: Math.round(r.top), l: Math.round(r.left)}; })()
    }));
  const buttons = Array.from(document.querySelectorAll('button, [role="button"]'))
    .filter(vis)
    .map(el => ({
      tag: 'button',
      cls: (el.className || '').toString().slice(0, 100),
      id: el.id || '',
      aria: el.getAttribute('aria-label') || '',
      txt: (el.innerText || '').trim().slice(0, 40)
    })).slice(0, 20);
  return {
    title: document.title,
    url: location.href,
    bodyTextLength: document.body.innerText.length,
    bodyTextHead: document.body.innerText.slice(0, 300),
    inputCount: inputs.length,
    inputs: inputs,
    buttons: buttons
  };
})()
"""


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--expr", help="要执行的自定义 JS 表达式（字符串结果建议 JSON.stringify）")
    parser.add_argument("--tab", default="chat.deepseek.com", help="按 URL 子串匹配目标标签页")
    args = parser.parse_args()

    tabs = [t for t in list_tabs() if t.get("type") == "page" and args.tab in t.get("url", "")]
    if not tabs:
        print(f"[probe] 未找到匹配 {args.tab!r} 的标签页")
        for t in list_tabs():
            print("   现有标签:", t.get("type"), t.get("url", "")[:80])
        sys.exit(2)
    target = tabs[0]
    expr = args.expr or PROBE_JS

    async with websockets.connect(target["webSocketDebuggerUrl"], max_size=None) as ws:
        # 单 id 即可：CDP 事件（无 id 消息）直接忽略
        await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                  "params": {"expression": expr, "returnByValue": True}}))
        for _ in range(50):
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg.get("id") == 1:
                result = msg.get("result", {}).get("result", {})
                value = result.get("value")
                if isinstance(value, str):
                    # 自定义表达式常返回 JSON 字符串，二次解析后打印更易读
                    try:
                        print(json.dumps(json.loads(value), ensure_ascii=False, indent=2))
                    except ValueError:
                        print(value)
                elif value is not None:
                    print(json.dumps(value, ensure_ascii=False, indent=2))
                else:
                    print(json.dumps(msg, ensure_ascii=False, indent=2))
                break


if __name__ == "__main__":
    asyncio.run(main())
