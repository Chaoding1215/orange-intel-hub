"""Publication-grade Markdown renderer for Source Drill-Down reports."""

from __future__ import annotations

from typing import Any

import yaml


def render_drilldown_markdown(report: dict[str, Any]) -> str:
    """Render publication-grade Markdown report with YAML frontmatter and 100% real citations."""
    fm = {
        "drilldown_id": report["drilldown_id"],
        "generated_at": report["generated_at"],
        "event_id": report["event_id"],
        "source_id": report.get("source_id"),
        "source_name": report["source_name"],
        "primary_bu": report["primary_bu"],
        "topic_focus": report["topic_focus"],
        "lookback_days": report["lookback_days"],
        "overall_verdict": report["overall_verdict"],
        "degraded_fallback": bool(report.get("degraded_fallback", False)),
        "entities": [r["entity_name"] for r in report.get("entity_reports") or []],
    }
    fm_yaml = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip()

    lines: list[str] = [
        "---",
        fm_yaml,
        "---",
        "",
        f"# 活跃信源定向钻取报告：{report['event_title']}",
        "",
        f"- **目标信源**：{report['source_name']}（{report['published_date']}）",
        f"- **原始链接**：{report.get('original_url') or '本地私有留档'}",
        f"- **聚焦话题**：{report['topic_focus']}",
        f"- **追溯窗口**：过去 {report['lookback_days']} 天",
        f"- **综合演进判定**：**{report['overall_verdict_label']}** (`{report['overall_verdict']}`)",
        "",
        "## 一、指定信源核心共识与关键实体识别",
        "",
        f"> {report['source_core_consensus']}",
        "",
        "| 实体名称 | 类型 | 角色/定位 | 当前立场倾向 | 核心观点提炼 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for ent in report.get("extracted_entities") or []:
        etype = "自然人" if ent.get("entity_type") == "PERSON" else "实体单位"
        stance_clean = str(ent.get("core_stance") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| **{ent['entity_name']}** | {etype} | {ent.get('role_or_title', '-')} "
            f"| `{ent.get('stance_polarity', 'NEUTRAL')}` | {stance_clean} |"
        )

    lines.extend(["", "## 二、过去一年同实体同话题时间线演进与深度归因", ""])

    for idx, rep in enumerate(report.get("entity_reports") or [], start=1):
        lines.extend(
            [
                f"### 2.{idx} {rep['entity_name']}（{rep.get('role_or_title') or rep['entity_type']}）",
                "",
                f"- **演进判定**：**{rep['evolution_verdict']}**（置信度 {int(rep.get('verdict_confidence', 0) * 100)}%）",
                f"- **判定依据**：{rep['verdict_rationale']}",
                f"- **时间线综述**：{rep['timeline_overview']}",
                "",
                "#### 时间线节点",
                "",
            ]
        )
        for node in rep.get("timeline") or []:
            link_part = (
                f"[{node['source_name']}]({node['original_url']})"
                if str(node.get("original_url") or "").startswith("http")
                else node["source_name"]
            )
            anchor_mark = " ★当前信源" if node.get("is_current_source") else ""
            lines.append(
                f"- **{node['date']}** `[{node['stance_tag']}]`{anchor_mark} — **{node['headline']}**："
                f"{node['stance_summary']}（来源：{link_part}）"
            )

        cons = rep.get("consistency_analysis") or {}
        if cons.get("milestones") or cons.get("key_viewpoint_phrases"):
            lines.extend(["", "#### 一致性演进：关键里程碑与观点短语", ""])
            if cons.get("core_thread"):
                lines.append(f"- **核心主线**：{cons['core_thread']}")
            if cons.get("key_viewpoint_phrases"):
                phrases_md = " / ".join(f"`{p}`" for p in cons["key_viewpoint_phrases"])
                lines.append(f"- **核心观点短语**：{phrases_md}")
            for ms in cons.get("milestones") or []:
                lines.append(
                    f"- **{ms.get('date') or '阶段'} · {ms['milestone_title']}** — "
                    f"短语：「{ms['viewpoint_phrase']}」；递进意义：{ms['evolution_significance']}"
                )

        conf = rep.get("conflict_analysis") or {}
        if conf.get("has_material_conflict") or conf.get("conflict_points") or conf.get("change_drivers"):
            lines.extend(["", "#### 矛盾冲突与观点变化归因论据", ""])
            if conf.get("conflict_summary"):
                lines.append(f"- **冲突概述**：{conf['conflict_summary']}")
            if conf.get("prior_position") or conf.get("current_position"):
                lines.append(
                    f"- **立场对比**：早期「{conf.get('prior_position', '—')}」 → 当前「{conf.get('current_position', '—')}」"
                )
            for cp in conf.get("conflict_points") or []:
                lines.append(
                    f"- **冲突点 [{cp['dimension']} · {cp['shift_type']}]**："
                    f"早期（{cp.get('earlier_date') or '前期'}）“{cp['earlier_statement']}” vs "
                    f"近期（{cp.get('later_date') or '当前'}）“{cp['later_statement']}”"
                )
            for dr in conf.get("change_drivers") or []:
                lines.append(f"- **变化原因 [{dr['driver_category']}]**：{dr['reason']}")
                for arg in dr.get("supporting_arguments") or []:
                    lines.append(f"  - 论据：{arg}")
        lines.append("")

    lines.extend(
        [
            "## 三、100% 真实溯源引用清单",
            "",
            "| 证据编号 | 关联实体 | 来源类型 | 日期 | 来源名称 | 标题与原始链接 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    seen_cite_rows: set[str] = set()
    for rep in report.get("entity_reports") or []:
        for ev in rep.get("evidence_registry") or []:
            row_key = f"{rep['entity_name']}::{ev['evidence_id']}"
            if row_key in seen_cite_rows:
                continue
            seen_cite_rows.add(row_key)
            title_clean = str(ev.get("title") or "").replace("|", "\\|")
            url = str(ev.get("original_url") or "")
            title_cell = f"[{title_clean}]({url})" if url.startswith("http") else title_clean
            lines.append(
                f"| `{ev['evidence_id']}` | {rep['entity_name']} | `{ev['source_origin']}` "
                f"| {ev.get('published_date') or '-'} | {ev['source_name']} | {title_cell} |"
            )

    return "\n".join(lines).strip() + "\n"
