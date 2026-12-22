"""Cliente Supabase y repositorio SQLAlchemy. No arranca la interfaz."""

import os
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import selectinload, sessionmaker
from supabase import create_client

from agents.schemas import infer_parent_domain, normalize_snake_key
from database.models import (
    Base,
    Case,
    CaseEmbedding,
    CatalogChunk,
    Client,
    DocumentaryGap,
    DomainRubric,
    Evidence,
    FinOpsMetric,
    GemologyData,
    Lot,
    ReferenceCatalog,
    SystemAlert,
    UserProfile,
    VALID_CATALOG_STATUSES,
    VALID_GAP_STATUSES,
    VALID_USER_ROLES,
)

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY") or SUPABASE_KEY
DATABASE_URL = os.environ.get("DATABASE_URL")
# Bucket privado (public: False en Supabase). Acceso vía URLs firmadas únicamente.
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "evidence")


def _psycopg2_url(url: str | None) -> str | None:
    if not url:
        return url
    if url.startswith("postgresql+psycopg2://") or url.startswith("postgres+psycopg2://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    return url


supabase = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)
engine = create_engine(
    _psycopg2_url(DATABASE_URL),
    pool_pre_ping=True,
    pool_recycle=300,
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}


def init_db() -> None:
    """Crea tablas SQLAlchemy (p. ej. finops_metrics, system_alerts) y migraciones idempotentes."""
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        Base.metadata.create_all(bind=engine)
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE cases ADD COLUMN IF NOT EXISTS lot_id VARCHAR"))
            connection.execute(text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'cases_lot_id_fkey'
                    ) THEN
                        ALTER TABLE cases
                        ADD CONSTRAINT cases_lot_id_fkey
                        FOREIGN KEY (lot_id) REFERENCES lot(id) ON DELETE SET NULL;
                    END IF;
                END $$;
                """
            ))
            connection.execute(text(
                """
                ALTER TABLE gemology_data
                ALTER COLUMN raw_json TYPE JSONB
                USING raw_json::jsonb
                """
            ))
            connection.execute(text(
                "ALTER TABLE domain_rubrics ADD COLUMN IF NOT EXISTS parent_domain VARCHAR"
            ))
            connection.execute(text(
                """
                CREATE INDEX IF NOT EXISTS ix_domain_rubrics_parent_domain
                ON domain_rubrics (parent_domain)
                """
            ))
            connection.execute(text(
                """
                UPDATE domain_rubrics
                SET parent_domain = UPPER(split_part(replace(taxonomy_key, '-', '_'), '_', 1))
                WHERE parent_domain IS NULL OR parent_domain = ''
                """
            ))
            try:
                connection.execute(text(
                    """
                    CREATE INDEX IF NOT EXISTS ix_case_embeddings_hnsw
                    ON case_embeddings
                    USING hnsw (embedding vector_cosine_ops)
                    """
                ))
            except Exception:
                pass
            try:
                connection.execute(text(
                    """
                    CREATE INDEX IF NOT EXISTS ix_catalog_chunks_hnsw
                    ON catalog_chunks
                    USING hnsw (embedding vector_cosine_ops)
                    """
                ))
            except Exception:
                pass
        print("[DB] init_db: tablas sincronizadas (create_all + migraciones idempotentes).", flush=True)
    except Exception as exc:
        print(f"[DB] init_db: error no bloqueante en arranque: {exc}", flush=True)


def _session():
    return SessionLocal()


def _email_is_master_privileged(email: str) -> bool:
    mail = (email or "").strip().casefold()
    if not mail:
        return False
    for env_name in ("MASTER_EMAIL", "ADMIN_EMAIL"):
        privileged = (os.getenv(env_name) or "").strip().casefold()
        if privileged and mail == privileged:
            return True
    return False


def _resolve_default_role(email: str) -> str:
    from sqlalchemy import func

    if _email_is_master_privileged(email):
        return "master"
    with SessionLocal() as session:
        count = session.scalar(select(func.count()).select_from(UserProfile)) or 0
        if count == 0:
            return "admin"
    return "analyst"


def _profile_to_dict(profile: UserProfile) -> dict:
    return {
        "user_id": profile.user_id,
        "email": profile.email,
        "role": profile.role,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
    }


def _normalize_profile_email(email: str) -> str:
    return (email or "").strip().casefold()


def _format_finops_cost_usd(amount: float | None) -> str:
    return f"{float(amount or 0.0):.6f}"


def _count_master_profiles(session) -> int:
    from sqlalchemy import func

    return int(
        session.scalar(
            select(func.count()).select_from(UserProfile).where(UserProfile.role == "master")
        )
        or 0
    )


def _guard_last_master(
    session,
    profile: UserProfile,
    *,
    new_role: str | None = None,
    deleting: bool = False,
) -> None:
    if profile.role != "master":
        return
    masters = _count_master_profiles(session)
    if masters > 1:
        return
    if deleting or (new_role and new_role != "master"):
        raise ValueError("No se puede eliminar o degradar la última cuenta master del sistema.")


def find_user_profile(user_id: str | None, email: str | None) -> dict | None:
    """Localiza un perfil existente. No crea filas. Promueve `pending:` si llega el id real."""
    uid = (user_id or "").strip()
    mail = _normalize_profile_email(email or "")
    if not uid and not mail:
        return None
    with SessionLocal() as session:
        profile = session.get(UserProfile, uid) if uid else None
        if profile is None and mail:
            profile = session.scalar(select(UserProfile).where(UserProfile.email == mail))
        if profile is None:
            return None
        if uid and profile.user_id != uid and str(profile.user_id).startswith("pending:"):
            profile.user_id = uid
            session.commit()
            session.refresh(profile)
        session.expunge(profile)
        return _profile_to_dict(profile)


def get_or_create_user_profile(user_id: str, email: str) -> dict:
    """Perfil de acceso por rol. Primer usuario u ADMIN_EMAIL → admin; resto → analyst por defecto."""
    from datetime import datetime, timezone

    uid = (user_id or "").strip()
    mail = _normalize_profile_email(email)
    if not uid or not mail:
        raise ValueError("user_id y email son obligatorios para el perfil.")

    with SessionLocal() as session:
        profile = session.get(UserProfile, uid)
        if profile is None:
            profile = session.scalar(select(UserProfile).where(UserProfile.email == mail))
        if profile is None:
            role = _resolve_default_role(mail)
            profile = UserProfile(
                user_id=uid,
                email=mail,
                role=role if role in VALID_USER_ROLES else "analyst",
                created_at=datetime.now(timezone.utc),
            )
            session.add(profile)
            session.commit()
            session.refresh(profile)
        elif profile.email != mail:
            profile.email = mail
            session.commit()
            session.refresh(profile)
        if profile.user_id != uid and str(profile.user_id).startswith("pending:"):
            profile.user_id = uid
            session.commit()
            session.refresh(profile)
        if _email_is_master_privileged(mail) and profile.role == "admin":
            profile.role = "master"
            session.commit()
            session.refresh(profile)
        session.expunge(profile)
        return _profile_to_dict(profile)


def update_user_role(user_id: str, new_role: str) -> dict:
    role = (new_role or "").strip().lower()
    if role not in VALID_USER_ROLES:
        raise ValueError(f"Rol inválido: {new_role}. Use master, admin, analyst o viewer.")
    with SessionLocal() as session:
        profile = session.get(UserProfile, user_id)
        if profile is None:
            raise ValueError("Perfil de usuario no encontrado.")
        _guard_last_master(session, profile, new_role=role)
        profile.role = role
        session.commit()
        session.refresh(profile)
        session.expunge(profile)
        return _profile_to_dict(profile)


def create_user_profile(email: str, role: str, user_id: str | None = None) -> dict:
    """Alta o actualización idempotente de perfil por email (sin duplicar filas)."""
    from datetime import datetime, timezone

    mail = _normalize_profile_email(email)
    if not mail:
        raise ValueError("El email es obligatorio.")
    role_norm = (role or "").strip().lower()
    if role_norm not in VALID_USER_ROLES:
        raise ValueError(f"Rol inválido: {role}. Use master, admin, analyst o viewer.")
    real_uid = (user_id or "").strip()

    with SessionLocal() as session:
        profile = session.scalar(
            select(UserProfile).where(UserProfile.email == mail)
        )
        if profile is None:
            new_uid = real_uid if real_uid else f"pending:{uuid.uuid4().hex}"
            profile = UserProfile(
                user_id=new_uid,
                email=mail,
                role=role_norm,
                created_at=datetime.now(timezone.utc),
            )
            session.add(profile)
        else:
            profile.email = mail
            profile.role = role_norm
            if real_uid and str(profile.user_id).startswith("pending:"):
                profile.user_id = real_uid
        session.commit()
        session.refresh(profile)
        session.expunge(profile)
        return _profile_to_dict(profile)


def delete_user_profile(user_id: str) -> bool:
    """Elimina perfil; conserva finops_metrics y expedientes (user_email histórico sin FK)."""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id obligatorio para borrar perfil.")
    with SessionLocal() as session:
        profile = session.get(UserProfile, uid)
        if profile is None:
            return False
        _guard_last_master(session, profile, deleting=True)
        session.delete(profile)
        session.commit()
        return True


def _merge_unique_strings(existing: list | None, incoming: list | None) -> list:
    seen: set[str] = set()
    merged: list[str] = []
    for item in list(existing or []) + list(incoming or []):
        text = str(item or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged


def _merge_cad_guides(existing: str | None, incoming: str | None) -> str:
    base = (existing or "").strip()
    extra = (incoming or "").strip()
    if not extra:
        return base
    if not base:
        return extra
    if extra.casefold() in base.casefold():
        return base
    return f"{base}\n\n—\n\n{extra}"


def _match_rubric_row(session, taxonomy_key: str) -> DomainRubric | None:
    canonical = normalize_snake_key(taxonomy_key)
    if not canonical:
        return None
    rubric = session.get(DomainRubric, canonical)
    if rubric is not None:
        return rubric
    for row in session.scalars(select(DomainRubric)):
        if normalize_snake_key(row.taxonomy_key) == canonical:
            return row
    return None


def list_existing_rubrics_summary() -> list[dict]:
    """Catálogo compacto para triaje taxonómico (reutilizar antes de crear)."""
    with SessionLocal() as session:
        rows = list(session.scalars(select(DomainRubric).order_by(DomainRubric.parent_domain, DomainRubric.taxonomy_key)))
        summary = []
        for row in rows:
            parent = normalize_snake_key(row.parent_domain or infer_parent_domain(row.taxonomy_key))
            summary.append(
                {
                    "taxonomy_key": normalize_snake_key(row.taxonomy_key),
                    "parent_domain": parent,
                    "display_name": row.display_name,
                    "version": int(row.version or 1),
                }
            )
        session.expunge_all()
        return summary


def list_rubrics_by_parent_domain(parent_domain: str) -> list[DomainRubric]:
    parent = normalize_snake_key(parent_domain)
    if not parent:
        return []
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(DomainRubric)
                .where(DomainRubric.parent_domain == parent)
                .order_by(DomainRubric.taxonomy_key)
            )
        )
        if not rows:
            rows = [
                row
                for row in session.scalars(select(DomainRubric))
                if normalize_snake_key(row.parent_domain or infer_parent_domain(row.taxonomy_key)) == parent
            ]
        session.expunge_all()
        return rows


def get_domain_rubric(taxonomy_key: str) -> DomainRubric | None:
    if not (taxonomy_key or "").strip():
        return None
    with SessionLocal() as session:
        rubric = _match_rubric_row(session, taxonomy_key)
        if rubric is not None:
            session.expunge(rubric)
        return rubric


def upsert_domain_rubric(rubric_data: dict) -> DomainRubric:
    """Crea o versiona una rúbrica forense, fusionando criterios nuevos aprendidos."""
    from datetime import datetime, timezone

    payload = dict(rubric_data or {})
    key = normalize_snake_key(payload.get("taxonomy_key") or "")
    if not key:
        raise ValueError("taxonomy_key es obligatorio para upsert_domain_rubric")
    parent = normalize_snake_key(payload.get("parent_domain") or infer_parent_domain(key))

    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        existing = _match_rubric_row(session, key)
        if existing is None:
            rubric = DomainRubric(
                taxonomy_key=key,
                parent_domain=parent,
                display_name=str(payload.get("display_name") or key),
                version=1,
                inspection_checklist=list(payload.get("inspection_checklist") or []),
                authenticity_red_flags=list(payload.get("authenticity_red_flags") or []),
                cad_measurement_guide=str(payload.get("cad_measurement_guide") or ""),
                updated_at=now,
            )
            session.add(rubric)
            session.commit()
            session.refresh(rubric)
            session.expunge(rubric)
            return rubric

        if not existing.parent_domain:
            existing.parent_domain = parent
        elif payload.get("parent_domain"):
            existing.parent_domain = parent
        existing.version = int(existing.version or 1) + 1
        if payload.get("display_name"):
            existing.display_name = str(payload["display_name"])
        existing.inspection_checklist = _merge_unique_strings(
            existing.inspection_checklist,
            payload.get("inspection_checklist"),
        )
        existing.authenticity_red_flags = _merge_unique_strings(
            existing.authenticity_red_flags,
            payload.get("authenticity_red_flags"),
        )
        existing.cad_measurement_guide = _merge_cad_guides(
            existing.cad_measurement_guide,
            payload.get("cad_measurement_guide"),
        )
        existing.updated_at = now
        session.commit()
        session.refresh(existing)
        session.expunge(existing)
        return existing


def save_case(case: Case) -> Case:
    """Inserta o actualiza el expediente y sustituye gemología y evidencias vinculadas."""
    session = _session()
    try:
        existing = session.scalar(
            select(Case)
            .options(selectinload(Case.gemology_records), selectinload(Case.evidences))
            .where(Case.id == case.id)
        )
        if existing is None:
            session.add(case)
        else:
            for name in (
                "status",
                "custom_brand",
                "custom_title",
                "object_description",
                "intake_notes",
                "context_notes",
                "dictamen_text",
            ):
                setattr(existing, name, getattr(case, name))
            existing.gemology_records.clear()
            existing.evidences.clear()
            session.flush()
            for record in list(case.gemology_records or []):
                existing.gemology_records.append(GemologyData(
                    case_id=case.id,
                    applies=bool(record.applies),
                    subject=record.subject,
                    metal_kind=record.metal_kind,
                    metal_grams=record.metal_grams,
                    total_carats=record.total_carats,
                    valuation_eur=record.valuation_eur,
                    raw_json=record.raw_json,
                ))
            for record in list(case.evidences or []):
                existing.evidences.append(Evidence(
                    case_id=case.id,
                    storage_path=record.storage_path,
                    is_main=bool(record.is_main),
                ))
        session.commit()
        loaded = session.scalar(
            select(Case)
            .options(selectinload(Case.gemology_records), selectinload(Case.evidences))
            .where(Case.id == case.id)
        )
        session.expunge_all()
        return loaded
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def persist_orchestration_checkpoint(
    case_id: str,
    metadata: dict,
    *,
    dictamen_text: str | None = None,
    status: str | None = None,
) -> bool:
    """Persiste progreso parcial (RFI u otro halt) sin tocar evidencias en BD."""
    cid = (case_id or "").strip()
    if not cid:
        return False
    meta = dict(metadata or {})
    case = get_case(cid)
    if case is None:
        return False
    session = _session()
    try:
        row = session.scalar(
            select(Case)
            .options(selectinload(Case.gemology_records))
            .where(Case.id == cid)
        )
        if row is None:
            return False
        if status:
            row.status = status
        if dictamen_text is not None:
            row.dictamen_text = dictamen_text
        for col in ("custom_brand", "custom_title", "object_description", "intake_notes", "context_notes"):
            if col in meta and meta.get(col) is not None:
                setattr(row, col, meta.get(col))
        records = sorted(row.gemology_records or [], key=lambda r: r.id or 0)
        if not records:
            session.add(GemologyData(case_id=cid, raw_json={"_dossier": {}}))
            session.flush()
            records = sorted(row.gemology_records or [], key=lambda r: r.id or 0)
        raw = dict(records[0].raw_json or {})
        dossier = dict(raw.get("_dossier") or {})
        for key in (
            "forensic_report",
            "market_valuation_report",
            "logistics_arbitrage_report",
            "cad_blueprint",
            "question_answers",
            "resolved_questions",
            "domain_taxonomy",
            "expert_evidence",
            "global_audit_trail",
            "master_global_audit_trail",
            "workflow_state",
            "successful_queries",
            "resolved_audit_trail",
            "lens_visual_context",
            "lens_visual_matches",
            "lens_analyzed_paths",
        ):
            if key in meta:
                dossier[key] = meta.get(key)
        if "resolved_audit_trail" in meta or dossier.get("resolved_audit_trail"):
            from utils.resolved_audit_trail import merge_resolved_audit_trail

            dossier["resolved_audit_trail"] = merge_resolved_audit_trail(
                dossier.get("resolved_audit_trail"),
                meta.get("resolved_audit_trail"),
            )
        raw["_dossier"] = dossier
        records[0].raw_json = raw
        session.commit()
        print(f"[ORQUESTADOR] Checkpoint persistido en BD — {cid} · workflow={dossier.get('workflow_state')}", flush=True)
        return True
    except Exception as exc:
        session.rollback()
        print(f"[ORQUESTADOR] No se pudo persistir checkpoint ({cid}): {exc}", flush=True)
        return False
    finally:
        session.close()


def get_case(case_id: str) -> Case | None:
    session = _session()
    try:
        case = session.scalar(
            select(Case)
            .options(selectinload(Case.gemology_records), selectinload(Case.evidences))
            .where(Case.id == case_id)
        )
        if case is not None:
            session.expunge_all()
        return case
    finally:
        session.close()


def _expedient_metadata_from_case(case: Case | None) -> dict:
    """Metadatos completos del dossier (forense, mercado, logística) desde SQL."""
    if case is None:
        return {}
    records = sorted(case.gemology_records or [], key=lambda row: row.id or 0)
    evidences = sorted(case.evidences or [], key=lambda row: (not row.is_main, row.id or 0))
    raw = dict(records[0].raw_json or {}) if records else {}
    dossier = raw.pop("_dossier", {}) or {}
    if not isinstance(dossier, dict):
        dossier = {}
    main = next((row for row in evidences if row.is_main), None)
    image = main or (evidences[0] if evidences else None)
    created = case.created_at.timestamp() if case.created_at else 0
    return {
        "case_id": case.id,
        "status": case.status or "active",
        "custom_brand": case.custom_brand,
        "custom_title": case.custom_title,
        "object_description": case.object_description or "",
        "intake_notes": case.intake_notes or "",
        "context_notes": case.context_notes or "",
        "dictamen_text": case.dictamen_text or "",
        "image_path": image.storage_path if image else "",
        "evidence_urls": [row.storage_path for row in evidences if row.storage_path],
        "gemology_data": raw,
        "cad_blueprint": dossier.get("cad_blueprint") or {},
        "question_answers": dossier.get("question_answers") or {},
        "resolved_questions": dossier.get("resolved_questions") or [],
        "logistics_intelligence": dossier.get("logistics_intelligence") or {},
        "successful_queries": dossier.get("successful_queries") or [],
        "timestamp": dossier.get("timestamp") or created,
        "domain_taxonomy": dossier.get("domain_taxonomy") or "",
        "forensic_report": dossier.get("forensic_report") or {},
        "market_valuation_report": dossier.get("market_valuation_report") or {},
        "logistics_arbitrage_report": dossier.get("logistics_arbitrage_report") or {},
        "master_global_audit_trail": dossier.get("master_global_audit_trail") or [],
        "global_audit_trail": dossier.get("global_audit_trail") or [],
        "manual_jewelry_mode": dossier.get("manual_jewelry_mode"),
        "expert_evidence": dossier.get("expert_evidence") or [],
        "workflow_state": dossier.get("workflow_state") or "",
        "market_value_range": dossier.get("market_value_range") or "",
        "market_valuation_low": dossier.get("market_valuation_low"),
        "market_valuation_high": dossier.get("market_valuation_high"),
        "min_price": dossier.get("min_price"),
        "max_price": dossier.get("max_price"),
        "resolved_audit_trail": dossier.get("resolved_audit_trail") or [],
        "lens_visual_context": dossier.get("lens_visual_context") or "",
        "lens_visual_matches": dossier.get("lens_visual_matches") or [],
        "lens_analyzed_paths": dossier.get("lens_analyzed_paths") or [],
    }


def get_case_expedient_metadata(case_id: str) -> dict:
    cid = (case_id or "").strip()
    if not cid:
        return {}
    return _expedient_metadata_from_case(get_case(cid))


def list_cases() -> list[Case]:
    with SessionLocal() as session:
        cases = list(
            session.scalars(
                select(Case)
                .options(selectinload(Case.gemology_records), selectinload(Case.evidences))
                .order_by(Case.created_at.desc())
            )
        )
        session.expunge_all()
        return cases


def delete_case(case_id: str) -> bool:
    session = _session()
    try:
        case = session.get(Case, case_id)
        if case is None:
            return False
        session.delete(case)
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def save_gemology(record: GemologyData) -> GemologyData:
    session = _session()
    try:
        stored = session.merge(record)
        session.commit()
        session.refresh(stored)
        session.expunge(stored)
        return stored
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def save_evidence(record: Evidence) -> Evidence:
    session = _session()
    try:
        stored = session.merge(record)
        session.commit()
        session.refresh(stored)
        session.expunge(stored)
        return stored
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def create_client(
    name: str,
    email: str | None = None,
    company: str | None = None,
    phone: str | None = None,
    client_id: str | None = None,
) -> Client:
    cleaned = " ".join((name or "").split())
    if not cleaned:
        raise ValueError("El cliente necesita un nombre.")
    session = _session()
    try:
        client = Client(
            id=client_id or _new_id("CLT"),
            name=cleaned,
            email=(email or None),
            company=(company or None),
            phone=(phone or None),
        )
        session.add(client)
        session.commit()
        session.refresh(client)
        session.expunge(client)
        return client
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def list_clients() -> list[Client]:
    session = _session()
    try:
        clients = list(session.scalars(select(Client).order_by(Client.created_at.desc())))
        session.expunge_all()
        return clients
    finally:
        session.close()


def get_client(client_id: str) -> Client | None:
    session = _session()
    try:
        client = session.scalar(
            select(Client).options(selectinload(Client.lots)).where(Client.id == client_id)
        )
        if client is not None:
            session.expunge_all()
        return client
    finally:
        session.close()


def create_lot(
    title: str,
    client_id: str | None = None,
    reference_code: str | None = None,
    status: str = "open",
    lot_id: str | None = None,
) -> Lot:
    cleaned = " ".join((title or "").split())
    if not cleaned:
        raise ValueError("El lote necesita un título.")
    session = _session()
    try:
        lot = Lot(
            id=lot_id or _new_id("LOT"),
            client_id=client_id or None,
            title=cleaned,
            reference_code=(reference_code or None),
            status=status or "open",
        )
        session.add(lot)
        session.commit()
        session.refresh(lot)
        session.expunge(lot)
        return lot
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def list_lots() -> list[Lot]:
    session = _session()
    try:
        lots = list(
            session.scalars(
                select(Lot)
                .options(selectinload(Lot.client), selectinload(Lot.cases))
                .order_by(Lot.created_at.desc())
            )
        )
        session.expunge_all()
        return lots
    finally:
        session.close()


def get_lot(lot_id: str) -> Lot | None:
    session = _session()
    try:
        lot = session.scalar(
            select(Lot)
            .options(selectinload(Lot.client), selectinload(Lot.cases))
            .where(Lot.id == lot_id)
        )
        if lot is not None:
            session.expunge_all()
        return lot
    finally:
        session.close()


def assign_case_to_lot(case_id: str, lot_id: str | None) -> Case | None:
    """Vincula el expediente a un lote. lot_id vacío lo deja suelto."""
    session = _session()
    try:
        case = session.scalar(
            select(Case)
            .options(selectinload(Case.gemology_records), selectinload(Case.evidences))
            .where(Case.id == case_id)
        )
        if case is None:
            return None
        if lot_id:
            lot = session.get(Lot, lot_id)
            if lot is None:
                raise ValueError("El lote no existe.")
        case.lot_id = lot_id or None
        session.commit()
        session.refresh(case)
        session.expunge_all()
        return case
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _normalize_bucket_path(file_name: str) -> str:
    cleaned = str(file_name or "").lstrip("/")
    if cleaned.startswith("cases/"):
        return cleaned
    return f"cases/{cleaned}"


def _storage_bucket():
    return supabase.storage.from_(SUPABASE_BUCKET)


def _clean_storage_path_for_signing(storage_path: str) -> str:
    """Ruta de objeto dentro del bucket, sin prefijo duplicado del bucket."""
    path = (storage_path or "").strip().lstrip("/")
    if not path:
        return ""
    bucket = (SUPABASE_BUCKET or "evidence").strip("/")
    prefixes = (f"{bucket}/", "evidence/", "evidences/")
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if path.startswith(prefix):
                path = path[len(prefix):]
                changed = True
                break
    return path


def upload_evidence_to_storage(local_path: str, file_name: str) -> str:
    """Sube la foto al bucket privado SUPABASE_BUCKET y devuelve la ruta interna del objeto."""
    path = Path(local_path)
    object_path = _normalize_bucket_path(file_name)
    content_type = _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    payload = path.read_bytes()
    bucket = _storage_bucket()
    bucket.upload(
        object_path,
        payload,
        file_options={"content-type": content_type, "upsert": "true"},
    )
    return object_path


def upload_catalog_pdf_to_storage(local_path: str, catalog_id: str) -> str:
    """Sube un catálogo PDF al bucket privado bajo reference_catalogs/{catalog_id}.pdf."""
    cid = str(catalog_id or "").strip()
    if not cid:
        raise ValueError("catalog_id obligatorio para subir PDF de catálogo.")
    path = Path(local_path)
    object_path = f"reference_catalogs/{cid}.pdf"
    payload = path.read_bytes()
    bucket = _storage_bucket()
    bucket.upload(
        object_path,
        payload,
        file_options={"content-type": "application/pdf", "upsert": "true"},
    )
    return object_path


def download_catalog_pdf_from_storage(storage_ref: str, dest_path: str) -> str:
    """Descarga un PDF del bucket y lo escribe en dest_path."""
    clean_path = _clean_storage_path_for_signing(storage_ref)
    if not clean_path:
        raise ValueError("storage_ref vacío o inválido")
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = _storage_bucket().download(clean_path)
    if hasattr(data, "__await__"):
        raise RuntimeError("download asíncrono no soportado en catalog ingestor")
    payload = bytes(data) if data is not None else b""
    dest.write_bytes(payload)
    return str(dest)


def delete_catalog_pdf_from_storage(storage_ref: str | None) -> bool:
    clean_path = _clean_storage_path_for_signing(str(storage_ref or ""))
    if not clean_path:
        return False
    try:
        _storage_bucket().remove([clean_path])
        return True
    except Exception as exc:
        print(f"[STORAGE] delete_catalog_pdf_from_storage falló ({clean_path}): {exc}", flush=True)
        return False


def get_signed_evidence_url(storage_path: str, expires_in: int = 3600) -> str:
    """Devuelve una URL firmada temporal para rutas del bucket privado (no público)."""
    raw = (storage_path or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("http"):
        return raw
    clean_path = _clean_storage_path_for_signing(raw)
    if not clean_path:
        print(f"[get_signed_evidence_url] Ruta vacía tras limpiar: raw='{raw}'", flush=True)
        return ""
    try:
        res = _storage_bucket().create_signed_url(clean_path, expires_in)
        if isinstance(res, dict):
            url = res.get("signedURL") or res.get("signedUrl") or res.get("signed_url") or ""
        else:
            url = (
                getattr(res, "signedURL", None)
                or getattr(res, "signedUrl", None)
                or getattr(res, "signed_url", None)
                or ""
            )
        url = str(url or "").strip()
        if not url:
            print(
                f"[get_signed_evidence_url] Sin URL firmada para path='{clean_path}' (respuesta: {res!r})",
                flush=True,
            )
            return ""
        if url.startswith("/"):
            base = (SUPABASE_URL or "").rstrip("/")
            if base:
                url = f"{base}{url}"
        return url
    except Exception as exc:
        print(f"[get_signed_evidence_url] Fallo firmando path='{clean_path}': {exc}", flush=True)
        return ""


_EMBEDDING_DIM = 768
_EMBEDDING_MODEL_NAME = "gemini-embedding-001"
_genai_embed_client = None


def _embedding_genai_client():
    global _genai_embed_client
    if _genai_embed_client is not None:
        return _genai_embed_client
    try:
        from google import genai
        from src.research.ai_agent import resolve_gemini_api_key

        api_key = resolve_gemini_api_key()
        _genai_embed_client = genai.Client(api_key=api_key) if api_key else genai.Client()
        return _genai_embed_client
    except Exception as exc:
        print(f"[RAG] Cliente de embeddings no disponible: {exc}", flush=True)
        return None


def _vector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{float(v):.8f}" for v in values) + "]"


def generate_text_embedding(text: str) -> list[float]:
    """Vectoriza texto con Google GenAI (768d). Devuelve [] si falla."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    client = _embedding_genai_client()
    if client is None:
        return []
    from google.genai import types

    truncated = cleaned[:12000]
    try:
        response = client.models.embed_content(
            model=_EMBEDDING_MODEL_NAME,
            contents=truncated,
            config=types.EmbedContentConfig(output_dimensionality=_EMBEDDING_DIM),
        )
        vectors = getattr(response, "embeddings", None) or []
        if vectors:
            values = getattr(vectors[0], "values", None) or []
            if len(values) == _EMBEDDING_DIM:
                return [float(v) for v in values]
        single = getattr(response, "embedding", None)
        if single is not None:
            values = getattr(single, "values", None) or []
            if len(values) == _EMBEDDING_DIM:
                return [float(v) for v in values]
    except Exception as exc:
        print(f"[RAG] Embedding {_EMBEDDING_MODEL_NAME} falló: {exc}", flush=True)
    return []


_RAG_BRAND_ATTR_KEYS = ("marca", "brand", "maker", "casa", "autor", "taller")
_RAG_MODEL_ATTR_KEYS = ("modelo", "model", "referencia", "reference", "serie", "ref")
_RAG_NOTAS_MAX = 520
_RAG_APORTES_MAX = 960
_RAG_INSC_MAX = 420


def _pick_first_attr(attrs: dict, keys: tuple[str, ...]) -> str:
    if not isinstance(attrs, dict):
        return ""
    for key in keys:
        val = str(attrs.get(key) or "").strip()
        if val:
            return val
    return ""


def _compact_rag_notes(*chunks: str, max_len: int = _RAG_NOTAS_MAX) -> str:
    parts = [str(c).strip() for c in chunks if str(c or "").strip()]
    if not parts:
        return ""
    return " | ".join(parts)[:max_len]


def _normalize_rag_identity_token(value: str) -> str:
    """Token comparable para marca/modelo/referencia (conserva dígitos tipo 925/127)."""
    import re

    raw = str(value or "").strip().casefold()
    if not raw:
        return ""
    raw = re.sub(r"[^\w\s./\-]", " ", raw, flags=re.UNICODE)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw


def _rag_tokens_match(left: str, right: str) -> bool:
    a = _normalize_rag_identity_token(left)
    b = _normalize_rag_identity_token(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return True
    return False


def _collect_manual_intake_chunks(
    meta: dict,
    *,
    object_description: str = "",
    intake_notes: str = "",
    context_notes: str = "",
    custom_title: str = "",
) -> list[str]:
    """Aportes manuales del perito sin recortes que borren nombres propios o referencias."""
    m = dict(meta or {})
    chunks: list[str] = []
    for val in (
        custom_title or m.get("custom_title"),
        m.get("custom_brand"),
        object_description or m.get("object_description"),
        intake_notes or m.get("intake_notes"),
        context_notes or m.get("context_notes"),
    ):
        text = str(val or "").strip()
        if text:
            chunks.append(text)
    qa = m.get("question_answers")
    if isinstance(qa, dict):
        for question, answer in qa.items():
            q = str(question or "").strip()
            a = str(answer or "").strip()
            if q and a and a not in ("—", "-"):
                chunks.append(f"{q}: {a}")
    for row in m.get("resolved_questions") or []:
        if not isinstance(row, dict):
            continue
        q = str(row.get("pregunta_original") or row.get("question") or "").strip()
        a = str(row.get("respuesta_usuario") or row.get("answer") or "").strip()
        if q and a:
            chunks.append(f"{q}: {a}")
        elif a:
            chunks.append(a)
    forensic = m.get("forensic_report")
    if isinstance(forensic, dict):
        for row in forensic.get("preguntas_resueltas") or []:
            if not isinstance(row, dict):
                continue
            q = str(row.get("pregunta_original") or "").strip()
            a = str(row.get("respuesta_usuario") or "").strip()
            if a and a not in ("—", "-"):
                chunks.append(f"{q}: {a}" if q else a)
    try:
        from utils.expert_evidence import expert_evidence_synthesis

        synth = expert_evidence_synthesis(m.get("expert_evidence"))
        if synth.strip():
            chunks.append(synth)
    except Exception:
        pass
    return chunks


def _inscripciones_from_intake_notes(*note_chunks: str) -> str:
    import re

    joined = " ".join(str(c or "").strip() for c in note_chunks if str(c or "").strip())
    if not joined:
        return ""
    hits: list[str] = []
    for pattern in (
        r"\b9\d{2}\b",
        r"\b1[0-9]{2}\b",
        r"(?i)(punzon|poinçon|cuño|cuo|sello|inscrip\w*)\s*[:=]?\s*[^|;\n]{2,80}",
    ):
        for match in re.finditer(pattern, joined):
            snippet = match.group(0).strip()
            if snippet and snippet not in hits:
                hits.append(snippet)
            if len(hits) >= 6:
                break
        if len(hits) >= 6:
            break
    return "; ".join(hits)[:_RAG_INSC_MAX]


def _inscripciones_from_forensic(forensic: dict) -> str:
    if not isinstance(forensic, dict):
        return ""
    parts: list[str] = []
    attrs = forensic.get("key_attributes") or {}
    if isinstance(attrs, dict):
        for key, raw in attrs.items():
            key_l = str(key or "").casefold()
            if any(
                token in key_l
                for token in ("punzon", "cuño", "cuo", "inscrip", "sello", "serial", "serie", "poinçon")
            ):
                val = str(raw or "").strip()
                if val:
                    parts.append(f"{key}: {val}")
    serial = forensic.get("serial_decoding") or {}
    if isinstance(serial, dict):
        raw_serial = str(serial.get("serial_number_raw") or "").strip()
        if raw_serial:
            parts.append(f"serie {raw_serial}")
    for row in forensic.get("preguntas_resueltas") or []:
        if not isinstance(row, dict):
            continue
        ans = str(row.get("respuesta_usuario") or "").strip()
        if ans and ans not in ("—", "-"):
            q = str(row.get("pregunta_original") or "")[:60]
            parts.append(f"{q}→{ans[:80]}" if q else ans[:120])
        if len(parts) >= 8:
            break
    return "; ".join(parts)[:_RAG_INSC_MAX]


def build_rag_fingerprint_from_forensic(metadata: dict, forensic: dict) -> dict[str, str]:
    meta = dict(metadata or {})
    fore = dict(forensic or {})
    attrs = fore.get("key_attributes") or {}
    if not isinstance(attrs, dict):
        attrs = {}
    tipo = (
        str(fore.get("suggested_title") or "").strip()
        or str(fore.get("item_type") or "").strip()
        or str(fore.get("category_name") or "").strip()
        or str(attrs.get("tipologia_objeto") or attrs.get("tipologia") or "").strip()
        or str(meta.get("custom_title") or meta.get("object_description") or "").strip()
    )
    marca = _pick_first_attr(attrs, _RAG_BRAND_ATTR_KEYS) or str(meta.get("custom_brand") or "").strip()
    return {
        "tipo": tipo,
        "marca": marca,
        "modelo": _pick_first_attr(attrs, _RAG_MODEL_ATTR_KEYS),
        "taxonomy": str(fore.get("taxonomy_key") or meta.get("domain_taxonomy") or "").strip(),
        "materiales": ", ".join(str(m).strip() for m in (fore.get("primary_materials") or []) if str(m).strip()),
        "pureza": str(fore.get("purity_or_grade") or "").strip(),
        "peso_volumen": str(fore.get("estimated_weight_or_volume") or "").strip(),
        "inscripciones": _inscripciones_from_forensic(fore),
        "notas_clave": _compact_rag_notes(
            fore.get("technical_summary"),
            meta.get("intake_notes"),
            *(str(a).strip() for a in (fore.get("anomalies_detected") or [])[:2]),
        ),
        "aportes_manuales": _compact_rag_notes(
            *_collect_manual_intake_chunks(meta),
            max_len=_RAG_APORTES_MAX,
        ),
    }


def build_rag_fingerprint_from_intake(
    metadata: dict | None,
    *,
    object_description: str = "",
    intake_notes: str = "",
    context_notes: str = "",
    custom_title: str = "",
) -> dict[str, str]:
    meta = dict(metadata or {})
    forensic = meta.get("forensic_report")
    if isinstance(forensic, dict) and forensic:
        fp = build_rag_fingerprint_from_forensic(meta, forensic)
        manual = _collect_manual_intake_chunks(
            meta,
            object_description=object_description,
            intake_notes=intake_notes,
            context_notes=context_notes,
            custom_title=custom_title,
        )
        if manual:
            fp["aportes_manuales"] = _compact_rag_notes(*manual, max_len=_RAG_APORTES_MAX)
        return fp
    manual = _collect_manual_intake_chunks(
        meta,
        object_description=object_description,
        intake_notes=intake_notes,
        context_notes=context_notes,
        custom_title=custom_title,
    )
    inscripciones = _inscripciones_from_intake_notes(intake_notes, context_notes, *manual)
    return {
        "tipo": (
            custom_title or meta.get("custom_title") or object_description or meta.get("object_description") or ""
        ).strip(),
        "marca": str(meta.get("custom_brand") or "").strip(),
        "modelo": "",
        "taxonomy": str(meta.get("domain_taxonomy") or "").strip(),
        "materiales": "",
        "pureza": "",
        "peso_volumen": "",
        "inscripciones": inscripciones,
        "notas_clave": _compact_rag_notes(
            intake_notes,
            context_notes,
            object_description,
            max_len=_RAG_NOTAS_MAX,
        ),
        "aportes_manuales": _compact_rag_notes(*manual, max_len=_RAG_APORTES_MAX) if manual else "",
    }


def compose_rag_semantic_document(fingerprint: dict[str, str]) -> str:
    """Núcleo compartido consulta/indexación (sin dictamen ni mercado)."""
    fp = dict(fingerprint or {})
    rows = (
        ("Categoría/tipo", "tipo"),
        ("Marca/autor/taller", "marca"),
        ("Modelo/referencia", "modelo"),
        ("Taxonomía", "taxonomy"),
        ("Materiales", "materiales"),
        ("Pureza/grado", "pureza"),
        ("Peso/volumen", "peso_volumen"),
        ("Punzones/inscripciones", "inscripciones"),
        ("Notas clave", "notas_clave"),
        ("Aportes manuales", "aportes_manuales"),
    )
    lines: list[str] = []
    for label, key in rows:
        val = str(fp.get(key) or "").strip()
        if val and val.casefold() not in ("—", "-", "n/a", "na", "desconocido"):
            lines.append(f"{label}: {val}")
    return "\n".join(lines)


def compose_rag_intake_query_text(
    *,
    object_description: str = "",
    intake_notes: str = "",
    context_notes: str = "",
    custom_title: str = "",
    image_ref: str = "",
    expedient_meta: dict | None = None,
) -> str:
    """Texto de consulta pre-peritaje (mismo núcleo que indexación post-MoE)."""
    _ = image_ref  # no se vectoriza la URL de imagen (ruido asimétrico)
    meta = dict(expedient_meta or {})
    fp = build_rag_fingerprint_from_intake(
        meta,
        object_description=object_description or str(meta.get("object_description") or ""),
        intake_notes=intake_notes or str(meta.get("intake_notes") or ""),
        context_notes=context_notes or str(meta.get("context_notes") or ""),
        custom_title=custom_title or str(meta.get("custom_title") or ""),
    )
    return compose_rag_semantic_document(fp)


def historical_match_is_usable(expedient_metadata: dict | None, forensic_report: dict | None) -> tuple[bool, str]:
    meta = dict(expedient_metadata or {})
    forensic = dict(forensic_report or {}) if isinstance(forensic_report, dict) else {}
    if not forensic:
        return False, "forensic_report_ausente"
    if not str(forensic.get("technical_summary") or "").strip():
        return False, "forensic_report_sin_resumen_tecnico"
    dictamen = str(meta.get("dictamen_text") or "").strip()
    if not dictamen:
        return False, "dictamen_ausente"
    if dictamen.startswith("[ERR") or dictamen.startswith("Error"):
        return False, "dictamen_error"
    return True, "ok"


def compose_case_summary_for_embedding(case_id: str, metadata: dict, dictamen_text: str = "") -> str:
    """Huella forense compacta para pgvector (sin dictamen ni bloques de mercado)."""
    meta = dict(metadata or {})
    forensic = dict(meta.get("forensic_report") or {})
    fp = build_rag_fingerprint_from_forensic(meta, forensic)
    doc = compose_rag_semantic_document(fp)
    cid = (case_id or "").strip()
    if cid and doc:
        doc = f"{doc}\nRef interna: {cid}"
    elif cid:
        doc = f"Ref interna: {cid}"
    return doc.strip()


def expedient_eligible_for_rag_index(metadata: dict, dictamen_text: str = "") -> tuple[bool, str]:
    """Solo indexa expedientes consolidados (sin RFI ni dictamen roto)."""
    from utils.expedient_workflow import market_valuation_is_computed
    from utils.parsers import parse_dictamen_sections, pending_actionable_requests

    meta = dict(metadata or {})
    text = (dictamen_text or meta.get("dictamen_text") or "").strip()
    if not text:
        return False, "dictamen_vacio"
    if text.startswith("[ERR") or text.startswith("Error"):
        return False, "dictamen_error"
    forensic = meta.get("forensic_report") or {}
    if not isinstance(forensic, dict) or not forensic:
        return False, "forense_ausente"
    if not str(forensic.get("technical_summary") or "").strip():
        return False, "resumen_forense_vacio"
    alerts, _ = parse_dictamen_sections(text)
    if pending_actionable_requests(meta, alerts):
        return False, "expert_requests_pendientes"
    ws = str(meta.get("workflow_state") or "").upper()
    st = str(meta.get("status") or "").lower()
    if ws == "AWAITING_EXPERT" or st == "awaiting_expert":
        return False, "workflow_rfi"
    market = meta.get("market_valuation_report") or {}
    has_market = market_valuation_is_computed(market)
    consolidated = st in ("dictaminado", "active", "archived", "consolidated") or ws in (
        "COMPLETED",
        "DICTAMINADO",
    )
    if not has_market and not consolidated:
        return False, "sin_tasacion_ni_cierre"
    return True, "ok"


def resolve_expedient_taxonomy_key(metadata: dict) -> str | None:
    """Taxonomía real del peritaje; evita persistir GENERAL vacío."""
    meta = dict(metadata or {})
    forensic = meta.get("forensic_report") or {}
    if not isinstance(forensic, dict):
        forensic = {}
    raw = str(forensic.get("taxonomy_key") or meta.get("domain_taxonomy") or "").strip()
    if raw and raw.upper() not in ("GENERAL", "UNKNOWN"):
        return normalize_snake_key(raw)
    category = str(forensic.get("category_name") or "").strip()
    if category:
        return normalize_snake_key(category)
    return None


def sync_case_embedding_from_expedient(case_id: str, metadata: dict, dictamen_text: str = "") -> bool:
    """Indexa el expediente solo tras ForensicReport utilizable (fin del pipeline MoE)."""
    cid = (case_id or "").strip()
    if not cid:
        return False
    meta = dict(metadata or {})
    ok, reason = expedient_eligible_for_rag_index(meta, dictamen_text)
    if not ok:
        print(f"[RAG] Indexación omitida para {cid}: {reason}", flush=True)
        return False
    taxonomy = resolve_expedient_taxonomy_key(meta)
    if not taxonomy:
        print(f"[RAG] Indexación omitida para {cid}: taxonomía_indeterminada", flush=True)
        return False
    meta["domain_taxonomy"] = taxonomy
    summary = compose_case_summary_for_embedding(cid, meta, dictamen_text)
    if len(summary.strip()) < 24:
        print(f"[RAG] Indexación omitida para {cid}: resumen_embedding_corto", flush=True)
        return False
    return upsert_case_embedding(cid, taxonomy, summary)


def upsert_case_embedding(case_id: str, taxonomy_key: str, summary_text: str) -> bool:
    """Genera vector y persiste memoria RAG del expediente."""
    from datetime import datetime, timezone

    cid = (case_id or "").strip()
    summary = (summary_text or "").strip()
    if not cid or not summary:
        return False
    vector = generate_text_embedding(summary)
    if len(vector) != _EMBEDDING_DIM:
        print(f"[RAG] Embedding vacío o dimensión inválida para case {cid}", flush=True)
        return False

    taxonomy = normalize_snake_key(taxonomy_key) if (taxonomy_key or "").strip() else "GENERAL"
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        row = session.get(CaseEmbedding, cid)
        if row is None:
            row = CaseEmbedding(
                case_id=cid,
                taxonomy_key=taxonomy,
                summary_text=summary,
                embedding=vector,
                updated_at=now,
            )
            session.add(row)
        else:
            row.taxonomy_key = taxonomy
            row.summary_text = summary
            row.embedding = vector
            row.updated_at = now
        session.commit()
    print(f"[RAG] Expediente {cid} indexado en case_embeddings.", flush=True)
    return True


def _normalize_evidence_path(path: str) -> str:
    import os

    return os.path.normpath(str(path or "").strip())


def evidence_digest_for_path(path: str) -> str:
    """SHA-256 del fichero local de evidencia (vacío si no legible)."""
    import hashlib
    from pathlib import Path

    p = Path(str(path or "").strip())
    if not p.is_file():
        return ""
    try:
        digest = hashlib.sha256()
        with p.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def collect_expedient_evidence_paths(metadata: dict | None) -> list[str]:
    meta = dict(metadata or {})
    paths: list[str] = []
    for raw in (meta.get("image_path"), *(meta.get("evidence_urls") or [])):
        text = str(raw or "").strip()
        if text and text not in paths:
            paths.append(text)
    try:
        from utils.expert_evidence import expert_evidence_image_paths

        for p in expert_evidence_image_paths(meta.get("expert_evidence")):
            if p and p not in paths:
                paths.append(p)
    except Exception:
        pass
    return paths


def rag_evidence_identity_matches(
    query_paths: list[str] | None,
    candidate_metadata: dict | None,
) -> tuple[bool, str]:
    """Coincidencia determinista por misma ruta normalizada o mismo hash de fichero."""
    candidate_paths = collect_expedient_evidence_paths(candidate_metadata)
    if not query_paths or not candidate_paths:
        return False, "sin_rutas_comparables"
    norm_q = {_normalize_evidence_path(p) for p in query_paths if str(p or "").strip()}
    norm_c = {_normalize_evidence_path(p) for p in candidate_paths if str(p or "").strip()}
    if norm_q & norm_c:
        return True, "misma_ruta_evidencia"
    dig_q = {evidence_digest_for_path(p) for p in query_paths}
    dig_q.discard("")
    dig_c = {evidence_digest_for_path(p) for p in candidate_paths}
    dig_c.discard("")
    if dig_q & dig_c:
        return True, "mismo_hash_evidencia"
    return False, "evidencia_distinta"


def rag_identity_bypass_eligible(
    query_fingerprint: dict[str, str] | None,
    candidate_metadata: dict | None,
    similarity: float,
    similarity_threshold: float,
    *,
    query_evidence_paths: list[str] | None = None,
) -> tuple[bool, str]:
    """Bypass estricto: evidencia determinista o alta similitud + marca/modelo alineados."""
    sim = float(similarity)
    thr = float(similarity_threshold)
    meta = dict(candidate_metadata or {})
    qfp = dict(query_fingerprint or {})
    forensic = meta.get("forensic_report") if isinstance(meta.get("forensic_report"), dict) else {}
    cfp = build_rag_fingerprint_from_forensic(meta, forensic)

    ev_ok, ev_reason = rag_evidence_identity_matches(query_evidence_paths, meta)
    if ev_ok:
        usable, u_reason = historical_match_is_usable(meta, forensic)
        if usable:
            return True, ev_reason
        return False, f"evidencia_ok_pero_{u_reason}"

    if sim < thr:
        return False, "bajo_umbral_bypass"

    marca_q = str(qfp.get("marca") or "").strip()
    modelo_q = str(qfp.get("modelo") or "").strip()
    marca_c = str(cfp.get("marca") or meta.get("custom_brand") or "").strip()
    modelo_c = str(cfp.get("modelo") or "").strip()

    marca_ok = _rag_tokens_match(marca_q, marca_c) if marca_q and marca_c else False
    modelo_ok = _rag_tokens_match(modelo_q, modelo_c) if modelo_q and modelo_c else False
    if marca_ok and (modelo_ok or len(_normalize_rag_identity_token(modelo_q)) < 2):
        usable, reason = historical_match_is_usable(meta, forensic)
        if usable:
            return True, "marca_alineada_alta_similitud"
        return False, reason
    if modelo_ok and len(_normalize_rag_identity_token(modelo_q)) >= 3:
        usable, reason = historical_match_is_usable(meta, forensic)
        if usable:
            return True, "modelo_referencia_alineados"
        return False, reason
    return False, "identidad_insuficiente_para_bypass"


def _fetch_top_case_embedding_matches(
    query_embedding: list[float],
    *,
    limit: int = 3,
    exclude_case_id: str | None = None,
) -> list[dict]:
    q_literal = _vector_literal(query_embedding)
    exclude = (exclude_case_id or "").strip() or None
    sql = text(
        """
        SELECT
            ce.case_id,
            ce.taxonomy_key,
            ce.summary_text,
            c.custom_brand,
            c.custom_title,
            c.object_description,
            1 - (ce.embedding <=> CAST(:query_vec AS vector)) AS similarity
        FROM case_embeddings ce
        JOIN cases c ON c.id = ce.case_id
        WHERE (:exclude_id IS NULL OR ce.case_id <> :exclude_id)
        ORDER BY ce.embedding <=> CAST(:query_vec AS vector)
        LIMIT :result_limit
        """
    )
    with SessionLocal() as session:
        rows = session.execute(
            sql,
            {
                "query_vec": q_literal,
                "exclude_id": exclude,
                "result_limit": max(1, int(limit)),
            },
        ).mappings()
        out: list[dict] = []
        for row in rows:
            cid = str(row.get("case_id") or "").strip()
            if not cid:
                continue
            title = row.get("custom_title") or row.get("object_description") or cid
            out.append(
                {
                    "case_id": cid,
                    "taxonomy_key": row.get("taxonomy_key"),
                    "summary_text": row.get("summary_text") or "",
                    "similarity": float(row.get("similarity") or 0.0),
                    "brand": row.get("custom_brand") or "",
                    "title": title or "",
                }
            )
        return out


def _fetch_top_case_embedding_match(
    query_embedding: list[float],
    *,
    exclude_case_id: str | None = None,
) -> dict | None:
    rows = _fetch_top_case_embedding_matches(
        query_embedding,
        limit=1,
        exclude_case_id=exclude_case_id,
    )
    return rows[0] if rows else None


def search_historical_precedents(
    query_embedding: list[float],
    *,
    limit: int = 3,
    min_score: float = 0.72,
    exclude_case_id: str | None = None,
) -> list[dict]:
    """Memoria activa Top-K (similitud mínima configurable) para contexto de agentes."""
    if len(query_embedding) != _EMBEDDING_DIM:
        return []
    floor = float(min_score)
    top_k = max(1, int(limit))
    try:
        rows = _fetch_top_case_embedding_matches(
            query_embedding,
            limit=top_k + 5,
            exclude_case_id=exclude_case_id,
        )
        precedents: list[dict] = []
        for idx, row in enumerate(rows, start=1):
            sim = float(row.get("similarity") or 0.0)
            cid = str(row.get("case_id") or "")
            print(
                f"[RAG] precedente_rank={idx} case_id={cid} score={sim:.4f} min_score={floor:.4f}",
                flush=True,
            )
            if sim < floor:
                continue
            meta = get_case_expedient_metadata(cid)
            forensic = meta.get("forensic_report") if isinstance(meta.get("forensic_report"), dict) else {}
            tech = str(forensic.get("technical_summary") or "").strip()[:600]
            precedents.append(
                {
                    **row,
                    "technical_summary": tech,
                    "custom_brand": meta.get("custom_brand") or row.get("brand") or "",
                    "custom_title": meta.get("custom_title") or row.get("title") or "",
                }
            )
            if len(precedents) >= top_k:
                break
        if not precedents:
            print(
                f"[RAG] precedentes_activos=0 min_score={floor:.4f} top_k={top_k}",
                flush=True,
            )
        else:
            ids = ",".join(str(p.get("case_id") or "") for p in precedents)
            scores = ",".join(f"{float(p.get('similarity') or 0.0):.4f}" for p in precedents)
            print(
                f"[RAG] precedentes_activos={len(precedents)} cases=[{ids}] scores=[{scores}]",
                flush=True,
            )
        return precedents
    except Exception as exc:
        print(f"[RAG] precedentes_activos falló: {exc}", flush=True)
        return []


def search_similar_historical_case(
    query_embedding: list[float],
    threshold: float = 0.86,
    *,
    exclude_case_id: str | None = None,
    query_fingerprint: dict[str, str] | None = None,
    query_evidence_paths: list[str] | None = None,
) -> dict | None:
    """Bypass estricto: candidato #1 solo si identidad/evidencia o similitud+marca-modelo son seguros."""
    thr = float(threshold)
    if len(query_embedding) != _EMBEDDING_DIM:
        print(
            f"[RAG] top_score=None candidate=None threshold={thr:.4f} motivo=embedding_dimension_invalida",
            flush=True,
        )
        return None
    try:
        top = _fetch_top_case_embedding_match(query_embedding, exclude_case_id=exclude_case_id)
        if not top or not top.get("case_id"):
            print(
                f"[RAG] top_score=None candidate=None threshold={thr:.4f} motivo=galeria_vacia_o_sin_candidatos",
                flush=True,
            )
            return None
        similarity = float(top.get("similarity") or 0.0)
        candidate_id = str(top.get("case_id") or "")
        print(
            f"[RAG] top_score={similarity:.4f} candidate={candidate_id} threshold={thr:.4f}",
            flush=True,
        )
        meta = get_case_expedient_metadata(candidate_id)
        forensic = meta.get("forensic_report") or {}
        bypass_ok, bypass_reason = rag_identity_bypass_eligible(
            query_fingerprint,
            meta,
            similarity,
            thr,
            query_evidence_paths=query_evidence_paths,
        )
        if not bypass_ok:
            print(
                f"[RAG] sin_bypass candidate={candidate_id} top_score={similarity:.4f} "
                f"threshold={thr:.4f} motivo={bypass_reason}",
                flush=True,
            )
            return None
        print(
            f"[RAG] bypass_ok candidate={candidate_id} top_score={similarity:.4f} "
            f"threshold={thr:.4f} motivo={bypass_reason}",
            flush=True,
        )
        return {
            "case_id": candidate_id,
            "taxonomy_key": top.get("taxonomy_key"),
            "summary_text": top.get("summary_text") or "",
            "similarity": similarity,
            "expedient_metadata": meta,
            "forensic_report": forensic,
            "market_valuation_report": meta.get("market_valuation_report") or {},
            "logistics_arbitrage_report": meta.get("logistics_arbitrage_report") or {},
            "dictamen_text": meta.get("dictamen_text") or "",
        }
    except Exception as exc:
        print(
            f"[RAG] top_score=None candidate=None threshold={thr:.4f} motivo=error ({exc})",
            flush=True,
        )
        return None


def _taxonomy_family_prefix(taxonomy_key: str | None) -> str:
    """Familia de `ARTES_DECORATIVAS_PORCELANA` → `ARTES_DECORATIVAS`; `JOYERIA_ANILLO` → `JOYERIA`."""
    parts = [part for part in normalize_snake_key(taxonomy_key or "").split("_") if part]
    if len(parts) >= 3:
        return "_".join(parts[:2])
    if parts:
        return parts[0]
    return ""


def search_similar_cases(
    query_text: str,
    limit: int = 3,
    exclude_case_id: str | None = None,
    min_similarity: float = 0.0,
    taxonomy_key: str | None = None,
    only_completed: bool = False,
) -> list[dict]:
    """Búsqueda por similitud coseno en memoria vectorial de expedientes."""
    cleaned = (query_text or "").strip()
    if not cleaned:
        return []
    query_vector = generate_text_embedding(cleaned)
    if len(query_vector) != _EMBEDDING_DIM:
        return []

    q_literal = _vector_literal(query_vector)
    exclude = (exclude_case_id or "").strip() or None
    family = _taxonomy_family_prefix(taxonomy_key)
    try:
        similarity_floor = float(min_similarity or 0.0)
    except (TypeError, ValueError):
        similarity_floor = 0.0
    sql = text(
        """
        SELECT
            ce.case_id,
            ce.taxonomy_key,
            ce.summary_text,
            c.status,
            c.custom_brand,
            c.custom_title,
            c.object_description,
            c.dictamen_text,
            1 - (ce.embedding <=> CAST(:query_vec AS vector)) AS similarity
        FROM case_embeddings ce
        JOIN cases c ON c.id = ce.case_id
        WHERE (:exclude_id IS NULL OR ce.case_id <> :exclude_id)
          AND (
                :min_similarity <= 0
                OR (1 - (ce.embedding <=> CAST(:query_vec AS vector))) >= :min_similarity
          )
          AND (
                CAST(:only_completed AS boolean) IS NOT TRUE
                OR (
                    LOWER(COALESCE(c.status, '')) NOT IN ('draft', 'awaiting_expert', 'processing', 'error')
                    AND NULLIF(BTRIM(COALESCE(c.custom_title, c.object_description, '')), '') IS NOT NULL
                    AND UPPER(COALESCE(c.custom_title, '')) NOT LIKE '%SIN ARCHIVAR%'
                    AND UPPER(COALESCE(c.object_description, '')) NOT LIKE '%SIN ARCHIVAR%'
                )
          )
          AND (
                :family = ''
                OR ce.taxonomy_key = :family
                OR strpos(ce.taxonomy_key, :family || '_') = 1
          )
        ORDER BY ce.embedding <=> CAST(:query_vec AS vector)
        LIMIT :result_limit
        """
    )

    try:
        with SessionLocal() as session:
            rows = session.execute(
                sql,
                {
                    "query_vec": q_literal,
                    "exclude_id": exclude,
                    "min_similarity": similarity_floor,
                    "only_completed": bool(only_completed),
                    "family": family,
                    "result_limit": max(1, int(limit)),
                },
            ).mappings()
            results = []
            for row in rows:
                title = row.get("custom_title") or row.get("object_description") or row.get("case_id")
                results.append(
                    {
                        "case_id": row.get("case_id"),
                        "taxonomy_key": row.get("taxonomy_key"),
                        "status": row.get("status") or "",
                        "brand": row.get("custom_brand") or "",
                        "title": title or "",
                        "summary_text": row.get("summary_text") or "",
                        "dictamen_excerpt": (row.get("dictamen_text") or "")[:1200],
                        "similarity": float(row.get("similarity") or 0.0),
                    }
                )
            return results
    except Exception as exc:
        print(f"[RAG] search_similar_cases falló: {exc}", flush=True)
        return []


def _finops_metric_to_dict(row: FinOpsMetric) -> dict:
    return {
        "id": row.id,
        "case_id": row.case_id,
        "user_email": row.user_email,
        "agent_name": row.agent_name,
        "provider": getattr(row, "provider", None) or "gemini",
        "operation_type": getattr(row, "operation_type", None) or "llm_text",
        "model_name": row.model_name,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "credits_used": getattr(row, "credits_used", 0),
        "tool_calls_count": row.tool_calls_count,
        "execution_time_ms": row.execution_time_ms,
        "cost_usd": row.cost_usd,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _system_alert_to_dict(row: SystemAlert) -> dict:
    return {
        "id": row.id,
        "case_id": row.case_id,
        "user_email": row.user_email,
        "alert_type": row.alert_type,
        "severity": row.severity,
        "message": row.message,
        "metadata_json": row.metadata_json,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
    }


def log_finops_metric(
    agent_name: str,
    provider: str = "gemini",
    operation_type: str = "llm_text",
    tokens_in: int = 0,
    tokens_out: int = 0,
    credits_used: int = 0,
    tool_calls_count: int = 0,
    execution_time_ms: int = 0,
    case_id: str | None = None,
    user_email: str | None = None,
    model_name: str | None = None,
    cost_usd: float | None = None,
) -> int | None:
    calculated_cost = cost_usd
    if calculated_cost is None:
        calculated_cost = 0.0
        provider_norm = provider.strip().lower()

        if provider_norm == "gemini":
            calculated_cost = (tokens_in / 1_000_000) * 0.075 + (tokens_out / 1_000_000) * 0.30
        elif provider_norm == "serper":
            calculated_cost = credits_used * 0.001
        elif provider_norm == "serpapi":
            calculated_cost = credits_used * 0.010
        elif provider_norm == "openai":
            calculated_cost = (tokens_in / 1_000_000) * 0.020

    try:
        with SessionLocal() as session:
            metric = FinOpsMetric(
                case_id=case_id,
                user_email=user_email,
                agent_name=agent_name,
                provider=provider.strip().lower(),
                operation_type=operation_type,
                model_name=model_name,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                credits_used=credits_used,
                tool_calls_count=tool_calls_count,
                execution_time_ms=execution_time_ms,
                cost_usd=round(calculated_cost, 6),
            )
            session.add(metric)
            session.commit()
            return metric.id
    except Exception as e:
        print(f"[FINOPS_LEDGER] Error silencioso al registrar metrica: {e}")
        return None


def create_system_alert(
    alert_type: str,
    message: str,
    case_id: str | None = None,
    user_email: str | None = None,
    severity: str = "medium",
    metadata_json: dict | None = None,
) -> None:
    """Registra alerta sistémica en segundo plano (no bloqueante)."""
    try:
        row = SystemAlert(
            case_id=case_id,
            user_email=user_email,
            alert_type=alert_type,
            severity=severity or "medium",
            message=message,
            metadata_json=metadata_json,
            status="OPEN",
            created_at=datetime.now(timezone.utc),
        )
        with SessionLocal() as session:
            session.add(row)
            session.commit()
    except Exception as exc:
        print(f"[ALERTS] create_system_alert omitido: {exc}", flush=True)


def list_system_alerts(status: str | None = None, limit: int = 100) -> list[dict]:
    try:
        with SessionLocal() as session:
            stmt = select(SystemAlert).order_by(SystemAlert.created_at.desc()).limit(max(1, int(limit)))
            if status:
                stmt = stmt.where(SystemAlert.status == status)
            rows = session.scalars(stmt).all()
            return [_system_alert_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[ALERTS] list_system_alerts falló: {exc}", flush=True)
        return []


def resolve_system_alert(alert_id: int) -> bool:
    try:
        with SessionLocal() as session:
            row = session.get(SystemAlert, int(alert_id))
            if row is None:
                return False
            row.status = "RESOLVED"
            row.resolved_at = datetime.now(timezone.utc)
            session.commit()
            return True
    except Exception as exc:
        print(f"[ALERTS] resolve_system_alert falló: {exc}", flush=True)
        return False


def list_finops_metrics(limit: int = 200) -> list[dict]:
    try:
        with SessionLocal() as session:
            rows = session.scalars(
                select(FinOpsMetric).order_by(FinOpsMetric.created_at.desc()).limit(max(1, int(limit)))
            ).all()
            return [_finops_metric_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[FINOPS] list_finops_metrics falló: {exc}", flush=True)
        return []


def _finops_case_group_key(case_id: str | None) -> str:
    cid = (case_id or "").strip()
    return cid if cid else "SIN-EXPEDIENTE"


def _finops_resolved_user_email(rows: list[FinOpsMetric]) -> str:
    for row in rows:
        ue = (row.user_email or "").strip()
        if ue:
            return ue
    return "—"


def _case_display_title(case: Case | None) -> str:
    if case is None:
        return "—"
    title = (case.custom_title or "").strip()
    if title:
        return title
    return _truncate_finops_text(case.object_description or case.intake_notes or "", 80) or "—"


def _case_object_summary(case: Case | None) -> str:
    if case is None:
        return ""
    return _truncate_finops_text(
        case.object_description or case.custom_title or case.intake_notes or "",
        160,
    )


def _truncate_finops_text(value: str | None, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _trail_blob_to_text(blob) -> str:
    if blob is None:
        return ""
    if isinstance(blob, str):
        return blob
    if isinstance(blob, list):
        parts: list[str] = []
        for item in blob:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(" ".join(str(v) for v in item.values() if v is not None))
        return "\n".join(parts)
    if isinstance(blob, dict):
        return " ".join(str(v) for v in blob.values() if v is not None)
    return str(blob)


def _explicit_dossier_cost_usd(meta: dict) -> float | None:
    """Solo un coste numérico ya persistido. No se infiere de texto libre."""
    if not isinstance(meta, dict):
        return None
    for key in ("cost_usd", "finops_cost_usd", "total_cost_usd"):
        raw = meta.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return round(float(raw), 6)
    return None


def _extract_legacy_user_email(case: Case, meta: dict) -> str | None:
    import re

    labeled = re.compile(r"user_email\s*[:=]\s*([^\s,;<>]+@[^\s,;<>]+)", re.IGNORECASE)
    candidates: list[str] = []
    if isinstance(meta, dict):
        for key in ("user_email", "email"):
            value = meta.get(key)
            if isinstance(value, str) and "@" in value:
                candidates.append(value)
        for nested_key in (
            "forensic_report",
            "market_valuation_report",
            "logistics_arbitrage_report",
        ):
            nested = meta.get(nested_key)
            if isinstance(nested, dict):
                for key in ("user_email", "email"):
                    value = nested.get(key)
                    if isinstance(value, str) and "@" in value:
                        candidates.append(value)
        for trail_key in (
            "global_audit_trail",
            "master_global_audit_trail",
            "resolved_audit_trail",
        ):
            match = labeled.search(_trail_blob_to_text(meta.get(trail_key)))
            if match:
                candidates.append(match.group(1))
    for field in (getattr(case, "intake_notes", None), getattr(case, "context_notes", None)):
        match = labeled.search(str(field or ""))
        if match:
            candidates.append(match.group(1))
    if not candidates:
        return None
    mail = _normalize_profile_email(candidates[0].strip(".,;"))
    return mail or None


def _legacy_summary_from_case(case: Case) -> dict:
    meta: dict = {}
    try:
        loaded = _expedient_metadata_from_case(case)
        if isinstance(loaded, dict):
            meta = loaded
        records = sorted(getattr(case, "gemology_records", None) or [], key=lambda row: row.id or 0)
        raw = records[0].raw_json if records else None
        dossier = raw.get("_dossier") if isinstance(raw, dict) else None
        if isinstance(dossier, dict):
            for key in (
                "user_email",
                "email",
                "cost_usd",
                "finops_cost_usd",
                "total_cost_usd",
            ):
                if key in dossier and key not in meta:
                    meta[key] = dossier.get(key)
    except Exception as exc:
        print(f"[FINOPS] Metadatos legacy omitidos ({getattr(case, 'id', '')}): {exc}", flush=True)
        meta = {}
    email = "—"
    recovered_cost = 0.0
    try:
        found = _extract_legacy_user_email(case, meta)
        if found:
            email = found
        explicit = _explicit_dossier_cost_usd(meta)
        if explicit is not None:
            recovered_cost = explicit
    except Exception as exc:
        print(f"[FINOPS] Lectura legacy parcial ({getattr(case, 'id', '')}): {exc}", flush=True)
    created = case.created_at.isoformat() if getattr(case, "created_at", None) else None
    return {
        "case_id": case.id,
        "user_email": email,
        "started_at": created,
        "last_event_at": created,
        "total_time_ms": 0,
        "total_time_s": 0.0,
        "total_cost_usd": recovered_cost,
        "total_cost_usd_formatted": _format_finops_cost_usd(recovered_cost),
        "events_count": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "credits_used": 0,
        "steps": [],
        "is_legacy": True,
        "telemetry_status": "LEGACY_SIN_TELEMETRIA",
        "legacy_label": "Expediente histórico sin telemetría cronometrada",
        "case_title": _case_display_title(case),
        "object_summary": _case_object_summary(case),
    }


def _annotate_ledger_summary(summary: dict, case: Case | None) -> dict:
    summary["is_legacy"] = False
    summary["telemetry_status"] = "LEDGER"
    summary["legacy_label"] = ""
    summary["case_title"] = _case_display_title(case) if case is not None else str(summary.get("case_id") or "—")
    summary["object_summary"] = _case_object_summary(case)
    return summary


def _case_matches_id_filter(case_id: str, needle: str | None) -> bool:
    token = (needle or "").strip().casefold()
    if not token:
        return True
    return token in (case_id or "").casefold()


def _build_finops_case_summaries(
    session,
    *,
    case_id: str | None = None,
) -> list[dict]:
    groups = _load_finops_metrics_grouped(session, case_id_filter=case_id)
    cases = list(
        session.scalars(
            select(Case)
            .options(selectinload(Case.gemology_records))
            .order_by(Case.created_at.desc())
        ).all()
    )
    by_id = {(case.id or "").casefold(): case for case in cases if case.id}
    summaries: list[dict] = []
    seen: set[str] = set()
    for key, rows in groups.items():
        summary = _annotate_ledger_summary(
            _finops_case_summary_from_rows(key, rows),
            by_id.get((key or "").casefold()),
        )
        summaries.append(summary)
        if key and key != "SIN-EXPEDIENTE":
            seen.add(key.casefold())
    for case in cases:
        cid = (case.id or "").strip()
        if not cid or cid.casefold() in seen:
            continue
        if not _case_matches_id_filter(cid, case_id):
            continue
        try:
            summaries.append(_legacy_summary_from_case(case))
        except Exception as exc:
            print(f"[FINOPS] Expediente legacy omitido ({cid}): {exc}", flush=True)
    return summaries


def _filter_case_summaries(
    summaries: list[dict],
    *,
    user_email: str | None = None,
) -> list[dict]:
    if not user_email:
        return summaries
    filter_mail = _normalize_profile_email(user_email)
    if not filter_mail:
        return summaries
    return [
        row
        for row in summaries
        if row.get("user_email") not in (None, "", "—")
        and _normalize_profile_email(str(row.get("user_email"))) == filter_mail
    ]


def _finops_case_summary_from_rows(case_key: str, group_rows: list[FinOpsMetric]) -> dict:
    ordered = sorted(
        group_rows,
        key=lambda r: (
            r.created_at or datetime.min.replace(tzinfo=timezone.utc),
            r.id or 0,
        ),
    )
    resolved_ue = _finops_resolved_user_email(ordered)
    started = ordered[0].created_at if ordered else None
    last_evt = ordered[-1].created_at if ordered else None
    total_time_ms = sum(int(r.execution_time_ms or 0) for r in ordered)
    total_cost = round(sum(float(r.cost_usd or 0.0) for r in ordered), 6)
    steps: list[dict] = []
    for row in ordered:
        step = _finops_metric_to_dict(row)
        step["execution_time_s"] = round((row.execution_time_ms or 0) / 1000.0, 2)
        step["cost_usd_formatted"] = _format_finops_cost_usd(row.cost_usd)
        steps.append(step)
    return {
        "case_id": case_key,
        "user_email": resolved_ue,
        "started_at": started.isoformat() if started else None,
        "last_event_at": last_evt.isoformat() if last_evt else None,
        "total_time_ms": total_time_ms,
        "total_time_s": round(total_time_ms / 1000.0, 2),
        "total_cost_usd": total_cost,
        "total_cost_usd_formatted": _format_finops_cost_usd(total_cost),
        "events_count": len(ordered),
        "tokens_in": sum(int(r.tokens_in or 0) for r in ordered),
        "tokens_out": sum(int(r.tokens_out or 0) for r in ordered),
        "credits_used": sum(int(getattr(row, "credits_used", 0) or 0) for row in ordered),
        "steps": steps,
    }


def _load_finops_metrics_grouped(
    session,
    *,
    case_id_filter: str | None = None,
) -> dict[str, list[FinOpsMetric]]:
    stmt = select(FinOpsMetric).order_by(FinOpsMetric.created_at.asc(), FinOpsMetric.id.asc())
    if case_id_filter:
        needle = case_id_filter.strip()
        if needle:
            stmt = stmt.where(FinOpsMetric.case_id.ilike(f"%{needle}%"))
    rows = session.scalars(stmt).all()
    groups: dict[str, list[FinOpsMetric]] = {}
    for row in rows:
        key = _finops_case_group_key(row.case_id)
        groups.setdefault(key, []).append(row)
    return groups


def list_finops_case_summaries(
    user_email: str | None = None,
    case_id: str | None = None,
    limit: int = 100,
) -> list[dict]:
    try:
        with SessionLocal() as session:
            summaries = _build_finops_case_summaries(session, case_id=case_id)
        summaries = _filter_case_summaries(summaries, user_email=user_email)
        summaries.sort(
            key=lambda row: row.get("last_event_at") or row.get("started_at") or "",
            reverse=True,
        )
        return summaries[: max(1, int(limit))]
    except Exception as exc:
        print(f"[FINOPS] list_finops_case_summaries falló: {exc}", flush=True)
        return []


def _finops_user_aggregate_from_summaries(profile_email: str, summaries: list[dict]) -> dict:
    mail_norm = _normalize_profile_email(profile_email)
    events = 0
    cost = 0.0
    time_ms = 0
    case_ids: list[str] = []
    for summary in summaries:
        resolved = str(summary.get("user_email") or "—").strip()
        if not resolved or resolved == "—":
            continue
        if _normalize_profile_email(resolved) != mail_norm:
            continue
        case_key = str(summary.get("case_id") or "").strip()
        if case_key and case_key != "SIN-EXPEDIENTE":
            case_ids.append(case_key)
        if summary.get("is_legacy"):
            continue
        events += int(summary.get("events_count") or 0)
        cost += float(summary.get("total_cost_usd") or 0.0)
        time_ms += int(summary.get("total_time_ms") or 0)
    case_ids = list(dict.fromkeys(case_ids))
    cost_r = round(cost, 6)
    return {
        "finops_events": events,
        "finops_cost_usd": cost_r,
        "finops_cost_usd_formatted": _format_finops_cost_usd(cost_r),
        "finops_case_count": len(case_ids),
        "finops_total_time_ms": time_ms,
        "finops_total_time_s": round(time_ms / 1000.0, 2),
        "case_ids": case_ids,
    }


def list_user_profiles(limit: int = 100) -> list[dict]:
    try:
        with SessionLocal() as session:
            profiles = session.scalars(
                select(UserProfile)
                .order_by(UserProfile.created_at.desc())
                .limit(max(1, int(limit)))
            ).all()
            summaries = _build_finops_case_summaries(session, case_id=None)
            payload: list[dict] = []
            for profile in profiles:
                agg = _finops_user_aggregate_from_summaries(profile.email, summaries)
                payload.append(
                    {
                        "user_id": profile.user_id,
                        "email": profile.email,
                        "role": profile.role,
                        "created_at": profile.created_at.isoformat() if profile.created_at else None,
                        **agg,
                    }
                )
            return payload
    except Exception as exc:
        print(f"[DB] list_user_profiles falló: {exc}", flush=True)
        return []


def normalize_vault_key(value: str | None, fallback: str = "general") -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    decomposed = unicodedata.normalize("NFKD", raw)
    asciiish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", asciiish.lower())
    collapsed = " ".join(cleaned.split())
    return collapsed or fallback


def _documentary_gap_to_dict(row: DocumentaryGap) -> dict:
    return {
        "id": row.id,
        "brand_norm": row.brand_norm,
        "category_norm": row.category_norm,
        "display_brand": row.display_brand,
        "display_category": row.display_category,
        "hit_count": int(row.hit_count or 0),
        "last_case_id": row.last_case_id,
        "sample_title": row.sample_title,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _reference_catalog_to_dict(row: ReferenceCatalog, *, chunk_count: int = 0) -> dict:
    return {
        "id": row.id,
        "brand_norm": row.brand_norm,
        "category_norm": row.category_norm,
        "title": row.title,
        "publication_year": row.publication_year,
        "source_provider": row.source_provider,
        "source_url": row.source_url,
        "storage_ref": row.storage_ref,
        "status": row.status,
        "page_count": int(row.page_count or 0),
        "ocr_mode": row.ocr_mode,
        "quality_summary": row.quality_summary,
        "reviewed_by": row.reviewed_by,
        "chunk_count": int(chunk_count),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def record_documentary_gap(
    brand: str | None,
    category: str | None,
    *,
    case_id: str | None = None,
    sample_title: str | None = None,
) -> dict | None:
    display_brand = str(brand or "").strip() or "Sin marca identificada"
    display_category = str(category or "").strip() or "General"
    brand_norm = normalize_vault_key(display_brand, fallback="sin_marca")
    category_norm = normalize_vault_key(display_category, fallback="general")
    case_ref = (case_id or "").strip() or None
    title_sample = (sample_title or "").strip() or None
    now = datetime.now(timezone.utc)
    try:
        with SessionLocal() as session:
            row = session.scalar(
                select(DocumentaryGap).where(
                    DocumentaryGap.brand_norm == brand_norm,
                    DocumentaryGap.category_norm == category_norm,
                )
            )
            if row is None:
                row = DocumentaryGap(
                    id=f"gap_{uuid.uuid4().hex[:12]}",
                    brand_norm=brand_norm,
                    category_norm=category_norm,
                    display_brand=display_brand,
                    display_category=display_category,
                    hit_count=1,
                    last_case_id=case_ref,
                    sample_title=title_sample,
                    status="open",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.hit_count = int(row.hit_count or 0) + 1
                if case_ref:
                    row.last_case_id = case_ref
                if title_sample:
                    row.sample_title = title_sample
                row.updated_at = now
            session.commit()
            session.refresh(row)
            session.expunge(row)
            return _documentary_gap_to_dict(row)
    except Exception as exc:
        print(f"[VAULT] record_documentary_gap falló: {exc}", flush=True)
        return None


def list_documentary_gaps(status: str | None = None, limit: int = 100) -> list[dict]:
    try:
        with SessionLocal() as session:
            stmt = select(DocumentaryGap).order_by(
                DocumentaryGap.hit_count.desc(),
                DocumentaryGap.updated_at.desc(),
            )
            status_key = (status or "").strip().lower()
            if status_key and status_key != "all":
                stmt = stmt.where(DocumentaryGap.status == status_key)
            stmt = stmt.limit(max(1, int(limit)))
            rows = session.scalars(stmt).all()
            return [_documentary_gap_to_dict(row) for row in rows]
    except Exception as exc:
        print(f"[VAULT] list_documentary_gaps falló: {exc}", flush=True)
        return []


def update_documentary_gap_status(gap_id: str, status: str) -> bool:
    status_key = (status or "").strip().lower()
    if status_key not in VALID_GAP_STATUSES:
        return False
    gid = (gap_id or "").strip()
    if not gid:
        return False
    try:
        with SessionLocal() as session:
            row = session.get(DocumentaryGap, gid)
            if row is None:
                return False
            row.status = status_key
            row.updated_at = datetime.now(timezone.utc)
            session.commit()
            return True
    except Exception as exc:
        print(f"[VAULT] update_documentary_gap_status falló: {exc}", flush=True)
        return False


def list_reference_catalogs(status: str | None = None, limit: int = 100) -> list[dict]:
    try:
        with SessionLocal() as session:
            chunk_counts = (
                select(
                    CatalogChunk.catalog_id,
                    func.count(CatalogChunk.id).label("chunk_count"),
                )
                .group_by(CatalogChunk.catalog_id)
                .subquery()
            )
            stmt = (
                select(ReferenceCatalog, func.coalesce(chunk_counts.c.chunk_count, 0))
                .outerjoin(chunk_counts, ReferenceCatalog.id == chunk_counts.c.catalog_id)
                .order_by(ReferenceCatalog.updated_at.desc())
            )
            status_key = (status or "").strip().lower()
            if status_key and status_key != "all":
                stmt = stmt.where(ReferenceCatalog.status == status_key)
            stmt = stmt.limit(max(1, int(limit)))
            rows = session.execute(stmt).all()
            return [
                _reference_catalog_to_dict(catalog, chunk_count=int(count or 0))
                for catalog, count in rows
            ]
    except Exception as exc:
        print(f"[VAULT] list_reference_catalogs falló: {exc}", flush=True)
        return []


def update_reference_catalog_status(
    catalog_id: str,
    status: str,
    *,
    reviewed_by: str | None = None,
) -> bool:
    status_key = (status or "").strip().lower()
    if status_key not in VALID_CATALOG_STATUSES:
        return False
    cid = (catalog_id or "").strip()
    if not cid:
        return False
    try:
        with SessionLocal() as session:
            row = session.get(ReferenceCatalog, cid)
            if row is None:
                return False
            row.status = status_key
            if reviewed_by is not None:
                reviewer = (reviewed_by or "").strip()
                row.reviewed_by = reviewer or None
            row.updated_at = datetime.now(timezone.utc)
            session.commit()
            return True
    except Exception as exc:
        print(f"[VAULT] update_reference_catalog_status falló: {exc}", flush=True)
        return False


def create_reference_catalog(
    *,
    catalog_id: str | None = None,
    brand: str,
    category: str,
    title: str,
    publication_year: int | None = None,
    source_provider: str = "manual_upload",
    source_url: str | None = None,
    storage_ref: str | None = None,
    page_count: int = 0,
    ocr_mode: str = "pending",
    quality_summary: str | None = None,
    status: str = "quarantine",
) -> dict | None:
    display_brand = str(brand or "").strip() or "Sin marca identificada"
    display_category = str(category or "").strip() or "General"
    brand_norm = normalize_vault_key(display_brand, fallback="sin_marca")
    category_norm = normalize_vault_key(display_category, fallback="general")
    status_key = (status or "quarantine").strip().lower()
    if status_key not in VALID_CATALOG_STATUSES:
        status_key = "quarantine"
    cid = (catalog_id or "").strip() or f"cat_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    try:
        with SessionLocal() as session:
            row = ReferenceCatalog(
                id=cid,
                brand_norm=brand_norm,
                category_norm=category_norm,
                title=str(title or "").strip() or "Catálogo sin título",
                publication_year=publication_year,
                source_provider=(source_provider or "manual_upload").strip(),
                source_url=(source_url or "").strip() or None,
                storage_ref=(storage_ref or "").strip() or None,
                status=status_key,
                page_count=int(page_count or 0),
                ocr_mode=(ocr_mode or "pending").strip(),
                quality_summary=(quality_summary or "").strip() or None,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            session.expunge(row)
            return _reference_catalog_to_dict(row, chunk_count=0)
    except Exception as exc:
        print(f"[VAULT] create_reference_catalog falló: {exc}", flush=True)
        return None


def get_reference_catalog(catalog_id: str) -> dict | None:
    cid = (catalog_id or "").strip()
    if not cid:
        return None
    try:
        with SessionLocal() as session:
            row = session.get(ReferenceCatalog, cid)
            if row is None:
                return None
            chunk_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(CatalogChunk)
                    .where(CatalogChunk.catalog_id == cid)
                )
                or 0
            )
            session.expunge(row)
            return _reference_catalog_to_dict(row, chunk_count=chunk_count)
    except Exception as exc:
        print(f"[VAULT] get_reference_catalog falló: {exc}", flush=True)
        return None


def replace_catalog_chunks(catalog_id: str, chunks: list[dict]) -> int:
    cid = (catalog_id or "").strip()
    if not cid:
        return 0
    try:
        with SessionLocal() as session:
            session.execute(
                CatalogChunk.__table__.delete().where(CatalogChunk.catalog_id == cid)
            )
            inserted = 0
            now = datetime.now(timezone.utc)
            for item in chunks or []:
                if not isinstance(item, dict):
                    continue
                embedding = item.get("embedding")
                if not isinstance(embedding, list) or len(embedding) != _EMBEDDING_DIM:
                    continue
                text_body = str(item.get("content_text") or "").strip()
                if not text_body:
                    continue
                session.add(
                    CatalogChunk(
                        id=f"chk_{uuid.uuid4().hex[:12]}",
                        catalog_id=cid,
                        page_number=int(item.get("page_number") or 0),
                        section_title=(str(item.get("section_title") or "").strip() or None),
                        content_text=text_body,
                        embedding=[float(v) for v in embedding],
                        created_at=now,
                    )
                )
                inserted += 1
            session.commit()
            return inserted
    except Exception as exc:
        print(f"[VAULT] replace_catalog_chunks falló: {exc}", flush=True)
        return 0


def mark_matching_gap_covered(brand_norm: str, category_norm: str) -> bool:
    bkey = (brand_norm or "").strip()
    ckey = (category_norm or "").strip()
    if not bkey or not ckey:
        return False
    try:
        with SessionLocal() as session:
            row = session.scalar(
                select(DocumentaryGap).where(
                    DocumentaryGap.brand_norm == bkey,
                    DocumentaryGap.category_norm == ckey,
                    DocumentaryGap.status == "open",
                )
            )
            if row is None:
                return False
            row.status = "covered"
            row.updated_at = datetime.now(timezone.utc)
            session.commit()
            return True
    except Exception as exc:
        print(f"[VAULT] mark_matching_gap_covered falló: {exc}", flush=True)
        return False


def delete_reference_catalog(catalog_id: str) -> bool:
    cid = (catalog_id or "").strip()
    if not cid:
        return False
    storage_ref: str | None = None
    try:
        with SessionLocal() as session:
            row = session.get(ReferenceCatalog, cid)
            if row is None:
                return False
            storage_ref = row.storage_ref
            session.delete(row)
            session.commit()
        delete_catalog_pdf_from_storage(storage_ref)
        return True
    except Exception as exc:
        print(f"[VAULT] delete_reference_catalog falló: {exc}", flush=True)
        return False


def get_library_keeper_summary() -> dict:
    defaults = {
        "open_gaps": 0,
        "quarantine_catalogs": 0,
        "approved_catalogs": 0,
        "total_chunks": 0,
    }
    try:
        with SessionLocal() as session:
            open_gaps = int(
                session.scalar(
                    select(func.count())
                    .select_from(DocumentaryGap)
                    .where(DocumentaryGap.status == "open")
                )
                or 0
            )
            quarantine_catalogs = int(
                session.scalar(
                    select(func.count())
                    .select_from(ReferenceCatalog)
                    .where(ReferenceCatalog.status == "quarantine")
                )
                or 0
            )
            approved_catalogs = int(
                session.scalar(
                    select(func.count())
                    .select_from(ReferenceCatalog)
                    .where(ReferenceCatalog.status == "approved")
                )
                or 0
            )
            total_chunks = int(session.scalar(select(func.count()).select_from(CatalogChunk)) or 0)
            return {
                "open_gaps": open_gaps,
                "quarantine_catalogs": quarantine_catalogs,
                "approved_catalogs": approved_catalogs,
                "total_chunks": total_chunks,
            }
    except Exception as exc:
        print(f"[VAULT] get_library_keeper_summary falló: {exc}", flush=True)
        return dict(defaults)
