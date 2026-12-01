"""外部大模型适配层：请求格式、错误分类、离线锁窗口、流水线接入。传输层全部用假的，不联网。"""
from __future__ import annotations

import json
import socket
import urllib.error

import numpy as np
import pytest

from app.config import DEFAULT_SETTINGS
from app.core import offline
from app.core.asr import ASRResult
from app.core.llm import LocalTextEngine
from app.core.offline import audit_source
from app.core.pipeline import LLM_SOURCES, DictationPipeline, make_text_engine
from app.core.remote_llm import RemoteTextEngine
from app.core.storage import Storage

CFG = {"llm_backend": "remote", "remote_base_url": "https://llm.example/api/v1/",
       "remote_api_key": "sk-test", "remote_model": "test-model", "remote_timeout_s": 7}


def _engine(**overrides) -> RemoteTextEngine:
    data = dict(DEFAULT_SETTINGS)
    data.update(CFG)
    data.update(overrides)
    return RemoteTextEngine(data)


class _Transport:
    """假的传输层：记下请求与超时，按设定返回应答或抛错，并记录请求期间离线锁的状态。"""

    def __init__(self, reply="好的", error=None):
        self.reply, self.error = reply, error
        self.requests, self.timeouts, self.lock_states = [], [], []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        self.lock_states.append(offline.offline_lock_active())
        if self.error is not None:
            raise self.error
        return json.dumps({"choices": [{"message": {"content": self.reply}}]}).encode("utf-8")


def _payload(request) -> dict:
    return json.loads(request.data.decode("utf-8"))


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://llm.example/x", code, "boom", {}, None)


# ---------------------------------------------------------------- 配置与可用性
def test_not_available_until_every_field_is_set():
    eng = _engine(remote_api_key="")
    assert eng.available() is False and "API Key" in eng.status()
    eng = _engine()
    assert eng.available() is True and "test-model" in eng.status() and "llm.example" in eng.status()


def test_backend_selection_defaults_to_local():
    assert isinstance(make_text_engine(dict(DEFAULT_SETTINGS)), LocalTextEngine)
    assert isinstance(make_text_engine({**DEFAULT_SETTINGS, **CFG}), RemoteTextEngine)


def test_remote_settings_have_defaults():
    assert DEFAULT_SETTINGS["llm_backend"] == "local"
    for key in ("remote_base_url", "remote_api_key", "remote_model"):
        assert DEFAULT_SETTINGS[key] == ""
    assert DEFAULT_SETTINGS["remote_timeout_s"] == 30
    assert set(LLM_SOURCES) == {"local-llm", "remote-llm"}


# ---------------------------------------------------------------- 请求格式
def test_generate_posts_a_chat_completions_request(monkeypatch):
    eng, wire = _engine(), _Transport("整理后的正文")
    monkeypatch.setattr(eng, "_post", wire)
    assert eng._generate("系统提示", "用户内容", max_tokens=99, temperature=0.0) == "整理后的正文"
    (req,) = wire.requests
    assert req.full_url == "https://llm.example/api/v1/chat/completions"   # 地址末尾的斜杠只算一个
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer sk-test"
    assert req.get_header("Content-type") == "application/json"
    assert wire.timeouts == [7.0]
    assert _payload(req) == {
        "model": "test-model",
        "messages": [{"role": "system", "content": "系统提示"},
                     {"role": "user", "content": "用户内容"}],
        "temperature": 0.0, "max_tokens": 99, "stream": False}


def test_content_split_into_parts_is_joined(monkeypatch):
    eng = _engine()
    parts = json.dumps({"choices": [{"message": {"content": [
        {"type": "text", "text": "前半"}, {"type": "text", "text": "后半"}]}}]}).encode("utf-8")
    monkeypatch.setattr(eng, "_post", lambda request, timeout: parts)
    assert eng._generate("s", "u") == "前半后半"


def test_unexpected_response_is_an_error(monkeypatch):
    eng = _engine()
    monkeypatch.setattr(eng, "_post", lambda request, timeout: b"<html>502 Bad Gateway</html>")
    out, source = eng.organize("这是一段需要整理的口述内容，里面有二十多个字")
    assert source == "error" and "不是预期的格式" in out


def test_unconfigured_engine_never_posts(monkeypatch):
    calls = []
    eng = _engine(remote_model="")
    monkeypatch.setattr(eng, "_post", lambda request, timeout: calls.append(request))
    with pytest.raises(RuntimeError, match="未配置"):
        eng._generate("s", "u")
    assert calls == []


# ---------------------------------------------------------------- 错误分类
@pytest.mark.parametrize("code,fragment", [
    (401, "API Key 无效或没有权限"), (404, "接口地址填到"), (429, "限流或额度不足"),
    (500, "服务端错误"), (418, "HTTP 418"),
])
def test_http_errors_are_explained(code, fragment, monkeypatch):
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport(error=_http_error(code)))
    with pytest.raises(RuntimeError, match=fragment):
        eng._generate("s", "u")


def test_timeout_and_connection_errors_are_explained(monkeypatch):
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport(error=urllib.error.URLError(socket.timeout())))
    with pytest.raises(RuntimeError, match="超过 7 秒"):
        eng._generate("s", "u")
    monkeypatch.setattr(eng, "_post", _Transport(error=TimeoutError()))
    with pytest.raises(RuntimeError, match="超过 7 秒"):
        eng._generate("s", "u")
    monkeypatch.setattr(eng, "_post", _Transport(error=urllib.error.URLError(ConnectionRefusedError())))
    with pytest.raises(RuntimeError, match="连接外部大模型失败"):
        eng._generate("s", "u")


def test_error_is_reported_with_the_remote_label(monkeypatch):
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport(error=TimeoutError()))
    out, source = eng.organize("这是一段需要整理的口述内容，里面有二十多个字")
    assert source == "error" and out.startswith("[外部大模型整理失败：") and "超过 7 秒" in out


# ---------------------------------------------------------------- 继承来的守卫与提示词
def test_organize_reports_remote_source_and_keeps_guards(monkeypatch):
    eng, wire = _engine(), _Transport("太短")
    monkeypatch.setattr(eng, "_post", wire)
    src = "第一点确认需求，第二点写方案，第三点明天下午三点和项目组开会过一遍设计。"
    out, source = eng.organize(src)
    assert source == "fallback" and out == ""      # 两次都过度删减：宁可不整理，也不丢内容
    assert len(wire.requests) == 2
    assert "你上一次的输出删减了" in _payload(wire.requests[1])["messages"][0]["content"]
    wire.reply = "1. 确认需求\n2. 写方案\n3. 明天下午三点和项目组开会过一遍设计。"
    out, source = eng.organize(src)
    assert source == "remote-llm" and out.startswith("1.")


def test_ask_uses_general_assistant_prompt(monkeypatch):
    eng, wire = _engine(), _Transport("直接回答")
    monkeypatch.setattr(eng, "_post", wire)
    out, source = eng.ask("", "明天下午三点开会帮我写成一句提醒")
    assert source == "remote-llm" and out == "直接回答"
    system = _payload(wire.requests[0])["messages"][0]["content"]
    assert "语音输入助手" in system and "只能基于用户提供的文字" not in system
    assert "只能基于用户提供的文字" in LocalTextEngine._ASK_SYSTEM   # 本机模型的提示词保持原样


def test_local_engine_messages_are_unchanged(monkeypatch):
    eng = LocalTextEngine(dict(DEFAULT_SETTINGS))
    monkeypatch.setattr(eng, "available", lambda: True)

    def boom(*_a, **_k):
        raise RuntimeError("模型炸了")

    monkeypatch.setattr(eng, "_generate", boom)
    out, source = eng.organize("随便说点什么内容")
    assert source == "error" and out == "[本地模型整理失败：模型炸了]"
    monkeypatch.setattr(eng, "_generate", lambda s, u, max_tokens=512, temperature=0.2: "改写结果")
    assert eng.rewrite("一段文字", "语气改得委婉一些") == ("改写结果", "local-llm")


# ---------------------------------------------------------------- 离线锁
def test_offline_lock_is_open_only_during_the_request(monkeypatch):
    offline.enforce_offline_lock()
    assert offline.offline_lock_active() is True
    eng, wire = _engine(), _Transport("好的")
    monkeypatch.setattr(eng, "_post", wire)
    eng._generate("s", "u")
    assert wire.lock_states == [False]             # 请求期间放行
    assert offline.offline_lock_active() is True   # 请求结束立即恢复


def test_offline_lock_is_restored_after_a_failed_request(monkeypatch):
    offline.enforce_offline_lock()
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport(error=TimeoutError()))
    with pytest.raises(RuntimeError):
        eng._generate("s", "u")
    assert offline.offline_lock_active() is True


def test_source_audit_still_clean():
    assert audit_source("app") == []


# ---------------------------------------------------------------- 设置页「测试连接」
def test_ping_reports_success_and_latency(monkeypatch):
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport("OK"))
    ok, msg, secs = eng.ping()
    assert ok is True and "连接成功" in msg and "test-model" in msg and secs >= 0
    assert "OK" in msg


def test_ping_reports_missing_fields_and_failures(monkeypatch):
    ok, msg, _ = _engine(remote_model="").ping()
    assert ok is False and "模型名" in msg
    eng = _engine()
    monkeypatch.setattr(eng, "_post", _Transport(error=_http_error(401)))
    ok, msg, _ = eng.ping()
    assert ok is False and "API Key" in msg


# ---------------------------------------------------------------- 流水线
class _FakeASR:
    model_name = "fake"

    def __init__(self, text):
        self.text = text

    def transcribe(self, audio, hotwords=None, use_vad=True):
        return ASRResult(text=self.text, language="zh", segments=1, elapsed_ms=1, model="fake")


def _pipeline(tmp_path, monkeypatch, reply="1. 确认需求\n2. 写方案", error=None, **overrides):
    data = dict(DEFAULT_SETTINGS)
    data.update(CFG)
    data.update(overrides)
    wire = _Transport(reply, error)
    monkeypatch.setattr(RemoteTextEngine, "_post", lambda self, request, timeout: wire(request, timeout))
    storage = Storage(tmp_path / "t.db")
    asr = _FakeASR("嗯，我想说，第一，确认需求。第二，写方案。")
    return DictationPipeline(data, storage, asr, None), storage, wire


def test_pipeline_organize_with_remote_engine(tmp_path, monkeypatch):
    p, storage, wire = _pipeline(tmp_path, monkeypatch, organize_llm=True)
    r = p.process(np.zeros(1600, dtype=np.float32))
    assert "外部大模型整理" in r.applied and r.text.startswith("1.")
    assert len(wire.requests) == 1
    storage.close()


def test_pipeline_organize_failure_keeps_polished_text(tmp_path, monkeypatch):
    p, storage, _ = _pipeline(tmp_path, monkeypatch, organize_llm=True, error=TimeoutError())
    r = p.process(np.zeros(1600, dtype=np.float32))
    assert "确认需求" in r.text and "外部大模型整理" not in r.applied
    assert any("超过 7 秒" in w for w in r.warnings)
    storage.close()


def test_pipeline_translate_and_ask_with_remote_engine(tmp_path, monkeypatch):
    p, storage, _ = _pipeline(tmp_path, monkeypatch, reply="明天下午三点开会的提醒")
    r = p.process(np.zeros(100, dtype=np.float32), mode="translate")
    assert r.text == "明天下午三点开会的提醒" and "外部大模型翻译" in r.applied
    r = p.process(np.zeros(100, dtype=np.float32), mode="ask")
    assert "外部大模型问答" in r.applied and r.text == "明天下午三点开会的提醒"
    storage.close()


def test_pipeline_ask_error_is_surfaced_not_masked(tmp_path, monkeypatch):
    p, storage, _ = _pipeline(tmp_path, monkeypatch, error=TimeoutError())
    r = p.process(np.zeros(100, dtype=np.float32), mode="ask")
    assert any("外部大模型" in w and "超过 7 秒" in w for w in r.warnings)
    assert not any("GGUF" in w for w in r.warnings)
    storage.close()


def test_pipeline_remote_unconfigured_points_to_settings(tmp_path, monkeypatch):
    p, storage, _ = _pipeline(tmp_path, monkeypatch, remote_api_key="", organize_llm=True)
    r = p.process(np.zeros(1600, dtype=np.float32))
    assert any("设置 → 润色" in w and "外部大模型" in w for w in r.warnings)
    assert r.text  # 规则润色结果照常输出
    storage.close()


def test_pipeline_local_hints_keep_mentioning_the_local_model(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.llm.LocalTextEngine._candidate_model_paths", lambda self: [])
    storage = Storage(tmp_path / "local.db")
    p = DictationPipeline(dict(DEFAULT_SETTINGS), storage, _FakeASR("第一，确认需求"), None)
    r = p.process(np.zeros(100, dtype=np.float32), mode="translate")
    assert any("本地 GGUF" in w for w in r.warnings)
    assert p.uses_remote_llm("translate") is False
    storage.close()


def test_pipeline_overlay_hint_for_remote(tmp_path, monkeypatch):
    p, storage, _ = _pipeline(tmp_path, monkeypatch, organize_llm=True)
    assert p.uses_remote_llm("dictate") is True and p.uses_remote_llm("translate") is True
    storage.close()
    p, storage, _ = _pipeline(tmp_path, monkeypatch, organize_llm=False)
    assert p.uses_remote_llm("dictate") is False and p.uses_remote_llm("ask") is True
    storage.close()


# ---------------------------------------------------------------- 附加请求参数
def test_extra_body_is_merged_into_the_request(monkeypatch):
    eng, wire = _engine(remote_extra_body='{"thinking": {"type": "disabled"}}'), _Transport("好的")
    monkeypatch.setattr(eng, "_post", wire)
    eng._generate("s", "u")
    sent = _payload(wire.requests[0])
    assert sent["thinking"] == {"type": "disabled"}
    assert sent["model"] == "test-model" and sent["stream"] is False   # 其余字段不受影响


@pytest.mark.parametrize("raw,fragment", [
    ("not json", "不是合法的 JSON"),
    ("[1, 2]", "必须是一个 JSON 对象"),
])
def test_invalid_extra_body_is_reported_and_nothing_is_sent(raw, fragment, monkeypatch):
    calls = []
    eng = _engine(remote_extra_body=raw)
    monkeypatch.setattr(eng, "_post", lambda request, timeout: calls.append(request))
    out, source = eng.organize("这是一段需要整理的口述内容，里面有二十多个字")
    assert source == "error" and fragment in out and out.startswith("[外部大模型整理失败：")
    assert calls == []
    ok, msg, _ = eng.ping()
    assert ok is False and fragment in msg


def test_blank_extra_body_sends_the_plain_request(monkeypatch):
    assert DEFAULT_SETTINGS["remote_extra_body"] == ""
    eng, wire = _engine(remote_extra_body="   "), _Transport("好的")
    monkeypatch.setattr(eng, "_post", wire)
    eng._generate("s", "u")
    assert set(_payload(wire.requests[0])) == {"model", "messages", "temperature", "max_tokens", "stream"}
