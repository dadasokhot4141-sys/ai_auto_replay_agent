from datetime import date, datetime, timezone

from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "user"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BusinessProfile(Base):
    __tablename__ = "business_profile"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    website: Mapped[str] = mapped_column(String(500), default="")
    instagram_handle: Mapped[str] = mapped_column(String(100), default="")
    tone: Mapped[str] = mapped_column(String(200), default="")
    audience: Mapped[str] = mapped_column(Text, default="")
    brand_notes: Mapped[str] = mapped_column(Text, default="")  # learned from website
    hours_json: Mapped[dict] = mapped_column(JSON, default=dict)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    products_json: Mapped[list] = mapped_column(JSON, default=list)
    sensitive_topics_json: Mapped[list] = mapped_column(JSON, default=list)
    outside_hours_message: Mapped[str] = mapped_column(Text, default="")
    customer_agent_name: Mapped[str] = mapped_column(String(50), default="Dada")
    order_link: Mapped[str] = mapped_column(String(500), default="")  # shared when a customer is ready to buy
    auto_send_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_follow_up_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    llm_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Approval policy: review_all (every reply waits) | auto_safe (FAQ answers and greetings go out
    # instantly) | full_auto (every safe reply, including prices and orders, goes out instantly).
    # Complaints, refunds and unknown questions always come to the owner.
    approval_mode: Mapped[str] = mapped_column(String(20), default="review_all")
    # Name of an approved WhatsApp message template, used when the 24-hour window has closed.
    whatsapp_template: Mapped[str] = mapped_column(String(100), default="")
    whatsapp_template_lang: Mapped[str] = mapped_column(String(10), default="en")
    # What the agent learned from the website, waiting for the owner's review (onboarding).
    onboarding_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    faqs: Mapped[list["FAQ"]] = relationship(back_populates="business", cascade="all, delete-orphan")


class FAQ(Base):
    __tablename__ = "faq"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("business_profile.id"))
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(String(500), default="")
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    business: Mapped[BusinessProfile] = relationship(back_populates="faqs")


class Setting(Base):
    """Key/value store. Token values are Fernet-encrypted."""
    __tablename__ = "setting"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Lead(Base):
    __tablename__ = "lead"
    __table_args__ = (UniqueConstraint("business_id", "platform", "sender_external_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("business_profile.id"))
    platform: Mapped[str] = mapped_column(String(20))  # instagram|messenger|whatsapp|manual
    sender_external_id: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200), default="")
    stage: Mapped[str] = mapped_column(String(20), default="New")
    follow_up_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    follow_up_count: Mapped[int] = mapped_column(Integer, default=0)
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(50), default="organic")  # organic|ad|manual
    interest: Mapped[str] = mapped_column(String(200), default="")  # product they asked about
    buying_signal: Mapped[bool] = mapped_column(Boolean, default=False)  # "hot lead"
    order_value: Mapped[float | None] = mapped_column(Float, nullable=True)  # set when Won
    score: Mapped[int] = mapped_column(Integer, default=0)  # sales score 0-100
    temperature: Mapped[str] = mapped_column(String(10), default="cold")  # hot|warm|cold
    score_reasons_json: Mapped[list] = mapped_column(JSON, default=list)
    last_intent: Mapped[str] = mapped_column(String(20), default="")
    last_customer_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    messages: Mapped[list["Message"]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                                     order_by="Message.id")
    drafts: Mapped[list["Draft"]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                                 order_by="Draft.id")


class Message(Base):
    __tablename__ = "message"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("lead.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in|out
    platform: Mapped[str] = mapped_column(String(20))
    platform_message_id: Mapped[str | None] = mapped_column(String(200), unique=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(10), default="dm")  # dm|comment
    comment_post_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    raw_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    intent: Mapped[str] = mapped_column(String(20), default="")  # set by the AI intent check
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    lead: Mapped[Lead] = relationship(back_populates="messages")


class Draft(Base):
    __tablename__ = "draft"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("lead.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))  # customer_reply|follow_up|handoff
    brief: Mapped[str] = mapped_column(Text, default="")
    channel: Mapped[str] = mapped_column(String(30))
    text: Mapped[str] = mapped_column(Text, default="")
    sources_json: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="Pending", index=True)
    auto_eligible: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_by: Mapped[str] = mapped_column(String(20), default="template")  # llm|template|rule
    reply_to_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reviewer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    intent: Mapped[str] = mapped_column(String(20), default="")
    # The path this reply took through the workflow: [{"node", "step", "detail"}], see brain.NODES
    trace_json: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    lead: Mapped[Lead] = relationship(back_populates="drafts")


class ChatMessage(Base):
    """Owner's chat with the reply agent."""
    __tablename__ = "chat_message"
    id: Mapped[int] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(20))  # owner|customer|system
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(50))
    entity: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Job(Base):
    """Message queue. The webhook only verifies, normalizes and enqueues; a worker thread
    processes jobs with retries (see jobqueue.py). Works on SQLite and Postgres."""
    __tablename__ = "job"
    __table_args__ = (Index("ix_job_status_run_after", "status", "run_after"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))  # inbound
    dedupe_key: Mapped[str | None] = mapped_column(String(200), unique=True, nullable=True)
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(10), default="queued")  # queued|running|done|dead
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
