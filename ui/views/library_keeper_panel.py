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
from services.catalog_ingestor import (
    MAX_CATALOG_PDF_MB,
    approve_and_index_catalog,
    ingest_manual_pdf_to_quarantine,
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


async def _extract_pdf_upload_bytes(event) -> tuple[str, bytes]:
    """Misma convención de bytes que app._extract_upload_bytes, aceptando solo PDF."""
    raw_name = getattr(event, "name", None)
    if not raw_name and hasattr(event, "file"):
        raw_name = getattr(event.file, "name", "catalog.pdf")
    raw_name = str(raw_name or "catalog.pdf")

    if hasattr(event, "content") and event.content is not None:
        data = event.content.read()
        if hasattr(data, "__await__"):
            data = await data
    elif hasattr(event, "file") and event.file is not None:
        read_res = event.file.read()
        data = await read_res if hasattr(read_res, "__await__") else read_res
    else:
        data = b""

    return raw_name, bytes(data or b"")


def render_library_keeper_section() -> None:
    if not is_master():
        return

    ui_state: dict = {
        "gap_filter": "open",
        "catalog_filter": "all",
    }
    pending_delete: dict = {"catalog_id": "", "title": ""}
    upload_form: dict = {
        "brand": "",
        "category": "",
        "title": "",
        "year": "",
        "source_url": "",
        "pdf_bytes": b"",
        "pdf_name": "",
    }

    with ui.dialog() as upload_pdf_dialog, ui.card().classes(
        f"{_CH_CARD} p-6 gap-4 min-w-[360px] max-w-xl w-full"
    ):
        ui.html("<span class='micro-coord'>INGESTA MANUAL PDF → CUARENTENA</span>")
        upload_brand = ui.input(label="Marca").classes("w-full border border-[#141413]")
        upload_category = ui.input(label="Categoría").classes("w-full border border-[#141413]")
        upload_title = ui.input(label="Título del catálogo").classes("w-full border border-[#141413]")
        upload_year = ui.input(label="Año de publicación (opcional)").classes(
            "w-full border border-[#141413]"
        )
        upload_source = ui.input(label="URL de origen (opcional)").classes(
            "w-full border border-[#141413]"
        )
        upload_file_label = ui.label("Ningún PDF seleccionado").classes(
            f"text-xs font-sans {_CH_MUTED}"
        )

        async def handle_pdf_upload(event) -> None:
            name, data = await _extract_pdf_upload_bytes(event)
            if not data:
                ui.notify("No se leyeron bytes del PDF", type="warning")
                return
            if len(data) > MAX_CATALOG_PDF_MB * 1024 * 1024:
                ui.notify(f"Máximo {MAX_CATALOG_PDF_MB} MB por catálogo", type="negative")
                return
            upload_form["pdf_bytes"] = data
            upload_form["pdf_name"] = name
            size_mb = len(data) / (1024 * 1024)
            upload_file_label.text = f"{name} · {size_mb:.2f} MB"

        ui.upload(
            label=f"SELECCIONAR PDF (máx. {MAX_CATALOG_PDF_MB} MB)",
            auto_upload=True,
            on_upload=handle_pdf_upload,
        ).props("accept=.pdf flat").classes("w-full editorial-uploader")

        def _reset_upload_dialog() -> None:
            upload_form.update(
                {
                    "brand": "",
                    "category": "",
                    "title": "",
                    "year": "",
                    "source_url": "",
                    "pdf_bytes": b"",
                    "pdf_name": "",
                }
            )
            upload_brand.value = ""
            upload_category.value = ""
            upload_title.value = ""
            upload_year.value = ""
            upload_source.value = ""
            upload_file_label.text = "Ningún PDF seleccionado"

        def open_upload_dialog(
            *,
            brand: str = "",
            category: str = "",
            title: str = "",
        ) -> None:
            upload_brand.value = brand
            upload_category.value = category
            upload_title.value = title
            upload_year.value = ""
            upload_source.value = ""
            upload_form["brand"] = brand
            upload_form["category"] = category
            upload_form["title"] = title
            upload_form["pdf_bytes"] = b""
            upload_form["pdf_name"] = ""
            upload_file_label.text = "Ningún PDF seleccionado"
            upload_pdf_dialog.open()

        async def submit_upload_to_quarantine() -> None:
            brand = (upload_brand.value or "").strip()
            category = (upload_category.value or "").strip()
            title = (upload_title.value or "").strip()
            pdf_bytes = upload_form.get("pdf_bytes") or b""
            if not brand or not category or not title:
                ui.notify("Marca, categoría y título son obligatorios", type="warning")
                return
            if not pdf_bytes:
                ui.notify("Seleccione un archivo PDF", type="warning")
                return
            year_raw = (upload_year.value or "").strip()
            pub_year: int | None = None
            if year_raw:
                try:
                    pub_year = int(year_raw)
                except ValueError:
                    ui.notify("Año de publicación inválido", type="warning")
                    return
            source_url = (upload_source.value or "").strip() or None
            filename = str(upload_form.get("pdf_name") or "catalogo.pdf")
            try:
                result = await run.io_bound(
                    ingest_manual_pdf_to_quarantine,
                    pdf_bytes,
                    filename=filename,
                    brand=brand,
                    category=category,
                    title=title,
                    publication_year=pub_year,
                    source_url=source_url,
                )
            except (ValueError, RuntimeError) as exc:
                ui.notify(str(exc), type="negative")
                return
            except Exception as exc:
                ui.notify(f"Error en ingesta: {exc}", type="negative")
                return
            summary = str(result.get("quality_summary") or "PDF en cuarentena")
            ui.notify(summary, type="positive", timeout=8000)
            _reset_upload_dialog()
            upload_pdf_dialog.close()
            keeper_panel.refresh()

        with ui.row().classes("w-full justify-end gap-3 pt-2"):
            editorial_button("CANCELAR", on_click=upload_pdf_dialog.close, small=True)
            editorial_button(
                "SUBIR A CUARENTENA (0 TOKENS)",
                on_click=submit_upload_to_quarantine,
                small=True,
            )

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
            with ui.row().classes("gap-2 items-center"):
                editorial_button("+ SUBIR PDF", on_click=lambda: open_upload_dialog(), small=True)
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
                                display_brand = str(gap.get("display_brand") or "")
                                display_category = str(gap.get("display_category") or "")
                                suggested_title = (
                                    f"Catálogo {display_brand} — {display_category}".strip(" —")
                                )

                                def prefill_upload(
                                    brand: str = display_brand,
                                    category: str = display_category,
                                    title: str = suggested_title,
                                ) -> None:
                                    open_upload_dialog(brand=brand, category=category, title=title)

                                editorial_button(
                                    "SUBIR PDF",
                                    on_click=prefill_upload,
                                    small=True,
                                )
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
                "Ingesta manual de PDF activa desde esta consola (pre-diagnóstico 0 tokens → cuarentena). "
                "El agente automático <em>Library Keeper</em> (Fase B.3) ampliará la captura sobre "
                "estas lagunas.</p>"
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

                        storage_ref = str(catalog.get("storage_ref") or "").strip()
                        needs_index = bool(storage_ref) and (
                            chunks == 0 or cat_status == "quarantine"
                        )

                        async def approve_catalog(catalog_id: str = cid) -> None:
                            if needs_index:
                                ui.notify(
                                    "Indexando catálogo en pgvector (streaming)…",
                                    type="info",
                                    timeout=4000,
                                )
                                try:
                                    result = await run.io_bound(
                                        approve_and_index_catalog,
                                        catalog_id,
                                        reviewed_by=session_email,
                                    )
                                except (ValueError, RuntimeError) as exc:
                                    ui.notify(str(exc), type="negative")
                                    return
                                except Exception as exc:
                                    ui.notify(f"Error al indexar: {exc}", type="negative")
                                    return
                                ui.notify(
                                    "Indexado: "
                                    f"{result.get('pages_processed', 0)} págs · "
                                    f"{result.get('chunks_indexed', 0)} chunks · "
                                    f"OCR Flash: {result.get('ocr_pages', 0)}",
                                    type="positive",
                                    timeout=9000,
                                )
                                keeper_panel.refresh()
                                return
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
                            with ui.column().classes("gap-0"):
                                ui.label(str(catalog.get("title") or "—")).classes("text-xs break-all")
                                qsum = str(catalog.get("quality_summary") or "").strip()
                                if qsum:
                                    ui.html(
                                        f"<span class='text-[11px] font-sans {_CH_MUTED}'>"
                                        f"{html.escape(qsum)}</span>"
                                    )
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
                                    approve_label = (
                                        "APROBAR E INDEXAR" if needs_index else "APROBAR"
                                    )
                                    editorial_button(
                                        approve_label,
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