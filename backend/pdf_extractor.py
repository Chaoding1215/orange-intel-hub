"""PDF document detection and structured Markdown text extraction (official/regulatory/earnings PDFs)."""

from __future__ import annotations

import io
import logging
import re
from typing import Any
from urllib.parse import urlparse

from pypdf import PdfReader

logger = logging.getLogger(__name__)


def is_pdf_url(url: str) -> bool:
    if not url:
        return False
    path = urlparse(url.strip()).path.lower()
    return path.endswith(".pdf") or ".pdf/" in path


def is_pdf_response(url: str, content_type: str = "", raw_bytes: bytes = b"") -> bool:
    ct = (content_type or "").lower()
    if "application/pdf" in ct or "application/x-pdf" in ct:
        return True
    if raw_bytes[:5] == b"%PDF-":
        return True
    return is_pdf_url(url)


def _clean_pdf_page_text(raw: str) -> str:
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    # Fix hyphenated line-breaks common in PDFs
    text = re.sub(r"([A-Za-zÀ-ÿ])-\n([A-Za-zÀ-ÿ])", r"\1\2", text)
    # Collapse excessive spaces inside lines while keeping paragraph breaks
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in text.split("\n")]
    # Drop isolated page numbers (e.g., "12" or "Page 3 / 20")
    cleaned_lines = [
        ln
        for ln in lines
        if ln and not re.match(r"^(?:page\s*)?\d+(?:\s*/\s*\d+)?$", ln, flags=re.IGNORECASE)
    ]
    joined = "\n".join(cleaned_lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def extract_pdf_bytes(
    pdf_bytes: bytes,
    *,
    max_pages: int = 35,
    max_chars: int = 45000,
) -> dict[str, Any]:
    """Extract clean page-delimited Markdown text & metadata from PDF bytes."""
    if not pdf_bytes:
        return {"text": "", "page_count": 0, "extracted_pages": 0, "title": "", "is_pdf": False}

    reader = PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    meta_title = ""
    try:
        if reader.metadata and reader.metadata.title:
            meta_title = str(reader.metadata.title).strip()
    except Exception:
        pass

    pages_md: list[str] = []
    acc_chars = 0
    extracted_pages = 0

    for idx, page in enumerate(reader.pages[:max_pages], start=1):
        try:
            raw_page = page.extract_text() or ""
        except Exception as exc:
            logger.debug("PDF page %d extract_text failed: %s", idx, exc)
            continue
        cleaned = _clean_pdf_page_text(raw_page)
        if not cleaned:
            continue
        section = f"### PDF 第 {idx} 页\n\n{cleaned}"
        if acc_chars + len(section) > max_chars:
            remaining = max(0, max_chars - acc_chars)
            if remaining > 200:
                pages_md.append(section[:remaining] + "\n\n*(...后续页已截断，完整内容请查阅原始 PDF 链接)*")
                extracted_pages += 1
            break
        pages_md.append(section)
        acc_chars += len(section)
        extracted_pages += 1

    return {
        "text": "\n\n".join(pages_md).strip(),
        "page_count": total_pages,
        "extracted_pages": extracted_pages,
        "title": meta_title,
        "is_pdf": True,
    }
