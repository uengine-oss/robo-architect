"""고객 확장의 llm_overrides["default_model"] 은 .env 의 LLM_MODEL 이 비었을 때만 쓰인다(2026-12-10)."""

from api import extensions
from api.platform.llm_model_choice import default_model


def test_env_wins(monkeypatch):
    extensions._reset_for_tests()
    extensions.registry().llm_overrides["default_model"] = "ext-model"
    monkeypatch.setenv("LLM_MODEL", "env-model")
    assert default_model() == "env-model"


def test_extension_when_env_blank(monkeypatch):
    extensions._reset_for_tests()
    extensions.registry().llm_overrides["default_model"] = "ext-model"
    monkeypatch.setenv("LLM_MODEL", "  ")
    assert default_model() == "ext-model"


def test_builtin_when_nothing(monkeypatch):
    extensions._reset_for_tests()
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert default_model() == "gpt-4.1"
