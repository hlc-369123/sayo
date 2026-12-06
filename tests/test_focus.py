"""焦点判定与智能输出分支（用假的辅助功能 API，不触碰真实系统权限）。"""
from __future__ import annotations

import sys
import types

from app.platform import focus


def _fake_ax(monkeypatch, role, extra=None):
    fake = types.ModuleType("ApplicationServices")

    def create():
        return object()

    def copy(el, name, _unused):
        if name == "AXFocusedUIElement":
            return (0, object())
        if name == "AXRole":
            return (0, role)
        if extra and name in extra:
            return (0, extra[name])
        return (1, None)

    fake.AXUIElementCreateSystemWide = create
    fake.AXUIElementCopyAttributeValue = copy
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake)
    monkeypatch.setattr(focus.sys, "platform", "darwin")


def test_text_field_is_input(monkeypatch):
    _fake_ax(monkeypatch, "AXTextField")
    assert focus.text_input_focused() is True


def test_secure_and_text_area_are_input(monkeypatch):
    for role in ("AXSecureTextField", "AXTextArea", "AXSearchField", "AXComboBox"):
        _fake_ax(monkeypatch, role)
        assert focus.text_input_focused() is True


def test_window_or_button_is_not_input(monkeypatch):
    for role in ("AXWindow", "AXButton", "AXStaticText", "AXList"):
        _fake_ax(monkeypatch, role)
        assert focus.text_input_focused() is False


def test_browser_editable_area(monkeypatch):
    _fake_ax(monkeypatch, "AXWebArea", {"AXRoleDescription": "text entry area"})
    assert focus.text_input_focused() is True


def test_unknown_role_keeps_default_behavior(monkeypatch):
    _fake_ax(monkeypatch, "AXWebArea")
    assert focus.text_input_focused() is None


def test_non_mac_returns_none(monkeypatch):
    monkeypatch.setattr(focus.sys, "platform", "linux")
    assert focus.text_input_focused() is None
    assert "无法判断" in focus.describe()


def test_choose_output_matrix():
    assert focus.choose_output(True)[0] == "paste"
    # 明确不在输入框（False）：永远只写剪贴板，这是堵「桌面粘成文件」的关键
    assert focus.choose_output(False)[0] == "clipboard"
    # 判不准（None）+ 默认 unknown=paste → 粘贴（优先出字，修微信不出字）
    assert focus.choose_output(None)[0] == "paste", "判不准时默认粘贴，保证出字"
    assert focus.choose_output(None, unknown="clipboard")[0] == "clipboard", "判不准可选保守"
    assert focus.choose_output(None, smart=False)[0] == "paste", "关闭智能输出应恢复原行为"
    assert "已写入输入框" in focus.choose_output(None)[1]


def test_false_always_clipboard_even_when_unknown_paste():
    """明确不在输入框（False）时，无论 unknown 是 paste 还是 clipboard，都只写剪贴板。

    回归：这是「桌面/Finder 不粘出文件」的核心保证——只要探测到焦点明确落在
    非输入框控件，就绝不模拟 ⌘V（模拟 ⌘V 在桌面会粘成桌面文件）。
    """
    assert focus.choose_output(False, unknown="paste")[0] == "clipboard"
    assert focus.choose_output(False, unknown="clipboard")[0] == "clipboard"


def test_default_unknown_policy_is_paste():
    """焦点判不准（None，微信/Electron 常拒绝 AX 查询）时默认粘贴，保证出字。

    回归：上一版曾把默认改成 clipboard 修「桌面粘成文件」，但那把 None 和 False
    混为一谈，导致微信里判不准时不出字。现核心契约：None 默认 paste（出字），
    False 才 clipboard（桌面不粘），两者分开。锁住默认值为 paste。
    """
    from app.config import DEFAULT_SETTINGS
    assert DEFAULT_SETTINGS["smart_output_when_unknown"] == "paste"
    # 判不准 + 配置默认值 → 粘贴（微信场景出字）
    assert focus.choose_output(
        None, smart=True,
        unknown=DEFAULT_SETTINGS["smart_output_when_unknown"],
    )[0] == "paste"
    # 明确不在输入框 → 仍只剪贴板（桌面不粘文件），不受默认值影响
    assert focus.choose_output(
        False, smart=True,
        unknown=DEFAULT_SETTINGS["smart_output_when_unknown"],
    )[0] == "clipboard"
    # 真正在输入框里（focused=True）不受影响，仍自动粘贴
    assert focus.choose_output(
        True, smart=True,
        unknown=DEFAULT_SETTINGS["smart_output_when_unknown"],
    )[0] == "paste"
