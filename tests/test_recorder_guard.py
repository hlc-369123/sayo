"""录音器输入流自检与设备自动回退：断流设备不能让听写静默失效。"""
from __future__ import annotations

import sys
import types

import pytest

from app.core import recorder as recorder_mod
from app.core.recorder import Recorder


def test_looks_silent_thresholds():
    # 没收到任何音频块（流没跑起来）
    assert Recorder._looks_silent(0, 0.0)
    # 块太少（流刚起或挂起）
    assert Recorder._looks_silent(3, 0.01)
    # 收到块但全零：强杀重启后 CoreAudio 流假死的典型表现
    assert Recorder._looks_silent(40, 0.0)
    # 有底噪 = 流是活的（真实麦克风安静时 rms ≈ 0.001~0.02）
    assert not Recorder._looks_silent(40, 0.0005)
    assert not Recorder._looks_silent(40, 0.02)


def test_looks_silent_detects_intermittent_stream():
    """蓝牙断流：零星爆音把 max_rms 抬到 0.13，旧逻辑会误判成「有声音」。

    实测 Ear Joy（蓝牙默认输入）35 块里 9 块精确为 0、25 块近零、
    只有 1 块 0.1379 —— 峰值 0.86、p90≈0.0002，人声根本没进流。
    """
    broken = [0.0] * 9 + [0.0001] * 25 + [0.1379]
    assert Recorder._looks_silent(35, max(broken), broken)
    healthy = [0.002, 0.006, 0.011, 0.0038, 0.005] * 8
    assert not Recorder._looks_silent(40, max(healthy), healthy)


def test_default_input_name_returns_nonempty_string():
    pytest.importorskip("sounddevice")
    name = Recorder.default_input_name()
    assert isinstance(name, str) and name


def _fake_stream_with_amps(monkeypatch, amps):
    """让 probe_input_device 收到构造好的波形，不碰真实硬件。"""
    import numpy as np

    fake = _install_fake_sounddevice(monkeypatch)

    class FakeStream:
        device = 0

        def __init__(self, **kwargs):
            self.callback = kwargs["callback"]
            self.blocksize = kwargs["blocksize"]
            self.finished_cb = kwargs.get("finished_callback")

        def start(self):
            abort_cls = recorder_mod._CALLBACK_ABORT
            for amp in amps:
                block = np.full((self.blocksize, 1), amp, dtype=np.float32)
                try:
                    self.callback(block, self.blocksize, None, None)
                except Exception:
                    # callback 采够时长后抛 CallbackAbort 主动结束流
                    if abort_cls is None:
                        raise
                    break
            if self.finished_cb:
                self.finished_cb()

        def stop(self):
            pass

        def close(self):
            pass

    fake.InputStream = FakeStream
    monkeypatch.setattr(recorder_mod.time, "sleep", lambda _s: None)


def test_probe_rejects_intermittent_bluetooth_stream(monkeypatch):
    _fake_stream_with_amps(monkeypatch, [0.0] * 5 + [0.0001] + [0.1379])
    assert recorder_mod.probe_input_device(0) == 0.0


def test_probe_accepts_real_mic_with_startup_transient(monkeypatch):
    # 开流瞬间有两块全零是正常现象，不能因此把内置麦克风判成坏设备
    _fake_stream_with_amps(monkeypatch,
                           [0.0094, 0.0, 0.0, 0.0016, 0.006, 0.0044, 0.0046, 0.0114])
    score = recorder_mod.probe_input_device(0)
    assert score is not None and score >= 0.6


# ------------------------------------------------------------- 设备自检 / 回退
DEVICES = [
    {"name": "Ear Joy", "max_input_channels": 1, "max_output_channels": 2,
     "default_samplerate": 16000.0},
    {"name": "MacBook Air扬声器", "max_input_channels": 0, "max_output_channels": 2,
     "default_samplerate": 44100.0},
    {"name": "MacBook Air麦克风", "max_input_channels": 1, "max_output_channels": 0,
     "default_samplerate": 44100.0},
    {"name": "Omi Recorder Audio Driver", "max_input_channels": 2,
     "max_output_channels": 2, "default_samplerate": 44100.0},
]


def _install_fake_sounddevice(monkeypatch, devices=DEVICES):
    """注入假的 sounddevice，测试不依赖本机音频硬件。"""

    def query_devices(*args, **kwargs):
        kind = kwargs.get("kind")
        if args and isinstance(args[0], str):
            kind = args[0]
        if "device" in kwargs:
            return devices[int(kwargs["device"])]
        if kind == "input":
            return next(d for d in devices if d["max_input_channels"] > 0)
        if kind == "output":
            return next(d for d in devices if d["max_output_channels"] > 0)
        return devices

    class FakeStream:
        device = 2

        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    fake = types.SimpleNamespace(
        query_devices=query_devices,
        default=types.SimpleNamespace(device=(0, 1)),
        InputStream=FakeStream,
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return fake


def test_auto_input_device_skips_broken_default(monkeypatch):
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice(monkeypatch)
    scores = {0: 0.03, 2: 1.0, 3: 0.0}
    monkeypatch.setattr(recorder_mod, "probe_input_device",
                        lambda idx, seconds=0.18: scores.get(idx, 0.0))
    idx, note = Recorder({}).auto_input_device()
    assert idx == 2
    assert "已自动切换" in note and "MacBook Air麦克风" in note


def test_auto_input_device_keeps_healthy_default(monkeypatch):
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice(monkeypatch)
    monkeypatch.setattr(recorder_mod, "probe_input_device",
                        lambda idx, seconds=0.18: 1.0)
    idx, note = Recorder({}).auto_input_device()
    assert idx is None and note == ""


def test_auto_input_device_result_is_cached(monkeypatch):
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice(monkeypatch)
    calls = []

    def probe(idx, seconds=0.18):
        calls.append(idx)
        return 1.0

    monkeypatch.setattr(recorder_mod, "probe_input_device", probe)
    rec = Recorder({})
    rec.auto_input_device()
    rec.auto_input_device()
    assert calls == [0]  # 第二次直接命中缓存，不会给录音引入探测延迟


def test_auto_input_device_nonblocking_never_probes(monkeypatch):
    """按键→录音路径绝不等待设备探测（实测冷缓存探测要 ~573ms）。

    blocking=False 时即使缓存为空/过期也只能返回 None 或旧值，
    不能调用 probe_input_device；真正的探测交给启动预热线程。
    """
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice(monkeypatch)

    def should_not_run(*_a, **_k):
        raise AssertionError("录音路径不应同步探测设备")

    monkeypatch.setattr(recorder_mod, "probe_input_device", should_not_run)
    idx, note = Recorder({}).auto_input_device(blocking=False)
    assert idx is None and note == ""


def test_auto_input_device_nonblocking_uses_stale_cache(monkeypatch):
    """缓存过期时也沿用旧值，不让按键等待，也不丢掉已选好的备用设备。"""
    _install_fake_sounddevice(monkeypatch)
    import time as _t
    rec = Recorder({})
    sig = rec._device_signature()
    Recorder.invalidate_device_cache()
    Recorder._device_cache[sig] = (_t.time() - 99999, 2, "已自动切换到备用麦")

    def should_not_run(*_a, **_k):
        raise AssertionError("过期缓存不应触发同步探测")

    monkeypatch.setattr(recorder_mod, "probe_input_device", should_not_run)
    idx, note = rec.auto_input_device(blocking=False)
    assert idx == 2 and "备用麦" in note


def test_shares_output_device_true_for_bluetooth(monkeypatch):
    _install_fake_sounddevice(monkeypatch)
    assert Recorder.shares_output_device() is True


def test_start_honours_configured_input_device(monkeypatch):
    """设置里选的麦克风必须真正传给输入流（此前该配置从未被读取）。"""
    seen = []
    fake = _install_fake_sounddevice(monkeypatch)

    class FakeStream:
        device = 2

        def __init__(self, **kwargs):
            seen.append(kwargs.get("device"))

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    fake.InputStream = FakeStream
    monkeypatch.setattr(Recorder, "_start_guard", lambda self: None)
    rec = Recorder({"input_device": 2})
    rec.start()
    assert seen == [2]
    rec.stop()


# ------------------------------------- 首选设备打不开时的回退（取自一台 Windows 笔记本的真实设备表）
# (主机 API 序号, 名称, 输入声道, 输出声道)。这台机器上系统默认输入收不到声音，
# 可用的是 WDM-KS 上的「麦克风阵列 2」——一条独占的内核流，被别的实例占用就打不开。
WIN_DEVICES = [
    (0, "Microsoft Sound Mapper - Input", 2, 0),              # 0  MME 映射器：系统默认的别名
    (0, "麦克风阵列 (Synaptics Audio)", 4, 0),                # 1  系统默认输入
    (1, "主声音捕获驱动程序", 2, 0),                          # 2  DirectSound 主设备：别名（中文名）
    (1, "麦克风阵列 (Synaptics Audio)", 4, 0),                # 3  默认设备的 DirectSound 入口
    (2, "麦克风阵列 (Synaptics Audio)", 2, 0),                # 4  默认设备的 WASAPI 入口
    (2, "Input (Synaptics Audio output)", 2, 0),              # 5  内核流
    (3, "麦克风 2 (Synaptics Audio capture)", 4, 0),          # 6  内核流
    (3, "麦克风阵列 2 (Synaptics Audio capture)", 4, 0),      # 7  内核流，实测可用
    (3, "耳机 (Redmi Buds)", 1, 2),                           # 8  蓝牙耳机
]
HOST_APIS = ["MME", "Windows DirectSound", "Windows WASAPI", "Windows WDM-KS"]
DEFAULT, WORKING = 1, 7


def _install_fake_sounddevice_win(monkeypatch, busy=(), devices=None, default_input=DEFAULT):
    """按真实设备表搭的 sounddevice 替身；busy 里的设备打不开（内核流被别的实例占用）。

    返回 opened：每次开流请求的设备索引，None 表示系统默认。
    """
    devices = WIN_DEVICES if devices is None else devices
    opened = []

    def to_dict(i):
        api, name, cin, cout = devices[i]
        return {"name": name, "hostapi": api, "max_input_channels": cin,
                "max_output_channels": cout, "default_samplerate": 48000.0}

    def query_devices(*args, **kwargs):
        if "device" in kwargs:
            return to_dict(int(kwargs["device"]))
        if kwargs.get("kind") == "input":
            return to_dict(default_input)
        if kwargs.get("kind") == "output":
            return next(to_dict(i) for i in range(len(devices)) if devices[i][3] > 0)
        return [to_dict(i) for i in range(len(devices))]

    def query_hostapis(index=None):
        if index is None:
            return [{"name": n} for n in HOST_APIS]
        return {"name": HOST_APIS[index]}

    class FakeStream:
        def __init__(self, device=None, **_kwargs):
            opened.append(device)
            real = default_input if device is None else device  # PortAudio 把 None 换成默认索引
            if real in busy:
                raise OSError(f"[PaErrorCode -9966] {devices[real][1]} unavailable")
            self.device = real

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

        def abort(self):
            pass

    fake = types.SimpleNamespace(
        query_devices=query_devices,
        query_hostapis=query_hostapis,
        default=types.SimpleNamespace(device=(default_input, 0)),
        InputStream=lambda **kwargs: FakeStream(**kwargs),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    monkeypatch.setattr(Recorder, "_start_guard", lambda self: None)
    return opened


def _stop_quickly(rec):
    """不等 stop() 里的 2 秒兜底：直接告诉它流已经 inactive。"""
    rec._inactive_event.set()
    rec.stop()


def _cache_choice(rec, idx, note="说明"):
    import time as _t
    Recorder._device_cache[rec._device_signature()] = (_t.time(), idx, note)


def test_default_aliases_are_never_backup_candidates(monkeypatch):
    """声音映射器和「主声音捕获驱动程序」都只是系统默认的别名，默认收不到声音时换过去等于没换。
    后者在中文系统上是中文名：必须按位置判断才排除得了。"""
    _install_fake_sounddevice_win(monkeypatch)
    names = [name for _idx, name in Recorder._input_candidates(DEFAULT)]
    assert "Microsoft Sound Mapper - Input" not in names
    assert "主声音捕获驱动程序" not in names
    assert names == ["麦克风阵列 (Synaptics Audio)", "麦克风阵列 (Synaptics Audio)",
                     "麦克风 2 (Synaptics Audio capture)", "麦克风阵列 2 (Synaptics Audio capture)",
                     "Input (Synaptics Audio output)", "耳机 (Redmi Buds)"]


def test_busy_backup_device_falls_to_next_candidate_not_dead_default(monkeypatch):
    """自动选出的备用设备被占用（多开一个实例就会这样）：先试其余候选，不能悄悄掉回
    刚被自检判为「收不到声音」的系统默认。"""
    Recorder.invalidate_device_cache()
    opened = _install_fake_sounddevice_win(monkeypatch, busy={3, 4, 6, WORKING})
    rec = Recorder({})
    _cache_choice(rec, WORKING, "系统默认输入收不到声音，已自动切换到备用麦")

    rec.start()
    # 3 / 4 / 6 是默认设备的其他入口和打不开的内核流；2 是别名，根本不试
    assert opened == [WORKING, 3, 4, 6, 5]
    assert rec.device_name == "Input (Synaptics Audio output)"
    assert "麦克风阵列 2 (Synaptics Audio capture)" in rec.auto_device_note
    assert "Input (Synaptics Audio output)" in rec.auto_device_note
    _stop_quickly(rec)

    # 换成的设备已记进缓存：之后的录音直接用它，不再把打不开的设备试一遍
    rec.start()
    assert opened[-1] == 5
    _stop_quickly(rec)


def test_all_candidates_busy_falls_back_to_default_with_note(monkeypatch):
    Recorder.invalidate_device_cache()
    opened = _install_fake_sounddevice_win(monkeypatch, busy={3, 4, 6, WORKING, 5, 8})
    rec = Recorder({})
    _cache_choice(rec, WORKING)
    rec.start()
    assert opened == [WORKING, 3, 4, 6, 5, 8, None]
    assert rec.device_name == "麦克风阵列 (Synaptics Audio)"
    assert "已回退系统默认" in rec.auto_device_note
    _stop_quickly(rec)


def test_configured_device_unavailable_keeps_default_fallback(monkeypatch):
    """设置里手动指定的麦克风打不开：维持原行为，直接回退系统默认，不擅自换别的麦。"""
    Recorder.invalidate_device_cache()
    opened = _install_fake_sounddevice_win(monkeypatch, busy={WORKING})
    rec = Recorder({"input_device": WORKING})
    rec.start()
    assert opened == [WORKING, None]
    assert rec.device_name == "麦克风阵列 (Synaptics Audio)"
    assert "已回退系统默认" in rec.auto_device_note
    _stop_quickly(rec)


def test_probe_never_switches_to_a_default_alias(monkeypatch):
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice_win(monkeypatch)
    probed = []

    def probe(idx, seconds=0.18):
        probed.append(idx)
        return 1.0 if idx in (2, 8) else 0.0   # 别名和耳机「健康」，其余都不健康

    monkeypatch.setattr(recorder_mod, "probe_input_device", probe)
    idx, note = Recorder({}).auto_input_device()
    assert probed == [DEFAULT, 3, 4, 6, WORKING, 5, 8], "别名（2）不应被探测"
    assert idx == 8 and "耳机 (Redmi Buds)" in note


def test_probe_remembers_working_device_by_name(monkeypatch):
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice_win(monkeypatch)
    monkeypatch.setattr(recorder_mod, "probe_input_device",
                        lambda idx, seconds=0.18: 1.0 if idx == WORKING else 0.0)
    Recorder({}).auto_input_device()
    assert Recorder._last_good_name == "麦克风阵列 2 (Synaptics Audio capture)"


def test_cache_miss_reuses_last_working_device_by_name(monkeypatch):
    """设备列表变了、缓存对不上：按名字找回上次可用的设备（索引已经变了），不直接掉回
    刚被判定没声音的系统默认，也不在按键路径上做同步探测。"""
    Recorder.invalidate_device_cache()
    _install_fake_sounddevice_win(
        monkeypatch,
        devices=[(0, "新插入的 USB 麦克风", 1, 0)] + WIN_DEVICES,
        default_input=DEFAULT + 1)
    Recorder._last_good_name = "麦克风阵列 2 (Synaptics Audio capture)"

    def should_not_run(*_a, **_k):
        raise AssertionError("录音路径不应同步探测设备")

    monkeypatch.setattr(recorder_mod, "probe_input_device", should_not_run)
    idx, note = Recorder({}).auto_input_device(blocking=False)
    assert idx == WORKING + 1 and "麦克风阵列 2 (Synaptics Audio capture)" in note


def test_invalidate_device_cache_forgets_last_working_device():
    Recorder._last_good_name = "x"
    Recorder.invalidate_device_cache()
    assert Recorder._last_good_name is None


# ---------------------------------------------------------------- 安静环境 / 静音流判定时机
def test_silence_at_the_start_of_a_recording_is_not_a_dead_stream():
    """用户按下快捷键后先想一想再开口很正常；安静房间里麦克风送来的是极小的底噪，甚至
    精确的 0（有的处理链路在人不出声时就这样）。此前按「1.5 秒后仍无正常电平」判假死并
    自动重开，实测一天 26 次录音有 16 次被误掐。现在要等够 _SILENT_CHECK_S 秒才判定。"""
    check = Recorder._silent_stream_detected
    quiet = [0.00003] * 32                                   # 安静房间的真实底噪
    zeros = [0.0] * 32                                       # 处理链路在人不出声时输出的精确 0
    late_speech = [0.00003] * 24 + [0.03, 0.05, 0.04, 0.06]  # 1.2 秒后才开口
    for blocks in (quiet, zeros, late_speech):
        assert check(1.6, len(blocks), max(blocks), blocks) is False
    assert check(3.0, len(quiet), max(quiet), quiet) is False
    assert check(5.9, len(zeros), 0.0, zeros) is False
    # 一直没声音：6 秒后才判定（重开一次无害，本来就没录到话）
    assert check(6.1, len(quiet), max(quiet), quiet) is True
    assert check(6.1, len(zeros), 0.0, zeros) is True
    # 开口之后：不判定
    talking = late_speech + [0.04] * 100
    assert check(6.1, len(talking), max(talking), talking) is False


def test_stream_that_delivers_nothing_is_reported_right_away():
    assert Recorder._silent_stream_detected(1.0, 0, 0.0, []) is False
    assert Recorder._silent_stream_detected(1.6, 0, 0.0, []) is True
    assert Recorder._silent_stream_detected(1.6, 3, 0.0, [0.0, 0.0, 0.0]) is True


def test_intermittent_stream_is_still_detected_after_the_grace_period():
    broken = [0.0] * 9 + [0.0001] * 25 + [0.1379]
    assert Recorder._silent_stream_detected(6.1, len(broken), max(broken), broken) is True
    healthy = [0.002, 0.006, 0.011, 0.0038, 0.005] * 8
    assert Recorder._silent_stream_detected(6.1, len(healthy), max(healthy), healthy) is False


def test_probe_only_rejects_the_intermittent_pattern(monkeypatch):
    """电平低说明不了设备坏了：安静房间里好的麦克风送来的也是 0 或极小值。探测只识别
    「几乎全是接近 0 的块 + 零星爆音」这种明确的坏形态，其余一律视为可用。"""
    _fake_stream_with_amps(monkeypatch, [0.0, 0.0] + [0.00003] * 8)
    assert recorder_mod.probe_input_device(0) >= recorder_mod._HEALTHY_RATIO
    _fake_stream_with_amps(monkeypatch, [0.0] * 10)
    assert recorder_mod.probe_input_device(0) >= recorder_mod._HEALTHY_RATIO
    _fake_stream_with_amps(monkeypatch, [0.0, 0.0] + [0.0001] * 3 + [0.13])
    assert recorder_mod.probe_input_device(0) == 0.0


def test_start_waits_for_the_previous_stream_to_close(monkeypatch):
    """自动重开：上一轮的后台关闭线程还没结束时，start() 先等它，而不是立刻去抢同一个设备。"""
    import threading
    import time
    rec = Recorder({})
    gate = threading.Event()
    rec._close_worker = threading.Thread(target=gate.wait, daemon=True)
    rec._close_worker.start()
    opened = []

    class Stream:
        device = 1

        def __init__(self, **_kw):
            opened.append(time.monotonic())

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    _install_fake_sounddevice_win(monkeypatch)
    sys.modules["sounddevice"].InputStream = lambda **kw: Stream(**kw)
    monkeypatch.setattr(Recorder, "_start_guard", lambda self: None)
    threading.Timer(0.4, gate.set).start()         # 关闭线程 0.4 秒后才结束
    t0 = time.monotonic()
    rec.start()
    try:
        assert opened and opened[0] - t0 >= 0.35, "没有等上一轮的流关闭就去开新的"
        assert rec._close_worker is None
    finally:
        rec._inactive_event.set()
        rec.stop()
