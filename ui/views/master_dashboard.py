"""Master Control — telemetría FinOps e inbox de excepciones (rol master)."""

from __future__ import annotations

import html
import json
from datetime import datetime

from nicegui import app, run, ui

from auth.supabase_auth import (
    get_current_role,
    is_master,
    role_display_label,
    sign_out,
)
from database.client import (
    create_user_profile,
    delete_user_profile,
    list_cases,
    list_finops_metrics,
    list_system_alerts,
    list_user_profiles,
    resolve_system_alert,
    update_user_role,
)
from ui.theme import EDITORIAL_CSS, editorial_button

_USER_ROLE_OPTIONS = ["analyst", "viewer", "admin", "master"]


def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16] if iso else "—"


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

    with ui.row().classes("w-full justify-between items-center pb-2 border-b border-[#141413] mb-6"):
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
        ui.navigate.to("/")
        return

    with ui.column().classes("w-full min-h-screen px-6 md:px-12 py-10 gap-10 bg-[#F3EFE6]"):
        _render_master_top_navigation(on_master_page=True)

        with ui.row().classes("w-full justify-between items-end border-b border-[#141413] pb-4"):
            with ui.column().classes("gap-2"):
                ui.html("<span class='micro-coord'>MC-01 // MASTER CONTROL</span>")
                ui.html(
                    "<h1 class='masthead-title m-0 text-3xl md:text-5xl'>Telemetría & Excepciones</h1>"
                )
            editorial_button("ACTUALIZAR", on_click=lambda: dashboard_body.refresh(), small=True)

        ui.html("<span class='micro-coord mt-2'>GOBIERNO DE USUARIOS</span>")
        with ui.row().classes("w-full gap-4 flex-wrap items-end border border-[#B8B2A4] p-4 bg-[#F3EFE6]"):
            new_user_email = ui.input(label="Email", placeholder="curator@ch.archive").classes(
                "min-w-[240px] border border-[#141413]"
            )
            new_user_role = ui.select(
                _USER_ROLE_OPTIONS,
                value="analyst",
                label="Rol",
            ).classes("min-w-[160px]")
            create_status = ui.label("").classes("micro-coord text-[#625E57]")

            async def create_user_handler() -> None:
                try:
                    profile = await run.io_bound(
                        create_user_profile,
                        new_user_email.value or "",
                        new_user_role.value or "analyst",
                    )
                    create_status.text = f"Usuario listo: {profile.get('email')}"
                    ui.notify("Usuario creado o actualizado correctamente", type="positive")
                    new_user_email.value = ""
                    dashboard_body.refresh()
                except ValueError as exc:
                    ui.notify(str(exc), type="negative")
                except Exception as exc:
                    ui.notify(f"No se pudo crear el usuario: {exc}", type="negative")

            editorial_button("CREAR USUARIO", on_click=create_user_handler, small=True)

        with ui.dialog() as delete_user_dialog, ui.card().classes(
            "bg-[#F3EFE6] border border-[#141413] rounded-none p-6 gap-4 min-w-[320px]"
        ):
            delete_user_prompt = ui.label("").classes("text-sm")
            pending_delete_user: dict = {"user_id": "", "email": ""}

            async def confirm_delete_user() -> None:
                uid = pending_delete_user.get("user_id") or ""
                try:
                    ok = await run.io_bound(delete_user_profile, uid)
                    if ok:
                        ui.notify("Usuario eliminado", type="positive")
                        delete_user_dialog.close()
                        dashboard_body.refresh()
                    else:
                        ui.notify("Usuario no encontrado", type="warning")
                except ValueError as exc:
                    ui.notify(str(exc), type="negative")
                except Exception as exc:
                    ui.notify(f"Error al borrar: {exc}", type="negative")

            with ui.row().classes("w-full justify-end gap-3"):
                editorial_button("CANCELAR", on_click=delete_user_dialog.close, small=True)
                editorial_button("CONFIRMAR BORRADO", on_click=confirm_delete_user, small=True)

        @ui.refreshable
        def dashboard_body():
            open_alerts = list_system_alerts(status="OPEN", limit=100)
            metrics = list_finops_metrics(limit=15)

            ui.html(
                "<span class='micro-coord'>INBOX DE EXCEPCIONES Y ALERTAS SISTÉMICAS</span>"
            )
            if not open_alerts:
                ui.html(
                    "<p class='micro-coord text-[#625E57] m-0'>Sin alertas abiertas en este momento.</p>"
                )
            for alert in open_alerts:
                aid = int(alert.get("id") or 0)
                with ui.card().classes(
                    "w-full border border-[#B8B2A4] bg-[#F3EFE6] rounded-none shadow-none p-5 gap-3"
                ):
                    with ui.row().classes("w-full justify-between items-start flex-wrap gap-2"):
                        ui.html(
                            f"<span class='micro-coord'>#{aid} · {html.escape(str(alert.get('alert_type') or '—'))}"
                            f" · {html.escape(str(alert.get('severity') or 'medium').upper())}</span>"
                        )
                        ui.html(
                            f"<span class='micro-coord text-[#625E57]'>{_fmt_dt(alert.get('created_at'))}</span>"
                        )
                    ui.html(
                        f"<p class='m-0 text-sm'><strong>Expediente:</strong> "
                        f"{html.escape(str(alert.get('case_id') or '—'))} · "
                        f"<strong>Usuario:</strong> {html.escape(str(alert.get('user_email') or '—'))}</p>"
                    )
                    ui.html(
                        f"<p class='m-0 text-sm text-[#141413]'>{html.escape(str(alert.get('message') or ''))}</p>"
                    )
                    meta = alert.get("metadata_json")
                    if meta:
                        with ui.expansion("Ver Traza Técnica", icon="bug_report").classes("w-full"):
                            ui.code(json.dumps(meta, ensure_ascii=False, indent=2)).classes("w-full")

                    async def mark_resolved(alert_id: int = aid) -> None:
                        ok = await run.io_bound(resolve_system_alert, alert_id)
                        if ok:
                            ui.notify("Alerta marcada como resuelta", type="positive")
                        else:
                            ui.notify("No se pudo resolver la alerta", type="negative")
                        dashboard_body.refresh()

                    editorial_button("MARCAR RESUELTA", on_click=mark_resolved, small=True)

            ui.html("<span class='micro-coord mt-8'>RADAR FINOPS (ÚLTIMAS TRANSACCIONES)</span>")
            finops_cols = [
                {"name": "created_at", "label": "Fecha", "field": "created_at"},
                {"name": "case_id", "label": "Expediente", "field": "case_id"},
                {"name": "user_email", "label": "Usuario", "field": "user_email"},
                {"name": "provider", "label": "Proveedor", "field": "provider"},
                {"name": "agent_name", "label": "Agente", "field": "agent_name"},
                {"name": "operation_type", "label": "Operación", "field": "operation_type"},
                {"name": "cost_usd", "label": "Coste ($)", "field": "cost_usd"},
            ]
            finops_rows = []
            for row in metrics:
                finops_rows.append(
                    {
                        "id": row.get("id"),
                        "created_at": _fmt_dt(row.get("created_at")),
                        "case_id": row.get("case_id") or "—",
                        "user_email": row.get("user_email") or "—",
                        "provider": (row.get("provider") or "—").upper(),
                        "agent_name": row.get("agent_name") or "—",
                        "operation_type": row.get("operation_type") or "—",
                        "cost_usd": f"{float(row.get('cost_usd') or 0):.6f}",
                    }
                )
            ui.table(columns=finops_cols, rows=finops_rows, row_key="id").classes(
                "w-full border border-[#B8B2A4] bg-[#F3EFE6]"
            )

            ui.html("<span class='micro-coord mt-8'>USUARIOS REGISTRADOS</span>")
            profiles = list_user_profiles(limit=200)
            if not profiles:
                ui.html("<p class='micro-coord text-[#625E57] m-0'>No hay perfiles en user_profiles.</p>")
            for profile in profiles:
                uid = profile.get("user_id") or ""
                email = profile.get("email") or "—"
                finops_cost = float(profile.get("finops_cost_usd") or 0.0)
                case_hits = int(profile.get("finops_case_count") or 0)
                with ui.card().classes(
                    "w-full border border-[#B8B2A4] bg-[#F3EFE6] rounded-none shadow-none p-4 gap-3"
                ):
                    with ui.row().classes("w-full justify-between items-start flex-wrap gap-3"):
                        with ui.column().classes("gap-1"):
                            ui.html(f"<span class='editorial-serif text-xl'>{html.escape(email)}</span>")
                            ui.html(
                                f"<span class='micro-coord text-[#625E57]'>Alta: {_fmt_dt(profile.get('created_at'))}"
                                f" · FinOps: ${finops_cost:.4f} · Expedientes (telemetría): {case_hits}</span>"
                            )
                        with ui.row().classes("gap-3 items-center flex-wrap"):
                            role_select = ui.select(
                                _USER_ROLE_OPTIONS,
                                value=(profile.get("role") or "viewer").lower(),
                                label="Rol",
                            ).classes("min-w-[140px]")

                            async def apply_role_change(
                                event,
                                user_id: str = uid,
                                previous_role: str = (profile.get("role") or "viewer").lower(),
                            ) -> None:
                                new_role = (event.value or "").strip().lower()
                                if not new_role or new_role == previous_role:
                                    return
                                try:
                                    await run.io_bound(update_user_role, user_id, new_role)
                                    ui.notify(f"Rol actualizado a {new_role.upper()}", type="positive")
                                    dashboard_body.refresh()
                                except ValueError as exc:
                                    ui.notify(str(exc), type="negative")
                                    dashboard_body.refresh()
                                except Exception as exc:
                                    ui.notify(f"Error al cambiar rol: {exc}", type="negative")

                            role_select.on("update:model-value", apply_role_change)

                            def open_delete_dialog(
                                user_id: str = uid,
                                user_email: str = email,
                            ) -> None:
                                pending_delete_user["user_id"] = user_id
                                pending_delete_user["email"] = user_email
                                delete_user_prompt.text = (
                                    f"¿Eliminar el perfil de {user_email}? "
                                    "Los registros FinOps históricos se conservan."
                                )
                                delete_user_dialog.open()

                            editorial_button("BORRAR", on_click=open_delete_dialog, small=True)

        dashboard_body()