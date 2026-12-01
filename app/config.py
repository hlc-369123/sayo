"""全局配置、路径解析与默认设置。

设计约束：所有路径都指向本机磁盘；运行时不读取任何网络地址，
不发起账号校验、授权校验、更新检查或遥测。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_NAME = "轻述 sayo"
APP_ID = "sayo"
APP_VERSION = "1.1.0"  # 包含 main 上 v1.0.3 的全部内容
SAMPLE_RATE = 16000  # SenseVoice / Silero VAD 均要求 16 kHz 单声道
CHANNELS = 1


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """安装包内的只读资源根目录（图标、内置词表）。

    PyInstaller 在不同平台/不同打包模式下把数据放到不同位置，
    这里以 assets/ 为锚点逐一探测（模型已不再随包，不能再用 models/ 当锚点），
    保证开发态与三种平台安装包都能找到资源。
    """
    if is_frozen():
        exe = Path(sys.executable).resolve()
        base = Path(getattr(sys, "_MEIPASS", exe.parent))
        candidates = [
            base,
            base.parent / "Resources",
            exe.parent / "Resources",
            exe.parent.parent / "Resources",
            exe.parent,
        ]
        for c in candidates:
            if (c / "assets").is_dir():
                return c
        return base
    return Path(__file__).resolve().parent.parent


def user_models_dir() -> Path:
    """外部模型目录：语音模型不随安装包分发，首次使用时下载到这里。

    路径与用户数据目录同根（macOS: ~/Library/Application Support/sayo/models），
    覆盖安装不会丢模型，也无需往只读的 .app 里写文件。
    """
    return user_data_dir() / "models"


def models_dir() -> Path:
    """当前生效的模型目录，优先级：SAYO_MODELS > 外部模型目录 > 包内目录。

    包内目录只用于兼容开发态（源码仓库里的 models/）和旧版随包安装，
    新版安装包里不存在该目录。
    """
    override = os.environ.get("SAYO_MODELS")
    if override:
        return Path(override).expanduser()
    external = user_models_dir()
    if (external / "sensevoice").is_dir() or (external / "silero_vad.onnx").is_file():
        return external
    return resource_root() / "models"


def user_data_dir() -> Path:
    override = os.environ.get("SAYO_DATA")
    if override:
        p = Path(override).expanduser()
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "Application Support" / APP_ID
    elif os.name == "nt":
        p = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_ID
    else:
        p = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_ID
    p.mkdir(parents=True, exist_ok=True)
    return p


def logs_dir() -> Path:
    p = user_data_dir() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


DB_PATH = user_data_dir() / "sayo.db"
SETTINGS_PATH = user_data_dir() / "settings.json"
AUDIO_DIR = user_data_dir() / "audio"

DEFAULT_SETTINGS: dict = {
    # ---- 快捷键 ----
    # Windows 默认听写键 = Ctrl+Alt+空格。
    # 早期版本用过单个 Alt，但 Windows 上单键热键是「按下即触发」，
    # 用户按 Alt+Tab 切窗口 / Alt+F4 关窗口时会被顺带开关一次听写，
    # 属于高频误触，故改为三键组合。macOS 仍用 ⌘+Shift+空格。
    "hotkey_dictate": "cmd+shift+space" if sys.platform == "darwin" else "ctrl+alt+space",
    # ⌘+Shift+A 被 macOS 系统保留，Carbon 注册成功但不派发；用 E 代替
    "hotkey_ask": "cmd+shift+e" if sys.platform == "darwin" else "ctrl+shift+e",
    "push_to_talk": False,  # True = 按住说话、松开结束
    # ---- 识别 ----
    "language": "auto",  # auto / zh / en / yue / ja / ko / auto(whisper)
    "model": "sensevoice",  # sensevoice | whisper（whisper 需构建时额外打包）
    # ---- 精度与加速（GPU 只提供算力，准确率来自模型精度与复核策略）----
    "precision": "fp32",  # auto | fp32 | int8；fp32 保留完整声学细节，实测 CPU 上也只多约 10ms
    "accelerator": "auto",  # auto | cpu | gpu（macOS Core ML / NVIDIA CUDA，失败自动回退 CPU）
    "sensitivity": "high",  # standard | high | max，见下方预设表
    "gpu_recheck": True,  # 低电平/过短片段做二次解码复核，用额外算力换轻声召回率
    "num_threads": 0,  # 0 = 自动（min(4, CPU 核数)）
    "vad_enabled": True,
    # 默认 VAD 参数必须与 sensitivity: "high" 档一致——曾经默认档位是 high
    # 而参数是 standard 组，用户在设置窗口保存一次后就得到「high 档 speech/AGC
    # + standard 档阈值」的混合状态，VAD 阈值偏大导致轻声识别不到（灵敏度下降）。
    "vad_threshold": 0.32,  # 越低越灵敏（high 档）
    "vad_min_silence": 0.46,  # 秒，静音多久判定一句话结束（high 档）
    "vad_min_speech": 0.12,  # 秒，最短有效语音（high 档）
    "auto_stop_silence_s": 0.0,  # >0 时说完自动结束；0 = 手动再按快捷键结束
    "agc_enabled": True,  # 麦克风增益归一化，提升灵敏度
    "agc_target_peak": 0.90,  # high 档
    "max_record_seconds": 300,
    # ---- 实时浮层与输出 ----
    # live_preview 已废弃：实时识别文字在胶囊 / 经典两种样式下始终显示。
    # 旧开关会连带关掉增量解码引擎，正是「经典模式一片空白」的根因。
    "live_interval_ms": 450,  # 每约 0.45s 重解码当前句，后续语音会修正前面已显示的字
    "smart_output": True,  # 有输入框焦点才粘贴；无焦点只写剪贴板
    "smart_output_when_unknown": "paste",  # 焦点无法判断时：paste（默认，保证「说了就出字」）/ clipboard（保守，只复制需手动 ⌘V）
    "first_run_done": False,  # 首次启动弹出「怎么用」引导
    "theme": "aurora",  # 内置主题 key，见 app/ui/themes.py THEMES（默认极光：文字+曲线无底板）
    "overlay_style": "pill",  # 浮层样式：pill（单条胶囊，默认）/ classic（文字/曲线两窗）
    "pill_pos": None,  # 胶囊浮层上次拖动的位置 [x, y]；None = 启动时居中
    "pill_width": 360,  # 胶囊宽度（拖拽右边缘可调，拉长显示更多识别文字）
    "overlay_default_migrated": False,  # 一次性迁移标记：旧 classic 默认已升级为 pill
    "interaction_sound": True,  # 交互声音：开始/结束听写的提示音
    "mute_others_during_input": False,  # 语音输入时静音其他活动音频（录音开始静音系统输出，结束恢复）
    "input_device": None,  # 听写输入麦克风：None=跟随系统默认；整数=sounddevice 设备索引
    # 自动自检选中的设备名（按名字记，索引会随设备插拔漂移）。
    # 用户没有显式指定 input_device 时，下次启动先试这台，避免重复探测。
    "auto_input_device_name": "",
    "ax_guide_auto": True,  # 辅助功能未授权时，启动后自动弹出授权引导窗口
    # ---- 文本润色（全部本地规则，可叠加本地 LLM）----
    "postprocess": {
        "remove_fillers": True,
        "remove_repetitions": True,
        "self_correction": True,
        "auto_format": True,
        "normalize_spacing": True,
        "punctuation": True,
        "personal_dictionary": True,
    },
    "tone_mode": "auto",  # auto / formal / casual / code / none
    "app_tone_map": {
        "com.apple.mail": "formal",
        "com.microsoft.Word": "formal",
        "com.apple.iWork.Pages": "formal",
        "com.tencent.WeWorkMac": "casual",
        "com.tencent.xinWeChat": "casual",
        "com.apple.Terminal": "code",
        "com.microsoft.VSCode": "code",
    },
    "target_language": "en",  # 翻译模式目标语言（需本地 LLM）
    # ---- 输出 ----
    "inject_method": "paste",  # paste | clipboard_only | type
    "restore_clipboard": True,
    # ---- 隐私与存储 ----
    "save_audio": False,
    "history_retention_days": 365,
    "llm_enabled": True,
    "llm_model_path": "",
    # 智能整理（完全离线）：本机 GGUF 模型修正错别字、理顺语句、按「第一点/第二点」重组。
    # 默认关闭：实测每次听写都跑模型会带来 0.2~3.5s 等待，且会把本已正确的文本改坏
    # （数字 3→三、输出整理标签、擅自改词）。需要时由用户在「历史记录 → 重新整理」显式触发，
    # 或在下方勾选框手动开启「每次听写都整理」。
    "organize_llm": False,
    "organize_min_chars": 10,  # 短于此长度的结果不做大模型整理，避免过度改写
    "organize_default_migrated_v2": False,  # 一次性迁移标记，防止升级用户仍被默认值拖慢
    # ---- 大模型来源 ----
    # local = 本机 GGUF 模型（完全离线，默认）；remote = 外部大模型（兼容 chat/completions 接口，需联网）。
    # 外部大模型只发送识别后的文字（绝不发送音频），且仅在用户主动选择并填好下面三项后才会发请求。
    "llm_backend": "local",
    "remote_base_url": "",     # 填到 v1 这一级即可，程序会在末尾拼接 /chat/completions
    "remote_api_key": "",      # 明文保存在本机配置文件里
    "remote_model": "",
    "remote_timeout_s": 30,    # 单次请求最长等待（秒）；超时则保留规则润色原文
    "remote_extra_body": "",   # 可选：原样合并进每次请求体的 JSON 对象（例如关闭模型的思考过程以提速），留空即不发
    "offline_lock": True,  # True = 主动封锁所有出站 socket（进程级硬约束）
    "launch_at_login": False,
}

# 灵敏度档位：越低阈值越能捕捉轻声/远场，但分段更碎，
# 因此高灵敏档配合二次复核（gpu_recheck）与 fp32 全精度一起用。
SENSITIVITY_PRESETS: dict[str, dict] = {
    "standard": {"vad_threshold": 0.42, "vad_min_silence": 0.55,
                 "vad_min_speech": 0.18, "agc_target_peak": 0.85},
    "high": {"vad_threshold": 0.32, "vad_min_silence": 0.46,
             "vad_min_speech": 0.12, "agc_target_peak": 0.90},
    "max": {"vad_threshold": 0.24, "vad_min_silence": 0.38,
            "vad_min_speech": 0.08, "agc_target_peak": 0.95},
}


def sensitivity_preset(level: str) -> dict:
    return dict(SENSITIVITY_PRESETS.get(level, SENSITIVITY_PRESETS["standard"]))


# 供 UI 展示的敏感权限说明。
# 两个平台各写各的、互不借鉴：macOS 沿用原文一字不改，Windows 只讲麦克风
# （Windows 没有辅助功能/输入监控这两套系统授权，照搬 Mac 文案会自相矛盾）。
if sys.platform == "win32":
    PERMISSION_HELP = {
        "microphone": "麦克风：用于采集语音，音频只在本机内存中处理。"
                      "在 Windows「隐私和安全性 → 麦克风」里允许桌面应用访问即可。",
        "accessibility": "辅助功能：Windows 没有这项系统授权，全局热键与文字写入均为默认能力。",
        "input_monitoring": "输入监控：Windows 没有这项系统授权，无需开启。",
    }
else:
    PERMISSION_HELP = {
        "microphone": "麦克风：用于采集语音，音频只在本机内存中处理。",
        "accessibility": "辅助功能：用于模拟 ⌘/Ctrl+V，把文字写入当前输入框；未授权时只写剪贴板。",
        "input_monitoring": "输入监控（macOS）：新的系统级热键不需要；仅在回退到键盘监听时使用。",
    }


class Settings:
    """JSON 设置，落盘在用户本机目录；缺项自动用默认值补齐。"""

    def __init__(self, path: Path = SETTINGS_PATH):
        self.path = Path(path)
        self._data = json.loads(json.dumps(DEFAULT_SETTINGS))
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self._merge(self._data, saved)
                self._migrate(set(saved))
            except (OSError, ValueError):
                pass  # 损坏时回退默认值，不联网、不崩溃

    def _migrate(self, saved_keys: set) -> None:
        """旧版本升级：补齐新增键，并对默认值变更做一次性迁移。

        判断依据是**用户配置文件里是否写过 organize_llm**（合并默认值后
        新键总是存在，不能用它判断）。迁移写入后，用户在设置里的任何修改
        都会写入文件、不再被覆盖。
        """
        if "organize_llm" not in saved_keys:
            self._data["organize_llm"] = DEFAULT_SETTINGS["organize_llm"]
            self._data["llm_enabled"] = DEFAULT_SETTINGS["llm_enabled"]
            self.save()
        # 一次性迁移：本机四组实测（ASR 72ms / 规则 0.1ms / 模型整理 0.2~3.5s）
        # 且模型会把原本正确的文本改坏，故默认不再让 LLM 参与每次听写。
        # 仅改 DEFAULT_SETTINGS 对升级用户无效——他们的 settings.json 里早已存了
        # organize_llm=true，必须靠这个带标记的一次性迁移翻转，且只翻一次；
        # 之后用户若主动在设置里重新勾选，会被完整尊重。
        if not self._data.get("organize_default_migrated_v2"):
            self._data["organize_llm"] = False
            self._data["organize_default_migrated_v2"] = True
            self.save()
        # 旧版曾尝试把单键 option 强制迁移回组合键（误判单键不可靠）。
        # 撤销该逻辑：用户可自由选择组合键或单键（含 option/fn），不强制改写。
        # 仅保留 v3 标记键位，避免历史脏值；不再改写 hotkey_dictate。
        self._data.setdefault("hotkey_default_migrated_v3", True)
        # Windows 默认听写键改为单个 Alt：只迁移仍停留在旧默认值
        # ctrl+shift+space 的用户，用户在设置里自定义过的组合键保持不动。
        if sys.platform == "win32" and not self._data.get("hotkey_alt_default_v4"):
            if str(self._data.get("hotkey_dictate", "")).lower() == "ctrl+shift+space":
                self._data["hotkey_dictate"] = "alt"
            self._data["hotkey_alt_default_v4"] = True
            self.save()
        # v5：单键 Alt 在 Windows 上按下即触发，Alt+Tab / Alt+F4 会顺带
        # 开关一次听写（实测高频误触）。把仍停留在 "alt" 的配置改回三键组合。
        # 只在值恰好是 "alt" 时迁移，用户自定义过的其它组合键一律不动。
        if sys.platform == "win32" and not self._data.get("hotkey_alt_to_combo_v5"):
            if str(self._data.get("hotkey_dictate", "")).strip().lower() == "alt":
                self._data["hotkey_dictate"] = "ctrl+alt+space"
            self._data["hotkey_alt_to_combo_v5"] = True
            self.save()
        # 旧配置若停留在最早的「极光 aurora」且无 overlay_style 键，补上默认浮层样式，
        # 不再强制改主题（保留用户当时的视觉选择）。
        if "overlay_style" not in self._data:
            self._data["overlay_style"] = DEFAULT_SETTINGS["overlay_style"]
            self.save()
        # 兼容历史脏值：旧版 _save() 曾把下拉显示文案存进 overlay_style
        # （如「胶囊（单条椭圆）」），导致启动时 RecordingOverlay
        # 匹配不到 "pill" 而回退经典两窗。加载时统一规范化为机器值。
        _style_val = str(self._data.get("overlay_style", "pill"))
        if _style_val not in ("classic", "pill"):
            self._data["overlay_style"] = "pill" if "胶囊" in _style_val else "classic"
            self.save()
        # 一次性迁移：上一版默认是 classic，升级后改为 pill 默认（用户此后手动选回 classic 不会被翻回）。
        if (self._data.get("overlay_style") == "classic"
                and not self._data.get("overlay_default_migrated")):
            self._data["overlay_style"] = "pill"
            self._data["overlay_default_migrated"] = True
            self.save()

    @staticmethod
    def _merge(base: dict, saved: dict) -> None:
        for k, v in saved.items():
            if k not in base:
                continue
            if isinstance(base[k], dict) and isinstance(v, dict):
                Settings._merge(base[k], v)
            else:
                base[k] = v

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        self._data[key] = value
        self.save()

    def update(self, mapping: dict) -> None:
        self._merge(self._data, mapping)
        self.save()

    @property
    def data(self) -> dict:
        return self._data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
