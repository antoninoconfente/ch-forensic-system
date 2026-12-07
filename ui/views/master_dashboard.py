"""Master Control — telemetría FinOps, alertas y directorio de usuarios."""

from __future__ import annotations

from datetime import datetime

from nicegui import run, ui

from auth.supabase_auth import is_master
from database.client import (
    list_finops_metrics,
    list_system_alerts,
    list_user_profiles,
    resolve_system_alert,
)
from ui.theme import EDITORIAL_CSS, editorial_button


def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16] if iso else "—"


def _aggregate_kpis(metrics: list[dict], alerts: list[dict]) -> dict:
    cost = sum(float(m.get("cost_usd") or 0) for m in metrics)
    tin = sum(int(m.get("tokens_in") or 0) for m in metrics)
    tout = sum(int(m.get("tokens_out") or 0) for m in metrics)
    serper = sum(int(m.get("tool_calls_count") or 0) for m in metrics)
    open_alerts = sum(1 for a in alerts if (a.get("status") or "").upper() == "OPEN")
    return {
        "cost_usd": cost,
        "tokens_in": tin,
        "tokens_out": tout,
        "serper_calls": serper,
        "open_alerts": open_alerts,
    }


def build_master_dashboard_view() -> None:
    ui.add_head_html(EDITORIAL_CSS)
    ui.page_title("Master Control — CH Curiosities Hunter")

    if not is_master():
        ui.navigate.to("/")
        return

    alert_filter = {"status": "OPEN"}

    with ui.column().classes("w-full min-h-screen px-6 md:px-12 py-10 gap-10 bg-[#F3EFE6]"):
        with ui.row().classes("w-full justify-between items-end border-b border-[#141413] pb-4"):
            with ui.column().classes("gap-2"):
                ui.html("<span class='micro-coord'>MC-01 // MASTER CONTROL</span>")
                ui.html(
                    "<h1 class='masthead-title m-0 text-3xl md:text-5xl'>Telemetría & Excepciones</h1>"
                )
                ui.html(
                    "<p class='micro-coord m-0 text-[#625E57]'>"
                    "FinOps · Alertas sistémicas · Directorio de acceso</p>"
                )
            editorial_button("ACTUALIZAR", on_click=lambda: dashboard_body.refresh(), small=True)

        @ui.refreshable
        def dashboard_body():
            metrics = list_finops_metrics(limit=500)
            all_alerts = list_system_alerts(limit=300)
            status_filter = alert_filter["status"]
            if status_filter == "TODAS":
                alerts = all_alerts
            elif status_filter:
                alerts = [a for a in all_alerts if (a.get("status") or "") == status_filter]
            else:
                alerts = all_alerts

            kpis = _aggregate_kpis(metrics, all_alerts)

            # --- KPIs ---
            ui.html("<span class='micro-coord'>01 // KPIs GLOBALES</span>")
            with ui.row().classes("w-full gap-4 flex-wrap"):
                _kpi_card("Gasto acumulado", f"${kpis['cost_usd']:.4f}", "USD estimado")
                _kpi_card(
                    "Tokens consumidos",
                    f"{kpis['tokens_in']:,} / {kpis['tokens_out']:,}",
                    "Entrada / Salida",
                )
                _kpi_card("Búsquedas Serper", str(kpis["serper_calls"]), "Tool calls Tasador")
                _kpi_card("Alertas abiertas", str(kpis["open_alerts"]), "Estado OPEN")

            # --- Alertas ---
            ui.html("<span class='micro-coord mt-4'>02 // INBOX DE EXCEPCIONES</span>")
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                ui.label("Filtrar estado:").classes("micro-coord")

                def set_filter(value: str) -> None:
                    alert_filter["status"] = value
                    dashboard_body.refresh()

                for label, value in (("OPEN", "OPEN"), ("RESOLVED", "RESOLVED"), ("TODAS", "TODAS")):
                    editorial_button(
                        label,
                        on_click=lambda v=value: set_filter(v),
                        small=True,
                    )

            alert_cols = [
                {"name": "id", "label": "ID", "field": "id", "align": "left"},
                {"name": "created_at", "label": "Fecha", "field": "created_at", "align": "left"},
                {"name": "alert_type", "label": "Tipo", "field": "alert_type", "align": "left"},
                {"name": "severity", "label": "Severidad", "field": "severity", "align": "left"},
                {"name": "case_id", "label": "Expediente", "field": "case_id", "align": "left"},
                {"name": "user_email", "label": "Usuario", "field": "user_email", "align": "left"},
                {"name": "message", "label": "Mensaje", "field": "message", "align": "left"},
                {"name": "status", "label": "Estado", "field": "status", "align": "left"},
            ]
            alert_rows = []
            for row in alerts[:100]:
                alert_rows.append(
                    {
                        "id": row.get("id"),
                        "created_at": _fmt_dt(row.get("created_at")),
                        "alert_type": row.get("alert_type") or "—",
                        "severity": (row.get("severity") or "—").upper(),
                        "case_id": row.get("case_id") or "—",
                        "user_email": row.get("user_email") or "—",
                        "message": (row.get("message") or "")[:180],
                        "status": row.get("status") or "—",
                    }
                )
            ui.table(columns=alert_cols, rows=alert_rows, row_key="id").classes(
                "w-full border border-[#B8B2A4] bg-[#F3EFE6]"
            )
            open_rows = [a for a in alerts if (a.get("status") or "").upper() == "OPEN"][:25]
            if open_rows:
                with ui.row().classes("w-full gap-2 flex-wrap mt-2"):
                    for open_row in open_rows:
                        aid = int(open_row.get("id") or 0)

                        async def _resolve_alert(alert_id: int = aid) -> None:
                            ok = await run.io_bound(resolve_system_alert, alert_id)
                            if ok:
                                ui.notify(f"Alerta #{alert_id} resuelta", type="positive")
                            else:
                                ui.notify("No se pudo resolver la alerta", type="negative")
                            dashboard_body.refresh()

                        editorial_button(
                            f"RESOLVER #{aid}",
                            on_click=_resolve_alert,
                            small=True,
                        )

            # --- FinOps radar ---
            ui.html("<span class='micro-coord mt-6'>03 // RADAR FINOPS</span>")
            finops_cols = [
                {"name": "created_at", "label": "Fecha", "field": "created_at"},
                {"name": "case_id", "label": "Expediente", "field": "case_id"},
                {"name": "user_email", "label": "Usuario", "field": "user_email"},
                {"name": "agent_name", "label": "Agente", "field": "agent_name"},
                {"name": "model_name", "label": "Modelo", "field": "model_name"},
                {"name": "tokens_in", "label": "Tokens In", "field": "tokens_in"},
                {"name": "tokens_out", "label": "Tokens Out", "field": "tokens_out"},
                {"name": "tool_calls_count", "label": "Serper", "field": "tool_calls_count"},
                {"name": "execution_time_ms", "label": "Tiempo (s)", "field": "execution_time_ms"},
                {"name": "cost_usd", "label": "Coste ($ USD)", "field": "cost_usd"},
            ]
            finops_rows = []
            for row in metrics[:200]:
                ms = int(row.get("execution_time_ms") or 0)
                finops_rows.append(
                    {
                        "created_at": _fmt_dt(row.get("created_at")),
                        "case_id": row.get("case_id") or "—",
                        "user_email": row.get("user_email") or "—",
                        "agent_name": row.get("agent_name") or "—",
                        "model_name": row.get("model_name") or "—",
                        "tokens_in": row.get("tokens_in") or 0,
                        "tokens_out": row.get("tokens_out") or 0,
                        "tool_calls_count": row.get("tool_calls_count") or 0,
                        "execution_time_ms": f"{ms / 1000:.2f}",
                        "cost_usd": f"{float(row.get('cost_usd') or 0):.5f}",
                    }
                )
            ui.table(columns=finops_cols, rows=finops_rows, row_key="created_at").classes(
                "w-full border border-[#B8B2A4] bg-[#F3EFE6]"
            )

            # --- Usuarios ---
            ui.html("<span class='micro-coord mt-6'>04 // DIRECTORIO DE USUARIOS</span>")
            profiles = list_user_profiles(limit=100)
            user_cols = [
                {"name": "email", "label": "Email", "field": "email"},
                {"name": "role", "label": "Rol", "field": "role"},
                {"name": "created_at", "label": "Alta", "field": "created_at"},
            ]
            user_rows = [
                {
                    "email": p.get("email") or "—",
                    "role": (p.get("role") or "—").upper(),
                    "created_at": _fmt_dt(p.get("created_at")),
                }
                for p in profiles
            ]
            ui.table(columns=user_cols, rows=user_rows, row_key="email").classes(
                "w-full border border-[#B8B2A4] bg-[#F3EFE6]"
            )

        dashboard_body()


def _kpi_card(title: str, value: str, subtitle: str) -> None:
    with ui.column().classes(
        "flex-1 min-w-[200px] gap-2 border border-[#B8B2A4] bg-[#F3EFE6] px-6 py-5"
    ):
        ui.html(f"<span class='micro-coord'>{title}</span>")
        ui.html(f"<span class='editorial-serif text-3xl'>{value}</span>")
        ui.html(f"<span class='micro-coord text-[#625E57]'>{subtitle}</span>")