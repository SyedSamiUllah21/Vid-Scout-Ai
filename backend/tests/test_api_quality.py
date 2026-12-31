"""Offline tests for the API-only parts: model failover, title facts, tags, keyword backup.
Run: cd backend && python -m pytest tests/test_api_quality.py -q"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import app  # noqa: E402
import idea_diversity as d  # noqa: E402
import keyword_data as kd  # noqa: E402


class _Resp:
    def __init__(self, status, content="", text=""):
        self.status_code, self._content, self.text = status, content, text

    def json(self):
        return {"choices": [{"message": {"content": self._content}, "finish_reason": "stop"}]}


@pytest.fixture
def llm(monkeypatch):
    """Two Groq models and one OpenRouter model with scripted answers."""
    calls, answers = [], {}
    monkeypatch.setattr(app, "GROQ_MODELS", ["big", "small"])
    monkeypatch.setattr(app, "OPENROUTER_MODELS", ["backup"])
    monkeypatch.setattr(app, "get_groq_api_keys", lambda: ["g1"])
    monkeypatch.setattr(app, "get_openrouter_api_keys", lambda: ["o1"])
    monkeypatch.setattr(app, "_retired_models", set())

    def post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        return answers[json["model"]]
    monkeypatch.setattr(app._session, "post", post)
    return calls, answers


def test_failover_skips_retired_models_next_time(llm):
    calls, answers = llm
    answers.update(big=_Resp(404, text="does not exist"), small=_Resp(429, text="rate limit"), backup=_Resp(200, "hi"))
    assert app.call_groq_api_with_retries("s", "h") == "hi"
    assert [c["model"] for c in calls] == ["big", "small", "backup"]
    calls.clear()
    app.call_groq_api_with_retries("s", "h")
    assert [c["model"] for c in calls] == ["small", "backup"]     # 404 is remembered, 429 is not


def test_empty_answer_and_token_cap(llm):
    calls, answers = llm
    answers.update(big=_Resp(200, ""), small=_Resp(200, "ok"))
    assert app.call_groq_api_with_retries("s", "h", max_tokens=9000, require_json=True) == "ok"
    assert calls[0]["max_tokens"] == app.GROQ_MAX_TOKENS
    assert calls[0]["response_format"] == {"type": "json_object"}


def test_all_providers_failing_is_an_error(llm):
    _, answers = llm
    answers.update(big=_Resp(500), small=_Resp(500), backup=_Resp(500))
    with pytest.raises(ValueError):
        app.call_groq_api_with_retries("s", "h")


def test_invented_numbers():
    facts = "We Tested the 115&quot; TV Built for Millionaires. 7.8M views in 14 days"
    assert not d.invented_numbers('Living With a 115-Inch TV', facts)
    assert not d.invented_numbers("5 Reasons Motorola Is Back in 2026", facts)
    assert d.invented_numbers("The $400 Phone That Beats the iPhone", facts)
    assert d.invented_numbers("I Tested 47 TVs", facts)


def test_clean_tags_respects_youtube_limit():
    tags = d.clean_tags(["#Stoicism", "stoicism", "a"] + [f"marcus aurelius quote number {i}" for i in range(40)])
    assert tags[0] == "Stoicism" and tags.count("stoicism") == 0
    assert sum(len(t) + (2 if " " in t else 0) for t in tags) + len(tags) - 1 <= 500


def test_keyword_page_uses_the_api_when_scraping_is_blocked(monkeypatch):
    def blocked(*a, **k):
        raise ValueError("no ytInitialData")
    monkeypatch.setattr(kd, "youtube_search", blocked)
    monkeypatch.setattr(kd, "youtube_autocomplete", lambda q: [])
    monkeypatch.setattr(kd, "google_trends_change", lambda k: None)
    videos = [{"title": "t", "channel": "c", "views": 50_000, "age_days": 10, "video_id": "x"}] * 5
    out = kd.explore_keyword("stoicism", fallback_search=lambda q: {"estimated_results": None, "videos": videos})
    assert out["stats"]["median_views"] == 50_000
    assert out["data_sources"][0].startswith("YouTube Data API")
    with pytest.raises(ValueError):
        kd.explore_keyword("stoicism")


def test_duckduckgo_is_paused_after_repeated_failures(monkeypatch):
    calls = []

    def refuse(*a, **k):
        calls.append(1)
        raise app.requests.exceptions.ConnectionError("refused")
    monkeypatch.setattr(app.requests, "get", refuse)
    monkeypatch.setattr(app, "_ddg", {"failures": 0, "paused_until": 0.0})
    for _ in range(10):
        assert app.research_duckduckgo("stoicism") == []
    assert len(calls) == app._DDG_MAX_FAILURES


def test_best_title_first_unless_vague_or_invented():
    ctx = {"profile": {"background": set(), "examples": ["My Last iPhone?"]}, "recent": []}
    seed = {"_seed_title": "Is Motorola... Back?", "snippet": "9.1M views in 12 days"}
    pick = lambda *t: app._ra_pick_title({"titles": list(t), "core_angle": ""}, ctx, seed, [])
    assert pick("Motorola Deserves Your Attention Again", "Why Motorola Phones Got Good")[0] == "Motorola Deserves Your Attention Again"
    assert pick("Something Is Happening at Motorola", "Why Motorola Phones Got Good")[0] == "Why Motorola Phones Got Good"
    title, why = pick("Motorola Beat Apple With a $400 Phone", "Samsung Is Finally in Real Trouble")
    assert title is None and "number" in why and "drifted" in why
