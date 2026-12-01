"""本地麦克风采集：16 kHz / 单声道 / float32，内存处理，不落盘（除非用户开启留存）。

灵敏度设计：
  · 自适应噪声底 + 可配置 VAD 阈值（在 ASR 侧）
  · 温和增益由识别前端统一处理（先判断是否有语音，避免放大底噪）
  · 实时电平回调驱动悬浮指示条
  · 可配置「说完静音 N 秒自动结束」
"""
from __future__ import annotations

import threading
import time
import wave
from pathlib import Path

import numpy as np

from ..config import AUDIO_DIR, CHANNELS, SAMPLE_RATE

# 延迟取 CallbackAbort：sounddevice 是可选运行依赖，导入失败时退化为「不再
# 采集」，由 stop() 的 finished 等待/兜底保证不死锁。
try:
    from sounddevice import CallbackAbort as _CALLBACK_ABORT  # type: ignore
except Exception:  # pragma: no cover - 无 PortAudio 的环境（构建/部分测试）
    _CALLBACK_ABORT = None

# ---- 输入设备健康探测 ----------------------------------------------------
# 真实麦克风即使环境很安静，每个音频块也带着微小的非零底噪：有环境噪声时 rms≈0.001~0.02，
# 在安静的房间里可以低到 0.00003；有的音频处理链路在人不出声时干脆输出精确的 0。
# 断流的蓝牙链路 / 失效的虚拟声卡则是「大部分块接近 0 + 零星爆音」。
# 所以「电平低」说明不了设备坏了——凭电平没法把「安静房间里的好麦克风」和坏设备区分开，
# 误换设备的代价比不换更大。这里只识别断续流这种明确的坏形态。
_PROBE_SECONDS = 0.35
_PROBE_FLOOR = 0.0005      # 「正常电平」的块的最低电平
_PROBE_ALIVE = 0.00002     # 「带着底噪」的块的最低电平（数字静音是精确的 0）
_PROBE_NEAR_ZERO = 0.00015 # 「接近 0」的块的最高电平：断续流里夹在爆音之间的那些块
_PROBE_POP = 0.02          # 远高于正常电平的孤立块：断流链路常见的零星爆音
_HEALTHY_RATIO = 0.6       # 探测得分 ≥ 此值才算可用输入设备
# 静音流判定看时间而不是看电平：用户按下快捷键后先想一想再开口很正常，安静房间里麦克风
# 送来的本来就是 0 或极小的值。此前按「1.5 秒后仍无正常电平」判假死并自动重开，实测
# 安静环境下一天 26 次录音有 16 次被误掐。等够这么久仍然一点声音都没有才判定。
_SILENT_CHECK_S = 6.0
_SILENT_MAX_RMS = 0.0002   # 最响的一块也低于这个电平：流没在送数据
_CACHE_TTL = 120.0         # 探测结果缓存秒数；设备列表变化会立即失效
_PROBE_LOCK = threading.Lock()
# 「跟随系统默认」在 PortAudio 里的别名：都指向同一个默认设备。默认收不到声音时
# 把它们当备用设备换过去，等于没换。英文名只作兜底：真正可靠的是按位置判断
# （Recorder._default_alias_indexes），因为 DirectSound 那个别名的名字会随系统显示语言变。
_DEFAULT_ALIASES = frozenset({
    "microsoft sound mapper - input",  # Windows MME 映射器
    "primary sound capture driver",    # Windows DirectSound 主捕获设备
})


def probe_input_device(index: int, seconds: float = _PROBE_SECONDS) -> float | None:
    """短录一段，返回输入设备的「有效音频块占比」；打不开返回 None。

    断流设备不是「全零」这么简单：实测蓝牙默认输入是「大部分块精确 0 +
    一个 0.13 的爆音」。只看最大电平会误判成有声音，所以这里看有效块占比，
    并对「几乎全静音 + 零星爆音」直接判 0。前两块是流启动瞬态，丢弃不统计，
    否则会把健康的内置麦克风误判为坏设备。

    只用于设备自检，不产生任何输出、不写盘、不联网。
    """
    try:
        import sounddevice as sd
        blocks: list[float] = []
        inactive = threading.Event()

        def cb(indata, frames, time_info, status):
            a = np.asarray(indata[:, 0], dtype=np.float32)
            blocks.append(float(np.sqrt(np.mean(a ** 2))) if a.size else 0.0)
            # 采够时长后从 callback 内部结束流：不在探测线程直接调
            # stream.stop()（active 流 stop 会与 CoreAudio IO 回调互锁）。
            if len(blocks) * 0.05 >= seconds and _CALLBACK_ABORT is not None:
                raise _CALLBACK_ABORT

        stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="float32",
            blocksize=int(SAMPLE_RATE * 0.05), device=index, callback=cb,
            finished_callback=inactive.set)
        stream.start()
        # 等 callback 自己把流置为 inactive，再 close（此时不会阻塞）。
        # 超时兜底：设备无响应时不能无限等探测。
        inactive.wait(seconds + 1.0)
        stream.close()
    except Exception:
        return None
    body = blocks[2:]  # 丢掉开流瞬态
    if len(body) < 3:
        return 0.0
    loud = [v for v in body if v > _PROBE_FLOOR]        # 正常电平的块
    near_zero = sum(1 for v in body if v < _PROBE_NEAR_ZERO)
    # 明确的坏形态：几乎全是接近 0 的块，只冒出一两个高爆音（实测某蓝牙默认输入 33 块里
    # 只有 1 块 0.13）。除此之外一律视为可用：安静房间里好的麦克风送来的也是 0 或极小值。
    if (len(body) < 3 or (len(loud) <= 2 and max(body) > _PROBE_POP
                          and near_zero / len(body) > 0.5)):
        return 0.0  # 断续流 / 没有数据
    return 1.0


class RecorderError(RuntimeError):
    pass


class Recorder:
    # 类级缓存：signature -> (探测时间, 应选设备索引或 None, 说明文案)
    _device_cache: dict[str, tuple[float, int | None, str]] = {}
    # 最近一次自检选中的可用设备名。按名字记：PortAudio 的设备索引会随设备增减变化，
    # 设备列表一变缓存就对不上，这时靠名字把它找回来，而不是直接掉回系统默认。
    _last_good_name: str | None = None

    def __init__(self, settings: dict, on_level=None, on_auto_stop=None, on_audio=None,
                 on_silent_stream=None):
        self.settings = settings
        self.on_level = on_level
        self.on_auto_stop = on_auto_stop
        self.on_audio = on_audio  # (频谱频段, 电平, rms) -> 浮层第二行
        # 输入流假死报警：开始录音约 1.5s 后仍全是静音（强杀重启后 CoreAudio
        # 输入流挂起 / 蓝牙麦克风断开 / 系统输入音量为 0），必须主动告诉用户，
        # 否则表现为「收不到我说话」，无从排查。
        self.on_silent_stream = on_silent_stream
        self.device_name = "未知设备"
        self._chunks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._stream = None
        self._recording = False
        self._started_at = 0.0
        self._last_voice_at = 0.0
        self._noise_floor = 0.003
        self._calibrated = 0
        self._timer: threading.Timer | None = None
        self._block_count = 0
        self._input_max_rms = 0.0
        self._block_rms: list[float] = []
        self._silent_checked = False
        self._close_worker = None  # 上一轮流的后台关闭线程（见 stop），重开前要先等它
        self.auto_device_note = ""  # 自动绕开坏设备时的说明，供状态栏/日志使用
        # 自动选中的设备名：由 Controller 写回 settings.json，
        # 下次启动不必重新把每台设备都探一遍（实测 4 个输入设备 ~573ms）。
        self.auto_device_name = ""
        if not Recorder._last_good_name:
            saved = str(settings.get("auto_input_device_name") or "").strip()
            if saved:
                Recorder._last_good_name = saved
        # ---- 无死锁停流状态 --------------------------------------------
        # macOS 上直接调 stream.stop()/Pa_StopStream 会与 CoreAudio IO 线程
        # 的 startStopCallback 互锁（PortAudio #1174）。正确顺序是：让音频
        # callback 抛 CallbackAbort → 等 finished_callback（流变 inactive，
        # 此时 stop() 保证不阻塞）→ 再 stop/close。
        self._stop_event = threading.Event()      # 通知 callback 该退出了
        self._inactive_event = threading.Event()  # finished_callback 触发
        self._INACTIVE_WAIT_SEC = 2.0             # 等 finished 的兜底秒数

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def duration(self) -> float:
        return time.time() - self._started_at if self._recording else 0.0

    @staticmethod
    def devices() -> list[dict]:
        try:
            import sounddevice as sd
            return [
                {"index": i, "name": d["name"], "channels": d["max_input_channels"]}
                for i, d in enumerate(sd.query_devices())
                if d.get("max_input_channels", 0) > 0
            ]
        except Exception as exc:
            raise RecorderError(f"无法枚举音频输入设备：{exc}") from exc

    @staticmethod
    def default_input_name() -> str:
        try:
            import sounddevice as sd
            info = sd.query_devices(kind="input")
            return str(info.get("name", "未知设备")) if info else "未知设备"
        except Exception:
            return "未知设备"

    @staticmethod
    def _looks_silent(block_count: int, max_rms: float,
                      block_rms: list[float] | None = None) -> bool:
        """输入流假死判定：自开始录音以来一点声音都没有，或是「断续流」。

        只看「开头很安静」会误判：用户按下快捷键后先想一想再开口很正常，安静房间里
        麦克风送来的本来就接近 0，有的处理链路在人不出声时干脆输出精确的 0。所以这个
        判定只在 _silent_stream_detected 认为等够时间之后才使用：
        · 最响的一块也低于 _SILENT_MAX_RMS：流没在送数据；
        · 几乎全是接近 0 的块，只冒出一两个高爆音：断流的蓝牙链路（实测某蓝牙默认
          输入 35 块里 9 块精确为 0、其余近零、只有 1 块 0.13）。
        """
        if block_count < 5:
            return True
        if max_rms < _SILENT_MAX_RMS:
            return True
        if block_rms:
            loud = sum(1 for v in block_rms if v > _PROBE_FLOOR)
            near_zero = sum(1 for v in block_rms if v < _PROBE_NEAR_ZERO)
            if (loud <= 2 and max_rms > _PROBE_POP
                    and near_zero / len(block_rms) > 0.5):
                return True  # 断续流
        return False

    @staticmethod
    def _silent_stream_detected(elapsed: float, block_count: int, max_rms: float,
                                block_rms: list[float] | None = None) -> bool:
        """开始录音 elapsed 秒时是否应报「静音流」。

        开头 _SILENT_CHECK_S 秒内不因为「安静」报警，只有一种情况例外：1.5 秒过去连
        一个音频块都没收到（流根本没跑起来）。
        """
        if block_count < 5:
            return elapsed > 1.5
        if elapsed < _SILENT_CHECK_S:
            return False
        return Recorder._looks_silent(block_count, max_rms, block_rms)

    # ---- 自动绕开断流输入设备 -------------------------------------------
    @staticmethod
    def _device_signature() -> str:
        """设备列表指纹：插拔/切换默认设备后缓存立即失效。"""
        try:
            import sounddevice as sd
            devs = [(i, str(d.get("name", "")), int(d.get("max_input_channels", 0)),
                     round(float(d.get("default_samplerate", 0))))
                    for i, d in enumerate(sd.query_devices())
                    if d.get("max_input_channels", 0) > 0]
            default_name = str(sd.query_devices(kind="input").get("name", ""))
            return repr((default_name, devs))
        except Exception:
            return "unknown"

    @staticmethod
    def _default_alias_indexes(sd) -> set[int]:
        """「跟随系统默认」的别名在设备表里的位置。

        PortAudio 里 MME 的第一台设备是声音映射器（Microsoft Sound Mapper - Input），
        Windows DirectSound 的第一台是主声音捕获驱动程序，两者都只是系统默认的另一个
        入口。按位置判断而不按名字：名字会随系统显示语言变（中文系统上是
        「主声音捕获驱动程序」），只按英文名排除在非英文系统上会漏。
        """
        try:
            first: dict[str, int] = {}
            for i, d in enumerate(sd.query_devices()):
                api = str(sd.query_hostapis(int(d["hostapi"]))["name"])
                if api.startswith("MME") or api.startswith("Windows DirectSound"):
                    first.setdefault(api, i)
            return set(first.values())
        except Exception:
            return set()

    @staticmethod
    def _input_candidates(default_idx: int | None,
                          preferred: str | None = None) -> list[tuple[int, str]]:
        """候选输入设备：上次自检可用的设备最优先，其余内置麦克风优先。

        preferred 放在最前，是为了让「默认设备又坏了」的情况一次命中：
        否则每次都要把内置麦之后那堆虚拟设备重新探一遍（实测 ~573ms）。
        """
        try:
            import sounddevice as sd
        except Exception:
            return []
        out = []
        aliases = Recorder._default_alias_indexes(sd)
        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) <= 0 or i == default_idx:
                continue
            name = str(d.get("name", ""))
            if i in aliases or name.lower() in _DEFAULT_ALIASES:
                continue  # 系统默认的别名：换过去等于没换
            low = name.lower()
            builtin = any(k in low for k in
                          ("built-in", "内建", "内置", "麦克风", "microphone", "macbook"))
            out.append((0 if preferred and name == preferred else 1,
                        0 if builtin else 1, i, name))
        out.sort(key=lambda t: (t[0], t[1], t[2]))
        return [(i, name) for _, _b, i, name in out]

    @classmethod
    def invalidate_device_cache(cls) -> None:
        cls._device_cache.clear()
        cls._last_good_name = None

    @classmethod
    def shares_output_device(cls) -> bool:
        """输入与输出是同一个设备（蓝牙耳机典型特征）。

        对同一蓝牙设备设置输出 mute 会让它的输入流一起断掉，因此这种
        情况下不要为了「静音其他音频」去动输出设备。
        """
        try:
            import sounddevice as sd
            return (str(sd.query_devices(kind="input").get("name", "")) ==
                    str(sd.query_devices(kind="output").get("name", "")))
        except Exception:
            return False

    @classmethod
    def _remembered_name(cls) -> str | None:
        """上次自检确认可用的设备名（可能来自上一进程写下的设置）。"""
        return cls._last_good_name or None

    def _remember_chosen(self, index: int | None) -> None:
        """记下这次实际选中的设备名，供 Controller 落盘与下次启动复用。"""
        if index is None:
            self.auto_device_name = ""
            return
        self.auto_device_name = (Recorder._last_good_name
                                 or self._device_name(index) or "")

    @classmethod
    def _last_good_device(cls) -> tuple[int | None, str]:
        """按名字找回上次自检选中的可用设备；现在没有这个设备就跟随系统默认。"""
        name = cls._last_good_name
        if not name:
            return None, ""
        try:
            import sounddevice as sd
            for i, d in enumerate(sd.query_devices()):
                if d.get("max_input_channels", 0) > 0 and str(d.get("name", "")) == name:
                    return i, f"沿用上次可用的输入设备「{name}」"
        except Exception:
            pass
        return None, ""

    def _other_input_devices(self, failed: int | None) -> list[int]:
        """首选设备打不开时的候选顺序：内置麦克风优先（见 _input_candidates），不含 failed。"""
        try:
            import sounddevice as sd
            try:
                default_idx = int(sd.default.device[0])
            except Exception:
                default_idx = None
            return [idx for idx, _name in
                    self._input_candidates(default_idx, self._remembered_name())
                    if idx != failed]
        except Exception:
            return []

    @staticmethod
    def _device_name(index: int | None) -> str:
        """设备索引对应的名称；None 是系统默认。"""
        try:
            import sounddevice as sd
            info = (sd.query_devices(kind="input") if index is None
                    else sd.query_devices(device=index))
            return str(info.get("name", "")) if info else "未知设备"
        except Exception:
            return "未知设备"

    def auto_input_device(self, *, blocking: bool = True) -> tuple[int | None, str]:
        """系统默认输入断流时，自动挑一个健康的输入设备。

        返回 (设备索引或 None=跟随系统默认, 说明文案)。探测结果按设备列表
        指纹缓存；预热线程正在探测时不阻塞录音，直接沿用旧结果。

        blocking=False 专供「按键 → 开始录音」路径：绝不为了探测设备而阻塞。
        实测本机 4 个输入设备逐个探测要 ~573ms，若按键时同步做这段探测，
        用户会明显感到「按下快捷键后迟迟不开始录音」。录音路径只读取缓存
        （过期也先沿用旧值），真正的探测交给启动预热线程，无需用户等待。
        """
        sig = self._device_signature()
        cached = Recorder._device_cache.get(sig)
        fresh = cached and time.time() - cached[0] < _CACHE_TTL
        if fresh:
            self._remember_chosen(cached[1])
            return cached[1], cached[2]
        if not blocking:
            # 录音路径零等待：有旧缓存就沿用；没有（设备列表刚变）就按名字找回上次
            # 自检选中的可用设备。都没有才跟随系统默认，输入流假死仍有 _looks_silent
            # 报警 + restart_recording 强制重探兜底。
            if cached:
                self._remember_chosen(cached[1])
                return cached[1], cached[2]
            idx, note = self._last_good_device()
            self._remember_chosen(idx)
            return idx, note
        if not _PROBE_LOCK.acquire(blocking=False):
            idx = cached[1] if cached else None
            self._remember_chosen(idx)
            return idx, (cached[2] if cached else "")
        try:
            import sounddevice as sd
            try:
                default_idx = int(sd.default.device[0])
                if default_idx < 0:
                    default_idx = None  # type: ignore[assignment]
            except Exception:
                default_idx = None
            default_name = str(sd.query_devices(kind="input").get("name", "默认输入"))

            score = (probe_input_device(default_idx)
                     if default_idx is not None else None)
            chosen: int | None = None
            note = ""
            if score is not None and score >= _HEALTHY_RATIO:
                pass  # 默认设备健康，继续跟随系统
            else:
                for idx, name in self._input_candidates(
                        default_idx, self._remembered_name()):
                    s = probe_input_device(idx)
                    if s is not None and s >= _HEALTHY_RATIO:
                        chosen, note = idx, (
                            f"系统默认输入「{default_name}」收不到声音，"
                            f"已自动切换到「{name}」")
                        Recorder._last_good_name = name
                        break
            Recorder._device_cache[sig] = (time.time(), chosen, note)
            self._remember_chosen(chosen)
            return chosen, note
        except Exception:
            Recorder._device_cache[sig] = (time.time(), None, "")
            return None, ""
        finally:
            _PROBE_LOCK.release()

    def _start_event_pair_for_test(self):
        """换一对全新的停流 Event，返回 (stop, inactive)。

        每轮录音都是独立生命周期：上一轮 stop() 的守护线程持有旧 Event，
        换新的保证它不会被本轮 clear() 干扰而空等。测试也可直接调用它来
        构造录音中状态，不依赖真实硬件。

        返回事件对供本轮的 callback 闭包捕获——关键的竞态修复：callback
        绝不能动态读 self._stop_event，否则 stop→start 后旧流的迟到回调
        看到的是「新一轮未 set 的 Event」，不会 abort，反而把旧流音频写进
        新一轮的 chunks（新旧混音），且旧的 inactive 永不置位。
        """
        self._stop_event = threading.Event()
        self._inactive_event = threading.Event()
        return self._stop_event, self._inactive_event

    def start(self, device=None, *, force_probe: bool = False) -> None:
        if self._recording:
            return
        # 上一轮的流可能还在后台关闭（自动重开时常见）：独占式的设备要等它真正关掉
        # 才能再打开，否则这里会「打不开」而掉回系统默认。
        worker = self._close_worker
        if worker is not None and worker.is_alive():
            worker.join(self._INACTIVE_WAIT_SEC + 1.5)
        self._close_worker = None
        stop_event, inactive_event = self._start_event_pair_for_test()
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RecorderError("缺少 PortAudio 运行库，请重新安装完整安装包") from exc
        # 设置里显式选的麦克风优先（此前该配置从未被读取，是真实 bug）；
        # 未指定时先自检系统默认输入，断流就自动绕开，不让用户对着坏设备
        # 反复说话却一句都出不来。
        if device is None:
            device = self.settings.get("input_device")
        self.auto_device_note = ""
        if device is None:
            # 零阻塞：设备探测已在启动时后台预热，录音路径只读缓存，
            # 绝不在「按键 → 开始录音」之间插入 ~0.5s 的同步探测。
            # 只有断流自动重试（缓存已清空）才 force_probe 做一次同步探测。
            device, self.auto_device_note = self.auto_input_device(
                blocking=force_probe)
            auto_chosen = device is not None
        else:
            auto_chosen = False
        self._chunks = []
        self._started_at = time.time()
        self._last_voice_at = self._started_at
        self._noise_floor = 0.003
        self._calibrated = 0
        self._block_count = 0
        self._input_max_rms = 0.0
        self._block_rms = []
        self._silent_checked = False
        self.device_name = self.default_input_name()
        self._recording = True
        # 本轮 callback / finished 闭包捕获本轮事件：旧流的迟到回调看到的是
        # 自己那轮已 set 的 stop_event，立即 abort，不会污染新一轮音频。
        def _callback_for_session(indata, frames, time_info, status):
            return self._callback(indata, frames, time_info, status,
                                  stop_event=stop_event)

        def _finished_for_session():
            return self._on_stream_finished(inactive_event=inactive_event)

        def _open(dev):
            stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="float32",
                blocksize=int(SAMPLE_RATE * 0.05),  # 50ms
                device=dev, callback=_callback_for_session,
                finished_callback=_finished_for_session)
            stream.start()
            return stream

        first = device
        try:
            self._stream = _open(first)
        except Exception as exc:
            if first is None:
                self._recording = False
                raise RecorderError(
                    f"麦克风打开失败：{exc}（请检查麦克风权限与输入设备）") from exc
            # 首选设备不可用（被拔出/被占用），不中断听写：
            # · 自动选出来的备用设备打不开——典型是多开了一个实例，独占的内核流被
            #   占用。这时不能悄悄掉回系统默认，默认可能正是刚被判「收不到声音」的
            #   那个；先把其余候选试一遍，全部失败才回退默认。
            # · 设置里手动指定的设备打不开：维持原行为，直接回退系统默认，不擅自换别的麦。
            # 无论走哪条路都留下说明（Controller 会写进 runtime.log 并显示在状态栏）。
            stream, picked, last_exc = None, None, exc
            if auto_chosen:
                for idx in self._other_input_devices(first):
                    try:
                        stream = _open(idx)
                        picked = idx
                        break
                    except Exception as exc2:
                        last_exc = exc2
            if stream is None:
                try:
                    stream = _open(None)
                except Exception as exc2:
                    self._recording = False
                    raise RecorderError(
                        f"麦克风打开失败：{exc2}（请检查麦克风权限与输入设备）") from exc2
            self._stream = stream
            device = picked
            self.auto_device_note = (
                f"输入设备「{self._device_name(first)}」打不开（{last_exc}），"
                + (f"已改用「{self._device_name(picked)}」" if picked is not None
                   else "其余候选也打不开，已回退系统默认"))
            if picked is not None:
                # 记进缓存：本次听写之后的录音直接用它，不必每次都重试一遍
                Recorder._device_cache[self._device_signature()] = (
                    time.time(), picked, self.auto_device_note)
        # 显示实际打开的设备名（指定设备/回退后都可能不同于系统默认）
        try:
            info = sd.query_devices(device=self._stream.device)
            if info and info.get("name"):
                self.device_name = str(info["name"])
        except Exception:
            pass
        self._start_guard()

    def _on_stream_finished(self, inactive_event=None) -> None:
        """PortAudio 在流变 inactive 时调用（此时再 stop() 不会阻塞）。

        这是绕过 CoreAudio 死锁的关键信号：不主动调 Pa_StopStream 去等 IO
        线程，而是让 callback 抛 CallbackAbort 促使流自行结束。
        inactive_event 由本轮闭包传入；直接调用时回退实例属性（兼容测试）。
        """
        (inactive_event or self._inactive_event).set()

    def _callback(self, indata, frames, time_info, status, stop_event=None) -> None:
        # 请求停止后，从 callback 内部返回 paAbort：PortAudio 会尽快让流
        # inactive 并回调 finished_callback。绝不在 GUI 线程直接 stop 流。
        # stop_event 由本轮闭包传入；直接调用时回退实例属性（兼容测试）。
        if (stop_event or self._stop_event).is_set():
            if _CALLBACK_ABORT is not None:
                raise _CALLBACK_ABORT
            return
        if not self._recording:
            return
        audio = np.asarray(indata[:, 0], dtype=np.float32).copy()
        rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
        self._block_count += 1
        self._input_max_rms = max(self._input_max_rms, rms)
        self._block_rms.append(rms)
        # 前 300ms 估计环境噪声底，用于低音量/高灵敏度场景
        if self._calibrated < 6:
            self._noise_floor = 0.8 * self._noise_floor + 0.2 * max(rms, 0.0005)
            self._calibrated += 1
        with self._lock:
            self._chunks.append(audio)
        voice_level = max(self._noise_floor * 2.2, 0.004)
        if rms > voice_level:
            self._last_voice_at = time.time()
        level = min(1.0, rms * 12.0)
        if self.on_level:
            try:
                self.on_level(level, rms)
            except Exception:
                pass
        if self.on_audio:
            try:
                from .live import spectrum_bands
                self.on_audio((spectrum_bands(audio), level, rms))
            except Exception:
                pass

    def _start_guard(self) -> None:
        max_seconds = float(self.settings.get("max_record_seconds", 300))
        silence_limit = float(self.settings.get("auto_stop_silence_s", 0) or 0)

        def guard():
            if not self._recording:
                return
            elapsed = time.time() - self._started_at
            silent = time.time() - self._last_voice_at
            # 静音流自检（判定与时机见 _silent_stream_detected）：开头几秒不因为
            # 「安静」报警；流根本没送数据时才立即报。只报一次。
            if not self._silent_checked and self._silent_stream_detected(
                    elapsed, self._block_count, self._input_max_rms,
                    list(self._block_rms)):
                self._silent_checked = True
                if self.on_silent_stream:
                    try:
                        self.on_silent_stream(self.device_name)
                    except Exception:
                        pass
                return
            if elapsed >= max_seconds or (silence_limit > 0 and elapsed > 1.0 and silent >= silence_limit):
                if self.on_auto_stop:
                    self.on_auto_stop()
                return
            self._timer = threading.Timer(0.1, guard)
            self._timer.daemon = True
            self._timer.start()

        self._timer = threading.Timer(0.1, guard)
        self._timer.daemon = True
        self._timer.start()

    def snapshot(self) -> np.ndarray:
        """录音期间返回当前累积音频的拷贝，供实时预览重解码（不打断采集）。"""
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32)
            return np.concatenate(self._chunks).astype(np.float32, copy=False)

    def stop(self) -> np.ndarray:
        """停止录音并返回本机内存中的音频；返回后不再持有音频引用。

        macOS 上直接调 stream.stop()/Pa_StopStream 会与 CoreAudio IO 线程
        的 startStopCallback 互锁（PortAudio #1174）：流还 active 时，GUI
        线程拿着 PortAudio 内部锁等 CoreAudio IO 锁，IO 回调拿着 IO 锁反过
        来等 PortAudio 锁，界面永久冻结、静音也解不掉。

        根治办法（Mixxx PR #14208 已验证，5000 次启停无死锁）：
          1) 这里只标记停止 + 取数据，GUI 线程立即返回；
          2) 音频 callback 见到停止标志后抛 CallbackAbort，让 PortAudio
             自己把流置为 inactive，触发 finished_callback；
          3) 后台线程等 inactive 后再 stop()/close()——文档保证流 inactive
             时 stop() 不会阻塞，从根上避开互锁，无需用户重启。
        """
        self._recording = False
        if self._timer:
            self._timer.cancel()
            self._timer = None
        # 通知音频 callback 抛 CallbackAbort（不在这里碰 PortAudio 的锁）
        self._stop_event.set()
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros(0, dtype=np.float32)
            self._chunks = []
        audio = np.ascontiguousarray(audio, dtype=np.float32)

        stream, self._stream = self._stream, None
        if stream is not None:
            inactive = self._inactive_event

            def _close_stream(s=stream):
                # 等流变 inactive：此时 Pa_StopStream 不再需要 IO 线程配合，
                # 不会触发那组互锁。超时兜底仅应对设备已拔、callback 停摆。
                if not inactive.wait(self._INACTIVE_WAIT_SEC):
                    # finished 没来：多半是设备已断开。abort 比 stop 更少
                    # 触碰待排空缓冲，作为兜底更不容易卡；都在守护线程里，
                    # 即使极端情况卡住也不会冻结界面。
                    try:
                        s.abort()
                    except Exception:
                        pass
                try:
                    s.stop()
                    s.close()
                except Exception:
                    pass

            worker = threading.Thread(
                target=_close_stream, name="sayo-stream-close", daemon=True)
            worker.start()
            self._close_worker = worker
        # 增益统一交给识别前端 audio_gate.preprocess：那里会先判断是否真有语音，
        # 且把增益限制在 3 倍以内。旧版在这里无条件把峰值拉到 0.85，
        # 纯底噪曾被放大 17 倍，直接导致模型编出乱码句子。
        # 保持原始波形也让实时预览与最终识别用的是同一份数据。
        return audio

    def save_wav(self, audio: np.ndarray) -> str:
        """可选：把本次录音留在用户本机（默认关闭）。"""
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        path = AUDIO_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.wav"
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(pcm.tobytes())
        return str(path)


def read_wav(path: str | Path) -> np.ndarray:
    """命令行/测试用：读取 16k 单声道 wav。"""
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        raw = w.readframes(w.getnframes())
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if rate != SAMPLE_RATE:
        # 线性重采样，避免引入额外依赖
        idx = np.arange(0, len(audio), rate / SAMPLE_RATE)
        audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
    return audio
