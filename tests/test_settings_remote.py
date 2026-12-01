# -*- coding: utf-8 -*-
"""Settings UI tests for the LLM source switch (offscreen Qt, no network)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication, QLineEdit  # noqa: E402

from app.config import DEFAULT_SETTINGS  # noqa: E402
from app.core.storage import Storage  # noqa: E402
from app.ui.settings_window import SettingsWindow  # noqa: E402


class _Settings:
    """最小的 Settings 替身：只实现 SettingsWindow 用到的 get / data / update。"""

    def __init__(self, data=None, path=None):
        self.data = dict(DEFAULT_SETTINGS)
        self.data.update(data or {})
        self.path = path          # 「关于」页要显示配置文件所在目录

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, values):
        self.data.update(values)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _window(tmp_path, **data):
    settings = _Settings(data, path=tmp_path / "settings.json")
    return SettingsWindow(settings, Storage(tmp_path / "t.db"), None), settings


def test_default_source_is_local_and_remote_form_is_hidden(tmp_path, app):
    w, _ = _window(tmp_path)
    assert w.cb_llm_backend.currentData() == "local"
    assert w.fr_llm_local.isHidden() is False
    assert w.fr_llm_remote.isHidden() is True
    assert w._remote_form() == {"remote_base_url": "", "remote_api_key": "",
                                "remote_model": "", "remote_timeout_s": 30, "remote_extra_body": ""}


def test_switching_source_swaps_the_visible_group(tmp_path, app):
    w, _ = _window(tmp_path)
    w.cb_llm_backend.setCurrentIndex(w.cb_llm_backend.findData("remote"))
    assert w.fr_llm_local.isHidden() is True
    assert w.fr_llm_remote.isHidden() is False
    w.cb_llm_backend.setCurrentIndex(w.cb_llm_backend.findData("local"))
    assert w.fr_llm_local.isHidden() is False
    assert w.fr_llm_remote.isHidden() is True


def test_remote_form_reads_the_fields_and_strips_spaces(tmp_path, app):
    w, _ = _window(tmp_path)
    w.ed_remote_url.setText("  https://llm.example/v1/ ")
    w.ed_remote_key.setText(" sk-test ")
    w.ed_remote_model.setText(" test-model ")
    w.sp_remote_timeout.setValue(45)
    assert w._remote_form() == {"remote_base_url": "https://llm.example/v1/",
                                "remote_api_key": "sk-test", "remote_model": "test-model",
                                "remote_timeout_s": 45, "remote_extra_body": ""}


def test_saved_remote_settings_prefill_the_form(tmp_path, app):
    w, _ = _window(tmp_path, llm_backend="remote", remote_base_url="https://llm.example/v1",
                   remote_api_key="k", remote_model="m", remote_timeout_s=12)
    assert w.cb_llm_backend.currentData() == "remote"
    assert w.fr_llm_remote.isHidden() is False
    assert w.ed_remote_url.text() == "https://llm.example/v1"
    assert w.ed_remote_model.text() == "m"
    assert w.ed_remote_key.echoMode() == QLineEdit.EchoMode.Password   # API Key 不明文显示
    assert w.sp_remote_timeout.value() == 12
    assert "llm.example" in w.lb_llm_status.text() and "未配置" not in w.lb_llm_status.text()


def test_status_line_follows_the_selected_source(tmp_path, app):
    w, s = _window(tmp_path, llm_backend="remote", remote_api_key="k", remote_model="m")
    assert "接口地址" in w.lb_llm_status.text()      # 外部大模型没填齐：提示缺哪一项
    s.data["llm_backend"] = "local"
    w2, _ = _window(tmp_path)
    assert "GGUF" in w2.lb_llm_status.text() or "本地模型" in w2.lb_llm_status.text()


def test_connection_test_result_is_shown_without_freezing(tmp_path, app, monkeypatch):
    w, _ = _window(tmp_path)
    # 不起线程：直接走「后台线程发信号 → 界面回显」的后半段
    assert w.btn_remote_test.isEnabled()
    w._on_remote_tested(True, "连接成功 · test-model · 1.2 秒 · 回复：OK")
    assert w.btn_remote_test.isEnabled() and "连接成功" in w.lb_remote_test.text()
    w._on_remote_tested(False, "外部大模型拒绝了请求（HTTP 401）：API Key 无效或没有权限")
    assert "401" in w.lb_remote_test.text()


def test_extra_body_field_round_trips(tmp_path, app):
    w, _ = _window(tmp_path, llm_backend="remote",
                   remote_extra_body='{"thinking": {"type": "disabled"}}')
    assert w.ed_remote_extra.text() == '{"thinking": {"type": "disabled"}}'
    w.ed_remote_extra.setText('  {"a": 1} ')
    assert w._remote_form()["remote_extra_body"] == '{"a": 1}'
