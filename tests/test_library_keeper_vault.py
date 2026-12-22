"""Fase B.1: bóveda documental, radar de lagunas y gancho en resolve_documentary_references."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from database.client import normalize_vault_key
from database.models import Base, CatalogChunk, DocumentaryGap, ReferenceCatalog

from agents.documentary_search import (
    _extract_gap_identity,
    resolve_documentary_references,
)
from tests.test_documentary_search import _base_forensic


def test_normalize_vault_key_strips_accents_and_collapses():
    assert normalize_vault_key("  Dünhill  ") == "dunhill"
    assert normalize_vault_key("MÁRQUES   DE   LIMOGES") == "marques de limoges"
    assert normalize_vault_key("", fallback="general") == "general"
    assert normalize_vault_key("---", fallback="sin_marca") == "sin_marca"


def test_extract_gap_identity_reads_brand_from_key_attributes():
    forensic = _base_forensic(
        suggested_title="Encendedor Rollagas",
        category_name="Encendedores",
        key_attributes={"maker": "Dunhill"},
    )
    brand, category, title = _extract_gap_identity(forensic)
    assert brand == "Dunhill"
    assert category == "Encendedores"
    assert title == "Encendedor Rollagas"


def test_extract_gap_identity_fallback_when_brand_missing():
    forensic = _base_forensic(
        key_attributes={"material": "Plata"},
        category_name="",
        taxonomy_key="metalwork_silver",
    )
    brand, category, title = _extract_gap_identity(forensic)
    assert brand == "Sin marca identificada"
    assert category == "metalwork_silver"


def test_vault_orm_tables_and_constraints():
    names = set(Base.metadata.tables.keys())
    assert "documentary_gaps" in names
    assert "reference_catalogs" in names
    assert "catalog_chunks" in names

    gap_table = DocumentaryGap.__table__
    assert any(
        getattr(constraint, "name", None) == "uq_documentary_gaps_brand_category"
        for constraint in gap_table.constraints
    )

    chunk_fks = list(CatalogChunk.__table__.c.catalog_id.foreign_keys)
    assert chunk_fks
    assert chunk_fks[0].ondelete == "CASCADE"


def test_resolve_negative_search_records_documentary_gap():
    forensic = _base_forensic(key_attributes={"maker": "Raynaud"})
    live = [
        {
            "url": "https://example.com/guide",
            "title": "Generic",
            "snippet": "sn",
            "source_name": "example.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "example.com",
            "key": "https://example.com/guide",
            "fetch_status": "ok",
            "excerpt": "Generic guide only.",
        }
    ]
    recorded: dict = {}

    def _fake_record(brand, category, *, case_id=None, sample_title=None):
        recorded.update(
            {
                "brand": brand,
                "category": category,
                "case_id": case_id,
                "sample_title": sample_title,
                "hit_count": 2,
            }
        )
        return {"hit_count": 2}

    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(live, [], 1),
        ),
        patch("agents.documentary_search._enrich_with_excerpts", return_value=live),
        patch(
            "agents.documentary_search._judge_documentary_candidates",
            return_value=([], ["[DOC_REF] REJECT all"]),
        ),
        patch(
            "database.client.record_documentary_gap",
            side_effect=_fake_record,
        ),
    ):
        refs, traces, summary = resolve_documentary_references(
            forensic,
            case_id="EXP-GAP-001",
            client=MagicMock(),
        )
    assert refs == []
    assert "negativa" in summary.casefold()
    assert recorded.get("case_id") == "EXP-GAP-001"
    assert recorded.get("brand") == "Raynaud"
    assert any("Laguna registrada en radar" in line for line in traces)


def test_resolve_negative_search_survives_gap_db_failure():
    forensic = _base_forensic()
    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=([], [], 0),
        ),
        patch("agents.documentary_search._enrich_with_excerpts", return_value=[]),
        patch(
            "agents.documentary_search._judge_documentary_candidates",
            return_value=([], []),
        ),
        patch(
            "database.client.record_documentary_gap",
            side_effect=RuntimeError("db down"),
        ),
    ):
        refs, traces, summary = resolve_documentary_references(forensic, client=MagicMock())
    assert refs == []
    assert isinstance(summary, str)
    assert "negativa" in summary.casefold()