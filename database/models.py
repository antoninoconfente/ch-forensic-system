"""Modelos relacionales del expediente. No tocan la interfaz ni los ficheros locales."""

from datetime import datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


VALID_USER_ROLES = frozenset({"master", "admin", "analyst", "viewer"})
VALID_GAP_STATUSES = frozenset({"open", "covered", "dismissed"})
VALID_CATALOG_STATUSES = frozenset({"quarantine", "approved", "rejected"})


class UserProfile(Base):
    __tablename__ = "user_profiles"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    role: Mapped[str] = mapped_column(String, default="viewer")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class Client(Base):
    __tablename__ = "client"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    company: Mapped[str | None] = mapped_column(String, nullable=True)
    phone: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    lots: Mapped[list["Lot"]] = relationship(back_populates="client")


class Lot(Base):
    __tablename__ = "lot"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    client_id: Mapped[str | None] = mapped_column(ForeignKey("client.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    reference_code: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="open")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    client: Mapped[Client | None] = relationship(back_populates="lots")
    cases: Mapped[list["Case"]] = relationship(back_populates="lot")


class Case(Base):
    __tablename__ = "cases"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    custom_brand: Mapped[str | None] = mapped_column(String, nullable=True)
    custom_title: Mapped[str | None] = mapped_column(String, nullable=True)
    object_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    intake_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    dictamen_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    lot_id: Mapped[str | None] = mapped_column(ForeignKey("lot.id", ondelete="SET NULL"), nullable=True)

    lot: Mapped["Lot | None"] = relationship(back_populates="cases")
    gemology_records: Mapped[list["GemologyData"]] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
    )
    evidences: Mapped[list["Evidence"]] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
    )
    embedding: Mapped["CaseEmbedding | None"] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
        uselist=False,
    )


class GemologyData(Base):
    __tablename__ = "gemology_data"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id", ondelete="CASCADE"), index=True)
    applies: Mapped[bool] = mapped_column(Boolean, default=False)
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    metal_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    metal_grams: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_carats: Mapped[float | None] = mapped_column(Float, nullable=True)
    valuation_eur: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    case: Mapped[Case] = relationship(back_populates="gemology_records")


class CaseEmbedding(Base):
    """Memoria semántica por expediente (pgvector, 768d — gemini-embedding-001)."""

    __tablename__ = "case_embeddings"

    case_id: Mapped[str] = mapped_column(
        ForeignKey("cases.id", ondelete="CASCADE"),
        primary_key=True,
    )
    taxonomy_key: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding: Mapped[list] = mapped_column(Vector(768), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    case: Mapped["Case"] = relationship(back_populates="embedding")


class DomainRubric(Base):
    __tablename__ = "domain_rubrics"

    taxonomy_key: Mapped[str] = mapped_column(String, primary_key=True)
    parent_domain: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    inspection_checklist: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    authenticity_red_flags: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    cad_measurement_guide: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class Evidence(Base):
    __tablename__ = "evidences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id", ondelete="CASCADE"), index=True)
    storage_path: Mapped[str] = mapped_column(String)
    is_main: Mapped[bool] = mapped_column(Boolean, default=False)

    case: Mapped[Case] = relationship(back_populates="evidences")


class FinOpsMetric(Base):
    __tablename__ = "finops_metrics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    case_id = Column(String, index=True, nullable=True)
    user_email = Column(String, index=True, nullable=True)

    agent_name = Column(String, nullable=False)

    provider = Column(String, nullable=False, default="gemini")
    operation_type = Column(String, nullable=False, default="llm_text")
    model_name = Column(String, nullable=True)

    tokens_in = Column(Integer, default=0)
    tokens_out = Column(Integer, default=0)
    credits_used = Column(Integer, default=0)
    tool_calls_count = Column(Integer, default=0)

    execution_time_ms = Column(Integer, default=0)
    cost_usd = Column(Float, default=0.0)

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class SystemAlert(Base):
    __tablename__ = "system_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    user_email: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    alert_type: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str] = mapped_column(String, default="medium")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String, default="OPEN", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentaryGap(Base):
    """Radar de lagunas: marca × categoría sin referencia documental verificada."""

    __tablename__ = "documentary_gaps"
    __table_args__ = (
        UniqueConstraint("brand_norm", "category_norm", name="uq_documentary_gaps_brand_category"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    brand_norm: Mapped[str] = mapped_column(String, index=True, nullable=False)
    category_norm: Mapped[str] = mapped_column(String, index=True, nullable=False)
    display_brand: Mapped[str] = mapped_column(String, nullable=False)
    display_category: Mapped[str] = mapped_column(String, nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    last_case_id: Mapped[str | None] = mapped_column(String, nullable=True)
    sample_title: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="open", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )


class ReferenceCatalog(Base):
    """Bóveda documental: catálogos de referencia (cuarentena hasta aprobación)."""

    __tablename__ = "reference_catalogs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    brand_norm: Mapped[str] = mapped_column(String, index=True, nullable=False)
    category_norm: Mapped[str] = mapped_column(String, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    publication_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_provider: Mapped[str] = mapped_column(String, default="manual_upload", nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, default="quarantine", index=True, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ocr_mode: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    quality_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )
    chunks: Mapped[list["CatalogChunk"]] = relationship(
        back_populates="catalog",
        cascade="all, delete-orphan",
    )


class CatalogChunk(Base):
    """Fragmento vectorizado de un catálogo (pgvector 768d)."""

    __tablename__ = "catalog_chunks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    catalog_id: Mapped[str] = mapped_column(
        ForeignKey("reference_catalogs.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str | None] = mapped_column(String, nullable=True)
    content_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list] = mapped_column(Vector(768), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    catalog: Mapped["ReferenceCatalog"] = relationship(back_populates="chunks")
