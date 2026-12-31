"""Month-partition-pruned Hybrid Archive Recall (DuckDB SQL + Parquet semantic re-rank).

Prunes `list_archive_months()` by `[date_from[:7], date_to[:7]]` BEFORE touching storage
or downloading monthly JSONL/Parquet shards in Google Drive mode, eliminating full-history
scans to `/tmp` on bounded queries.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import tempfile
from typing import Any

import numpy as np

from backend.archive.sql_filters import (
    build_archive_where_clauses,
    matches_archive_filters,
    normalize_date_str,
    prune_archive_months,
    run_duckdb_relation_query,
    sql_escape_like,  # noqa: F401
    sql_quote,
)
from backend.archive_engine import ArchiveEngine, _cosine_similarities

logger = logging.getLogger(__name__)


class HybridArchiveRecall:
    """Partition-pruned hybrid DuckDB + Parquet semantic recall engine."""

    def __init__(self, archive: ArchiveEngine, llm_client: Any) -> None:
        self.archive = archive
        self.settings = archive.settings
        self.llm = llm_client

    def query(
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
        sort_by: str | None = "date_desc",
        limit: int = 100,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(int(limit or 100), 500))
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
        date_from_norm = normalize_date_str(date_from)
        date_to_norm = normalize_date_str(date_to)
        kw_norm = (keyword or "").strip()
        sem_norm = (semantic_query or "").strip()
        wl_norm = (watchlist_id or "").strip()
        min_imp_norm = max(1, min(5, int(min_importance))) if min_importance is not None else 1
        sort_norm = (sort_by or "date_desc").strip().lower()
        if sort_norm not in ("date_desc", "imp_desc", "density_desc"):
            sort_norm = "date_desc"

        display_where_clauses = build_archive_where_clauses(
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
                f"FROM read_json_auto({sql_quote(glob_pattern)}, format='newline_delimited', union_by_name=true)"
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

        def _empty(pruned: list[str]) -> dict[str, Any]:
            return {
                "total": 0,
                "total_matched": 0,
                "truncated": False,
                "executed_sql": display_sql,
                "semantic_reranked": False,
                "applied_filters": applied_filters,
                "pruned_months": pruned,
                "events": [],
            }

        if date_from_norm and date_to_norm and date_from_norm > date_to_norm:
            return _empty([])

        all_months = self.archive.list_archive_months()
        pruned_months = prune_archive_months(
            all_months,
            date_from=date_from_norm,
            date_to=date_to_norm,
            default_recent_months=12,
        )
        if not pruned_months:
            return _empty([])

        fetch_limit = eff_limit if not sem_norm else max(2000, eff_limit)
        total_matched = 0

        if self.archive.storage.backend_name == "local":
            jsonl_files = [
                p
                for ym in sorted(pruned_months)
                if (p := self.archive.events_jsonl_path(ym)).exists()
            ]
            if not jsonl_files:
                return _empty(pruned_months)
            file_list_sql = "[" + ", ".join(sql_quote(p.as_posix()) for p in jsonl_files) + "]"
            source_sql = f"read_json_auto({file_list_sql}, format='newline_delimited', union_by_name=true)"
            events, total_matched = run_duckdb_relation_query(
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
            all_records: list[dict[str, Any]] = []
            if len(pruned_months) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(pruned_months))) as pool:
                    for recs in pool.map(self.archive.read_month_events, pruned_months):
                        all_records.extend(recs)
            else:
                for ym in pruned_months:
                    all_records.extend(self.archive.read_month_events(ym))
            if not all_records:
                return _empty(pruned_months)

            with tempfile.TemporaryDirectory(prefix="orange_duck_") as td:
                tmp_jsonl = Path(td) / "events.jsonl"
                tmp_jsonl.write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in all_records) + "\n",
                    encoding="utf-8",
                )
                source_sql = f"read_json_auto({sql_quote(tmp_jsonl.as_posix())}, format='newline_delimited', union_by_name=true)"
                events, total_matched = run_duckdb_relation_query(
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

        verified_events: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for ev in events:
            eid = str(ev.get("event_id") or "")
            if eid and eid in seen_ids:
                continue
            if not matches_archive_filters(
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
            "pruned_months": pruned_months,
            "events": events,
        }
