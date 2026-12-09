import pytest

from kmua.config import app_config, wake_names
from kmua.plugins.agent import myfilter, provider


def test_wake_names_splits_trims_and_folds_case(monkeypatch):
    monkeypatch.setattr(app_config, "nickname", " Súc Vật 29 , Sv29 ,, ")
    assert wake_names() == ["súc vật 29", "sv29"]


def test_wake_names_single_value(monkeypatch):
    monkeypatch.setattr(app_config, "nickname", "waku")
    assert wake_names() == ["waku"]


def test_wake_names_empty(monkeypatch):
    monkeypatch.setattr(app_config, "nickname", "")
    assert wake_names() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["sv29", "SV29", "Sv29 ơi", "gọi Sv29 cái", "súc vật 29"])
async def test_mention_filter_is_case_insensitive(monkeypatch, text):
    monkeypatch.setattr(app_config, "nickname", "súc vật 29,sv29")
    client = type("C", (), {"me": type("M", (), {"username": "sucvathaichinbot"})()})()
    message = type("M", (), {"text": text, "caption": None})()
    assert await myfilter.mention_me_filter_func(None, client, message) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["waku ơi", "hello", "abc"])
async def test_mention_filter_ignores_other_text(monkeypatch, text):
    monkeypatch.setattr(app_config, "nickname", "súc vật 29,sv29")
    client = type("C", (), {"me": type("M", (), {"username": "sucvathaichinbot"})()})()
    message = type("M", (), {"text": text, "caption": None})()
    assert await myfilter.mention_me_filter_func(None, client, message) is False


def test_username_mention_is_case_insensitive(monkeypatch):
    monkeypatch.setattr(app_config, "nickname", "")
    client = type("C", (), {"me": type("M", (), {"username": "SucVatThaichinbot"})()})()
    message = type("M", (), {"text": "SucVatThaichinbot ơi", "caption": None})()
    import asyncio
    assert asyncio.run(myfilter.mention_me_filter_func(None, client, message)) is True


@pytest.mark.parametrize("spec", ["reset", "RESET", "default", "clear", "none", ""])
def test_reset_words_fall_back_to_the_global_model(monkeypatch, spec):
    """Typing /model reset must restore the default, not send "reset" as a model."""
    monkeypatch.setattr(app_config, "agent_model", "cx/codex-auto-review")
    monkeypatch.setattr(provider, "VideoCapableOpenAIChatModel",
                        lambda model_name=None, provider=None, **kw: type(
                            "M", (), {"model_name": model_name})())
    monkeypatch.setattr(provider, "_make_openai_provider", lambda _n: object())
    monkeypatch.setattr(provider, "_get_provider",
                        lambda _n: type("P", (), {"type": "chat_completions",
                                                  "keep_spec_as_model": True})())
    model = provider.make_chat_model(spec)
    assert model.model_name == "cx/codex-auto-review"
