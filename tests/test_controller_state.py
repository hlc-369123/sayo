"""Controller 状态机回归（不依赖麦克风 / 模型 / 系统热键）。

只把与硬件相关的组件换成假的（录音器、识别流水线、实时预览），Controller 本身用
仓库原码。覆盖两类真实故障：
  · 识别或输出链路抛异常后 state 卡在 transcribing，快捷键从此没反应，只能重启应用；
  · 设置里改「按住快捷键说话」并保存后不生效，要重启应用。
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import Qt

from app import main as main_mod


class _Settings:
    """最小的 Settings 替身：只实现 Controller 用到的 get / set。"""

    def __init__(self, data=None):
        self._data = dict(data or {})

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value


class _Recorder:
    device_name = "fake-mic"
    auto_device_note = ""

    def __init__(self):
        self.starts = 0

    def start(self, *args, **kwargs):
        self.starts += 1

    def stop(self):
        return np.zeros(1600, dtype=np.float32)


class _Pipeline:
    """可注入异常的识别流水线。"""

    error: Exception | None = None

    def process(self, audio, **kwargs):
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text="你好", warnings=[], applied=[], duration_ms=1)


class _Live:
    """实时预览的替身：只计数。"""

    def __init__(self):
        self.starts = 0

    def start(self, snapshot):
        self.starts += 1

    def stop(self):
        pass


def _raise(exc):
    def _fn(*args, **kwargs):
        raise exc

    return _fn


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr(main_mod, "log_note", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_mod, "_log_output_event", lambda *args, **kwargs: None)
    settings = _Settings({"hotkey_dictate": "cmd+shift+space",
                          "hotkey_ask": "cmd+shift+e"})
    recorder, pipeline = _Recorder(), _Pipeline()
    asr = SimpleNamespace(check_models=lambda: (True, ""))
    monkeypatch.setattr(main_mod, "build_components",
                        lambda s: (None, asr, recorder, pipeline))
    monkeypatch.setattr(main_mod, "build_live_engine", lambda s: object())
    ctrl = main_mod.Controller(main_mod.AppSession(settings))
    ctrl.live = _Live()
    yield SimpleNamespace(ctrl=ctrl, settings=settings, recorder=recorder, pipeline=pipeline)
    ctrl.executor.shutdown(wait=True)


def _spy(ctrl, name):
    """按发送顺序收集 Controller 发出的某个信号（sig_state 只记状态名）。

    识别在工作线程里发信号；这里用 DirectConnection 当场回调，否则信号会排进 GUI
    事件队列，测试进程没有事件循环，永远收不到。
    """
    seen: list = []
    signal = getattr(ctrl.session, name)
    if name == "sig_state":
        signal.connect(lambda state, text: seen.append(state), Qt.DirectConnection)
    else:
        signal.connect(lambda payload: seen.append(payload), Qt.DirectConnection)
    return seen


# ---------------------------------------------------------------- 失败后必须复位
def test_failed_recognition_returns_to_idle_and_hotkey_works_again(rig):
    ctrl = rig.ctrl
    states, errors = _spy(ctrl, "sig_state"), _spy(ctrl, "sig_error")
    rig.pipeline.error = RuntimeError("boom（模拟解码异常）")
    ctrl.state = "recording"
    ctrl.stop()                         # 松开快捷键：transcribing，识别在 worker 线程里失败
    ctrl.executor.shutdown(wait=True)   # 等识别线程结束

    assert ctrl.state == "idle", "识别失败后必须回到 idle"
    assert states == ["transcribing", "idle"]
    assert len(errors) == 1 and "识别失败" in errors[0] and "boom" in errors[0]

    ctrl.toggle()                       # 用户再按一次快捷键
    assert ctrl.state == "recording" and rig.recorder.starts == 1


def test_failed_output_returns_to_idle(rig, monkeypatch):
    """粘贴失败、退而写剪贴板也失败：旧实现会把这个异常漏出去，永久卡死。"""
    ctrl = rig.ctrl
    states, errors = _spy(ctrl, "sig_state"), _spy(ctrl, "sig_error")
    monkeypatch.setattr(main_mod, "text_input_focused", lambda: True)
    monkeypatch.setattr(main_mod, "choose_output", lambda *a, **k: ("paste", "已写入输入框"))
    monkeypatch.setattr(main_mod, "insert_text", _raise(RuntimeError("粘贴失败")))
    monkeypatch.setattr(main_mod, "Clipboard",
                        SimpleNamespace(write=_raise(RuntimeError("剪贴板不可用"))))
    ctrl.state = "transcribing"
    ctrl.on_result(SimpleNamespace(text="你好", warnings=[], applied=[], duration_ms=1))

    assert ctrl.state == "idle", "输出失败后必须回到 idle"
    assert states == ["idle"]
    assert len(errors) == 1 and "文字输出失败" in errors[0]


def test_successful_output_still_reports_done(rig, monkeypatch):
    """正常路径不受影响：文字写进剪贴板、发 done、回到 idle。"""
    ctrl = rig.ctrl
    states, errors, written = _spy(ctrl, "sig_state"), _spy(ctrl, "sig_error"), []
    monkeypatch.setattr(main_mod, "text_input_focused", lambda: None)
    monkeypatch.setattr(main_mod.permissions, "accessibility_granted", lambda: True)
    monkeypatch.setattr(main_mod, "Clipboard", SimpleNamespace(write=written.append))
    ctrl.state = "transcribing"
    ctrl.on_result(SimpleNamespace(text="你好", warnings=["提示"], applied=["去填充词"],
                                   duration_ms=3))

    assert ctrl.state == "idle"
    assert states == ["done"] and errors == ["提示"]
    assert written == ["你好"]


# ---------------------------------------------------------------- 按住说话即时生效
def test_push_to_talk_takes_effect_after_save(rig):
    ctrl, commands = rig.ctrl, _spy(rig.ctrl, "sig_command")
    ctrl._hotkeys_suspended = True      # 设置窗口开着：与点「保存并应用」时一致，只更新绑定
    ctrl.setup_hotkeys()
    assert ctrl.push_to_talk is False

    rig.settings.set("push_to_talk", True)   # 勾选「按住快捷键说话」并保存
    ctrl.setup_hotkeys()                     # on_settings_saved → rebuild_hotkeys
    dictate = ctrl.hotkeys._bindings[0]
    assert ctrl.push_to_talk is True
    dictate.on_press()
    dictate.on_release()
    assert commands == ["begin", "stop"], "按住开始、松开结束"

    rig.settings.set("push_to_talk", False)  # 再改回去
    ctrl.setup_hotkeys()
    dictate = ctrl.hotkeys._bindings[0]
    assert ctrl.push_to_talk is False
    dictate.on_press()
    assert commands == ["begin", "stop", "toggle"], "回到「按一下开始、再按一下结束」"
