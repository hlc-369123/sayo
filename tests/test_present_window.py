"""回归：托盘菜单唤出窗口时必须解除「最小化」，否则界面根本看不见。

本机实测：QWidget 被最小化后再调 show()，isMinimized 仍为 True，
isVisible 却是 True —— 用户点了「设置」以后界面上什么都没发生，
只有任务栏图标在闪。旧实现正是 show() + raise_()，所以这是一个真实缺陷。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app.main import present_window  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_show_alone_does_not_restore_minimized(qapp):
    """先钉住 Qt 的行为，避免以后有人把 showNormal() 当成冗余删掉。"""
    win = QWidget()
    win.show()
    win.showMinimized()
    assert win.isMinimized()
    win.show()
    assert win.isMinimized()  # show() 不解除最小化


def test_present_window_restores_minimized_window(qapp):
    win = QWidget()
    win.show()
    win.showMinimized()
    assert win.isMinimized()
    present_window(win)
    assert not win.isMinimized()
    assert win.isVisible()
    win.close()


def test_present_window_shows_hidden_window(qapp):
    win = QWidget()
    assert not win.isVisible()
    present_window(win)
    assert win.isVisible()
    win.close()


def test_present_window_calls_activate_hook(qapp):
    called = []
    win = QWidget()
    present_window(win, lambda: called.append(1))
    assert called == [1]
    win.close()


def test_present_window_survives_activate_failure(qapp):
    """激活失败（例如 macOS 上没有 AppKit）不能连窗口一起打不开。"""
    def boom():
        raise RuntimeError("no AppKit")

    win = QWidget()
    present_window(win, boom)
    assert win.isVisible()
    win.close()
