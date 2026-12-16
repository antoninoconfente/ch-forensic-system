"""Estado de sesión UI aislado por expediente (sin dependencias de NiceGUI)."""

from __future__ import annotations

from collections.abc import Callable


def set_case_dictamen_override(state: dict, case_id: str | None, dictamen_text: str | None) -> None:
    cid = str(case_id or "").strip()
    text = str(dictamen_text or "")
    if not cid or not text.strip():
        return
    overrides = state.setdefault("dictamen_overrides", {})
    if not isinstance(overrides, dict):
        overrides = {}
        state["dictamen_overrides"] = overrides
    overrides[cid] = text
    state.pop("last_dictamen", None)


def get_case_dictamen_override(state: dict, case_id: str | None) -> str:
    cid = str(case_id or "").strip()
    if not cid:
        return ""
    overrides = state.get("dictamen_overrides") or {}
    if not isinstance(overrides, dict):
        return ""
    return str(overrides.get(cid) or "")


def clear_case_dictamen_override(state: dict, case_id: str | None = None) -> None:
    if case_id is None:
        state["dictamen_overrides"] = {}
    else:
        cid = str(case_id or "").strip()
        if cid:
            overrides = state.get("dictamen_overrides") or {}
            if isinstance(overrides, dict):
                overrides.pop(cid, None)
                state["dictamen_overrides"] = overrides
    state.pop("last_dictamen", None)


def set_case_processing(state: dict, case_id: str | None, active: bool) -> None:
    cid = str(case_id or "").strip()
    if not cid:
        return
    processing = state.setdefault("processing_case_ids", set())
    if not isinstance(processing, set):
        processing = set(processing) if processing else set()
        state["processing_case_ids"] = processing
    if active:
        processing.add(cid)
    else:
        processing.discard(cid)
    state.pop("detail_rfi_processing", None)


def is_case_processing(state: dict, case_id: str | None) -> bool:
    cid = str(case_id or "").strip()
    if not cid:
        return False
    processing = state.get("processing_case_ids") or set()
    if not isinstance(processing, set):
        return False
    return cid in processing


def resolve_target_case_metadata(
    target_id: str | None,
    *,
    view_model_loader: Callable[[str], dict],
    cloud_items_loader: Callable[[], list],
    cloud_metadata_loader: Callable[[str], dict],
) -> dict | None:
    cid = str(target_id or "").strip()
    if not cid:
        return None

    meta = view_model_loader(cid)
    if isinstance(meta, dict) and meta:
        row_id = str(meta.get("case_id") or "").strip()
        if row_id and row_id != cid:
            return None
        return meta

    all_cases = cloud_items_loader() or []
    matched = None
    for item in all_cases:
        if not isinstance(item, dict):
            continue
        if str(item.get("case_id") or "").strip() == cid:
            matched = item
            break
    if matched is None:
        return None

    loaded = cloud_metadata_loader(cid)
    if isinstance(loaded, dict) and loaded:
        row_id = str(loaded.get("case_id") or "").strip()
        if row_id and row_id != cid:
            return None
        return loaded
    return matched