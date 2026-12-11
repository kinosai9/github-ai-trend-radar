from datetime import datetime, timezone
from types import SimpleNamespace

from github_ai_trend_radar.renderers import weekly_community as community
from github_ai_trend_radar.renderers.html_ink import render_html
from github_ai_trend_radar.renderers.markdown import render_markdown
from github_ai_trend_radar.renderers.pushplus_summary import render_pushplus_summary
from github_ai_trend_radar.renderers.report_model import build_report_model, load_report_config


def test_weekly_community_links_only_observed_evidence(monkeypatch):
    html = """
    <article class="Box-row"><h2><a href="/owner/tool">tool</a></h2>
    <p>AI tool</p><span>1,032 stars this week</span></article>
    """
    monkeypatch.setattr(community, "_get", lambda *args, **kwargs: SimpleNamespace(
        text=html,
        json=lambda: [
            {"number": 7, "title": "Offline mode", "updated_at": "2026-12-11T01:00:00Z", "comments": 4},
            {"number": 8, "title": "Pull request", "pull_request": {}, "updated_at": "2026-12-11T01:00:00Z"},
        ],
    ))
    monkeypatch.delenv("GH_PAT", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    responses = iter([
        '{"items":[{"repo":"owner/tool","intro":"项目介绍","assessment":"先核实离线支持"}]}',
        '{"projects":{"owner/tool":[{"id":"issues/8","summary":"不应展示"},{"id":"issues/7","summary":"用户需要离线模式"}]}}',
    ])
    client = SimpleNamespace(complete_json=lambda _: SimpleNamespace(ok=True, content=next(responses)))
    project = {"repo_full_name": "owner/tool", "html_url": "https://github.com/owner/tool"}
    report = build_report_model({"period": "weekly", "candidates": []}, load_report_config("missing-config-dir"))
    report["sections"]["deep_research"] = [project]
    community.enrich_weekly_community(report, client, now=datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert project["weekly_trending"]["weekly_stars"] == 1032
    assert report["weekly_community"]["trending"][0]["in_main_report"]
    assert [item["url"] for item in project["community_feedback"]["items"]] == ["https://github.com/owner/tool/issues/7"]
    assert project["community_feedback"]["sources"]["discussions"] == "不可用"
    summary = render_pushplus_summary(report, full_report_url="https://example.com", full_report_is_url=True)
    assert "GitHub 周榜 · AI 新发现" in summary
    assert "收录 1 条社区反馈" in summary
    for output in (render_html(report), render_markdown(report)):
        assert "GitHub 周榜 · AI 新发现" in output
        assert "https://github.com/owner/tool/issues/7" in output
