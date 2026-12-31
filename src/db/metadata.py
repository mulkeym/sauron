from __future__ import annotations
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, inspect, or_, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from sqlalchemy import update
from src.db.models import (
    Base, DocumentRecord, Category, CategoryProposal, Entity, EntityMention,
    EntityMergeProposal, Relationship, AclGroup, Persona, Dataset, WebConnector,
    RegisteredSchema, SchemaHintRecord, ApiApplication, ApiKeyRecord,
    QueryActivity, QueryMetrics, FigureAssetRecord, FigureLinkRecord, UploadRecord, DocumentActivity, PageAccess,
)
from src.db.schema_registry import TableSchema, ColumnSchema
from src.db.hint_store import SchemaHint

# Defaults seeded when the tables are empty (lab / local testing)
LONGEST_QUESTION = 20_000  # letters that are recorded; what is cut ends in […]
DEFAULT_ACL_GROUPS = [
    {"name": "it_support", "display_name": "IT Support", "description": "IT help desk and support staff"},
    {"name": "devops", "display_name": "DevOps", "description": "DevOps and infrastructure team"},
    {"name": "cybersecurity", "display_name": "Cybersecurity", "description": "Information security team"},
    {"name": "engineering", "display_name": "Engineering", "description": "Software and systems engineering"},
    {"name": "finance", "display_name": "Finance", "description": "Finance and budget team"},
    {"name": "executives", "display_name": "Executives", "description": "Leadership and executives"},
    {"name": "compliance", "display_name": "Compliance", "description": "Compliance and regulatory"},
    {"name": "contracts", "display_name": "Contracts", "description": "Contracts and procurement"},
    {"name": "clinical", "display_name": "Clinical", "description": "Clinical and medical staff"},
    {"name": "medical", "display_name": "Medical", "description": "Medical systems and support"},
    {"name": "biomedical", "display_name": "Biomedical", "description": "Biomedical device engineering"},
]

DEFAULT_PERSONAS = [
    {"name": "mike", "display_name": "Mike (Finance, Executives)", "role": "Finance Manager",
     "groups": ["finance", "executives"], "sort_order": 10},
    {"name": "bob", "display_name": "Bob (IT Support, DevOps)", "role": "IT Support Engineer",
     "groups": ["it_support", "devops"], "sort_order": 20},
    {"name": "sarah", "display_name": "Sarah (Engineering)", "role": "Software Engineer",
     "groups": ["engineering"], "sort_order": 30},
    {"name": "carol", "display_name": "Carol (Contracts, Executives)", "role": "Contracts Manager",
     "groups": ["contracts", "executives"], "sort_order": 40},
    {"name": "alice", "display_name": "Alice (All Groups)", "role": "Compliance Officer",
     "groups": [g["name"] for g in DEFAULT_ACL_GROUPS], "sort_order": 50},
    {"name": "dave", "display_name": "Dave (Engineering Intern)", "role": "Intern (limited access)",
     "groups": ["engineering"], "sort_order": 60},
]


class MetadataStore:
    def __init__(self, database_url: str | None = None):
        if database_url is None:
            from src.config import settings
            database_url = settings.database_url
        self.engine = create_async_engine(database_url)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.new_installation = False

    async def init(self):
        async with self.engine.begin() as conn:
            self.new_installation = not await conn.run_sync(lambda c: inspect(c).has_table(DocumentRecord.__tablename__))
            await conn.run_sync(Base.metadata.create_all)
        # Migrate: add columns that may not exist in older databases
        await self._migrate()
        await self.seed_access_control_defaults()
        # Application API keys (DB-backed); import legacy settings keys if needed
        try:
            from src.auth.api_key import seed_legacy_api_keys
            await seed_legacy_api_keys(self)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("API key seed/cache deferred: %s", e)

    async def _migrate(self):
        """Add new columns to existing tables if they don't exist."""
        from sqlalchemy import text
        async with self.engine.begin() as conn:
            migrations = [
                ("content_hash", "documents", 'TEXT DEFAULT ""'),
                ("application_id", "documents", "INTEGER DEFAULT 0"),
                ("proposed_grs", "category_proposals", 'TEXT DEFAULT ""'),
                ("additional_urls", "web_connectors", "TEXT DEFAULT '[]'"),
                ("source_url", "documents", 'TEXT DEFAULT ""'),
                ("dataset_id", "documents", "INTEGER DEFAULT 0"),
                ("dataset_id", "web_connectors", "INTEGER DEFAULT 0"),
                ("summary", "documents", 'TEXT DEFAULT ""'),
                ("metadata_tags", "documents", "TEXT DEFAULT '{}'"),
                ("managing_groups", "datasets", "TEXT DEFAULT '[]'"),
                ("reading", "documents", "TEXT"),
                ("own_groups", "documents", "BOOLEAN"),  # empty until it is worked out below
                ("result", "query_activity", "TEXT"),
                ("reason", "query_activity", "TEXT"),
                ("steps", "query_activity", "TEXT"),
                ("sources", "query_activity", "TEXT"),
                ("notes", "query_activity", "TEXT"),
                ("pictures", "query_activity", "INTEGER"),
            ]
            for col, table, col_type in migrations:
                try:
                    await conn.execute(text(f"SELECT {col} FROM {table} LIMIT 1"))
                except Exception:
                    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))

            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_query_activity_created_at ON query_activity (created_at)"))

            # Migrate data from old applications table to datasets
            try:
                count = (await conn.execute(text("SELECT count(*) FROM applications"))).scalar()
                if count and count > 0:
                    ds_count = (await conn.execute(text("SELECT count(*) FROM datasets"))).scalar()
                    if ds_count == 0:
                        await conn.execute(text(
                            "INSERT INTO datasets (id, name, slug, description, owner, default_acl_groups, allowed_categories, active, created_at) "
                            "SELECT id, name, slug, description, owner, default_acl_groups, allowed_categories, active, created_at FROM applications"
                        ))
            except Exception:
                pass  # applications table may not exist on fresh installs

            # Carry application_id over to dataset_id, once. It is cleared, because a document
            # that is taken out of its dataset later must not go back at the next start.
            for table in ("documents", "web_connectors"):
                try:
                    await conn.execute(text(f"UPDATE {table} SET dataset_id = CASE WHEN dataset_id = 0 THEN application_id "
                                            "ELSE dataset_id END, application_id = 0 WHERE application_id != 0"))
                except Exception:
                    pass  # only older databases have the column

            # Datasets now decide who can use their documents. One that is shared differently
            # today keeps its groups, so nobody gains or loses a document. SQLite adds a column
            # at once, so an interrupted upgrade is finished here at the next start.
            undecided = (await conn.execute(select(DocumentRecord.doc_id, DocumentRecord.dataset_id, DocumentRecord.acl_groups)
                                            .where(DocumentRecord.own_groups.is_(None)))).all()
            if undecided:
                defaults = {row.id: set(row.default_acl_groups or []) for row in
                            await conn.execute(select(Dataset.id, Dataset.default_acl_groups))}
                for row in undecided:
                    own = row.dataset_id in defaults and set(row.acl_groups or []) != defaults[row.dataset_id]
                    await conn.execute(update(DocumentRecord).where(DocumentRecord.doc_id == row.doc_id).values(own_groups=own))

    async def add_document(
        self,
        doc_id,
        filename,
        doc_type,
        acl_groups,
        chunk_count,
        uploaded_by,
        category="",
        content_hash="",
        dataset_id=0,
        source_url="",
        summary="",
        metadata_tags=None,
        own_groups=None,
        reading=None,
    ):
        """``own_groups`` says whether the document keeps its groups when its dataset's
        change. Left out, it does if they differ from the dataset's now."""
        if own_groups is None:
            dataset = await self.get_dataset(dataset_id) if dataset_id else None
            own_groups = dataset is not None and set(acl_groups or []) != set(dataset.default_acl_groups or [])
        record = DocumentRecord(
            own_groups=own_groups,
            reading=reading,
            doc_id=doc_id,
            dataset_id=dataset_id,
            source_url=source_url,
            filename=filename,
            doc_type=doc_type,
            content_hash=content_hash,
            acl_groups=acl_groups,
            chunk_count=chunk_count,
            uploaded_by=uploaded_by,
            category=category,
            summary=summary,
            metadata_tags=metadata_tags or {},
        )
        async with self.session_factory() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
        return record

    async def find_by_content_hash(self, content_hash: str, user_groups=None, for_groups=()):
        """Find an existing document with the same content hash. With ``user_groups``, only one
        that a person in these groups can use now, and that everyone in ``for_groups`` can read."""
        async with self.session_factory() as session:
            result = await session.execute(
                select(DocumentRecord).where(DocumentRecord.content_hash == content_hash).order_by(DocumentRecord.doc_id))
            docs = await self._usable(list(result.scalars()), user_groups)
        return next((d for d in docs if user_groups is None or set(for_groups) <= set(d.acl_groups or [])), None)

    # Uploads that aren't ready, and the record of changes to files

    async def open_upload(self, *, job_id, action, filename, doc_id="", dataset_id=0, **fields):
        """Earlier failures of the same file are settled by trying again."""
        async with self.session_factory() as session:
            await session.execute(delete(UploadRecord).where(
                UploadRecord.state != "open", UploadRecord.action == action, UploadRecord.filename == filename,
                UploadRecord.doc_id == doc_id, UploadRecord.dataset_id == dataset_id))
            session.add(UploadRecord(job_id=job_id, action=action, filename=filename, doc_id=doc_id, dataset_id=dataset_id, **fields))
            await session.commit()

    async def close_upload(self, job_id: str, doc_id: str = ""):
        """It is ready, or nobody waits for it. What went wrong with ``doc_id`` before no longer matters."""
        async with self.session_factory() as session:
            done = UploadRecord.job_id == job_id
            await session.execute(delete(UploadRecord).where(
                or_(done, and_(UploadRecord.doc_id == doc_id, UploadRecord.state != "open")) if doc_id else done))
            await session.commit()

    async def fail_upload(self, job_id: str, why: str, fix: str):
        async with self.session_factory() as session:
            await session.execute(update(UploadRecord).where(UploadRecord.job_id == job_id).values(state="failed", why=why, fix=fix))
            await session.commit()

    async def interrupt_uploads(self):
        """At the start of Sauron nothing is being read, so what is still open was broken off."""
        async with self.session_factory() as session:
            for action, why, fix in (
                    ("add", "Sauron was restarted before this file was read.", "Upload it again."),
                    ("replace", "Sauron was restarted before the new version was read. The earlier one stays in use.", "Replace it again."),
                    ("read again", "Sauron was restarted before this file was read again. The earlier version stays in use.", "Read it again.")):
                await session.execute(update(UploadRecord).where(UploadRecord.state == "open", UploadRecord.action == action)
                                      .values(state="interrupted", why=why, fix=fix))
            await session.commit()

    async def list_uploads(self, dataset_id: int | None = None):
        async with self.session_factory() as session:
            chosen = select(UploadRecord).order_by(UploadRecord.created_at.desc())
            return list((await session.execute(
                chosen if dataset_id is None else chosen.where(UploadRecord.dataset_id == dataset_id))).scalars())

    async def get_upload(self, job_id: str):
        async with self.session_factory() as session:
            return await session.get(UploadRecord, job_id)

    async def add_activity(self, who: str, action: str, doc_id: str, filename: str, dataset_id: int):
        async with self.session_factory() as session:
            session.add(DocumentActivity(who=who, action=action, doc_id=doc_id, filename=filename, dataset_id=dataset_id or 0))
            await session.commit()

    async def list_activity(self, doc_id: str | None = None, limit: int = 200):
        """The latest changes first."""
        async with self.session_factory() as session:
            chosen = select(DocumentActivity).order_by(DocumentActivity.id.desc()).limit(limit)
            return list((await session.execute(
                chosen if doc_id is None else chosen.where(DocumentActivity.doc_id == doc_id))).scalars())

    async def get_document(self, doc_id):
        async with self.session_factory() as session:
            return await session.get(DocumentRecord, doc_id)

    async def store_figure_link(self, token_hash, signed_capability, expires_at, now):
        async with self.session_factory() as session:
            await session.execute(delete(FigureLinkRecord).where(FigureLinkRecord.expires_at <= now))
            session.add(FigureLinkRecord(token_hash=token_hash,
                signed_capability=signed_capability, expires_at=expires_at))
            await session.commit()

    async def add_page_access(self, token_hash: str, username: str, groups: list[str], expires_at: int, now: int):
        async with self.session_factory() as session:
            await session.execute(delete(PageAccess).where(PageAccess.expires_at <= now))
            session.add(PageAccess(token_hash=token_hash, username=username, groups=groups, expires_at=expires_at))
            await session.commit()

    async def get_page_access(self, token_hash: str, now: int):
        async with self.session_factory() as session:
            row = await session.get(PageAccess, token_hash)
            return row if row is not None and row.expires_at > now else None

    async def exchange_page_access(self, token_hash: str, new_hash: str, expires_at: int, now: int) -> bool:
        """Turn a link into a session. Of several tries at once, one succeeds."""
        async with self.session_factory() as session:
            changed = await session.execute(update(PageAccess).where(
                PageAccess.token_hash == token_hash, PageAccess.expires_at > now).values(token_hash=new_hash, expires_at=expires_at))
            await session.commit()
            return changed.rowcount == 1

    async def get_figure_link(self, token_hash):
        async with self.session_factory() as session:
            return await session.get(FigureLinkRecord, token_hash)

    async def list_documents(self, user_groups=None):
        """Every document. With ``user_groups``, only those a person in these groups can use
        now: shared with one of them (or all, for "ALL"), and not in a dataset that is off."""
        async with self.session_factory() as session:
            result = await session.execute(select(DocumentRecord))
            docs = list(result.scalars().all())
        return await self._usable(docs, user_groups)

    async def _usable(self, docs, user_groups):
        if user_groups is None:
            return docs
        off = await self.off_dataset_ids()
        return [d for d in docs if d.dataset_id not in off
                and ("ALL" in user_groups or any(g in (d.acl_groups or []) for g in user_groups))]

    async def update_document_category(self, doc_id: str, category: str):
        async with self.session_factory() as session:
            await session.execute(
                update(DocumentRecord).where(DocumentRecord.doc_id == doc_id).values(category=category)
            )
            await session.commit()

    async def update_document(self, doc_id: str, **fields):
        async with self.session_factory() as session:
            await session.execute(
                update(DocumentRecord).where(DocumentRecord.doc_id == doc_id).values(**fields)
            )
            await session.commit()

    async def purge_orphan_figures(self):
        async with self.session_factory() as session:
            await session.execute(delete(FigureAssetRecord).where(FigureAssetRecord.doc_id.not_in(select(DocumentRecord.doc_id))))
            await session.commit()

    async def put_figures(self, doc_id, figures):
        async with self.session_factory() as session:
            await session.execute(delete(FigureAssetRecord).where(FigureAssetRecord.doc_id == doc_id))
            for figure in figures:
                session.add(FigureAssetRecord(doc_id=doc_id, figure_id=figure["figure_id"], details=figure))
            await session.commit()

    async def get_figure(self, doc_id, figure_id):
        async with self.session_factory() as session:
            row = await session.get(FigureAssetRecord, (doc_id, figure_id))
            return dict(row.details) if row else None

    async def list_figures(self, doc_ids):
        if not doc_ids:
            return []
        async with self.session_factory() as session:
            rows = await session.execute(select(FigureAssetRecord).where(FigureAssetRecord.doc_id.in_(doc_ids)))
            return [{**r.details, "doc_id": r.doc_id} for r in rows.scalars()]

    async def delete_document(self, doc_id, who: str | None = None):
        """``who`` deleted it, for the record. Left out when an unfinished file is cleaned up."""
        async with self.session_factory() as session:
            doc = await session.get(DocumentRecord, doc_id)
            if doc is not None and who is not None:
                session.add(DocumentActivity(who=who, action="deleted", doc_id=doc_id, filename=doc.filename, dataset_id=doc.dataset_id or 0))
                await session.execute(delete(UploadRecord).where(UploadRecord.doc_id == doc_id, UploadRecord.state != "open"))
            await session.execute(delete(FigureAssetRecord).where(FigureAssetRecord.doc_id == doc_id))
            await session.execute(delete(DocumentRecord).where(DocumentRecord.doc_id == doc_id))
            # Also clean up entity mentions and relationships for this doc
            await session.execute(delete(EntityMention).where(EntityMention.doc_id == doc_id))
            await session.execute(delete(Relationship).where(Relationship.doc_id == doc_id))
            await session.commit()

        from src.figures.storage import FigureStore
        import asyncio
        await asyncio.to_thread(FigureStore().delete_document, doc_id)
        from src.sources.storage import OriginalStore
        await asyncio.to_thread(OriginalStore().delete_document, doc_id)

    async def add_category(self, name, description, acl_groups, routing_keywords, grs_number=""):
        record = Category(name=name, description=description, acl_groups=acl_groups, routing_keywords=routing_keywords, grs_number=grs_number)
        async with self.session_factory() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
        return record

    async def get_category(self, name):
        async with self.session_factory() as session:
            result = await session.execute(select(Category).where(Category.name == name))
            return result.scalar_one_or_none()

    async def list_categories(self):
        async with self.session_factory() as session:
            result = await session.execute(select(Category))
            return list(result.scalars().all())

    # --- Datasets ---

    async def add_dataset(self, name, slug, description="", owner="admin", default_acl_groups=None, allowed_categories=None):
        async with self.session_factory() as session:
            existing = await session.execute(select(Dataset).where(Dataset.slug == slug))
            if existing.scalar_one_or_none():
                return None
            ds = Dataset(
                name=name, slug=slug, description=description, owner=owner,
                default_acl_groups=default_acl_groups or [],
                allowed_categories=allowed_categories or [],
            )
            session.add(ds)
            await session.commit()
            await session.refresh(ds)
            return ds

    async def list_datasets(self, active_only=True):
        async with self.session_factory() as session:
            stmt = select(Dataset)
            if active_only:
                stmt = stmt.where(Dataset.active == True)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def off_dataset_ids(self) -> set[int]:
        """Datasets whose documents nobody can use until they are turned on again."""
        async with self.session_factory() as session:
            return set((await session.execute(select(Dataset.id).where(Dataset.active.is_(False)))).scalars())

    async def get_dataset(self, ds_id: int):
        async with self.session_factory() as session:
            return await session.get(Dataset, ds_id)

    async def get_dataset_by_slug(self, slug: str):
        async with self.session_factory() as session:
            result = await session.execute(select(Dataset).where(Dataset.slug == slug))
            return result.scalar_one_or_none()

    # --- Web Connectors ---

    async def add_web_connector(self, **kwargs):
        async with self.session_factory() as session:
            conn = WebConnector(**kwargs)
            session.add(conn)
            await session.commit()
            await session.refresh(conn)
            return conn

    async def list_web_connectors(self, active_only=True):
        async with self.session_factory() as session:
            stmt = select(WebConnector)
            if active_only:
                stmt = stmt.where(WebConnector.active == True)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_web_connector(self, connector_id: int):
        async with self.session_factory() as session:
            return await session.get(WebConnector, connector_id)

    async def update_web_connector(self, connector_id: int, **fields):
        async with self.session_factory() as session:
            await session.execute(
                update(WebConnector).where(WebConnector.id == connector_id).values(**fields)
            )
            await session.commit()

    # --- ACL Groups ---

    async def add_acl_group(self, name, display_name="", description="", ad_group_dn=""):
        name = (name or "").strip()
        if not name:
            return None
        async with self.session_factory() as session:
            existing = await session.execute(select(AclGroup).where(AclGroup.name == name))
            found = existing.scalar_one_or_none()
            if found:
                return found  # already exists
            group = AclGroup(
                name=name,
                display_name=display_name or name,
                description=description,
                ad_group_dn=ad_group_dn,
            )
            session.add(group)
            await session.commit()
            await session.refresh(group)
            return group

    async def list_acl_groups(self, active_only=True):
        async with self.session_factory() as session:
            stmt = select(AclGroup).order_by(AclGroup.name)
            if active_only:
                stmt = stmt.where(AclGroup.active == True)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_acl_group(self, name: str):
        async with self.session_factory() as session:
            result = await session.execute(select(AclGroup).where(AclGroup.name == name))
            return result.scalar_one_or_none()

    async def get_acl_group_names(self) -> list[str]:
        """Get just the names of active ACL groups."""
        groups = await self.list_acl_groups()
        return [g.name for g in groups]

    async def update_acl_group(self, name: str, **fields):
        """Update display fields / active flag. Name is immutable."""
        allowed = {"display_name", "description", "ad_group_dn", "active"}
        values = {k: v for k, v in fields.items() if k in allowed}
        if not values:
            return await self.get_acl_group(name)
        async with self.session_factory() as session:
            await session.execute(
                update(AclGroup).where(AclGroup.name == name).values(**values)
            )
            await session.commit()
        return await self.get_acl_group(name)

    async def set_acl_group_active(self, name: str, active: bool):
        return await self.update_acl_group(name, active=active)

    async def count_documents_for_acl_group(self, group_name: str) -> int:
        """How many documents list this group in acl_groups."""
        docs = await self.list_documents()
        return sum(1 for d in docs if group_name in (d.acl_groups or []))

    async def document_acl_group_usage(self) -> dict[str, int]:
        """Map of group name -> document count across all documents."""
        usage: dict[str, int] = {}
        for doc in await self.list_documents():
            for g in doc.acl_groups or []:
                if g:
                    usage[g] = usage.get(g, 0) + 1
        return usage

    async def discover_orphan_acl_groups(self) -> list[str]:
        """Group names present on documents but not registered (or inactive)."""
        registered = {g.name for g in await self.list_acl_groups(active_only=False)}
        usage = await self.document_acl_group_usage()
        return sorted(name for name in usage if name not in registered and name != "ALL")

    # --- Personas (lab / playground test users) ---

    async def add_persona(
        self,
        name: str,
        display_name: str = "",
        role: str = "",
        groups: list | None = None,
        sort_order: int = 0,
        active: bool = True,
    ):
        name = (name or "").strip().lower().replace(" ", "_")
        if not name:
            return None
        async with self.session_factory() as session:
            existing = await session.execute(select(Persona).where(Persona.name == name))
            if existing.scalar_one_or_none():
                return None  # already exists
            persona = Persona(
                name=name,
                display_name=display_name or name,
                role=role or "",
                groups=list(groups or []),
                sort_order=sort_order,
                active=active,
            )
            session.add(persona)
            await session.commit()
            await session.refresh(persona)
            return persona

    async def list_personas(self, active_only=True):
        async with self.session_factory() as session:
            stmt = select(Persona).order_by(Persona.sort_order, Persona.name)
            if active_only:
                stmt = stmt.where(Persona.active == True)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_persona(self, name: str):
        if not name:
            return None
        async with self.session_factory() as session:
            result = await session.execute(select(Persona).where(Persona.name == name))
            return result.scalar_one_or_none()

    async def update_persona(self, name: str, **fields):
        allowed = {"display_name", "role", "groups", "sort_order", "active"}
        values = {k: v for k, v in fields.items() if k in allowed}
        if not values:
            return await self.get_persona(name)
        async with self.session_factory() as session:
            await session.execute(
                update(Persona).where(Persona.name == name).values(**values)
            )
            await session.commit()
        return await self.get_persona(name)

    async def set_persona_active(self, name: str, active: bool):
        return await self.update_persona(name, active=active)

    async def delete_persona(self, name: str):
        async with self.session_factory() as session:
            await session.execute(delete(Persona).where(Persona.name == name))
            await session.commit()

    async def resolve_play_user_groups(self, play_user: str) -> list[str]:
        """Resolve a playground/KG identity to ACL groups.

        Accepts a persona name (preferred) or a comma-separated group list
        (custom / legacy). Empty or 'ALL' returns ['ALL'].
        """
        raw = (play_user or "").strip()
        if not raw or raw.upper() == "ALL":
            return ["ALL"]
        persona = await self.get_persona(raw)
        if persona and persona.active:
            return list(persona.groups or [])
        # Legacy / custom: treat as comma-separated groups
        return [g.strip() for g in raw.split(",") if g.strip()]

    async def uncovered_document_groups(self) -> list[str]:
        """Document ACL groups not held by any active persona."""
        usage = await self.document_acl_group_usage()
        if not usage:
            return []
        covered: set[str] = set()
        for p in await self.list_personas(active_only=True):
            covered.update(p.groups or [])
        return sorted(name for name in usage if name not in covered and name != "ALL")

    async def seed_access_control_defaults(self):
        """Seed default ACL groups and personas when tables are empty."""
        existing_groups = await self.list_acl_groups(active_only=False)
        if not existing_groups:
            for g in DEFAULT_ACL_GROUPS:
                await self.add_acl_group(**g)
        existing_personas = await self.list_personas(active_only=False)
        if not existing_personas:
            for p in DEFAULT_PERSONAS:
                await self.add_persona(**p)

    # --- API applications & keys (service credentials) ---

    async def add_api_application(
        self,
        name: str,
        display_name: str = "",
        description: str = "",
        active: bool = True,
    ):
        name = (name or "").strip().lower().replace(" ", "-")
        if not name:
            return None
        async with self.session_factory() as session:
            existing = await session.execute(
                select(ApiApplication).where(ApiApplication.name == name)
            )
            if existing.scalar_one_or_none():
                return None
            app = ApiApplication(
                name=name,
                display_name=display_name or name,
                description=description or "",
                active=active,
            )
            session.add(app)
            await session.commit()
            await session.refresh(app)
            return app

    async def list_api_applications(self, active_only: bool = False):
        async with self.session_factory() as session:
            stmt = select(ApiApplication).order_by(ApiApplication.name)
            if active_only:
                stmt = stmt.where(ApiApplication.active == True)  # noqa: E712
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_api_application(self, app_id: int):
        async with self.session_factory() as session:
            return await session.get(ApiApplication, app_id)

    async def get_api_application_by_name(self, name: str):
        if not name:
            return None
        async with self.session_factory() as session:
            result = await session.execute(
                select(ApiApplication).where(ApiApplication.name == name)
            )
            return result.scalar_one_or_none()

    async def update_api_application(self, app_id: int, **fields):
        allowed = {"display_name", "description", "active"}
        values = {k: v for k, v in fields.items() if k in allowed}
        if not values:
            return await self.get_api_application(app_id)
        async with self.session_factory() as session:
            await session.execute(
                update(ApiApplication).where(ApiApplication.id == app_id).values(**values)
            )
            await session.commit()
        return await self.get_api_application(app_id)

    async def delete_api_application(self, app_id: int):
        """Delete app and all its keys."""
        async with self.session_factory() as session:
            await session.execute(
                delete(ApiKeyRecord).where(ApiKeyRecord.application_id == app_id)
            )
            await session.execute(
                delete(ApiApplication).where(ApiApplication.id == app_id)
            )
            await session.commit()

    async def add_api_key_record(
        self,
        application_id: int,
        key_hash: str,
        key_prefix: str = "",
        label: str = "",
    ):
        async with self.session_factory() as session:
            rec = ApiKeyRecord(
                application_id=application_id,
                key_hash=key_hash,
                key_prefix=key_prefix or "",
                label=label or "",
                active=True,
            )
            session.add(rec)
            await session.commit()
            await session.refresh(rec)
            return rec

    async def list_api_keys_for_app(self, application_id: int, include_revoked: bool = True):
        async with self.session_factory() as session:
            stmt = (
                select(ApiKeyRecord)
                .where(ApiKeyRecord.application_id == application_id)
                .order_by(ApiKeyRecord.created_at.desc())
            )
            if not include_revoked:
                stmt = stmt.where(ApiKeyRecord.revoked_at.is_(None), ApiKeyRecord.active == True)  # noqa: E712
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_api_key_by_hash(self, key_hash: str):
        async with self.session_factory() as session:
            result = await session.execute(
                select(ApiKeyRecord).where(ApiKeyRecord.key_hash == key_hash)
            )
            return result.scalar_one_or_none()

    async def get_api_key(self, key_id: int):
        async with self.session_factory() as session:
            return await session.get(ApiKeyRecord, key_id)

    async def revoke_api_key(self, key_id: int):
        from datetime import datetime, timezone
        async with self.session_factory() as session:
            await session.execute(
                update(ApiKeyRecord)
                .where(ApiKeyRecord.id == key_id)
                .values(active=False, revoked_at=datetime.now(timezone.utc))
            )
            await session.commit()
        return await self.get_api_key(key_id)

    async def touch_api_key(self, key_id: int):
        from datetime import datetime, timezone
        async with self.session_factory() as session:
            await session.execute(
                update(ApiKeyRecord)
                .where(ApiKeyRecord.id == key_id)
                .values(last_used_at=datetime.now(timezone.utc))
            )
            await session.commit()

    async def count_api_keys(self) -> int:
        async with self.session_factory() as session:
            result = await session.execute(select(ApiKeyRecord))
            return len(list(result.scalars().all()))

    async def list_active_api_key_hashes(self) -> list[dict]:
        """Join active keys with active applications for the auth cache."""
        async with self.session_factory() as session:
            result = await session.execute(
                select(ApiKeyRecord, ApiApplication)
                .join(ApiApplication, ApiKeyRecord.application_id == ApiApplication.id)
                .where(
                    ApiKeyRecord.active == True,  # noqa: E712
                    ApiKeyRecord.revoked_at.is_(None),
                    ApiApplication.active == True,  # noqa: E712
                )
            )
            out = []
            for key, app in result.all():
                out.append({
                    "key_id": key.id,
                    "key_hash": key.key_hash,
                    "key_prefix": key.key_prefix,
                    "application_id": app.id,
                    "application_name": app.name,
                })
            return out

    async def add_proposal(self, proposed_name, proposed_description, proposed_acl_groups, proposed_keywords, proposed_by, proposed_grs=""):
        record = CategoryProposal(proposed_name=proposed_name, proposed_description=proposed_description, proposed_acl_groups=proposed_acl_groups, proposed_keywords=proposed_keywords, proposed_grs=proposed_grs, proposed_by=proposed_by)
        async with self.session_factory() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
        return record

    async def list_proposals(self, status="pending"):
        async with self.session_factory() as session:
            result = await session.execute(select(CategoryProposal).where(CategoryProposal.status == status))
            return list(result.scalars().all())

    async def approve_proposal(self, proposal_id, approved_by):
        async with self.session_factory() as session:
            proposal = await session.get(CategoryProposal, proposal_id)
            if proposal:
                proposal.status = "approved"
                proposal.reviewed_by = approved_by
                cat = Category(name=proposal.proposed_name, description=proposal.proposed_description, acl_groups=proposal.proposed_acl_groups, routing_keywords=proposal.proposed_keywords, grs_number=proposal.proposed_grs if hasattr(proposal, 'proposed_grs') else "")
                session.add(cat)
                await session.commit()

    async def reject_proposal(self, proposal_id, rejected_by):
        async with self.session_factory() as session:
            proposal = await session.get(CategoryProposal, proposal_id)
            if proposal:
                proposal.status = "rejected"
                proposal.reviewed_by = rejected_by
                await session.commit()

    async def add_entity(self, name, entity_type, first_seen_doc_id):
        async with self.session_factory() as session:
            # 1. Exact match
            result = await session.execute(select(Entity).where(Entity.name == name, Entity.entity_type == entity_type))
            existing = result.scalar_one_or_none()
            if existing:
                return existing.id

            # 2. Case-insensitive match (e.g., "USA" matches "usa" or "Usa")
            result = await session.execute(
                select(Entity).where(
                    Entity.name.ilike(name),
                    Entity.entity_type == entity_type,
                )
            )
            ci_match = result.scalars().first()
            if ci_match:
                # Keep the longer or more capitalized name as canonical
                if len(name) > len(ci_match.name) or (name[0].isupper() and not ci_match.name[0].isupper()):
                    ci_match.name = name
                    await session.commit()
                return ci_match.id

            # 3. Normalized match — strip punctuation and compare
            #    Catches "U.S. Army" vs "US Army", "U.S.A." vs "USA"
            import re
            normalized = re.sub(r'[.\-\s]+', ' ', name).strip().lower()
            if len(normalized) >= 3:
                all_same_type = await session.execute(
                    select(Entity).where(Entity.entity_type == entity_type)
                )
                for candidate in all_same_type.scalars().all():
                    candidate_norm = re.sub(r'[.\-\s]+', ' ', candidate.name).strip().lower()
                    if candidate_norm == normalized:
                        # Keep the more descriptive name
                        if len(name) > len(candidate.name):
                            candidate.name = name
                            await session.commit()
                        return candidate.id

            # 4. No match found — create new entity
            entity = Entity(name=name, entity_type=entity_type, first_seen_doc_id=first_seen_doc_id)
            session.add(entity)
            await session.commit()
            await session.refresh(entity)
            return entity.id

    async def add_mention(self, entity_id, doc_id, chunk_index, context_snippet):
        async with self.session_factory() as session:
            mention = EntityMention(entity_id=entity_id, doc_id=doc_id, chunk_index=chunk_index, context_snippet=context_snippet[:200])
            session.add(mention)
            await session.commit()

    async def add_relationship(self, source_entity_id, target_entity_id, relationship_type, doc_id, context_snippet=""):
        async with self.session_factory() as session:
            rel = Relationship(source_entity_id=source_entity_id, target_entity_id=target_entity_id, relationship_type=relationship_type, doc_id=doc_id, context_snippet=context_snippet[:200])
            session.add(rel)
            await session.commit()

    async def add_query_activity(
        self,
        *,
        source: str,
        tool: str,
        username: str = "",
        user_groups: list | None = None,
        query_text: str = "",
        strategy: str = "",
        duration_seconds: float = 0.0,
        status: str = "ok",
        cache_hit: bool = False,
        error: str = "",
        **about_the_answer,
    ):
        """``about_the_answer``: result, reason, steps, sources, notes and pictures, if they are known."""
        text = query_text or ""
        record = QueryActivity(
            source=source,
            tool=tool,
            username=username or "",
            user_groups=list(user_groups or []),
            query_text=text if len(text) <= LONGEST_QUESTION else text[:LONGEST_QUESTION] + " […]",
            strategy=strategy or "",
            duration_seconds=duration_seconds,
            status=status or "ok",
            cache_hit=bool(cache_hit),
            error=(error or "")[:200],
            **about_the_answer,
        )
        async with self.session_factory() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
        return record

    async def list_recent_query_activity(self, limit: int = 10):
        async with self.session_factory() as session:
            result = await session.execute(
                select(QueryActivity)
                .order_by(QueryActivity.created_at.desc(), QueryActivity.id.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def forget_questions(self, days: int, *, now: datetime | None = None) -> int:
        """Delete questions, and who asked them, that are older than ``days``. 0 keeps all."""
        if not days:
            return 0
        limit = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        async with self.session_factory() as session:
            gone = [await session.execute(delete(table).where(table.created_at < limit)) for table in (QueryActivity, QueryMetrics)]
            await session.commit()
            return sum(result.rowcount for result in gone)

    async def search_entities(self, query, entity_type=None):
        async with self.session_factory() as session:
            stmt = select(Entity).where(Entity.name.ilike(f"%{query}%"))
            if entity_type:
                stmt = stmt.where(Entity.entity_type == entity_type)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def graph_query(self, entity_names: list[str], relationship_types: list[str] | None = None, depth: int = 1) -> dict:
        """Query the knowledge graph by entity names and traverse relationships.

        Returns connected entities, their relationships, and the doc_ids/chunk_indexes
        where they were mentioned — so we can pull the right chunks from the vector store.
        """
        from sqlalchemy import or_, text

        async with self.session_factory() as session:
            # Step 1: Find matching seed entities
            conditions = [Entity.name.ilike(f"%{name}%") for name in entity_names if name]
            if not conditions:
                return {"entities": [], "relationships": [], "doc_chunks": []}

            result = await session.execute(select(Entity).where(or_(*conditions)))
            seed_entities = list(result.scalars().all())
            if not seed_entities:
                return {"entities": [], "relationships": [], "doc_chunks": []}

            # Step 2: Traverse relationships up to `depth` hops
            visited_ids = {e.id for e in seed_entities}
            all_entities = list(seed_entities)
            all_relationships = []
            frontier_ids = visited_ids.copy()

            for _ in range(depth):
                if not frontier_ids:
                    break

                # Find relationships connected to the frontier
                rel_result = await session.execute(
                    select(Relationship).where(
                        or_(
                            Relationship.source_entity_id.in_(frontier_ids),
                            Relationship.target_entity_id.in_(frontier_ids),
                        )
                    )
                )
                rels = list(rel_result.scalars().all())

                # Filter by relationship type if specified
                if relationship_types:
                    rels = [r for r in rels if r.relationship_type in relationship_types]

                next_frontier = set()
                for r in rels:
                    all_relationships.append(r)
                    for eid in (r.source_entity_id, r.target_entity_id):
                        if eid not in visited_ids:
                            next_frontier.add(eid)
                            visited_ids.add(eid)

                # Fetch newly discovered entities
                if next_frontier:
                    new_result = await session.execute(
                        select(Entity).where(Entity.id.in_(next_frontier))
                    )
                    all_entities.extend(new_result.scalars().all())

                frontier_ids = next_frontier

            # Step 3: Get all doc_id + chunk_index mentions for discovered entities
            mention_result = await session.execute(
                select(EntityMention).where(EntityMention.entity_id.in_(visited_ids))
            )
            mentions = list(mention_result.scalars().all())

            # Build unique doc_chunk pairs for retrieval
            doc_chunks = list({(m.doc_id, m.chunk_index) for m in mentions})

            # Build entity lookup for relationship formatting
            entity_map = {e.id: e for e in all_entities}

            formatted_rels = []
            for r in all_relationships:
                src = entity_map.get(r.source_entity_id)
                tgt = entity_map.get(r.target_entity_id)
                if src and tgt:
                    formatted_rels.append({
                        "source": src.name,
                        "source_type": src.entity_type,
                        "target": tgt.name,
                        "target_type": tgt.entity_type,
                        "relationship": r.relationship_type,
                        "doc_id": r.doc_id,
                        "context": r.context_snippet,
                    })

            return {
                "entities": [{"id": e.id, "name": e.name, "type": e.entity_type} for e in all_entities],
                "relationships": formatted_rels,
                "doc_chunks": doc_chunks,
            }

    async def get_entity_details(self, entity_id):
        async with self.session_factory() as session:
            entity = await session.get(Entity, entity_id)
            if not entity:
                return {"entity": None, "mentions": [], "relationships": []}
            mentions_result = await session.execute(select(EntityMention).where(EntityMention.entity_id == entity_id))
            mentions = [{"doc_id": m.doc_id, "chunk_index": m.chunk_index, "context_snippet": m.context_snippet} for m in mentions_result.scalars().all()]
            rels_as_source = await session.execute(select(Relationship).where(Relationship.source_entity_id == entity_id))
            rels_as_target = await session.execute(select(Relationship).where(Relationship.target_entity_id == entity_id))
            relationships = []
            for r in rels_as_source.scalars().all():
                target = await session.get(Entity, r.target_entity_id)
                relationships.append({"related_entity": target.name if target else "unknown", "entity_type": target.entity_type if target else "", "relationship_type": r.relationship_type, "direction": "outgoing", "doc_id": r.doc_id, "context": r.context_snippet})
            for r in rels_as_target.scalars().all():
                source = await session.get(Entity, r.source_entity_id)
                relationships.append({"related_entity": source.name if source else "unknown", "entity_type": source.entity_type if source else "", "relationship_type": r.relationship_type, "direction": "incoming", "doc_id": r.doc_id, "context": r.context_snippet})
            return {"entity": {"id": entity.id, "name": entity.name, "type": entity.entity_type}, "mentions": mentions, "relationships": relationships}

    async def list_entities(self, entity_type=None, limit=100):
        async with self.session_factory() as session:
            stmt = select(Entity)
            if entity_type:
                stmt = stmt.where(Entity.entity_type == entity_type)
            stmt = stmt.limit(limit)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def delete_entities_for_doc(self, doc_id):
        async with self.session_factory() as session:
            await session.execute(delete(EntityMention).where(EntityMention.doc_id == doc_id))
            await session.execute(delete(Relationship).where(Relationship.doc_id == doc_id))
            await session.commit()
        # Clean up orphaned entities (no remaining mentions)
        await self._cleanup_orphaned_entities()

    async def add_merge_proposal(self, entity_a_id, entity_a_name, entity_b_id, entity_b_name, confidence, reason, status="pending"):
        async with self.session_factory() as session:
            proposal = EntityMergeProposal(
                entity_a_id=entity_a_id, entity_a_name=entity_a_name,
                entity_b_id=entity_b_id, entity_b_name=entity_b_name,
                confidence=confidence, reason=reason, status=status,
            )
            session.add(proposal)
            await session.commit()

    async def list_merge_proposals(self, status="pending"):
        async with self.session_factory() as session:
            result = await session.execute(select(EntityMergeProposal).where(EntityMergeProposal.status == status))
            return list(result.scalars().all())

    async def merge_entities(self, keep_id, remove_id):
        """Merge remove_id into keep_id: move all mentions and relationships, then delete."""
        async with self.session_factory() as session:
            # Update mentions
            await session.execute(update(EntityMention).where(EntityMention.entity_id == remove_id).values(entity_id=keep_id))
            # Update relationships
            await session.execute(update(Relationship).where(Relationship.source_entity_id == remove_id).values(source_entity_id=keep_id))
            await session.execute(update(Relationship).where(Relationship.target_entity_id == remove_id).values(target_entity_id=keep_id))
            # Delete the merged entity
            await session.execute(delete(Entity).where(Entity.id == remove_id))
            await session.commit()

    async def approve_merge(self, proposal_id):
        async with self.session_factory() as session:
            proposal = await session.get(EntityMergeProposal, proposal_id)
            if proposal:
                proposal.status = "approved"
                await session.commit()
        await self.merge_entities(proposal.entity_a_id, proposal.entity_b_id)

    async def reject_merge(self, proposal_id):
        async with self.session_factory() as session:
            proposal = await session.get(EntityMergeProposal, proposal_id)
            if proposal:
                proposal.status = "rejected"
                await session.commit()

    async def _cleanup_orphaned_entities(self):
        from sqlalchemy import func
        async with self.session_factory() as session:
            # Find entities with zero mentions
            subq = select(EntityMention.entity_id).distinct()
            result = await session.execute(
                select(Entity).where(Entity.id.notin_(subq))
            )
            orphans = list(result.scalars().all())
            if orphans:
                orphan_ids = [e.id for e in orphans]
                await session.execute(delete(Entity).where(Entity.id.in_(orphan_ids)))
                await session.commit()

    async def save_schema(self, schema) -> None:
        """Persist a TableSchema, replacing any existing one with the same database.table."""
        cols = [{"name": c.name, "dtype": c.dtype, "description": c.description} for c in schema.columns]
        async with self.session_factory() as session:
            await session.execute(delete(RegisteredSchema).where(
                RegisteredSchema.database == schema.database,
                RegisteredSchema.table_name == schema.table,
            ))
            session.add(RegisteredSchema(
                database=schema.database, table_name=schema.table,
                columns=cols, description=schema.description, acl_groups=schema.acl_groups,
            ))
            await session.commit()

    async def load_all_schemas(self) -> list:
        """Load every persisted schema as a list of TableSchema."""
        async with self.session_factory() as session:
            result = await session.execute(select(RegisteredSchema))
            records = result.scalars().all()
        schemas = []
        for r in records:
            columns = [ColumnSchema(name=c["name"], dtype=c["dtype"], description=c.get("description", ""))
                       for c in (r.columns or [])]
            schemas.append(TableSchema(database=r.database, table=r.table_name,
                                       columns=columns, description=r.description,
                                       acl_groups=r.acl_groups or []))
        return schemas

    async def delete_schema(self, database: str, table: str) -> None:
        """Remove a persisted schema by database.table."""
        async with self.session_factory() as session:
            await session.execute(delete(RegisteredSchema).where(
                RegisteredSchema.database == database,
                RegisteredSchema.table_name == table,
            ))
            await session.commit()

    def _hint_from_record(self, r) -> SchemaHint:
        return SchemaHint(
            id=r.id, scope_type=r.scope_type, scope_value=r.scope_value,
            hint_type=r.hint_type, target_column=(r.target_column or None),
            payload=r.payload or {}, provenance=r.provenance,
            confidence=r.confidence, created_by=r.created_by, created_at=r.created_at,
        )

    async def save_hint(self, hint: SchemaHint) -> int:
        """Persist a SchemaHint; returns its row id."""
        async with self.session_factory() as session:
            rec = SchemaHintRecord(
                scope_type=hint.scope_type, scope_value=hint.scope_value,
                hint_type=hint.hint_type, target_column=hint.target_column or "",
                payload=hint.payload or {}, provenance=hint.provenance,
                confidence=hint.confidence, created_by=hint.created_by,
            )
            session.add(rec)
            await session.commit()
            await session.refresh(rec)
            return rec.id

    async def load_all_hints(self) -> list[SchemaHint]:
        async with self.session_factory() as session:
            result = await session.execute(select(SchemaHintRecord))
            return [self._hint_from_record(r) for r in result.scalars().all()]

    async def list_hints_for_scope(self, scope_type: str, scope_value: str) -> list[SchemaHint]:
        async with self.session_factory() as session:
            result = await session.execute(
                select(SchemaHintRecord).where(
                    SchemaHintRecord.scope_type == scope_type,
                    SchemaHintRecord.scope_value == scope_value,
                )
            )
            return [self._hint_from_record(r) for r in result.scalars().all()]

    async def delete_hint(self, hint_id: int) -> None:
        async with self.session_factory() as session:
            await session.execute(delete(SchemaHintRecord).where(SchemaHintRecord.id == hint_id))
            await session.commit()
