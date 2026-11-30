"""浮层错误提示的回归：必须自动收起，且不能误伤之后的录音浮层。

旧实现里没有任何东西把 error 状态切走。开始录音失败（最常见的是首次使用还没给
麦克风权限）之后不会有 done 状态来收场，浮层就一直留在屏幕顶部——跨 Space、置顶——
直到下一次成功的听写才消失；胶囊样式下还是一个没有文字、×/✓ 可点的空胶囊。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.ui.overlay import ERROR_HOLD_MS, RecordingOverlay  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _spin_until(predicate, timeout_ms: int = 3000) -> bool:
    """转事件循环直到条件成立或超时。"""
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    poll.start(10)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    poll.stop()
    return bool(predicate())


@pytest.fixture
def overlay(app):
    """把错误停留时间调短，免得每个用例干等 5 秒；用完归位，屏幕上不留浮层。"""
    made: list[RecordingOverlay] = []

    def make(style: str = "pill") -> RecordingOverlay:
        o = RecordingOverlay(overlay_style=style)
        o._error_hold_ms = 40
        made.append(o)
        return o

    yield make
    for o in made:
        o.set_state("idle")


def test_error_stays_long_enough_to_be_read():
    """停留时间是产品参数：太短等于看不见，太长又回到「常驻」。"""
    assert 3000 <= ERROR_HOLD_MS <= 8000


def test_pill_error_overlay_dismisses_itself(overlay):
    o = overlay("pill")
    o.set_state("error", "麦克风打开失败：PaErrorCode -9996")
    assert o._state == "error" and o.pill_window._visible

    assert _spin_until(lambda: o._state == "idle"), "错误提示到点必须自动收起"
    assert not o.pill_window._visible


def test_classic_error_overlay_dismisses_itself(overlay):
    o = overlay("classic")
    o.set_state("error", "麦克风打开失败：PaErrorCode -9996")
    assert o.text_window._text.startswith("麦克风打开失败")

    assert _spin_until(lambda: o._state == "idle"), "错误提示到点必须自动收起"
    assert o.text_window._text == "" and not o.wave_window._visible


def test_error_overlay_is_click_through(overlay):
    """错误状态下没有可确认 / 可取消的内容，胶囊不能拦鼠标。"""
    o = overlay("pill")
    o.set_state("error", "出错了")
    assert o.pill_window._visible
    assert o.pill_window._mouse_transparent is True


def test_new_recording_supersedes_pending_error_dismissal(overlay):
    """出错后马上又按快捷键：迟到的收起计时不能把录音浮层收掉。"""
    o = overlay("pill")
    o.set_state("error", "出错了")
    o.set_state("recording", "正在聆听…")

    _spin_until(lambda: False, timeout_ms=200)   # 等过错误的停留时间
    assert o._state == "recording" and o.pill_window._visible
    assert not o.pill_window._mouse_transparent


def test_error_during_recording_returns_to_recording(overlay):
    """录音途中出的错：提示收起后回到录音显示，而不是把还在进行的录音浮层收掉。"""
    o = overlay("classic")
    o.set_state("recording", "正在聆听…")
    o.set_state("error", "出错了")
    o.set_state("error", "又一条")            # 连续两条错误：仍记得之前在录音
    assert o._state == "error"

    assert _spin_until(lambda: o._state != "error")
    assert o._state == "recording" and o.wave_window._visible
