"""审查回归用例：守卫 CDP 桥导入、模板占位符替换、超时解析与 lint 门禁。

运行：pytest tests/test_audit_regressions.py -q
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from main import CONFIG, resolve_timeout  # noqa: E402
from prompt_files import DEFAULT_PROMPT_TEMPLATE, _render, render_prompt_template  # noqa: E402
from protocol import error_type_for, http_status_for  # noqa: E402

# ---------------------------------------------------------------- CDP 桥可导入

def test_cdp_bridge_module_imports():
    """tools/cdp_bridge.py 曾因 evaluate() 注解里的 Any 未导入而导入即 NameError。"""
    path = ROOT / "tools" / "cdp_bridge.py"
    spec = importlib.util.spec_from_file_location("oap_cdp_bridge_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # 不应抛 NameError
    assert hasattr(module, "CdpClient")
    assert hasattr(module.CdpClient, "evaluate")
    assert module.extract_user_body("<user>\n正文\n</user>") == "正文"


def test_clean_reply_strips_noise():
    path = ROOT / "tools" / "cdp_bridge.py"
    spec = importlib.util.spec_from_file_location("oap_cdp_bridge_clean", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = (
        "<system>\n指令\n</system>\n<user>\n问题\n</user>\n"
        "已深度思考（用时 3 秒）\n答案正文\n内容由 AI 生成，请仔细甄别"
    )
    assert module.clean_reply(raw, "<user>\n问题\n</user>") == "答案正文"


# ---------------------------------------------------------------- 模板渲染

def test_render_keeps_literal_placeholders_in_system():
    """system 正文里的 {user} 字面量不能被下一轮占位符替换串改。"""
    system = "规则：把 {user} 当成变量名，不要展开"
    user = "真正的问题"
    text = _render(DEFAULT_PROMPT_TEMPLATE, system, user)
    assert "规则：把 {user} 当成变量名，不要展开" in text
    assert "<user>\n真正的问题\n</user>" in text
    assert "规则：把 真正的问题 当成变量名" not in text


def test_render_keeps_literal_placeholders_in_user():
    text = _render(DEFAULT_PROMPT_TEMPLATE, "指令", "请解释 {system} 与 {user} 的区别")
    assert "请解释 {system} 与 {user} 的区别" in text
    assert "<system>\n指令\n</system>" in text


def test_render_conditional_blocks_and_comments():
    template = (
        "# 注释行\n"
        "{{#system}}\n<system>{system}</system>\n{{/system}}\n"
        "<user>{user}</user>"
    )
    assert "注释行" not in _render(template, "", "问题")
    assert "<system>" not in _render(template, "", "问题")
    assert "<system>指令</system>" in _render(template, "指令", "问题")


def test_render_prompt_template_public_entry(monkeypatch):
    """固定模板内容：外部 prompt_template.txt 可能被用户合法定制（例如去掉
    {system} 占位符），不应让本用例因环境差异而失败。"""
    import prompt_files

    monkeypatch.setattr(
        prompt_files, "load_text",
        lambda filename, default="": DEFAULT_PROMPT_TEMPLATE,
    )
    text = render_prompt_template("规则：{user} 是字面量", "真正的问题")
    assert "规则：{user} 是字面量" in text
    assert "真正的问题" in text
    assert "<system>" in text


# ---------------------------------------------------------------- 超时解析

class _Headers:
    def __init__(self, **kwargs):
        self._data = kwargs

    def get(self, key, default=None):
        return self._data.get(key, default)


def test_resolve_timeout_default_and_valid():
    assert resolve_timeout(_Headers()) == CONFIG.request_timeout
    assert resolve_timeout(_Headers(**{"x-oap-timeout": "30"})) == 30.0
    assert resolve_timeout(_Headers(**{"x-oap-timeout": " 45 "})) == 45.0
    assert resolve_timeout(_Headers(**{"x-oap-timeout": "abc"})) == CONFIG.request_timeout


def test_resolve_timeout_clamps():
    assert resolve_timeout(_Headers(**{"x-oap-timeout": "1"})) == 5.0
    assert resolve_timeout(_Headers(**{"x-oap-timeout": "99999"})) == 3600.0


def test_resolve_timeout_rejects_nan_and_inf():
    """nan/inf 曾绕过 min/max 夹取，使 int(nan * 1000) 抛 ValueError → HTTP 500。"""
    for raw in ("nan", "NaN", "inf", "-inf", "Infinity"):
        value = resolve_timeout(_Headers(**{"x-oap-timeout": raw}))
        assert math.isfinite(value), f"{raw} 应回退到有限的默认超时"
        assert value == CONFIG.request_timeout


# ---------------------------------------------------------------- 协议映射

def test_error_mappings():
    assert http_status_for("invalid_request") == 400
    assert http_status_for("browser_timeout") == 504
    assert http_status_for("browser_busy") == 429
    assert http_status_for(None) == 500
    assert http_status_for("unknown_code") == 500
    assert error_type_for("invalid_request") == "invalid_request_error"
    assert error_type_for("browser_busy") == "rate_limit_error"


# ---------------------------------------------------------------- 消息解析

def test_parse_message_rejects_non_object_json():
    from protocol import parse_message

    assert parse_message("") is None
    assert parse_message("not json") is None
    assert parse_message("[1, 2]") is None
    assert parse_message("42") is None
    assert parse_message(json.dumps({"v": 1, "type": "hello"}))["type"] == "hello"
