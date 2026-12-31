"""Offline tests for keyword_data parsing and scoring (no network)."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import keyword_data as k


def test_parse_views():
    assert k.parse_views("3,688,621 views") == 3688621
    assert k.parse_views("1.2M views") == 1_200_000
    assert k.parse_views("56K views") == 56_000
    assert k.parse_views("No views") == 0
    assert k.parse_views(None) is None


def test_parse_age_days():
    assert k.parse_age_days("5mo ago") == 5 * 30.4
    assert k.parse_age_days("1y ago") == 365
    assert k.parse_age_days("2 weeks ago") == 14
    assert k.parse_age_days("Streamed 3 days ago") == 3
    assert k.parse_age_days("5 hours ago") < 1
    assert k.parse_age_days("") is None


def test_fmt_count():
    assert k.fmt_count(3688621) == "3.7M"
    assert k.fmt_count(1000) == "1K"
    assert k.fmt_count(950) == "950"


def _page(videos, est=12345):
    data = {"estimatedResults": str(est), "contents": {"x": [{"videoRenderer": {
        "videoId": f"id{i}", "title": {"runs": [{"text": t}]},
        "ownerText": {"runs": [{"text": "Chan"}]},
        **({"viewCountText": {"simpleText": vw}} if vw else {}),
        "publishedTimeText": {"simpleText": age}}} for i, (t, vw, age) in enumerate(videos)]}}
    return "<script>var ytInitialData = " + json.dumps(data) + ";</script>"


def test_parse_search_page_skips_live_streams():
    html = _page([("A", "1,000 views", "2 days ago"), ("Live now", None, None),
                  ("B", "2.5M views", "1y ago")])
    out = k.parse_search_page(html)
    assert out["estimated_results"] == 12345
    assert [v["title"] for v in out["videos"]] == ["A", "B"]
    assert out["videos"][1]["views"] == 2_500_000


def _vids(views, ages):
    return [{"views": v, "age_days": a} for v, a in zip(views, ages)]


def test_score_keyword_big_vs_niche():
    big = k.score_keyword(_vids([5_000_000] * 10, [400] * 10))
    niche = k.score_keyword(_vids([20_000] * 10, [30] * 10))
    assert big["demand"] > niche["demand"]
    assert big["competition"] > niche["competition"]
    assert niche["freshness"] == 100 and big["freshness"] == 0
    assert niche["opportunity"] > big["opportunity"]       # fresh, beatable results
    assert k.score_keyword([]) == {"n": 0}


def test_trend_prefers_google_trends_then_freshness():
    assert k.trend_from({"change_pct": 40}, {})[0] == "Rising"
    assert k.trend_from({"change_pct": -30}, {})[0] == "Declining"
    status, why = k.trend_from(None, {"n": 20, "recent_videos": 10})
    assert status == "Rising" and "10 of the top 20" in why


def test_labels():
    assert k.demand_label(85) == "Very High" and k.demand_label(10) == "Low"
    assert k.competition_label(90) == "High" and k.competition_label(20) == "Low"
