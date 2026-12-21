"""DuckDB hybrid archive retrieval + UMAP/HDBSCAN secondary topic clustering & evolution reporting."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
from pydantic import BaseModel, Field
from sklearn.cluster import KMeans
from sklearn.decomposition import PCA

# Allow running directly as `python backend/retrieval_cluster.py`
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.archive_engine import ArchiveEngine, _cosine_similarities
from backend.config_utils import (
    Settings,
    atomic_write_json,
    atomic_write_text,
    load_dimensions,
    load_settings,
    load_taxonomy,
    read_json,
    read_jsonl,
    today_utc,
    utc_now_iso,
)
from backend.llm_search_client import LLMSearchClient

logger = logging.getLogger(__name__)


class ClusterInsightSchema(BaseModel):
    cluster_name: str
    evolution_insight: str
    next_month_kpis: list[str] = Field(default_factory=list)


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _sql_escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_date_str(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    return text[:10]


def _build_archive_where_clauses(
    *,
    bu_norm: str,
    include_related_bu: bool,
    dim_norm: str,
    chan_norm: str,
    date_from_norm: str,
    date_to_norm: str,
    min_imp_norm: int,
    wl_norm: str,
    kw_norm: str,
    available_cols: set[str] | None = None,
) -> list[str]:
    """Build DuckDB WHERE clauses.

    When ``available_cols`` is None, generates clean readable SQL for UI display.
    When ``available_cols`` is provided (from DESCRIBE), guards every column against
    missing schema fields or DuckDB NULL/JSON[] type inference edge cases.
    """
    clauses: list[str] = []
    has_col = (lambda name: True) if available_cols is None else (lambda name: name in available_cols)
    strict_exec = available_cols is not None

    if bu_norm and bu_norm != "ALL":
        b_lit = _sql_quote(bu_norm)
        if not include_related_bu:
            if has_col("primary_bu"):
                clauses.append(
                    f"upper(trim(coalesce(CAST(primary_bu AS VARCHAR), ''))) = {b_lit}"
                    if strict_exec
                    else f"primary_bu = {b_lit}"
                )
            else:
                clauses.append("FALSE")
        else:
            bu_parts: list[str] = []
            if has_col("primary_bu"):
                bu_parts.append(
                    f"upper(trim(coalesce(CAST(primary_bu AS VARCHAR), ''))) = {b_lit}"
                    if strict_exec
                    else f"primary_bu = {b_lit}"
                )
            if has_col("related_bus"):
                bu_parts.append(
                    f"EXISTS (SELECT 1 FROM unnest(coalesce(TRY_CAST(related_bus AS VARCHAR[]), [])) AS _b(val) "
                    f"WHERE upper(trim(CAST(_b.val AS VARCHAR))) = {b_lit})"
                    if strict_exec
                    else f"list_contains(related_bus, {b_lit})"
                )
            clauses.append(f"({' OR '.join(bu_parts)})" if bu_parts else "FALSE")

    if dim_norm and dim_norm != "ALL":
        d_lit = _sql_quote(dim_norm)
        if has_col("dimensions"):
            clauses.append(
                f"EXISTS (SELECT 1 FROM unnest(coalesce(TRY_CAST(dimensions AS VARCHAR[]), [])) AS _d(val) "
                f"WHERE upper(trim(CAST(_d.val AS VARCHAR))) = {d_lit})"
                if strict_exec
                else f"list_contains(dimensions, {d_lit})"
            )
        else:
            clauses.append("FALSE")

    if chan_norm and chan_norm != "ALL":
        c_lit = _sql_quote(chan_norm)
        if has_col("source_channel"):
            clauses.append(
                f"upper(trim(coalesce(CAST(source_channel AS VARCHAR), ''))) = {c_lit}"
                if strict_exec
                else f"source_channel = {c_lit}"
            )
        else:
            clauses.append("FALSE")

    if date_from_norm:
        if has_col("published_date"):
            clauses.append(
                f"substr(coalesce(CAST(published_date AS VARCHAR), ''), 1, 10) >= {_sql_quote(date_from_norm)}"
                if strict_exec
                else f"published_date >= {_sql_quote(date_from_norm)}"
            )
        else:
            clauses.append("FALSE")

    if date_to_norm:
        if has_col("published_date"):
            clauses.append(
                f"substr(coalesce(CAST(published_date AS VARCHAR), ''), 1, 10) <= {_sql_quote(date_to_norm)}"
                if strict_exec
                else f"published_date <= {_sql_quote(date_to_norm)}"
            )
        else:
            clauses.append("FALSE")

    if min_imp_norm > 1:
        if has_col("importance"):
            clauses.append(
                f"coalesce(TRY_CAST(importance AS INTEGER), 0) >= {min_imp_norm}"
                if strict_exec
                else f"importance >= {min_imp_norm}"
            )
        else:
            clauses.append("FALSE")

    if wl_norm:
        w_lit = _sql_quote(wl_norm)
        wl_parts: list[str] = []
        if has_col("watchlist_id"):
            wl_parts.append(
                f"trim(coalesce(CAST(watchlist_id AS VARCHAR), '')) = {w_lit}"
                if strict_exec
                else f"watchlist_id = {w_lit}"
            )
        if has_col("watchlist_ids"):
            wl_parts.append(
                f"EXISTS (SELECT 1 FROM unnest(coalesce(TRY_CAST(watchlist_ids AS VARCHAR[]), [])) AS _w(val) "
                f"WHERE trim(CAST(_w.val AS VARCHAR)) = {w_lit})"
                if strict_exec
                else f"list_contains(watchlist_ids, {w_lit})"
            )
        clauses.append(f"({' OR '.join(wl_parts)})" if wl_parts else "FALSE")

    if kw_norm:
        kw_escaped = _sql_escape_like(kw_norm.lower())
        kw_like = _sql_quote(f"%{kw_escaped}%")
        kw_fields = [
            "title",
            "title_original",
            "summary",
            "strategic_significance",
            "future_impact",
            "evidence_quote",
            "evidence_quote_zh",
            "source_name",
        ]
        kw_parts: list[str] = []
        for fld in kw_fields:
            if has_col(fld):
                col_expr = f"lower(coalesce(CAST({fld} AS VARCHAR), ''))" if strict_exec else f"lower(coalesce({fld}, ''))"
                kw_parts.append(f"{col_expr} LIKE {kw_like} ESCAPE '\\'")
        if has_col("summary_points"):
            sp_expr = (
                "lower(coalesce(array_to_string(TRY_CAST(summary_points AS VARCHAR[]), ' '), ''))"
                if strict_exec
                else "lower(coalesce(array_to_string(summary_points, ' '), ''))"
            )
            kw_parts.append(f"{sp_expr} LIKE {kw_like} ESCAPE '\\'")
        clauses.append(f"({' OR '.join(kw_parts)})" if kw_parts else "FALSE")

    return clauses


def _matches_archive_filters(
    ev: dict[str, Any],
    *,
    bu_norm: str,
    include_related_bu: bool,
    dim_norm: str,
    chan_norm: str,
    date_from_norm: str,
    date_to_norm: str,
    min_imp_norm: int,
    wl_norm: str,
    kw_norm: str,
) -> bool:
    """Deterministic Python verification guaranteeing strict adherence to all search criteria."""
    if bu_norm and bu_norm != "ALL":
        p_bu = str(ev.get("primary_bu") or "").strip().upper()
        if include_related_bu:
            r_bus = {str(b).strip().upper() for b in (ev.get("related_bus") or []) if b}
            if p_bu != bu_norm and bu_norm not in r_bus:
                return False
        else:
            if p_bu != bu_norm:
                return False

    if dim_norm and dim_norm != "ALL":
        dims = {str(d).strip().upper() for d in (ev.get("dimensions") or []) if d}
        if dim_norm not in dims:
            return False

    if chan_norm and chan_norm != "ALL":
        if str(ev.get("source_channel") or "").strip().upper() != chan_norm:
            return False

    ev_date = str(ev.get("published_date") or "").strip()[:10]
    if date_from_norm and (not ev_date or ev_date < date_from_norm):
        return False
    if date_to_norm and (not ev_date or ev_date > date_to_norm):
        return False

    if min_imp_norm > 1:
        try:
            imp_val = int(ev.get("importance") or 0)
        except (TypeError, ValueError):
            imp_val = 0
        if imp_val < min_imp_norm:
            return False

    if wl_norm:
        wid = str(ev.get("watchlist_id") or "").strip()
        wids = {str(w).strip() for w in (ev.get("watchlist_ids") or []) if w}
        if wid != wl_norm and wl_norm not in wids:
            return False

    if kw_norm:
        needle = kw_norm.lower()
        hay_parts = [
            str(ev.get("title") or ""),
            str(ev.get("title_original") or ""),
            str(ev.get("summary") or ""),
            " ".join(str(x) for x in (ev.get("summary_points") or []) if x),
            str(ev.get("strategic_significance") or ""),
            str(ev.get("future_impact") or ""),
            str(ev.get("evidence_quote") or ""),
            str(ev.get("evidence_quote_zh") or ""),
            str(ev.get("source_name") or ""),
        ]
        if needle not in " ".join(hay_parts).lower():
            return False

    return True


class RetrievalClusterEngine:
    """Zero-DB DuckDB archive query engine + UMAP/HDBSCAN clustering with small-sample fallback."""

    def __init__(
        self,
        settings: Settings | None = None,
        archive: ArchiveEngine | None = None,
        llm_client: LLMSearchClient | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.archive = archive or ArchiveEngine(self.settings)
        self.llm = llm_client or LLMSearchClient(self.settings)

    # -----------------------------------------------------------------------
    # 1. Hybrid Archive Retrieval (DuckDB over events.jsonl + Parquet Cosine Re-rank)
    # -----------------------------------------------------------------------

    def _run_duckdb_relation_query(
        self,
        source_sql: str,
        *,
        bu_norm: str,
        include_related_bu: bool,
        dim_norm: str,
        chan_norm: str,
        date_from_norm: str,
        date_to_norm: str,
        min_imp_norm: int,
        wl_norm: str,
        kw_norm: str,
        sort_by: str,
        fetch_limit: int,
    ) -> tuple[list[dict[str, Any]], int]:
        """Execute schema-safe DuckDB query against read_json_auto source and return (rows, total_matched)."""
        con = duckdb.connect(":memory:")
        try:
            desc_rows = con.execute(f"DESCRIBE SELECT * FROM {source_sql}").fetchall()
            available_cols = {str(r[0]) for r in desc_rows}
            exec_where_clauses = _build_archive_where_clauses(
                bu_norm=bu_norm,
                include_related_bu=include_related_bu,
                dim_norm=dim_norm,
                chan_norm=chan_norm,
                date_from_norm=date_from_norm,
                date_to_norm=date_to_norm,
                min_imp_norm=min_imp_norm,
                wl_norm=wl_norm,
                kw_norm=kw_norm,
                available_cols=available_cols,
            )
            exec_where_sql = f"\nWHERE {' AND '.join(exec_where_clauses)}" if exec_where_clauses else ""

            time_expr = (
                "coalesce(CAST(published_at AS VARCHAR), '')"
                if "published_at" in available_cols
                else ("coalesce(CAST(published_date AS VARCHAR), '')" if "published_date" in available_cols else "")
            )
            imp_expr = "coalesce(TRY_CAST(importance AS INTEGER), 0)" if "importance" in available_cols else ""
            den_expr = (
                "coalesce(TRY_CAST(info_density_score AS INTEGER), 0)" if "info_density_score" in available_cols else ""
            )

            dedup_order_terms = [f"{expr} DESC" for expr in (time_expr, imp_expr) if expr]
            dedup_order_sql = f"\nORDER BY {', '.join(dedup_order_terms)}" if dedup_order_terms else ""

            if sort_by == "imp_desc":
                raw_order = [imp_expr, den_expr, time_expr]
            elif sort_by == "density_desc":
                raw_order = [den_expr, time_expr, imp_expr]
            else:
                raw_order = [time_expr, imp_expr]
            order_terms = [f"{expr} DESC" for expr in raw_order if expr]
            order_sql = f"\nORDER BY {', '.join(order_terms)}" if order_terms else ""

            if "event_id" in available_cols:
                base_cte = (
                    f"WITH filtered AS (\n"
                    f"  SELECT * FROM {source_sql}{exec_where_sql}\n"
                    f"), deduped AS (\n"
                    f"  SELECT * EXCLUDE (_rn) FROM (\n"
                    f"    SELECT *, row_number() OVER (PARTITION BY event_id{dedup_order_sql}) AS _rn\n"
                    f"    FROM filtered\n"
                    f"  ) WHERE _rn = 1\n"
                    f")"
                )
            else:
                base_cte = f"WITH deduped AS (SELECT * FROM {source_sql}{exec_where_sql})"

            total_matched = int(con.execute(f"{base_cte} SELECT count(*) FROM deduped").fetchone()[0] or 0)
            if total_matched == 0:
                return [], 0

            exec_sql = (
                f"{base_cte}\n"
                f"SELECT to_json(t) AS row_json FROM (\n"
                f"  SELECT * FROM deduped{order_sql}\n"
                f"  LIMIT {fetch_limit}\n"
                f") AS t"
            )
            rows = con.execute(exec_sql).fetchall()
            return [json.loads(r[0]) for r in rows], total_matched
        finally:
            con.close()

    def query_archive(
        self,
        *,
        bu: str | None = None,
        include_related_bu: bool = False,
        dimension: str | None = None,
        source_channel: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        keyword: str | None = None,
        semantic_query: str | None = None,
        min_importance: int | None = None,
        watchlist_id: str | None = None,
        sort_by: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Query archive/*/*/events.jsonl via DuckDB (local disk OR Google Drive in-memory Arrow table) + optional semantic re-rank."""
        bu_norm = (bu or "").strip().upper()
        if bu_norm == "ALL":
            bu_norm = ""
        include_related = bool(include_related_bu)
        dim_norm = (dimension or "").strip().upper()
        if dim_norm == "ALL":
            dim_norm = ""
        chan_norm = (source_channel or "").strip().upper()
        if chan_norm == "ALL":
            chan_norm = ""
        date_from_norm = _normalize_date_str(date_from)
        date_to_norm = _normalize_date_str(date_to)
        kw_norm = (keyword or "").strip()
        sem_norm = (semantic_query or "").strip()
        wl_norm = (watchlist_id or "").strip()
        sort_norm = (sort_by or "date_desc").strip().lower()
        if sort_norm not in {"date_desc", "imp_desc", "density_desc"}:
            sort_norm = "date_desc"
        try:
            min_imp_norm = max(1, int(min_importance)) if min_importance is not None else 1
        except (TypeError, ValueError):
            min_imp_norm = 1
        try:
            eff_limit = max(1, min(int(limit), 1000))
        except (TypeError, ValueError):
            eff_limit = 100

        display_where_clauses = _build_archive_where_clauses(
            bu_norm=bu_norm,
            include_related_bu=include_related,
            dim_norm=dim_norm,
            chan_norm=chan_norm,
            date_from_norm=date_from_norm,
            date_to_norm=date_to_norm,
            min_imp_norm=min_imp_norm,
            wl_norm=wl_norm,
            kw_norm=kw_norm,
            available_cols=None,
        )
        display_where_sql = f"\nWHERE {' AND '.join(display_where_clauses)}" if display_where_clauses else ""
        if sort_norm == "imp_desc":
            display_order_sql = "ORDER BY importance DESC, info_density_score DESC, published_at DESC"
        elif sort_norm == "density_desc":
            display_order_sql = "ORDER BY info_density_score DESC, published_at DESC, importance DESC"
        else:
            display_order_sql = "ORDER BY published_at DESC, importance DESC"
        applied_filters = {
            "bu": bu_norm or "ALL",
            "include_related_bu": include_related,
            "dimension": dim_norm or "ALL",
            "source_channel": chan_norm or "ALL",
            "date_from": date_from_norm or None,
            "date_to": date_to_norm or None,
            "min_importance": min_imp_norm,
            "keyword": kw_norm or None,
            "semantic_query": sem_norm or None,
            "watchlist_id": wl_norm or None,
            "sort_by": sort_norm,
            "limit": eff_limit,
        }

        if self.archive.storage.backend_name == "local":
            glob_pattern = (self.settings.archive_dir / "*" / "*" / "events.jsonl").as_posix()
            display_sql = (
                f"SELECT *\n"
                f"FROM read_json_auto({_sql_quote(glob_pattern)}, format='newline_delimited', union_by_name=true)"
                f"{display_where_sql}\n"
                f"{display_order_sql}\n"
                f"LIMIT {eff_limit};"
            )
        else:
            display_sql = (
                f"-- Storage: Google Drive ({self.settings.gdrive_root_folder_name}/archive/*/*/events.jsonl)\n"
                f"SELECT *\n"
                f"FROM gdrive_events_archive"
                f"{display_where_sql}\n"
                f"{display_order_sql}\n"
                f"LIMIT {eff_limit};"
            )

        # Invalid date range short-circuits cleanly to 0 matches
        if date_from_norm and date_to_norm and date_from_norm > date_to_norm:
            return {
                "total": 0,
                "total_matched": 0,
                "truncated": False,
                "executed_sql": display_sql,
                "semantic_reranked": False,
                "applied_filters": applied_filters,
                "events": [],
            }

        fetch_limit = eff_limit if not sem_norm else max(2000, eff_limit)
        total_matched = 0

        if self.archive.storage.backend_name == "local":
            jsonl_files = sorted(self.settings.archive_dir.glob("*/*/events.jsonl"))
            if not jsonl_files:
                return {
                    "total": 0,
                    "total_matched": 0,
                    "truncated": False,
                    "executed_sql": display_sql,
                    "semantic_reranked": False,
                    "applied_filters": applied_filters,
                    "events": [],
                }
            file_list_sql = "[" + ", ".join(_sql_quote(p.as_posix()) for p in jsonl_files) + "]"
            source_sql = f"read_json_auto({file_list_sql}, format='newline_delimited', union_by_name=true)"
            events, total_matched = self._run_duckdb_relation_query(
                source_sql,
                bu_norm=bu_norm,
                include_related_bu=include_related,
                dim_norm=dim_norm,
                chan_norm=chan_norm,
                date_from_norm=date_from_norm,
                date_to_norm=date_to_norm,
                min_imp_norm=min_imp_norm,
                wl_norm=wl_norm,
                kw_norm=kw_norm,
                sort_by=sort_norm,
                fetch_limit=fetch_limit,
            )
        else:
            # Cloud storage mode (Google Drive): load JSONL into DuckDB in-memory relation (ZERO local workspace files!)
            all_records: list[dict[str, Any]] = []
            archive_months = self.archive.list_archive_months()
            if len(archive_months) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(archive_months))) as pool:
                    for recs in pool.map(self.archive.read_month_events, archive_months):
                        all_records.extend(recs)
            else:
                for ym in archive_months:
                    all_records.extend(self.archive.read_month_events(ym))
            if not all_records:
                return {
                    "total": 0,
                    "total_matched": 0,
                    "truncated": False,
                    "executed_sql": display_sql,
                    "semantic_reranked": False,
                    "applied_filters": applied_filters,
                    "events": [],
                }

            import tempfile as _tf

            with _tf.TemporaryDirectory(prefix="orange_duck_") as td:
                tmp_jsonl = Path(td) / "events.jsonl"
                tmp_jsonl.write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in all_records) + "\n",
                    encoding="utf-8",
                )
                source_sql = f"read_json_auto({_sql_quote(tmp_jsonl.as_posix())}, format='newline_delimited', union_by_name=true)"
                events, total_matched = self._run_duckdb_relation_query(
                    source_sql,
                    bu_norm=bu_norm,
                    include_related_bu=include_related,
                    dim_norm=dim_norm,
                    chan_norm=chan_norm,
                    date_from_norm=date_from_norm,
                    date_to_norm=date_to_norm,
                    min_imp_norm=min_imp_norm,
                    wl_norm=wl_norm,
                    kw_norm=kw_norm,
                    sort_by=sort_norm,
                    fetch_limit=fetch_limit,
                )

        # Defensive strict verification & deduplication (guarantees zero filter leakage)
        verified_events: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for ev in events:
            eid = str(ev.get("event_id") or "")
            if eid and eid in seen_ids:
                continue
            if not _matches_archive_filters(
                ev,
                bu_norm=bu_norm,
                include_related_bu=include_related,
                dim_norm=dim_norm,
                chan_norm=chan_norm,
                date_from_norm=date_from_norm,
                date_to_norm=date_to_norm,
                min_imp_norm=min_imp_norm,
                wl_norm=wl_norm,
                kw_norm=kw_norm,
            ):
                continue
            if eid:
                seen_ids.add(eid)
            verified_events.append(ev)
        events = verified_events
        if len(events) < total_matched and fetch_limit >= total_matched:
            total_matched = len(events)

        semantic_reranked = False
        if sem_norm and events:
            try:
                q_vec = self.llm.embed_text(sem_norm)
                months_needed = sorted(
                    {
                        (ev.get("archive_month") or str(ev.get("published_date") or "")[:7])
                        for ev in events
                        if (ev.get("archive_month") or str(ev.get("published_date") or "")[:7])
                    }
                )
                emb_lookup: dict[str, np.ndarray] = {}
                if len(months_needed) > 1 and self.archive.storage.backend_name == "gdrive":
                    with ThreadPoolExecutor(max_workers=min(4, len(months_needed))) as pool:
                        for m_embs in pool.map(self.archive.read_month_embeddings, months_needed):
                            emb_lookup.update(m_embs)
                else:
                    for ym in months_needed:
                        emb_lookup.update(self.archive.read_month_embeddings(ym))

                aligned_events: list[dict[str, Any]] = []
                aligned_vecs: list[np.ndarray] = []
                unembedded_events: list[dict[str, Any]] = []

                for ev in events:
                    vec = emb_lookup.get(ev.get("event_id", ""))
                    if vec is not None and vec.shape[0] == q_vec.shape[0]:
                        aligned_events.append(ev)
                        aligned_vecs.append(vec)
                    else:
                        unembedded_events.append(ev)

                if aligned_vecs:
                    sims = _cosine_similarities(q_vec, np.vstack(aligned_vecs))
                    for ev, sim in zip(aligned_events, sims.tolist()):
                        ev["semantic_score"] = round(float(sim), 4)
                    for ev in unembedded_events:
                        ev["semantic_score"] = 0.0
                    aligned_events.sort(key=lambda e: (e["semantic_score"], e.get("published_at", "")), reverse=True)
                    events = (aligned_events + unembedded_events)[:eff_limit]
                    semantic_reranked = True
                else:
                    events = events[:eff_limit]
            except Exception as exc:
                logger.warning("Semantic re-ranking failed, returning DuckDB SQL order: %s", exc)
                events = events[:eff_limit]
        else:
            events = events[:eff_limit]

        return {
            "total": len(events),
            "total_matched": max(total_matched, len(events)),
            "truncated": max(total_matched, len(events)) > len(events),
            "executed_sql": display_sql,
            "semantic_reranked": semantic_reranked,
            "applied_filters": applied_filters,
            "events": events,
        }

    # -----------------------------------------------------------------------
    # 2. Export Selected Archive Events to Markdown Brief
    # -----------------------------------------------------------------------

    def export_brief_markdown(
        self,
        event_ids: list[str],
        *,
        brief_title: str | None = None,
        use_llm: bool = True,
    ) -> dict[str, Any]:
        """Synthesize selected events into a citable Markdown thematic brief."""
        events: list[dict[str, Any]] = []
        for eid in event_ids:
            ev = self.archive.find_event_by_id(eid)
            if ev:
                events.append(ev)

        if not events:
            return {"title": brief_title or "Orange 专题情报简报", "event_count": 0, "markdown": "# 暂无可导出事件\n"}

        events.sort(key=lambda e: e.get("published_at", ""), reverse=True)
        title = brief_title or f"Orange Group 专题情报简报（{today_utc().isoformat()}）"
        bu_counts = Counter(ev.get("primary_bu", "GROUP") for ev in events)
        dim_counts = Counter(d for ev in events for d in (ev.get("dimensions") or []))

        exec_summary = ""
        if use_llm and self.llm.has_gemini_key:
            try:
                digest = "\n".join(
                    f"- [{ev['published_date']}][{ev['primary_bu']}][★{ev.get('importance', 3)}] "
                    f"{ev['title']} | {ev.get('summary', '')}"
                    for ev in events[:30]
                )
                exec_summary = self.llm.generate_text(
                    f"基于以下 {len(events)} 条 Orange 集团历史情报，用中文撰写一段 150-220 字的「管理层执行摘要」和 3 条「后续跟踪建议」。"
                    f"严格遵守术语规范（Orange España / Orange Business / OMEA），禁止编造 URL。\n\n{digest}",
                    deep=False,
                    temperature=0.2,
                    purpose="export_brief",
                )
            except Exception as exc:
                logger.warning("LLM brief synthesis skipped: %s", exc)

        lines: list[str] = [
            f"# {title}",
            "",
            f"- **生成时间**: {utc_now_iso()}",
            f"- **入选情报数**: {len(events)} 条",
            f"- **涉及板块分布**: " + ", ".join(f"{k} ({v})" for k, v in bu_counts.most_common()),
            f"- **核心维度分布**: " + ", ".join(f"{k} ({v})" for k, v in dim_counts.most_common()),
            "",
        ]
        if exec_summary:
            lines.extend(["## 管理层洞察摘要", "", exec_summary, ""])

        lines.extend(["## 溯源情报明细", ""])
        for idx, ev in enumerate(events, start=1):
            stars = "★" * int(ev.get("importance", 3))
            lines.append(f"### {idx}. {ev['title']}")
            lines.append(
                f"- **日期**: {ev['published_date']} | **板块**: `{ev['primary_bu']}` | "
                f"**重要度**: {stars} | **维度**: {', '.join(ev.get('dimensions') or [])}"
            )
            orig_url = ev.get("original_url", "")
            src_name = ev.get("source_name", "Unknown")
            if orig_url.startswith(("http://", "https://")):
                lines.append(f"- **原始信源**: [{src_name}]({orig_url}) (`{ev.get('source_channel', '')}`)")
            else:
                lines.append(f"- **原始信源**: {src_name} (`{ev.get('source_channel', '')}`)")
            for pt in ev.get("summary_points") or [ev.get("summary", "")]:
                if pt:
                    lines.append(f"  - {pt}")
            if ev.get("strategic_significance"):
                lines.append(f"  - **战略意义**: {ev['strategic_significance']}")
            if ev.get("future_impact"):
                lines.append(f"  - **未来影响**: {ev['future_impact']}")
            quote_disp = ev.get("evidence_quote_zh") or ev.get("evidence_quote")
            if quote_disp:
                lines.append(f"  > 引句摘录: {quote_disp}")
            lines.append("")

        return {
            "title": title,
            "event_count": len(events),
            "markdown": "\n".join(lines),
        }

    # -----------------------------------------------------------------------
    # 3. Secondary Clustering (UMAP + HDBSCAN with Small-Sample Fallback)
    # -----------------------------------------------------------------------

    def _compute_2d_and_labels(self, matrix: np.ndarray) -> tuple[np.ndarray, list[int], str]:
        """Run UMAP(2D)+HDBSCAN when N >= 8; fall back to PCA+KMeans for small samples."""
        n_samples = matrix.shape[0]
        if n_samples == 0:
            return np.zeros((0, 2), dtype=np.float32), [], "empty"
        if n_samples == 1:
            return np.zeros((1, 2), dtype=np.float32), [0], "single_sample_fallback"
        if n_samples == 2:
            # Cosine similarity check to group or separate 2 samples
            sim = float(np.dot(matrix[0], matrix[1]))
            coords = np.array([[-0.5, 0.0], [0.5, 0.0]], dtype=np.float32)
            labels = [0, 0] if sim >= 0.75 else [0, 1]
            return coords, labels, "cosine_pair_fallback"

        if n_samples >= 8:
            import hdbscan
            import umap

            n_neighbors = min(15, max(2, n_samples - 1))
            reducer = umap.UMAP(
                n_components=2,
                n_neighbors=n_neighbors,
                min_dist=0.1,
                metric="cosine",
                random_state=42,
            )
            coords = np.asarray(reducer.fit_transform(matrix), dtype=np.float32)

            min_cluster_size = max(2, min(5, n_samples // 3))
            clusterer = hdbscan.HDBSCAN(
                min_cluster_size=min_cluster_size,
                min_samples=1,
                metric="euclidean",
            )
            raw_labels = [int(x) for x in clusterer.fit_predict(coords)]
            non_noise = {lbl for lbl in raw_labels if lbl >= 0}
            if non_noise:
                return coords, raw_labels, "umap_hdbscan"

            # If HDBSCAN labelled all points as noise (-1), fall back to KMeans on UMAP 2D coords
            k = max(2, min(5, n_samples // 3))
            km = KMeans(n_clusters=k, random_state=42, n_init="auto")
            return coords, [int(x) for x in km.fit_predict(coords)], "umap_kmeans_fallback"

        # Small sample fallback (3 <= N < 8): PCA 2D + KMeans
        n_comp = min(2, n_samples, matrix.shape[1])
        pca = PCA(n_components=n_comp, random_state=42)
        projected = np.asarray(pca.fit_transform(matrix), dtype=np.float32)
        if projected.shape[1] == 1:
            projected = np.hstack([projected, np.zeros((n_samples, 1), dtype=np.float32)])
        k = max(2, min(3, n_samples // 2))
        km = KMeans(n_clusters=k, random_state=42, n_init="auto")
        labels = [int(x) for x in km.fit_predict(projected)]
        return projected, labels, "pca_kmeans_fallback"

    def _describe_cluster(
        self,
        cluster_id: int,
        cluster_events: list[dict[str, Any]],
        *,
        use_llm_insights: bool = True,
    ) -> dict[str, Any]:
        bu_counts = Counter(ev.get("primary_bu", "GROUP") for ev in cluster_events)
        dim_counts = Counter(d for ev in cluster_events for d in (ev.get("dimensions") or []))
        top_bu = bu_counts.most_common(1)[0][0] if bu_counts else "GROUP"
        top_dim = dim_counts.most_common(1)[0][0] if dim_counts else "STRATEGY_TECH"

        if use_llm_insights and self.llm.has_gemini_key:
            try:
                sample_lines = "\n".join(
                    f"- [{ev['published_date']}][{ev['primary_bu']}][{','.join(ev.get('dimensions', []))}] "
                    f"{ev['title']} :: {ev.get('summary', '')[:160]}"
                    for ev in cluster_events[:15]
                )
                prompt = (
                    "你正在为 Orange Group 全球情报看板执行月度二次聚类专题复盘。\n"
                    "请基于以下同一专题簇内的事件，输出：\n"
                    "1. `cluster_name`: 精炼中文专题名称（8-18字）；\n"
                    "2. `evolution_insight`: 80-150字跨板块演进洞察（说明事件如何随时间与板块推进）；\n"
                    "3. `next_month_kpis`: 2-3条下月具体可跟踪观察指标。\n"
                    "严格使用 Orange España / Orange Business / OMEA 规范术语。\n\n"
                    f"{sample_lines}"
                )
                out = self.llm.generate_json(
                    prompt,
                    response_schema=ClusterInsightSchema,
                    deep=True,
                    temperature=0.2,
                    purpose="cluster_insight",
                )
                return {
                    "cluster_name": out.get("cluster_name") or f"{top_bu} · {top_dim} 专题 #{cluster_id + 1}",
                    "evolution_insight": out.get("evolution_insight") or "",
                    "next_month_kpis": out.get("next_month_kpis") or [],
                }
            except Exception as exc:
                logger.warning("LLM cluster insight generation failed for cluster %d: %s", cluster_id, exc)

        # Deterministic fallback when offline or LLM unavailable
        lead_title = cluster_events[0].get("title", "")[:24] if cluster_events else f"Topic {cluster_id + 1}"
        bu_list_str = "、".join(b for b, _ in bu_counts.most_common(3))
        dim_list_str = "、".join(d for d, _ in dim_counts.most_common(2))
        dates = sorted(ev.get("published_date", "") for ev in cluster_events if ev.get("published_date"))
        span = f"{dates[0]} 至 {dates[-1]}" if len(dates) >= 2 else (dates[0] if dates else "近期")
        return {
            "cluster_name": f"{top_bu} · {lead_title}",
            "evolution_insight": (
                f"该专题在 {span} 共汇聚 {len(cluster_events)} 条情报，横跨 {bu_list_str} 板块，"
                f"集中反映 {dim_list_str} 维度下的持续动态演进。"
            ),
            "next_month_kpis": [
                f"持续追踪 {top_bu} 板块在 {top_dim} 维度的后续官方落地节点",
                f"关注核心相关方动态及跨区域复制进度（当前覆盖 {len(bu_counts)} 个板块）",
            ],
        }

    def run_clustering(
        self,
        *,
        months: int = 3,
        use_llm_insights: bool = True,
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        """Merge embeddings.parquet across recent months, run UMAP+HDBSCAN (or fallback), and write reports."""
        with self.archive.storage.write_lock(
            owner="cluster.run",
            ttl_seconds=1200,
            wait_timeout_seconds=60.0,
        ):
            return self._run_clustering_locked(
                months=months,
                use_llm_insights=use_llm_insights,
                reference_date=reference_date,
            )

    def _run_clustering_locked(
        self,
        *,
        months: int = 3,
        use_llm_insights: bool = True,
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        ref = reference_date or today_utc()
        report_ym = ref.strftime("%Y-%m")
        available_months = self.archive.list_archive_months()[: max(1, int(months))]

        taxonomy = load_taxonomy(self.settings)
        dimensions = load_dimensions(self.settings)
        bu_codes = list((taxonomy.get("business_units") or {}).keys()) or ["GROUP", "FRANCE", "EUROPE", "OMEA", "OB"]
        dim_codes = [d["code"] for d in dimensions]

        events_by_id: dict[str, dict[str, Any]] = {}
        embs_by_id: dict[str, np.ndarray] = {}

        if len(available_months) > 0 and self.archive.storage.backend_name == "gdrive":
            def _load_month_pair(ym_str: str) -> tuple[list[dict[str, Any]], dict[str, np.ndarray]]:
                with ThreadPoolExecutor(max_workers=2) as sub_pool:
                    f_ev = sub_pool.submit(self.archive.read_month_events, ym_str)
                    f_em = sub_pool.submit(self.archive.read_month_embeddings, ym_str)
                    return f_ev.result(), f_em.result()

            with ThreadPoolExecutor(max_workers=min(4, len(available_months))) as pool:
                month_results = list(pool.map(_load_month_pair, available_months))
            for m_events, m_embs in month_results:
                for ev in m_events:
                    eid = ev["event_id"]
                    if eid in m_embs and eid not in events_by_id:
                        events_by_id[eid] = ev
                        embs_by_id[eid] = m_embs[eid]
        else:
            for ym in available_months:
                m_events = self.archive.read_month_events(ym)
                m_embs = self.archive.read_month_embeddings(ym)
                for ev in m_events:
                    eid = ev["event_id"]
                    if eid in m_embs and eid not in events_by_id:
                        events_by_id[eid] = ev
                        embs_by_id[eid] = m_embs[eid]

        # Keep consistent vector dimension (dominant dim)
        dim_counter = Counter(v.shape[0] for v in embs_by_id.values() if v.size > 0)
        dominant_dim = dim_counter.most_common(1)[0][0] if dim_counter else 0

        events_list: list[dict[str, Any]] = []
        vec_list: list[np.ndarray] = []
        for eid, ev in events_by_id.items():
            vec = embs_by_id[eid]
            if vec.shape[0] == dominant_dim and dominant_dim > 0:
                events_list.append(ev)
                vec_list.append(vec)

        # Entity frequencies & BU x Dimension heatmap
        exec_counter: Counter[str] = Counter()
        vendor_counter: Counter[str] = Counter()
        reg_counter: Counter[str] = Counter()
        heatmap: dict[str, dict[str, int]] = {b: {d: 0 for d in dim_codes} for b in bu_codes}

        for ev in events_list:
            b = ev.get("primary_bu", "GROUP")
            if b not in heatmap:
                heatmap[b] = {d: 0 for d in dim_codes}
            for d in ev.get("dimensions") or []:
                heatmap[b][d] = heatmap[b].get(d, 0) + 1
            ents = ev.get("entities") or {}
            for name in ents.get("executives") or []:
                if name:
                    exec_counter[name] += 1
            for name in ents.get("vendors_partners") or []:
                if name:
                    vendor_counter[name] += 1
            for name in ents.get("regulators") or []:
                if name:
                    reg_counter[name] += 1

        if not events_list:
            empty_result = {
                "generated_at": utc_now_iso(),
                "report_month": report_ym,
                "months_analyzed": available_months,
                "algorithm": "empty",
                "total_events": 0,
                "cluster_count": 0,
                "clusters": [],
                "points": [],
                "bu_dimension_matrix": heatmap,
                "top_entities": {
                    "executives": [],
                    "vendors_partners": [],
                    "regulators": [],
                },
                "report_path": f"data/analytics/reports/{report_ym}_evolution_report.md",
            }
            self.archive.storage.write_json("analytics/clusters_latest.json", empty_result)
            self.archive.storage.write_text(
                f"analytics/reports/{report_ym}_evolution_report.md",
                f"# Orange Group 月度二次聚类演进报告 ({report_ym})\n\n当前归档窗口内暂无可聚类向量数据。\n",
            )
            return empty_result

        matrix = np.vstack(vec_list).astype(np.float32)
        coords, labels, algorithm = self._compute_2d_and_labels(matrix)

        # Group events by cluster label (keep noise -1 in a separate tail group only if present)
        grouped: dict[int, list[tuple[dict[str, Any], float, float]]] = {}
        points: list[dict[str, Any]] = []
        for idx, (ev, lbl) in enumerate(zip(events_list, labels)):
            x, y = float(coords[idx, 0]), float(coords[idx, 1])
            grouped.setdefault(lbl, []).append((ev, x, y))
            points.append(
                {
                    "event_id": ev["event_id"],
                    "title": ev["title"],
                    "published_date": ev["published_date"],
                    "primary_bu": ev["primary_bu"],
                    "dimensions": ev.get("dimensions") or [],
                    "importance": int(ev.get("importance", 3)),
                    "cluster_id": int(lbl),
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "original_url": ev.get("original_url", ""),
                }
            )

        clusters_out: list[dict[str, Any]] = []
        sorted_cluster_ids = sorted(grouped.keys(), key=lambda c: (c == -1, -len(grouped[c]), c))

        # Generate LLM cluster insights in parallel (up to 4 threads) for fast turnaround
        non_noise_jobs = [
            (cid, sorted([it[0] for it in grouped[cid]], key=lambda e: e.get("published_at", "")))
            for cid in sorted_cluster_ids
            if cid != -1
        ]
        insights_by_cid: dict[int, dict[str, Any]] = {}
        if non_noise_jobs:
            from backend.budget_manager import bind_cost_session, get_active_cost_session

            parent_cost_session = get_active_cost_session()

            def _describe_with_session(cid_arg: int, evs_arg: list[dict[str, Any]]) -> dict[str, Any]:
                with bind_cost_session(parent_cost_session):
                    return self._describe_cluster(cid_arg, evs_arg, use_llm_insights=use_llm_insights)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = {
                    cid: pool.submit(_describe_with_session, cid, c_evs)
                    for cid, c_evs in non_noise_jobs
                }
                for cid, fut in futs.items():
                    insights_by_cid[cid] = fut.result()

        for cid in sorted_cluster_ids:
            items = grouped[cid]
            c_events = sorted([it[0] for it in items], key=lambda e: e.get("published_at", ""))
            cx = float(np.mean([it[1] for it in items]))
            cy = float(np.mean([it[2] for it in items]))
            avg_imp = float(np.mean([int(e.get("importance", 3)) for e in c_events]))

            if cid == -1:
                insight = {
                    "cluster_name": "长尾离散信号（未成簇）",
                    "evolution_insight": f"共 {len(c_events)} 条离散独立事件，暂未形成高频主题聚团，建议作为弱信号观察池。",
                    "next_month_kpis": ["观察下月是否出现同类续报从而凝聚为新专题簇"],
                }
            else:
                insight = insights_by_cid[cid]

            c_bus = sorted({e.get("primary_bu", "GROUP") for e in c_events})
            c_dims = [d for d, _ in Counter(d for e in c_events for d in (e.get("dimensions") or [])).most_common(4)]
            c_dates = [e.get("published_date", "") for e in c_events if e.get("published_date")]

            clusters_out.append(
                {
                    "cluster_id": int(cid),
                    "cluster_name": insight["cluster_name"],
                    "size": len(c_events),
                    "centroid": {"x": round(cx, 4), "y": round(cy, 4)},
                    "avg_importance": round(avg_imp, 2),
                    "bus": c_bus,
                    "primary_bu": Counter(e.get("primary_bu", "GROUP") for e in c_events).most_common(1)[0][0],
                    "dimensions": c_dims,
                    "date_range": [min(c_dates), max(c_dates)] if c_dates else [],
                    "evolution_insight": insight["evolution_insight"],
                    "next_month_kpis": insight["next_month_kpis"],
                    "event_ids": [e["event_id"] for e in c_events],
                    "timeline": [
                        {
                            "event_id": e["event_id"],
                            "published_date": e["published_date"],
                            "primary_bu": e["primary_bu"],
                            "title": e["title"],
                            "importance": int(e.get("importance", 3)),
                            "source_name": e.get("source_name", ""),
                            "original_url": e.get("original_url", ""),
                        }
                        for e in c_events
                    ],
                }
            )

        top_entities = {
            "executives": [{"name": k, "count": v} for k, v in exec_counter.most_common(10)],
            "vendors_partners": [{"name": k, "count": v} for k, v in vendor_counter.most_common(10)],
            "regulators": [{"name": k, "count": v} for k, v in reg_counter.most_common(10)],
        }

        report_rel = f"data/analytics/reports/{report_ym}_evolution_report.md"
        result = {
            "generated_at": utc_now_iso(),
            "report_month": report_ym,
            "months_analyzed": available_months,
            "algorithm": algorithm,
            "total_events": len(events_list),
            "cluster_count": sum(1 for c in clusters_out if c["cluster_id"] >= 0),
            "clusters": clusters_out,
            "points": points,
            "bu_dimension_matrix": heatmap,
            "top_entities": top_entities,
            "report_path": report_rel,
        }

        self.archive.storage.write_json("analytics/clusters_latest.json", result)
        report_md = self._render_evolution_report(result)
        self.archive.storage.write_text(f"analytics/reports/{report_ym}_evolution_report.md", report_md)
        return result

    def _render_evolution_report(self, result: dict[str, Any]) -> str:
        lines: list[str] = [
            f"# Orange Group 月度二次聚类与专题演进报告 ({result['report_month']})",
            "",
            f"- **生成时间**: {result['generated_at']}",
            f"- **覆盖月份**: {', '.join(result['months_analyzed'])}",
            f"- **样本事件总数**: {result['total_events']}",
            f"- **聚类算法**: `{result['algorithm']}` | **有效专题簇数**: {result['cluster_count']}",
            "",
            "## 高频关键实体排行",
            "",
            "- **核心高管**: "
            + (
                ", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["executives"][:5])
                or "暂无"
            ),
            "- **供应商与生态伙伴**: "
            + (
                ", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["vendors_partners"][:5])
                or "暂无"
            ),
            "- **监管机构**: "
            + (
                ", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["regulators"][:5])
                or "暂无"
            ),
            "",
            "## 专题簇演进洞察",
            "",
        ]

        for idx, c in enumerate(result["clusters"], start=1):
            span = " ~ ".join(c["date_range"]) if c["date_range"] else "-"
            lines.append(f"### {idx}. {c['cluster_name']}（{c['size']} 条 | 跨板块: {', '.join(c['bus'])}）")
            lines.append(f"- **时间跨度**: {span} | **平均重要度**: {c['avg_importance']} ★ | **主导维度**: {', '.join(c['dimensions'])}")
            lines.append(f"- **跨板块演进洞察**: {c['evolution_insight']}")
            lines.append("- **下月重点跟踪指标**:")
            for kpi in c.get("next_month_kpis") or []:
                lines.append(f"  - {kpi}")
            lines.append("- **代表性事件**:")
            for ev in c.get("timeline", [])[-5:]:
                url = ev.get("original_url", "")
                link = f"[{ev['title']}]({url})" if url.startswith(("http://", "https://")) else ev["title"]
                lines.append(f"  - `{ev['published_date']}` [{ev['primary_bu']}] {link}")
            lines.append("")

        return "\n".join(lines)

    def load_latest_clusters(self) -> dict[str, Any]:
        return self.archive.storage.read_json(
            "analytics/clusters_latest.json",
            default={
                "generated_at": None,
                "report_month": today_utc().strftime("%Y-%m"),
                "months_analyzed": [],
                "algorithm": "none",
                "total_events": 0,
                "cluster_count": 0,
                "clusters": [],
                "points": [],
                "bu_dimension_matrix": {},
                "top_entities": {"executives": [], "vendors_partners": [], "regulators": []},
                "report_path": None,
            },
        )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Orange Group Secondary Topic Clustering")
    parser.add_argument("--mode", choices=["monthly"], default="monthly", help="Clustering mode")
    parser.add_argument("--months", type=int, default=3, help="Number of recent months to merge and cluster")
    parser.add_argument("--no-llm", action="store_true", help="Skip LLM cluster naming/insights")
    args = parser.parse_args(argv)

    engine = RetrievalClusterEngine()
    res = engine.run_clustering(months=args.months, use_llm_insights=not args.no_llm)
    print(
        f"[cluster] Done: algorithm={res['algorithm']}, events={res['total_events']}, "
        f"clusters={res['cluster_count']}, report={res['report_path']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
