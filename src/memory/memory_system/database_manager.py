"""
Database Manager for Memory Persistence
记忆持久化数据库管理器

Provides comprehensive database operations for storing, retrieving,
and querying memory records using SQLAlchemy ORM.
"""

import os
import shutil
import threading
from typing import List, Optional, Any, Dict
from pathlib import Path
from datetime import datetime
import logging

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session

from .database_models import Base, MemoryRecord
from .database_queries import DatabaseQueryMixin
from ..memory_item import MemoryItem
from ...utils.paths import BMAMPaths

logger = logging.getLogger(__name__)


class DatabaseManager(DatabaseQueryMixin):
    """
    Enhanced Database Manager for Memory Persistence
    增强的记忆持久化数据库管理器

    Handles all database operations including CRUD, search, and statistics
    with thread-safe access and automatic session management.

    Attributes:
        db_url: Database connection URL
        engine: SQLAlchemy engine
        SessionLocal: Session factory
        lock: Thread lock for concurrent access safety

    Example:
        >>> db = DatabaseManager()
        >>> db.save_memory(memory_item)
        >>> memories = db.search_memories(memory_type='episodic')
    """

    def __init__(self, db_url: str = None, *, legacy_paths=None) -> None:
        """
        Initialize Database Manager
        初始化数据库管理器

        Phase 1.2.A — construction is I/O-free with respect to the
        SQLAlchemy engine. ``__init__`` stores the URL and ensures
        the parent directory exists; the engine, schema, migration,
        and session factory are deferred until the first DB op.
        Public attributes (``engine``, ``SessionLocal``) are exposed
        as properties so legacy callers continue to work unchanged.

        Phase 6.5c — ``legacy_paths`` is an optional list of legacy
        SQLite file paths consulted ONCE on first ``_ensure_engine``
        when the new ``db_url`` target does not yet exist. If a
        legacy file is found, it is copied (along with any
        ``-wal`` / ``-shm`` sidecars) to the new path before the
        engine opens. After the bootstrap, all reads + writes go
        through the new path only — there is no permanent
        dual-read mode (SQLite would not tolerate it cleanly).

        Args:
            db_url: Database URL (default: from env or SQLite)
            legacy_paths: list of legacy SQLite file paths to
                bootstrap from. The default-scope ScopePathResolver
                feeds this with the historical
                ``data/memory/brain_memory.db`` location.
                Non-default scopes pass an empty list.
        """
        self.db_url = db_url or os.getenv(
            "DATABASE_URL",
            f"sqlite:///{BMAMPaths.BRAIN_MEMORY_DB}"
        )
        self._legacy_paths = [Path(p) for p in (legacy_paths or [])]

        # Create data directory for SQLite — cheap, idempotent, and
        # doesn't actually open the DB file.
        if "sqlite://" in self.db_url:
            db_path = self.db_url.replace("sqlite:///", "")
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # Phase 1.2.A: lazy engine. The Lock stays eager because it
        # is a Python primitive with no DB cost.
        self._engine = None
        self._SessionLocal = None
        self._engine_lock = threading.Lock()  # guards _ensure_engine
        self.lock = threading.Lock()

        logger.debug(f"DatabaseManager constructed (lazy): {self.db_url}")

    # ----- Phase 1.2.A: lazy engine -------------------------------------

    def _bootstrap_legacy_db_if_needed(self) -> None:
        """Phase 6.5c: one-time copy of a legacy SQLite file to the
        new path if (a) the new path does not yet exist and (b) at
        least one ``self._legacy_paths`` entry exists. Best-effort:
        any failure logs a warning but does not block engine open.

        Copies the main DB file plus any ``-wal`` / ``-shm``
        sidecars so committed-but-unwritten WAL pages are
        preserved.
        """
        if not self._legacy_paths or "sqlite://" not in self.db_url:
            return
        new_path = Path(self.db_url.replace("sqlite:///", ""))
        if new_path.exists():
            return  # already migrated or fresh new DB present
        for legacy_path in self._legacy_paths:
            if not legacy_path.exists():
                continue
            try:
                new_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(legacy_path, new_path)
                # Copy WAL / SHM sidecars if present.
                for suffix in ('-wal', '-shm'):
                    side = legacy_path.parent / (legacy_path.name + suffix)
                    if side.exists():
                        shutil.copy2(side, new_path.parent / (new_path.name + suffix))
                logger.info(
                    f"DatabaseManager bootstrapped legacy DB "
                    f"{legacy_path} → {new_path}"
                )
                return
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"DatabaseManager legacy bootstrap from {legacy_path} "
                    f"failed: {e}"
                )

    def _ensure_engine(self) -> None:
        """Create the engine, schema, and session factory on first use.

        Idempotent. Thread-safe via ``self._engine_lock``: even if
        two threads race here, only one create_engine call wins
        and both observers see a fully-initialised manager.

        Phase 6.5c: bootstrap legacy DB BEFORE engine creation so
        the engine opens against the migrated file.
        """
        if self._engine is not None:
            return
        with self._engine_lock:
            if self._engine is not None:
                return
            self._bootstrap_legacy_db_if_needed()
            engine = create_engine(self.db_url, echo=False)
            Base.metadata.create_all(engine)
            session_local = sessionmaker(bind=engine)
            # Run the user_id column migration before publishing the
            # engine reference, so concurrent first-callers never see
            # a half-migrated schema.
            self._engine = engine
            self._SessionLocal = session_local
            try:
                self._migrate_add_user_id_column()
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"DatabaseManager migration skipped on first ensure: {e}"
                )
            logger.debug(f"DatabaseManager engine opened: {self.db_url}")

    def rebind(self, db_url: str, *, legacy_paths=None) -> None:
        """Phase 6.5c: retarget the manager at a new SQLite path.

        Disposes the current engine, updates ``db_url`` and
        ``legacy_paths``, ensures the new parent directory exists,
        and resets to the lazy state — the next DB op will open a
        fresh engine against the new path.

        This is what the coordinator calls on ``attach_state(scope)``
        when the scope changes: each scope gets its own DB file and
        the previous scope's engine is cleanly disposed before the
        new one opens.
        """
        self.close()
        self.db_url = db_url
        self._legacy_paths = [Path(p) for p in (legacy_paths or [])]
        if "sqlite://" in self.db_url:
            db_path = self.db_url.replace("sqlite:///", "")
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        logger.debug(f"DatabaseManager rebound (lazy): {self.db_url}")

    @property
    def engine(self):
        """Phase 1.2.A: lazy SQLAlchemy engine. First access creates
        the engine + runs schema/migration; subsequent accesses
        return the cached instance."""
        self._ensure_engine()
        return self._engine

    @property
    def SessionLocal(self):
        """Phase 1.2.A: lazy session factory. First access creates
        the engine; subsequent accesses return the cached factory."""
        self._ensure_engine()
        return self._SessionLocal

    def close(self) -> None:
        """Phase 1.2.A: dispose the engine and drop the session
        factory. Idempotent — calling close() before any DB op was
        ever issued is safe; double-close is safe.

        After close(), the next DB op transparently re-opens the
        engine via ``_ensure_engine()``.
        """
        with self._engine_lock:
            if self._engine is None:
                return
            try:
                self._engine.dispose()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"DatabaseManager.close() dispose failed: {e}")
            finally:
                self._engine = None
                self._SessionLocal = None

    # alias for SQLAlchemy convention
    def dispose(self) -> None:
        """Alias for ``close()`` — matches SQLAlchemy's Engine.dispose
        naming so call sites that already think in those terms can
        use either."""
        self.close()

    def _migrate_add_user_id_column(self) -> None:
        """Add user_id column if missing (backward-compatible migration)."""
        from sqlalchemy import inspect, text
        inspector = inspect(self._engine)
        columns = [c['name'] for c in inspector.get_columns('memories')]
        if 'user_id' not in columns:
            with self._engine.connect() as conn:
                conn.execute(text(
                    "ALTER TABLE memories ADD COLUMN user_id VARCHAR "
                    "NOT NULL DEFAULT 'default'"
                ))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_memories_user_id "
                    "ON memories(user_id)"
                ))
                # Backfill from memory_metadata JSON where possible
                conn.execute(text(
                    "UPDATE memories SET user_id = "
                    "json_extract(memory_metadata, '$.user_id') "
                    "WHERE json_extract(memory_metadata, '$.user_id') IS NOT NULL"
                ))
                conn.commit()
            logger.info("Migration: added user_id column to memories table")

    def get_session(self) -> Session:
        """
        Get New Database Session
        获取新的数据库会话

        Returns:
            SQLAlchemy session object
        """
        self._ensure_engine()
        return self._SessionLocal()

    def save_memory(self, memory: MemoryItem) -> bool:
        """
        Save Memory to Database
        保存记忆到数据库

        Args:
            memory: MemoryItem instance to save

        Returns:
            True if successful, False otherwise
        """
        try:
            with self.lock:
                session = self.get_session()
                try:
                    # Extract user_id from metadata for first-class column
                    meta = memory.metadata or {}
                    user_id = meta.get('user_id', 'default')

                    record = MemoryRecord(
                        id=memory.id,
                        content=memory.content,
                        memory_type=memory.memory_type,
                        importance=memory.importance,
                        emotion_tags=memory.emotion_tags,
                        emotion_intensity=memory.emotion_intensity,
                        brain_region=memory.brain_region,
                        consolidation_level=memory.consolidation_level,
                        access_frequency=memory.access_frequency,
                        decay_rate=memory.decay_rate,
                        stress_marker=memory.stress_marker,
                        timestamp=memory.timestamp,
                        last_accessed=memory.last_accessed,
                        last_consolidated=memory.last_consolidated,
                        associations=memory.associations,
                        source_reliability=memory.source_reliability,
                        context_tags=memory.context_tags,
                        memory_metadata=memory.metadata,
                        embedding_id=memory.embedding_id,
                        user_id=user_id
                    )
                    session.merge(record)
                    session.commit()
                    logger.debug(f"Saved memory {memory.id} to database")
                    return True
                finally:
                    session.close()
        except Exception as e:
            logger.error(f"Failed to save memory {memory.id}: {e}")
            return False

    def load_memory(self, memory_id: str) -> Optional[MemoryItem]:
        """
        Load Memory by ID
        通过ID加载记忆

        Updates access frequency and last accessed timestamp.

        Args:
            memory_id: Unique memory identifier

        Returns:
            MemoryItem if found, None otherwise
        """
        try:
            session = self.get_session()
            try:
                record = session.query(MemoryRecord).filter_by(
                    id=memory_id,
                    is_active=True
                ).first()

                if not record:
                    return None

                memory = self._record_to_memory(record)

                # Update access tracking
                record.access_frequency += 1
                record.last_accessed = datetime.now()
                session.commit()

                return memory
            finally:
                session.close()
        except Exception as e:
            logger.error(f"Failed to load memory {memory_id}: {e}")
            return None

    def _record_to_memory(self, record: MemoryRecord) -> MemoryItem:
        """
        Convert Database Record to MemoryItem
        将数据库记录转换为MemoryItem

        Args:
            record: SQLAlchemy MemoryRecord instance

        Returns:
            MemoryItem instance
        """
        return MemoryItem(
            id=record.id,
            content=record.content,
            memory_type=record.memory_type,
            importance=record.importance,
            emotion_tags=record.emotion_tags or [],
            emotion_intensity=record.emotion_intensity,
            brain_region=record.brain_region,
            consolidation_level=record.consolidation_level,
            access_frequency=record.access_frequency,
            decay_rate=record.decay_rate,
            stress_marker=record.stress_marker,
            timestamp=record.timestamp,
            last_accessed=record.last_accessed,
            last_consolidated=record.last_consolidated,
            associations=record.associations or [],
            source_reliability=record.source_reliability,
            context_tags=record.context_tags or [],
            metadata=record.memory_metadata or {},
            embedding_id=record.embedding_id
        )

    def get_all_memories(self, limit: int = None) -> List[Dict[str, Any]]:
        """
        Get All Active Memories (for testing and validation)
        获取所有活跃记忆（用于测试和验证）

        Returns all active memories from the database as dictionaries.
        Useful for verifying consolidation and storage mechanisms.

        Args:
            limit: Optional maximum number of memories to return

        Returns:
            List of memory dicts with fields:
            - id: str
            - content: str
            - memory_type: str
            - importance: float
            - timestamp: str (ISO format)
            - consolidation_level: int
            - brain_region: str
            - metadata: dict
            - source: str = 'memory_system'
        """
        memories = []
        try:
            session = self.get_session()
            try:
                query = session.query(MemoryRecord).filter_by(is_active=True)

                if limit:
                    query = query.limit(limit)

                records = query.all()

                for record in records:
                    # Convert to dict format (similar to TemporalLobe format)
                    memory_dict = {
                        'id': record.id,
                        'content': record.content,
                        'memory_type': record.memory_type,
                        'importance': record.importance,
                        'timestamp': record.timestamp.isoformat() if record.timestamp else None,
                        'consolidation_level': record.consolidation_level,
                        'brain_region': record.brain_region,
                        'metadata': record.memory_metadata or {},
                        'source': 'memory_system',  # Add source label
                        'access_frequency': record.access_frequency,
                        'emotion_tags': record.emotion_tags or [],
                        'context_tags': record.context_tags or []
                    }
                    memories.append(memory_dict)

                logger.debug(f"Retrieved {len(memories)} memories from database")

            finally:
                session.close()
        except Exception as e:
            logger.error(f"Failed to get all memories: {e}")

        return memories
