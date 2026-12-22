"""
FAISS Vector Database for Semantic Memory Retrieval
基于FAISS的语义记忆检索向量数据库

Provides high-performance vector similarity search using Facebook's FAISS
library with persistent storage and thread-safe operations.
"""

import os
import json
import shutil
import threading
from typing import Dict, List, Tuple
from pathlib import Path
import logging

import numpy as np
import faiss

from ...core.constants import DEFAULT_EMBEDDING_DIMENSION
from ...utils.config import get_absolute_path

logger = logging.getLogger(__name__)


class FAISSVectorDatabase:
    """
    FAISS-based Vector Database for Semantic Search
    基于FAISS的语义搜索向量数据库

    Manages vector embeddings using FAISS (Facebook AI Similarity Search)
    with persistent storage and memory ID mapping.

    Attributes:
        dimension: Vector embedding dimension
        index_path: Path to persistent index file
        index: FAISS index for similarity search
        id_mapping: Maps FAISS index -> memory ID
        reverse_mapping: Maps memory ID -> FAISS index
        lock: Thread lock for concurrent access safety

    Example:
        >>> db = FAISSVectorDatabase(dimension=1536)
        >>> faiss_id = db.add_vector("mem_001", embedding)
        >>> results = db.search(query_vector, k=10, threshold=0.3)
    """

    def __init__(
        self,
        dimension: int = None,
        index_path: str = None,
        *,
        legacy_paths=None,
    ) -> None:
        """
        Initialize FAISS Vector Database
        初始化FAISS向量数据库

        Phase 1.2.B — construction is I/O-free with respect to the
        FAISS index. ``__init__`` stores config (dimension, paths)
        and creates only the cheap Python primitives (mapping
        dicts + lock). The FAISS index itself is created or
        ``faiss.read_index``-ed lazily by ``_ensure_loaded()`` on
        the first vector op (``add_vector``, ``search``, the
        ``index`` property, etc.).

        ``legacy_paths`` is a Phase 6.5d hook — it is stored but
        not consumed by 1.2.B. The legacy bootstrap (one-time
        copy from a pre-Phase-6 index file into the new scoped
        path) is a separate sub-phase that builds on top of this
        lazy init.

        Args:
            dimension: Vector dimension (default: 1536 for OpenAI)
            index_path: Path to index file (default: from env/config)
            legacy_paths: optional list of legacy index file paths
                (consumed in Phase 6.5d)
        """
        self.dimension = dimension or DEFAULT_EMBEDDING_DIMENSION
        # 使用 BMAMPaths 支持并行测试
        from src.utils.paths import BMAMPaths
        default_index_path = str(BMAMPaths.MEMORY_VECTORS_INDEX)
        self.index_path = str(get_absolute_path(
            index_path or os.getenv(
                "VECTOR_INDEX_PATH",
                default_index_path
            )
        ))
        self._legacy_paths = [Path(p) for p in (legacy_paths or [])]

        # Ensure data directory exists — cheap, idempotent.
        Path(self.index_path).parent.mkdir(parents=True, exist_ok=True)

        # Phase 1.2.B: lazy FAISS index. Mapping dicts stay eager
        # because they are Python primitives with no I/O cost,
        # and external callers may grab them before any vector op.
        self._index = None
        self._loaded = False
        self.id_mapping: Dict[int, str] = {}
        self.reverse_mapping: Dict[str, int] = {}
        self.user_id_mapping: Dict[str, str] = {}  # memory_id -> user_id
        # Separate _load_lock guards _ensure_loaded so the public
        # `lock` (held during add_vector / search / save_index)
        # can re-enter the property without deadlocking.
        self._load_lock = threading.Lock()
        self.lock = threading.Lock()

        logger.debug(
            f"FAISSVectorDatabase constructed (lazy, dim={self.dimension}): "
            f"{self.index_path}"
        )

    # ----- Phase 1.2.B: lazy load ---------------------------------------

    def _ensure_loaded(self) -> None:
        """Create/read the FAISS index on first use.

        Idempotent. Thread-safe via ``self._load_lock`` (a
        separate lock from the public ``self.lock`` so callers
        like ``add_vector`` that hold ``self.lock`` can transit
        through the ``index`` property without deadlocking).

        Phase 6.5d: bootstrap from legacy paths BEFORE
        ``_load_or_create_index`` runs, so the engine opens
        against the migrated file rather than an empty fresh
        index.

        If the index file exists at ``self.index_path``, it is
        read (with dimension validation). Otherwise an empty
        ``IndexFlatIP(dimension)`` is created.
        """
        if self._loaded:
            return
        with self._load_lock:
            if self._loaded:
                return
            self._bootstrap_legacy_index_if_needed()
            self._load_or_create_index()
            self._loaded = True

    def _bootstrap_legacy_index_if_needed(self) -> None:
        """Phase 6.5d: one-time copy of a legacy FAISS index +
        sidecar to the new path if (a) the new path does not
        yet exist and (b) at least one ``self._legacy_paths``
        entry exists. Best-effort: any failure logs a warning
        but does not block engine open.

        The mappings sidecar follows the
        ``<base>.replace('.index', '_mappings.json')`` convention
        on both legacy and new paths, so a legacy
        ``memory_vectors_mappings.json`` copies to a new
        ``faiss_mappings.json`` automatically.
        """
        if not self._legacy_paths or not self.index_path.endswith('.index'):
            return
        new_path = Path(self.index_path)
        if new_path.exists():
            return  # already migrated or fresh new index present
        new_sidecar = Path(self.index_path.replace('.index', '_mappings.json'))
        for legacy_path in self._legacy_paths:
            legacy_path = Path(legacy_path)
            if not legacy_path.exists():
                continue
            try:
                new_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(legacy_path, new_path)
                # Copy sidecar mappings if present.
                legacy_sidecar = Path(
                    str(legacy_path).replace('.index', '_mappings.json')
                )
                if legacy_sidecar.exists():
                    shutil.copy2(legacy_sidecar, new_sidecar)
                logger.info(
                    f"FAISSVectorDatabase bootstrapped legacy index "
                    f"{legacy_path} → {new_path}"
                )
                return
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"FAISSVectorDatabase legacy bootstrap from "
                    f"{legacy_path} failed: {e}"
                )

    def _load_or_create_index(self) -> None:
        """Phase 1.2.B helper: populate ``self._index`` and
        mappings from disk if available, otherwise create an
        empty index. Always leaves the manager in a usable state
        even on read failures.
        """
        try:
            if not os.path.exists(self.index_path):
                self._index = faiss.IndexFlatIP(self.dimension)
                logger.debug(
                    f"FAISSVectorDatabase initialised empty index "
                    f"(no file at {self.index_path})"
                )
                return
            loaded_index = faiss.read_index(self.index_path)
            if loaded_index.d != self.dimension:
                logger.warning(
                    f"FAISS dimension mismatch: expected {self.dimension}, "
                    f"got {loaded_index.d}. Rebuilding empty."
                )
                self._index = faiss.IndexFlatIP(self.dimension)
                return
            self._index = loaded_index
            mapping_path = self.index_path.replace('.index', '_mappings.json')
            if os.path.exists(mapping_path):
                with open(mapping_path, 'r') as f:
                    mappings = json.load(f)
                    self.id_mapping = {
                        int(k): v for k, v in mappings['id_mapping'].items()
                    }
                    self.reverse_mapping = mappings['reverse_mapping']
                    self.user_id_mapping = mappings.get('user_id_mapping', {})
            logger.info(
                f"Loaded FAISS index with {self._index.ntotal} vectors "
                f"from {self.index_path}"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to load FAISS index: {e}")
            logger.info("Starting with empty FAISS index")
            self._index = faiss.IndexFlatIP(self.dimension)

    @property
    def index(self):
        """Phase 1.2.B: lazy FAISS index. First access creates
        (or reads) the index; subsequent accesses return the
        cached instance."""
        self._ensure_loaded()
        return self._index

    @index.setter
    def index(self, value):
        """Allow reset_index and similar to swap _index in place
        without going through the lazy loader."""
        self._index = value
        self._loaded = True

    def close(self) -> None:
        """Phase 1.2.B: release the loaded index and clear mappings.

        Idempotent — calling close() before any vector op was
        ever issued is safe; double-close is safe.

        After close(), the next vector op transparently re-loads
        the index via ``_ensure_loaded()``. Mappings are also
        cleared so a subsequent rebind() to a different path
        does not surface the previous index's memory IDs.
        """
        with self.lock:
            if not self._loaded and self._index is None:
                # Nothing to release; still clear mappings to be
                # consistent (defensive).
                self.id_mapping.clear()
                self.reverse_mapping.clear()
                self.user_id_mapping.clear()
                return
            self._index = None
            self._loaded = False
            self.id_mapping.clear()
            self.reverse_mapping.clear()
            self.user_id_mapping.clear()

    def dispose(self) -> None:
        """Alias for ``close()`` (mirrors DatabaseManager.dispose
        from Phase 1.2.A)."""
        self.close()

    def rebind(self, index_path: str, *, legacy_paths=None) -> None:
        """Phase 1.2.B: retarget the vector DB at a new index path.

        Disposes the current index, updates ``index_path`` and
        ``_legacy_paths``, ensures the new parent directory
        exists, and resets to the lazy state. Next vector op
        opens a fresh index against the new path.

        ``legacy_paths`` is plumbed for Phase 6.5d (one-time
        bootstrap copy from a pre-Phase-6 index file). 1.2.B
        only stores the value; 6.5d will consume it.
        """
        self.close()
        self.index_path = str(get_absolute_path(index_path))
        self._legacy_paths = [Path(p) for p in (legacy_paths or [])]
        Path(self.index_path).parent.mkdir(parents=True, exist_ok=True)
        logger.debug(
            f"FAISSVectorDatabase rebound (lazy, dim={self.dimension}): "
            f"{self.index_path}"
        )

    def add_vector(
        self, memory_id: str, vector: np.ndarray, user_id: str = 'default'
    ) -> int:
        """
        Add Vector to FAISS Index with Memory ID Mapping
        添加向量到FAISS索引（带记忆ID映射）

        Args:
            memory_id: Unique memory identifier
            vector: Embedding vector (will be normalized)
            user_id: Owner user ID for isolation filtering

        Returns:
            FAISS index ID for the added vector
        """
        with self.lock:
            if memory_id in self.reverse_mapping:
                # Update user_id even for existing vectors
                self.user_id_mapping[memory_id] = user_id
                return self.reverse_mapping[memory_id]

            # Normalize vector for cosine similarity
            vector = vector / np.linalg.norm(vector)
            vector = vector.reshape(1, -1).astype(np.float32)

            # Add to FAISS index
            faiss_id = self.index.ntotal
            self.index.add(vector)

            # Update mappings
            self.id_mapping[faiss_id] = memory_id
            self.reverse_mapping[memory_id] = faiss_id
            self.user_id_mapping[memory_id] = user_id

            logger.debug(
                f"Added vector for memory {memory_id} "
                f"at FAISS index {faiss_id}"
            )
            return faiss_id

    def search(
        self,
        query_vector: np.ndarray,
        k: int = 10,
        threshold: float = 0.3,
        user_id: str = None
    ) -> List[Tuple[str, float]]:
        """
        Search for Similar Vectors using FAISS
        使用FAISS搜索相似向量

        Args:
            query_vector: Query embedding vector
            k: Number of results to return
            threshold: Minimum similarity threshold
            user_id: Filter results to this user (and 'default')

        Returns:
            List of (memory_id, similarity_score) tuples
        """
        with self.lock:
            if self.index.ntotal == 0:
                return []

            # Normalize query vector
            query_vector = query_vector / np.linalg.norm(query_vector)
            query_vector = query_vector.reshape(1, -1).astype(np.float32)

            # Over-fetch when filtering by user_id to compensate for filtering
            fetch_k = min(k * 3, self.index.ntotal) if user_id else min(k, self.index.ntotal)

            # Search with FAISS
            similarities, indices = self.index.search(
                query_vector,
                fetch_k
            )

            results = []
            for sim, idx in zip(similarities[0], indices[0]):
                if sim >= threshold and idx in self.id_mapping:
                    memory_id = self.id_mapping[idx]
                    # Filter by user_id if specified
                    if user_id:
                        mem_uid = self.user_id_mapping.get(memory_id, 'default')
                        if mem_uid != user_id and mem_uid != 'default':
                            continue
                    results.append((memory_id, float(sim)))
                    if len(results) >= k:
                        break

            logger.debug(
                f"Vector search found {len(results)} results "
                f"above threshold {threshold}"
            )
            return results

    def remove_vector(self, memory_id: str) -> None:
        """
        Remove Vector from Index (Logical Deletion)
        从索引中删除向量（逻辑删除）

        Args:
            memory_id: Memory ID to remove
        """
        with self.lock:
            if memory_id in self.reverse_mapping:
                faiss_id = self.reverse_mapping[memory_id]
                del self.id_mapping[faiss_id]
                del self.reverse_mapping[memory_id]
                logger.debug(f"Removed vector for memory {memory_id}")

    def reset(self) -> None:
        """
        Rebuild FAISS Structures from Scratch
        从头重建FAISS结构
        """
        with self.lock:
            self.index = faiss.IndexFlatIP(self.dimension)
            self.id_mapping.clear()
            self.reverse_mapping.clear()
            self.user_id_mapping.clear()
            logger.info("FAISS index reset; mappings cleared")

    def save_index(self) -> None:
        """
        Persist FAISS Index and Mappings to Disk
        将FAISS索引和映射持久化到磁盘
        """
        with self.lock:
            try:
                faiss.write_index(self.index, self.index_path)

                # Save mappings separately
                mapping_path = self.index_path.replace('.index', '_mappings.json')
                with open(mapping_path, 'w') as f:
                    json.dump({
                        'id_mapping': self.id_mapping,
                        'reverse_mapping': self.reverse_mapping,
                        'user_id_mapping': self.user_id_mapping
                    }, f, indent=2)

                logger.info(
                    f"Saved FAISS index with {self.index.ntotal} vectors "
                    f"to {self.index_path}"
                )
            except Exception as e:
                logger.error(f"Failed to save FAISS index: {e}")

    def load_index(self) -> None:
        """Load FAISS Index and Mappings from Disk 从磁盘加载FAISS索引和映射"""
        try:
            if not os.path.exists(self.index_path):
                logger.debug("No existing FAISS index found, starting empty")
                return

            loaded_index = faiss.read_index(self.index_path)

            # Validate dimension compatibility
            if loaded_index.d != self.dimension:
                logger.warning(
                    f"FAISS dimension mismatch: expected {self.dimension}, "
                    f"got {loaded_index.d}. Rebuilding with correct dimension."
                )
                self.index = faiss.IndexFlatIP(self.dimension)
                return

            self.index = loaded_index

            # Load mappings
            mapping_path = self.index_path.replace('.index', '_mappings.json')
            if os.path.exists(mapping_path):
                with open(mapping_path, 'r') as f:
                    mappings = json.load(f)
                    # Convert string keys back to integers
                    self.id_mapping = {
                        int(k): v for k, v in mappings['id_mapping'].items()
                    }
                    self.reverse_mapping = mappings['reverse_mapping']
                    self.user_id_mapping = mappings.get('user_id_mapping', {})

            logger.info(
                f"Loaded FAISS index with {self.index.ntotal} vectors "
                f"from {self.index_path}"
            )
        except Exception as e:
            logger.error(f"Failed to load FAISS index: {e}")
            logger.info("Starting with empty FAISS index")
            self.index = faiss.IndexFlatIP(self.dimension)
