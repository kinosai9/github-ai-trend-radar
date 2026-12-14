"""Optional lightweight LLM enrichment for rendered report cards."""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from github_ai_trend_radar.llm.client import LLMClient
from github_ai_trend_radar.llm.json_utils import parse_json_or_error
from github_ai_trend_radar.renderers.i18n import topic_label

REPORT_ENRICH_PROMPT = """你是企业 AI 工程技术情报编辑。请只基于输入项目字段，补齐中文日报卡片内容。
只输出 JSON，不要输出 Markdown。
字段要求：
{
  "summary_for_report": "中文，80字以内",
  "why_it_matters": "中文，120字以内",
  "enterprise_fit": "中文，120字以内",
  "risks": ["中文风险，最多3条"]
}
要求：
1. 必须使用中文输出，即使输入描述、README 或已有分析是英文，也要改写为中文技术情报表述。
2. 不要直接复制英文原文，不要保留英文宣传句。
3. 不要夸大，不要仅根据 star 数判断价值。
4. 如果信息不足，请用中文说明“信息不足，建议复核 README / issues / 源码”。"""

OVERVIEW_ENRICH_PROMPT = """你是企业 AI 工程技术情报日报主编。请基于输入的主区项目，生成中文编辑判断。
要求：
1. editorial_judgement 最多 3 条，每条 60-120 字。
2. 不要泛泛而谈，不要写成统计复述，不要出现 ai_agent(118) 这类计数格式。
3. 结合 Coding Agent / MCP / RAG / LLM Infra / 企业落地方向给出判断。
4. 对低成熟项目给出保守提醒。
5. 只输出 JSON：{"editorial_judgement":["...","...","..."],"main_trend":"","risk_note":"","suggested_focus":""}"""


def enrich_report_model(report: dict[str, Any], client: LLMClient, *, max_items: int = 10) -> dict[str, Any]:
    enriched = deepcopy(report)
    targets = _select_targets(enriched, max_items=max_items)
    meta = {
        "requested": True,
        "enabled": client.available,
        "ok_count": 0,
        "fallback_count": 0,
        "failed_count": 0,
        "candidate_count": len(targets),
        "model": client.model if client.available else "",
        "attempts": [],
    }

    if not client.available:
        for item in targets:
            _apply_rule_fallback(item)
            item["report_enrichment_status"] = "fallback"
            meta["fallback_count"] += 1
            meta["attempts"].append(_attempt_record(item, "fallback", client, error_type="missing_api_key"))
        _mark_unselected(enriched, targets)
        enriched["report_enrichment"] = meta
        enriched["summary"]["main_llm_coverage"] = _coverage(enriched)
        return enriched

    for item in targets:
        if _has_chinese_llm_report_fields(item):
            item["report_enrichment_status"] = "skipped"
            meta["attempts"].append(_attempt_record(item, "skipped", client))
            continue
        result = client.complete_json(
            [
                {"role": "system", "content": REPORT_ENRICH_PROMPT},
                {"role": "user", "content": _project_payload(item)},
            ]
        )
        if not result.ok:
            _apply_rule_fallback(item)
            item["report_enrichment_status"] = "failed"
            meta["failed_count"] += 1
            meta["fallback_count"] += 1
            meta["attempts"].append(_attempt_record(item, "failed", client, result=result))
            continue
        payload, error = parse_json_or_error(result.content)
        if error or not isinstance(payload, dict):
            _apply_rule_fallback(item)
            item["report_enrichment_status"] = "failed"
            meta["failed_count"] += 1
            meta["fallback_count"] += 1
            meta["attempts"].append(_attempt_record(item, "parse_failed", client, result=result, parse_error=error))
            continue
        _apply_llm_payload(item, payload)
        item["report_enrichment_status"] = "ok"
        meta["ok_count"] += 1
        meta["attempts"].append(_attempt_record(item, "ok", client, result=result))

    _mark_unselected(enriched, targets)
    enriched["report_enrichment"] = meta
    enriched["summary"]["main_llm_coverage"] = _coverage(enriched)
    return enriched


def ensure_report_enrichment_status(report: dict[str, Any]) -> dict[str, Any]:
    """Backfill report_enrichment_status for older report-enriched caches."""

    for section in ("breakout", "deep_research", "long_term", "noise"):
        for item in report.get("sections", {}).get(section, []):
            if item.get("report_enrichment_status"):
                continue
            if item.get("analysis_source") == "LLM 报告补齐":
                item["report_enrichment_status"] = "ok"
            elif item.get("analysis_source") == "规则评分":
                item["report_enrichment_status"] = "fallback"
            else:
                item["report_enrichment_status"] = "skipped"
    return report


def normalize_report_language(report: dict[str, Any]) -> dict[str, Any]:
    """Normalize old report-model caches so visible card copy stays Chinese."""

    normalized = deepcopy(report)
    for section in ("breakout", "deep_research", "long_term", "noise"):
        for item in normalized.get("sections", {}).get(section, []):
            if item.get("matched_focus_topics") and not item.get("matched_focus_topic_labels"):
                item["matched_focus_topic_labels"] = [
                    topic_label(str(topic)) for topic in item.get("matched_focus_topics", [])
                ]
            _apply_rule_fallback(item)
    if isinstance(normalized.get("summary"), dict):
        normalized["summary"]["main_llm_coverage"] = _coverage(normalized)
    for item in normalized.get("top_radar", []) or []:
        if isinstance(item, dict) and item.get("matched_focus_topics") and not item.get("matched_focus_topic_labels"):
            item["matched_focus_topic_labels"] = [
                topic_label(str(topic)) for topic in item.get("matched_focus_topics", [])
            ]
    return normalized


def enrich_report_overview(report: dict[str, Any], client: LLMClient) -> dict[str, Any]:
    enriched = deepcopy(report)
    rule_observations = list(enriched.get("summary", {}).get("top_observations") or [])
    enriched.setdefault("summary", {})["statistical_observations"] = rule_observations
    meta = {
        "requested": True,
        "enabled": client.available,
        "ok": False,
        "fallback": False,
        "failed": False,
        "model": client.model if client.available else "",
        "diagnostic": {},
    }

    if not client.available:
        enriched["summary"]["top_observations"] = _fallback_editorial_judgements(enriched)
        meta["fallback"] = True
        meta["diagnostic"] = _client_diagnostic(client, error_type="missing_api_key")
        enriched["overview_enrichment"] = meta
        return enriched

    result = client.complete_json(
        [
            {"role": "system", "content": OVERVIEW_ENRICH_PROMPT},
            {"role": "user", "content": _overview_payload(enriched)},
        ]
    )
    if not result.ok:
        enriched["summary"]["top_observations"] = _fallback_editorial_judgements(enriched)
        meta["failed"] = True
        meta["fallback"] = True
        meta["diagnostic"] = _client_diagnostic(client, result=result)
        enriched["overview_enrichment"] = meta
        return enriched

    payload, error = parse_json_or_error(result.content)
    judgements = None
    if isinstance(payload, dict):
        judgements = payload.get("editorial_judgement") or payload.get("editorial_judgements")
    if error or not isinstance(judgements, list):
        enriched["summary"]["top_observations"] = _fallback_editorial_judgements(enriched)
        meta["failed"] = True
        meta["fallback"] = True
        meta["diagnostic"] = _client_diagnostic(client, result=result, parse_error=error)
        enriched["overview_enrichment"] = meta
        return enriched

    clean = [str(item).strip() for item in judgements if str(item).strip()][:3]
    enriched["summary"]["top_observations"] = clean or _fallback_editorial_judgements(enriched)
    meta["ok"] = bool(clean)
    meta["fallback"] = not bool(clean)
    meta["diagnostic"] = _client_diagnostic(client, result=result)
    enriched["overview_enrichment"] = meta
    return enriched


def _attempt_record(
    item: dict[str, Any],
    status: str,
    client: LLMClient,
    *,
    result: Any = None,
    error_type: str | None = None,
    parse_error: str | None = None,
) -> dict[str, Any]:
    return {
        "repo_full_name": str(item.get("repo_full_name") or ""),
        "status": status,
        **_client_diagnostic(client, result=result, error_type=error_type, parse_error=parse_error),
    }


def _client_diagnostic(
    client: LLMClient,
    *,
    result: Any = None,
    error_type: str | None = None,
    parse_error: str | None = None,
) -> dict[str, Any]:
    """Return only routing and bounded error facts safe for debug artifacts."""

    stored = getattr(client, "last_call_diagnostics", {})
    diagnostic = dict(stored) if isinstance(stored, dict) else {}
    if result is not None:
        diagnostic.update(
            {
                "provider": getattr(result, "provider", diagnostic.get("provider", "")),
                "model": getattr(result, "model", diagnostic.get("model", "")),
                "ok": bool(getattr(result, "ok", False)),
                "error_type": getattr(result, "error_type", None),
                "error_message": _safe_error_message(getattr(result, "error_message", None)),
                "finish_reason": getattr(result, "finish_reason", None),
            }
        )
    if error_type:
        diagnostic["error_type"] = error_type
    if parse_error:
        diagnostic["error_type"] = "parse_failed"
        diagnostic["error_message"] = _safe_error_message(parse_error)
    diagnostic.setdefault("initial_provider", getattr(getattr(client, "config", None), "provider", ""))
    diagnostic.setdefault("initial_model", getattr(client, "model", ""))
    diagnostic.setdefault("provider", getattr(getattr(client, "config", None), "provider", ""))
    diagnostic.setdefault("model", getattr(client, "model", ""))
    diagnostic.setdefault("fallback_attempted", False)
    diagnostic["error_message"] = _safe_error_message(diagnostic.get("error_message"))
    if diagnostic.get("initial_error_message"):
        diagnostic["initial_error_message"] = _safe_error_message(diagnostic["initial_error_message"])
    return diagnostic


def _safe_error_message(value: Any) -> str:
    text = str(value or "").replace("\n", " ").replace("\r", " ").strip()
    text = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1***", text)
    text = re.sub(r"(?i)\b(sk[-_]|ghp_|gho_|github_pat_)[A-Za-z0-9_-]+", "***", text)
    return text[:300]


def _overview_payload(report: dict[str, Any]) -> str:
    lines = []
    for section_name in ("breakout", "deep_research", "long_term"):
        for item in report.get("sections", {}).get(section_name, []):
            lines.append(
                f"- [{section_name}] {item.get('repo_full_name')}: "
                f"{item.get('summary', '')} / {item.get('reason_to_watch', '')} / "
                f"主题={','.join(str(topic) for topic in item.get('matched_focus_topics', []))} / "
                f"质量={item.get('quality_gate', {})}"
            )
    noise = report.get("noise_summary", {})
    return "\n".join(lines[:10]) + f"\n噪声摘要：{noise}"


def _fallback_editorial_judgements(report: dict[str, Any]) -> list[str]:
    breakout = report.get("sections", {}).get("breakout", [])
    deep = report.get("sections", {}).get("deep_research", [])
    long_term = report.get("sections", {}).get("long_term", [])
    judgements = []
    if breakout:
        names = "、".join(item.get("repo_full_name", "") for item in breakout[:2])
        judgements.append(f"本期突破信号集中在可执行工具和 Agent 工作流基础设施，{names} 代表了工具协议化和开发入口重构的方向。")
    if deep:
        names = "、".join(item.get("repo_full_name", "") for item in deep[:2])
        judgements.append(f"值得深研的项目更偏工程降本和上下文管理，{names} 适合优先复核 README、架构和真实落地成本。")
    if long_term:
        judgements.append("长期观察区以成熟基础设施为主，它们未必是本期爆发点，但对企业知识库、Agent 记忆和自动化工作流仍有参考价值。")
    return judgements[:3]


def _select_targets(report: dict[str, Any], *, max_items: int) -> list[dict[str, Any]]:
    items = []
    for section in ("breakout", "deep_research", "long_term"):
        for item in report.get("sections", {}).get(section, []):
            if len(items) >= max_items:
                return items
            if _needs_report_enrichment(item):
                items.append(item)
    return items


def _needs_report_enrichment(item: dict[str, Any]) -> bool:
    """Return True when a displayed card needs last-mile Chinese report copy."""

    if _has_chinese_llm_report_fields(item):
        return False
    return True


def _has_chinese_llm_report_fields(item: dict[str, Any]) -> bool:
    if item.get("analysis_source") not in {"LLM 校准", "LLM 报告补齐"}:
        return False
    return _has_chinese_report_fields(item)


def _has_chinese_report_fields(item: dict[str, Any]) -> bool:
    fields = [
        str(item.get("summary") or ""),
        str(item.get("reason_to_watch") or ""),
        str(item.get("engineering_takeaway") or ""),
    ]
    if not all(field.strip() for field in fields):
        return False
    risks = item.get("risks")
    risk_text = " ".join(str(risk) for risk in risks) if isinstance(risks, list) else str(risks or "")
    return all(_is_chinese_enough(field) for field in fields) and (
        not risk_text.strip() or _is_chinese_enough(risk_text)
    )


def _is_chinese_enough(text: str, *, min_cjk_chars: int = 6, min_cjk_ratio: float = 0.18) -> bool:
    content = str(text or "").strip()
    if not content:
        return False
    cjk = sum(1 for char in content if "\u4e00" <= char <= "\u9fff")
    letters = sum(1 for char in content if char.isalpha() or ("\u4e00" <= char <= "\u9fff"))
    if cjk >= min_cjk_chars and (letters == 0 or cjk / letters >= min_cjk_ratio):
        return True
    return False


def _project_payload(item: dict[str, Any]) -> str:
    return (
        f"项目：{item.get('repo_full_name', '')}\n"
        f"描述：{item.get('description') or item.get('summary', '')}\n"
        f"主题：{', '.join(str(topic) for topic in item.get('matched_focus_topics', []))}\n"
        f"来源：{', '.join(str(source) for source in item.get('source_hits', []))}\n"
        f"分数：trend={item.get('trend_score')} value={item.get('value_score')} radar={item.get('radar_score')}\n"
    )


def _apply_llm_payload(item: dict[str, Any], payload: dict[str, Any]) -> None:
    summary = str(payload.get("summary_for_report") or "").strip()
    why = str(payload.get("why_it_matters") or "").strip()
    fit = str(payload.get("enterprise_fit") or "").strip()
    risks = payload.get("risks") if isinstance(payload.get("risks"), list) else []
    if summary:
        item["summary"] = summary[:120]
    if why:
        item["reason_to_watch"] = why[:180]
    if fit:
        item["engineering_takeaway"] = fit[:180]
    clean_risks = [str(risk).strip() for risk in risks if str(risk).strip()][:3]
    if clean_risks:
        item["risks"] = clean_risks
    item["analysis_source"] = "LLM 报告补齐"


def _apply_rule_fallback(item: dict[str, Any]) -> None:
    if not _is_chinese_enough(str(item.get("summary") or "")):
        topics = "、".join(topic_label(str(topic)) for topic in item.get("matched_focus_topics", [])[:3])
        if topics:
            item["summary"] = f"该项目围绕 {topics} 方向出现趋势信号，建议结合 README 复核成熟度。"
        else:
            item["summary"] = "该项目来自趋势榜单或主题搜索召回，但主题归因不足；建议先低优先级观察，并复核 README 与近期更新记录。"
    if not _is_chinese_enough(str(item.get("reason_to_watch") or "")):
        source_hits = item.get("source_hits", [])
        if len(source_hits) > 1:
            item["reason_to_watch"] = "入选原因：多源命中，且主题相关度达到报告展示阈值。"
        elif "ossinsight" in source_hits:
            item["reason_to_watch"] = "入选原因：来自 OSSInsight 趋势榜单，但主题证据仍需人工复核。"
        else:
            item["reason_to_watch"] = "入选原因：来自主题搜索召回，但主题证据不足，建议先复核项目定位。"
    if not _is_chinese_enough(str(item.get("engineering_takeaway") or "")):
        item["engineering_takeaway"] = "工程启发：可评估其在企业私有化、知识库、Agent 工作流或研发效率场景中的复用价值。"
    risks = item.get("risks")
    if isinstance(risks, list):
        item["risks"] = [str(risk).strip() for risk in risks if _is_chinese_enough(str(risk))][:3]
    elif risks:
        item["risks"] = []
    item["analysis_source"] = item.get("analysis_source") or "规则评分"


def _mark_unselected(report: dict[str, Any], targets: list[dict[str, Any]]) -> None:
    target_ids = {id(item) for item in targets}
    for section in ("breakout", "deep_research", "long_term", "noise"):
        for item in report.get("sections", {}).get(section, []):
            if id(item) not in target_ids and not item.get("report_enrichment_status"):
                item["report_enrichment_status"] = "skipped"


def _coverage(report: dict[str, Any]) -> dict[str, int]:
    items = [
        item
        for section in ("breakout", "deep_research", "long_term")
        for item in report.get("sections", {}).get(section, [])
    ]
    analyzed = sum(1 for item in items if _has_chinese_llm_analysis(item))
    return {"analyzed": analyzed, "total": len(items)}


def _has_chinese_llm_analysis(item: dict[str, Any]) -> bool:
    if item.get("analysis_source") not in {"LLM 校准", "LLM 报告补齐"}:
        return False
    fields = [
        str(item.get("summary") or ""),
        str(item.get("reason_to_watch") or ""),
        str(item.get("engineering_takeaway") or ""),
    ]
    return all(_is_chinese_enough(field) for field in fields)
