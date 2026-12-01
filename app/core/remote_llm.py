"""外部大模型适配层：把「调用模型」换成一次 HTTPS 请求，其余全部沿用 LocalTextEngine。

接口约定：兼容通用的 chat/completions（POST {接口地址}/chat/completions，Bearer 鉴权，非流式），
不绑定任何厂商；接口地址、API Key、模型名由用户在「设置 → 润色」里自己填写。

离线边界（与 model_download.py 同级，同样只在用户主动开启后才会联网）：
  · 默认来源是本机模型；只有设置里选了「外部大模型」且地址 / Key / 模型名齐全，这里才会发请求；
  · 语音永远只在本机识别，发出去的只有识别后的文字和提示词，绝不发送音频；
  · 每次请求都在 offline.network_allowed() 窗口内进行，请求结束（无论成败）立即恢复离线锁；
  · 任何失败都抛 RuntimeError，由上层保留规则润色原文并提示，绝不伪造结果。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request

from .llm import LocalTextEngine
from .offline import network_allowed


class RemoteTextEngine(LocalTextEngine):
    """提示词、长度守卫、数字 / 否定词守卫都与本机模型完全一致，只换了最底层的 _generate。"""

    SOURCE = "remote-llm"
    LABEL = "外部大模型"

    # 与本机模型唯一的提示词差别：外部模型不限于「只能基于给定文字作答」，
    # 用户可以直接用语音提问，答案写进当前输入框。
    _ASK_SYSTEM = (
        "你是语音输入助手。用户通过语音向你提问或下达指令，你的回答会直接写进用户正在使用的输入框。"
        "直接给出答案或改写后的文字，不要寒暄、不要复述问题、不要解释；回答尽量简洁。"
        "如果用户给了一段选中文字，优先围绕这段文字作答。只输出最终要写入输入框的内容。"
    )

    # ------------------------------------------------------------ 配置
    def _config(self) -> tuple[str, str, str]:
        s = self.settings
        return (str(s.get("remote_base_url", "") or "").strip(),
                str(s.get("remote_api_key", "") or "").strip(),
                str(s.get("remote_model", "") or "").strip())

    def available(self) -> bool:
        return all(self._config())

    @property
    def endpoint(self) -> str:
        return self._config()[0].rstrip("/") + "/chat/completions"

    def timeout(self) -> float:
        try:
            return max(3.0, float(self.settings.get("remote_timeout_s", 30)))
        except (TypeError, ValueError):
            return 30.0

    @staticmethod
    def _host(base_url: str) -> str:
        """只用于展示：https://example.com/v1 -> example.com（去掉可能的用户名密码部分）。"""
        rest = base_url.split("://", 1)[-1]
        return rest.split("/", 1)[0].rsplit("@", 1)[-1] or base_url

    def status(self) -> str:
        base, key, model = self._config()
        if not (base and key and model):
            missing = [name for name, value in (("接口地址", base), ("API Key", key), ("模型名", model))
                       if not value]
            return "外部大模型未配置：请在「设置 → 润色」填写" + "、".join(missing)
        return (f"外部大模型已配置：{model} @ {self._host(base)}"
                f"（需联网；只发送识别后的文字；最长等待 {self.timeout():.0f} 秒）")

    # ------------------------------------------------------------ 传输
    def _post(self, request: urllib.request.Request, timeout: float) -> bytes:
        """发一次请求并返回响应体。单独成方法是为了测试时能整体替换，不碰网络。"""
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.read()

    def _extra_body(self) -> dict:
        """设置里的「附加参数」（一个 JSON 对象），原样合并进每次请求体。

        很多模型默认带「思考」过程，整理一句话要等好几秒；服务方通常提供一个请求参数来关掉它。
        这里不认识任何具体服务，只负责把用户写的参数原样带上。留空即不发；
        写了但不是 JSON 对象时抛 ValueError，由 _generate 转成如实的失败提示，不悄悄忽略。
        """
        raw = str(self.settings.get("remote_extra_body", "") or "").strip()
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"附加请求参数不是合法的 JSON：{exc}") from exc
        if not isinstance(value, dict):
            raise ValueError('附加请求参数必须是一个 JSON 对象（形如 {"key": value}）')
        return value

    def _generate(self, system: str, user: str, max_tokens: int = 512,
                  temperature: float = 0.2) -> str:
        base, key, model = self._config()
        if not (base and key and model):
            raise RuntimeError("外部大模型未配置：需要接口地址、API Key 和模型名")
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            payload.update(self._extra_body())
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}",
                     "User-Agent": "sayo-remote-llm"})
        try:
            with network_allowed():   # 仅请求期间放行；离开时（含异常）立即恢复离线锁
                body = self._post(request, self.timeout())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(self._describe_http_error(exc)) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise RuntimeError(f"等待外部大模型超过 {self.timeout():.0f} 秒") from exc
            raise RuntimeError(f"连接外部大模型失败：{exc.reason}（检查接口地址与网络）") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise RuntimeError(f"等待外部大模型超过 {self.timeout():.0f} 秒") from exc
        return self._extract(body)

    @staticmethod
    def _describe_http_error(exc: urllib.error.HTTPError) -> str:
        code = exc.code
        if code in (401, 403):
            return f"外部大模型拒绝了请求（HTTP {code}）：API Key 无效或没有权限"
        if code == 404:
            return ("外部大模型接口不存在（HTTP 404）：接口地址填到 …/v1 这一级即可，"
                    "程序会自动拼接 /chat/completions；也请检查模型名")
        if code == 429:
            return "外部大模型限流或额度不足（HTTP 429），请稍后再试"
        if code >= 500:
            return f"外部大模型服务端错误（HTTP {code}），请稍后再试"
        return f"外部大模型请求失败（HTTP {code}）"

    @staticmethod
    def _extract(body: bytes) -> str:
        try:
            data = json.loads(body.decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError) as exc:
            raise RuntimeError("外部大模型返回的内容不是预期的格式") from exc
        if isinstance(content, list):   # 个别服务把回答拆成内容片段
            content = "".join(str(p.get("text", "")) if isinstance(p, dict) else str(p)
                              for p in content)
        return str(content or "").strip()

    # ------------------------------------------------------------ 设置页「测试连接」
    def ping(self) -> tuple[bool, str, float]:
        """发一条极短的请求。返回 (是否成功, 说明, 耗时秒)；失败原因来自真实的请求路径。"""
        t0 = time.perf_counter()
        base, key, model = self._config()
        missing = [name for name, value in (("接口地址", base), ("API Key", key), ("模型名", model))
                   if not value]
        if missing:
            return False, "请先填写" + "、".join(missing), 0.0
        try:
            text = self._generate("你是连通性测试助手。", "只回复两个字母：OK",
                                  max_tokens=8, temperature=0.0)
        except Exception as exc:
            secs = time.perf_counter() - t0
            return False, f"{exc}（{secs:.1f} 秒）", secs
        secs = time.perf_counter() - t0
        return True, f"连接成功 · {model} · {secs:.1f} 秒 · 回复：{text[:40] or '（空）'}", secs
