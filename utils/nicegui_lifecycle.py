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