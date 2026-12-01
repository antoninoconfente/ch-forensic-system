"""Evita tocar widgets NiceGUI tras refresh_ui / destrucción del árbol."""

from __future__ import annotations

from nicegui import ui


def is_ui_alive(element) -> bool:
    """True si el widget sigue montado (no destruido por refresh_ui / navigate)."""
    if element is None:
        return False
    return not bool(getattr(element, "is_deleted", False))


def safe_dialog_close(dialog) -> None:
    if not is_ui_alive(dialog):
        return
    try:
        dialog.close()
    except Exception:
        pass


def safe_ui_classes(element, *, add: str = "", remove: str = "") -> None:
    if not is_ui_alive(element):
        return
    try:
        if remove:
            element.classes(remove=remove)
        if add:
            element.classes(add=add)
    except Exception:
        pass


def safe_ui_set_text(element, text: str) -> None:
    if not is_ui_alive(element):
        return
    try:
        element.text = text
    except Exception:
        pass


def safe_ui_notify(message: str, *, type: str = "info", **kwargs) -> None:
    """ui.notify sin crash si el árbol se destruyó tras un await/refresh."""
    try:
        ui.notify(message, type=type, **kwargs)
    except RuntimeError:
        pass
    except Exception:
        pass


def begin_ongoing_notify(
    message: str,
    *,
    position: str = "center",
) -> object | None:
    """Notificación persistente de operación larga (LLM / orquestador)."""
    try:
        return ui.notify(message, type="ongoing", position=position, timeout=None)
    except Exception:
        return None


def dismiss_ongoing_notify(notification: object | None) -> None:
    if notification is None:
        return
    try:
        if hasattr(notification, "dismiss"):
            notification.dismiss()
    except Exception:
        pass


def safe_button_disabled(button, *, disabled: bool) -> None:
    """Evita doble clic en botones de recálculo (Quasar / NiceGUI)."""
    if not is_ui_alive(button):
        return
    try:
        if disabled:
            if hasattr(button, "disable"):
                button.disable()
            else:
                button.props("disable")
        elif hasattr(button, "enable"):
            button.enable()
        else:
            button.props(remove="disable")
    except Exception:
        pass