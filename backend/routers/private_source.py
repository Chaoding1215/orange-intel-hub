"""Private source 3-step inspection and batch-commit routes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
import numpy as np

from backend.archive.batch_ingest import PendingIngestItem
from backend.config_utils import short_hash, today_utc, utc_now_iso
from backend.core.container import AppContainer, extract_budget_confirm
from backend.core.security import PayloadTooLargeError, read_upload_with_limit
from backend.pdf_extractor import extract_pdf_bytes
from backend.schemas.requests import PrivateCommitRequest
from backend.services.private_source_service import (
    inspect_private_entries,
    split_private_source_entries as _split_private_source_entries,
)

logger = logging.getLogger(__name__)


def build_private_source_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    cfg = container.settings
    archive = container.archive
    llm = container.llm
    budget_manager = container.budget_manager

    @router.post("/api/private-source/inspect")
    async def inspect_private_source(request: Request) -> dict[str, Any]:
        content_type = (request.headers.get("content-type") or "").lower()
        registry = container.get_taxonomy_registry()
        raw_text = ""
        filename = ""
        source_label = "本地私有信源"
        default_bu = registry.default_bu

        if "multipart/form-data" in content_type:
            form = await request.form()
            upload = form.get("file")
            if upload is not None and hasattr(upload, "read"):
                raw_bytes = await read_upload_with_limit(upload, max_bytes=cfg.max_upload_bytes)
                filename = getattr(upload, "filename", "") or ""
                if filename.lower().endswith(".pdf") or raw_bytes[:5] == b"%PDF-":
                    pdf_parsed = extract_pdf_bytes(raw_bytes, max_bytes=cfg.max_upload_bytes)
                    raw_text = pdf_parsed["text"]
                    if not source_label or source_label == "本地私有信源":
                        source_label = f"{filename} (PDF {pdf_parsed['page_count']}页)"
                else:
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
            if form.get("text"):
                pasted = str(form.get("text"))
                if len(pasted.encode("utf-8")) > cfg.max_upload_bytes:
                    raise PayloadTooLargeError(cfg.max_upload_bytes, len(pasted.encode("utf-8")), context="pasted text")
                raw_text = (raw_text + "\n\n" + pasted).strip()
            if form.get("source_label"):
                source_label = str(form.get("source_label")).strip() or source_label
            if form.get("primary_bu"):
                default_bu = str(form.get("primary_bu")).strip().upper() or default_bu
        else:
            body = await request.json()
            raw_text = str(body.get("text") or "").strip()
            filename = str(body.get("filename") or "").strip()
            source_label = str(body.get("source_label") or source_label).strip()
            default_bu = str(body.get("primary_bu") or default_bu).strip().upper()

        if not raw_text:
            raise HTTPException(status_code=400, detail="Please upload a .txt/.md/.json file or paste non-empty text.")

        entries = _split_private_source_entries(
            raw_text,
            filename=filename,
            default_source_label=source_label,
            default_bu=registry.normalize_bu(default_bu),
        )
        if not entries:
            raise HTTPException(status_code=400, detail="No valid intelligence items could be parsed from input.")

        b_confirmed, b_token = extract_budget_confirm(request)
        avg_chars = int(sum(len(e.get("content") or "") for e in entries) / max(1, len(entries)))
        cost_est = budget_manager.enforce_confirmation_gate(
            "private_inspect",
            {"entry_count": len(entries), "avg_chars": avg_chars},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        cost_stack = contextlib.ExitStack()
        cost_session = cost_stack.enter_context(
            budget_manager.track_task(
                task_type="private_inspect",
                label=f"私有信源审核 · {len(entries)} 条",
                trigger_source="interactive",
                estimate=cost_est,
            )
        )
        try:
            return inspect_private_entries(
                entries,
                raw_text=raw_text,
                cfg=cfg,
                archive=archive,
                llm=llm,
                budget_manager=budget_manager,
                registry=registry,
                cost_session=cost_session,
            )
        finally:
            cost_stack.close()

    @router.post("/api/private-source/commit")
    def commit_private_source(req: PrivateCommitRequest, request: Request) -> dict[str, Any]:
        from backend.budget_manager import bind_cost_session

        registry = container.get_taxonomy_registry()
        private_channel = next(
            (code for code, spec in registry.source_channels.items() if spec.is_private),
            "PRIVATE_LOCAL",
        )

        prepared: list[tuple[Any, str, str, str]] = []
        discarded_count = 0
        for item in req.items:
            decision = item.decision.lower().strip()
            if decision == "discard":
                discarded_count += 1
                continue
            ver_status = "INTERNAL_UNVERIFIED" if decision == "unverified" else "PRIVATE_VERIFIED"
            pub_date = item.published_date or today_utc().isoformat()
            raw_body = item.content or "\n".join(item.summary_points) or item.title
            if item.conflict_note:
                raw_body += f"\n\n---\n### 入库复核备注\n{item.conflict_note}\n"
            prepared.append((item, ver_status, pub_date, raw_body))

        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "private_commit",
            {"item_count": len(prepared)},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        with budget_manager.track_task(
            task_type="private_commit",
            label=f"私有信源入库 · {len(prepared)} 条",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            def _embed_prepared(entry: tuple[Any, str, str, str]) -> np.ndarray:
                item, _, _, raw_body = entry
                embed_text = f"{item.title}\n{' '.join(item.summary_points)}\n{raw_body[:1000]}"
                with bind_cost_session(cost_session):
                    try:
                        return llm.embed_text(embed_text)
                    except Exception as exc:
                        logger.warning(
                            "Embedding failed during private commit, using deterministic hash vector fallback: %s",
                            exc,
                        )
                        rng = np.random.default_rng(int(short_hash(embed_text, 8), 16))
                        return rng.standard_normal(768).astype(np.float32)

            if len(prepared) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(prepared))) as pool:
                    embeddings = list(pool.map(_embed_prepared, prepared))
            else:
                embeddings = [_embed_prepared(e) for e in prepared]

            batch_items: list[PendingIngestItem] = []
            for (item, ver_status, pub_date, raw_body), embedding in zip(prepared, embeddings):
                local_uri = f"private://local/{pub_date}/{short_hash(item.title + item.content + utc_now_iso(), 12)}"
                bu_code = registry.normalize_bu(item.primary_bu)
                raw_event = {
                    "title": item.title,
                    "title_original": item.title,
                    "published_at": f"{pub_date}T00:00:00Z",
                    "published_date": pub_date,
                    "primary_bu": bu_code,
                    "related_bus": registry.normalize_related_bus(item.related_bus, primary_bu=bu_code),
                    "dimensions": item.dimensions,
                    "importance": item.importance,
                    "summary_points": item.summary_points or [raw_body[:200]],
                    "evidence_quote": item.evidence_quote or raw_body[:240],
                    "language": "zh",
                    "source_channel": private_channel,
                    "source_name": item.source_name or "本地私有信源",
                    "original_url": local_uri,
                    "verification_status": ver_status,
                }
                batch_items.append(
                    PendingIngestItem(
                        raw_event=raw_event,
                        embedding=embedding,
                        raw_content=raw_body,
                        skip_semantic_dedup=True,
                    )
                )

            if batch_items:
                outcomes = archive.ingest_events_batch(
                    batch_items,
                    owner="api.commit_private_source",
                )
                committed = [o["event"] for o in outcomes if o.get("event")]
                with archive.storage.write_lock(
                    owner="api.commit_private_source.rebuild",
                    domain="feed_archive",
                    ttl_seconds=60,
                    wait_timeout_seconds=15.0,
                ):
                    active_feed = archive.rebuild_active_feed()
                total_active = int(active_feed.get("total", len(active_feed.get("events") or [])))
            else:
                committed = []
                active_feed, _ = archive.load_active_feed(include_embeddings=False)
                total_active = int(active_feed.get("total", len(active_feed.get("events") or [])))

        return {
            "committed_count": len(committed),
            "discarded_count": discarded_count,
            "committed_events": committed,
            "total_active_30d": total_active,
            "llm_cost": cost_session.summarize(include_calls=True),
        }

    return router
