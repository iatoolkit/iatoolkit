# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import enum

from sqlalchemy import Column, Integer, BigInteger, String, DateTime, Enum, Text, JSON, Boolean, ForeignKey, Table, MetaData
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import relationship, class_mapper
from sqlalchemy.sql import func, literal_column
from sqlalchemy.sql import text as sql_text
from sqlalchemy import UniqueConstraint, Index
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy import Computed
from sqlalchemy.ext.compiler import compiles
from datetime import datetime
from pgvector.sqlalchemy import Vector
import enum


# Canonical ORM schema for the platform tables.
# SQLite tests translate this schema to None at engine level.
ORM_SCHEMA = "iatoolkit"


# base class for the ORM
class Base(DeclarativeBase):
    metadata = MetaData(schema=ORM_SCHEMA)


class DocumentStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    ACTIVE = "active"
    FAILED = "failed"


class PromptExecutionMode(str, enum.Enum):
    CONVERSATIONAL = "conversational"
    AGENTIC = "agentic"


class PromptAgentRole(str, enum.Enum):
    WORKSPACE_CHAT = "workspace_chat"
    WORKSPACE_AGENT = "workspace_agent"
    CHANNELS = "channels"
    OPERATIONS = "operations"


class PromptRuntimeProvider(str, enum.Enum):
    QUERY_SERVICE = "query_service"
    OPENAI_AGENTS = "openai_agents"


class PromptResourceType(str, enum.Enum):
    SQL_SOURCE = "sql_source"
    RAG_COLLECTION = "rag_collection"


class MemoryItemType(str, enum.Enum):
    CHAT_USER_MESSAGE = "chat_user_message"
    CHAT_ASSISTANT_MESSAGE = "chat_assistant_message"
    NOTE = "note"
    LINK = "link"
    FILE = "file"
    IMAGE = "image"


class MemoryItemStatus(str, enum.Enum):
    PENDING = "pending"
    COMPILED = "compiled"
    FAILED = "failed"


class MemoryCaptureStatus(str, enum.Enum):
    PENDING = "pending"
    COMPILED = "compiled"
    FAILED = "failed"


class KnowledgeWikiStatus(str, enum.Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class KnowledgeWikiPageStatus(str, enum.Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"
    BROKEN = "broken"


class KnowledgeWikiSyncStatus(str, enum.Enum):
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


# Cross-database JSON type:
# - PostgreSQL: JSONB (for jsonb operators/functions/indexing)
# - SQLite/others (tests): JSON
JSON_NATIVE = JSON().with_variant(JSONB, "postgresql")


class PostgresOnlyComputed(Computed):
    """A generated column whose expression only Postgres understands (to_tsvector...).

    On SQLite (the tests) the column is a plain one that stays NULL: the code
    that reads it runs on Postgres only.
    """
    inherit_cache = True


@compiles(PostgresOnlyComputed, "sqlite")
def _plain_column_on_sqlite(element, compiler, **kw):
    return ""


# relation table for many-to-many relationship between companies and users
user_company = Table('iat_user_company',
                     Base.metadata,
                    Column('user_id', Integer,
                           ForeignKey(f'{ORM_SCHEMA}.iat_users.id', ondelete='CASCADE'),
                                primary_key=True),
                     Column('company_id', Integer,
                            ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',ondelete='CASCADE'),
                                primary_key=True),
                     Column('role', String, nullable=True, default='user'),
                     Column('created_at', DateTime, default=datetime.now)
                     )

class ApiKey(Base):
    """Represents an API key for a company to authenticate against the system."""
    __tablename__ = 'iat_api_keys'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id', ondelete='CASCADE'), nullable=False)
    key_name = Column(String, nullable=False)
    # The key itself is never stored (BL-030): only its SHA-256 and its first characters,
    # so the console can tell keys apart. `key` held it in clear text before that; it is
    # left empty for new keys and emptied for the old ones by a later script.
    # migration: iatoolkit-enterprise/migrations/2026-11-25-api-keys-hash.sql
    key = Column(String, unique=True, nullable=True, index=True)
    key_hash = Column(String(64), unique=True, nullable=False, index=True)
    key_prefix = Column(String(16), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    last_used_at = Column(DateTime, nullable=True) # Opcional: para rastrear uso
    # A key is a service account that acts as itself ("service:<key name>"). Only with
    # this on may it name the user it acts for (BL-010, Fase 0). That user need not be a
    # member of the company: some tenants act for external end users. Keys created
    # before the column existed kept acting for users (TRUE); new ones start without it.
    # migrations: iatoolkit-enterprise/migrations/2026-10-18-api-keys-can-act-for-users.sql,
    #             iatoolkit-enterprise/migrations/2026-11-25-api-keys-act-for-users-default-false.sql
    can_act_for_users = Column(Boolean, nullable=False, default=False, server_default=sql_text("false"))

    company = relationship("Company", back_populates="api_keys")


class ServiceModel(str, enum.Enum):
    """The commercial relationship IAToolkit has with a company.

    Separate from ``Company.runtime_mode``, which answers a different question
    — which class to instantiate at boot. The two were read as one until the
    data disproved it: neuroscope is ``runtime_mode='static'`` and invoiced.

    Lives in the core rather than in enterprise or the website because all
    three read it, and a rule restated in three repositories drifts. The two
    questions are properties here on purpose: adding a member forces
    whoever adds it to answer them, instead of silently defaulting to "no"
    wherever someone wrote a string comparison.
    """

    #: The operator's own companies. Neither billed nor supported.
    internal = "internal"

    #: A prospect trying the platform. Never billed and without support, but its
    #: consumption is measured, so a spend limit works, and its access ends on a
    #: date (``Company.access_expires_at``).
    demo = "demo"

    #: A customer on this platform: billed here, support opened from its own
    #: admin console because the case lands in a database the operator reads.
    hosted = "hosted"

    #: A customer running IAToolkit in their own cloud. The contract is held on
    #: the operator's platform, so they are billed there — but support is not
    #: offered from their install, where a case would land in their own
    #: database and never be seen.
    self_hosted = "self_hosted"

    @classmethod
    def parse(cls, raw) -> "ServiceModel":
        """Read a stored value. Anything unrecognised is ``internal``.

        Deliberately the restrictive direction: a company nobody classified is
        not invoiced and sees no support module, which is recoverable. The
        other way round bills someone by accident.
        """
        value = getattr(raw, "value", raw)
        normalized = str(value or "").strip().lower()
        try:
            return cls(normalized)
        except ValueError:
            return cls.internal

    @classmethod
    def of(cls, company) -> "ServiceModel":
        """The service model of a company object, however it stores it."""
        return cls.parse(getattr(company, "service_model", None))

    @property
    def is_billable(self) -> bool:
        """Whether monthly closes and invoices run for this company here."""
        return self in {ServiceModel.hosted, ServiceModel.self_hosted}

    @property
    def is_metered(self) -> bool:
        """Whether the daily close measures this company's consumption here.

        Wider than ``is_billable``: a demo pays nothing, and it still needs its
        consumption measured for the spend limit to stop it.
        """
        return self.is_billable or self is ServiceModel.demo

    @property
    def offers_support(self) -> bool:
        """Whether this company's admins can open support cases here.

        Also gates the tenant's billing module: what it would show comes from
        this deployment's database, and for a self-hosted customer the contract
        lives on the operator's platform instead.
        """
        return self is ServiceModel.hosted


class Company(Base):
    """Represents a company or tenant in the multi-tenant system."""
    __tablename__ = 'iat_companies'

    id = Column(Integer, primary_key=True, autoincrement=True)
    short_name = Column(String, nullable=False, unique=True, index=True)
    name = Column(String, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    runtime_mode = Column(String(32), nullable=False, default='static', index=True)

    # The commercial relationship, kept apart from runtime_mode on purpose:
    # that one answers which class to boot, this one whether IAToolkit bills
    # this company and whether its admins can open support cases here.
    #
    #   internal     — neither billed nor supported (the operator's own)
    #   demo         — a prospect: not billed, measured, and its access ends
    #   hosted       — billed here, support opened from its own console
    #   self_hosted  — billed here, but the deployment lives in the customer's
    #                  cloud, so a case filed there would land in a database
    #                  the operator can never read
    #
    # Defaults to internal so a fresh deployment — a customer's self-hosted
    # install — bills nobody and offers support to nobody until somebody
    # decides otherwise. The absence of a decision is the safe answer.
    service_model = Column(String(32), nullable=False, default='internal', index=True)

    parameters = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    documents = relationship("Document",
                             back_populates="company",
                             cascade="all, delete-orphan",
                             lazy='dynamic')
    tools = relationship("Tool",
                           back_populates="company",
                           cascade="all, delete-orphan")
    vsdocs = relationship("VSDoc",
                          back_populates="company",
                          cascade="all, delete-orphan")
    vsimages = relationship("VSImage",
                        back_populates="company",
                        cascade="all, delete-orphan")
    llm_queries = relationship("LLMQuery",
                               back_populates="company",
                               cascade="all, delete-orphan")
    users = relationship("User",
                         secondary=user_company,
                         back_populates="companies")
    api_keys = relationship("ApiKey",
                            back_populates="company",
                            cascade="all, delete-orphan")

    feedbacks = relationship("UserFeedback",
                               back_populates="company",
                               cascade="all, delete-orphan")
    prompts = relationship("Prompt",
                             back_populates="company",
                             cascade="all, delete-orphan")
    collection_types = relationship(
        "CollectionType",
        back_populates="company",
        cascade="all, delete-orphan"
    )
    sql_sources = relationship(
        "SqlSource",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    bridges = relationship(
        "Bridge",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    sql_datasets = relationship(
        "SqlDataset",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    mcp_tokens = relationship(
        "McpToken",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    memory_items = relationship(
        "MemoryItem",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    memory_captures = relationship(
        "MemoryCapture",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    knowledge_wikis = relationship(
        "KnowledgeWiki",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    knowledge_wiki_pages = relationship(
        "KnowledgeWikiPage",
        back_populates="company",
        cascade="all, delete-orphan",
    )
    knowledge_wiki_page_revisions = relationship(
        "KnowledgeWikiPageRevision",
        back_populates="company",
        cascade="all, delete-orphan",
    )


    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}

# users with rights to use this app
class User(Base):
    """Represents an IAToolkit user who can be associated with multiple companies."""
    __tablename__ = 'iat_users'

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String, unique=True, nullable=False)
    first_name = Column(String, nullable=False)
    last_name = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    password = Column(String, nullable=True)
    auth_method = Column(String(16), nullable=False, default='local', index=True)
    google_sub = Column(String, unique=True, nullable=True, index=True)
    google_email = Column(String, nullable=True)
    google_email_verified = Column(Boolean, nullable=False, default=False)
    google_linked_at = Column(DateTime, nullable=True)
    verified = Column(Boolean, nullable=False, default=False)
    preferred_language = Column(String, nullable=True)
    verification_url = Column(String, nullable=True)
    # Password reset code, stored as its SHA-256 hash (never the code itself), valid
    # until temp_code_expires_at and for a few wrong attempts (BL-030).
    # migration: iatoolkit-enterprise/migrations/2026-11-25-users-temp-code-expiry.sql
    temp_code = Column(String, nullable=True)
    temp_code_expires_at = Column(DateTime, nullable=True)
    temp_code_attempts = Column(Integer, nullable=False, default=0, server_default=sql_text("0"))

    companies = relationship(
        "Company",
        secondary=user_company,
        back_populates="users",
        cascade="all",
        passive_deletes=True,
        lazy='dynamic'
    )
    identities = relationship(
        "UserIdentity",
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def find_identity(self, issuer: str) -> "UserIdentity | None":
        """The identity this user has with one identity provider, if any."""
        return next((i for i in self.identities if i.issuer == issuer), None)

    def link_identity(self, issuer: str, subject: str, email: str | None,
                      email_verified: bool) -> "UserIdentity":
        """
        Records that this user signs in as `subject` at `issuer`, or refreshes
        that record. The caller checks first that no other user owns the pair:
        (issuer, subject) is unique.
        """
        now = datetime.now()
        identity = next((i for i in self.identities
                         if i.issuer == issuer and i.subject == subject), None)
        if identity is None:
            identity = UserIdentity(issuer=issuer, subject=subject, linked_at=now)
            self.identities.append(identity)
        identity.email = email
        identity.email_verified = bool(email_verified)
        identity.last_login_at = now
        return identity

    def to_dict(self):
        return {
            'id': self.id,
            'email': self.email,
            'first_name': self.first_name,
            'last_name': self.last_name,
            'created_at': str(self.created_at),
            'auth_method': self.auth_method,
            'verified': self.verified,
            'companies': [company.to_dict() for company in self.companies]
        }

class UserIdentity(Base):
    """
    An account at an external identity provider that signs in as a user: Google
    today, the OpenID Connect provider a company configures next (BL-031).

    The pair (issuer, subject) is what the provider guarantees to be stable and
    unique, so it is what links an account to a user. The e-mail is kept only as
    the provider last reported it: it can change, and two providers can claim the
    same address.

    Google sign-ins were linked through iat_users.google_sub before this table.
    The login reads both and writes both until google_sub is retired; existing
    rows are copied by iatoolkit-enterprise/migrations/2026-11-25-user-identities-google.sql.
    """
    __tablename__ = 'iat_user_identities'
    __table_args__ = (
        UniqueConstraint('issuer', 'subject', name='uq_user_identities_issuer_subject'),
        Index('ix_user_identities_user_id', 'user_id'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_users.id', ondelete='CASCADE'),
                     nullable=False)
    issuer = Column(String(512), nullable=False)
    subject = Column(String(255), nullable=False)
    email = Column(String, nullable=True)
    email_verified = Column(Boolean, nullable=False, default=False)
    linked_at = Column(DateTime, nullable=False, default=datetime.now)
    last_login_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="identities")


class Tool(Base):
    """Represents a custom or system function that the LLM can call (tool)."""
    __tablename__ = 'iat_tools'

    # Execution types
    TYPE_SYSTEM = 'SYSTEM'
    TYPE_NATIVE = 'NATIVE'       # executed by company class in Python
    TYPE_INFERENCE = 'INFERENCE' # executed by InferenceService
    TYPE_HTTP = 'HTTP'           # executed by HttpToolService
    TYPE_MCP = 'MCP'             # executed by the handler an extension registers (Dispatcher.register_tool_type_handler)

    # source of the definition (Source of Truth)
    SOURCE_SYSTEM = 'SYSTEM'
    SOURCE_EXTENSION = 'EXTENSION'  # registered by an installed runtime extension
    SOURCE_YAML = 'YAML'         # defined in company.yaml
    SOURCE_USER = 'USER'         # defined via GUI/API
    SOURCE_PACK = 'PACK'         # materialized by enterprise control-plane
    SOURCE_MCP = 'MCP'           # imported from an external MCP server

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer,
                        ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',ondelete='CASCADE'),
                        nullable=True)
    name = Column(String, nullable=False)
    tool_type = Column(String, default=TYPE_NATIVE, nullable=False)
    source = Column(String, default=SOURCE_YAML, nullable=False)

    description = Column(Text, nullable=False)
    parameters = Column(JSON, nullable=False)
    execution_config = Column(JSON_NATIVE, nullable=True)
    output_contract = Column(JSON_NATIVE, nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.now)

    company = relationship('Company', back_populates='tools')

    @property
    def has_side_effects(self) -> bool:
        """Whether calling this tool changes something outside the conversation.

        Declared explicitly with `execution_config.side_effects: true`; tools
        are read-only unless they say otherwise. Model evaluations replay real
        executions and simulate these tools instead of running them.
        """
        config = self.execution_config if isinstance(self.execution_config, dict) else {}
        return config.get("side_effects") is True

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class CollectionType(Base):
    """Defines the available document collections/categories for a company."""
    __tablename__ = 'iat_collection_types'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id', ondelete='CASCADE'), nullable=False)
    name = Column(String, nullable=False)  # e.g., "Contracts", "Manuals"
    parser_provider = Column(String, nullable=True)

    # description - optional for the LLM to understand what's inside'
    description = Column(Text, nullable=True)

    __table_args__ = (UniqueConstraint('company_id', 'name', name='uix_company_collection_name'),)

    company = relationship("Company", back_populates="collection_types")
    documents = relationship("Document", back_populates="collection_type")

class Document(Base):
    """Represents a file or document uploaded by a company for context."""
    __tablename__ = 'iat_documents'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                    ondelete='CASCADE'), nullable=False)
    collection_type_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_collection_types.id', ondelete='SET NULL'), nullable=True)

    user_identifier = Column(String, nullable=True)
    filename = Column(String, nullable=False, index=True)
    status = Column(Enum(DocumentStatus), default=DocumentStatus.PENDING, nullable=False)
    meta = Column(JSON_NATIVE, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    # Stores the path in the cloud storage (S3/GCS)
    storage_key = Column(String, index=True, nullable=True)

    # For feedback if OCR or embedding fails
    error_message = Column(Text, nullable=True)

    # Hash column for deduplication (SHA-256 hex digest)
    hash = Column(String(64), index=True, nullable=True)

    company = relationship("Company", back_populates="documents")
    collection_type = relationship("CollectionType", back_populates="documents")

    document_images = relationship("DocumentImage",
                                   back_populates="document",
                                   cascade="all, delete-orphan")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}

    @property
    def description(self):
        collection_type = self.collection_type.name if self.collection_type else None
        return f"Document ID {self.id}: {self.filename} ({collection_type})"


class DocumentImage(Base):
    """Represents an image extracted from a document or an uploaded standalone image.."""
    __tablename__ = 'iat_document_images'

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_documents.id', ondelete='CASCADE'), nullable=False, index=True)

    page = Column(Integer, nullable=True)
    image_index = Column(Integer, nullable=True)
    storage_key = Column(String, index=True, nullable=True)
    meta = Column(JSON_NATIVE, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    document = relationship("Document", back_populates="document_images")
    vsimage = relationship("VSImage",
                           uselist=False,
                           back_populates="document_image",
                           cascade="all, delete-orphan")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryItem(Base):
    """One raw source of a capture (note, link, file, chat message); `user_identifier` is its author."""
    __tablename__ = "iat_memory_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    capture_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_memory_captures.id", ondelete="CASCADE"), nullable=True, index=True)
    user_identifier = Column(String, nullable=False, index=True)
    item_type = Column(Enum(MemoryItemType), nullable=False, default=MemoryItemType.NOTE)
    status = Column(Enum(MemoryItemStatus), nullable=False, default=MemoryItemStatus.PENDING)
    title = Column(String, nullable=True)
    content_text = Column(Text, nullable=True)
    source_url = Column(Text, nullable=True)
    filename = Column(String, nullable=True)
    mime_type = Column(String, nullable=True)
    storage_key = Column(String, nullable=True, index=True)
    source_meta = Column(JSON_NATIVE, nullable=True)
    compile_error = Column(Text, nullable=True)
    last_compiled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    company = relationship("Company", back_populates="memory_items")
    capture = relationship("MemoryCapture", back_populates="items")
    page_links = relationship(
        "MemoryWikiPageSource",
        back_populates="memory_item",
        cascade="all, delete-orphan",
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryCapture(Base):
    """One explicit save action in the company's Memoria; `user_identifier` is its author."""
    __tablename__ = "iat_memory_captures"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    user_identifier = Column(String, nullable=False, index=True)
    title = Column(String, nullable=True)
    status = Column(Enum(MemoryCaptureStatus), nullable=False, default=MemoryCaptureStatus.PENDING)
    meta = Column(JSON_NATIVE, nullable=True)
    # Who may see what this capture teaches (BL-010, Fase 3): NULL is the whole company,
    # "memory_folder:<id>" a folder with its own access. The compiler writes it only into
    # pages of the same audience. Migration: migrations/2026-10-18-memoria-audiencia.sql
    audience_key = Column(String(255), nullable=True)
    compile_error = Column(Text, nullable=True)
    last_compiled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    company = relationship("Company", back_populates="memory_captures")
    items = relationship(
        "MemoryItem",
        back_populates="capture",
        cascade="all, delete-orphan",
        order_by="MemoryItem.created_at.asc()",
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryWikiPageSource(Base):
    """
    Links a raw memory item to the page of the company's Memoria wiki it was
    compiled into. The page itself lives in `iat_knowledge_wiki_pages`, inside
    the tenant's system wiki owned by Memoria.
    """
    __tablename__ = "iat_memory_wiki_page_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_page_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wiki_pages.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    memory_item_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_memory_items.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    __table_args__ = (
        UniqueConstraint("wiki_page_id", "memory_item_id", name="uix_memory_wiki_page_source_unique"),
    )

    memory_item = relationship("MemoryItem", back_populates="page_links")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryPageDocument(Base):
    """
    A page of the company's Memoria wiki that took facts from a document of the
    RAG (BL-014): which page cites which document, under what label.

    `document_id` has no foreign key on purpose: when the document is deleted the
    link stays, so the pages that cited it can be found and their facts marked
    as obsolete.
    """
    __tablename__ = "iat_memory_page_documents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_page_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wiki_pages.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    document_id = Column(Integer, nullable=False, index=True)
    label = Column(String, nullable=True)
    # The document was deleted: its facts on the page are marked as obsolete and
    # the page waits for someone to review it ("Necesita atención").
    removed_at = Column(DateTime, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    __table_args__ = (
        UniqueConstraint("wiki_page_id", "document_id", name="uix_memory_page_document_unique"),
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryConflict(Base):
    """
    Two sources that disagree on a page of the company's Memoria wiki (BL-014):
    what the page already said and what a new capture or document says. The
    page keeps both, attributed; the conflict waits in "Necesita atención" until
    someone keeps one of them, or both.
    """
    __tablename__ = "iat_memory_conflicts"

    STATUS_OPEN = "open"
    STATUS_RESOLVED = "resolved"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False,
                        index=True)
    wiki_page_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wiki_pages.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    capture_id = Column(Integer, nullable=True)
    existing_statement = Column(Text, nullable=False)
    existing_source = Column(String, nullable=True)
    new_statement = Column(Text, nullable=False)
    new_source = Column(String, nullable=True)
    status = Column(String(16), nullable=False, default=STATUS_OPEN, index=True)
    resolution = Column(String(32), nullable=True)
    resolved_by = Column(String, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryQuestion(Base):
    """
    A question about the company that the AI could not answer (BL-005, Fase 1).

    Written neutrally and grouped: the same question asked again only adds one
    to `times_asked`. Who asked is never kept; the count is enough to rank them.
    Answering it saves a normal Memoria capture, attributed to whoever answered.
    """
    __tablename__ = "iat_memory_questions"

    STATUS_OPEN = "open"
    STATUS_ANSWERED = "answered"
    STATUS_DISMISSED = "dismissed"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False, index=True)
    question = Column(Text, nullable=False)
    topic = Column(String(200), nullable=True)
    times_asked = Column(Integer, nullable=False, default=1)
    # How many times each channel brought it: {"chat": 3, "mcp": 1}.
    channels = Column(JSON_NATIVE, nullable=True)
    first_asked_at = Column(DateTime, default=datetime.now, nullable=False)
    last_asked_at = Column(DateTime, default=datetime.now, nullable=False)
    status = Column(String(16), nullable=False, default=STATUS_OPEN, index=True)
    answer_text = Column(Text, nullable=True)
    answer_capture_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_memory_captures.id", ondelete="SET NULL"), nullable=True)
    resolved_by = Column(String, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryQuestionCandidate(Base):
    """
    A Memoria search that found nothing outside the chat (MCP: Claude, ChatGPT),
    whose questions never reach `iat_queries`. The next scan classifies it with
    the chat's turns. Only the text is kept, not who searched.
    """
    __tablename__ = "iat_memory_question_candidates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False, index=True)
    query_text = Column(Text, nullable=False)
    source = Column(String(16), nullable=False, default="mcp")
    processed_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)


class MemoryQuestionScanCursor(Base):
    """Up to which `iat_queries.id` a company's turns were already reviewed for unanswered questions."""
    __tablename__ = "iat_memory_question_scan_cursors"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False, unique=True)
    last_query_id = Column(Integer, nullable=False, default=0)
    last_scan_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)


#: request_source of the iat_queries rows that recorded a context initialization:
#: the company context sent once to start a server-side conversation (v2.57.0 up
#: to BL-009). Nothing writes them any more, since the history is client-side
#: only, but they remain in production databases: their tokens were billed and
#: conversation readers must keep skipping them.
CONTEXT_INIT_REQUEST_SOURCE = "context_init"


class LLMQuery(Base):
    """Logs a query made to the LLM, including input, output, and metadata."""
    __tablename__ = 'iat_queries'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                            ondelete='CASCADE'), nullable=False)
    user_identifier = Column(String, nullable=False)
    query = Column(Text, nullable=False)
    output = Column(Text, nullable=False)
    response = Column(JSON, nullable=True, default={})
    valid_response = Column(Boolean, nullable=False, default=False)
    function_calls = Column(JSON, nullable=True, default={})
    stats = Column(JSON, default={})
    answer_time = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)
    task_id = Column(Integer, default=None, nullable=True)

    # Execution trace: enough to replay an agent execution later (model
    # evaluations). prompt_inputs are the caller's raw inputs, before they are
    # merged with the user profile; input_files hold storage references only,
    # never file content.
    prompt_name = Column(String, nullable=True)
    prompt_inputs = Column(JSON, nullable=True)
    input_files = Column(JSON, nullable=True)
    input_files_purged_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_iat_queries_company_prompt_created', 'company_id', 'prompt_name', 'created_at'),
        # Executions that did not run as a task (synchronous agent calls). They are a
        # tiny fraction of the table, which the Agents monitor would otherwise scan whole.
        Index('ix_iat_queries_company_created_untasked', company_id, created_at.desc(),
              postgresql_where=task_id.is_(None)),
    )

    company = relationship("Company", back_populates="llm_queries")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class QueryExplanation(Base):
    """What a turn did, told in a few sentences by the execution_explainer system
    agent (BL-035, Fase 3). Kept so the explanation is written once per turn and
    language; the turn itself (iat_queries) stays as recorded."""
    __tablename__ = 'iat_query_explanations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    query_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_queries.id', ondelete='CASCADE'), nullable=False)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id', ondelete='CASCADE'), nullable=False)
    language = Column(String(16), nullable=False)
    model = Column(String, nullable=True)
    # [{"text": str, "steps": [int, ...], "kind": "model" | "error" | "stopped"}]
    sentences = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    __table_args__ = (
        UniqueConstraint('query_id', 'language', name='uq_iat_query_explanations_query_language'),
    )


class Conversation(Base):
    """A chat conversation a person can come back to (BL-001).

    The turns themselves stay in `iat_queries` (audit and cost); a conversation
    groups them through its messages. `project_id` is reserved for shared
    projects (BL-026), so they need no migration.
    """
    __tablename__ = 'iat_conversations'

    STATUS_ACTIVE = "active"
    STATUS_ARCHIVED = "archived"
    STATUS_DELETED = "deleted"
    TITLE_AUTO = "auto"
    TITLE_GENERATED = "generated"
    TITLE_USER = "user"

    id = Column(Integer, primary_key=True, autoincrement=True)
    public_id = Column(String(32), nullable=False, unique=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                        ondelete='CASCADE'), nullable=False)
    owner_user_identifier = Column(String, nullable=False)
    title = Column(String(200), nullable=False, default="")
    # auto: the first question cut short; generated: written by the
    # conversation_title system agent; user: renamed by the person (never
    # touched again).
    title_source = Column(String(16), nullable=False, default=TITLE_AUTO)
    status = Column(String(16), nullable=False, default=STATUS_ACTIVE)
    # Where it started: chat_ui, api, task, channel.
    source = Column(String(32), nullable=False, default="chat_ui")
    prompt_name = Column(String, nullable=True)
    model = Column(String, nullable=True)
    project_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)
    last_message_at = Column(DateTime, default=datetime.now, nullable=False)
    # Free-form state: the last compaction summary, so a reopened conversation
    # starts from it (BL-009).
    meta = Column('metadata', JSON, nullable=True, default=dict)

    __table_args__ = (
        Index('ix_iat_conversations_owner_recent', 'company_id', 'owner_user_identifier', 'status',
              last_message_at.desc()),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.public_id,
            "title": self.title,
            "title_source": self.title_source,
            "status": self.status,
            "source": self.source,
            "model": self.model,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
        }


class ConversationMessage(Base):
    """One message of a conversation (BL-001): what the person asked, what the
    assistant answered (its turn in `iat_queries` via `llm_query_id`), or an
    event such as a failed turn."""
    __tablename__ = 'iat_conversation_messages'

    ROLE_USER = "user"
    ROLE_ASSISTANT = "assistant"
    ROLE_SYSTEM_EVENT = "system_event"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_conversations.id',
                             ondelete='CASCADE'), nullable=False)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                        ondelete='CASCADE'), nullable=False)
    role = Column(String(16), nullable=False)
    author_user_identifier = Column(String, nullable=True)
    # The text as written: the question, or the model's answer before it is
    # rendered (what a reopened conversation gives the model back).
    content = Column(Text, nullable=False, default="")
    attachments_meta = Column(JSON, nullable=True)
    llm_query_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_queries.id',
                          ondelete='SET NULL'), nullable=True)
    # stopped (a cancelled turn), error_message (a failed one), prompt_name...
    meta = Column('metadata', JSON, nullable=True, default=dict)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    __table_args__ = (
        Index('ix_iat_conversation_messages_conversation', 'conversation_id', 'created_at'),
    )


class VSDoc(Base):
    """Stores a text chunk and its corresponding vector embedding for similarity search."""
    __tablename__ = "iat_vsdocs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                    ondelete='CASCADE'), nullable=False)
    document_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_documents.id',
                        ondelete='CASCADE'), nullable=False, index=True)
    text = Column(Text, nullable=False)
    meta = Column(JSON_NATIVE, nullable=True)

    # the size of this vector is dynamic to support multiple models
    # (e.g. OpenAI=1536, HuggingFace=384, etc.)
    embedding = Column(Vector, nullable=False)
    company = relationship("Company", back_populates="vsdocs")

    # Full-text index for the hybrid search's word branch (BL-005, Fase 4): an
    # expression index, no extra column, so the table is not rewritten. The
    # 'simple' configuration does not stem, so codes such as AX-2241 or names
    # such as Pérez are indexed as written. Postgres only; existing databases get
    # it from iatoolkit-enterprise/migrations/2026-10-15-vsdocs-text-index.sql,
    # since create_all() never adds an index to a table that already exists.
    __table_args__ = (
        # Every search filters by company. Without this index a small tenant's
        # search walked the shared HNSW graph through another tenant's millions of
        # chunks (hnsw.max_scan_tuples random reads), returning in minutes and with
        # fewer results than asked. With it, the planner fetches the tenant's own
        # chunks and sorts them exactly. Existing databases get it from
        # iatoolkit-enterprise/migrations/2026-10-19-vsdocs-company-index.sql.
        Index("ix_iat_vsdocs_company_id", "company_id"),
        Index(
            "ix_iat_vsdocs_text_simple_tsv",
            func.to_tsvector(literal_column("'simple'::regconfig"), text),
            postgresql_using="gin",
        ).ddl_if(dialect="postgresql"),
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}

class VSImage(Base):
    """Stores the vector embedding for an image document for visual similarity search."""
    __tablename__ = "iat_vsimages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                                            ondelete='CASCADE'), nullable=False)
    document_image_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_document_images.id',
                                                   ondelete='CASCADE'), nullable=False, index=True)

    # Vector dimension depends on the multimodal model (e.g., CLIP uses 512 or 768)
    embedding = Column(Vector, nullable=False)

    company = relationship("Company", back_populates="vsimages")
    document_image = relationship("DocumentImage", back_populates="vsimage")

    # Same reason as VSDoc's: image searches filter by company.
    __table_args__ = (Index("ix_iat_vsimages_company_id", "company_id"),)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class KnowledgeWiki(Base):
    """Represents a published markdown knowledge wiki scoped to a tenant."""
    __tablename__ = "iat_knowledge_wikis"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_key = Column(String, nullable=False)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    root_storage_key = Column(String, nullable=False)
    status = Column(Enum(KnowledgeWikiStatus), nullable=False, default=KnowledgeWikiStatus.PUBLISHED)
    settings = Column(JSON_NATIVE, nullable=False, default=dict)
    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    __table_args__ = (
        UniqueConstraint("company_id", "wiki_key", name="uix_knowledge_wiki_company_key"),
    )

    company = relationship("Company", back_populates="knowledge_wikis")
    pages = relationship(
        "KnowledgeWikiPage",
        back_populates="wiki",
        cascade="all, delete-orphan",
    )
    sync_runs = relationship(
        "KnowledgeWikiSyncRun",
        back_populates="wiki",
        cascade="all, delete-orphan",
    )
    page_revisions = relationship(
        "KnowledgeWikiPageRevision",
        back_populates="wiki",
        cascade="all, delete-orphan",
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class KnowledgeWikiPage(Base):
    """Represents one published markdown page inside a tenant knowledge wiki."""
    __tablename__ = "iat_knowledge_wiki_pages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wikis.id", ondelete="CASCADE"), nullable=False)
    path = Column(String, nullable=False)
    slug = Column(String, nullable=False)
    title = Column(String, nullable=False)
    summary = Column(Text, nullable=True)
    body_text = Column(Text, nullable=True)
    source_storage_key = Column(String, nullable=False)
    status = Column(Enum(KnowledgeWikiPageStatus), nullable=False, default=KnowledgeWikiPageStatus.PUBLISHED)
    tags = Column(JSON_NATIVE, nullable=False, default=list)
    # Visibility labels, kept apart from `tags`: `tags` is editorial (searchable,
    # scored, serialized to the caller) while these decide who may read the page.
    # An empty list denies the page under access control, which is why the sync
    # writes them from the wiki's access manifest and never from frontmatter.
    access_tags = Column(JSON_NATIVE, nullable=False, default=list)
    # A Memoria page's audience (BL-010, Fase 3): NULL is the whole company. A page never
    # mixes audiences. Migration: migrations/2026-10-18-memoria-audiencia.sql
    audience_key = Column(String(255), nullable=True)
    owner = Column(String, nullable=True)
    source_meta = Column(JSON_NATIVE, nullable=False, default=dict)
    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    __table_args__ = (
        UniqueConstraint("wiki_id", "path", name="uix_knowledge_wiki_page_path"),
        UniqueConstraint("wiki_id", "slug", name="uix_knowledge_wiki_page_slug"),
    )

    company = relationship("Company", back_populates="knowledge_wiki_pages")
    wiki = relationship("KnowledgeWiki", back_populates="pages")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class MemoryUsageEvent(Base):
    """
    One use of the company's knowledge (Fase 2): a page or document search, or
    a read of what it found, from the chat or an MCP client. Written by the tool
    handlers (core) and the MCP backend (enterprise); Impacto and the
    recognition read these instead of `iat_queries`.
    """
    __tablename__ = "iat_memory_usage_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    user_identifier = Column(String, nullable=True)
    channel = Column(String(16), nullable=False, default="chat")
    tool = Column(String(64), nullable=False)
    # Searches: what was asked and how much came back. Reads: what was read.
    query = Column(String(300), nullable=True)
    results = Column(Integer, nullable=False, default=0)
    page_id = Column(Integer, nullable=True)
    document_id = Column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_iat_memory_usage_events_company_created", "company_id", "created_at"),
    )


class KnowledgeWikiPageIndex(Base):
    """
    The search index of a wiki page (Fase 1 of the Memoria architecture review):
    the text to search and its embedding, so `search_pages` is one hybrid SQL
    query (words + meaning, fused by RRF, as the RAG) instead of scoring every
    page in Python.

    Its own table, so `iat_knowledge_wiki_pages` keeps its shape and create_all()
    builds this one with its index (no migration). The text is written with the
    page (KnowledgeWikiRepo); the embedding afterwards (WikiPageIndexService),
    and it is cleared whenever the text changes. A page without an embedding is
    still found by its words.
    """
    __tablename__ = "iat_knowledge_wiki_page_index"

    id = Column(Integer, primary_key=True, autoincrement=True)
    page_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wiki_pages.id", ondelete="CASCADE"),
                     nullable=False, unique=True)
    wiki_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wikis.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    search_text = Column(Text, nullable=False, default="")
    # The words of search_text, computed by Postgres when the row is written. The
    # search ranks with it: recomputing to_tsvector of every matching page (up to
    # 60k characters each) on each search cost seconds and, under a burst of
    # searches, exhausted the connection pool (SOP-654).
    # Added to an existing table: migrations/2026-11-26-wiki-page-index-search-tsv.sql.
    search_tsv = Column(TSVECTOR().with_variant(Text(), "sqlite"),
                        PostgresOnlyComputed("to_tsvector('simple'::regconfig, search_text)", persisted=True),
                        nullable=True)
    content_hash = Column(String(64), nullable=False, default="")
    # Dynamic size, as iat_vsdocs: whatever the company's embedding model returns.
    embedding = Column(Vector, nullable=True)
    embedded_hash = Column(String(64), nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    __table_args__ = (
        Index("ix_iat_knowledge_wiki_page_index_search_tsv", search_tsv,
              postgresql_using="gin").ddl_if(dialect="postgresql"),
    )


class KnowledgeWikiPageRevision(Base):
    """Immutable audit snapshot for a manual tenant wiki page change."""
    __tablename__ = "iat_knowledge_wiki_page_revisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wikis.id", ondelete="CASCADE"), nullable=False)
    page_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wiki_pages.id", ondelete="SET NULL"), nullable=True)
    action = Column(String, nullable=False)
    path = Column(String, nullable=False)
    previous_path = Column(String, nullable=True)
    title = Column(String, nullable=True)
    markdown = Column(Text, nullable=True)
    checksum = Column(String, nullable=True)
    edited_by = Column(String, nullable=True)
    change_summary = Column(Text, nullable=True)
    metadata_json = Column(JSON_NATIVE, nullable=False, default=dict)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    company = relationship("Company", back_populates="knowledge_wiki_page_revisions")
    wiki = relationship("KnowledgeWiki", back_populates="page_revisions")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class KnowledgeWikiSyncRun(Base):
    """Tracks one import/reindex pass for a tenant knowledge wiki."""
    __tablename__ = "iat_knowledge_wiki_sync_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    wiki_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_knowledge_wikis.id", ondelete="CASCADE"), nullable=False)
    status = Column(Enum(KnowledgeWikiSyncStatus), nullable=False, default=KnowledgeWikiSyncStatus.RUNNING)
    pages_seen = Column(Integer, nullable=False, default=0)
    pages_indexed = Column(Integer, nullable=False, default=0)
    pages_failed = Column(Integer, nullable=False, default=0)
    pages_skipped = Column(Integer, nullable=False, default=0)
    errors = Column(JSON_NATIVE, nullable=False, default=list)
    metadata_json = Column(JSON_NATIVE, nullable=False, default=dict)
    started_at = Column(DateTime, default=datetime.now, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    company = relationship("Company")
    wiki = relationship("KnowledgeWiki", back_populates="sync_runs")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class UserFeedback(Base):
    """Stores feedback and ratings submitted by users for specific interactions."""
    __tablename__ = 'iat_feedback'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                                            ondelete='CASCADE'), nullable=False)
    user_identifier = Column(String, default='', nullable=True)
    message = Column(Text, nullable=False)
    rating = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.now)

    company = relationship("Company", back_populates="feedbacks")


class PromptCategory(Base):
    """Represents a category to group and organize prompts."""
    __tablename__ = 'iat_prompt_categories'
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    order = Column(Integer, nullable=False, default=0)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id', ondelete='CASCADE'), nullable=False)

    prompts = relationship(
        "Prompt",
        back_populates="category",
        order_by="Prompt.order",
        passive_deletes=True,
    )

    def __repr__(self):
        return f"<PromptCategory(name='{self.name}', order={self.order})>"


class Prompt(Base):
    """Represents a user-defined prompt template for the LLM."""
    __tablename__ = 'iat_prompt'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_companies.id',
                                            ondelete='CASCADE'), nullable=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=False)
    filename = Column(String, nullable=False)
    active = Column(Boolean, default=True)
    order = Column(Integer, nullable=True, default=0)
    category_id = Column(Integer, ForeignKey(f'{ORM_SCHEMA}.iat_prompt_categories.id', ondelete='SET NULL'), nullable=True)
    custom_fields = Column(JSON, nullable=False, default=[])
    output_schema = Column(JSON, nullable=True, default=None)
    output_schema_yaml = Column(Text, nullable=True, default=None)
    output_schema_mode = Column(String, nullable=False, default="best_effort")
    output_response_mode = Column(String, nullable=False, default="chat_compatible")
    attachment_mode = Column(String, nullable=False, default="extracted_only")
    attachment_parser_provider = Column(String, nullable=False, default="basic")
    attachment_fallback = Column(String, nullable=False, default="extract")
    llm_model = Column(String, nullable=True, default=None)
    llm_request_options = Column(JSON_NATIVE, nullable=False, default=dict)
    tool_policy = Column(JSON_NATIVE, nullable=False, default=dict)
    runtime_policy = Column(JSON_NATIVE, nullable=False, default=dict)
    #: The questions of a decision agent (BL-008), as
    #: {"questions": {name: {type, instructions, criteria}}}. Non-null marks the
    #: agent as a decision agent: its template renders the case a decision model
    #: answers these questions about. Set when the agent is created; NULL for
    #: every conversational agent.
    #: `none_as_null`: a conversational agent stores SQL NULL, not JSON `null`,
    #: so `decision_spec IS NULL` reads the type from SQL too.
    decision_spec = Column(JSON(none_as_null=True), nullable=True, default=None)
    created_at = Column(DateTime, default=datetime.now)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}

    @property
    def is_decision_agent(self) -> bool:
        return isinstance(self.decision_spec, dict)

    company = relationship("Company", back_populates="prompts")
    category = relationship("PromptCategory", back_populates="prompts")
    resource_bindings = relationship(
        "PromptResourceBinding",
        back_populates="prompt",
        cascade="all, delete-orphan",
        order_by="PromptResourceBinding.binding_order",
    )

    def _runtime_policy_dict(self) -> dict:
        return dict(self.runtime_policy or {})

    def _set_runtime_policy_value(self, key: str, value):
        policy = self._runtime_policy_dict()
        policy["version"] = 1
        policy[key] = value
        self.runtime_policy = policy

    @property
    def agent_role(self) -> str:
        role = str((self.runtime_policy or {}).get("role") or "").strip().lower()
        if role in {item.value for item in PromptAgentRole}:
            return role
        return PromptAgentRole.WORKSPACE_CHAT.value

    @agent_role.setter
    def agent_role(self, value: str | None):
        role = str(value or "").strip().lower()
        if role not in {item.value for item in PromptAgentRole}:
            role = PromptAgentRole.WORKSPACE_CHAT.value
        self._set_runtime_policy_value("role", role)

    @property
    def execution_mode(self) -> str:
        if self.agent_role == PromptAgentRole.WORKSPACE_CHAT.value:
            return PromptExecutionMode.CONVERSATIONAL.value
        return PromptExecutionMode.AGENTIC.value

    @execution_mode.setter
    def execution_mode(self, value: str | None):
        # execution_mode is derived from runtime_policy.role and is intentionally not persisted.
        return

    @property
    def queue_tier(self) -> str:
        tier = str((self.runtime_policy or {}).get("queue_tier") or "default").strip().lower()
        return "low" if tier == "low" else "default"

    @queue_tier.setter
    def queue_tier(self, value: str | None):
        tier = str(value or "default").strip().lower()
        self._set_runtime_policy_value("queue_tier", "low" if tier == "low" else "default")

    @property
    def context_policy(self) -> dict:
        context = (self.runtime_policy or {}).get("context")
        return dict(context or {}) if isinstance(context, dict) else {}

    @context_policy.setter
    def context_policy(self, value: dict | None):
        self._set_runtime_policy_value("context", dict(value or {}))

    @property
    def runtime_provider(self) -> str:
        provider = str((self.runtime_policy or {}).get("runtime_provider") or "").strip().lower()
        if provider in {item.value for item in PromptRuntimeProvider}:
            return provider
        return PromptRuntimeProvider.QUERY_SERVICE.value

    @runtime_provider.setter
    def runtime_provider(self, value: str | None):
        provider = str(value or "").strip().lower()
        if provider not in {item.value for item in PromptRuntimeProvider}:
            provider = PromptRuntimeProvider.QUERY_SERVICE.value
        self._set_runtime_policy_value("runtime_provider", provider)

    @property
    def runtime_config(self) -> dict:
        runtime_config = (self.runtime_policy or {}).get("runtime_config")
        return dict(runtime_config or {}) if isinstance(runtime_config, dict) else {}

    @runtime_config.setter
    def runtime_config(self, value: dict | None):
        self._set_runtime_policy_value("runtime_config", dict(value or {}))


class PromptResourceBinding(Base):
    __tablename__ = "iat_prompt_resource_bindings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prompt_id = Column(
        Integer,
        ForeignKey(f"{ORM_SCHEMA}.iat_prompt.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    resource_type = Column(String(32), nullable=False, index=True)
    resource_key = Column(String(255), nullable=False)
    binding_order = Column(Integer, nullable=False, default=0)
    metadata_json = Column(JSON_NATIVE, nullable=False, default=dict)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    updated_by = Column(String(100), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "prompt_id",
            "resource_type",
            "resource_key",
            name="uix_prompt_resource_binding_resource_key",
        ),
    )

    prompt = relationship("Prompt", back_populates="resource_bindings")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class SqlSource(Base):
    """
    Canonical SQL source catalog per company.
    Runtime SQL registration is resolved from this table (not directly from YAML).
    """
    __tablename__ = "iat_sql_sources"

    SOURCE_YAML = "YAML"
    SOURCE_USER = "USER"

    CONNECTION_DIRECT = "direct"
    CONNECTION_BRIDGE = "bridge"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)

    database = Column(String, nullable=False)
    connection_type = Column(String(32), nullable=False, default=CONNECTION_DIRECT)
    connection_string_env = Column(String, nullable=True)
    schema = Column(String, nullable=False, default="public")
    description = Column(Text, nullable=True)
    bridge_id = Column(String, nullable=True)
    include_all_tables = Column(Boolean, nullable=False, default=True)
    included_tables = Column(JSON_NATIVE, nullable=False, default=list)

    source = Column(String(16), nullable=False, default=SOURCE_YAML)
    is_active = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("company_id", "database", name="uix_company_sql_source_database"),
    )

    company = relationship("Company", back_populates="sql_sources")
    sql_datasets = relationship("SqlDataset", back_populates="sql_source", cascade="all, delete-orphan")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class Bridge(Base):
    """
    An on-premise IAToolkit Bridge agent registered for a company.

    Before this table, `bridge_id` was just the `key_name` of an API key,
    referenced as free text from SQL sources and HTTP tools with nothing
    linking the three. That had two costs worth remembering:

      * `key_name` has no uniqueness constraint, so two companies could pick
        the same bridge name and collide (see BridgeService's Redis key
        helpers in iatoolkit-enterprise for how that is scoped now).
      * A typo in a SQL source's `bridge_id` was indistinguishable at runtime
        from a bridge that was simply down — both surfaced as
        "Bridge '<id>' is not connected".

    Identity now lives here, and the API key is a satellite pointed at by
    `api_key_id`. That means the key can be rotated without touching
    `bridge_id`, and renaming a key no longer breaks routing.

    Columns below the identity block are runtime state, written by the
    server as bridges connect and report in. They are denormalized here on
    purpose: live status lives in Redis (cheap, high frequency) and is
    flushed to this table on transitions and periodically, so that status
    survives a worker restart and can be queried across companies for the
    hosting control center.
    """
    __tablename__ = "iat_bridges"

    STATUS_CONNECTED = "connected"
    STATUS_DISCONNECTED = "disconnected"
    STATUS_NEVER_CONNECTED = "never_connected"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)

    # Identity
    bridge_id = Column(String, nullable=False)
    display_name = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    api_key_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_api_keys.id", ondelete="SET NULL"), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)

    # Runtime state
    status = Column(String(32), nullable=False, default=STATUS_NEVER_CONNECTED)
    last_connected_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    last_disconnected_at = Column(DateTime, nullable=True)
    last_disconnect_reason = Column(String, nullable=True)

    # Telemetry reported by the agent
    agent_version = Column(String, nullable=True)
    capabilities = Column(JSON_NATIVE, nullable=False, default=list)
    exposed_resources = Column(JSON_NATIVE, nullable=False, default=dict)
    last_remote_addr = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        # bridge_id is chosen by the customer, so names like "prod" are
        # expected — unique per company, not globally.
        UniqueConstraint("company_id", "bridge_id", name="uix_company_bridge_id"),
    )

    company = relationship("Company", back_populates="bridges")
    api_key = relationship("ApiKey")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class SqlDataset(Base):
    """
    Reusable SQL dataset definitions for pipelines and other batch features.
    A dataset references a SQL connection and defines how to select rows.
    """
    __tablename__ = "iat_sql_datasets"

    QUERY_MODE_TABLE_VIEW = "table_view"
    QUERY_MODE_SQL_QUERY = "sql_query"

    SOURCE_USER = "USER"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False)
    sql_source_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_sql_sources.id", ondelete="CASCADE"), nullable=False)

    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    query_mode = Column(String(32), nullable=False, default=QUERY_MODE_TABLE_VIEW)
    table_name = Column(String, nullable=True)
    query_sql = Column(Text, nullable=True)
    primary_key = Column(String, nullable=False)
    selected_columns = Column(JSON_NATIVE, nullable=False, default=list)
    filter_sql = Column(Text, nullable=True)
    order_by_sql = Column(Text, nullable=True)
    limit_rows = Column(Integer, nullable=True)

    source = Column(String(16), nullable=False, default=SOURCE_USER)
    is_active = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uix_company_sql_dataset_name"),
    )

    company = relationship("Company", back_populates="sql_datasets")
    sql_source = relationship("SqlSource", back_populates="sql_datasets")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class McpToken(Base):
    SUBJECT_TYPE_USER = "user"
    SUBJECT_TYPE_SERVICE = "service"

    __tablename__ = "iat_mcp_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey(f"{ORM_SCHEMA}.iat_companies.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_type = Column(String, nullable=False, index=True, default=SUBJECT_TYPE_USER)
    subject_identifier = Column(String, nullable=False, index=True)
    created_by_identifier = Column(String, nullable=False, index=True)
    name = Column(String, nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    token_encrypted = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "subject_type",
            "subject_identifier",
            "name",
            name="uix_mcp_token_company_subject_name",
        ),
    )

    company = relationship("Company", back_populates="mcp_tokens")

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class AccessLog(Base):
    # Modelo ORM para registrar cada intento de acceso a la plataforma.
    __tablename__ = 'iat_access_log'

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    company_short_name = Column(String, nullable=False, index=True)
    user_identifier = Column(String, index=True)

    # Cómo y el Resultado
    auth_type = Column(String, nullable=False) # 'local', 'external_api', 'redeem_token', etc.
    outcome = Column(String, nullable=False)   # 'success' o 'failure'
    reason_code = Column(String)               # Causa de fallo, ej: 'INVALID_CREDENTIALS'

    # Contexto de la Petición
    source_ip = Column(String, nullable=False)
    user_agent_hash = Column(String)           # Hash corto del User-Agent
    request_path = Column(String, nullable=False)

    def __repr__(self):
        return (f"<AccessLog(id={self.id}, company='{self.company_short_name}', "
                f"user='{self.user_identifier}', outcome='{self.outcome}')>")


class ModelCatalogStatus(str, enum.Enum):
    """Whether a catalogue entry is offered to companies.

    Publishing is the operator's decision and it is gated: a model with no
    active rate card cannot be published, because a company enabling it would
    consume something IAToolkit has no price for. The exception is declared, not
    assumed — see `ModelBillingPolicy`.
    """

    draft = "draft"
    published = "published"
    retired = "retired"


class ModelBillingPolicy(str, enum.Enum):
    """Whether serving a model costs IAToolkit money per token.

    This exists to keep one question from having two meanings. "No rate card"
    used to be ambiguous: it could mean nobody priced it yet, or it could mean
    there is genuinely nothing to price — a model running locally, on a
    self-hosted HuggingFace endpoint, or behind a customer's own gateway, where
    no provider sends IAToolkit a bill per token.

    Both cases are real and they need opposite handling, so the operator says
    which it is. `metered` keeps the guardrail: no active rate card, no
    publishing. `not_billable` lifts it, and is a deliberate declaration rather
    than the absence of data — a model marked this way never reaches an invoice,
    whatever the entitlement says.
    """

    metered = "metered"
    not_billable = "not_billable"

    @property
    def requires_rate_card(self) -> bool:
        return self is ModelBillingPolicy.metered

    @classmethod
    def parse(cls, raw) -> "ModelBillingPolicy":
        """Read a stored or submitted value, defaulting to the safe direction.

        An unrecognised value reads as `metered`: keeping the rate card
        requirement is recoverable, while quietly treating a paid model as free
        is consumption nobody charged for.
        """
        value = str(getattr(raw, "value", raw) or "").strip().lower()
        try:
            return cls(value)
        except ValueError:
            return cls.metered


class ModelCredentialOwner(str, enum.Enum):
    """Whose provider key pays for a model's tokens.

    This is the commercial fork of the whole feature. With `platform` the
    operator resells execution and meters it; with `company` the customer
    brought their own key, so the tokens are billed to them by their provider
    and IAToolkit must not meter or invoice that consumption.
    """

    platform = "platform"
    company = "company"

    @property
    def is_metered(self) -> bool:
        return self is ModelCredentialOwner.platform


class ModelCatalogEntry(Base):
    """A model IAToolkit knows about, with the copy shown to customers.

    The single source of truth for `model_key`, which until now was typed by
    hand in each company's YAML and in each rate card, with no list of what
    existed and nothing checking that a key in use had a price.

    One key per route, not per model: `deepseek-v4-flash` and
    `deepseek/deepseek-v4-flash` are the same model reached through DeepSeek
    directly and through OpenRouter, and they are priced differently, so they
    are two entries.

    `display_name` and `description` are IAToolkit's own words, not the
    provider's: "Fast and cheap" is a recommendation to a customer choosing
    from a list, and no upstream catalogue writes that.
    """

    __tablename__ = 'iat_model_catalog'

    id = Column(Integer, primary_key=True, autoincrement=True)

    #: Canonical key. Everything else — rate cards, usage rows, entitlements —
    #: refers to a model through this exact string.
    model_key = Column(String(120), nullable=False, unique=True, index=True)
    provider = Column(String(60), nullable=False, index=True)

    #: How to reach this model, when reaching it is a decision: the endpoint and
    #: the name of the environment variable holding its credential.
    #:
    #: A JSON object rather than columns because providers do not agree on what
    #: they need — an Azure deployment wants a deployment name and an api version,
    #: a gateway may want headers — and `base_url` is meaningless for the
    #: providers whose SDK knows its own. What may go in here is declared per
    #: provider in `PROVIDER_ROUTE_PARAMS` and validated on write: an unvalidated
    #: blob becomes decoration, and a typo in a key is silent.
    #:
    #: Empty means "ask the company's own configuration", which is what every
    #: entry did before this existed.
    route_config = Column(JSON, nullable=False, default=dict)

    display_name = Column(String(120), nullable=False)
    description = Column(Text, nullable=False, default="")

    #: Tokens the route accepts per request, input and output together, and the
    #: most it will write in one answer. The conversation history is sized from
    #: them. Written by `models-sync` from the upstream catalogue on every run,
    #: never by hand: NULL means no sync has seen this model yet.
    context_window = Column(Integer, nullable=True)
    max_output_tokens = Column(Integer, nullable=True)

    #: What the upstream catalogue says the route accepts: input modalities,
    #: supported parameters, expiration date (BL-009, Fase F). Written by
    #: `models-sync`, never by hand; empty means no sync has seen the model yet.
    capabilities = Column(JSON, nullable=False, default=dict)

    status = Column(String(16), nullable=False, default=ModelCatalogStatus.draft.value, index=True)

    #: Whether serving this model costs IAToolkit money per token, and so
    #: whether publishing it requires a rate card. Defaults to `metered`: a
    #: model that turns out to be free can be corrected, while a paid model
    #: treated as free is revenue that silently never appears.
    billing_policy = Column(
        String(16), nullable=False, default=ModelBillingPolicy.metered.value, index=True
    )


    #: Where the entry came from: `manual` or a sync source such as
    #: `openrouter`. A synced entry still needs publishing by hand.
    source = Column(String(32), nullable=False, default="manual")
    last_synced_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class CompanyModelEntitlement(Base):
    """A model a company has enabled, and whose key pays for it.

    Enabling is the customer's decision; publishing is the operator's. This row
    is the customer's side of it, and `credential_owner` is what decides
    whether the resulting consumption is metered.
    """

    __tablename__ = 'iat_company_model_entitlements'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_short_name = Column(String(120), nullable=False, index=True)
    model_key = Column(String(120), nullable=False, index=True)

    credential_owner = Column(
        String(16), nullable=False, default=ModelCredentialOwner.platform.value, index=True
    )
    #: Name of the CompanySecret holding the customer's key. Required when
    #: credential_owner is `company`, meaningless otherwise.
    secret_key_name = Column(String(120), nullable=True)

    #: The model this company's requests use when none is specified.
    is_default = Column(Boolean, nullable=False, default=False)

    #: Default reasoning effort for this company when this model answers. This
    #: is deliberately not on the shared catalogue entry: one company may want a
    #: cheap default while another spends more reasoning on the same route.
    reasoning_effort = Column(String(16), nullable=True)

    is_active = Column(Boolean, nullable=False, default=True, index=True)

    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("company_short_name", "model_key", name="uq_iat_company_model_entitlement"),
    )

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}


class DataErasureRequest(Base):
    """The receipt of erasing a person from a company (BL-034, R9): who asked,
    when, and how many rows each table lost or had pseudonymized. Never the
    erased data, and never who was erased: only the pseudonym that replaced them."""
    __tablename__ = 'iat_data_erasure_requests'

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_short_name = Column(String(120), nullable=False, index=True)
    pseudonym = Column(String(64), nullable=False, index=True)
    requested_by = Column(String(255), nullable=False)
    status = Column(String(16), nullable=False, default="completed")
    #: The account's outcome: left_company, deleted or not_found.
    account_outcome = Column(String(32), nullable=True)
    summary = Column(JSON, nullable=False, default=dict)
    files_deleted = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    def to_dict(self):
        return {column.key: getattr(self, column.key) for column in class_mapper(self.__class__).columns}
