"""回归：静音/噪声输入不得输出 The./Yeah. 这类幻觉词。

背景（本机实测，int8 权重）：不说话、只呼吸或敲键盘时，SenseVoice 不会返回
空串，而是稳定吐 The. / Yeah. / I. 。实时预览会先在浮层上闪一个英文词，终稿
还会把它写进输入框并占一条历史记录。用户看到的就是「没说话却先输出 the」。

判定必须同时满足「整条结果恰好是幻觉词」+「音频证据弱」，否则会把用户真的
只说了 the 的场合误杀。
"""
from __future__ import annotations

import pytest

from app.core.asr import (
    is_meaningless, is_noise_result, looks_like_hallucination,
    normalize_for_match,
)


# 实测的噪声输出：act 0.20~0.36、时长 1.0~2.2s
@pytest.mark.parametrize("text", [
    "The.", "the", " Yeah.", "I.", "Oh.", "嗯。", "谢谢观看。", "Thank you.",
])
def test_noise_words_are_dropped_when_evidence_is_weak(text):
    assert is_noise_result(text, active_ratio=0.24, duration_s=1.2)


@pytest.mark.parametrize("text", [
    ".", "。", "，", "……", "!", "？",
])
def test_punctuation_only_is_dropped(text):
    assert is_meaningless(text)
    assert is_noise_result(text, active_ratio=0.9, duration_s=3.0)


def test_blank_text_is_not_treated_as_meaningful():
    """纯空白本来就会被 strip 成空串，不算「有内容但无实义」。"""
    assert not is_meaningless("")
    assert not is_meaningless("  \n")


@pytest.mark.parametrize("text,ratio", [
    ("今天天气很好，我们下午3点开会。", 0.67),
    ("今天天。", 0.60),
    ("我想听 the 这首歌。", 0.62),      # 包含但不等于是幻觉词
    ("this is a test", 0.70),           # 多个词，不是单词幻觉
    ("谢谢你", 0.65),                   # 不等于是「谢谢」
])
def test_real_speech_is_kept(text, ratio):
    assert not is_noise_result(text, active_ratio=ratio, duration_s=3.0)


def test_strong_evidence_keeps_even_a_lone_english_word():
    """用户真的清晰说了一个 the：证据足够就不该被杀。"""
    assert not looks_like_hallucination("the", active_ratio=0.62, duration_s=1.4)


def test_short_clip_with_weak_evidence_is_still_dropped():
    """0.4s 的键盘声：有效帧占比低（实测 ≤0.36），按噪声处理。

    阈值 0.30（从 0.45 下调）：把「开头清嗓子 + 一句完整英文」这种真实场景
    （active_ratio 经常 0.30~0.50）保留下来，避免 v1.0.3 胶囊里
    左侧闪 Yes. 右侧空着的误杀。纯键盘/呼吸的 0.20~0.36 仍在阈值内。
    """
    assert looks_like_hallucination("The.", active_ratio=0.28, duration_s=0.4)
    # 边界值 0.30 视为「刚好保留」（不再 < 0.30）
    assert not looks_like_hallucination("The.", active_ratio=0.30, duration_s=0.4)


def test_genuine_short_answer_is_kept():
    """真的只说了一个「OK」，0.5 秒，但有效帧占比接近 1 —— 不能按噪声杀掉。

    早期版本把「时长短」单独当判据，这类正常短答会被静默吞掉，
    比吐出 the 更难排查（用户以为没录上）。
    """
    assert not looks_like_hallucination("OK.", active_ratio=0.92, duration_s=0.5)
    assert not looks_like_hallucination("嗯。", active_ratio=0.88, duration_s=0.6)


def test_unknown_ratio_requires_short_duration():
    """调用方没传分析结果时，只对极短音频下手，避免静默吃掉正常短句。"""
    assert not looks_like_hallucination("the", active_ratio=None, duration_s=2.0)
    assert looks_like_hallucination("the", active_ratio=None, duration_s=0.5)


def test_normalize_strips_punctuation_and_case():
    assert normalize_for_match("The.") == "the"
    assert normalize_for_match("  Yeah! ") == "yeah"
    assert normalize_for_match("嗯，") == "嗯"
