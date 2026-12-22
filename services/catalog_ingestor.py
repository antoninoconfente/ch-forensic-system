"""Ingesta ágil de catálogos PDF: pre-diagnóstico 0 tokens + indexación streaming híbrida."""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path

import fitz
from google.genai import types

from database.client import (
    _embedding_genai_client,
    create_reference_catalog,
    download_catalog_pdf_from_storage,
    generate_text_embedding,
    get_reference_catalog,
    mark_matching_gap_covered,
    replace_catalog_chunks,
    update_reference_catalog_status,
    upload_catalog_pdf_to_storage,
)

MAX_CATALOG_PDF_MB = 50
MIN_NATIVE_CHARS_PER_PAGE = 60
CHUNK_MAX_CHARS = 1400
CHUNK_OVERLAP = 150
CATALOG_OCR_MODEL = os.getenv("CATALOG_OCR_MODEL", "gemini-2.5-flash")
_EMBEDDING_DIM = 768


def _clean_page_text(raw: str) -> str:
    lines = [line.strip() for line in str(raw or "").splitlines()]
    paragraphs = [line for line in lines if line]
    folded = "\n".join(paragraphs)
    collapsed = re.sub(r"[ \t]+", " ", folded)
    return collapsed.strip()


def inspect_pdf_stream(local_pdf_path: str) -> dict:
    native_pages = 0
    scan_pages = 0
    page_count = 0
    with fitz.open(local_pdf_path) as doc:
        page_count = doc.page_count
        for page in doc:
            clean = _clean_page_text(page.get_text("text") or "")
            if len(clean) >= MIN_NATIVE_CHARS_PER_PAGE:
                native_pages += 1
            else:
                scan_pages += 1

    if page_count == 0:
        ocr_mode = "pending"
        quality_summary = "0 págs · archivo vacío o ilegible"
    elif scan_pages == 0:
        ocr_mode = "native_text"
        quality_summary = (
            f"{page_count} págs · texto nativo (0 tokens al aprobar)"
        )
    elif native_pages == 0:
        ocr_mode = "vision_ocr"
        quality_summary = (
            f"{page_count} págs · escaneo sin texto (usará OCR Gemini Flash al aprobar)"
        )
    else:
        ocr_mode = "hybrid"
        quality_summary = (
            f"{page_count} págs · {native_pages} texto nativo (0 tokens), "
            f"{scan_pages} escaneadas (OCR Gemini Flash al aprobar)"
        )

    return {
        "page_count": page_count,
        "native_pages": native_pages,
        "scan_pages": scan_pages,
        "ocr_mode": ocr_mode,
        "quality_summary": quality_summary,
    }


def _looks_like_section_title(line: str) -> bool:
    text = str(line or "").strip()
    if not text or len(text) > 90:
        return False
    if len(text.split()) > 14:
        return False
    return True


def chunk_page_text(
    text: str,
    *,
    page_number: int,
    max_chars: int = CHUNK_MAX_CHARS,
    overlap: int = CHUNK_OVERLAP,
) -> list[dict]:
    cleaned = _clean_page_text(text)
    if not cleaned:
        return []

    lines = cleaned.split("\n")
    section_title: str | None = None
    body_lines = list(lines)
    if lines and _looks_like_section_title(lines[0]):
        section_title = lines[0].strip()
        body_lines = lines[1:]
    body = "\n".join(body_lines).strip() or cleaned

    if len(body) <= max_chars:
        return [
            {
                "page_number": page_number,
                "section_title": section_title,
                "content_text": body,
            }
        ]

    chunks: list[dict] = []
    start = 0
    length = len(body)
    step = max(1, max_chars - max(0, overlap))
    while start < length:
        end = min(length, start + max_chars)
        if end < length:
            slice_text = body[start:end]
            break_at = max(slice_text.rfind("\n\n"), slice_text.rfind(" "))
            if break_at > int(max_chars * 0.5):
                end = start + break_at
        piece = body[start:end].strip()
        if piece:
            chunks.append(
                {
                    "page_number": page_number,
                    "section_title": section_title,
                    "content_text": piece,
                }
            )
        if end >= length:
            break
        start = max(0, end - overlap)
    return chunks


def _ocr_page_with_gemini_flash(
    page_png_bytes: bytes,
    *,
    page_number: int,
    catalog_title: str,
) -> str:
    if not page_png_bytes:
        return ""
    client = _embedding_genai_client()
    if client is None:
        try:
            from google import genai

            client = genai.Client()
        except Exception as exc:
            print(f"[CATALOG_OCR] Cliente GenAI no disponible p.{page_number}: {exc}", flush=True)
            return ""
    prompt = (
        f"Catálogo: {catalog_title or 'referencia'}\n"
        f"Página {page_number}.\n"
        "Transcribe fielmente todo el texto visible: nombres de modelos, referencias, "
        "números de patente, medidas, materiales y fechas. "
        "Si hay una ilustración de pieza con pie de foto, añade en una línea una descripción breve. "
        "Prohibido inventar datos no visibles."
    )
    try:
        response = client.models.generate_content(
            model=CATALOG_OCR_MODEL,
            contents=[
                types.Part.from_bytes(data=page_png_bytes, mime_type="image/png"),
                prompt,
            ],
        )
        text = str(getattr(response, "text", None) or "").strip()
        if not text and getattr(response, "candidates", None):
            parts = response.candidates[0].content.parts  # type: ignore[index]
            text = "".join(str(getattr(part, "text", "") or "") for part in parts).strip()
        return text
    except Exception as exc:
        print(f"[CATALOG_OCR] Fallo OCR p.{page_number}: {exc}", flush=True)
        return ""


def _validate_pdf_bytes(pdf_bytes: bytes) -> None:
    if not pdf_bytes:
        raise ValueError("El PDF está vacío.")
    head = pdf_bytes[:1024]
    if b"%PDF" not in head and not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("El archivo no parece un PDF válido.")
    max_bytes = MAX_CATALOG_PDF_MB * 1024 * 1024
    if len(pdf_bytes) > max_bytes:
        raise ValueError(f"El PDF supera el límite de {MAX_CATALOG_PDF_MB} MB.")


def ingest_manual_pdf_to_quarantine(
    pdf_bytes: bytes,
    *,
    filename: str,
    brand: str,
    category: str,
    title: str,
    publication_year: int | None = None,
    source_url: str | None = None,
) -> dict:
    _validate_pdf_bytes(pdf_bytes)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            handle.write(pdf_bytes)
            handle.flush()
            tmp_path = handle.name
        diag = inspect_pdf_stream(tmp_path)
        catalog_id = f"cat_{uuid.uuid4().hex[:12]}"
        storage_ref = upload_catalog_pdf_to_storage(tmp_path, catalog_id)
        catalog = create_reference_catalog(
            catalog_id=catalog_id,
            brand=brand,
            category=category,
            title=title or filename or "Catálogo",
            publication_year=publication_year,
            source_provider="manual_upload",
            source_url=source_url,
            storage_ref=storage_ref,
            page_count=int(diag.get("page_count") or 0),
            ocr_mode=str(diag.get("ocr_mode") or "pending"),
            quality_summary=str(diag.get("quality_summary") or ""),
            status="quarantine",
        )
        if catalog is None:
            raise RuntimeError("No se pudo crear el registro del catálogo en bóveda.")
        return {**catalog, **diag, "filename": filename}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def approve_and_index_catalog(
    catalog_id: str,
    *,
    reviewed_by: str | None = None,
) -> dict:
    catalog = get_reference_catalog(catalog_id)
    if not catalog:
        raise ValueError(f"Catálogo no encontrado: {catalog_id}")
    storage_ref = str(catalog.get("storage_ref") or "").strip()
    if not storage_ref:
        raise ValueError("El catálogo no tiene storage_ref en Supabase Storage.")

    tmp_path: str | None = None
    native_pages = 0
    ocr_pages = 0
    chunk_records: list[dict] = []
    total_pages = 0
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            tmp_path = handle.name
        download_catalog_pdf_from_storage(storage_ref, tmp_path)

        with fitz.open(tmp_path) as doc:
            total_pages = doc.page_count
            for index, page in enumerate(doc, start=1):
                native_raw = page.get_text("text") or ""
                native_clean = _clean_page_text(native_raw)
                if len(native_clean) >= MIN_NATIVE_CHARS_PER_PAGE:
                    page_text = native_clean
                    native_pages += 1
                else:
                    pix = page.get_pixmap(dpi=150)
                    png_bytes = pix.tobytes("png")
                    del pix
                    page_text = _ocr_page_with_gemini_flash(
                        png_bytes,
                        page_number=index,
                        catalog_title=str(catalog.get("title") or ""),
                    )
                    ocr_pages += 1
                for chunk in chunk_page_text(page_text, page_number=index):
                    embed_text = (
                        f"{catalog.get('title') or 'Catálogo'} | p.{chunk['page_number']} | "
                        f"{chunk['content_text']}"
                    )
                    vector = generate_text_embedding(embed_text)
                    if len(vector) != _EMBEDDING_DIM:
                        continue
                    chunk_records.append(
                        {
                            "page_number": chunk["page_number"],
                            "section_title": chunk.get("section_title"),
                            "content_text": chunk["content_text"],
                            "embedding": vector,
                        }
                    )

        if not chunk_records:
            raise RuntimeError("No se pudo extraer texto indexable del PDF")

        inserted = replace_catalog_chunks(catalog_id, chunk_records)
        if inserted <= 0:
            raise RuntimeError("No se insertaron fragmentos vectoriales del catálogo")

        update_reference_catalog_status(
            catalog_id,
            "approved",
            reviewed_by=reviewed_by,
        )
        gap_covered = mark_matching_gap_covered(
            str(catalog.get("brand_norm") or ""),
            str(catalog.get("category_norm") or ""),
        )
        return {
            "catalog_id": catalog_id,
            "pages_processed": total_pages,
            "native_pages": native_pages,
            "ocr_pages": ocr_pages,
            "chunks_indexed": inserted,
            "gap_covered": gap_covered,
        }
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass