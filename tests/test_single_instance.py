"""GUI 单实例锁：防止 /Applications 正式版与 dist 构建副本同时运行。

两个实例会同时抢麦克风、注册同一组全局热键、互相静音/恢复系统输出，
录到的音频只剩零星尖峰 → 识别为空、文字不输出、历史无记录。

POSIX 用 flock；Windows 没有 flock，用内核命名互斥量（_acquire_gui_instance_lock_win）。
同一套用例在两个平台上都跑：此前整份测试在 Windows 上被跳过，Windows 版一直没有
单实例锁，多开几份就同时抢热键、同时录音。
"""
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app import main as main_mod

IS_WIN = sys.platform == "win32"

_PROJECT = str(Path(__file__).resolve().parents[1])

_CHILD = """
import sys
sys.path.insert(0, {project!r})
from app import main as m
print("ACQUIRED" if m._acquire_gui_instance_lock() else "BLOCKED")
"""


def _release_lock_in_this_process() -> None:
    """放掉本进程持有的锁：POSIX 关 fd，Windows 关互斥量句柄（等价于进程退出）。"""
    if IS_WIN:
        handle, main_mod._INSTANCE_MUTEX_HANDLE = main_mod._INSTANCE_MUTEX_HANDLE, None
        if handle:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(handle)
        return
    fd, main_mod._INSTANCE_LOCK_FD = main_mod._INSTANCE_LOCK_FD, None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _isolated_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    # Windows 的互斥量在登录会话内全局唯一：用一个随机名字，免得本机正开着 sayo 时，
    # 测试进程（以及它起的子进程）全被当成「第二个实例」。
    monkeypatch.setenv("SAYO_INSTANCE_MUTEX", "Local\\sayo.test." + uuid.uuid4().hex)
    yield
    _release_lock_in_this_process()


def _try_in_child(data_dir: Path) -> str:
    env = {**os.environ, "SAYO_DATA": str(data_dir)}
    out = subprocess.run(
        [sys.executable, "-c", _CHILD.format(project=_PROJECT)],
        env=env, capture_output=True, text=True, timeout=90)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_first_instance_acquires_and_creates_lock(tmp_path):
    assert main_mod._acquire_gui_instance_lock() is True
    if IS_WIN:
        assert main_mod._INSTANCE_MUTEX_HANDLE, "互斥量句柄必须一直持有，否则锁形同虚设"
    else:
        assert (tmp_path / "logs" / "sayo.instance.lock").exists()


def test_second_acquire_in_same_process_is_rejected(tmp_path):
    assert main_mod._acquire_gui_instance_lock() is True
    # POSIX：独立 fd 再次尝试，BSD flock 按 open file description 互斥
    # Windows：同名互斥量已存在即拒绝
    assert main_mod._acquire_gui_instance_lock() is False
    if IS_WIN:
        assert main_mod._INSTANCE_MUTEX_HANDLE, "被拒绝的那一次不能把已持有的句柄弄丢"


def test_second_process_rejected_while_first_holds_lock(tmp_path):
    assert main_mod._acquire_gui_instance_lock() is True
    assert _try_in_child(tmp_path) == "BLOCKED"


def test_child_acquires_when_no_instance_running(tmp_path):
    assert _try_in_child(tmp_path) == "ACQUIRED"


def test_lock_released_when_handle_closed(tmp_path):
    """进程退出（fd / 句柄关闭）后锁自动释放，不留过期锁。"""
    assert main_mod._acquire_gui_instance_lock() is True
    _release_lock_in_this_process()
    assert _try_in_child(tmp_path) == "ACQUIRED"


def test_cli_and_self_check_paths_skip_lock(monkeypatch):
    """--self-check / --file / --cli 不进入 GUI 分支，不应获取锁。"""
    called = []
    monkeypatch.setattr(main_mod, "_acquire_gui_instance_lock",
                        lambda: called.append(1) or True)
    monkeypatch.setattr(main_mod, "self_check", lambda s: 0)
    monkeypatch.setattr(main_mod, "run_cli", lambda s, f: 0)
    assert main_mod.main(["--self-check"]) == 0
    assert main_mod.main(["--file", "x.wav"]) == 0
    assert main_mod.main(["--cli"]) == 0
    assert not called


# ------------------------------------------- Windows 分支：用假的 kernel32，任何平台都能测
class _FakeKernel32:
    """CreateMutexW 的三种结果：新建成功（fresh）/ 已存在（exists）/ 失败（fail）。"""

    def __init__(self, result):
        self.result = result
        self.created_names = []
        self.closed = []
        self.last_error = 0

        def CreateMutexW(_attrs, _initial_owner, name):
            self.created_names.append(name)
            self.last_error = 183 if self.result == "exists" else 0
            return 0 if self.result == "fail" else 0x1234

        def CloseHandle(handle):
            self.closed.append(handle)
            return 1

        self.CreateMutexW = CreateMutexW   # 普通函数属性：argtypes / restype 可以直接挂
        self.CloseHandle = CloseHandle


def _fake_windows_mutex(monkeypatch, result):
    import ctypes
    fake = _FakeKernel32(result)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: fake, raising=False)
    # get_last_error 只有 Windows 自带：非 Windows 平台上属性不存在，raising=False 才能打桩
    monkeypatch.setattr(ctypes, "get_last_error", lambda: fake.last_error, raising=False)
    return fake


@pytest.fixture
def _fake_mutex_scope():
    """假的 kernel32 只在单个用例内生效；用例结束把假句柄清掉，别留给真实分支。"""
    before = main_mod._INSTANCE_MUTEX_HANDLE
    main_mod._INSTANCE_MUTEX_HANDLE = None
    yield
    main_mod._INSTANCE_MUTEX_HANDLE = before


def test_windows_branch_keeps_handle_for_new_mutex(monkeypatch, _fake_mutex_scope):
    fake = _fake_windows_mutex(monkeypatch, "fresh")
    assert main_mod._acquire_gui_instance_lock_win() is True
    assert main_mod._INSTANCE_MUTEX_HANDLE == 0x1234
    assert fake.closed == []
    # 名字来自环境变量（测试夹具设的随机名），未设置时才是正式名字
    assert fake.created_names == [os.environ.get("SAYO_INSTANCE_MUTEX") or main_mod._INSTANCE_MUTEX_NAME]


def test_windows_branch_rejects_existing_mutex(monkeypatch, _fake_mutex_scope):
    fake = _fake_windows_mutex(monkeypatch, "exists")
    main_mod._INSTANCE_MUTEX_HANDLE = 0xBeef   # 本进程早就持有的那份
    assert main_mod._acquire_gui_instance_lock_win() is False
    assert fake.closed == [0x1234], "只关这次新拿到的句柄"
    assert main_mod._INSTANCE_MUTEX_HANDLE == 0xBeef


def test_windows_branch_fails_open(monkeypatch, tmp_path, _fake_mutex_scope):
    """拿不到互斥量也不能拦住应用启动：放行，并留下日志。"""
    _fake_windows_mutex(monkeypatch, "fail")
    assert main_mod._acquire_gui_instance_lock_win() is True
    assert main_mod._INSTANCE_MUTEX_HANDLE is None
    log = tmp_path / "logs" / "runtime.log"
    assert log.exists() and "单实例锁初始化失败" in log.read_text(encoding="utf-8")


def test_windows_uses_mutex_instead_of_flock(monkeypatch):
    called = []
    monkeypatch.setattr(main_mod.sys, "platform", "win32")
    monkeypatch.setattr(main_mod, "_acquire_gui_instance_lock_win",
                        lambda: called.append(1) or True)
    assert main_mod._acquire_gui_instance_lock() is True
    assert called == [1]
