"""回归：浮层绘制不得泄漏对象引用（PySide6 6.12.0 的 none_dealloc 硬崩）。

PySide6-Essentials 6.12.0 的 QPainterPath.moveTo / lineTo(x, y) 每次调用都会多减一次
None 的引用计数。浮层靠这两个调用画曲线（经典样式每帧 128 次、胶囊样式每帧 40 次，
25 fps），Python 3.10 / 3.11 下几秒内就把计数耗尽，解释器以
「Fatal Python error: none_dealloc」直接中止——没有任何 Python 异常可以捕获。
当时的 174 项测试照样全绿，因为没有用例在浮层可见时转事件循环、触发真实绘制。

两道防线：
  1. 已知泄漏点的定点探测（只调用 40 次，代价最小）；
  2. 浮层真实重绘路径的端到端探测（防的是下次泄漏换了个地方）。
第 1 道命中时第 2 道直接跳过：继续重绘只会把测试进程整个带崩，
留不下任何失败信息。
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets")

import PySide6  # noqa: E402
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtGui import QPainterPath  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.ui.overlay import RecordingOverlay, _PillWindow, _TextWindow, _WaveWindow  # noqa: E402

# Python 3.12 起 None 是不朽对象，引用计数恒为 4294967295：既探测不到泄漏，也不会崩。
pytestmark = pytest.mark.skipif(
    sys.version_info >= (3, 12),
    reason="Python 3.12+ 的 None 是不朽对象，引用计数不变，此探测没有意义（也不会崩）")

_HINT = (f"PySide6 {PySide6.__version__} 的 QPainterPath.moveTo / lineTo(x, y) 泄漏 None 引用，"
         "浮层会在开始录音几秒后让解释器直接中止。"
         "请把 PySide6-Essentials 钉到 <6.12（见 requirements.txt）。")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------ 第 1 道：定点探测
def _point_overloads_drain_none() -> int:
    """已知泄漏点的引用降幅：正常是 0（允许个位数的解释器抖动），泄漏时是 -40。"""
    path = QPainterPath()
    before = sys.getrefcount(None)
    for _ in range(20):
        path.moveTo(1.0, 2.0)
        path.lineTo(3.0, 4.0)
    return sys.getrefcount(None) - before


@pytest.fixture(scope="module")
def point_overloads_drop(app) -> int:
    """整个模块只探测一次：命中泄漏后不能再让 None 的引用计数继续下降。"""
    return _point_overloads_drain_none()


def test_qpainterpath_point_overloads_do_not_leak_none(point_overloads_drop):
    assert point_overloads_drop > -10, (
        f"40 次调用后 None 引用计数下降了 {-point_overloads_drop}。{_HINT}")


# ------------------------------------------------------------ 第 2 道：真实绘制
def _count_paints(monkeypatch, window_cls) -> list[int]:
    """统计某个浮层窗口类真正被绘制的次数（确认绘制事件确实派发了，测试不是空转）。"""
    paints: list[int] = []
    original = window_cls.paintEvent

    def counting(self, event):
        paints.append(1)
        original(self, event)

    monkeypatch.setattr(window_cls, "paintEvent", counting)
    return paints


def _drain_while_painting(ms: int = 1200, abort_at: int = -150) -> int:
    """转事件循环让浮层按真实节拍重绘，返回期间 None 引用计数的最大降幅。

    一旦跌破 abort_at 立刻停止：真遇到泄漏时不把测试进程整个带崩，而是给出一条干净的失败。
    """
    before = sys.getrefcount(None)
    lowest = 0
    loop = QEventLoop()
    watchdog = QTimer()

    def _check():
        nonlocal lowest
        lowest = min(lowest, sys.getrefcount(None) - before)
        if lowest <= abort_at:
            loop.quit()

    watchdog.timeout.connect(_check)
    watchdog.start(25)
    QTimer.singleShot(ms, loop.quit)
    loop.exec()
    watchdog.stop()
    return lowest


def _paint_drain(monkeypatch, style: str, windows: dict) -> tuple[int, int, str]:
    """让指定样式的浮层录音并重绘。

    返回 (绘制总次数, None 引用计数的最大降幅, 各窗口绘制次数的说明)。
    """
    counts = {name: _count_paints(monkeypatch, cls) for name, cls in windows.items()}
    o = RecordingOverlay(overlay_style=style)
    try:
        o.set_state("recording", "正在聆听…")
        o.set_live_text("今天下午三点开会")
        drop = _drain_while_painting()
    finally:
        o.set_state("idle")
    detail = " + ".join(f"{name}窗口 {len(paints)} 次" for name, paints in counts.items())
    return sum(len(p) for p in counts.values()), drop, detail


def test_pill_overlay_painting_keeps_none_refcount(app, monkeypatch, point_overloads_drop):
    """出厂默认的胶囊样式：录音中持续重绘，None 引用计数必须稳定。"""
    if point_overloads_drop <= -10:
        pytest.skip("已知泄漏点已命中（见上一个用例的失败信息），不再重绘，避免进程被带崩")
    paints, drop, detail = _paint_drain(monkeypatch, "pill", {"胶囊": _PillWindow})
    if not paints:
        pytest.skip("当前平台没有派发绘制事件，无法验证真实绘制路径")
    assert drop > -150, f"{detail}，期间 None 引用计数下降了 {-drop}。{_HINT}"


def test_classic_overlay_painting_keeps_none_refcount(app, monkeypatch, point_overloads_drop):
    """经典样式：文字窗口与曲线窗口同时重绘，None 引用计数必须稳定。"""
    if point_overloads_drop <= -10:
        pytest.skip("已知泄漏点已命中（见上一个用例的失败信息），不再重绘，避免进程被带崩")
    paints, drop, detail = _paint_drain(monkeypatch, "classic",
                                        {"文字": _TextWindow, "曲线": _WaveWindow})
    if not paints:
        pytest.skip("当前平台没有派发绘制事件，无法验证真实绘制路径")
    assert drop > -150, f"{detail}，期间 None 引用计数下降了 {-drop}。{_HINT}"
