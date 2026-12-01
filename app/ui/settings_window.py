"""设置窗口：快捷键、识别参数、润色规则、个人词典、权限、离线状态。"""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, Signal, Slot, QObject, QThread
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QSlider, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from ..config import (
    APP_NAME, APP_VERSION, DEFAULT_SETTINGS, PERMISSION_HELP, models_dir,
    sensitivity_preset, user_models_dir,
)
from ..core import accel, model_download
from ..core.asr import ASREngine
from ..platform import permissions
from ..platform.hotkey import valid_hotkey
from ..platform.keycapture import create_key_capture
from ..platform.platform_text import (
    IS_WIN, combo_text, default_hotkey_hint, need_accessibility_prompt, paste_text,
)
from .themes import DEFAULT_THEME, get_theme, theme_items, ui_stylesheet

POST_LABELS = [
    ("remove_fillers", "去除填充词（嗯/呃/um/you know）"),
    ("remove_repetitions", "去除重复与口吃"),
    ("self_correction", "识别中途改口，只保留最终意图"),
    ("auto_format", "口述列表 / 步骤自动排版"),
    ("punctuation", "口述标点还原与标点规范化"),
    ("normalize_spacing", "中英混排空格规范化"),
    ("personal_dictionary", "个人词典纠错与热词偏置"),
]


# -------------------------------------------------------------- 快捷键录入框
# Qt 修饰键 → 配置标准名（与 platform/hotkey.MOD_ALIASES 对齐），顺序固定
_QT_MODS = [
    (Qt.KeyboardModifier.MetaModifier, "cmd"),
    (Qt.KeyboardModifier.ControlModifier, "ctrl"),
    (Qt.KeyboardModifier.AltModifier, "alt"),
    (Qt.KeyboardModifier.ShiftModifier, "shift"),
]
# Qt 特殊键 → 热键普通键名（必须能与 platform/hotkey.KEYCODES 对上，否则系统热键注册不了）
_QT_KEYS = {
    Qt.Key_Space: "space", Qt.Key_Return: "enter", Qt.Key_Enter: "enter",
    Qt.Key_Tab: "tab", Qt.Key_Backspace: "backspace", Qt.Key_Delete: "delete",
    Qt.Key_Home: "home", Qt.Key_End: "end", Qt.Key_PageUp: "pageup",
    Qt.Key_PageDown: "pagedown", Qt.Key_Left: "left", Qt.Key_Right: "right",
    Qt.Key_Up: "up", Qt.Key_Down: "down",
    Qt.Key_Minus: "-", Qt.Key_Equal: "=", Qt.Key_BracketLeft: "[",
    Qt.Key_BracketRight: "]", Qt.Key_Backslash: "\\", Qt.Key_Semicolon: ";",
    Qt.Key_Apostrophe: "'", Qt.Key_Comma: ",", Qt.Key_Period: ".",
    Qt.Key_Slash: "/", Qt.Key_QuoteLeft: "`",
}
_MODIFIER_ONLY_KEYS = frozenset({
    Qt.Key_Control, Qt.Key_Meta, Qt.Key_Alt, Qt.Key_Shift, Qt.Key_AltGr,
    Qt.Key_CapsLock, Qt.Key_NumLock,
})


def qt_key_name(key) -> str | None:
    """Qt.Key_* → 热键普通键名；无法映射到系统热键的键返回 None。"""
    if key in _QT_KEYS:
        return _QT_KEYS[key]
    if Qt.Key_A <= key <= Qt.Key_Z:
        return chr(ord("a") + key - Qt.Key_A)
    if Qt.Key_0 <= key <= Qt.Key_9:
        return chr(ord("0") + key - Qt.Key_0)
    if Qt.Key_F1 <= key <= Qt.Key_F12:
        return f"f{key - Qt.Key_F1 + 1}"
    return None


def qt_combo(modifiers, key) -> str | None:
    """(Qt 修饰键, Qt.Key_*) → 'cmd+shift+space' 形式的配置串。

    参考 Typeless「press the key or key combination」：单个普通键（如单个
    字母/功能键）也合法，无需修饰键。纯修饰键按键（还没按普通键）返回 None，
    继续等待；无法映射的键也返回 None。
    """
    if key in _MODIFIER_ONLY_KEYS:
        return None
    plain = qt_key_name(key)
    if plain is None:
        return None
    mods_value = getattr(modifiers, "value", modifiers)  # 兼容 Qt 枚举与纯 int
    mods_flag = Qt.KeyboardModifier(mods_value)
    mods = [name for flag, name in _QT_MODS if mods_flag & flag]
    return "+".join(mods + [plain]) if mods else plain


class ModelDownloadThread(QThread):
    """后台下载语音模型，避免 240 MB 下载卡住设置窗口。"""

    progress = Signal(str, int, int)
    done = Signal(bool, str)

    def __init__(self, target_dir):
        super().__init__()
        self.target_dir = target_dir

    def run(self) -> None:
        try:
            # 手动点下载也给 3 次机会（首次 + 重试 2 次），避免一次网络抖动就失败
            msg = model_download.download_all(
                self.target_dir,
                lambda rel, done, total: self.progress.emit(rel, done, total),
                attempts=3, backoff=(6.0, 15.0))
            self.done.emit(True, msg)
        except Exception as exc:
            self.done.emit(False, str(exc))


class HotkeyEdit(QLineEdit):
    """快捷键录入框：点击聚焦后直接按下组合键即可录入，退格/删除/Esc 清空。

     macOS 上 cmd+space / cmd+shift+space 等被系统当作 Spotlight、输入法切换，
    在事件分发到应用之前就消费掉，Qt 的 keyPressEvent 根本收不到——这正是
    「清空后按组合键录不进去」的根因（实测：系统层能看到按键、Qt 收不到）。
    因此聚焦时启用 KeyCapture（CGEventTap 系统层捕获）来录入，覆盖所有组合；
    非 macOS / 捕获不可用时回退到普通 keyPressEvent + 手打兜底。
    """

    # 跨线程中转信号：KeyCapture 在 pump 线程回调，emit 后 Qt 自动排队到主线程，
    # 保证 setText 安全（直接函数调用跨线程会被 Qt 丢弃）。
    _captured = Signal(str)

    def __init__(self, combo: str = ""):
        super().__init__(combo)
        if IS_WIN:
            self.setPlaceholderText("点击此处后按键，如 Alt / Ctrl+Shift+空格")
            self.setToolTip(
                "点击输入框后直接按键：可单独按 Alt、Ctrl、Shift、Win，"
                "也可按组合键（如 Ctrl+Shift+空格、Alt+D）；按退格或 Esc 清空。"
                "保存后立即生效。")
        else:
            self.setPlaceholderText("点击此处后按键，如 ⌘+Shift+空格 或单个 Option")
            self.setToolTip(
                "点击输入框，然后直接按下想用的组合键（cmd+shift+space、"
                "ctrl+alt+d）或单个按键（option、fn、字母等）；"
                "按退格清空。组合键最可靠（免授权）；单键需辅助功能+输入监控授权。")
        self._capture = create_key_capture()
        self._capture_enabled = False
        self._captured.connect(self._on_captured)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if self._capture.available():
            self._capture_enabled = self._capture.start(self._emit_captured)

    def _emit_captured(self, combo: str) -> None:
        """KeyCapture 回调（可能来自 pump 线程）：经 Qt 信号排队到主线程。"""
        self._captured.emit(combo)

    def focusOutEvent(self, event) -> None:
        self._capture.stop()
        self._capture_enabled = False
        super().focusOutEvent(event)

    @Slot(str)
    def _on_captured(self, combo: str) -> None:
        # 跨线程调用：tap 在 pump 线程触发，setText 必须在 Qt 主线程。
        try:
            from datetime import datetime
            from ..config import logs_dir
            with (logs_dir() / "kc.log").open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().strftime('%H:%M:%S')} _on_captured combo={combo!r}\n")
        except Exception:
            pass
        if combo:
            # 录入到组合键/单键：显示。保持监听，可退格清空后重按重录。
            self.setText(combo)
        else:
            # 清空（退格/删除/Esc）：清空文本并复位状态机 _fired，
            # 让退格后重按 Option 能立即录入（否则 _fired 残留吞事件）。
            self.clear()
            self._capture.reset_fired()

    def keyPressEvent(self, event) -> None:
        # 退格/删除/Esc：即使在系统捕获模式下也允许清空（Bug 修复：之前 capture
        # 模式吞了退格，必须点别的框再回来才能删）。清空后保持焦点，等继续录入。
        if event.key() in (Qt.Key_Backspace, Qt.Key_Delete, Qt.Key_Escape):
            self.clear()
            # 复位 KeyCapture 状态机，让退格清空后重按能立即录入
            self._capture.reset_fired()
            event.accept()
            return
        if self._capture_enabled:
            # 系统层捕获生效时，普通/组合键已被 KeyCapture 处理
            return
        combo = qt_combo(event.modifiers(), event.key())
        if combo:
            self.setText(combo)
            event.accept()
            return
        super().keyPressEvent(event)


class SettingsWindow(QWidget):
    saved = Signal(dict)
    theme_previewed = Signal(str)  # 下拉框切换时实时预览主题（浮层 + 本窗口）
    overlay_style_previewed = Signal(str)  # 浮层样式切换时实时预览（classic/pill）
    models_ready = Signal()  # 语音模型下载完成，主程序切换到用户模型目录
    remote_tested = Signal(bool, str)  # 外部大模型「测试连接」的结果（后台线程 → 界面）

    def __init__(self, settings, storage, pipeline=None):
        super().__init__()
        self.settings = settings
        self.storage = storage
        self.pipeline = pipeline
        self.setWindowTitle(f"{APP_NAME} · 设置")
        self.setMinimumWidth(620)
        self.resize(660, 560)
        self.setStyleSheet(ui_stylesheet(get_theme(settings.get("theme", DEFAULT_THEME))))
        self.tabs = QTabWidget()
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        self._build_general()
        self._build_asr()
        self._build_polish()
        self._build_dictionary()
        self._build_privacy()
        self._build_about()

        row = QHBoxLayout()
        row.addStretch(1)
        btn_cancel = QPushButton("关闭")
        btn_save = QPushButton("保存并应用")
        btn_save.setDefault(True)
        btn_cancel.clicked.connect(self.close)
        btn_save.clicked.connect(self._save)
        row.addWidget(btn_cancel)
        row.addWidget(btn_save)
        lay.addLayout(row)

    # ---------------------------------------------------------------- 通用
    @staticmethod
    def _tune_form(f: QFormLayout) -> None:
        """统一表单对齐：标签与控件垂直居中，行距一致。

        默认 QFormLayout 的标签是 AlignTop，遇到比标签高的控件（下拉框、
        换行文本）时文字会明显偏上，看起来"没在两行中间"。
        """
        # 标签左对齐：与卡片标题、复选框统一左边缘，不再挤向右边的控件列
        f.setLabelAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        # 表单整体靠上（不要垂直居中，否则页面顶部会出现一大片空白）；
        # 单行的垂直居中只由 setLabelAlignment 负责。
        f.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        f.setVerticalSpacing(12)
        f.setHorizontalSpacing(14)

    @classmethod
    def _form(cls) -> tuple[QWidget, QFormLayout]:
        w = QWidget()
        f = QFormLayout(w)
        f.setContentsMargins(18, 18, 18, 18)
        f.setSpacing(10)
        cls._tune_form(f)
        return w, f

    @staticmethod
    def _scrollable(content: QWidget) -> QWidget:
        """内容页放进滚动区：窗口拉小也不会把下面的设置直接裁掉。

        个人词典页有自带滚动的表格，不套这层，避免双层滚动条。
        """
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setObjectName("tabScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        return page

    @staticmethod
    def _card(title: str) -> tuple[QFrame, QVBoxLayout]:
        """卡片：标题作为卡片内独立一行，垂直居中、与内容严格左对齐。

        替代 QGroupBox::title（浮在边框线上、贴左上角，视觉上明显偏上偏左）。
        """
        frame = QFrame()
        frame.setObjectName("card")
        v = QVBoxLayout(frame)
        v.setContentsMargins(16, 13, 16, 14)
        v.setSpacing(9)
        head = QLabel(title)
        head.setObjectName("cardTitle")
        head.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        head.setMinimumHeight(20)
        v.addWidget(head)
        return frame, v

    def _build_general(self):
        w, f = self._form()
        s = self.settings.data
        self.ed_hotkey = HotkeyEdit(s["hotkey_dictate"])
        self.ed_hotkey_ask = HotkeyEdit(s["hotkey_ask"])
        self.ck_ptt = QCheckBox("按住快捷键说话，松开即结束")
        self.ck_ptt.setChecked(bool(s["push_to_talk"]))
        self.cb_inject = QComboBox()
        self.cb_inject.addItems(["paste", "clipboard_only", "type"])
        self.cb_inject.setCurrentText(s["inject_method"])
        self.ck_restore = QCheckBox("粘贴后恢复原剪贴板内容")
        self.ck_restore.setChecked(bool(s["restore_clipboard"]))
        self.ck_offline = QCheckBox("强制离线锁（禁止一切 IP 连接）")
        self.ck_offline.setChecked(bool(s["offline_lock"]))
        self.ck_offline.setEnabled(False)  # 安全项，安装后不可关闭
        self.ck_login = QCheckBox("开机自动启动")
        self.ck_login.setChecked(bool(s["launch_at_login"]))
        self.ck_smart = QCheckBox("智能输出：有输入框才粘贴，没有输入框只放进剪贴板")
        self.ck_smart.setChecked(bool(s.get("smart_output", True)))
        self.cb_unknown = QComboBox()
        self.cb_unknown.addItems(["clipboard", "paste"])
        self.cb_unknown.setCurrentText(s.get("smart_output_when_unknown", "clipboard"))
        self.cb_unknown.setToolTip(
            "微信 / Electron 等应用可能不暴露焦点控件。clipboard=保守只复制；paste=按老方式自动粘贴"
        )
        self.cb_theme = QComboBox()
        for key, name in theme_items():
            self.cb_theme.addItem(name, key)
        cur = get_theme(s.get("theme", DEFAULT_THEME))
        idx = self.cb_theme.findData(cur.key)
        self.cb_theme.setCurrentIndex(max(0, idx))
        self.cb_theme.currentIndexChanged.connect(self._preview_theme)
        f.addRow("听写快捷键", self.ed_hotkey)
        f.addRow("Ask / 编辑快捷键", self.ed_hotkey_ask)
        if IS_WIN:
            # 默认值由 DEFAULT_SETTINGS 推导，不再写死「单按 Alt」——那个默认值
            # 已因误触改为三键组合，写死的文案会与新默认值自相矛盾。
            hint_left = QLabel(
                f"默认听写键是 {default_hotkey_hint()}；"
                "点击输入框后可改录单个 Alt / Ctrl / Win 或组合键；退格 / Esc 清空")
            hint_right = QLabel("系统级热键，免授权；保存后立即生效")
        else:
            hint_left = QLabel("点击输入框后按键即可录入：组合键（⌘+Shift+空格）或单个键（Option / fn / 字母）；退格清空")
            hint_right = QLabel("组合键免授权最可靠；单键需输入监控授权；保存后立即生效")
        hint_left.setWordWrap(True)
        hint_right.setWordWrap(True)
        hint_left.setAlignment(Qt.AlignVCenter)
        hint_right.setAlignment(Qt.AlignVCenter)
        f.addRow(hint_left, hint_right)
        f.addRow(self.ck_ptt)
        f.addRow("文字输出方式", self.cb_inject)
        f.addRow(self.ck_restore)
        f.addRow(self.ck_offline)
        f.addRow(self.ck_login)
        f.addRow(self.ck_smart)
        f.addRow("焦点无法判断时", self.cb_unknown)
        f.addRow("界面主题", self.cb_theme)
        # 浮层样式：下拉用 data 存机器值（classic/pill），显示文案与值分离。
        # 旧 bug：_save() 曾用 currentText() 把中文文案存进配置，启动时
        # RecordingOverlay 拿到非 "pill" 值回退成经典两窗——界面显示胶囊、
        # 实际跑旧样式。这里同时兼容历史脏值。
        self.cb_overlay_style = QComboBox()
        self.cb_overlay_style.addItem("经典（文字 / 曲线两窗）", "classic")
        self.cb_overlay_style.addItem("胶囊（单条椭圆）", "pill")
        cur_style = str(s.get("overlay_style", "pill"))
        if "胶囊" in cur_style or cur_style == "pill":
            idx = 1
        elif "经典" in cur_style or cur_style == "classic":
            idx = 0
        else:
            idx = 1  # 未知历史值按默认胶囊处理
        self.cb_overlay_style.setCurrentIndex(idx)
        self.cb_overlay_style.setToolTip(
            "胶囊：左 × 取消 / 中间实时识别文字 / 音量波形 / 右 ✓ 确认，"
            "都在一条椭圆框内，配色跟随主题，可拖动、拖右边缘调宽。"
            "经典：上方实时文字 + 下方声音曲线两窗。切换立即生效，无需保存")
        self.cb_overlay_style.currentIndexChanged.connect(self._apply_overlay_style)
        f.addRow("浮层样式", self.cb_overlay_style)
        self.ck_sound = QCheckBox("交互声音：开始 / 结束听写的提示音")
        self.ck_sound.setChecked(bool(s.get("interaction_sound", True)))
        f.addRow(self.ck_sound)
        self.ck_mute_others = QCheckBox("语音输入时静音其他活动音频")
        self.ck_mute_others.setChecked(bool(s.get("mute_others_during_input", False)))
        self.ck_mute_others.setToolTip(
            "开始听写时临时静音系统输出，结束后自动恢复原状态")
        f.addRow(self.ck_mute_others)
        self.tabs.addTab(self._scrollable(w), "常规")

    def _apply_overlay_style(self):
        """浮层样式切换立即生效并落盘（不依赖点「保存并应用」）。"""
        val = self.cb_overlay_style.currentData() or "pill"
        try:
            self.settings.set("overlay_style", val)
        except Exception:
            pass
        self.overlay_style_previewed.emit(val)

    def _preview_theme(self):
        key = self.cb_theme.currentData() or DEFAULT_THEME
        self.setStyleSheet(ui_stylesheet(get_theme(key)))
        self.theme_previewed.emit(key)

    def _build_asr(self):
        w, f = self._form()
        s = self.settings.data
        self.cb_model = QComboBox()
        self.cb_model.addItems(["sensevoice", "whisper"])
        self.cb_model.setCurrentText(s["model"])
        self.cb_lang = QComboBox()
        self.cb_lang.addItems(["auto", "zh", "en", "yue", "ja", "ko"])
        self.cb_lang.setCurrentText(s["language"])
        self.cb_accel = QComboBox()
        self.cb_accel.addItems(["auto", "cpu", "gpu"])
        self.cb_accel.setCurrentText(s.get("accelerator", "auto"))
        self.cb_accel.setToolTip("auto = 按本机实测智能调度；gpu = 强制 Core ML / CUDA，失败自动回退 CPU")
        self.cb_precision = QComboBox()
        self.cb_precision.addItems(["fp32", "int8", "auto"])
        self.cb_precision.setCurrentText(s.get("precision", "fp32"))
        self.cb_precision.setToolTip("fp32 全精度：轻声、长句、噪声下更稳；int8 量化：体积更小、冷启动更快")
        self.cb_sensitivity = QComboBox()
        self.cb_sensitivity.addItems(["standard", "high", "max"])
        self.cb_sensitivity.setCurrentText(s.get("sensitivity", "high"))
        self._initial_sensitivity = self.cb_sensitivity.currentText()
        self.ck_recheck = QCheckBox("低电平片段二次复核（用额外算力换取轻声不丢字）")
        self.ck_recheck.setChecked(bool(s.get("gpu_recheck", True)))
        self.lb_accel = QLabel("\n".join(accel.status_lines()))
        self.lb_accel.setWordWrap(True)
        self.lb_accel.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # 绝不能用 MinimumExpanding：窗口拉高时它会吃掉几百像素空白，
        # 把「本机加速状态」的标签和值拉开半屏（与关于页同一个 bug）。
        # Preferred 让行高只由文字内容决定。
        self.lb_accel.setMinimumWidth(400)
        self.lb_accel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.sp_threads = QSpinBox()
        self.sp_threads.setRange(0, 16)
        self.sp_threads.setValue(int(s["num_threads"]))
        self.sp_threads.setToolTip("0 = 自动（最多 4 线程）")
        self.ck_vad = QCheckBox("启用 Silero VAD 端点检测（推荐）")
        self.ck_vad.setChecked(bool(s["vad_enabled"]))
        self.sl_threshold = QSlider()
        self.sl_threshold.setOrientation(Qt.Horizontal)
        self.sl_threshold.setRange(10, 80)
        self.sl_threshold.setValue(int(float(s["vad_threshold"]) * 100))
        self.lb_threshold = QLabel(f"{s['vad_threshold']:.2f}（越小越灵敏）")
        self.sl_threshold.valueChanged.connect(lambda v: self.lb_threshold.setText(f"{v/100:.2f}（越小越灵敏）"))
        self.sp_silence = QDoubleSpinBox()
        self.sp_silence.setRange(0.1, 3.0)
        self.sp_silence.setSingleStep(0.05)
        self.sp_silence.setValue(float(s["vad_min_silence"]))
        self.sp_autostop = QDoubleSpinBox()
        self.sp_autostop.setRange(0, 10)
        self.sp_autostop.setSingleStep(0.2)
        self.sp_autostop.setValue(float(s["auto_stop_silence_s"]))
        self.ck_agc = QCheckBox("低音量自动增益（提升内置麦克风灵敏度）")
        self.ck_agc.setChecked(bool(s["agc_enabled"]))
        self.sp_max = QSpinBox()
        self.sp_max.setRange(10, 1800)
        self.sp_max.setValue(int(s["max_record_seconds"]))
        f.addRow("识别模型", self.cb_model)
        # 语音模型：安装包不携带，首次在应用内下载一次，之后永久离线
        self.lb_model = QLabel()
        self.lb_model.setWordWrap(True)
        self.pb_model = QProgressBar()
        self.pb_model.setRange(0, 1000)
        self.pb_model.setValue(0)
        self.pb_model.hide()
        self.btn_model = QPushButton("下载语音模型（约 240 MB）")
        self.btn_model.clicked.connect(self._download_models)
        model_box = QWidget()
        model_lay = QVBoxLayout(model_box)
        model_lay.setContentsMargins(0, 0, 0, 0)
        model_lay.setSpacing(4)
        model_lay.addWidget(self.lb_model)
        model_lay.addWidget(self.pb_model)
        model_lay.addWidget(self.btn_model)
        f.addRow("语音模型", model_box)
        self._refresh_model_state()

        f.addRow("识别语言", self.cb_lang)
        f.addRow("推理后端（GPU）", self.cb_accel)
        f.addRow("权重精度", self.cb_precision)
        f.addRow("灵敏度档位", self.cb_sensitivity)
        f.addRow(self.ck_recheck)
        f.addRow("本机加速状态", self.lb_accel)
        f.addRow("推理线程数", self.sp_threads)
        f.addRow(self.ck_vad)
        # VAD 阈值：滑块与数值并排，避免数值掉到下一行
        vad_row = QWidget()
        vad_h = QHBoxLayout(vad_row)
        vad_h.setContentsMargins(0, 0, 0, 0)
        vad_h.addWidget(self.sl_threshold)
        vad_h.addWidget(self.lb_threshold)
        vad_h.addStretch(1)
        f.addRow("VAD 灵敏度阈值", vad_row)
        f.addRow("静音判定（秒）", self.sp_silence)
        f.addRow("说完自动结束（秒，0=关闭）", self.sp_autostop)
        f.addRow(self.ck_agc)
        f.addRow("单次最长录音（秒）", self.sp_max)

        # 输入麦克风：即选即用（写入配置，下次听写生效）；失败自动回退系统默认
        self.cb_input_device = QComboBox()
        self.cb_input_device.addItem("跟随系统默认（自动检测）", None)
        self._reload_input_devices()
        self.cb_input_device.currentIndexChanged.connect(self._apply_input_device)
        btn_refresh_dev = QPushButton("刷新")
        btn_refresh_dev.setToolTip("重新扫描本机输入设备（插入/拔出麦克风后点此）")
        btn_refresh_dev.clicked.connect(self._reload_input_devices)
        mic_row = QHBoxLayout()
        mic_row.addWidget(self.cb_input_device, 1)
        mic_row.addWidget(btn_refresh_dev)
        mic_widget = QWidget()
        mic_widget.setLayout(mic_row)
        f.addRow("输入麦克风", mic_widget)

        buttons = QHBoxLayout()
        btn_devices = QPushButton("选择输入麦克风…")
        btn_devices.clicked.connect(self._show_devices)
        buttons.addWidget(btn_devices)
        buttons.addStretch(1)
        f.addRow("", buttons)
        self.tabs.addTab(self._scrollable(w), "识别")

    def _reload_input_devices(self):
        """重填输入设备下拉：第一项固定「跟随系统默认」，其余为真实输入设备。"""
        try:
            cur = self.cb_input_device.currentData()
        except Exception:
            cur = self.settings.get("input_device")
        self.cb_input_device.blockSignals(True)
        self.cb_input_device.clear()
        # 把自检选中的设备显示出来：否则用户看到「跟随系统默认」，
        # 却不知道自己那台坏了、程序其实在用另一台，排查时无从下手。
        auto_name = str(self.settings.get("auto_input_device_name") or "").strip()
        auto_label = (f"跟随系统默认（自动使用：{auto_name}）" if auto_name
                      else "跟随系统默认（自动检测）")
        self.cb_input_device.addItem(auto_label, None)
        try:
            from ..core.recorder import Recorder
            devs = Recorder.devices()
        except Exception:
            devs = []
        for d in devs:
            self.cb_input_device.addItem(
                f"{d['name']}（{d['channels']} 声道）", int(d["index"]))
        idx = 0
        for i in range(self.cb_input_device.count()):
            if self.cb_input_device.itemData(i) == cur:
                idx = i
                break
        self.cb_input_device.setCurrentIndex(idx)
        self.cb_input_device.blockSignals(False)

    def _apply_input_device(self):
        """选择输入麦克风立即落盘（下次开始听写生效）。"""
        try:
            self.settings.set("input_device", self.cb_input_device.currentData())
        except Exception:
            pass

    def _build_polish(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(18, 18, 18, 18)
        box, gl = self._card("本地智能润色（逐项可关，全部在本机执行）")
        self.post_checks = {}
        opts = self.settings.get("postprocess", {})
        for key, label in POST_LABELS:
            cb = QCheckBox(label)
            cb.setChecked(bool(opts.get(key, True)))
            self.post_checks[key] = cb
            gl.addWidget(cb)
        v.addWidget(box)

        box2, v2 = self._card("语气与模式")
        fl = QFormLayout()
        fl.setContentsMargins(0, 0, 0, 0)
        self._tune_form(fl)
        v2.addLayout(fl)
        self.cb_tone = QComboBox()
        self.cb_tone.addItems(["auto", "formal", "casual", "code", "none"])
        self.cb_tone.setCurrentText(self.settings.get("tone_mode", "auto"))
        self.ed_target = QLineEdit(self.settings.get("target_language", "en"))
        fl.addRow("按应用切换语气", self.cb_tone)
        fl.addRow("翻译模式目标语言", self.ed_target)
        v.addWidget(box2)

        box3, bl = self._card("智能整理与大模型")
        # 全部用 QVBoxLayout 全宽纵排：QFormLayout 对「自动换行的多行标签」行高
        # 计算不准，会出现「字叠字」；复选框长文案单行也会被右缘裁掉。
        bl.setSpacing(8)
        intro = QLabel("默认不参与每次听写（实测多等 1~3 秒且可能改坏原文）；"
                       "需要精修时到「本机历史 → 重新整理」手动触发")
        intro.setWordWrap(True)
        intro.setAlignment(Qt.AlignVCenter)
        intro.setStyleSheet("color:#8A94A8;")
        bl.addWidget(intro)
        # 复选框文案只留标题，长说明拆成独立换行标签
        self.ck_organize = QCheckBox("每次听写都做智能整理（默认关）")
        self.ck_organize.setChecked(bool(self.settings.get("organize_llm", False)))
        bl.addWidget(self.ck_organize)
        organize_hint = QLabel(
            "只去口头禅和改口，保留全部内容不做摘要删减；输出明显变短会自动重试或回退。"
            "开启后每次口述都会等大模型整理完才出字。")
        organize_hint.setWordWrap(True)
        organize_hint.setAlignment(Qt.AlignVCenter)
        organize_hint.setStyleSheet("color:#8A94A8; padding-left:26px;")
        bl.addWidget(organize_hint)

        # ---- 大模型来源：本机模型（完全离线）/ 外部大模型（需联网），选哪个就只显示哪一组 ----
        src_row = QHBoxLayout()
        src_label = QLabel("大模型来源")
        src_label.setAlignment(Qt.AlignVCenter)
        self.cb_llm_backend = QComboBox()
        self.cb_llm_backend.addItem("本机模型（GGUF，完全离线）", "local")
        self.cb_llm_backend.addItem("外部大模型（需联网，兼容 chat/completions 接口）", "remote")
        self.cb_llm_backend.setCurrentIndex(
            max(0, self.cb_llm_backend.findData(str(self.settings.get("llm_backend", "local")))))
        self.cb_llm_backend.currentIndexChanged.connect(lambda _i: self._show_llm_backend())
        src_row.addWidget(src_label)
        src_row.addWidget(self.cb_llm_backend, 1)
        bl.addLayout(src_row)

        self.fr_llm_local = QFrame()
        local_lay = QVBoxLayout(self.fr_llm_local)
        local_lay.setContentsMargins(0, 0, 0, 0)
        local_lay.setSpacing(8)
        self.ck_llm = QCheckBox("启用本地 LLM（深度改写 / 翻译 / 问答 / 一键总结）")
        self.ck_llm.setChecked(bool(self.settings.get("llm_enabled", False)))
        local_lay.addWidget(self.ck_llm)
        model_row = QHBoxLayout()
        model_label = QLabel("模型文件")
        model_label.setAlignment(Qt.AlignVCenter)
        model_row.addWidget(model_label)
        self.ed_llm_path = QLineEdit(self.settings.get("llm_model_path", ""))
        btn_browse = QPushButton("选择模型")
        btn_browse.clicked.connect(self._browse_llm)
        model_row.addWidget(self.ed_llm_path, 1)
        model_row.addWidget(btn_browse)
        local_lay.addLayout(model_row)
        bl.addWidget(self.fr_llm_local)

        self.fr_llm_remote = QFrame()
        remote_lay = QVBoxLayout(self.fr_llm_remote)
        remote_lay.setContentsMargins(0, 0, 0, 0)
        remote_lay.setSpacing(8)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        self._tune_form(form)
        self.ed_remote_url = QLineEdit(self.settings.get("remote_base_url", ""))
        self.ed_remote_url.setPlaceholderText("填到 v1 这一级即可，程序会自动拼接 /chat/completions")
        self.ed_remote_key = QLineEdit(self.settings.get("remote_api_key", ""))
        self.ed_remote_key.setEchoMode(QLineEdit.Password)
        self.ed_remote_model = QLineEdit(self.settings.get("remote_model", ""))
        self.sp_remote_timeout = QSpinBox()
        self.sp_remote_timeout.setRange(3, 180)
        self.sp_remote_timeout.setSuffix(" 秒")
        try:
            self.sp_remote_timeout.setValue(int(self.settings.get("remote_timeout_s", 30) or 30))
        except (TypeError, ValueError):
            self.sp_remote_timeout.setValue(30)
        form.addRow("接口地址", self.ed_remote_url)
        form.addRow("API Key", self.ed_remote_key)
        form.addRow("模型名称", self.ed_remote_model)
        form.addRow("最长等待", self.sp_remote_timeout)
        self.ed_remote_extra = QLineEdit(self.settings.get("remote_extra_body", ""))
        self.ed_remote_extra.setPlaceholderText('可选，JSON 对象，例如 {"thinking": {"type": "disabled"}}')
        self.ed_remote_extra.setToolTip(
            "原样合并进每次请求体，可用来关闭模型的思考过程等；必须是 JSON 对象，留空即不发")
        form.addRow("附加参数", self.ed_remote_extra)
        remote_lay.addLayout(form)
        test_row = QHBoxLayout()
        self.btn_remote_test = QPushButton("测试连接")
        self.btn_remote_test.clicked.connect(self._test_remote)
        self.lb_remote_test = QLabel("")
        self.lb_remote_test.setWordWrap(True)
        test_row.addWidget(self.btn_remote_test)
        test_row.addWidget(self.lb_remote_test, 1)
        remote_lay.addLayout(test_row)
        remote_hint = QLabel(
            "启用后，整理 / 语音编辑问答 / 翻译 / 一键总结会把识别后的文字发送到你填写的服务；"
            "音频始终只在本机处理，不会上传。API Key 明文保存在本机配置文件里。")
        remote_hint.setWordWrap(True)
        remote_hint.setAlignment(Qt.AlignVCenter)
        remote_hint.setStyleSheet("color:#8A94A8;")
        remote_lay.addWidget(remote_hint)
        bl.addWidget(self.fr_llm_remote)
        self._show_llm_backend()

        status_title = QLabel("整理状态")
        status_title.setAlignment(Qt.AlignVCenter)
        status_title.setStyleSheet("color:#8A94A8;")
        bl.addWidget(status_title)
        self.lb_llm_status = QLabel()
        self.lb_llm_status.setWordWrap(True)
        self.lb_llm_status.setAlignment(Qt.AlignVCenter)
        bl.addWidget(self.lb_llm_status)
        self.remote_tested.connect(self._on_remote_tested)
        v.addWidget(box3)
        v.addStretch(1)
        self.tabs.addTab(self._scrollable(w), "润色")
        self._refresh_llm_status()

    def _refresh_llm_status(self) -> None:
        """显示整理模型的真实就绪状态与放置路径提示。"""
        try:
            from ..core.pipeline import make_text_engine
            engine = (self.pipeline.llm if self.pipeline is not None
                      else make_text_engine(self.settings.data))
            self.lb_llm_status.setText(engine.status())
        except Exception as exc:  # 状态展示永不阻塞设置窗口
            self.lb_llm_status.setText(f"状态获取失败：{exc}")

    # ---------------------------------------------------------------- 大模型来源
    def _show_llm_backend(self) -> None:
        """「大模型来源」切换时，只显示对应那一组设置。"""
        remote = self.cb_llm_backend.currentData() == "remote"
        self.fr_llm_local.setVisible(not remote)
        self.fr_llm_remote.setVisible(remote)

    def _remote_form(self) -> dict:
        """外部大模型表单里的当前内容（去掉首尾空白）。"""
        return {
            "remote_base_url": self.ed_remote_url.text().strip(),
            "remote_api_key": self.ed_remote_key.text().strip(),
            "remote_model": self.ed_remote_model.text().strip(),
            "remote_timeout_s": int(self.sp_remote_timeout.value()),
            "remote_extra_body": self.ed_remote_extra.text().strip(),
        }

    def _test_remote(self) -> None:
        """用表单里当前填的内容（不必先保存）发一条极短的请求；结果回来前按钮置灰。"""
        data = dict(self.settings.data)
        data.update(self._remote_form())
        self.btn_remote_test.setEnabled(False)
        self.lb_remote_test.setStyleSheet("")
        self.lb_remote_test.setText("正在连接…")
        threading.Thread(target=self._remote_test_work, args=(data,), daemon=True).start()

    def _remote_test_work(self, data: dict) -> None:
        from ..core.remote_llm import RemoteTextEngine
        ok, msg, _secs = RemoteTextEngine(data).ping()
        self.remote_tested.emit(ok, msg)

    def _on_remote_tested(self, ok: bool, msg: str) -> None:
        # 请求在后台线程里发；Qt 控件只能由 GUI 线程更新，跨线程信号会自动排队到主线程
        self.btn_remote_test.setEnabled(True)
        self.lb_remote_test.setStyleSheet("color:#2E9E6B;" if ok else "color:#C0392B;")
        self.lb_remote_test.setText(msg)

    def _build_dictionary(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(18, 18, 18, 18)
        dict_intro = QLabel("人名、品牌、专业术语：识别时做热词偏置，识别后做同音/近形纠错。")
        dict_intro.setWordWrap(True)
        dict_intro.setAlignment(Qt.AlignVCenter)
        v.addWidget(dict_intro)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["标准写法", "常见错写/别名（逗号分隔）", "替换为（可空）"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        v.addWidget(self.table)
        row = QHBoxLayout()
        self.ed_term = QLineEdit()
        self.ed_term.setPlaceholderText("标准写法，如：张伟 / sayo")
        self.ed_alias = QLineEdit()
        self.ed_alias.setPlaceholderText("常见误识别，如：张卫,章伟")
        btn_add = QPushButton("添加 / 更新")
        btn_add.clicked.connect(self._add_term)
        btn_del = QPushButton("删除选中")
        btn_del.clicked.connect(self._del_term)
        row.addWidget(self.ed_term, 2)
        row.addWidget(self.ed_alias, 2)
        row.addWidget(btn_add)
        row.addWidget(btn_del)
        v.addLayout(row)
        self._reload_terms()
        self.tabs.addTab(w, "个人词典")

    def _build_privacy(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(18, 18, 18, 18)
        perm_intro = QLabel("权限状态（仅本机读取，不做任何联网校验）")
        perm_intro.setAlignment(Qt.AlignVCenter)
        v.addWidget(perm_intro)
        self.perm_labels = []
        for st in permissions.check():
            state = "已授权" if st.granted is True else ("未授权" if st.granted is False else "需人工确认")
            box, lay = self._card(f"{st.label} · {state}")
            for txt in (PERMISSION_HELP.get(st.key, st.hint), st.hint):
                lb = QLabel(txt)
                lb.setWordWrap(True)
                lb.setAlignment(Qt.AlignVCenter)
                lay.addWidget(lb)
            btn = QPushButton("打开麦克风设置" if IS_WIN else "打开系统设置")
            key = st.key
            btn.clicked.connect(lambda _, k=key: self._open_permission_settings(k))
            lay.addWidget(btn)
            v.addWidget(box)
        if IS_WIN:
            note = QLabel(
                "Windows 只需麦克风授权；全局快捷键与文字写入输入框都是系统默认能力，"
                "无需其他系统授权。")
            note.setWordWrap(True)
            v.addWidget(note)
        self.sp_retention = QSpinBox()
        self.sp_retention.setRange(0, 3650)
        self.sp_retention.setValue(int(self.settings.get("history_retention_days", 365)))
        self.ck_save_audio = QCheckBox("在本机留存录音文件（默认关闭，仅保存在用户数据目录）")
        self.ck_save_audio.setChecked(bool(self.settings.get("save_audio", False)))
        btn_perm = QPushButton("重新检测麦克风权限" if IS_WIN
                               else "一键重新申请系统权限（麦克风 / 辅助功能 / 输入监控）")
        btn_perm.clicked.connect(self._request_permissions)
        f = QFormLayout()
        self._tune_form(f)
        f.addRow("历史保留天数（0=永久）", self.sp_retention)
        v.addLayout(f)
        v.addWidget(self.ck_save_audio)
        v.addWidget(btn_perm)
        v.addStretch(1)
        self.tabs.addTab(self._scrollable(w), "权限与隐私")

    def _build_about(self):
        """关于页：滚动区 + 手工行布局。

        旧实现把换行 QLabel 放进 QFormLayout，还给了 MinimumExpanding 纵向
        策略：窗口一拉高，这三行就把几百像素的空白全吃掉，标签与值相隔
        半屏；其余多行说明被压到单行高度，字叠字、底部被裁。手工行 + 滚动
        区让每一行高度完全由内容决定，任何窗口尺寸下都不重叠、不裁切。
        """
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setObjectName("aboutScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        rows = QVBoxLayout(body)
        rows.setContentsMargins(20, 18, 20, 18)
        rows.setSpacing(16)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        def value_label(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setWordWrap(True)
            lb.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            lb.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
            return lb

        def add_row(label: str, value) -> QLabel:
            row = QHBoxLayout()
            row.setSpacing(14)
            key = QLabel(label)
            key.setObjectName("aboutKey")
            key.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            key.setMinimumWidth(96)
            key.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            val = value if isinstance(value, QWidget) else value_label(str(value))
            row.addWidget(key)
            row.addWidget(val, 1)
            rows.addLayout(row)
            return val

        engine = ASREngine(models_dir(), self.settings.data)
        ok, msg = engine.check_models()
        from ..core.pipeline import make_text_engine

        add_row("版本", f"{APP_NAME} v{APP_VERSION}")
        remote_on = str(self.settings.get("llm_backend", "local")) == "remote"
        add_row("运行方式",
                "运行时完全离线 · 模型首次需联网下载一次 · 无账号 · 无更新检查 · 无遥测"
                + ("；已启用外部大模型：整理 / 语音编辑问答 / 翻译 / 一键总结时会把识别后的文字"
                   "发送到你填写的服务（音频不上传）" if remote_on else ""))
        self.lb_models = add_row(
            "模型状态", "模型完整 ✓" if ok else
            "模型缺失 ✗  请在「识别」页点「下载语音模型」（仅这一步需联网）\n" + msg)
        self.lb_model_dir = add_row("模型目录", str(models_dir()))
        add_row("推理配置", accel.capability_summary(self.settings.data))
        add_row("实时浮层",
                "单条胶囊浮层：左 × 取消、中间实时识别文字、右侧随音量变化的曲线、"
                "右 ✓ 确认。可在桌面拖动、可拉伸宽度，位置与宽度重启后保持。")
        add_row("GPU 说明",
                "GPU 只提供算力；准确率来自 fp32 全精度与二次复核，灵敏度来自 VAD 档位。"
                "本机小模型短句实测 CPU 更快，可强制 GPU 对比。")
        self.lb_llm = add_row("大模型", make_text_engine(self.settings.data).status())
        add_row("数据位置", str(self.settings.path.parent))
        rows.addStretch(1)
        self.tabs.addTab(page, "关于")

    # ---------------------------------------------------------------- 语音模型
    def _active_models_dir(self):
        asr = getattr(getattr(self, "pipeline", None), "asr", None)
        return getattr(asr, "models_dir", None) or models_dir()

    def _refresh_model_state(self) -> None:
        # 只比对大小（毫秒级）：设置窗口每次打开都会调用，不能在这里读 240 MB 算哈希。
        missing = model_download.light_missing(self._active_models_dir())
        if not missing:
            self.lb_model.setText("模型完整 ✓ 可以开始听写")
            self.btn_model.setEnabled(False)
            self.btn_model.setText("语音模型已安装")
            return
        total = sum(f.size for f in missing) / (1024 * 1024)
        self.lb_model.setText(
            f"模型未安装：还缺 {len(missing)} 个文件，共约 {total:.0f} MB。\n"
            "程序会在后台自动下载并重试，也可以点下面的按钮手动开始；下载一次后永久离线。")
        self.btn_model.setEnabled(True)
        self.btn_model.setText("下载语音模型")

    def refresh_model_state(self) -> None:
        """供主程序在后台下载完成后刷新界面。"""
        self._refresh_model_state()

    def _download_models(self) -> None:
        if getattr(self, "_model_thread", None) is not None:
            return
        self.btn_model.setEnabled(False)
        self.btn_model.setText("正在下载…")
        self.pb_model.show()
        self.pb_model.setValue(0)
        self.lb_model.setText("正在连接模型镜像…")
        thread = ModelDownloadThread(user_models_dir())
        thread.progress.connect(self._on_model_progress)
        thread.done.connect(self._on_model_done)
        self._model_thread = thread
        thread.start()

    @Slot(str, int, int)
    def _on_model_progress(self, relative: str, done: int, total: int) -> None:
        pct = int(done * 1000 / total) if total else 0
        self.pb_model.setValue(max(0, min(1000, pct)))
        self.lb_model.setText(
            f"正在下载 {relative}：{done / 1048576:.1f} / {total / 1048576:.1f} MB")

    @Slot(bool, str)
    def _on_model_done(self, ok: bool, message: str) -> None:
        self._model_thread = None
        self.pb_model.hide()
        if ok:
            self.lb_model.setText("模型完整 ✓ 可以开始听写")
            self.btn_model.setText("语音模型已安装")
            self.btn_model.setEnabled(False)
            self.models_ready.emit()
            QMessageBox.information(self, "语音模型", message)
        else:
            self.lb_model.setText("下载失败：" + message)
            self.btn_model.setText("重试下载")
            self.btn_model.setEnabled(True)

    # ---------------------------------------------------------------- 动作
    def _open_permission_settings(self, key: str) -> None:
        """打开系统设置并给出可见反馈（以前静默失败，用户以为按钮没反应）。"""
        ok, note = permissions.open_settings_result(key)
        box = QMessageBox.information if ok else QMessageBox.warning
        box(self, "打开系统设置", note)

    def _request_permissions(self):
        if IS_WIN:
            # Windows 不能由应用主动弹授权框，直接打开麦克风隐私设置；
            # 关闭对话框后由调用方刷新权限状态。
            permissions.open_settings("microphone")
            QMessageBox.information(
                self, "麦克风权限",
                "已打开 Windows 麦克风隐私设置。\n"
                "请确认「麦克风访问」和「允许桌面应用访问麦克风」两个开关都已开启，"
                "关闭本提示后权限状态会自动刷新。",
            )
        else:
            permissions.request_all_async(force=True)
            QMessageBox.information(
                self, "正在申请权限",
                "已向系统发起授权，请留意屏幕上弹出的对话框并点「允许」。\n"
                "若某项曾被拒绝，系统不会再弹窗，会自动带您打开对应的本机设置面板。",
            )

    def _show_devices(self):
        """选择输入麦克风对话框：列表可点选，确定即应用并同步识别页下拉。"""
        from ..core.recorder import Recorder
        try:
            devs = Recorder.devices()
        except Exception as exc:
            devs = None
            err = str(exc)
        dlg = QDialog(self)
        dlg.setWindowTitle("选择输入麦克风")
        dlg.setMinimumWidth(480)
        dlg.setWindowModality(Qt.ApplicationModal)
        v = QVBoxLayout(dlg)
        tip = QLabel("选中用于听写的输入设备后点「确定」；选「跟随系统默认」则自动使用系统当前输入。"
                     "指定设备不可用时会自动回退系统默认。")
        tip.setWordWrap(True)
        v.addWidget(tip)
        lst = None
        if devs is None:
            v.addWidget(QLabel(f"读取设备失败：{err}"))
        elif not devs:
            v.addWidget(QLabel("未发现输入设备"))
        else:
            lst = QListWidget()
            first = QListWidgetItem("跟随系统默认（自动检测）")
            first.setData(Qt.UserRole, None)
            lst.addItem(first)
            for d in devs:
                it = QListWidgetItem(f"{d['name']}（{d['channels']} 声道）")
                it.setData(Qt.UserRole, int(d["index"]))
                lst.addItem(it)
            cur_dev = self.settings.get("input_device")
            row = 0
            for i in range(lst.count()):
                if lst.item(i).data(Qt.UserRole) == cur_dev:
                    row = i
                    break
            lst.setCurrentRow(row)
            lst.itemDoubleClicked.connect(lambda _it: dlg.accept())
            v.addWidget(lst)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)
        if dlg.exec() == QDialog.Accepted and lst is not None:
            sel = lst.currentItem()
            val = sel.data(Qt.UserRole) if sel else None
            try:
                self.settings.set("input_device", val)
            except Exception:
                pass
            # 同步识别页「输入麦克风」下拉的选中项（不触发重复落盘）
            for i in range(self.cb_input_device.count()):
                if self.cb_input_device.itemData(i) == val:
                    self.cb_input_device.blockSignals(True)
                    self.cb_input_device.setCurrentIndex(i)
                    self.cb_input_device.blockSignals(False)
                    break

    def _browse_llm(self):
        p, _ = QFileDialog.getOpenFileName(self, "选择本地 GGUF 模型", "", "GGUF (*.gguf)")
        if p:
            self.ed_llm_path.setText(p)

    def _reload_terms(self):
        rows = self.storage.terms(enabled_only=False)
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            self.table.setItem(i, 0, QTableWidgetItem(r["term"]))
            self.table.setItem(i, 1, QTableWidgetItem(r.get("aliases", "")))
            self.table.setItem(i, 2, QTableWidgetItem(r.get("replacement", "")))

    def _add_term(self):
        term = self.ed_term.text().strip()
        if not term:
            return
        self.storage.add_term(term, self.ed_alias.text().split(","), "")
        self.ed_term.clear()
        self.ed_alias.clear()
        self._reload_terms()

    def _del_term(self):
        r = self.table.currentRow()
        if r < 0:
            return
        item = self.table.item(r, 0)
        if item:
            self.storage.remove_term(item.text())
            self._reload_terms()

    def _save(self):
        # 切换灵敏度档位时同步套用整组 VAD/增益参数；用户仍可在下方滑杆微调
        level = self.cb_sensitivity.currentText()
        threshold = self.sl_threshold.value() / 100
        silence = self.sp_silence.value()
        if level != self._initial_sensitivity:
            preset = sensitivity_preset(level)
            threshold = preset["vad_threshold"]
            silence = preset["vad_min_silence"]
            self.sl_threshold.setValue(int(threshold * 100))
            self.sp_silence.setValue(silence)
            self._initial_sensitivity = level
        dictate_hotkey = self.ed_hotkey.text().strip() or DEFAULT_SETTINGS["hotkey_dictate"]
        ask_hotkey = self.ed_hotkey_ask.text().strip() or DEFAULT_SETTINGS["hotkey_ask"]
        # 保存前校验：组合键（修饰键+普通键）或单个按键都合法（同 Typeless：
        # "press the key or key combination"）。单键如 option / fn / 单个字母。
        # 无效值直接拒绝保存、保留原可用配置，避免重建热键时整体失败。
        bad = [c for c in (dictate_hotkey, ask_hotkey) if not valid_hotkey(c)]
        if bad:
            if IS_WIN:
                advice = (
                    f"请使用组合键（如 {default_hotkey_hint()}），"
                    "点击输入框后按下再保存。本次未保存，原有快捷键保持不变。"
                )
            else:
                advice = (
                    "组合键（如 cmd+shift+space）最可靠、免授权；"
                    "单个按键（如 option、fn、d）需输入监控授权。"
                    "请点击输入框后按下一个组合键，然后重新保存。"
                    "\n本次未保存，原有快捷键保持不变。"
                )
            QMessageBox.warning(
                self, "快捷键无法注册",
                "以下按键无法注册为热键：\n  · " + "\n  · ".join(bad) + "\n\n" + advice)
            return
        backend = self.cb_llm_backend.currentData() or "local"
        if backend == "remote" and self._remote_form()["remote_extra_body"]:
            # 附加参数写错会让之后的每一次请求都失败：保存前就拦下来
            import json as _json
            try:
                extra_ok = isinstance(_json.loads(self._remote_form()["remote_extra_body"]), dict)
            except ValueError:
                extra_ok = False
            if not extra_ok:
                QMessageBox.warning(
                    self, "附加参数不是 JSON 对象",
                    "「附加参数」必须是 JSON 对象（形如 {\"key\": value}），或者留空。\n本次未保存。")
                return
        if backend == "remote" and self.settings.get("llm_backend", "local") != "remote":
            # 第一次切到外部大模型：把「会联网发送什么」说清楚，由用户确认
            if QMessageBox.question(
                    self, "启用外部大模型",
                    "切换后，整理 / 语音编辑问答 / 翻译 / 一键总结会把识别后的文字发送到你填写的服务；"
                    "音频始终只在本机处理，不会上传。\n\n确定启用吗？") != QMessageBox.Yes:
                return
        self.settings.update({
            "hotkey_dictate": dictate_hotkey,
            "hotkey_ask": ask_hotkey,
            "push_to_talk": self.ck_ptt.isChecked(),
            "inject_method": self.cb_inject.currentText(),
            "restore_clipboard": self.ck_restore.isChecked(),
            "launch_at_login": self.ck_login.isChecked(),
            "smart_output": self.ck_smart.isChecked(),
            "smart_output_when_unknown": self.cb_unknown.currentText(),
            "overlay_style": self.cb_overlay_style.currentData() or "pill",
            "interaction_sound": self.ck_sound.isChecked(),
            "mute_others_during_input": self.ck_mute_others.isChecked(),
            "input_device": self.cb_input_device.currentData(),
            "theme": self.cb_theme.currentData() or DEFAULT_THEME,
            "model": self.cb_model.currentText(),
            "language": self.cb_lang.currentText(),
            "accelerator": self.cb_accel.currentText(),
            "precision": self.cb_precision.currentText(),
            "sensitivity": level,
            "gpu_recheck": self.ck_recheck.isChecked(),
            "num_threads": self.sp_threads.value(),
            "vad_enabled": self.ck_vad.isChecked(),
            "vad_threshold": threshold,
            "vad_min_silence": silence,
            "vad_min_speech": sensitivity_preset(level)["vad_min_speech"],
            "agc_target_peak": sensitivity_preset(level)["agc_target_peak"],
            "auto_stop_silence_s": self.sp_autostop.value(),
            "agc_enabled": self.ck_agc.isChecked(),
            "max_record_seconds": self.sp_max.value(),
            "postprocess": {k: cb.isChecked() for k, cb in self.post_checks.items()},
            "tone_mode": self.cb_tone.currentText(),
            "target_language": self.ed_target.text().strip() or "en",
            "llm_enabled": self.ck_llm.isChecked(),
            "llm_model_path": self.ed_llm_path.text().strip(),
            "organize_llm": self.ck_organize.isChecked(),
            "llm_backend": backend,
            "history_retention_days": self.sp_retention.value(),
            "save_audio": self.ck_save_audio.isChecked(),
        })
        self.settings.update(self._remote_form())
        self.saved.emit(self.settings.data)
        QMessageBox.information(
            self, "已保存",
            "设置已写入本机配置。推理后端 / 权重精度会立即重新加载模型；快捷键已立即重新注册，无需重启。",
        )
