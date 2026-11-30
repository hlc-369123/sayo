"""重复启动时的「唤醒已有实例」协议。

背景：单实例锁生效后，第二份进程会被拒绝并直接退出。此前只弹一个
「已在运行」的提示框，用户还得自己去任务栏 / 托盘里找那个窗口——
而 sayo 默认只有托盘图标（Windows 上还可能被折叠进「隐藏的图标」里），
于是体验上等于「点了图标，什么也没发生」。

本模块用一个纯文件的双向握手解决这件事：

    第二份进程                    已在运行的实例
    ─────────────────────────────────────────────
    写 wake.request(nonce) ──────▶ 轮询发现 nonce 变了
                                  把窗口唤到前台
    等到 wake.ack(nonce) ◀──────── 写 wake.ack(nonce)
    → 静默退出（窗口已经出现了）   → 继续正常使用

为什么不用 socket / 命名管道：
- 应用启动时会装离线守卫，封掉一切非 AF_UNIX 的连接，TCP 回环也不行；
- Windows 的命名管道要写一堆 ctypes 结构体，且无法在 Linux CI 上测。

文件握手没有这些约束：一次写不到 40 字节，轮询间隔 300ms，开销可以忽略；
拿不到 ack（对端是老版本、或数据目录不同）时调用方照旧弹提示框，行为不退化。
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

from ..config import logs_dir

REQUEST_FILE = "wake.request"
ACK_FILE = "wake.ack"

# 对端每 300ms 轮询一次，1.5s 足够覆盖一次 UI 卡顿；再长用户就开始觉得「卡住了」。
DEFAULT_TIMEOUT = 1.5


def _request_path() -> Path:
    return logs_dir() / REQUEST_FILE


def _ack_path() -> Path:
    return logs_dir() / ACK_FILE


def _write_atomic(path: Path, text: str) -> None:
    """先写临时文件再替换：对端可能正好读到写了一半的内容。"""
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


# ---------------------------------------------------------------- 第二份进程
def request_wake(timeout: float = DEFAULT_TIMEOUT) -> bool:
    """请求已有实例把窗口亮出来。返回 True 表示对方确实响应了。

    返回 False 时调用方应当退回「弹提示框」的老做法：可能对端是旧版本，
    也可能是另一个数据目录下的实例（那种情况本来就不该由它接管）。
    """
    nonce = uuid.uuid4().hex
    try:
        # 先清掉上一轮的 ack，否则可能把别人的旧回执当成本次响应
        _ack_path().unlink(missing_ok=True)
        _write_atomic(_request_path(), nonce)
    except OSError:
        return False

    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if _read_text(_ack_path()) == nonce:
            return True
        time.sleep(0.05)
    return False


# ------------------------------------------------------------- 已有实例一侧
class WakeListener:
    """轮询 wake.request 的读取端。

    状态（上次见过的 nonce）放在实例上而不是文件里：进程重启后文件里残留
    的旧 nonce 只会在第一次 poll 时被「认领」一次——但那时用户刚启动程序，
    把窗口亮出来也无害，所以不做额外处理。
    """

    def __init__(self) -> None:
        self._last: str = ""

    def poll(self) -> bool:
        """有新请求就返回 True，并记下 nonce（调用方随后必须 accept()）。"""
        nonce = _read_text(_request_path())
        if not nonce or nonce == self._last:
            return False
        self._last = nonce
        return True

    def accept(self) -> bool:
        """回执，告诉第二份进程「窗口已经亮出来了，你可以安心退出」。"""
        if not self._last:
            return False
        try:
            _write_atomic(_ack_path(), self._last)
            return True
        except OSError:
            return False
