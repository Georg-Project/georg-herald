from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class UserRole(enum.StrEnum):
    ADMIN = "admin"
    SENDER = "sender"
    VIEWER = "viewer"


class CallerIdAttestation(enum.StrEnum):
    PLIVO_DID = "plivo_did"
    VERIFIED_EXTERNAL = "verified_external"
    UNKNOWN = "unknown"


class Sms10DlcStatus(enum.StrEnum):
    UNCONFIGURED = "unconfigured"
    PENDING = "pending"
    VERIFIED = "verified"


class AudioSource(enum.StrEnum):
    UPLOAD = "upload"
    RECORDING = "recording"


class DncChannel(enum.StrEnum):
    VOICE = "voice"
    SMS = "sms"
    ALL = "all"


class DncSource(enum.StrEnum):
    MANUAL = "manual"
    DTMF = "dtmf"
    SMS_STOP = "sms_stop"


class BlastChannel(enum.StrEnum):
    VOICE = "voice"
    SMS = "sms"


class BlastStatus(enum.StrEnum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class RecipientStatus(enum.StrEnum):
    QUEUED = "queued"
    DIALING = "dialing"
    ANSWERED = "answered"
    VOICEMAIL_RESTARTED = "voicemail_restarted"
    COMPLETED = "completed"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DNC_SKIPPED = "dnc_skipped"


class DialInSessionStatus(enum.StrEnum):
    PENDING = "pending"
    RECORDING = "recording"
    SAVED = "saved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, native_enum=False), default=UserRole.VIEWER
    )
    oidc_sub: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ChurchSettings(Base):
    __tablename__ = "church_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    church_name: Mapped[str] = mapped_column(String(255))
    default_caller_id: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    caller_id_attestation: Mapped[CallerIdAttestation] = mapped_column(
        Enum(CallerIdAttestation, native_enum=False), default=CallerIdAttestation.UNKNOWN
    )
    sms_from_number: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    sms_10dlc_status: Mapped[Sms10DlcStatus] = mapped_column(
        Enum(Sms10DlcStatus, native_enum=False), default=Sms10DlcStatus.UNCONFIGURED
    )
    plivo_auth_id_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    plivo_auth_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    realm_config_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_sms_reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sms_reconcile_sender_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    oidc_provider: Mapped[str] = mapped_column(String(16), default="disabled")
    oidc_issuer: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    oidc_client_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    oidc_client_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    oidc_allowed_domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    oidc_platform_org_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    oidc_platform_api_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    onboarding_dismissed: Mapped[bool] = mapped_column(Boolean, default=False)
    first_test_call_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    max_recipients_per_blast: Mapped[int] = mapped_column(Integer, default=500)
    max_spend_usd_per_blast: Mapped[float] = mapped_column(Float, default=25.0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class AudioAsset(Base):
    __tablename__ = "audio_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    title: Mapped[str] = mapped_column(String(255))
    original_filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(String(1024))
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[AudioSource] = mapped_column(Enum(AudioSource, native_enum=False))
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    created_by: Mapped[User | None] = relationship()


class DncEntry(Base):
    __tablename__ = "dnc_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    phone_hash: Mapped[str] = mapped_column(String(64), index=True)
    phone_e164_enc: Mapped[bytes] = mapped_column(LargeBinary)
    channel: Mapped[DncChannel] = mapped_column(Enum(DncChannel, native_enum=False))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[DncSource] = mapped_column(Enum(DncSource, native_enum=False))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Blast(Base):
    __tablename__ = "blasts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    title: Mapped[str] = mapped_column(String(255))
    channel: Mapped[BlastChannel] = mapped_column(Enum(BlastChannel, native_enum=False))
    status: Mapped[BlastStatus] = mapped_column(
        Enum(BlastStatus, native_enum=False), default=BlastStatus.DRAFT
    )
    audio_asset_id: Mapped[str | None] = mapped_column(ForeignKey("audio_assets.id"), nullable=True)
    sms_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    sms_append_footer: Mapped[bool] = mapped_column(Boolean, default=True)
    caller_id: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    recipient_count: Mapped[int] = mapped_column(Integer, default=0)
    dnc_excluded_count: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_spend_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_recipients_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    audio_asset: Mapped[AudioAsset | None] = relationship()
    created_by: Mapped[User | None] = relationship()
    recipients: Mapped[list[BlastRecipient]] = relationship(back_populates="blast")


class BlastRecipient(Base):
    __tablename__ = "blast_recipients"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    blast_id: Mapped[str] = mapped_column(ForeignKey("blasts.id"), index=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone_hash: Mapped[str] = mapped_column(String(64), index=True)
    phone_e164_enc: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[RecipientStatus] = mapped_column(
        Enum(RecipientStatus, native_enum=False), default=RecipientStatus.QUEUED
    )
    provider_call_uuid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_message_uuid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mpc_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    restart_count: Mapped[int] = mapped_column(Integer, default=0)
    billed_amount_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    blast: Mapped[Blast] = relationship(back_populates="recipients")


class DialInRecordingSession(Base):
    __tablename__ = "dialin_recording_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    pin_hash: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[DialInSessionStatus] = mapped_column(
        Enum(DialInSessionStatus, native_enum=False), default=DialInSessionStatus.PENDING
    )
    call_uuid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    pending_audio_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    audio_asset_id: Mapped[str | None] = mapped_column(
        ForeignKey("audio_assets.id"), nullable=True
    )
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    created_by: Mapped[User | None] = relationship()
    audio_asset: Mapped[AudioAsset | None] = relationship()
