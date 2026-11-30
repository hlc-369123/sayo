"""重复启动的「唤醒已有实例」握手。

没有这一步时，用户再点一次图标只会看到「已在运行」的提示框，
必须自己去托盘里找窗口——而这恰恰是被反馈成「点了没反应」的场景。
"""
from __future__ import annotations

import threading

from app.core import instance_wake as wake


def test_no_request_means_no_wake(tmp_path, monkeypatch):
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    listener = wake.WakeListener()
    assert listener.poll() is False
    assert listener.accept() is False, "没认领过请求就不该回执"


def test_request_times_out_without_responder(tmp_path, monkeypatch):
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    assert wake.request_wake(timeout=0.2) is False


def test_request_and_ack_handshake(tmp_path, monkeypatch):
    """第二份进程等到回执才算成功；这是「静默退出」的判据。"""
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    result: dict[str, bool] = {}

    def _second_instance() -> None:
        result["woke"] = wake.request_wake(timeout=3.0)

    thread = threading.Thread(target=_second_instance, daemon=True)
    thread.start()

    listener = wake.WakeListener()
    deadline = 3.0
    import time
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if listener.poll():
            assert listener.accept() is True
            break
        time.sleep(0.02)
    else:
        raise AssertionError("始终没有读到 wake.request")

    thread.join(timeout=5)
    assert result.get("woke") is True


def test_same_request_is_only_picked_up_once(tmp_path, monkeypatch):
    """轮询不能重复触发：否则 300ms 一次的定时器会把窗口反复拉到前台。"""
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    listener = wake.WakeListener()
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs" / wake.REQUEST_FILE).write_text("abc123", encoding="utf-8")
    assert listener.poll() is True
    assert listener.poll() is False


def test_stale_ack_does_not_satisfy_new_request(tmp_path, monkeypatch):
    """上一轮遗留的回执不能被当成本次响应，否则第二份进程会误判为已唤醒。"""
    monkeypatch.setenv("SAYO_DATA", str(tmp_path))
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / wake.ACK_FILE).write_text("old-nonce", encoding="utf-8")
    assert wake.request_wake(timeout=0.2) is False


def test_unwritable_dir_returns_false(tmp_path, monkeypatch):
    """数据目录不可写时不能抛异常——启动流程必须能继续走到提示框。"""
    monkeypatch.setenv("SAYO_DATA", str(tmp_path / "nope" / "deeper"))
    (tmp_path / "nope").mkdir()
    # logs_dir() 会尝试 mkdir；这里让它失败以覆盖异常分支
    monkeypatch.setattr(wake, "logs_dir", lambda: tmp_path / "nope" / "deeper" / "logs")
    assert wake.request_wake(timeout=0.1) is False
