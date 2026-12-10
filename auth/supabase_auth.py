"""Sesiones Supabase Auth integradas con NiceGUI `app.storage.user`."""

from __future__ import annotations

import os
import re
from typing import Any

from dotenv import load_dotenv
from nicegui import app
from supabase import create_client

from database.client import (
    SessionLocal,
    _guard_last_master,
    create_user_profile,
    delete_user_profile,
    find_user_profile,
    get_or_create_user_profile,
)
from database.models import UserProfile, VALID_USER_ROLES

load_dotenv()

_auth_client = None
_admin_auth_client = None
SESSION_KEY = "auth_session"
AUTH_FLASH_KEY = "auth_flash"
ROLE_LABELS = {
    "master": "MASTER",
    "admin": "ADMIN",
    "analyst": "ANALISTA",
    "viewer": "CONSULTA",
}


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def auth_bypass_local() -> bool:
    """Modo desarrollo: salta login si AUTH_BYPASS_LOCAL=true."""
    return _truthy(os.getenv("AUTH_BYPASS_LOCAL", "false"))


def _require_anon_credentials() -> tuple[str, str]:
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = (os.environ.get("SUPABASE_KEY") or "").strip()
    if not url or not key:
        raise RuntimeError(
            "Configura SUPABASE_URL y SUPABASE_KEY en .env para habilitar el acceso privado."
        )
    return url, key


def _fresh_auth_client():
    """Cliente aislado: no reutiliza la sesión GoTrue de otro usuario del proceso."""
    url, key = _require_anon_credentials()
    return create_client(url, key)


def get_auth_client():
    """Cliente anon de proceso. Las operaciones de login/logout usan un cliente nuevo."""
    global _auth_client
    if _auth_client is not None:
        return _auth_client
    url, key = _require_anon_credentials()
    _auth_client = create_client(url, key)
    return _auth_client


def get_admin_auth_client():
    """Cliente Supabase Auth con service role (operaciones admin)."""
    global _admin_auth_client
    if _admin_auth_client is not None:
        return _admin_auth_client
    url = os.environ.get("SUPABASE_URL")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url:
        raise RuntimeError("Configura SUPABASE_URL en Railway / .env.")
    if not service_key:
        raise RuntimeError(
            "Configura SUPABASE_SERVICE_ROLE_KEY en Railway / .env para operaciones administrativas de Auth."
        )
    _admin_auth_client = create_client(url, service_key)
    return _admin_auth_client


def _validate_admin_email(email: str) -> str:
    cleaned = (email or "").strip().casefold()
    if not cleaned or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cleaned):
        raise ValueError("Formato de email inválido.")
    return cleaned


def admin_create_user(email: str, password: str, role: str) -> dict:
    """Crea usuario en Supabase Auth (confirmado) y perfil en PostgreSQL."""
    cleaned_email = _validate_admin_email(email)
    if not password or len(password) < 8:
        raise ValueError("La contraseña debe tener al menos 8 caracteres.")
    role_norm = (role or "").strip().lower()
    if role_norm not in VALID_USER_ROLES:
        raise ValueError(f"Rol inválido: {role}. Use master, admin, analyst o viewer.")

    client = get_admin_auth_client()
    try:
        response = client.auth.admin.create_user(
            {"email": cleaned_email, "password": password, "email_confirm": True}
        )
    except Exception as exc:
        message = str(exc) or "No se pudo crear el usuario."
        lowered = message.casefold()
        if "already" in lowered or "registered" in lowered or "exists" in lowered:
            raise ValueError(
                f"El correo {cleaned_email} ya está registrado en Supabase Auth."
            ) from exc
        raise ValueError(f"No se pudo crear el usuario en Supabase Auth: {message}") from exc

    user = getattr(response, "user", None) or (response if isinstance(response, dict) else {}).get("user")
    user_id = _read_attr(user, "id")
    if not user_id:
        raise ValueError("Supabase Auth no devolvió identificador de usuario.")

    return create_user_profile(cleaned_email, role_norm, user_id=str(user_id))


def admin_delete_user(user_id: str) -> bool:
    """Revoca Auth en Supabase (si aplica) y elimina perfil; conserva FinOps y expedientes."""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id obligatorio para borrar usuario.")

    with SessionLocal() as session:
        profile = session.get(UserProfile, uid)
        if profile is None:
            return False
        _guard_last_master(session, profile, deleting=True)
        session.expunge(profile)

    if not uid.startswith("pending:"):
        client = get_admin_auth_client()
        try:
            client.auth.admin.delete_user(uid)
        except Exception as exc:
            message = str(exc) or "Error desconocido"
            raise ValueError(f"No se pudo eliminar el usuario en Supabase Auth: {message}") from exc

    return delete_user_profile(uid)


def _read_attr(source: Any, name: str) -> Any:
    if source is None:
        return None
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _session_payload(session: Any, user: Any) -> dict:
    return {
        "access_token": _read_attr(session, "access_token"),
        "refresh_token": _read_attr(session, "refresh_token"),
        "expires_at": _read_attr(session, "expires_at"),
        "user": {
            "id": _read_attr(user, "id"),
            "email": _read_attr(user, "email"),
        },
    }


def _expected_invite_code() -> str:
    return (os.getenv("CH_INVITE_CODE") or "CH-ARCHIVE-2026").strip()


def _attach_profile_to_session(payload: dict) -> dict:
    user = payload.get("user") or {}
    user_id = user.get("id")
    email = user.get("email") or ""
    profile = get_or_create_user_profile(user_id, email)
    payload["role"] = (profile.get("role") or "viewer").strip().lower()
    payload["email"] = profile.get("email") or email
    if isinstance(payload.get("user"), dict):
        payload["user"]["id"] = profile.get("user_id") or user_id
        payload["user"]["email"] = payload["email"]
    app.storage.user[SESSION_KEY] = payload
    app.storage.user.pop(AUTH_FLASH_KEY, None)
    return payload


def clear_local_session() -> None:
    """Borra la sesión NiceGUI aunque el cierre remoto de Auth falle."""
    try:
        store = app.storage.user
    except Exception:
        return
    store.pop(SESSION_KEY, None)
    store.pop("bypass_local", None)


def set_auth_flash(message: str, *, replace: bool = True) -> None:
    text = (message or "").strip()
    if not text:
        return
    try:
        if not replace and (app.storage.user.get(AUTH_FLASH_KEY) or "").strip():
            return
        app.storage.user[AUTH_FLASH_KEY] = text
    except Exception:
        return


def consume_auth_flash() -> str | None:
    try:
        message = app.storage.user.pop(AUTH_FLASH_KEY, None)
    except Exception:
        return None
    text = (message or "").strip()
    return text or None


def sync_stored_session() -> dict | None:
    """Relee rol y email desde user_profiles. Invalida la sesión si el perfil ya no existe."""
    if auth_bypass_local():
        return {"role": "master", "email": None, "bypass": True}
    try:
        stored = dict(app.storage.user.get(SESSION_KEY) or {})
    except Exception:
        return None
    if not stored.get("access_token"):
        return None
    user = stored.get("user") if isinstance(stored.get("user"), dict) else {}
    uid = str(user.get("id") or "").strip()
    email = (stored.get("email") or user.get("email") or "").strip()
    if not uid and not email:
        clear_local_session()
        set_auth_flash("La sesión no contiene un usuario válido. Identifícate de nuevo.")
        return None
    try:
        profile = find_user_profile(uid, email)
    except Exception as exc:
        print(f"[AUTH] No se pudo refrescar el perfil; se conserva la sesión local: {exc}", flush=True)
        return stored
    if profile is None:
        clear_local_session()
        set_auth_flash("La sesión ya no corresponde a un perfil activo. Identifícate de nuevo.")
        return None
    role = (profile.get("role") or "viewer").strip().lower()
    if role not in ROLE_LABELS:
        role = "viewer"
    stored["role"] = role
    stored["email"] = profile.get("email") or email
    stored["user"] = {
        "id": profile.get("user_id") or uid,
        "email": stored["email"],
    }
    try:
        app.storage.user[SESSION_KEY] = stored
    except Exception as exc:
        print(f"[AUTH] No se pudo escribir la sesión sincronizada: {exc}", flush=True)
        return None
    return stored


def ensure_authenticated() -> bool:
    return sync_stored_session() is not None


def get_current_role() -> str:
    if auth_bypass_local():
        return "master"
    session = app.storage.user.get(SESSION_KEY) or {}
    role = (session.get("role") or "viewer").strip().lower()
    return role if role in ROLE_LABELS else "viewer"


def get_current_user_email() -> str | None:
    """Email de la sesión NiceGUI; None fuera de contexto de request/slot UI."""
    try:
        session = app.storage.user.get(SESSION_KEY) or {}
        email = (session.get("email") or "").strip()
        return email or None
    except Exception:
        return None


def role_display_label(role: str | None = None) -> str:
    return ROLE_LABELS.get((role or get_current_role()).lower(), "CONSULTA")


def is_master() -> bool:
    return get_current_role() == "master"


def can_investigate() -> bool:
    return get_current_role() in {"master", "admin", "analyst"}


def can_save_expedient() -> bool:
    return get_current_role() in {"master", "admin", "analyst"}


def is_admin_user() -> bool:
    """Caja negra y operaciones de auditoría restringidas a administradores."""
    return get_current_role() == "admin"


def can_delete_in_archive() -> bool:
    return get_current_role() in {"master", "admin"}


def can_manage_lots() -> bool:
    return get_current_role() in {"master", "admin"}


def sign_in_with_email(email: str, password: str) -> dict:
    """Autentica con Supabase Auth y persiste la sesión en `app.storage.user`."""
    cleaned_email = (email or "").strip()
    if not cleaned_email or not password:
        raise ValueError("Introduce email y contraseña válidos.")

    try:
        client = _fresh_auth_client()
    except RuntimeError:
        raise
    try:
        response = client.auth.sign_in_with_password(
            {"email": cleaned_email, "password": password}
        )
    except Exception as exc:
        message = str(exc) or "Credenciales inválidas."
        lowered = message.casefold()
        if "invalid" in lowered or "credentials" in lowered:
            raise ValueError("Credenciales inválidas. Verifique email y contraseña.") from exc
        if "email not confirmed" in lowered or "not confirmed" in lowered:
            raise ValueError("El email aún no está confirmado en Supabase Auth.") from exc
        raise ValueError(f"No se pudo iniciar sesión: {message}") from exc

    session = getattr(response, "session", None)
    user = getattr(response, "user", None)
    if session is None or user is None:
        raise ValueError("Credenciales inválidas. No se recibió sesión activa.")

    payload = _session_payload(session, user)
    if not payload.get("access_token"):
        raise ValueError("Credenciales inválidas. Token de acceso ausente.")

    try:
        return _attach_profile_to_session(payload)
    except Exception as exc:
        clear_local_session()
        raise ValueError(
            f"Auth aceptó las credenciales, pero el perfil no pudo sincronizarse: {exc}"
        ) from exc


def sign_up_with_email(email: str, password: str, invite_code: str) -> dict:
    """Registro con código de invitación y creación de perfil en PostgreSQL."""
    cleaned_email = (email or "").strip()
    if not cleaned_email or not password:
        raise ValueError("Introduce email y contraseña válidos.")
    if len(password) < 8:
        raise ValueError("La contraseña debe tener al menos 8 caracteres.")

    expected = _expected_invite_code()
    if (invite_code or "").strip() != expected:
        raise ValueError("Código de invitación inválido.")

    try:
        client = _fresh_auth_client()
    except RuntimeError:
        raise
    try:
        response = client.auth.sign_up({"email": cleaned_email, "password": password})
    except Exception as exc:
        raise ValueError(f"No se pudo completar el registro: {exc}") from exc

    user = getattr(response, "user", None)
    user_id = _read_attr(user, "id")
    user_email = _read_attr(user, "email") or cleaned_email
    if not user_id:
        raise ValueError("Registro incompleto: no se recibió identificador de usuario.")

    get_or_create_user_profile(user_id, user_email)

    session = getattr(response, "session", None)
    if session is not None and _read_attr(session, "access_token"):
        payload = _session_payload(session, user)
        return _attach_profile_to_session(payload)

    return {"status": "pending_confirmation", "email": user_email, "user_id": user_id}


def sign_out(access_token: str | None = None) -> None:
    """Cierra la sesión de este navegador sin revocar el cliente compartido de otros usuarios."""
    stored: dict = {}
    try:
        raw = app.storage.user.get(SESSION_KEY) or {}
        stored = dict(raw) if isinstance(raw, dict) else {}
    except Exception as exc:
        print(f"[AUTH] No se pudo leer la sesión local al cerrar: {exc}", flush=True)

    token = access_token or stored.get("access_token")
    refresh = stored.get("refresh_token")
    try:
        if token and refresh:
            client = _fresh_auth_client()
            client.auth.set_session(token, refresh)
            client.auth.sign_out()
    except RuntimeError as exc:
        print(f"[AUTH] Cierre remoto omitido: {exc}", flush=True)
    except Exception as exc:
        print(f"[AUTH] Supabase no confirmó el cierre remoto: {exc}", flush=True)
    finally:
        clear_local_session()


def is_authenticated() -> bool:
    return ensure_authenticated()