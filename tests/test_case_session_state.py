"""Tests de aislamiento de estado de sesión por expediente."""

from __future__ import annotations

from pathlib import Path

from utils.case_session_state import (
    clear_case_dictamen_override,
    get_case_dictamen_override,
    is_case_processing,
    resolve_target_case_metadata,
    set_case_dictamen_override,
    set_case_processing,
)


def test_dictamen_override_isolated_per_case_id_f987_vs_571e():
    state: dict = {}
    set_case_dictamen_override(state, "EXP-CH-F987", "Dictamen candelabros Iittala")
    assert get_case_dictamen_override(state, "EXP-CH-F987") == "Dictamen candelabros Iittala"
    assert get_case_dictamen_override(state, "EXP-CH-571E") == ""
    assert "last_dictamen" not in state


def test_case_processing_per_case_id():
    state: dict = {}
    set_case_processing(state, "EXP-CH-F987", True)
    assert is_case_processing(state, "EXP-CH-F987") is True
    assert is_case_processing(state, "EXP-CH-571E") is False
    set_case_processing(state, "EXP-CH-F987", False)
    assert is_case_processing(state, "EXP-CH-F987") is False
    assert "detail_rfi_processing" not in state


def test_clear_case_dictamen_override_only_one_case():
    state: dict = {
        "dictamen_overrides": {
            "EXP-CH-F987": "A",
            "EXP-CH-571E": "B",
        }
    }
    clear_case_dictamen_override(state, "EXP-CH-F987")
    assert get_case_dictamen_override(state, "EXP-CH-F987") == ""
    assert get_case_dictamen_override(state, "EXP-CH-571E") == "B"


def test_resolve_target_missing_returns_none_no_silent_fallback():
    items = [
        {"case_id": "EXP-CH-F987", "dictamen_text": "otro"},
        {"case_id": "EXP-CH-AAA", "dictamen_text": "aaa"},
    ]

    def _view(_cid: str) -> dict:
        return {}

    result = resolve_target_case_metadata(
        "EXP-CH-571E",
        view_model_loader=_view,
        cloud_items_loader=lambda: items,
        cloud_metadata_loader=lambda _c: {},
    )
    assert result is None


def test_resolve_target_matches_cloud_item():
    items = [
        {"case_id": "EXP-CH-571E", "dictamen_text": "botella", "evidence_urls": []},
        {"case_id": "EXP-CH-F987", "dictamen_text": "candelabro"},
    ]

    def _view(_cid: str) -> dict:
        return {}

    def _meta(cid: str) -> dict:
        return {"case_id": cid, "dictamen_text": "botella persistida"}

    result = resolve_target_case_metadata(
        "EXP-CH-571E",
        view_model_loader=_view,
        cloud_items_loader=lambda: items,
        cloud_metadata_loader=_meta,
    )
    assert result is not None
    assert result["case_id"] == "EXP-CH-571E"
    assert result["dictamen_text"] == "botella persistida"


def test_resolve_target_empty_id_returns_none():
    assert (
        resolve_target_case_metadata(
            None,
            view_model_loader=lambda _c: {},
            cloud_items_loader=list,
            cloud_metadata_loader=lambda _c: {},
        )
        is None
    )
    assert (
        resolve_target_case_metadata(
            "",
            view_model_loader=lambda _c: {},
            cloud_items_loader=list,
            cloud_metadata_loader=lambda _c: {},
        )
        is None
    )


def test_app_py_no_legacy_session_keys():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app.py").read_text(encoding="utf-8")
    assert "last_dictamen" not in source
    assert "detail_rfi_processing" not in source