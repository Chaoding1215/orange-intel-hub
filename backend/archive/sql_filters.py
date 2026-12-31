"""DuckDB SQL filter builder, Python verification predicate, and schema-safe relation query."""

from __future__ import annotations

import json
import re
from typing import Any

import duckdb

_YM_RE = re.compile(r"^\d{4}-\d{2}$")


def sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def sql_escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_date_str(value: str | None) -> str:
    text = (value or "").strip()
    return text[:10] if text else ""


def prune_archive_months(
    months: list[str],
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    default_recent_months: int | None = None,
) -> list[str]:
    """Prune `YYYY-MM` partition list strictly to months overlapping `[date_from, date_to]`."""
    cleaned = [str(m).strip() for m in months if _YM_RE.match(str(m).strip())]
    ym_from = normalize_date_str(date_from)[:7]
    ym_to = normalize_date_str(date_to)[:7]
    has_from = bool(_YM_RE.match(ym_from))
    has_to = bool(_YM_RE.match(ym_to))

    if has_from and has_to and ym_from > ym_to:
        return []

    if has_from or has_to:
        return [
            ym
            for ym in cleaned
            if (not has_from or ym >= ym_from) and (not has_to or ym <= ym_to)
        ]

    if default_recent_months is not None and default_recent_months > 0:
        return cleaned[: int(default_recent_months)]
    return cleaned


def build_archive_where_clauses(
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
    """Build DuckDB WHERE clauses (readable display SQL when `available_cols` is None)."""
    clauses: list[str] = []
    has_col = (lambda name: True) if available_cols is None else (lambda name: name in available_cols)
    strict_exec = available_cols is not None

    if bu_norm and bu_norm != "ALL":
        b_lit = sql_quote(bu_norm)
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
        d_lit = sql_quote(dim_norm)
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
        c_lit = sql_quote(chan_norm)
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
                f"substr(coalesce(CAST(published_date AS VARCHAR), ''), 1, 10) >= {sql_quote(date_from_norm)}"
                if strict_exec
                else f"published_date >= {sql_quote(date_from_norm)}"
            )
        else:
            clauses.append("FALSE")

    if date_to_norm:
        if has_col("published_date"):
            clauses.append(
                f"substr(coalesce(CAST(published_date AS VARCHAR), ''), 1, 10) <= {sql_quote(date_to_norm)}"
                if strict_exec
                else f"published_date <= {sql_quote(date_to_norm)}"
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
        w_lit = sql_quote(wl_norm)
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
        kw_escaped = sql_escape_like(kw_norm.lower())
        kw_like = sql_quote(f"%{kw_escaped}%")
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


def matches_archive_filters(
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
    """Deterministic Python verification guaranteeing zero filter leakage."""
    if bu_norm and bu_norm != "ALL":
        p_bu = str(ev.get("primary_bu") or "").strip().upper()
        if include_related_bu:
            r_bus = {str(b).strip().upper() for b in (ev.get("related_bus") or []) if b}
            if p_bu != bu_norm and bu_norm not in r_bus:
                return False
        elif p_bu != bu_norm:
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


def run_duckdb_relation_query(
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
        exec_where_clauses = build_archive_where_clauses(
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
        den_expr = "coalesce(TRY_CAST(info_density_score AS INTEGER), 0)" if "info_density_score" in available_cols else ""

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

        count_row = con.execute(f"{base_cte} SELECT count(*) FROM deduped").fetchone()
        total_matched = int((count_row[0] if count_row else 0) or 0)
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
