"""Master Control — consola FinOps, latencias, alertas y gobierno de usuarios (rol master)."""

from __future__ import annotations

import html
import json
from datetime import datetime

from nicegui import app, run, ui

from auth.supabase_auth import (
    admin_create_user,
    admin_delete_user,
    get_current_role,
    is_master,
    role_display_label,
    set_auth_flash,
    sign_out,
)
from database.client import (
    list_cases,
    list_finops_case_summaries,
    list_system_alerts,
    list_user_profiles,
    resolve_system_alert,
    update_user_role,
)
from ui.theme import EDITORIAL_CSS, editorial_button
from ui.views.library_keeper_panel import render_library_keeper_section

_USER_ROLE_OPTIONS = ["analyst", "viewer", "admin", "master"]

_CH_BG = "bg-[#f5f2e9]"
_CH_CARD = "w-full border border-[#e3dec3] bg-white rounded-none shadow-none"
_CH_RULE = "border-[#e3dec3]"
_CH_INK = "text-[#141413]"
_CH_MUTED = "text-[#625E57]"

_USER_ROW_GRID = (
    "w-full grid gap-3 items-center py-3 "
    f"border-b {_CH_RULE} "
    "grid-cols-1 "
    "xl:[grid-template-columns:minmax(180px,1.5fr)_92px_148px_96px_120px_128px_minmax(560px,2.6fr)]"
)
_MASTER_ROW_GRID = (
    "w-full grid grid-cols-1 lg:grid-cols-8 gap-2 items-center py-2 "
    f"border-b {_CH_RULE} font-sans text-sm"
)


def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso[:19] if iso else "—"


def _fmt_dt_short(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16] if iso else "—"


def _fmt_cost_usd(value: float | str | None) -> str:
    try:
        return f"${float(value or 0):.6f}"
    except (TypeError, ValueError):
        return "$0.000000"


def _fmt_cost_plain(value: float | str | None) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return f"{float(value or 0):.6f}"


def _fmt_seconds(value: float | int | None) -> str:
    try:
        return f"{float(value or 0):.2f} s"
    except (TypeError, ValueError):
        return "0.00 s"


def _is_metered_case(item: dict) -> bool:
    """Telemetría real: al menos un evento del ledger y no marcado como histórico."""
    return int(item.get("events_count") or 0) > 0 and not bool(item.get("is_legacy"))


def _is_legacy_case(item: dict) -> bool:
    return bool(item.get("is_legacy")) or int(item.get("events_count") or 0) == 0


def _render_master_top_navigation(*, on_master_page: bool = True) -> None:
    all_count = len(list_cases() or [])
    session_email = (app.storage.user.get("auth_session") or {}).get("email") or ""
    role_badge = role_display_label(get_current_role())
    user_line = html.escape(role_badge)
    if session_email:
        user_line += f" · {html.escape(session_email)}"

    def _go(view: str) -> None:
        app.storage.user["ch_post_login_view"] = view
        ui.navigate.to("/")

    with ui.row().classes(f"w-full justify-between items-center pb-2 border-b border-[#141413] mb-6"):
        with ui.column().classes("gap-1"):
            ui.html("<span class='micro-coord'>MC-00 // CH CURIOSITIES HUNTER</span>")
            ui.html(f"<span class='editorial-status-badge editorial-status-badge--archived'>{user_line}</span>")
        with ui.row().classes("gap-4 items-center flex-wrap"):
            editorial_button("PANEL PRINCIPAL", on_click=lambda: _go("main"), small=True)
            ui.html("<span class='text-[#141413]'>/</span>")
            editorial_button(f"ARCHIVO ({all_count})", on_click=lambda: _go("library"), small=True)
            ui.html("<span class='text-[#141413]'>/</span>")
            editorial_button("LOTES COMERCIALES", on_click=lambda: _go("lots"), small=True)
            if is_master():
                ui.html("<span class='text-[#141413]'>/</span>")
                if on_master_page:
                    ui.html(
                        "<span class='micro-coord text-[#141413] underline decoration-2 underline-offset-4'>"
                        "MASTER CONTROL</span>"
                    )
                else:
                    ui.link("MASTER CONTROL", "/master-control").classes(
                        "micro-coord text-[#141413] no-underline hover:underline uppercase"
                    )
            ui.html("<span class='text-[#141413]'>/</span>")

            def close_session():
                sign_out()
                ui.navigate.to("/login")

            editorial_button("CERRAR SESIÓN", on_click=close_session, small=True)


def build_master_dashboard_view() -> None:
    ui.add_head_html(EDITORIAL_CSS)
    ui.page_title("Master Control — CH Curiosities Hunter")

    if not is_master():
        set_auth_flash("Tu rol actual no permite Master Control. Se abre el panel principal.")
        ui.navigate.to("/")
        return

    filter_state: dict = {
        "selected_user": None,
        "search_case_id": "",
        "selected_case_id": None,
        "show_legacy": True,
    }

    with ui.column().classes(f"w-full min-h-screen px-6 md:px-12 py-10 gap-8 {_CH_BG}"):
        _render_master_top_navigation(on_master_page=True)

        with ui.row().classes("w-full justify-between items-end border-b border-[#141413] pb-4"):
            with ui.column().classes("gap-2"):
                ui.html("<span class='micro-coord'>MC-01 // MASTER CONTROL</span>")
                ui.html(
                    "<h1 class='masthead-title m-0 text-3xl md:text-5xl editorial-serif'>"
                    "Consola Operativa</h1>"
                )
                ui.html(
                    "<p class='m-0 text-sm font-sans text-[#625E57]'>"
                    "FinOps · latencias · excepciones · gobierno de usuarios</p>"
                )

        with ui.dialog() as delete_user_dialog, ui.card().classes(
            f"{_CH_CARD} p-6 gap-4 min-w-[320px] max-w-lg"
        ):
            delete_user_prompt = ui.label("").classes("text-sm")
            pending_delete_user: dict = {"user_id": "", "email": ""}

            async def confirm_delete_user() -> None:
                uid = pending_delete_user.get("user_id") or ""
                try:
                    ok = await run.io_bound(admin_delete_user, uid)
                    if ok:
                        ui.notify("Usuario revocado y perfil eliminado", type="positive")
                        delete_user_dialog.close()
                        operations_console.refresh()
                        user_governance.refresh()
                        _reload_user_filter_options()
                    else:
                        ui.notify("Usuario no encontrado", type="warning")
                except ValueError as exc:
                    ui.notify(str(exc), type="negative")
                except RuntimeError as exc:
                    ui.notify(str(exc), type="negative")
                except Exception as exc:
                    ui.notify(f"Error al borrar: {exc}", type="negative")

            with ui.row().classes("w-full justify-end gap-3"):
                editorial_button("CANCELAR", on_click=delete_user_dialog.close, small=True)
                editorial_button("CONFIRMAR BORRADO", on_click=confirm_delete_user, small=True)

        # —— Barra de filtros (persistente, fuera del refreshable) ——
        with ui.card().classes(f"{_CH_CARD} p-5 gap-4"):
            ui.html("<span class='micro-coord'>FILTROS EN VIVO</span>")
            user_filter_options: dict[str, str] = {"__all__": "Todos"}

            def _reload_user_filter_options() -> None:
                profiles = list_user_profiles(limit=200)
                user_filter_options.clear()
                user_filter_options["__all__"] = "Todos"
                for prof in profiles:
                    mail = (prof.get("email") or "").strip()
                    if mail:
                        user_filter_options[mail] = mail
                user_select.options = user_filter_options
                if filter_state["selected_user"]:
                    user_select.value = filter_state["selected_user"]
                else:
                    user_select.value = "__all__"

            user_select = ui.select(
                user_filter_options,
                value="__all__",
                label="Usuario",
            ).classes("min-w-[220px] border border-[#141413]")

            case_search_input = ui.input(
                label="Expediente",
                placeholder="EXP-CH-...",
            ).classes("min-w-[220px] border border-[#141413] font-mono")

            show_legacy_toggle = ui.checkbox(
                "Mostrar históricos (Legacy)",
                value=True,
            ).props("dense").classes("text-xs text-[#625E57]")

            def _sync_filters_from_widgets() -> None:
                picked = user_select.value
                filter_state["selected_user"] = None if picked in (None, "", "__all__") else str(picked)
                filter_state["search_case_id"] = (case_search_input.value or "").strip()
                filter_state["show_legacy"] = bool(show_legacy_toggle.value)

            def _apply_filters_and_refresh() -> None:
                _sync_filters_from_widgets()
                operations_console.refresh()

            def _clear_filters() -> None:
                filter_state["selected_user"] = None
                filter_state["search_case_id"] = ""
                filter_state["selected_case_id"] = None
                filter_state["show_legacy"] = True
                user_select.value = "__all__"
                case_search_input.value = ""
                show_legacy_toggle.value = True
                operations_console.refresh()

            def _refresh_all() -> None:
                _sync_filters_from_widgets()
                _reload_user_filter_options()
                operations_console.refresh()
                user_governance.refresh()

            with ui.row().classes("w-full gap-3 flex-wrap items-end"):
                with ui.column().classes("gap-0"):
                    user_select
                with ui.column().classes("gap-0"):
                    case_search_input
                show_legacy_toggle.classes("pb-2")
                editorial_button("LIMPIAR FILTROS", on_click=_clear_filters, small=True)
                editorial_button("ACTUALIZAR", on_click=_refresh_all, small=True)

            user_select.on("update:model-value", lambda _: _apply_filters_and_refresh())
            case_search_input.on("keydown.enter", lambda _: _apply_filters_and_refresh())
            show_legacy_toggle.on("update:model-value", lambda _: _apply_filters_and_refresh())

        @ui.refreshable
        def operations_console():
            user_mail = filter_state.get("selected_user")
            case_needle = (filter_state.get("search_case_id") or "").strip() or None
            summaries = list_finops_case_summaries(
                user_email=user_mail,
                case_id=case_needle,
                limit=250,
            )
            if not filter_state.get("show_legacy", True):
                summaries = [row for row in summaries if _is_metered_case(row)]
            open_alerts = list_system_alerts(status="OPEN", limit=100)
            open_alert_count = len(open_alerts)

            metered = [row for row in summaries if _is_metered_case(row)]
            legacy_count = sum(1 for row in summaries if _is_legacy_case(row))
            total_cost = round(
                sum(float(row.get("total_cost_usd") or 0) for row in metered),
                6,
            )
            total_time_s = sum(float(row.get("total_time_s") or 0) for row in metered)
            total_calls = sum(int(row.get("events_count") or 0) for row in metered)
            avg_time_label = _fmt_seconds(total_time_s / len(metered)) if metered else "—"

            # —— 1. KPIs ——
            ui.html("<span class='micro-coord mt-2'>INDICADORES GLOBALES (SELECCIÓN ACTUAL)</span>")
            with ui.row().classes("w-full gap-4 flex-wrap"):
                kpi_specs = [
                    ("GASTO TOTAL ($ USD)", _fmt_cost_usd(total_cost), "font-mono", ""),
                    ("TIEMPO MEDIO / EXPEDIENTE", avg_time_label, "font-mono", ""),
                    (
                        "EXPEDIENTES AUDITADOS",
                        str(len(summaries)),
                        "font-mono",
                        f"{len(metered)} con telemetría · {legacy_count} legacy",
                    ),
                    ("ALERTAS ABIERTAS", str(open_alert_count), "font-mono", ""),
                ]
                for label, value, extra, caption in kpi_specs:
                    with ui.card().classes(f"{_CH_CARD} p-4 min-w-[200px] flex-1 gap-1"):
                        ui.html(f"<span class='micro-coord {_CH_MUTED}'>{html.escape(label)}</span>")
                        ui.html(
                            f"<span class='text-xl md:text-2xl {_CH_INK} {extra}'>"
                            f"{html.escape(value)}</span>"
                        )
                        if caption:
                            ui.html(
                                f"<span class='text-[11px] font-sans {_CH_MUTED}'>"
                                f"{html.escape(caption)}</span>"
                            )

            active_filter_bits: list[str] = []
            if user_mail:
                active_filter_bits.append(f"usuario={user_mail}")
            if case_needle:
                active_filter_bits.append(f"expediente∋{case_needle}")
            if active_filter_bits:
                ui.html(
                    f"<p class='m-0 text-xs font-mono {_CH_MUTED}'>Filtro activo: "
                    f"{html.escape(' · '.join(active_filter_bits))}</p>"
                )

            # —— 2. Tabla maestra ——
            ui.html("<span class='micro-coord mt-6'>AUDITORÍA POR EXPEDIENTE</span>")

            if not summaries:
                ui.html(
                    f"<p class='micro-coord {_CH_MUTED} m-0 py-4'>"
                    "Sin expedientes para los filtros actuales.</p>"
                )
            else:
                with ui.column().classes(f"{_CH_CARD} p-3 gap-0"):
                    with ui.row().classes(f"{_MASTER_ROW_GRID} border-b-2 border-[#141413] micro-coord"):
                        ui.label("EXPEDIENTE")
                        ui.label("USUARIO")
                        ui.label("ÚLTIMA EJECUCIÓN")
                        ui.label("LLAMADAS")
                        ui.label("TIEMPO TOTAL (s)")
                        ui.label("COSTE TOTAL ($)")
                        ui.label("ACCIÓN")
                        ui.label("")

                    for summary in summaries:
                        cid = str(summary.get("case_id") or "—")
                        legacy_row = _is_legacy_case(summary)

                        def _open_trace(case_key: str = cid) -> None:
                            filter_state["selected_case_id"] = case_key
                            operations_console.refresh()

                        with ui.row().classes(_MASTER_ROW_GRID):
                            ui.label(cid).classes("font-mono text-xs break-all")
                            ui.label(str(summary.get("user_email") or "—")).classes(
                                "text-xs break-all"
                            )
                            ui.label(_fmt_dt_short(summary.get("last_event_at"))).classes(
                                "font-mono text-xs"
                            )
                            if legacy_row:
                                ui.label("0 · LEGACY").classes(
                                    "font-mono text-[11px] tracking-wide text-[#625E57]"
                                )
                                ui.label("—").classes("font-mono text-[#625E57]")
                                ui.label("—").classes("font-mono text-[#625E57]")
                                ui.label("SIN TRAZA").classes(
                                    "micro-coord text-[#625E57]"
                                ).tooltip("Expediente anterior al ledger FinOps")
                            else:
                                ui.label(str(int(summary.get("events_count") or 0))).classes(
                                    "font-mono"
                                )
                                ui.label(f"{float(summary.get('total_time_s') or 0):.2f}").classes(
                                    "font-mono"
                                )
                                ui.label(
                                    _fmt_cost_plain(summary.get("total_cost_usd"))
                                ).classes("font-mono")
                                editorial_button("VER TRAZA", on_click=_open_trace, small=True)
                            ui.label("")

                    with ui.row().classes(
                        f"{_MASTER_ROW_GRID} bg-[#faf8f2] font-mono text-xs border-t-2 border-[#141413]"
                    ):
                        ui.label("TOTALES").classes("micro-coord")
                        ui.label("")
                        ui.label("")
                        ui.label(str(total_calls))
                        ui.label(f"{total_time_s:.2f}" if metered else "—")
                        ui.label(_fmt_cost_plain(total_cost) if metered else "—")
                        ui.label("")
                        ui.label("")

            # —— Panel traza ——
            trace_id = filter_state.get("selected_case_id")
            if trace_id:
                trace_summary = next(
                    (s for s in summaries if str(s.get("case_id")) == str(trace_id)),
                    None,
                )
                if trace_summary is None and filter_state.get("show_legacy", True):
                    extra = list_finops_case_summaries(case_id=str(trace_id), limit=5)
                    trace_summary = next(
                        (s for s in extra if str(s.get("case_id")) == str(trace_id)),
                        extra[0] if extra else None,
                    )
                if trace_summary is not None and _is_legacy_case(trace_summary):
                    trace_summary = None

                ui.html("<span class='micro-coord mt-8'>TRAZA DETALLADA DEL EXPEDIENTE</span>")
                with ui.card().classes(f"{_CH_CARD} p-5 gap-4"):
                    if not trace_summary:
                        ui.html(f"<p class='m-0 {_CH_MUTED}'>Sin datos de traza para {html.escape(str(trace_id))}.</p>")
                    else:
                        with ui.row().classes("w-full justify-between items-start flex-wrap gap-3"):
                            with ui.column().classes("gap-1"):
                                ui.html(
                                    f"<span class='text-lg editorial-serif'>{html.escape(str(trace_id))}</span>"
                                )
                                ui.html(
                                    f"<span class='micro-coord'>Usuario: "
                                    f"{html.escape(str(trace_summary.get('user_email') or '—'))}</span>"
                                )
                            def _close_trace() -> None:
                                filter_state["selected_case_id"] = None
                                operations_console.refresh()

                            editorial_button("CERRAR TRAZA", on_click=_close_trace, small=True)

                        step_rows = []
                        for step in trace_summary.get("steps") or []:
                            tin = int(step.get("tokens_in") or 0)
                            tout = int(step.get("tokens_out") or 0)
                            step_rows.append(
                                {
                                    "id": step.get("id"),
                                    "created_at": _fmt_dt(step.get("created_at")),
                                    "agent_name": step.get("agent_name") or "—",
                                    "provider": (step.get("provider") or "—").upper(),
                                    "operation_type": step.get("operation_type") or "—",
                                    "tokens": f"{tin} / {tout}",
                                    "credits_used": int(step.get("credits_used") or 0),
                                    "execution_time_s": f"{float(step.get('execution_time_s') or 0):.2f}",
                                    "cost_usd": step.get("cost_usd_formatted")
                                    or _fmt_cost_plain(step.get("cost_usd")),
                                }
                            )

                        trace_cols = [
                            {"name": "created_at", "label": "Hora", "field": "created_at"},
                            {"name": "agent_name", "label": "Agente", "field": "agent_name"},
                            {"name": "provider", "label": "Proveedor", "field": "provider"},
                            {"name": "operation_type", "label": "Operación", "field": "operation_type"},
                            {"name": "tokens", "label": "Tokens In/Out", "field": "tokens"},
                            {"name": "credits_used", "label": "Créditos", "field": "credits_used"},
                            {"name": "execution_time_s", "label": "Tiempo Real (s)", "field": "execution_time_s"},
                            {"name": "cost_usd", "label": "Coste ($)", "field": "cost_usd"},
                        ]
                        ui.table(
                            columns=trace_cols,
                            rows=step_rows,
                            row_key="id",
                        ).classes(f"w-full border border-[#e3dec3] font-mono text-xs")

                        with ui.row().classes(
                            f"w-full justify-end gap-6 py-2 border-t {_CH_RULE} font-mono text-sm"
                        ):
                            ui.label("TOTAL EXPEDIENTE")
                            ui.label(
                                f"Tiempo real: {_fmt_seconds(trace_summary.get('total_time_s'))}"
                            )
                            ui.label(
                                f"Coste: {_fmt_cost_usd(trace_summary.get('total_cost_usd'))}"
                            )

            # —— 3. Inbox alertas ——
            ui.html("<span class='micro-coord mt-10'>INBOX DE EXCEPCIONES Y ALERTAS SISTÉMICAS</span>")
            inbox_alerts = list_system_alerts(status="OPEN", limit=50)
            if not inbox_alerts:
                ui.html(
                    f"<p class='micro-coord {_CH_MUTED} m-0 py-3'>"
                    "✓ Sin alertas abiertas — estado limpio.</p>"
                )
            for alert in inbox_alerts:
                aid = int(alert.get("id") or 0)
                with ui.card().classes(f"{_CH_CARD} p-5 gap-3"):
                    with ui.row().classes("w-full justify-between items-start flex-wrap gap-2"):
                        ui.html(
                            f"<span class='micro-coord'>#{aid} · "
                            f"{html.escape(str(alert.get('alert_type') or '—'))} · "
                            f"{html.escape(str(alert.get('severity') or 'medium').upper())}</span>"
                        )
                        ui.html(
                            f"<span class='micro-coord {_CH_MUTED}'>{_fmt_dt_short(alert.get('created_at'))}</span>"
                        )
                    ui.html(
                        f"<p class='m-0 text-sm font-sans'><strong>Expediente:</strong> "
                        f"{html.escape(str(alert.get('case_id') or '—'))} · "
                        f"<strong>Usuario:</strong> "
                        f"{html.escape(str(alert.get('user_email') or '—'))}</p>"
                    )
                    ui.html(
                        f"<p class='m-0 text-sm {_CH_INK}'>"
                        f"{html.escape(str(alert.get('message') or ''))}</p>"
                    )
                    meta = alert.get("metadata_json")
                    if meta:
                        with ui.expansion("Ver Traza Técnica", icon="bug_report").classes("w-full"):
                            ui.code(json.dumps(meta, ensure_ascii=False, indent=2)).classes(
                                "w-full font-mono text-xs"
                            )

                    async def mark_resolved(alert_id: int = aid) -> None:
                        ok = await run.io_bound(resolve_system_alert, alert_id)
                        if ok:
                            ui.notify("Alerta marcada como resuelta", type="positive")
                        else:
                            ui.notify("No se pudo resolver la alerta", type="negative")
                        operations_console.refresh()

                    editorial_button("MARCAR RESUELTA", on_click=mark_resolved, small=True)

        render_library_keeper_section()

        # —— 4. Gobierno de usuarios ——
        ui.html("<span class='micro-coord mt-4'>GOBIERNO REAL DE USUARIOS</span>")
        with ui.card().classes(f"{_CH_CARD} p-5 md:p-6 gap-5 overflow-x-auto"):
            ui.html("<span class='micro-coord'>ALTA EN SUPABASE AUTH</span>")
            with ui.row().classes("w-full gap-4 flex-wrap items-end pb-4 border-b border-[#e3dec3]"):
                new_user_email = ui.input(label="Email", placeholder="curator@ch.archive").classes(
                    "min-w-[240px] border border-[#141413]"
                )
                new_user_password = ui.input(
                    label="Contraseña temporal",
                    password=True,
                    password_toggle_button=True,
                ).props("minlength=8").classes("min-w-[240px] border border-[#141413]")
                new_user_role = ui.select(
                    _USER_ROLE_OPTIONS,
                    value="analyst",
                    label="Rol",
                ).classes("min-w-[160px]")

                async def create_user_handler() -> None:
                    try:
                        profile = await run.io_bound(
                            admin_create_user,
                            new_user_email.value or "",
                            new_user_password.value or "",
                            new_user_role.value or "analyst",
                        )
                        ui.notify(
                            f"Usuario creado en Auth: {profile.get('email')}",
                            type="positive",
                        )
                        new_user_email.value = ""
                        new_user_password.value = ""
                        user_governance.refresh()
                        _reload_user_filter_options()
                    except (ValueError, RuntimeError) as exc:
                        ui.notify(str(exc), type="negative")
                    except Exception as exc:
                        ui.notify(f"No se pudo crear el usuario: {exc}", type="negative")

                editorial_button("CREAR USUARIO", on_click=create_user_handler, small=True)

            @ui.refreshable
            def user_governance():
                profiles = list_user_profiles(limit=200)
                with ui.row().classes(f"{_USER_ROW_GRID} border-b-2 border-[#141413] micro-coord"):
                    ui.label("EMAIL")
                    ui.label("ROL ACTUAL")
                    ui.label("ALTA")
                    ui.label("EXPEDIENTES")
                    ui.label("TIEMPO ACUM. (s)")
                    ui.label("GASTO REAL ($)")
                    ui.label("ACCIONES")

                if not profiles:
                    ui.html(
                        f"<p class='micro-coord {_CH_MUTED} m-0 py-4'>"
                        "No hay perfiles en user_profiles.</p>"
                    )
                    return

                for profile in profiles:
                    uid = profile.get("user_id") or ""
                    email = profile.get("email") or "—"
                    current_role = (profile.get("role") or "viewer").lower()
                    cost_display = profile.get("finops_cost_usd_formatted") or _fmt_cost_plain(
                        profile.get("finops_cost_usd")
                    )
                    time_s = profile.get("finops_total_time_s")
                    if time_s is None:
                        time_s = round(int(profile.get("finops_total_time_ms") or 0) / 1000.0, 2)
                    expedientes = int(profile.get("finops_case_count") or 0)

                    with ui.row().classes(_USER_ROW_GRID):
                        ui.label(email).classes("text-sm break-all font-sans")
                        ui.label(current_role.upper()).classes("micro-coord font-mono")
                        ui.label(_fmt_dt_short(profile.get("created_at"))).classes(
                            "micro-coord font-mono"
                        )
                        ui.label(str(expedientes)).classes("micro-coord font-mono")
                        ui.label(f"{float(time_s):.2f}").classes("micro-coord font-mono")
                        ui.label(cost_display).classes("micro-coord font-mono")

                        with ui.row().classes("items-center gap-2 flex-nowrap min-w-[540px]"):
                            role_select = ui.select(
                                _USER_ROLE_OPTIONS,
                                value=current_role,
                                label="Rol",
                            ).props("dense outlined").classes("w-[132px] shrink-0")

                            async def save_role(
                                user_id: str = uid,
                                role_widget=role_select,
                                prev_role: str = current_role,
                            ) -> None:
                                new_role = (role_widget.value or "").strip().lower()
                                if not new_role:
                                    ui.notify("Seleccione un rol", type="warning")
                                    return
                                if new_role == prev_role:
                                    ui.notify("El rol ya está aplicado", type="info")
                                    return
                                try:
                                    await run.io_bound(update_user_role, user_id, new_role)
                                    ui.notify(f"Rol guardado: {new_role.upper()}", type="positive")
                                    user_governance.refresh()
                                except ValueError as exc:
                                    ui.notify(str(exc), type="negative")
                                except Exception as exc:
                                    ui.notify(f"Error al guardar rol: {exc}", type="negative")

                            def filter_by_user(user_email: str = email) -> None:
                                filter_state["selected_user"] = user_email
                                filter_state["selected_case_id"] = None
                                user_select.value = user_email
                                case_search_input.value = filter_state.get("search_case_id") or ""
                                ui.notify(
                                    f"Filtro de auditoría: {user_email}",
                                    type="info",
                                )
                                operations_console.refresh()

                            def open_delete_dialog(
                                user_id: str = uid,
                                user_email: str = email,
                            ) -> None:
                                pending_delete_user["user_id"] = user_id
                                pending_delete_user["email"] = user_email
                                delete_user_prompt.text = (
                                    f"¿Revocar el acceso de {user_email} en Supabase Auth y "
                                    "eliminar su perfil? El historial de expedientes y costes "
                                    "FinOps se conservará sin borrado."
                                )
                                delete_user_dialog.open()

                            editorial_button("GUARDAR", on_click=save_role, small=True)
                            editorial_button("VER CASOS", on_click=filter_by_user, small=True)
                            editorial_button("BORRAR", on_click=open_delete_dialog, small=True)

            user_governance()

        _reload_user_filter_options()
        operations_console()