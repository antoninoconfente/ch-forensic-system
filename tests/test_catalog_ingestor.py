"""Fase B.2: pre-diagnóstico PDF, troceado e indexación híbrida."""

from __future__ import annotations

import os
import tempfile
from unittest.mock import MagicMock, patch

import fitz

from services.catalog_ingestor import (
    CHUNK_MAX_CHARS,
    CHUNK_OVERLAP,
    MIN_NATIVE_CHARS_PER_PAGE,
    approve_and_index_catalog,
    chunk_page_text,
    inspect_pdf_stream,
)


def _hybrid_sample_pdf() -> str:
    path = tempfile.mktemp(suffix=".pdf")
    doc = fitz.open()
    page1 = doc.new_page()
    native_line = "Modelo REF-12 " + ("patent mark catalog " * 8)
    assert len(native_line) >= MIN_NATIVE_CHARS_PER_PAGE
    page1.insert_text((72, 72), native_line)
    doc.new_page()
    doc.save(path)
    doc.close()
    return path


def test_inspect_pdf_stream_hybrid_pdf():
    pdf_path = _hybrid_sample_pdf()
    try:
        diag = inspect_pdf_stream(pdf_path)
    finally:
        os.unlink(pdf_path)
    assert diag["page_count"] == 2
    assert diag["native_pages"] == 1
    assert diag["scan_pages"] == 1
    assert diag["ocr_mode"] == "hybrid"
    assert "OCR" in diag["quality_summary"] or "Gemini" in diag["quality_summary"]


def test_chunk_page_text_respects_max_chars_and_overlap():
    paragraph = " ".join(["referencia"] * 400)
    chunks = chunk_page_text(
        paragraph,
        page_number=3,
        max_chars=CHUNK_MAX_CHARS,
        overlap=CHUNK_OVERLAP,
    )
    assert chunks
    assert all(item["page_number"] == 3 for item in chunks)
    assert all(len(item["content_text"]) <= CHUNK_MAX_CHARS for item in chunks)
    if len(chunks) >= 2:
        tail = chunks[0]["content_text"][-CHUNK_OVERLAP:]
        assert tail[:20] in chunks[1]["content_text"]


def test_approve_and_index_catalog_native_without_ocr_on_page_one():
    pdf_path = _hybrid_sample_pdf()
    fake_vector = [0.01] * 768
    ocr_calls: list[int] = []
    unlinked: list[str] = []

    catalog = {
        "id": "cat_test001",
        "title": "Catálogo Test",
        "brand_norm": "dunhill",
        "category_norm": "encendedores",
        "storage_ref": "reference_catalogs/cat_test001.pdf",
    }

    def _fake_download(storage_ref: str, dest_path: str) -> str:
        import shutil

        shutil.copy(pdf_path, dest_path)
        return dest_path

    def _fake_ocr(page_png_bytes: bytes, *, page_number: int, catalog_title: str) -> str:
        ocr_calls.append(page_number)
        return f"OCR page {page_number} transcribed text " + ("detail " * 20)

    original_unlink = os.unlink

    def _track_unlink(path: str) -> None:
        unlinked.append(path)
        if os.path.exists(path):
            original_unlink(path)

    with (
        patch("services.catalog_ingestor.get_reference_catalog", return_value=catalog),
        patch("services.catalog_ingestor.download_catalog_pdf_from_storage", side_effect=_fake_download),
        patch("services.catalog_ingestor._ocr_page_with_gemini_flash", side_effect=_fake_ocr),
        patch(
            "services.catalog_ingestor.generate_text_embedding",
            return_value=fake_vector,
        ),
        patch("services.catalog_ingestor.replace_catalog_chunks", return_value=3) as mock_replace,
        patch(
            "services.catalog_ingestor.update_reference_catalog_status",
            return_value=True,
        ) as mock_approve,
        patch(
            "services.catalog_ingestor.mark_matching_gap_covered",
            return_value=True,
        ) as mock_gap,
        patch("services.catalog_ingestor.os.unlink", side_effect=_track_unlink),
    ):
        result = approve_and_index_catalog("cat_test001", reviewed_by="master@test.local")

    os.unlink(pdf_path)
    assert ocr_calls == [2]
    assert result["chunks_indexed"] == 3
    assert result["gap_covered"] is True
    assert result["ocr_pages"] == 1
    assert result["native_pages"] == 1
    mock_replace.assert_called_once()
    mock_approve.assert_called_once()
    mock_gap.assert_called_once_with("dunhill", "encendedores")
    assert unlinked, "El PDF temporal debe eliminarse al finalizar"