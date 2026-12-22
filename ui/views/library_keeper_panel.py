"""Library Keeper v1 — Bóveda documental y radar de lagunas (Master Control)."""

from __future__ import annotations

import html

from nicegui import app, run, ui

from auth.supabase_auth import is_master
from database.client import (
    delete_reference_catalog,
    get_library_keeper_summary,
    list_documentary_gaps,
    list_reference_catalogs,
    update_documentary_gap_status,
    update_reference_catalog_status,
)
from ui.theme import editorial_button

_CH_CARD = "w-full border border-[#e3dec3] bg-white rounded-none shadow-none"
_CH_RULE = "border-[#e3dec3]"
_CH_INK = "text-[#141413]"
_CH_MUTED = "text-[#625E57]"

_GAP_ROW_GRID = (
    "w-full grid grid-cols-1 lg:grid-cols-7 gap-2 items-center py-2 "
    f"border-b {_CH_RULE} font-sans text-sm"
)
_CATALOG_ROW_GRID = (
    "w-full grid grid-cols-1 xl:grid-cols-8 gap-2 items-center py-2 "
    f"border-b {_CH_RULE} font-sans text-sm"
)

_GAP_STATUS_OPTIONS = {
    "open": "Abiertas",
    "covered": "Cubiertas",
    "dismissed": "Descartadas",
    "all": "Todas",
}
_CATALOG_STATUS_OPTIONS = {
    "all": "Todos",
    "quarantine": "Cuarentena",
    "approved": "Aprobados",
    "rejected": "Rechazados",
}


def render_library_keeper_section() -> None:
    if not is_master():
        return

    ui_state: dict = {
        "gap_filter": "open",
        "catalog_filter": "all",
    }
    pending_delete: dict = {"catalog_id": "", "title": ""}

    with ui.dialog() as delete_catalog_dialog, ui.card().classes(f"{_CH_CARD} p-6 gap-4 min-w-[320px] max-w-lg"):
        delete_catalog_prompt = ui.label("").classes("text-sm font-sans")
        ui.html(
            f"<p class='text-xs {_CH_MUTED} m-0'>"
            "Se eliminarán también todos los fragmentos vectoriales asociados (pgvector).</p>"
        )

        async def confirm_delete_catalog() -> None:
            cid = pending_delete.get("catalog_id") or ""
            ok = await run.io_bound(delete_reference_catalog, cid)
            if ok:
                ui.notify("Catálogo y vectores eliminados", type="positive")
                delete_catalog_dialog.close()
                keeper_panel.refresh()
            else:
                ui.notify("No se pudo eliminar el catálogo", type="negative")

        with ui.row().classes("w-full justify-end gap-3"):
            editorial_button("CANCELAR", on_click=delete_catalog_dialog.close, small=True)
            editorial_button("CONFIRMAR BORRADO", on_click=confirm_delete_catalog, small=True)

    @ui.refreshable
    def keeper_panel():
        session_email = (app.storage.user.get("auth_session") or {}).get("email") or ""
        summary = get_library_keeper_summary()

        with ui.row().classes("w-full justify-between items-end mt-8 border-b border-[#141413] pb-3"):
            with ui.column().classes("gap-1"):
                ui.html("<span class='micro-coord'>MC-02 // BÓVEDA DOCUMENTAL &amp; LIBRARY KEEPER</span>")
                ui.html(
                    f"<p class='m-0 text-sm font-sans {_CH_MUTED}'>"
                    "Radar de lagunas periciales y bandeja de cuarentena de catálogos.</p>"
                )
            editorial_button("ACTUALIZAR BÓVEDA", on_click=keeper_panel.refresh, small=True)

        ui.html("<span class='micro-coord mt-4'>INDICADORES BÓVEDA</span>")
        with ui.row().classes("w-full gap-4 flex-wrap"):
            kpi_specs = [
                ("LAGUNAS ABIERTAS", str(summary.get("open_gaps", 0))),
                ("EN CUARENTENA", str(summary.get("quarantine_catalogs", 0))),
                ("CATÁLOGOS APROBADOS", str(summary.get("approved_catalogs", 0))),
                ("FRAGMENTOS INDEXADOS", str(summary.get("total_chunks", 0))),
            ]
            for label, value in kpi_specs:
                with ui.card().classes(f"{_CH_CARD} p-4 min-w-[180px] flex-1 gap-1"):
                    ui.html(f"<span class='micro-coord {_CH_MUTED}'>{html.escape(label)}</span>")
                    ui.html(
                        f"<span class='text-xl md:text-2xl {_CH_INK} font-mono'>"
                        f"{html.escape(value)}</span>"
                    )
                    if label == "FRAGMENTOS INDEXADOS":
                        ui.html(f"<span class='text-[11px] {_CH_MUTED}'>pgvector · 768d</span>")

        ui.html("<span class='micro-coord mt-8'>RADAR DE LAGUNAS DOCUMENTALES</span>")
        with ui.card().classes(f"{_CH_CARD} p-5 gap-4"):
            gap_select = ui.select(
                _GAP_STATUS_OPTIONS,
                value=ui_state.get("gap_filter", "open"),
                label="Estado laguna",
            ).classes("min-w-[200px] border border-[#141413]")

            def _sync_gap_filter() -> None:
                ui_state["gap_filter"] = str(gap_select.value or "open")
                keeper_panel.refresh()

            gap_select.on("update:model-value", lambda _: _sync_gap_filter())

            gaps = list_documentary_gaps(
                status=str(ui_state.get("gap_filter") or "open"),
                limit=120,
            )
            if not gaps:
                ui.html(
                    f"<p class='micro-coord {_CH_MUTED} m-0 py-2'>Sin lagunas para el filtro actual.</p>"
                )
            else:
                with ui.column().classes("w-full gap-0"):
                    with ui.row().classes(f"{_GAP_ROW_GRID} border-b-2 border-[#141413] micro-coord"):
                        ui.label("MARCA")
                        ui.label("CATEGORÍA")
                        ui.label("IMPACTO")
                        ui.label("ÚLTIMO EXP.")
                        ui.label("MUESTRA")
                        ui.label("ESTADO")
                        ui.label("ACCIÓN")

                    for gap in gaps:
                        gid = str(gap.get("id") or "")
                        status = str(gap.get("status") or "open")

                        async def set_gap_status(
                            gap_id: str,
                            new_status: str,
                        ) -> None:
                            ok = await run.io_bound(update_documentary_gap_status, gap_id, new_status)
                            if ok:
                                ui.notify(f"Laguna → {new_status.upper()}", type="positive")
                                keeper_panel.refresh()
                            else:
                                ui.notify("No se pudo actualizar la laguna", type="negative")

                        with ui.row().classes(_GAP_ROW_GRID):
                            ui.label(str(gap.get("display_brand") or "—")).classes("text-xs break-all")
                            ui.label(str(gap.get("display_category") or "—")).classes("text-xs break-all")
                            ui.label(str(gap.get("hit_count") or 0)).classes("font-mono")
                            ui.label(str(gap.get("last_case_id") or "—")).classes(
                                "font-mono text-[11px] break-all"
                            )
                            ui.label(str(gap.get("sample_title") or "—")).classes(
                                "text-xs break-all line-clamp-2"
                            )
                            ui.label(status.upper()).classes("micro-coord")

                            with ui.row().classes("gap-1 flex-wrap"):
                                if status == "open":

                                    async def mark_covered(gap_id: str = gid) -> None:
                                        await set_gap_status(gap_id, "covered")

                                    async def dismiss_gap(gap_id: str = gid) -> None:
                                        await set_gap_status(gap_id, "dismissed")

                                    editorial_button(
                                        "MARCAR CUBIERTA",
                                        on_click=mark_covered,
                                        small=True,
                                    )
                                    editorial_button(
                                        "DESCARTAR",
                                        on_click=dismiss_gap,
                                        small=True,
                                    )
                                else:

                                    async def reopen_gap(gap_id: str = gid) -> None:
                                        await set_gap_status(gap_id, "open")

                                    editorial_button(
                                        "REABRIR",
                                        on_click=reopen_gap,
                                        small=True,
                                    )

            ui.html(
                f"<p class='text-xs font-sans {_CH_MUTED} m-0 pt-3 border-t {_CH_RULE}'>"
                "La ingesta manual de PDF (Fase B.2) y el agente de captura automática "
                "<em>Library Keeper</em> (Fase B.3) se conectarán directamente sobre estas lagunas.</p>"
            )

        ui.html("<span class='micro-coord mt-8'>BÓVEDA Y BANDEJA DE CUARENTENA</span>")
        with ui.card().classes(f"{_CH_CARD} p-5 gap-4"):
            catalog_select = ui.select(
                _CATALOG_STATUS_OPTIONS,
                value=ui_state.get("catalog_filter", "all"),
                label="Estado catálogo",
            ).classes("min-w-[200px] border border-[#141413]")

            def _sync_catalog_filter() -> None:
                ui_state["catalog_filter"] = str(catalog_select.value or "all")
                keeper_panel.refresh()

            catalog_select.on("update:model-value", lambda _: _sync_catalog_filter())

            catalogs = list_reference_catalogs(
                status=str(ui_state.get("catalog_filter") or "all"),
                limit=120,
            )
            if not catalogs:
                ui.html(
                    f"<p class='micro-coord {_CH_MUTED} m-0 py-2'>"
                    "Sin catálogos en bóveda (ingesta B.2 pendiente).</p>"
                )
            else:
                with ui.column().classes("w-full gap-0"):
                    with ui.row().classes(
                        f"{_CATALOG_ROW_GRID} border-b-2 border-[#141413] micro-coord"
                    ):
                        ui.label("TÍTULO")
                        ui.label("MARCA / CAT.")
                        ui.label("PROVEEDOR")
                        ui.label("PÁG. / CHUNKS")
                        ui.label("OCR")
                        ui.label("ESTADO")
                        ui.label("ACCIÓN")
                        ui.label("")

                    for catalog in catalogs:
                        cid = str(catalog.get("id") or "")
                        cat_status = str(catalog.get("status") or "quarantine")
                        pages = int(catalog.get("page_count") or 0)
                        chunks = int(catalog.get("chunk_count") or 0)

                        async def approve_catalog(catalog_id: str = cid) -> None:
                            ok = await run.io_bound(
                                update_reference_catalog_status,
                                catalog_id,
                                "approved",
                                reviewed_by=session_email,
                            )
                            if ok:
                                ui.notify("Catálogo aprobado", type="positive")
                                keeper_panel.refresh()
                            else:
                                ui.notify("No se pudo aprobar", type="negative")

                        async def reject_catalog(catalog_id: str = cid) -> None:
                            ok = await run.io_bound(
                                update_reference_catalog_status,
                                catalog_id,
                                "rejected",
                                reviewed_by=session_email,
                            )
                            if ok:
                                ui.notify("Catálogo rechazado", type="warning")
                                keeper_panel.refresh()
                            else:
                                ui.notify("No se pudo rechazar", type="negative")

                        def open_delete_catalog(
                            catalog_id: str = cid,
                            title: str = str(catalog.get("title") or ""),
                        ) -> None:
                            pending_delete["catalog_id"] = catalog_id
                            pending_delete["title"] = title
                            delete_catalog_prompt.text = (
                                f"¿Eliminar «{title}» y todos sus fragmentos vectoriales?"
                            )
                            delete_catalog_dialog.open()

                        with ui.row().classes(_CATALOG_ROW_GRID):
                            ui.label(str(catalog.get("title") or "—")).classes("text-xs break-all")
                            ui.label(
                                f"{catalog.get('brand_norm') or '—'} / "
                                f"{catalog.get('category_norm') or '—'}"
                            ).classes("font-mono text-[11px] break-all")
                            ui.label(str(catalog.get("source_provider") or "—")).classes(
                                "micro-coord"
                            )
                            ui.label(f"{pages} / {chunks}").classes("font-mono")
                            ui.label(str(catalog.get("ocr_mode") or "—")).classes("micro-coord")
                            ui.label(cat_status.upper()).classes("micro-coord")
                            with ui.row().classes("gap-1 flex-wrap"):
                                if cat_status != "approved":
                                    editorial_button(
                                        "APROBAR",
                                        on_click=approve_catalog,
                                        small=True,
                                    )
                                if cat_status != "rejected":
                                    editorial_button(
                                        "RECHAZAR",
                                        on_click=reject_catalog,
                                        small=True,
                                    )

                                def confirm_delete(
                                    catalog_id: str = cid,
                                    title: str = str(catalog.get("title") or ""),
                                ) -> None:
                                    open_delete_catalog(catalog_id, title)

                                editorial_button(
                                    "BORRAR",
                                    on_click=confirm_delete,
                                    small=True,
                                )
                            ui.label("")

    keeper_panel()