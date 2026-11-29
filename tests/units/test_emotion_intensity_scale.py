"""情绪强度系数（memory.emotion_intensity_scale）单元测试。

覆盖点：
    1. 默认系数为 1.0（默认配置下强度仍落在 [0,1]）。
    2. 强度 = |polarity| × 系数：系数下调按比例缩小。
    3. 系数上调时结果按比例放大，可超过 1（契约不设上限）。
    4. 配置缺失/读取失败时回退 1.0，不抛异常。
"""

from types import SimpleNamespace

import pytest

from backend.core.memory.emotion import EmotionAnalyzer

pytestmark = pytest.mark.unit

_TEXT = "我非常开心，特别感谢你的帮助"


def _polarity(analyzer: EmotionAnalyzer, text: str = _TEXT) -> float:
    """取样本文本的 |polarity|，用于构造期望值（避免硬编码情感分析输出）"""
    return abs(analyzer._analyze_with_rules(text).polarity)


def test_default_scale_is_one():
    """默认配置的系数为 1.0"""
    from config.settings import settings

    assert getattr(settings.config.memory, "emotion_intensity_scale", 1.0) == 1.0


def test_intensity_uses_configured_scale(monkeypatch):
    """系数 0.5 时强度为默认配置的一半（未触及 clamp 上限）"""
    from config.settings import settings

    analyzer = EmotionAnalyzer()
    polarity = _polarity(analyzer)
    assert polarity > 0, "样本文本应带情感极性"

    monkeypatch.setattr(
        settings.config.memory, "emotion_intensity_scale", 0.5, raising=False
    )
    assert analyzer.get_intensity_for_decay(_TEXT) == pytest.approx(polarity * 0.5)


def test_intensity_scales_beyond_one(monkeypatch):
    """系数放大时结果按比例放大，可超过 1（契约 emotion_score 不设上限）"""
    from config.settings import settings

    analyzer = EmotionAnalyzer()
    polarity = _polarity(analyzer)

    monkeypatch.setattr(
        settings.config.memory, "emotion_intensity_scale", 8.0, raising=False
    )
    intensity = analyzer.get_intensity_for_decay(_TEXT)

    assert intensity == pytest.approx(polarity * 8.0)
    assert intensity > 1.0


def test_missing_setting_falls_back_to_one(monkeypatch):
    """配置对象缺该键时回退 1.0，不抛异常"""
    import importlib

    import backend.core.memory.emotion as emotion_module

    settings_module = importlib.import_module("config.settings")
    fake_settings = SimpleNamespace(config=SimpleNamespace(memory=SimpleNamespace()))
    monkeypatch.setattr(settings_module, "settings", fake_settings)

    analyzer = EmotionAnalyzer()
    intensity = analyzer.get_intensity_for_decay(_TEXT)

    assert intensity == pytest.approx(_polarity(analyzer))
    # 确认确实走的是回退路径（emotion 模块未被替换）
    assert emotion_module.get_emotion_for_decay(_TEXT) == pytest.approx(intensity)
