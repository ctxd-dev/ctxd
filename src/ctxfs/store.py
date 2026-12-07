from __future__ import annotations

import base64
import fnmatch
import functools
import hashlib
import json
import logging
import math
import os
import re
import selectors
import shutil
import sqlite3
import subprocess
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from ctxfs.models import (
    Bounded,
    CtxfsOperation,
    DecisionOperation,
    DecisionState,
    DeleteOperation,
    DirectoryEntry,
    Entry,
    FolderState,
    GrepMatch,
    GrepPage,
    Machine,
    MachineState,
    MoveOperation,
    OperationKind,
    Provenance,
    PutOperation,
    ReadLinesResult,
    ReadResult,
    SearchHit,
    SearchIndexStatus,
    SearchPage,
    Submission,
    SubmissionState,
    TrackedFolder,
    WriterStatusSummary,
)

logger = logging.getLogger(__name__)

FilesystemCallback = Callable[[], None]
SourceIdentity = tuple[str, str]
_ASCII_LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
GREP_TIMEOUT_SECONDS = 2.0
GREP_MIN_TIMEOUT_SECONDS = 0.1
GREP_MAX_TIMEOUT_SECONDS = 60.0
GREP_MAX_CURSOR_BYTES = 4096
GREP_JSON_CHUNK_BYTES = 64 * 1024
RIPGREP_MIN_VERSION = (13, 0, 0)
GREP_MAX_JSON_RECORD_BYTES = 1_000_000
_GREP_CONTENT_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_GREP_PATH_IDENTITY_RE = re.compile(r"stat:\d+:\d+:\d+:-?\d+:-?\d+\Z")
_SEARCH_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_SEARCH_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_SEARCH_IDENTIFIER_BOUNDARY_RE = re.compile(r"([a-z\d])([A-Z])")
_SEARCH_LETTER_DIGIT_BOUNDARY_RE = re.compile(r"([^\W\d_])(\d)", re.UNICODE)
_SEARCH_DIGIT_LETTER_BOUNDARY_RE = re.compile(r"(\d)([^\W\d_])", re.UNICODE)
_SEARCH_STOP_WORDS = frozenset(
    """
    a about an and are as at be been by can did do does for from had has have how
    i if in into is it its may of on or our should that the their them there these
    they this those to was were what when where which who why will with would you
    your
    """.split()
)
SEARCH_QUERY_MAX_CHARS = 4096
SEARCH_TERM_LIMIT = 16
SEARCH_RERANK_CANDIDATE_LIMIT = 250
SEARCH_INDEX_SCHEMA_VERSION = 1
SEARCH_INDEX_MIN_FREE_BYTES = 256 * 1024 * 1024
SEARCH_INDEX_FREE_SPACE_MULTIPLIER = 2
SEARCH_INDEX_PROGRESS_INTERVAL = 10_000
SEARCH_EXCERPT_MAX_BYTES = 8192
SEARCH_EXCERPT_MAX_HITS = 50
SEARCH_DEFAULT_LIMIT = 20
SEARCH_DEFAULT_EXCERPT_BYTES = 1200
SEARCH_DEFAULT_EXCERPT_LIMIT = 8


@dataclass
class _GrepScanResult:
    matches: list[GrepMatch]
    stopped_by: str | None = None
    anchor_found: bool = True
    next_cursor: _GrepCursor | None = None
    catalog_mismatch: bool = False
    scan_seconds: float = 0.0
    enrichment_seconds: float = 0.0
    matched_file_count: int = 0


@dataclass(frozen=True)
class _GrepFileSnapshot:
    logical_path: str
    tree_path: Path
    data: bytes
    content_hash: str
    path_identity: str
    catalog_mismatch: bool
    verified: bool


@dataclass
class _RgLineNumberState:
    data: bytes
    offset: int = 0
    lf_count: int = 0
    nul_count: int = 0


@dataclass(frozen=True)
class _GrepCursor:
    prefix_hash: str
    pattern_hash: str
    path: str
    content_hash: str | None
    mode: str
    anchor: tuple[int, int, int] | None = None
    catalog_mismatch: bool = False


def _encode_grep_cursor(cursor: _GrepCursor) -> str:
    payload = {
        "v": 3,
        "p": cursor.prefix_hash,
        "q": cursor.pattern_hash,
        "r": cursor.path,
        "h": cursor.content_hash,
        "m": cursor.mode,
        "a": list(cursor.anchor) if cursor.anchor is not None else None,
        "c": cursor.catalog_mismatch,
    }
    encoded = (
        base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        )
        .decode()
        .rstrip("=")
    )
    if len(encoded) > GREP_MAX_CURSOR_BYTES:
        raise ValueError("ctxfs grep cursor is too large")
    return encoded


def _decode_grep_cursor(value: str) -> _GrepCursor:
    if not value or len(value) > GREP_MAX_CURSOR_BYTES:
        raise ValueError("invalid ctxfs grep cursor")
    try:
        raw = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
        if len(raw) > GREP_MAX_CURSOR_BYTES:
            raise ValueError
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid ctxfs grep cursor") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid ctxfs grep cursor")
    version = payload.get("v")
    if version != 3 or isinstance(version, bool):
        raise ValueError("invalid ctxfs grep cursor")
    expected = {"v", "p", "q", "r", "h", "m", "a", "c"}
    if set(payload) != expected or not isinstance(payload["c"], bool):
        raise ValueError("invalid ctxfs grep cursor")
    string_fields = ("p", "q", "r", "m")
    if any(not isinstance(payload[field], str) for field in string_fields):
        raise ValueError("invalid ctxfs grep cursor")
    if payload["h"] is not None and not isinstance(payload["h"], str):
        raise ValueError("invalid ctxfs grep cursor")
    if (
        not _GREP_CONTENT_HASH_RE.fullmatch(payload["p"])
        or not _GREP_CONTENT_HASH_RE.fullmatch(payload["q"])
        or payload["m"]
        not in {
            "after_match",
            "file_start",
            "search_start",
        }
    ):
        raise ValueError("invalid ctxfs grep cursor")
    content_hash = payload["h"]
    is_content_hash = isinstance(content_hash, str) and bool(
        _GREP_CONTENT_HASH_RE.fullmatch(content_hash)
    )
    is_path_identity = isinstance(content_hash, str) and bool(
        _GREP_PATH_IDENTITY_RE.fullmatch(content_hash)
    )
    anchor_value = payload["a"]
    anchor: tuple[int, int, int] | None = None
    if payload["m"] == "after_match":
        if (
            not is_content_hash
            or not isinstance(anchor_value, list)
            or len(anchor_value) != 3
            or any(
                not isinstance(part, int) or isinstance(part, bool) or part < 0
                for part in anchor_value
            )
            or anchor_value[0] < 1
        ):
            raise ValueError("invalid ctxfs grep cursor")
        anchor = (anchor_value[0], anchor_value[1], anchor_value[2])
    elif anchor_value is not None:
        raise ValueError("invalid ctxfs grep cursor")
    if payload["m"] == "search_start" and (payload["r"] or content_hash is not None):
        raise ValueError("invalid ctxfs grep cursor")
    if payload["m"] == "file_start" and not (is_content_hash or is_path_identity):
        raise ValueError("invalid ctxfs grep cursor")
    try:
        path = _normalize_path(payload["r"]) if payload["r"] else ""
    except ValueError as exc:
        raise ValueError("invalid ctxfs grep cursor") from exc
    if path != payload["r"]:
        raise ValueError("invalid ctxfs grep cursor")
    return _GrepCursor(
        prefix_hash=payload["p"],
        pattern_hash=payload["q"],
        path=path,
        content_hash=payload["h"],
        mode=payload["m"],
        anchor=anchor,
        catalog_mismatch=payload["c"],
    )


class PrefixAuthorizationError(PermissionError):
    pass


class ContentHashMismatchError(ValueError):
    pass


class CatalogConflictError(ValueError):
    pass


class CatalogBindingConflictError(ValueError):
    pass


class CtxfsStore:
    def __init__(self, root: Path):
        self.root = root
        self.catalog_path = root / "catalog.sqlite3"
        self.tree_root = root / "users"
        self.objects_root = root / "objects"
        self.undo_root = root / "undo"
        self.root.mkdir(parents=True, exist_ok=True)
        self.tree_root.mkdir(parents=True, exist_ok=True)
        self.objects_root.mkdir(parents=True, exist_ok=True)
        self.undo_root.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.catalog_path)
        self.connection.row_factory = sqlite3.Row
        self.apply_migrations()

    def close(self) -> None:
        self.connection.close()

    def apply_migrations(self) -> None:
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS writer_prefixes (
                    user_id TEXT NOT NULL,
                    writer_id TEXT NOT NULL,
                    prefix TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(user_id, writer_id, prefix)
                )
                """
            )
            self._migrate_entries_table()
            self._migrate_search_index()
            self._migrate_search_prefix_counts()
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS submissions (
                    submission_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    writer_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    operation_count INTEGER NOT NULL,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    user_id TEXT NOT NULL,
                    writer_id TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    source_version TEXT NOT NULL,
                    path TEXT,
                    state TEXT NOT NULL,
                    failure_code TEXT,
                    failure_message TEXT,
                    retry_after_seconds INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(user_id, writer_id, source_key)
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS machines (
                    user_id TEXT NOT NULL,
                    machine_id TEXT NOT NULL,
                    machine_key TEXT NOT NULL,
                    local_registration_id TEXT NOT NULL,
                    registration_name TEXT NOT NULL,
                    registration_description TEXT,
                    registration_platform TEXT,
                    registration_ctxd_version TEXT,
                    name TEXT NOT NULL,
                    description TEXT,
                    state TEXT NOT NULL,
                    platform TEXT,
                    ctxd_version TEXT,
                    credential_key_id TEXT,
                    enrollment_key_id TEXT,
                    registered_at REAL NOT NULL,
                    PRIMARY KEY(user_id, machine_id),
                    UNIQUE(user_id, machine_key),
                    UNIQUE(user_id, local_registration_id)
                )
                """
            )
            machine_columns = {
                row["name"]
                for row in self.connection.execute(
                    "PRAGMA table_info(machines)"
                ).fetchall()
            }
            if "enrollment_key_id" not in machine_columns:
                self.connection.execute(
                    "ALTER TABLE machines ADD COLUMN enrollment_key_id TEXT"
                )
            self.connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS machines_credential_key
                ON machines(user_id, credential_key_id)
                WHERE credential_key_id IS NOT NULL
                """
            )
            self.connection.execute(
                """
                CREATE INDEX IF NOT EXISTS machines_listing
                ON machines(user_id, registered_at, machine_id)
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_folders (
                    user_id TEXT NOT NULL,
                    machine_id TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    folder_key TEXT NOT NULL,
                    local_registration_id TEXT NOT NULL,
                    registration_name TEXT NOT NULL,
                    registration_description TEXT,
                    name TEXT NOT NULL,
                    description TEXT,
                    state TEXT NOT NULL,
                    registered_at REAL NOT NULL,
                    PRIMARY KEY(user_id, machine_id, folder_id),
                    UNIQUE(user_id, machine_id, folder_key),
                    UNIQUE(user_id, machine_id, local_registration_id),
                    FOREIGN KEY(user_id, machine_id)
                        REFERENCES machines(user_id, machine_id)
                )
                """
            )
            self.connection.execute(
                """
                CREATE INDEX IF NOT EXISTS tracked_folders_listing
                ON tracked_folders(
                    user_id, machine_id, registered_at, folder_id
                )
                """
            )

    def _migrate_search_index(self, *, force: bool = False) -> None:
        required = {
            "search_index",
            "search_index_entries",
            "search_index_state",
            "search_index_vocab",
        }
        present = {
            row["name"]
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'search_index%'"
            )
        }
        previous_revision = 0
        if "search_index_state" in present:
            previous_state = self.connection.execute(
                "SELECT revision FROM search_index_state WHERE id = 1"
            ).fetchone()
            if previous_state is not None:
                previous_revision = int(previous_state["revision"])
        if not force and required <= present:
            state_columns = {
                row["name"]
                for row in self.connection.execute(
                    "PRAGMA table_info(search_index_state)"
                )
            }
            state = self.connection.execute(
                "SELECT revision FROM search_index_state WHERE id = 1"
            ).fetchone()
            if "build_status" not in state_columns:
                catalog_empty = False
                if state is not None and state["revision"] == 0:
                    catalog_empty = (
                        self.connection.execute("SELECT 1 FROM entries LIMIT 1").fetchone()
                        is None
                    )
                if state is not None and (state["revision"] > 0 or catalog_empty):
                    self.connection.execute(
                        "ALTER TABLE search_index_state ADD COLUMN "
                        "build_status TEXT NOT NULL DEFAULT 'ready'"
                    )
                    self.connection.execute(
                        "ALTER TABLE search_index_state ADD COLUMN "
                        "schema_version INTEGER NOT NULL DEFAULT 1"
                    )
                    return
            else:
                status = self.connection.execute(
                    "SELECT build_status, schema_version "
                    "FROM search_index_state WHERE id = 1"
                ).fetchone()
                if (
                    status is not None
                    and status["schema_version"] == SEARCH_INDEX_SCHEMA_VERSION
                ):
                    if status["build_status"] in {"building", "ready"}:
                        return
            logger.warning("Incomplete search index detected; explicit rebuild required")

        if not force:
            catalog_empty = (
                self.connection.execute("SELECT 1 FROM entries LIMIT 1").fetchone()
                is None
            )
            self._create_empty_search_index(
                previous_revision=previous_revision,
                build_status="ready" if catalog_empty else "building",
            )
            return

        source_bytes = self.connection.execute(
            "SELECT coalesce(sum(size_bytes), 0) FROM entries"
        ).fetchone()[0]
        required_free = max(
            SEARCH_INDEX_MIN_FREE_BYTES,
            source_bytes * SEARCH_INDEX_FREE_SPACE_MULTIPLIER,
        )
        free_bytes = shutil.disk_usage(self.root).free
        if source_bytes and free_bytes < required_free:
            raise RuntimeError(
                "insufficient free space to build the ctxfs search index: "
                f"need at least {required_free} bytes, found {free_bytes}"
            )
        logger.info(
            "Building ctxfs search index for %s catalog bytes", source_bytes
        )
        self._create_empty_search_index(
            previous_revision=previous_revision, build_status="building"
        )
        indexed = 0
        for row in self.connection.execute(
            "SELECT user_id, path, content_hash, object_id, updated_at FROM entries"
        ).fetchall():
            try:
                text = self._object_path(row["user_id"], row["object_id"]).read_text()
            except (OSError, UnicodeDecodeError):
                continue
            self._insert_search_document(
                row["user_id"],
                row["path"],
                row["content_hash"],
                text,
                row["updated_at"],
                update_counts=False,
            )
            indexed += 1
            if indexed % SEARCH_INDEX_PROGRESS_INTERVAL == 0:
                logger.info("Indexed %s ctxfs documents", indexed)
        if indexed:
            self.connection.execute(
                "INSERT INTO search_index(search_index) VALUES ('optimize')"
            )
        self.connection.execute(
            """
            UPDATE search_index_state
            SET revision = revision + 1,
                updated_at = ?,
                build_status = 'ready'
            WHERE id = 1
            """,
            (time.time(),),
        )
        logger.info("Completed ctxfs search index with %s documents", indexed)

    def _create_empty_search_index(
        self, *, previous_revision: int, build_status: str
    ) -> None:
        self.connection.execute("DROP TABLE IF EXISTS search_index_prefix_counts")
        self.connection.execute("DROP TABLE IF EXISTS search_index_vocab")
        self.connection.execute("DROP TABLE IF EXISTS search_index")
        self.connection.execute("DROP TABLE IF EXISTS search_index_entries")
        self.connection.execute("DROP TABLE IF EXISTS search_index_state")
        self.connection.executescript(
            f"""
            BEGIN IMMEDIATE;
            CREATE TABLE search_index_entries (
                rowid INTEGER PRIMARY KEY,
                user_id TEXT NOT NULL,
                path TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                source_updated_at REAL NOT NULL,
                indexed_at REAL NOT NULL,
                UNIQUE(user_id, path)
            );
            CREATE INDEX search_index_entries_user_path
            ON search_index_entries(user_id, path);
            CREATE VIRTUAL TABLE search_index USING fts5(
                title,
                content,
                content='',
                contentless_delete=1,
                tokenize='porter unicode61'
            );
            CREATE VIRTUAL TABLE search_index_vocab
            USING fts5vocab(search_index, 'row');
            CREATE TABLE search_index_state (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                revision INTEGER NOT NULL,
                updated_at REAL,
                build_status TEXT NOT NULL CHECK(build_status IN ('building', 'ready')),
                schema_version INTEGER NOT NULL
            );
            INSERT INTO search_index_state(
                id, revision, updated_at, build_status, schema_version
            ) VALUES (1, 0, NULL, '{build_status}', 1);
            """
        )
        self.connection.execute(
            "UPDATE search_index_state SET revision = ? WHERE id = 1",
            (previous_revision,),
        )

    def search_index_status(self) -> SearchIndexStatus:
        required = {
            "search_index",
            "search_index_entries",
            "search_index_state",
            "search_index_vocab",
            "search_index_prefix_counts",
        }
        present = {
            row["name"]
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'search_index%'"
            )
        }
        catalog_count = int(
            self.connection.execute("SELECT count(*) FROM entries").fetchone()[0]
        )
        if not required <= present:
            return SearchIndexStatus(
                build_status="missing" if not present else "invalid",
                expected_schema_version=SEARCH_INDEX_SCHEMA_VERSION,
                index_entry_count=0,
                catalog_entry_count=catalog_count,
                fresh=False,
                healthy=False,
            )
        state = self.connection.execute(
            "SELECT revision, updated_at, build_status, schema_version "
            "FROM search_index_state WHERE id = 1"
        ).fetchone()
        if state is None:
            return SearchIndexStatus(
                build_status="invalid",
                expected_schema_version=SEARCH_INDEX_SCHEMA_VERSION,
                index_entry_count=0,
                catalog_entry_count=catalog_count,
                fresh=False,
                healthy=False,
            )
        index_count = int(
            self.connection.execute(
                "SELECT count(*) FROM search_index_entries"
            ).fetchone()[0]
        )
        fresh = index_count == catalog_count
        healthy = (
            state["build_status"] == "ready"
            and state["schema_version"] == SEARCH_INDEX_SCHEMA_VERSION
            and fresh
        )
        return SearchIndexStatus(
            build_status=state["build_status"],
            schema_version=state["schema_version"],
            expected_schema_version=SEARCH_INDEX_SCHEMA_VERSION,
            revision=state["revision"],
            updated_at=state["updated_at"],
            index_entry_count=index_count,
            catalog_entry_count=catalog_count,
            fresh=fresh,
            healthy=healthy,
        )

    def rebuild_search_index(self) -> SearchIndexStatus:
        started = time.monotonic()
        logger.info("ctxfs_search_index_rebuild status=started")
        try:
            with self.connection:
                self._migrate_search_index(force=True)
                self._migrate_search_prefix_counts()
        except Exception:
            logger.exception(
                "ctxfs_search_index_rebuild status=failed latency_ms=%.3f",
                (time.monotonic() - started) * 1000,
            )
            raise
        status = self.search_index_status()
        logger.info(
            "ctxfs_search_index_rebuild status=completed latency_ms=%.3f "
            "revision=%s index_entries=%s catalog_entries=%s",
            (time.monotonic() - started) * 1000,
            status.revision,
            status.index_entry_count,
            status.catalog_entry_count,
        )
        return status

    def _migrate_search_prefix_counts(self) -> None:
        exists = self.connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'search_index_prefix_counts'"
        ).fetchone()
        if exists is not None:
            return
        self.connection.execute(
            """
            CREATE TABLE search_index_prefix_counts (
                user_id TEXT NOT NULL,
                prefix TEXT NOT NULL,
                index_entry_count INTEGER NOT NULL CHECK(index_entry_count >= 0),
                catalog_entry_count INTEGER NOT NULL CHECK(catalog_entry_count >= 0),
                PRIMARY KEY(user_id, prefix)
            )
            """
        )
        counts: dict[tuple[str, str], list[int]] = {}
        for row in self.connection.execute("SELECT user_id, path FROM entries"):
            for prefix in _search_directory_prefixes(row["path"]):
                counts.setdefault((row["user_id"], prefix), [0, 0])[1] += 1
        for row in self.connection.execute(
            "SELECT user_id, path FROM search_index_entries"
        ):
            for prefix in _search_directory_prefixes(row["path"]):
                counts.setdefault((row["user_id"], prefix), [0, 0])[0] += 1
        self.connection.executemany(
            """
            INSERT INTO search_index_prefix_counts(
                user_id, prefix, index_entry_count, catalog_entry_count
            ) VALUES (?, ?, ?, ?)
            """,
            (
                (user_id, prefix, values[0], values[1])
                for (user_id, prefix), values in counts.items()
            ),
        )

    def register_machine(
        self,
        user_id: str,
        *,
        local_registration_id: str,
        name: str,
        description: str | None = None,
        platform: str | None = None,
        ctxd_version: str | None = None,
        enrollment_key_id: str | None = None,
        enrollment_recovered: bool = False,
        now: float | None = None,
    ) -> Machine:
        registration_id = _catalog_text(
            local_registration_id, "local_registration_id", 128
        )
        clean_name = _catalog_text(name, "name", 128)
        clean_description = _optional_description(description)
        clean_platform = _optional_catalog_text(platform, "platform", 128)
        clean_version = _optional_catalog_text(ctxd_version, "ctxd_version", 128)
        registered_at = time.time() if now is None else now
        if not math.isfinite(registered_at) or registered_at <= 0:
            raise ValueError("registered_at must be positive")
        requested = (clean_name, clean_description, clean_platform, clean_version)
        with self.connection:
            existing = self.connection.execute(
                """
                SELECT * FROM machines
                WHERE user_id = ? AND local_registration_id = ?
                """,
                (user_id, registration_id),
            ).fetchone()
            if existing is not None:
                if (
                    enrollment_key_id is not None
                    and existing["enrollment_key_id"] is None
                    and enrollment_recovered
                ):
                    self.connection.execute(
                        """
                        UPDATE machines SET enrollment_key_id = ?
                        WHERE user_id = ? AND machine_id = ?
                          AND enrollment_key_id IS NULL
                        """,
                        (enrollment_key_id, user_id, existing["machine_id"]),
                    )
                    existing = self.connection.execute(
                        "SELECT * FROM machines WHERE user_id = ? AND machine_id = ?",
                        (user_id, existing["machine_id"]),
                    ).fetchone()
                if enrollment_key_id is not None and (
                    existing["enrollment_key_id"] != enrollment_key_id
                ):
                    raise CatalogConflictError(
                        "local_registration_id belongs to another enrollment"
                    )
                return _replay_machine(existing, requested)
            base_key = _catalog_key(clean_name, fallback="machine")
            suffix = 1
            while True:
                machine_key = _suffixed_key(base_key, suffix)
                try:
                    machine_id = str(uuid.uuid4())
                    self.connection.execute(
                        """
                        INSERT INTO machines(
                            user_id, machine_id, machine_key,
                            local_registration_id, registration_name,
                            registration_description, registration_platform,
                            registration_ctxd_version, name, description,
                            state, platform, ctxd_version, credential_key_id,
                            enrollment_key_id, registered_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                        """,
                        (
                            user_id,
                            machine_id,
                            machine_key,
                            registration_id,
                            clean_name,
                            clean_description,
                            clean_platform,
                            clean_version,
                            clean_name,
                            clean_description,
                            MachineState.UNKNOWN.value,
                            clean_platform,
                            clean_version,
                            enrollment_key_id,
                            registered_at,
                        ),
                    )
                    return self.machine(user_id, machine_id)
                except sqlite3.IntegrityError:
                    existing = self.connection.execute(
                        """
                        SELECT * FROM machines
                        WHERE user_id = ? AND local_registration_id = ?
                        """,
                        (user_id, registration_id),
                    ).fetchone()
                    if existing is not None:
                        if (
                            enrollment_key_id is not None
                            and existing["enrollment_key_id"] is None
                            and enrollment_recovered
                        ):
                            self.connection.execute(
                                """
                                UPDATE machines SET enrollment_key_id = ?
                                WHERE user_id = ? AND machine_id = ?
                                  AND enrollment_key_id IS NULL
                                """,
                                (enrollment_key_id, user_id, existing["machine_id"]),
                            )
                            existing = self.connection.execute(
                                """
                                SELECT * FROM machines
                                WHERE user_id = ? AND machine_id = ?
                                """,
                                (user_id, existing["machine_id"]),
                            ).fetchone()
                        if enrollment_key_id is not None and (
                            existing["enrollment_key_id"] != enrollment_key_id
                        ):
                            raise CatalogConflictError(
                                "local_registration_id belongs to another enrollment"
                            )
                        return _replay_machine(existing, requested)
                    suffix += 1

    def register_folder(
        self,
        user_id: str,
        machine_id: str,
        *,
        local_registration_id: str,
        name: str,
        description: str | None = None,
        now: float | None = None,
    ) -> TrackedFolder:
        registration_id = _catalog_text(
            local_registration_id, "local_registration_id", 128
        )
        clean_name = _catalog_text(name, "name", 128)
        clean_description = _optional_description(description)
        registered_at = time.time() if now is None else now
        if not math.isfinite(registered_at) or registered_at <= 0:
            raise ValueError("registered_at must be positive")
        requested = (clean_name, clean_description)
        with self.connection:
            self.machine(user_id, machine_id)
            existing = self.connection.execute(
                """
                SELECT * FROM tracked_folders
                WHERE user_id = ? AND machine_id = ?
                  AND local_registration_id = ?
                """,
                (user_id, machine_id, registration_id),
            ).fetchone()
            if existing is not None:
                return _replay_folder(existing, requested)
            base_key = _catalog_key(clean_name, fallback="folder")
            suffix = 1
            while True:
                folder_key = _suffixed_key(base_key, suffix)
                try:
                    folder_id = str(uuid.uuid4())
                    self.connection.execute(
                        """
                        INSERT INTO tracked_folders(
                            user_id, machine_id, folder_id, folder_key,
                            local_registration_id, registration_name,
                            registration_description, name, description,
                            state, registered_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            machine_id,
                            folder_id,
                            folder_key,
                            registration_id,
                            clean_name,
                            clean_description,
                            clean_name,
                            clean_description,
                            FolderState.UNKNOWN.value,
                            registered_at,
                        ),
                    )
                    return self.folder(user_id, machine_id, folder_id)
                except sqlite3.IntegrityError:
                    existing = self.connection.execute(
                        """
                        SELECT * FROM tracked_folders
                        WHERE user_id = ? AND machine_id = ?
                          AND local_registration_id = ?
                        """,
                        (user_id, machine_id, registration_id),
                    ).fetchone()
                    if existing is not None:
                        return _replay_folder(existing, requested)
                    suffix += 1

    def machine(self, user_id: str, machine_id: str) -> Machine:
        row = self.connection.execute(
            "SELECT * FROM machines WHERE user_id = ? AND machine_id = ?",
            (user_id, machine_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown machine_id: {machine_id}")
        return _machine_from_row(row)

    def machine_for_registration(
        self, user_id: str, local_registration_id: str
    ) -> tuple[Machine, str | None] | None:
        registration_id = _catalog_text(
            local_registration_id, "local_registration_id", 128
        )
        row = self.connection.execute(
            """
            SELECT * FROM machines
            WHERE user_id = ? AND local_registration_id = ?
            """,
            (user_id, registration_id),
        ).fetchone()
        return (
            None if row is None else (_machine_from_row(row), row["enrollment_key_id"])
        )

    def machines(self, user_id: str) -> list[Machine]:
        rows = self.connection.execute(
            """
            SELECT * FROM machines WHERE user_id = ?
            ORDER BY registered_at, machine_id
            """,
            (user_id,),
        ).fetchall()
        return [_machine_from_row(row) for row in rows]

    def folder(self, user_id: str, machine_id: str, folder_id: str) -> TrackedFolder:
        row = self.connection.execute(
            """
            SELECT * FROM tracked_folders
            WHERE user_id = ? AND machine_id = ? AND folder_id = ?
            """,
            (user_id, machine_id, folder_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown folder_id: {folder_id}")
        return _folder_from_row(row)

    def folders(self, user_id: str, machine_id: str) -> list[TrackedFolder]:
        self.machine(user_id, machine_id)
        rows = self.connection.execute(
            """
            SELECT * FROM tracked_folders
            WHERE user_id = ? AND machine_id = ?
            ORDER BY registered_at, folder_id
            """,
            (user_id, machine_id),
        ).fetchall()
        return [_folder_from_row(row) for row in rows]

    def update_machine_metadata(
        self,
        user_id: str,
        machine_id: str,
        *,
        name: str,
        description: str | None,
    ) -> Machine:
        clean_name = _catalog_text(name, "name", 128)
        clean_description = _optional_description(description)
        with self.connection:
            self.machine(user_id, machine_id)
            self.connection.execute(
                """
                UPDATE machines SET name = ?, description = ?
                WHERE user_id = ? AND machine_id = ?
                """,
                (clean_name, clean_description, user_id, machine_id),
            )
            return self.machine(user_id, machine_id)

    def bind_machine_credential(
        self,
        user_id: str,
        machine_id: str,
        *,
        expected_key_id: str | None,
        new_key_id: str,
    ) -> Machine:
        if not new_key_id or new_key_id.strip() != new_key_id:
            raise ValueError("new_key_id must be a non-empty, trimmed string")
        with self.connection:
            machine = self.machine(user_id, machine_id)
            if machine.credential_key_id != expected_key_id:
                raise CatalogBindingConflictError("machine credential binding changed")
            cursor = self.connection.execute(
                """
                UPDATE machines SET credential_key_id = ?
                WHERE user_id = ? AND machine_id = ?
                  AND credential_key_id IS ?
                """,
                (new_key_id, user_id, machine_id, expected_key_id),
            )
            if cursor.rowcount != 1:
                raise CatalogBindingConflictError("machine credential binding changed")
            return self.machine(user_id, machine_id)

    def clear_machine_credential(
        self,
        user_id: str,
        machine_id: str,
        *,
        expected_key_id: str,
    ) -> Machine:
        if not expected_key_id or expected_key_id.strip() != expected_key_id:
            raise ValueError("expected_key_id must be a non-empty, trimmed string")
        with self.connection:
            machine = self.machine(user_id, machine_id)
            if machine.credential_key_id is None:
                return machine
            if machine.credential_key_id != expected_key_id:
                raise CatalogBindingConflictError("machine credential binding changed")
            cursor = self.connection.execute(
                """
                UPDATE machines SET credential_key_id = NULL
                WHERE user_id = ? AND machine_id = ? AND credential_key_id = ?
                """,
                (user_id, machine_id, expected_key_id),
            )
            if cursor.rowcount != 1:
                raise CatalogBindingConflictError("machine credential binding changed")
            return self.machine(user_id, machine_id)

    def update_folder_metadata(
        self,
        user_id: str,
        machine_id: str,
        folder_id: str,
        *,
        name: str,
        description: str | None,
    ) -> TrackedFolder:
        clean_name = _catalog_text(name, "name", 128)
        clean_description = _optional_description(description)
        with self.connection:
            self.folder(user_id, machine_id, folder_id)
            self.connection.execute(
                """
                UPDATE tracked_folders SET name = ?, description = ?
                WHERE user_id = ? AND machine_id = ? AND folder_id = ?
                """,
                (clean_name, clean_description, user_id, machine_id, folder_id),
            )
            return self.folder(user_id, machine_id, folder_id)

    def register_prefix(self, user_id: str, writer_id: str, prefix: str) -> None:
        normalized = _normalize_path(prefix)
        now = time.time()
        with self.connection:
            rows = self.connection.execute(
                """
                SELECT writer_id, prefix FROM writer_prefixes
                WHERE user_id = ? AND writer_id != ?
                """,
                (user_id, writer_id),
            ).fetchall()
            for row in rows:
                existing_prefix = row["prefix"]
                if _prefixes_overlap(normalized, existing_prefix):
                    raise PrefixAuthorizationError(
                        f"writer {writer_id} prefix {normalized} overlaps "
                        f"writer {row['writer_id']} prefix {existing_prefix}"
                    )
            self.connection.execute(
                """
                INSERT OR IGNORE INTO writer_prefixes(
                    user_id, writer_id, prefix, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (user_id, writer_id, normalized, now),
            )

    def submit(
        self,
        user_id: str,
        writer_id: str,
        operations: list[CtxfsOperation],
    ) -> Submission:
        submission_id = str(uuid.uuid4())
        now = time.time()
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO submissions(
                    submission_id, user_id, writer_id, state, operation_count,
                    error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    submission_id,
                    user_id,
                    writer_id,
                    SubmissionState.QUEUED.value,
                    len(operations),
                    now,
                    now,
                ),
            )
        try:
            undo_stack: list[FilesystemCallback] = []
            cleanup_stack: list[FilesystemCallback] = []
            self._reject_duplicate_move_sources(writer_id, operations)
            ordered_operations = self._ordered_operations(
                user_id, writer_id, operations
            )
            self._preflight_submission(user_id, writer_id, ordered_operations)
            with self.connection:
                index = 0
                while index < len(ordered_operations):
                    operation = ordered_operations[index]
                    if operation.kind == OperationKind.PUT:
                        self._put(
                            user_id,
                            writer_id,
                            operation,
                            undo_stack,
                            cleanup_stack,
                        )
                        index += 1
                    elif operation.kind == OperationKind.MOVE:
                        moves: list[MoveOperation] = []
                        while (
                            index < len(ordered_operations)
                            and ordered_operations[index].kind == OperationKind.MOVE
                        ):
                            moves.append(ordered_operations[index])
                            index += 1
                        self._move_batch(
                            user_id,
                            writer_id,
                            moves,
                            undo_stack,
                            cleanup_stack,
                        )
                    elif operation.kind == OperationKind.DELETE:
                        self._delete(
                            user_id,
                            writer_id,
                            operation,
                            undo_stack,
                            cleanup_stack,
                        )
                        index += 1
                    elif operation.kind == OperationKind.DECISION:
                        self._decision(user_id, writer_id, operation)
                        index += 1
                    else:
                        raise ValueError(f"unsupported operation: {operation.kind}")
                self.connection.execute(
                    """
                    UPDATE submissions
                    SET state = ?, updated_at = ?
                    WHERE submission_id = ?
                    """,
                    (SubmissionState.APPLIED.value, time.time(), submission_id),
                )
        except Exception as exc:
            rollback_exc = _rollback_filesystem(undo_stack)
            with self.connection:
                self.connection.execute(
                    """
                    UPDATE submissions
                    SET state = ?, error = ?, updated_at = ?
                    WHERE submission_id = ?
                    """,
                    (
                        SubmissionState.FAILED.value,
                        str(exc) or exc.__class__.__name__,
                        time.time(),
                        submission_id,
                    ),
                )
            _cleanup_filesystem(cleanup_stack)
            if rollback_exc is not None:
                raise rollback_exc from exc
            raise
        _cleanup_filesystem(cleanup_stack)
        return self.submission(submission_id)

    def submission(self, submission_id: str) -> Submission:
        row = self.connection.execute(
            "SELECT * FROM submissions WHERE submission_id = ?",
            (submission_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown submission_id: {submission_id}")
        return Submission(
            submission_id=row["submission_id"],
            state=SubmissionState(row["state"]),
            operation_count=row["operation_count"],
            error=row["error"],
        )

    def writer_status_summary(
        self,
        user_id: str,
        writer_id: str,
        *,
        prefix: str | None = None,
        now: float | None = None,
    ) -> WriterStatusSummary:
        normalized_prefix = _normalize_path(prefix) if prefix else None
        clock = time.time() if now is None else now
        rows = self.connection.execute(
            """
            SELECT state, COUNT(*) AS count
            FROM submissions
            WHERE user_id = ? AND writer_id = ?
            GROUP BY state
            """,
            (user_id, writer_id),
        ).fetchall()
        state_counts = {
            SubmissionState(state): 0
            for state in (
                SubmissionState.QUEUED.value,
                SubmissionState.APPLIED.value,
                SubmissionState.FAILED.value,
                SubmissionState.DISCARDED.value,
            )
        }
        for row in rows:
            state_counts[SubmissionState(row["state"])] = row["count"]

        oldest_unapplied = self.connection.execute(
            """
            SELECT MIN(created_at) AS created_at
            FROM submissions
            WHERE user_id = ? AND writer_id = ? AND state != ?
            """,
            (user_id, writer_id, SubmissionState.APPLIED.value),
        ).fetchone()["created_at"]
        latest_updated_at = self.connection.execute(
            """
            SELECT MAX(updated_at) AS updated_at
            FROM submissions
            WHERE user_id = ? AND writer_id = ?
            """,
            (user_id, writer_id),
        ).fetchone()["updated_at"]
        entries = list(self._entries_under_prefix(user_id, normalized_prefix or ""))
        return WriterStatusSummary(
            submission_state_counts=state_counts,
            decision_state_counts=self._decision_state_counts(
                user_id,
                writer_id,
                prefix=normalized_prefix,
            ),
            entry_count=len(entries),
            incomplete_entry_count=sum(
                1
                for entry in entries
                if not self._tree_path(user_id, entry.path).exists()
            ),
            queue_depth=state_counts[SubmissionState.QUEUED],
            oldest_unapplied_submission_age_seconds=(
                None
                if oldest_unapplied is None
                else max(0, int(clock - oldest_unapplied))
            ),
            latest_submission_updated_at=latest_updated_at,
        )

    def stat(self, user_id: str, path: str) -> Entry | None:
        normalized = _normalize_path(path)
        row = self.connection.execute(
            "SELECT * FROM entries WHERE user_id = ? AND path = ?",
            (user_id, normalized),
        ).fetchone()
        if row is None:
            return None
        entry = _entry_from_row(row)
        if not self._tree_path(user_id, entry.path).exists():
            return None
        return entry

    def ls(
        self,
        user_id: str,
        path: str,
        *,
        limit: int = 1000,
    ) -> Bounded[DirectoryEntry]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        normalized = _normalize_path(path) if path else ""
        children: dict[str, DirectoryEntry] = {}
        incomplete = False
        for entry in self._entries_under_prefix(user_id, normalized):
            if not self._tree_path(user_id, entry.path).exists():
                incomplete = True
                continue
            relative_parts = _relative_parts(normalized, entry.path)
            if not relative_parts:
                continue
            child_path = _join_relative(normalized, relative_parts[0])
            if len(relative_parts) == 1:
                children[child_path] = DirectoryEntry(
                    path=child_path,
                    kind="file",
                    size_bytes=entry.size_bytes,
                    line_count=entry.line_count,
                    content_hash=entry.content_hash,
                )
            else:
                children.setdefault(
                    child_path,
                    DirectoryEntry(path=child_path, kind="directory"),
                )
        for disk_path, tree_path in self._disk_files_under_prefix(user_id, normalized):
            if self.stat(user_id, disk_path) is not None:
                continue
            incomplete = True
            relative_parts = _relative_parts(normalized, disk_path)
            if not relative_parts:
                continue
            child_path = _join_relative(normalized, relative_parts[0])
            if len(relative_parts) == 1:
                children[child_path] = _disk_directory_entry(
                    child_path,
                    tree_path,
                )
            else:
                children.setdefault(
                    child_path,
                    DirectoryEntry(path=child_path, kind="directory"),
                )
        entries = [
            children[path]
            for path in sorted(children, key=lambda item: item.casefold())
        ]
        if len(entries) > limit:
            return Bounded(
                items=entries[:limit],
                complete=False,
                stopped_by="limit",
            )
        return Bounded(
            items=entries,
            complete=not incomplete,
            stopped_by=None if not incomplete else "catalog_mismatch",
        )

    def tree(
        self,
        user_id: str,
        prefix: str = "",
        *,
        depth: int | None = None,
        limit: int = 1000,
    ) -> Bounded[DirectoryEntry]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if depth is not None and depth < 0:
            raise ValueError("depth must be non-negative")
        normalized_prefix = _normalize_path(prefix) if prefix else ""
        entries_by_path: dict[str, DirectoryEntry] = {}
        incomplete = False
        for entry in self._entries_under_prefix(user_id, normalized_prefix):
            if not self._tree_path(user_id, entry.path).exists():
                incomplete = True
                continue
            entry_relative_depth = len(_relative_parts(normalized_prefix, entry.path))
            if depth is None or entry_relative_depth <= depth:
                entries_by_path[entry.path] = DirectoryEntry(
                    path=entry.path,
                    kind="file",
                    size_bytes=entry.size_bytes,
                    line_count=entry.line_count,
                    content_hash=entry.content_hash,
                )
            parent = PurePosixPath(entry.path).parent
            while str(parent) not in ("", "."):
                parent_path = str(parent)
                parent_relative_depth = len(
                    _relative_parts(normalized_prefix, parent_path)
                )
                if (
                    parent_path != normalized_prefix
                    and (
                        not normalized_prefix
                        or _path_is_within_prefix(parent_path, normalized_prefix)
                    )
                    and (depth is None or parent_relative_depth <= depth)
                ):
                    entries_by_path.setdefault(
                        parent_path,
                        DirectoryEntry(path=parent_path, kind="directory"),
                    )
                parent = parent.parent
        for disk_path, tree_path in self._disk_files_under_prefix(
            user_id,
            normalized_prefix,
        ):
            if self.stat(user_id, disk_path) is not None:
                continue
            incomplete = True
            entry_relative_depth = len(_relative_parts(normalized_prefix, disk_path))
            if depth is None or entry_relative_depth <= depth:
                entries_by_path[disk_path] = _disk_directory_entry(disk_path, tree_path)
            parent = PurePosixPath(disk_path).parent
            while str(parent) not in ("", "."):
                parent_path = str(parent)
                parent_relative_depth = len(
                    _relative_parts(normalized_prefix, parent_path)
                )
                if (
                    parent_path != normalized_prefix
                    and (
                        not normalized_prefix
                        or _path_is_within_prefix(parent_path, normalized_prefix)
                    )
                    and (depth is None or parent_relative_depth <= depth)
                ):
                    entries_by_path.setdefault(
                        parent_path,
                        DirectoryEntry(path=parent_path, kind="directory"),
                    )
                parent = parent.parent
        entries = [
            entries_by_path[path]
            for path in sorted(entries_by_path, key=lambda item: item.casefold())
        ]
        if len(entries) > limit:
            return Bounded(
                items=entries[:limit],
                complete=False,
                stopped_by="limit",
            )
        return Bounded(
            items=entries,
            complete=not incomplete,
            stopped_by=None if not incomplete else "catalog_mismatch",
        )

    def glob(
        self,
        user_id: str,
        pattern: str,
        *,
        prefix: str = "",
        limit: int = 1000,
    ) -> Bounded[DirectoryEntry]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        normalized_prefix = _normalize_path(prefix) if prefix else ""
        pattern_parts = _validate_glob_pattern(pattern)
        matches: list[DirectoryEntry] = []
        incomplete = False
        for entry in self._entries_under_prefix(user_id, normalized_prefix):
            if not self._tree_path(user_id, entry.path).exists():
                incomplete = True
                continue
            if not _glob_matches(pattern_parts, PurePosixPath(entry.path).parts):
                continue
            matches.append(
                DirectoryEntry(
                    path=entry.path,
                    kind="file",
                    size_bytes=entry.size_bytes,
                    line_count=entry.line_count,
                    content_hash=entry.content_hash,
                )
            )
            if len(matches) >= limit:
                return Bounded(items=matches, complete=False, stopped_by="limit")
        for disk_path, tree_path in self._disk_files_under_prefix(
            user_id,
            normalized_prefix,
        ):
            if self.stat(user_id, disk_path) is not None:
                continue
            incomplete = True
            if not _glob_matches(pattern_parts, PurePosixPath(disk_path).parts):
                continue
            matches.append(_disk_directory_entry(disk_path, tree_path))
            if len(matches) >= limit:
                return Bounded(items=matches, complete=False, stopped_by="limit")
        return Bounded(
            items=matches,
            complete=not incomplete,
            stopped_by=None if not incomplete else "catalog_mismatch",
        )

    def read(
        self, user_id: str, path: str, *, max_bytes: int = 1_000_000
    ) -> ReadResult:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        entry = self._require_entry(user_id, path)
        data = self._tree_path(user_id, entry.path).read_bytes()
        complete = len(data) <= max_bytes
        actual_hash = _sha256(data)
        if actual_hash != entry.content_hash:
            raise ContentHashMismatchError(
                f"entry {entry.path} has {actual_hash}, expected {entry.content_hash}"
            )
        limited = data if complete else _truncate_utf8(data, max_bytes)
        return ReadResult(
            path=entry.path,
            text=limited.decode("utf-8", "replace"),
            content_hash=entry.content_hash,
            complete=complete,
            stopped_by=None if complete else "max_bytes",
        )

    def read_lines(
        self,
        user_id: str,
        path: str,
        start_line: int,
        end_line: int,
    ) -> ReadLinesResult:
        if start_line <= 0:
            raise ValueError("start_line must be positive")
        if end_line < start_line:
            raise ValueError("end_line must be greater than or equal to start_line")
        entry = self._require_entry(user_id, path)
        data = self._tree_path(user_id, entry.path).read_bytes()
        actual_hash = _sha256(data)
        if actual_hash != entry.content_hash:
            raise ContentHashMismatchError(
                f"entry {entry.path} has {actual_hash}, expected {entry.content_hash}"
            )
        lines = data.decode("utf-8", "replace").splitlines()
        selected = lines[start_line - 1 : end_line]
        complete = end_line <= len(lines)
        return ReadLinesResult(
            path=entry.path,
            start_line=start_line,
            end_line=min(end_line, len(lines)),
            lines=selected,
            content_hash=entry.content_hash,
            complete=complete,
            stopped_by=None if complete else "eof",
        )

    def grep(
        self,
        user_id: str,
        pattern: str,
        *,
        prefix: str = "",
        limit: int = 1000,
        timeout_seconds: float = GREP_TIMEOUT_SECONDS,
        cursor: str | None = None,
    ) -> GrepPage:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or not GREP_MIN_TIMEOUT_SECONDS
            <= timeout_seconds
            <= GREP_MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("timeout_seconds must be between 0.1 and 60")
        normalized_prefix = _normalize_path(prefix) if prefix else ""
        prefix_hash = _sha256(normalized_prefix.encode())
        deadline = time.monotonic() + timeout_seconds
        pattern_hash = _sha256(pattern.encode())
        resume = _decode_grep_cursor(cursor) if cursor is not None else None
        if resume is not None and (
            resume.prefix_hash != prefix_hash or resume.pattern_hash != pattern_hash
        ):
            raise ValueError("ctxfs grep cursor does not match this search")
        try:
            self._validate_grep_pattern(pattern, deadline)
        except TimeoutError:
            page = _grep_timeout_page(
                [],
                resume
                or _GrepCursor(
                    prefix_hash=prefix_hash,
                    pattern_hash=pattern_hash,
                    path="",
                    content_hash=None,
                    mode="search_start",
                ),
            )
            _log_grep_diagnostics(page, 0.0, 0.0, 0)
            return page
        inherited_catalog_mismatch = (
            resume.catalog_mismatch if resume is not None else False
        )
        if resume is not None and resume.mode == "search_start":
            resume = None
        target = (
            self._tree_path(user_id, normalized_prefix)
            if normalized_prefix
            else self._user_root(user_id)
        )
        if not target.exists():
            if resume is not None:
                raise ValueError("ctxfs grep cursor is stale")
            page = GrepPage(
                items=[],
                complete=not inherited_catalog_mismatch,
                stopped_by=(
                    "catalog_mismatch" if inherited_catalog_mismatch else None
                ),
            )
            _log_grep_diagnostics(page, 0.0, 0.0, 0)
            return page
        result = self._grep_tree_target(
            user_id,
            pattern,
            target,
            normalized_prefix,
            prefix_hash,
            pattern_hash,
            deadline,
            limit,
            resume=resume,
            inherited_catalog_mismatch=inherited_catalog_mismatch,
        )
        if not result.anchor_found and result.stopped_by != "timeout":
            raise ValueError("ctxfs grep cursor is stale")
        stopped_by = result.stopped_by
        if stopped_by is None and result.catalog_mismatch:
            stopped_by = "catalog_mismatch"
        page = GrepPage(
            items=result.matches,
            complete=stopped_by is None,
            stopped_by=stopped_by,
            next_cursor=(
                (
                    cursor
                    if cursor is not None
                    and result.stopped_by == "timeout"
                    and result.next_cursor == resume
                    else _encode_grep_cursor(result.next_cursor)
                )
                if result.next_cursor is not None
                else None
            ),
        )
        _log_grep_diagnostics(
            page,
            result.scan_seconds,
            result.enrichment_seconds,
            result.matched_file_count,
        )
        return page

    def search(
        self,
        user_id: str,
        query: str,
        *,
        prefix: str = "",
        limit: int = SEARCH_DEFAULT_LIMIT,
        offset: int = 0,
        index_revision: int | None = None,
        excerpt_bytes: int = SEARCH_DEFAULT_EXCERPT_BYTES,
        excerpt_limit: int = SEARCH_DEFAULT_EXCERPT_LIMIT,
    ) -> SearchPage:
        started = time.monotonic()
        try:
            self.connection.execute("BEGIN")
            page = self._search(
                user_id,
                query,
                prefix=prefix,
                limit=limit,
                offset=offset,
                index_revision=index_revision,
                excerpt_bytes=excerpt_bytes,
                excerpt_limit=excerpt_limit,
            )
            self.connection.commit()
        except Exception as exc:
            self.connection.rollback()
            logger.warning(
                "ctxfs_search status=failed latency_ms=%.3f error_type=%s",
                (time.monotonic() - started) * 1000,
                type(exc).__name__,
            )
            raise
        expected_excerpts = min(excerpt_limit, len(page.items)) if excerpt_bytes else 0
        returned_excerpts = sum(item.excerpt is not None for item in page.items)
        logger.info(
            "ctxfs_search status=completed latency_ms=%.3f fresh=%s "
            "selected_terms=%s response_bytes=%s excerpt_fallbacks=%s "
            "index_revision=%s result_count=%s",
            (time.monotonic() - started) * 1000,
            page.index_fresh,
            len(page.query_terms),
            len(page.model_dump_json(exclude_none=True).encode("utf-8")),
            expected_excerpts - returned_excerpts,
            page.index_revision,
            len(page.items),
        )
        return page

    def _search(
        self,
        user_id: str,
        query: str,
        *,
        prefix: str = "",
        limit: int = SEARCH_DEFAULT_LIMIT,
        offset: int = 0,
        index_revision: int | None = None,
        excerpt_bytes: int = SEARCH_DEFAULT_EXCERPT_BYTES,
        excerpt_limit: int = SEARCH_DEFAULT_EXCERPT_LIMIT,
    ) -> SearchPage:
        if not query or len(query) > SEARCH_QUERY_MAX_CHARS:
            raise ValueError("query must contain between 1 and 4096 characters")
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        if excerpt_bytes < 0 or excerpt_bytes > SEARCH_EXCERPT_MAX_BYTES:
            raise ValueError("excerpt_bytes must be between 0 and 8192")
        if excerpt_limit < 0 or excerpt_limit > SEARCH_EXCERPT_MAX_HITS:
            raise ValueError("excerpt_limit must be between 0 and 50")
        if bool(excerpt_bytes) != bool(excerpt_limit):
            raise ValueError("excerpt_bytes and excerpt_limit must both be zero or positive")
        normalized_prefix = _normalize_path(prefix) if prefix else ""
        state = self.connection.execute(
            "SELECT revision, updated_at, build_status, schema_version "
            "FROM search_index_state WHERE id = 1"
        ).fetchone()
        if (
            state is None
            or state["build_status"] != "ready"
            or state["schema_version"] != SEARCH_INDEX_SCHEMA_VERSION
        ):
            raise RuntimeError("ctxfs search index is not ready; run server index rebuild")
        revision = state["revision"]
        if index_revision is not None and index_revision != revision:
            raise ValueError("search index revision changed; restart pagination")
        terms = _search_question_terms(query)
        stems = _search_porter_stems(self.connection, terms)
        frequencies = {
            row["term"]: row["doc"]
            for row in self.connection.execute(
                f"SELECT term, doc FROM search_index_vocab WHERE term IN "
                f"({','.join('?' for _ in stems)})",
                stems,
            )
        } if stems else {}
        ranked_terms = [
            (frequencies[stem], position, term)
            for position, (term, stem) in enumerate(zip(terms, stems, strict=True))
            if stem in frequencies
        ]
        ranked_terms.sort()
        selected_terms = [term for _, _, term in ranked_terms[:SEARCH_TERM_LIMIT]]
        index_count, catalog_count = self._search_scope_counts(
            user_id, normalized_prefix
        )
        common = {
            "index_revision": revision,
            "index_updated_at": state["updated_at"],
            "index_entry_count": index_count,
            "catalog_entry_count": catalog_count,
            "index_fresh": index_count == catalog_count,
            "query_terms": selected_terms,
        }
        if not selected_terms:
            return SearchPage(items=[], **common)
        match_query = " OR ".join(
            f'"{term.replace(chr(34), chr(34) * 2)}"' for term in selected_terms
        )
        scope_sql, scope_params = _search_scope_sql(user_id, normalized_prefix)
        rows = self.connection.execute(
            f"""
            SELECT e.path, e.content_hash, e.indexed_at,
                   bm25(search_index, 5.0, 1.0) AS rank
            FROM search_index
            JOIN search_index_entries AS e ON e.rowid = search_index.rowid
            WHERE search_index MATCH ? AND {scope_sql}
            ORDER BY rank, e.path
            LIMIT ?
            """,
            (match_query, *scope_params, SEARCH_RERANK_CANDIDATE_LIMIT + 1),
        ).fetchall()
        candidate_pool_limited = len(rows) > SEARCH_RERANK_CANDIDATE_LIMIT
        rows = rows[:SEARCH_RERANK_CANDIDATE_LIMIT]
        candidates = []
        for row in rows:
            text = None
            title = PurePosixPath(row["path"]).name
            try:
                candidate_text = self._tree_path(user_id, row["path"]).read_text()
            except (OSError, UnicodeDecodeError):
                pass
            else:
                if _sha256(candidate_text.encode("utf-8")) == row["content_hash"]:
                    text = candidate_text
                    title = _search_title(text, row["path"])
            score, matched_terms = _search_rerank(
                base_score=-row["rank"],
                title=title,
                text=text or "",
                selected_terms=selected_terms,
                query=query,
            )
            candidates.append((score, row["path"], row, text, title, matched_terms))
        candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
        page_candidates = candidates[offset : offset + limit]
        has_more = offset + len(page_candidates) < len(candidates)
        items = []
        for position, (score, _, row, text, title, matched_terms) in enumerate(
            page_candidates
        ):
            excerpt = None
            excerpt_truncated = None
            excerpt_start_line = None
            excerpt_end_line = None
            if excerpt_bytes and position < excerpt_limit and text is not None:
                (
                    excerpt,
                    excerpt_truncated,
                    excerpt_start_line,
                    excerpt_end_line,
                ) = _bounded_search_excerpt_with_lines(
                    text, selected_terms, excerpt_bytes
                )
            items.append(
                SearchHit(
                    path=row["path"],
                    title=title,
                    score=score,
                    content_hash=row["content_hash"],
                    indexed_at=row["indexed_at"],
                    matched_terms=matched_terms,
                    excerpt=excerpt,
                    excerpt_truncated=excerpt_truncated,
                    excerpt_start_line=excerpt_start_line,
                    excerpt_end_line=excerpt_end_line,
                    recommended_action=(
                        "read" if excerpt is None or excerpt_truncated else "answer_or_read"
                    ),
                )
            )
        return SearchPage(
            items=items,
            complete=not has_more and not candidate_pool_limited,
            stopped_by=(
                "page_limit"
                if has_more
                else "candidate_pool_limit"
                if candidate_pool_limited
                else None
            ),
            next_offset=offset + len(page_candidates) if has_more else None,
            candidate_pool_stopped_by="limit" if candidate_pool_limited else None,
            **common,
        )

    def _search_scope_counts(self, user_id: str, prefix: str) -> tuple[int, int]:
        cached = self.connection.execute(
            """
            SELECT index_entry_count, catalog_entry_count
            FROM search_index_prefix_counts
            WHERE user_id = ? AND prefix = ?
            """,
            (user_id, prefix),
        ).fetchone()
        if cached is not None:
            return cached["index_entry_count"], cached["catalog_entry_count"]
        scope_sql, params = _search_scope_sql(user_id, prefix)
        index_count = self.connection.execute(
            f"SELECT count(*) FROM search_index_entries AS e WHERE {scope_sql}",
            params,
        ).fetchone()[0]
        entry_scope_sql, entry_params = _search_scope_sql(
            user_id, prefix, alias="entries"
        )
        catalog_count = self.connection.execute(
            f"SELECT count(*) FROM entries WHERE {entry_scope_sql}", entry_params
        ).fetchone()[0]
        return index_count, catalog_count

    def _validate_grep_pattern(self, pattern: str, deadline: float) -> None:
        _require_rg()

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        process = subprocess.Popen(
            _rg_command(pattern, Path(os.devnull)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_rg_env(),
            text=True,
        )
        try:
            process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            _terminate_process(process)
            raise TimeoutError from exc
        if process.returncode == 2:
            raise ValueError("invalid ctxfs grep pattern")
        if process.returncode not in {0, 1}:
            raise RuntimeError("ctxfs grep pattern validation failed")

    def _grep_tree_target(
        self,
        user_id: str,
        pattern: str,
        target: Path,
        prefix: str,
        prefix_hash: str,
        pattern_hash: str,
        deadline: float,
        match_limit: int,
        *,
        resume: _GrepCursor | None = None,
        inherited_catalog_mismatch: bool = False,
    ) -> _GrepScanResult:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _GrepScanResult(
                [],
                stopped_by="timeout",
                anchor_found=resume is None,
                next_cursor=resume
                or _grep_search_start_cursor(
                    prefix_hash, pattern_hash, inherited_catalog_mismatch
                ),
            )
        _require_rg()
        started = time.monotonic()
        matches: list[GrepMatch] = []
        anchor_found = resume is None
        resume_path = (
            _grep_absolute_path(prefix, resume.path)
            if resume is not None
            else ""
        )
        user_root = Path(os.path.abspath(self._user_root(user_id)))
        active_path: str | None = None
        active_snapshot: _GrepFileSnapshot | None = None
        active_line_number_state: _RgLineNumberState | None = None
        resume_snapshot: _GrepFileSnapshot | None = None
        last_match: GrepMatch | None = None
        catalog_mismatch = inherited_catalog_mismatch
        enrichment_seconds = 0.0
        matched_file_count = 0
        pending = b""
        file_start_resume = resume is not None and resume.mode == "file_start"
        resume_tree_path = (
            Path(os.path.abspath(self._tree_path(user_id, resume_path)))
            if file_start_resume
            else None
        )
        resume_replay_complete = not file_start_resume

        # Direct directory scans do not necessarily emit JSON events for files
        # with zero matches. A file_start cursor can nevertheless name such a
        # file, so validate that one file before replaying the scan.
        # Reuse the snapshot if ripgrep does emit an event for it.
        if file_start_resume:
            assert resume is not None
            assert resume_tree_path is not None
            enrichment_started = time.monotonic()
            try:
                try:
                    resume_snapshot = self._snapshot_grep_file(
                        user_id, resume_path, resume_tree_path, deadline
                    )
                except TimeoutError:
                    resume_snapshot = None
            finally:
                enrichment_seconds += max(0.0, time.monotonic() - enrichment_started)
            if resume_snapshot is None:
                total = max(0.0, time.monotonic() - started)
                return _GrepScanResult(
                    [],
                    stopped_by="timeout",
                    anchor_found=False,
                    next_cursor=resume,
                    scan_seconds=max(0.0, total - enrichment_seconds),
                    enrichment_seconds=enrichment_seconds,
                )
            catalog_mismatch = catalog_mismatch or resume_snapshot.catalog_mismatch
            expected_identity = (
                resume_snapshot.path_identity
                if resume.content_hash is not None
                and resume.content_hash.startswith("stat:")
                else resume_snapshot.content_hash
            )
            if expected_identity != resume.content_hash:
                raise ValueError("ctxfs grep cursor is stale")
            anchor_found = True

        command = _rg_command(pattern, target)
        process = subprocess.Popen(
            command,
            env=_rg_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert process.stdout is not None

        def timeout_cursor() -> _GrepCursor:
            if file_start_resume and not resume_replay_complete:
                assert resume is not None
                return resume
            if not anchor_found and resume is not None:
                return resume
            if last_match is not None:
                return _grep_cursor_for_match(
                    prefix, pattern_hash, last_match, catalog_mismatch
                )
            return _grep_search_start_cursor(
                prefix_hash, pattern_hash, catalog_mismatch
            )

        def result(
            *,
            stopped_by: str | None = None,
            next_cursor: _GrepCursor | None = None,
        ) -> _GrepScanResult:
            total = max(0.0, time.monotonic() - started)
            return _GrepScanResult(
                matches,
                stopped_by=stopped_by,
                anchor_found=anchor_found,
                next_cursor=next_cursor,
                catalog_mismatch=catalog_mismatch,
                scan_seconds=max(0.0, total - enrichment_seconds),
                enrichment_seconds=enrichment_seconds,
                matched_file_count=matched_file_count,
            )

        def consume_record(raw_line: bytes) -> _GrepScanResult | None:
            nonlocal active_path, active_snapshot, active_line_number_state
            nonlocal anchor_found
            nonlocal catalog_mismatch, enrichment_seconds, matched_file_count
            nonlocal last_match, resume_replay_complete
            if len(raw_line) > GREP_MAX_JSON_RECORD_BYTES:
                _terminate_process(process)
                return result(stopped_by="max_bytes")
            try:
                event = json.loads(raw_line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RuntimeError("ctxfs grep failed") from None
            event_type = event.get("type")
            event_path = _rg_event_path(event)
            if event_path is None:
                return None
            tree_path = Path(os.path.abspath(event_path))
            logical_path = _logical_tree_path(user_root, tree_path)
            if logical_path is None or (
                prefix and not _path_is_within_prefix(logical_path, prefix)
            ):
                raise RuntimeError("ctxfs grep returned an unexpected path")
            if file_start_resume and not resume_replay_complete:
                assert resume_tree_path is not None
                if os.fspath(tree_path) < os.fspath(resume_tree_path):
                    return None
                resume_replay_complete = True
            if event_type == "begin":
                active_path = logical_path
                active_snapshot = (
                    resume_snapshot
                    if file_start_resume
                    and tree_path == resume_tree_path
                    else None
                )
                active_line_number_state = (
                    _RgLineNumberState(active_snapshot.data)
                    if active_snapshot is not None
                    else None
                )
                return None
            if event_type == "end":
                if active_path == logical_path:
                    active_path = None
                    active_snapshot = None
                    active_line_number_state = None
                return None
            if event_type != "match":
                return None
            active_path = logical_path
            # A continuation cursor carries mismatch state observed on earlier
            # pages, so pre-anchor files need not be read and hashed again.
            if (
                resume is not None
                and not anchor_found
                and logical_path != resume_path
            ):
                return None
            if active_snapshot is None or active_snapshot.logical_path != logical_path:
                enrichment_started = time.monotonic()
                matched_file_count += 1
                try:
                    active_snapshot = self._snapshot_grep_file(
                        user_id, logical_path, tree_path, deadline
                    )
                    active_line_number_state = _RgLineNumberState(
                        active_snapshot.data
                    )
                finally:
                    enrichment_seconds += max(
                        0.0, time.monotonic() - enrichment_started
                    )
            catalog_mismatch = (
                catalog_mismatch or active_snapshot.catalog_mismatch
            )
            if not active_snapshot.verified:
                _terminate_process(process)
                return result(stopped_by="catalog_mismatch")
            if active_line_number_state is None:
                active_line_number_state = _RgLineNumberState(active_snapshot.data)
            match = _verified_grep_match(
                event,
                active_snapshot,
                active_line_number_state,
                deadline,
            )
            if match is None:
                catalog_mismatch = True
                _terminate_process(process)
                return result(stopped_by="catalog_mismatch")
            position = (match.line_number, match.match_start, match.match_end)
            if not anchor_found:
                if resume is None:
                    raise ValueError("ctxfs grep cursor is stale")
                expected_identity = (
                    active_snapshot.path_identity
                    if resume.content_hash is not None
                    and resume.content_hash.startswith("stat:")
                    else active_snapshot.content_hash
                )
                if expected_identity != resume.content_hash:
                    raise ValueError("ctxfs grep cursor is stale")
                if resume.mode == "file_start":
                    anchor_found = True
                elif position == resume.anchor:
                    anchor_found = True
                    last_match = match
                    return None
                else:
                    return None
            matches.append(match)
            last_match = match
            if len(matches) >= match_limit:
                _terminate_process(process)
                return result(
                    stopped_by="limit",
                    next_cursor=_grep_cursor_for_match(
                        prefix, pattern_hash, match, catalog_mismatch
                    ),
                )
            return None

        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout.fileno(), selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    if not selector.select(timeout=remaining):
                        raise TimeoutError
                    chunk = os.read(process.stdout.fileno(), GREP_JSON_CHUNK_BYTES)
                    if chunk == b"":
                        break
                    pending += chunk
                    while b"\n" in pending:
                        raw_line, pending = pending.split(b"\n", 1)
                        consumed = consume_record(raw_line)
                        if consumed is not None:
                            return consumed
                    if len(pending) > GREP_MAX_JSON_RECORD_BYTES:
                        _terminate_process(process)
                        return result(stopped_by="max_bytes")
                if pending:
                    consumed = consume_record(pending)
                    if consumed is not None:
                        return consumed
        except TimeoutError:
            _terminate_process(process)
            return result(stopped_by="timeout", next_cursor=timeout_cursor())
        except Exception:
            _terminate_process(process)
            raise
        finally:
            process.stdout.close()
        try:
            returncode = process.wait(timeout=max(deadline - time.monotonic(), 0.0))
        except subprocess.TimeoutExpired:
            _terminate_process(process)
            return result(stopped_by="timeout", next_cursor=timeout_cursor())
        if not anchor_found:
            raise ValueError("ctxfs grep cursor is stale")
        if returncode == 2:
            raise RuntimeError("ctxfs grep failed")
        if returncode not in {0, 1}:
            raise RuntimeError("ctxfs grep failed")
        if returncode == 1:
            return result()
        return result()

    def _snapshot_grep_file(
        self,
        user_id: str,
        logical_path: str,
        tree_path: Path,
        deadline: float,
    ) -> _GrepFileSnapshot:
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        try:
            with tree_path.open("rb") as handle:
                before = os.fstat(handle.fileno())
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    chunk = handle.read(64 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    chunks.append(chunk)
                after = os.fstat(handle.fileno())
        except OSError:
            return _GrepFileSnapshot(
                logical_path,
                tree_path,
                b"",
                "sha256:" + "0" * 64,
                "stat:0:0:0:0:0",
                True,
                False,
            )
        content_hash = f"sha256:{digest.hexdigest()}"
        try:
            path_after = tree_path.stat(follow_symlinks=False)
        except OSError:
            path_after = None
        stable = (
            _stat_identity(before) == _stat_identity(after)
            and path_after is not None
            and _stat_identity(after) == _stat_identity(path_after)
        )
        row = self.connection.execute(
            "SELECT content_hash FROM entries WHERE user_id = ? AND path = ?",
            (user_id, logical_path),
        ).fetchone()
        catalog_mismatch = row is None or row["content_hash"] != content_hash
        verified = stable and (row is None or row["content_hash"] == content_hash)
        return _GrepFileSnapshot(
            logical_path=logical_path,
            tree_path=tree_path,
            data=b"".join(chunks),
            content_hash=content_hash,
            path_identity=_path_identity_from_stat(after),
            catalog_mismatch=catalog_mismatch or not stable,
            verified=verified,
        )

    def _put(
        self,
        user_id: str,
        writer_id: str,
        operation: PutOperation,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        path = _normalize_path(operation.path)
        self._require_authorized_path(user_id, writer_id, path)
        text = _normalize_text(operation.text)
        data = text.encode("utf-8")
        content_hash = _sha256(data)
        now = time.time()
        existing = self._entry_by_source_key(user_id, writer_id, operation.source_key)
        if existing is not None and existing.content_hash == content_hash:
            object_id = existing.object_id
            if existing.path != path:
                self._rename_tree_entry(
                    user_id,
                    existing.path,
                    path,
                    undo_stack,
                    cleanup_stack,
                )
        else:
            object_id = str(uuid.uuid4())
            object_path = self._object_path(user_id, object_id)
            object_path.parent.mkdir(parents=True, exist_ok=True)
            object_path.write_bytes(data)
            undo_stack.append(
                lambda object_path=object_path: self._remove_object_entry(
                    user_id,
                    object_path,
                )
            )
            self._replace_tree_entry(
                user_id,
                path,
                object_path,
                undo_stack,
                cleanup_stack,
            )
            if existing is not None and existing.path != path:
                self._remove_tree_entry(
                    user_id,
                    existing.path,
                    undo_stack,
                    cleanup_stack,
                )
            if existing is not None:
                old_object_path = self._object_path(user_id, existing.object_id)
                cleanup_stack.append(
                    lambda old_object_path=old_object_path: self._remove_object_entry(
                        user_id,
                        old_object_path,
                    )
                )
        created_at = existing.created_at if existing is not None else now
        self.connection.execute(
            """
            INSERT INTO entries(
                user_id, writer_id, path, source_key, source_version, doc_class,
                file_format, content_hash, size_bytes, line_count, object_id,
                provenance, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, writer_id, source_key) DO UPDATE SET
                path = excluded.path,
                source_version = excluded.source_version,
                doc_class = excluded.doc_class,
                file_format = excluded.file_format,
                content_hash = excluded.content_hash,
                size_bytes = excluded.size_bytes,
                line_count = excluded.line_count,
                object_id = excluded.object_id,
                provenance = excluded.provenance,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                writer_id,
                path,
                operation.source_key,
                operation.source_version,
                operation.doc_class.value,
                operation.file_format,
                content_hash,
                len(data),
                _line_count(text),
                object_id,
                operation.provenance.model_dump_json(),
                created_at,
                now,
            ),
        )
        if self._sync_search_document(
            user_id,
            old_path=existing.path if existing is not None else None,
            path=path,
            content_hash=content_hash,
            text=text,
            source_updated_at=now,
        ):
            self._bump_search_revision()
    def _move(
        self,
        user_id: str,
        writer_id: str,
        operation: MoveOperation,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        self._move_batch(user_id, writer_id, [operation], undo_stack, cleanup_stack)

    def _move_batch(
        self,
        user_id: str,
        writer_id: str,
        operations: list[MoveOperation],
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        if not operations:
            return
        entries_by_source = {
            operation.source_key: self._validated_move_entry(
                user_id,
                writer_id,
                operation,
            )
            for operation in operations
        }
        current_locations = {
            entry.path: self._tree_path(user_id, entry.path)
            for entry in entries_by_source.values()
        }
        destinations = {
            entries_by_source[operation.source_key].path: _normalize_path(
                operation.path
            )
            for operation in operations
        }
        source_key_by_path = {
            entry.path: source_key for source_key, entry in entries_by_source.items()
        }
        temp_locations = self._break_move_cycles(
            user_id,
            destinations,
            current_locations,
            undo_stack,
            cleanup_stack,
        )
        for old_path, (_temp_path, temp_logical_path) in temp_locations.items():
            self.connection.execute(
                """
                UPDATE entries
                SET path = ?, updated_at = ?
                WHERE user_id = ? AND writer_id = ? AND source_key = ?
                """,
                (
                    temp_logical_path,
                    time.time(),
                    user_id,
                    writer_id,
                    source_key_by_path[old_path],
                ),
            )
            if self._move_search_document(
                user_id, old_path, temp_logical_path, source_updated_at=time.time()
            ):
                self._bump_search_revision()
        for operation in operations:
            entry = entries_by_source[operation.source_key]
            path = _normalize_path(operation.path)
            if entry.path != path:
                source = temp_locations.get(entry.path, (None, ""))[0]
                source = source or self._tree_path(
                    user_id,
                    entry.path,
                )
                target = self._tree_path(user_id, path)
                if source.exists():
                    self._rename_tree_file(
                        user_id,
                        source,
                        target,
                        entry.path,
                        undo_stack,
                        cleanup_stack,
                    )
                current_locations[entry.path] = target
            self.connection.execute(
                """
                UPDATE entries
                SET path = ?, source_version = ?, updated_at = ?
                WHERE user_id = ? AND writer_id = ? AND source_key = ?
                """,
                (
                    path,
                    operation.source_version,
                    time.time(),
                    user_id,
                    writer_id,
                    operation.source_key,
                ),
            )
            search_source = temp_locations.get(entry.path, (None, entry.path))[1]
            if self._move_search_document(
                user_id, search_source, path, source_updated_at=time.time()
            ):
                self._bump_search_revision()

    def _validated_move_entry(
        self,
        user_id: str,
        writer_id: str,
        operation: MoveOperation,
    ) -> Entry:
        path = _normalize_path(operation.path)
        self._require_authorized_path(user_id, writer_id, path)
        existing = self._entry_by_source_key(user_id, writer_id, operation.source_key)
        if existing is None:
            raise KeyError(f"unknown source_key: {operation.source_key}")
        self._require_authorized_path(user_id, writer_id, existing.path)
        if existing.content_hash != operation.expected_content_hash:
            raise ContentHashMismatchError(
                f"source {operation.source_key} has {existing.content_hash}, "
                f"expected {operation.expected_content_hash}"
            )
        return existing

    def _break_move_cycles(
        self,
        user_id: str,
        destinations: dict[str, str],
        current_locations: dict[str, Path],
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> dict[str, tuple[Path, str]]:
        temp_locations: dict[str, tuple[Path, str]] = {}
        for cycle in _move_cycles(destinations):
            source_path = destinations[cycle[0]]
            source = current_locations[source_path]
            if not source.exists():
                continue
            temp = self._undo_path("cycle")
            temp_logical_path = f"_ctxfs_cycle/{uuid.uuid4()}"
            self._rename_tree_file(
                user_id,
                source,
                temp,
                source_path,
                undo_stack,
                cleanup_stack,
            )
            temp_locations[source_path] = (temp, temp_logical_path)
            current_locations[source_path] = temp
        return temp_locations

    def _delete(
        self,
        user_id: str,
        writer_id: str,
        operation: DeleteOperation,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        existing = self._entry_by_source_key(user_id, writer_id, operation.source_key)
        if existing is None:
            return
        self._require_authorized_path(user_id, writer_id, existing.path)
        self._remove_tree_entry(user_id, existing.path, undo_stack, cleanup_stack)
        self.connection.execute(
            """
            DELETE FROM entries
            WHERE user_id = ? AND writer_id = ? AND source_key = ?
            """,
            (user_id, writer_id, operation.source_key),
        )
        if self._delete_search_document(user_id, existing.path):
            self._bump_search_revision()

    def _insert_search_document(
        self,
        user_id: str,
        path: str,
        content_hash: str,
        text: str,
        source_updated_at: float,
        *,
        update_counts: bool = True,
    ) -> int:
        indexed_at = time.time()
        cursor = self.connection.execute(
            """
            INSERT INTO search_index_entries(
                user_id, path, content_hash, source_updated_at, indexed_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, path, content_hash, source_updated_at, indexed_at),
        )
        rowid = cursor.lastrowid
        self.connection.execute(
            "INSERT INTO search_index(rowid, title, content) VALUES (?, ?, ?)",
            (rowid, _search_title(text, path), text),
        )
        if update_counts:
            self._adjust_search_prefix_counts(user_id, path, 1)
        return rowid

    def _sync_search_document(
        self,
        user_id: str,
        *,
        old_path: str | None,
        path: str,
        content_hash: str,
        text: str,
        source_updated_at: float,
    ) -> bool:
        existing = self.connection.execute(
            "SELECT * FROM search_index_entries WHERE user_id = ? AND path = ?",
            (user_id, old_path or path),
        ).fetchone()
        if existing is not None and existing["content_hash"] == content_hash:
            changed = existing["path"] != path
            self.connection.execute(
                """
                UPDATE search_index_entries
                SET path = ?, source_updated_at = ?
                WHERE rowid = ?
                """,
                (path, source_updated_at, existing["rowid"]),
            )
            if changed:
                self._adjust_search_prefix_counts(user_id, existing["path"], -1)
                self._adjust_search_prefix_counts(user_id, path, 1)
            return changed
        if existing is not None:
            self.connection.execute(
                "DELETE FROM search_index WHERE rowid = ?", (existing["rowid"],)
            )
            self.connection.execute(
                "DELETE FROM search_index_entries WHERE rowid = ?",
                (existing["rowid"],),
            )
        self._insert_search_document(
            user_id,
            path,
            content_hash,
            text,
            source_updated_at,
            update_counts=existing is None,
        )
        return True

    def _move_search_document(
        self,
        user_id: str,
        old_path: str,
        path: str,
        *,
        source_updated_at: float,
    ) -> bool:
        if old_path == path:
            return False
        cursor = self.connection.execute(
            """
            UPDATE search_index_entries SET path = ?, source_updated_at = ?
            WHERE user_id = ? AND path = ?
            """,
            (path, source_updated_at, user_id, old_path),
        )
        if cursor.rowcount == 1:
            self._adjust_search_prefix_counts(user_id, old_path, -1)
            self._adjust_search_prefix_counts(user_id, path, 1)
        return cursor.rowcount == 1

    def _delete_search_document(self, user_id: str, path: str) -> bool:
        existing = self.connection.execute(
            "SELECT rowid FROM search_index_entries WHERE user_id = ? AND path = ?",
            (user_id, path),
        ).fetchone()
        if existing is None:
            return False
        self.connection.execute(
            "DELETE FROM search_index WHERE rowid = ?", (existing["rowid"],)
        )
        self.connection.execute(
            "DELETE FROM search_index_entries WHERE rowid = ?", (existing["rowid"],)
        )
        self._adjust_search_prefix_counts(user_id, path, -1)
        return True

    def _adjust_search_prefix_counts(
        self, user_id: str, path: str, delta: int
    ) -> None:
        for prefix in _search_directory_prefixes(path):
            cursor = self.connection.execute(
                """
                UPDATE search_index_prefix_counts
                SET index_entry_count = index_entry_count + ?,
                    catalog_entry_count = catalog_entry_count + ?
                WHERE user_id = ? AND prefix = ?
                """,
                (delta, delta, user_id, prefix),
            )
            if cursor.rowcount == 0:
                if delta < 0:
                    raise RuntimeError(
                        f"missing search prefix count for {user_id}:{prefix}"
                    )
                self.connection.execute(
                    """
                    INSERT INTO search_index_prefix_counts(
                        user_id, prefix, index_entry_count, catalog_entry_count
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (user_id, prefix, delta, delta),
                )
        self.connection.execute(
            """
            DELETE FROM search_index_prefix_counts
            WHERE user_id = ? AND index_entry_count = 0 AND catalog_entry_count = 0
            """,
            (user_id,),
        )

    def _bump_search_revision(self) -> None:
        self.connection.execute(
            """
            UPDATE search_index_state
            SET revision = revision + 1, updated_at = ? WHERE id = 1
            """,
            (time.time(),),
        )

    def _decision(
        self,
        user_id: str,
        writer_id: str,
        operation: DecisionOperation,
    ) -> None:
        path = _normalize_path(operation.path) if operation.path else None
        if path is not None:
            self._require_authorized_path(user_id, writer_id, path)
        now = time.time()
        existing = self.connection.execute(
            """
            SELECT created_at FROM decisions
            WHERE user_id = ? AND writer_id = ? AND source_key = ?
            """,
            (user_id, writer_id, operation.source_key),
        ).fetchone()
        self.connection.execute(
            """
            INSERT INTO decisions(
                user_id, writer_id, source_key, source_version, path, state,
                failure_code, failure_message, retry_after_seconds, created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, writer_id, source_key) DO UPDATE SET
                source_version = excluded.source_version,
                path = excluded.path,
                state = excluded.state,
                failure_code = excluded.failure_code,
                failure_message = excluded.failure_message,
                retry_after_seconds = excluded.retry_after_seconds,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                writer_id,
                operation.source_key,
                operation.source_version,
                path,
                operation.state.value,
                operation.failure_code,
                operation.failure_message,
                operation.retry_after_seconds,
                existing["created_at"] if existing is not None else now,
                now,
            ),
        )

    def _require_entry(self, user_id: str, path: str) -> Entry:
        entry = self.stat(user_id, path)
        if entry is None:
            raise FileNotFoundError(_normalize_path(path))
        return entry

    def _entry_by_source_key(
        self,
        user_id: str,
        writer_id: str,
        source_key: str,
    ) -> Entry | None:
        row = self.connection.execute(
            """
            SELECT * FROM entries
            WHERE user_id = ? AND writer_id = ? AND source_key = ?
            """,
            (user_id, writer_id, source_key),
        ).fetchone()
        return None if row is None else _entry_from_row(row)

    def _preflight_submission(
        self,
        user_id: str,
        writer_id: str,
        operations: list[CtxfsOperation],
    ) -> None:
        paths_by_source, sources_by_path = self._source_path_maps(user_id)
        moving_identities = {
            (writer_id, operation.source_key)
            for operation in operations
            if operation.kind == OperationKind.MOVE
        }
        identity = (writer_id, "")
        for operation in operations:
            if operation.kind == OperationKind.PUT:
                path = _normalize_path(operation.path)
                self._require_authorized_path(user_id, writer_id, path)
                identity = (writer_id, operation.source_key)
                self._require_unoccupied_path(path, identity, sources_by_path)
                old_path = paths_by_source.get(identity)
                if old_path is not None and old_path != path:
                    sources_by_path.pop(old_path, None)
                paths_by_source[identity] = path
                sources_by_path[path] = identity
            elif operation.kind == OperationKind.MOVE:
                path = _normalize_path(operation.path)
                self._require_authorized_path(user_id, writer_id, path)
                identity = (writer_id, operation.source_key)
                old_path = paths_by_source.get(identity)
                if old_path is None:
                    raise KeyError(f"unknown source_key: {operation.source_key}")
                self._require_authorized_path(user_id, writer_id, old_path)
                occupant = sources_by_path.get(path)
                if (
                    occupant is not None
                    and occupant != identity
                    and occupant not in moving_identities
                ):
                    self._require_unoccupied_path(path, identity, sources_by_path)
                if old_path != path:
                    sources_by_path.pop(old_path, None)
                    paths_by_source[identity] = path
                    sources_by_path[path] = identity
            elif operation.kind == OperationKind.DELETE:
                identity = (writer_id, operation.source_key)
                old_path = paths_by_source.get(identity)
                if old_path is None:
                    continue
                self._require_authorized_path(user_id, writer_id, old_path)
                paths_by_source.pop(identity, None)
                sources_by_path.pop(old_path, None)
            elif operation.kind == OperationKind.DECISION:
                if operation.path is not None:
                    self._require_authorized_path(
                        user_id,
                        writer_id,
                        _normalize_path(operation.path),
                    )
            else:
                raise ValueError(f"unsupported operation: {operation.kind}")

    def _reject_duplicate_move_sources(
        self,
        writer_id: str,
        operations: list[CtxfsOperation],
    ) -> None:
        seen: set[SourceIdentity] = set()
        for operation in operations:
            if operation.kind != OperationKind.MOVE:
                continue
            identity = (writer_id, operation.source_key)
            if identity in seen:
                raise ValueError("duplicate move source_key in submission")
            seen.add(identity)

    def _ordered_operations(
        self,
        user_id: str,
        writer_id: str,
        operations: list[CtxfsOperation],
    ) -> list[CtxfsOperation]:
        deletes = [
            operation
            for operation in operations
            if operation.kind == OperationKind.DELETE
        ]
        moves = [
            operation
            for operation in operations
            if operation.kind == OperationKind.MOVE
        ]
        puts = [
            operation for operation in operations if operation.kind == OperationKind.PUT
        ]
        decisions = [
            operation
            for operation in operations
            if operation.kind == OperationKind.DECISION
        ]
        if len(moves) < 2:
            return [*deletes, *moves, *puts, *decisions]
        paths_by_source, _ = self._source_path_maps(user_id)
        move_by_source_path: dict[str, MoveOperation] = {}
        for move in moves:
            source_path = paths_by_source.get((writer_id, move.source_key))
            if source_path is not None:
                move_by_source_path[source_path] = move

        ordered_moves: list[MoveOperation] = []
        temporary: set[str] = set()
        permanent: set[str] = set()

        def visit(move: MoveOperation) -> None:
            if move.source_key in permanent:
                return
            if move.source_key in temporary:
                return
            temporary.add(move.source_key)
            destination = _normalize_path(move.path)
            dependency = move_by_source_path.get(destination)
            if dependency is not None and dependency.source_key != move.source_key:
                visit(dependency)
            temporary.remove(move.source_key)
            permanent.add(move.source_key)
            ordered_moves.append(move)

        for move in moves:
            visit(move)

        return [*deletes, *ordered_moves, *puts, *decisions]

    def _source_path_maps(
        self,
        user_id: str,
    ) -> tuple[dict[SourceIdentity, str], dict[str, SourceIdentity]]:
        rows = self.connection.execute(
            "SELECT writer_id, source_key, path FROM entries WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        paths_by_source: dict[SourceIdentity, str] = {}
        sources_by_path: dict[str, SourceIdentity] = {}
        for row in rows:
            identity = (row["writer_id"], row["source_key"])
            paths_by_source[identity] = row["path"]
            sources_by_path[row["path"]] = identity
        return paths_by_source, sources_by_path

    def _require_unoccupied_path(
        self,
        path: str,
        identity: SourceIdentity,
        sources_by_path: dict[str, SourceIdentity],
    ) -> None:
        occupant = sources_by_path.get(path)
        if occupant is None or occupant == identity:
            return
        raise FileExistsError(
            f"path {path} is already occupied by writer {occupant[0]} "
            f"source_key {occupant[1]}"
        )

    def _entries_under_prefix(self, user_id: str, prefix: str) -> list[Entry]:
        rows = self.connection.execute(
            "SELECT * FROM entries WHERE user_id = ? ORDER BY path",
            (user_id,),
        ).fetchall()
        return [
            _entry_from_row(row)
            for row in rows
            if not prefix or _path_is_within_prefix(row["path"], prefix)
        ]

    def _iter_entries_under_prefix(self, user_id: str, prefix: str):
        rows = self.connection.execute(
            "SELECT * FROM entries WHERE user_id = ? ORDER BY path",
            (user_id,),
        )
        for row in rows:
            if not prefix or _path_is_within_prefix(row["path"], prefix):
                yield _entry_from_row(row)

    def _decision_state_counts(
        self,
        user_id: str,
        writer_id: str,
        *,
        prefix: str | None,
    ) -> dict[DecisionState, int]:
        if prefix:
            rows = self.connection.execute(
                """
                SELECT state, COUNT(*) AS count
                FROM decisions
                WHERE user_id = ? AND writer_id = ? AND path IS NOT NULL
                  AND (path = ? OR path LIKE ?)
                GROUP BY state
                """,
                (user_id, writer_id, prefix, f"{prefix}/%"),
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT state, COUNT(*) AS count
                FROM decisions
                WHERE user_id = ? AND writer_id = ?
                GROUP BY state
                """,
                (user_id, writer_id),
            ).fetchall()
        return {DecisionState(row["state"]): row["count"] for row in rows}

    def _require_authorized_path(
        self,
        user_id: str,
        writer_id: str,
        path: str,
    ) -> None:
        rows = self.connection.execute(
            """
            SELECT prefix FROM writer_prefixes
            WHERE user_id = ? AND writer_id = ?
            """,
            (user_id, writer_id),
        ).fetchall()
        if any(_path_is_within_prefix(path, row["prefix"]) for row in rows):
            return
        raise PrefixAuthorizationError(
            f"writer {writer_id} is not authorized for path {path}"
        )

    def _user_root(self, user_id: str) -> Path:
        return self.tree_root / _disk_name(user_id)

    def _tree_path(self, user_id: str, path: str) -> Path:
        return self._user_root(user_id).joinpath(
            *(_tree_component_name(part) for part in PurePosixPath(path).parts)
        )

    def _object_path(self, user_id: str, object_id: str) -> Path:
        return self.objects_root / _disk_name(user_id) / object_id

    def _disk_files_under_prefix(
        self,
        user_id: str,
        prefix: str,
    ) -> list[tuple[str, Path]]:
        root = self._user_root(user_id)
        if not root.exists():
            return []
        start = self._tree_path(user_id, prefix) if prefix else root
        if not start.exists():
            return []
        candidates = [start] if start.is_file() else sorted(start.rglob("*"))
        files: list[tuple[str, Path]] = []
        for candidate in candidates:
            if not candidate.is_file():
                continue
            logical_path = _logical_tree_path(root, candidate)
            if logical_path is None:
                continue
            if prefix and not _path_is_within_prefix(logical_path, prefix):
                continue
            files.append((logical_path, candidate))
        return files

    def _iter_disk_files_under_prefix(
        self,
        user_id: str,
        prefix: str,
        deadline: float,
    ):
        root = self._user_root(user_id)
        start = self._tree_path(user_id, prefix) if prefix else root
        if not start.exists():
            return
        if start.is_file():
            candidates = iter((start,))
        else:
            candidates = (
                candidate
                for directory, directories, filenames in os.walk(start)
                for candidate in _sorted_walk_paths(
                    Path(directory), directories, filenames
                )
            )
        for candidate in candidates:
            if not candidate.is_file():
                continue
            logical_path = _logical_tree_path(root, candidate)
            if logical_path is None:
                continue
            if prefix and not _path_is_within_prefix(logical_path, prefix):
                continue
            if time.monotonic() >= deadline:
                yield logical_path, None
                return
            yield logical_path, candidate

    def _replace_tree_entry(
        self,
        user_id: str,
        path: str,
        object_path: Path,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        target = self._tree_path(user_id, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._undo_path("replace")
        backup = self._backup_tree_entry(target)
        try:
            os.link(object_path, tmp)
            os.replace(tmp, target)
        except Exception:
            _unlink_if_exists(tmp)
            _unlink_if_exists(backup)
            raise
        undo_stack.append(
            lambda target=target, backup=backup: self._undo_replace_tree_entry(
                user_id,
                target,
                backup,
            )
        )
        cleanup_stack.append(lambda backup=backup: _unlink_if_exists(backup))

    def _rename_tree_entry(
        self,
        user_id: str,
        old_path: str,
        new_path: str,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        source = self._tree_path(user_id, old_path)
        target = self._tree_path(user_id, new_path)
        self._rename_tree_file(
            user_id,
            source,
            target,
            old_path,
            undo_stack,
            cleanup_stack,
        )

    def _rename_tree_file(
        self,
        user_id: str,
        source: Path,
        target: Path,
        missing_path: str,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        if not source.exists():
            raise FileNotFoundError(missing_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = self._backup_tree_entry(target)
        try:
            os.replace(source, target)
        except Exception:
            _unlink_if_exists(backup)
            raise
        _remove_empty_parents(source.parent, self._user_root(user_id))
        undo_stack.append(
            lambda source=source, target=target, backup=backup: (
                self._undo_rename_tree_entry(user_id, source, target, backup)
            )
        )
        cleanup_stack.append(lambda backup=backup: _unlink_if_exists(backup))

    def _remove_tree_entry(
        self,
        user_id: str,
        path: str,
        undo_stack: list[FilesystemCallback],
        cleanup_stack: list[FilesystemCallback],
    ) -> None:
        target = self._tree_path(user_id, path)
        backup = self._backup_tree_entry(target)
        try:
            target.unlink()
        except FileNotFoundError:
            _unlink_if_exists(backup)
            return
        _remove_empty_parents(target.parent, self._user_root(user_id))
        undo_stack.append(
            lambda target=target, backup=backup: self._undo_remove_tree_entry(
                target,
                backup,
            )
        )
        cleanup_stack.append(lambda backup=backup: _unlink_if_exists(backup))

    def _remove_object_entry(self, user_id: str, object_path: Path) -> None:
        _unlink_if_exists(object_path)
        _remove_empty_parents(
            object_path.parent, self.objects_root / _disk_name(user_id)
        )

    def _backup_tree_entry(self, target: Path) -> Path | None:
        if not target.exists():
            return None
        backup = self._undo_path("backup")
        os.link(target, backup)
        return backup

    def _undo_path(self, prefix: str) -> Path:
        self.undo_root.mkdir(parents=True, exist_ok=True)
        return self.undo_root / f"{prefix}-{uuid.uuid4()}"

    def _undo_replace_tree_entry(
        self,
        user_id: str,
        target: Path,
        backup: Path | None,
    ) -> None:
        if backup is None:
            _unlink_if_exists(target)
            _remove_empty_parents(target.parent, self._user_root(user_id))
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(backup, target)

    def _undo_rename_tree_entry(
        self,
        user_id: str,
        source: Path,
        target: Path,
        backup: Path | None,
    ) -> None:
        source.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            os.replace(target, source)
        if backup is None:
            _remove_empty_parents(target.parent, self._user_root(user_id))
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(backup, target)

    def _undo_remove_tree_entry(self, target: Path, backup: Path | None) -> None:
        if backup is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(backup, target)

    def _migrate_entries_table(self) -> None:
        if not _table_exists(self.connection, "entries"):
            self._create_entries_table()
            return
        columns = _table_columns(self.connection, "entries")
        if "writer_id" in columns and _has_scoped_source_key_index(self.connection):
            return

        legacy_table = f"entries_legacy_{uuid.uuid4().hex}"
        self.connection.execute(f"ALTER TABLE entries RENAME TO {legacy_table}")
        self._create_entries_table()
        legacy_columns = _table_columns(self.connection, legacy_table)
        writer_expr = (
            "writer_id"
            if "writer_id" in legacy_columns
            else """
                COALESCE(
                    (
                        SELECT writer_prefixes.writer_id
                        FROM writer_prefixes
                        WHERE writer_prefixes.user_id = legacy.user_id
                          AND (
                              legacy.path = writer_prefixes.prefix
                              OR legacy.path LIKE writer_prefixes.prefix || '/%'
                          )
                        ORDER BY length(writer_prefixes.prefix) DESC
                        LIMIT 1
                    ),
                    '__legacy__'
                )
            """
        )
        self.connection.execute(
            f"""
            INSERT INTO entries(
                user_id, writer_id, path, source_key, source_version, doc_class,
                file_format, content_hash, size_bytes, line_count, object_id,
                provenance, created_at, updated_at
            )
            SELECT
                user_id,
                {writer_expr},
                path,
                source_key,
                source_version,
                doc_class,
                file_format,
                content_hash,
                size_bytes,
                line_count,
                object_id,
                provenance,
                created_at,
                updated_at
            FROM {legacy_table} AS legacy
            """
        )
        self.connection.execute(f"DROP TABLE {legacy_table}")

    def _create_entries_table(self) -> None:
        self.connection.execute(
            """
            CREATE TABLE entries (
                user_id TEXT NOT NULL,
                writer_id TEXT NOT NULL,
                path TEXT NOT NULL,
                source_key TEXT NOT NULL,
                source_version TEXT NOT NULL,
                doc_class TEXT NOT NULL,
                file_format TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                line_count INTEGER NOT NULL,
                object_id TEXT NOT NULL,
                provenance TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(user_id, path),
                UNIQUE(user_id, writer_id, source_key)
            )
            """
        )


def _entry_from_row(row: sqlite3.Row) -> Entry:
    return Entry(
        path=row["path"],
        source_key=row["source_key"],
        source_version=row["source_version"],
        doc_class=row["doc_class"],
        file_format=row["file_format"],
        content_hash=row["content_hash"],
        size_bytes=row["size_bytes"],
        line_count=row["line_count"],
        object_id=row["object_id"],
        provenance=Provenance.model_validate_json(row["provenance"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _search_tokenize(value: str) -> list[str]:
    expanded = unicodedata.normalize("NFKC", value)
    expanded = _SEARCH_ACRONYM_BOUNDARY_RE.sub(r"\1 \2", expanded)
    expanded = _SEARCH_IDENTIFIER_BOUNDARY_RE.sub(r"\1 \2", expanded)
    expanded = _SEARCH_LETTER_DIGIT_BOUNDARY_RE.sub(r"\1 \2", expanded)
    expanded = _SEARCH_DIGIT_LETTER_BOUNDARY_RE.sub(r"\1 \2", expanded)
    return [token.casefold() for token in _SEARCH_TOKEN_RE.findall(expanded)]


def _search_question_terms(value: str, *, limit: int = 32) -> list[str]:
    terms: list[str] = []
    for term in _search_tokenize(value):
        if len(term) < 3 or term in _SEARCH_STOP_WORDS or term in terms:
            continue
        terms.append(term)
    ranked = sorted(enumerate(terms), key=lambda item: (-len(item[1]), item[0]))
    return [term for _, term in ranked[:limit]]


def _search_title(text: str, path: str) -> str:
    for line in text.splitlines():
        title = line.strip().lstrip("#").strip()
        if title:
            return title[:512]
    return PurePosixPath(path).name[:512]


def _search_rerank(
    *,
    base_score: float,
    title: str,
    text: str,
    selected_terms: list[str],
    query: str,
) -> tuple[float, list[str]]:
    """Blend BM25 with coverage, title, and phrase evidence over a bounded pool."""
    if not selected_terms:
        return base_score, []
    body_token_list = _search_tokenize(text)
    body_tokens = set(body_token_list)
    body_pairs = set(zip(body_token_list, body_token_list[1:]))
    title_tokens = set(_search_tokenize(title))
    selected = [term.casefold() for term in selected_terms]
    matched_terms = [term for term in selected_terms if term.casefold() in body_tokens]
    matched = len(matched_terms)
    title_matched = sum(term in title_tokens for term in selected)
    query_order = [
        term
        for term in _search_tokenize(query)
        if term in selected and term not in _SEARCH_STOP_WORDS
    ]
    adjacent_pairs = sum(
        (left, right) in body_pairs
        for left, right in zip(query_order, query_order[1:])
        if left != right
    )
    score = (
        base_score
        + 10.0 * matched / len(selected)
        + 12.0 * title_matched / len(selected)
        + min(adjacent_pairs, 4) * 2.0
    )
    return score, matched_terms


def _search_rerank_score(
    *,
    base_score: float,
    title: str,
    text: str,
    selected_terms: list[str],
    query: str,
) -> float:
    score, _ = _search_rerank(
        base_score=base_score,
        title=title,
        text=text,
        selected_terms=selected_terms,
        query=query,
    )
    return score


def _search_porter_stems(
    connection: sqlite3.Connection, terms: list[str]
) -> list[str]:
    if not terms:
        return []
    connection.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_query_fts "
        "USING fts5(term, tokenize='porter unicode61')"
    )
    connection.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_query_vocab "
        "USING fts5vocab(search_query_fts, 'instance')"
    )
    connection.execute("DELETE FROM temp.search_query_fts")
    connection.executemany(
        "INSERT INTO temp.search_query_fts(rowid, term) VALUES (?, ?)",
        enumerate(terms, 1),
    )
    by_row = {
        row["doc"]: row["term"]
        for row in connection.execute("SELECT term, doc FROM temp.search_query_vocab")
    }
    return [by_row[index] for index in range(1, len(terms) + 1)]


def _search_scope_sql(
    user_id: str, prefix: str, *, alias: str = "e"
) -> tuple[str, tuple[object, ...]]:
    if not prefix:
        return f"{alias}.user_id = ?", (user_id,)
    return (
        f"{alias}.user_id = ? AND "
        f"({alias}.path = ? OR "
        f"({alias}.path >= ? || '/' AND {alias}.path < ? || '0'))",
        (user_id, prefix, prefix, prefix),
    )


def _search_directory_prefixes(path: str) -> list[str]:
    parts = PurePosixPath(path).parts
    return [""] + ["/".join(parts[:end]) for end in range(1, len(parts))]


def _bounded_search_excerpt(
    text: str, terms: list[str], max_bytes: int
) -> tuple[str, bool]:
    excerpt, truncated, _, _ = _bounded_search_excerpt_with_lines(
        text, terms, max_bytes
    )
    return excerpt, truncated


def _bounded_search_excerpt_with_lines(
    text: str, terms: list[str], max_bytes: int
) -> tuple[str, bool, int, int]:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False, 1, text.count("\n") + 1
    folded = raw.lower()
    center = next(
        (
            position
            for term in terms
            if (position := folded.find(term.encode("utf-8").lower())) >= 0
        ),
        0,
    )
    start = max(0, center - max_bytes // 3)
    end = min(len(raw), start + max_bytes)
    start = max(0, end - max_bytes)
    excerpt = raw[start:end].decode("utf-8", errors="ignore")
    start_line = raw[:start].count(b"\n") + 1
    end_line = raw[:end].count(b"\n") + 1
    return excerpt, True, start_line, end_line


def _normalize_path(path: str) -> str:
    if path == "" or path.startswith("/") or _has_control_character(path):
        raise ValueError(f"invalid ctxfs path: {path}")
    if path.startswith(tuple(f"{letter}:" for letter in _ASCII_LETTERS)):
        raise ValueError(f"invalid ctxfs path: {path}")
    raw_parts = path.split("/")
    if any(part in ("", ".", "..") for part in raw_parts):
        raise ValueError(f"invalid ctxfs path: {path}")
    raw = PurePosixPath(path)
    if raw.is_absolute():
        raise ValueError("ctxfs paths must be relative")
    parts = raw.parts
    if not parts or any(
        part in ("", ".", "..") or _has_control_character(part) for part in parts
    ):
        raise ValueError(f"invalid ctxfs path: {path}")
    return "/".join(parts)


def _has_control_character(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _validate_glob_pattern(pattern: str) -> tuple[str, ...]:
    if pattern == "" or pattern.endswith("/"):
        raise ValueError(f"invalid ctxfs glob pattern: {pattern}")
    if _has_unclosed_character_class(pattern):
        raise ValueError(f"invalid ctxfs glob pattern: {pattern}")
    parts = tuple(pattern.split("/"))
    if any(part == "" for part in parts):
        raise ValueError(f"invalid ctxfs glob pattern: {pattern}")
    if any("**" in part and part != "**" for part in parts):
        raise ValueError(f"invalid ctxfs glob pattern: {pattern}")
    return parts


def _has_unclosed_character_class(pattern: str) -> bool:
    in_class = False
    for character in pattern:
        if character == "[":
            in_class = True
        elif character == "]" and in_class:
            in_class = False
    return in_class


def _glob_matches(pattern_parts: tuple[str, ...], path_parts: tuple[str, ...]) -> bool:
    if not pattern_parts:
        return not path_parts
    head, *tail = pattern_parts
    tail_parts = tuple(tail)
    if head == "**":
        return any(
            _glob_matches(tail_parts, path_parts[index:])
            for index in range(len(path_parts) + 1)
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], head) and _glob_matches(
        tail_parts,
        path_parts[1:],
    )


def _move_cycles(destinations: dict[str, str]) -> list[list[str]]:
    cycles: list[list[str]] = []
    seen: set[str] = set()
    for start in destinations:
        if start in seen:
            continue
        path = start
        stack: list[str] = []
        stack_index: dict[str, int] = {}
        while path in destinations:
            if path in stack_index:
                cycles.append(stack[stack_index[path] :])
                break
            if path in seen:
                break
            stack_index[path] = len(stack)
            stack.append(path)
            path = destinations[path]
        seen.update(stack)
    return cycles


def _path_is_within_prefix(path: str, prefix: str) -> bool:
    normalized_path = _normalize_path(path)
    normalized_prefix = _normalize_path(prefix)
    return normalized_path == normalized_prefix or normalized_path.startswith(
        f"{normalized_prefix}/"
    )


def _prefixes_overlap(left: str, right: str) -> bool:
    return _path_is_within_prefix(left, right) or _path_is_within_prefix(right, left)


def _join_relative(prefix: str, name: str) -> str:
    return name if not prefix else f"{prefix}/{name}"


def _relative_parts(prefix: str, path: str) -> tuple[str, ...]:
    if not prefix:
        return PurePosixPath(path).parts
    if path == prefix:
        return ()
    if not path.startswith(f"{prefix}/"):
        return ()
    return PurePosixPath(path[len(prefix) + 1 :]).parts


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _normalize_text(text: str) -> str:
    if "\x00" in text:
        raise ValueError("ctxfs text must not contain NUL")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _truncate_utf8(data: bytes, max_bytes: int) -> bytes:
    limited = data[:max_bytes]
    while limited:
        try:
            limited.decode("utf-8")
        except UnicodeDecodeError:
            limited = limited[:-1]
            continue
        return limited
    return b""


def _line_count(text: str) -> int:
    if text == "":
        return 0
    return len(text.splitlines())


def _disk_name(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _tree_component_name(value: str) -> str:
    return f"p-{value.encode('utf-8').hex()}"


def _logical_tree_path(root: Path, path: Path) -> str | None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return None
    parts: list[str] = []
    for part in relative.parts:
        logical = _logical_component_name(part)
        if logical is None:
            return None
        parts.append(logical)
    return "/".join(parts)


def _logical_component_name(value: str) -> str | None:
    if not value.startswith("p-"):
        return None
    try:
        return bytes.fromhex(value.removeprefix("p-")).decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return None


def _disk_directory_entry(path: str, tree_path: Path) -> DirectoryEntry:
    data = tree_path.read_bytes()
    text = data.decode("utf-8", "replace")
    return DirectoryEntry(
        path=path,
        kind="file",
        size_bytes=len(data),
        line_count=_line_count(text),
    )


def _rg_command(pattern: str, path: Path) -> list[str]:
    return [
        "rg",
        "--json",
        "--no-follow",
        "--sort",
        "path",
        "--hidden",
        "--no-ignore",
        "--no-config",
        "--binary",
        "-e",
        pattern,
        "--",
        str(path),
    ]


def _grep_cursor_for_match(
    prefix: str,
    pattern_hash: str,
    match: GrepMatch,
    catalog_mismatch: bool = False,
    *,
    mode: str = "after_match",
) -> _GrepCursor:
    return _GrepCursor(
        prefix_hash=_sha256(prefix.encode()),
        pattern_hash=pattern_hash,
        path=_grep_relative_path(prefix, match.path),
        content_hash=match.content_hash,
        mode=mode,
        anchor=(match.line_number, match.match_start, match.match_end),
        catalog_mismatch=catalog_mismatch,
    )


def _grep_search_start_cursor(
    prefix_hash: str,
    pattern_hash: str,
    catalog_mismatch: bool = False,
) -> _GrepCursor:
    return _GrepCursor(
        prefix_hash=prefix_hash,
        pattern_hash=pattern_hash,
        path="",
        content_hash=None,
        mode="search_start",
        catalog_mismatch=catalog_mismatch,
    )


def _rg_event_path(event: dict[str, object]) -> str | None:
    if event.get("type") not in {"begin", "match", "end"}:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    path = data.get("path")
    if not isinstance(path, dict):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    text = path.get("text")
    if isinstance(text, str):
        return text
    encoded = path.get("bytes")
    if isinstance(encoded, str):
        try:
            return os.fsdecode(base64.b64decode(encoded, validate=True))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("ctxfs grep returned invalid JSON") from exc
    raise RuntimeError("ctxfs grep returned invalid JSON")


def _require_rg() -> None:
    executable = shutil.which("rg", path=os.environ.get("PATH", ""))
    if executable is None:
        raise RuntimeError(
            "ctxfs grep requires ripgrep (rg); install ripgrep and restart ctxd"
        )
    _validate_rg_version(executable)


@functools.lru_cache(maxsize=8)
def _validate_rg_version(executable: str) -> None:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        version_match = re.match(r"ripgrep (\d+)\.(\d+)\.(\d+)", completed.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("ctxfs could not validate the installed ripgrep") from exc
    if completed.returncode != 0 or version_match is None:
        raise RuntimeError("ctxfs could not validate the installed ripgrep")
    version = tuple(int(part) for part in version_match.groups())
    if version < RIPGREP_MIN_VERSION:
        required = ".".join(str(part) for part in RIPGREP_MIN_VERSION)
        installed = ".".join(str(part) for part in version)
        raise RuntimeError(
            f"ctxfs requires ripgrep {required} or newer; found {installed}"
        )


def _grep_timeout_page(
    matches: list[GrepMatch],
    cursor: _GrepCursor,
) -> GrepPage:
    return GrepPage(
        items=matches,
        complete=False,
        stopped_by="timeout",
        next_cursor=_encode_grep_cursor(cursor),
    )


def _sorted_walk_paths(directory: Path, directories: list[str], filenames: list[str]):
    directories.sort()
    for filename in sorted(filenames):
        yield directory / filename


def _grep_relative_path(prefix: str, path: str) -> str:
    if not prefix:
        return path
    if path == prefix:
        return ""
    marker = f"{prefix}/"
    if not path.startswith(marker):
        raise ValueError("ctxfs grep cursor path is outside its prefix")
    return path[len(marker) :]


def _grep_absolute_path(prefix: str, relative_path: str) -> str:
    if not prefix:
        return relative_path
    if not relative_path:
        return prefix
    return f"{prefix}/{relative_path}"


def _rg_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def _terminate_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _verified_grep_match(
    event: dict[str, object],
    snapshot: _GrepFileSnapshot,
    line_number_state: _RgLineNumberState | None = None,
    deadline: float = math.inf,
) -> GrepMatch | None:
    data = event.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    line_number = data.get("line_number")
    absolute_offset = data.get("absolute_offset")
    lines = data.get("lines")
    submatches = data.get("submatches")
    if (
        not isinstance(line_number, int)
        or isinstance(line_number, bool)
        or line_number <= 0
        or not isinstance(lines, dict)
        or not isinstance(submatches, list)
        or not submatches
        or not isinstance(submatches[0], dict)
    ):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    raw_line = _rg_line_bytes(lines)
    # Treat ripgrep's framing as opaque: only its byte offset can tie the
    # reported record back to the exact bytes retained in this snapshot.
    if (
        not isinstance(absolute_offset, int)
        or isinstance(absolute_offset, bool)
        or absolute_offset < 0
        or absolute_offset > len(snapshot.data)
        or len(raw_line) > len(snapshot.data) - absolute_offset
    ):
        return None
    verified_line_length = _rg_verified_line_length(
        snapshot.data, absolute_offset, raw_line
    )
    if verified_line_length is None or not _rg_line_number_matches(
        snapshot.data,
        absolute_offset,
        line_number,
        line_number_state or _RgLineNumberState(snapshot.data),
        deadline,
    ):
        return None
    start = submatches[0].get("start")
    end = submatches[0].get("end")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or not 0 <= start <= end <= len(raw_line)
    ):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    if end > verified_line_length:
        return None
    return GrepMatch(
        path=snapshot.logical_path,
        line_number=line_number,
        line=raw_line.decode("utf-8", "replace").rstrip("\r\n"),
        match_start=len(raw_line[:start].decode("utf-8", "replace")),
        match_end=len(raw_line[:end].decode("utf-8", "replace")),
        content_hash=snapshot.content_hash,
    )


def _rg_line_bytes(lines: dict[str, object]) -> bytes:
    text = lines.get("text")
    if isinstance(text, str):
        return text.encode("utf-8")
    encoded = lines.get("bytes")
    if not isinstance(encoded, str):
        raise RuntimeError("ctxfs grep returned invalid JSON")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise RuntimeError("ctxfs grep returned invalid JSON") from exc


def _rg_verified_line_length(
    data: bytes, absolute_offset: int, raw_line: bytes
) -> int | None:
    if data.startswith(raw_line, absolute_offset):
        return len(raw_line)
    if (
        raw_line.endswith(b"\n")
        and data.startswith(raw_line[:-1], absolute_offset)
        and data[absolute_offset + len(raw_line) - 1] == 0
    ):
        # Some ripgrep/operand combinations render the terminating NUL record
        # boundary as LF in JSON. Only that final framing byte is synthetic.
        return len(raw_line) - 1
    return None


def _rg_line_number_matches(
    data: bytes,
    absolute_offset: int,
    line_number: int,
    state: _RgLineNumberState,
    deadline: float,
) -> bool:
    if (
        state.data is not data
        or absolute_offset < state.offset
        or absolute_offset > len(data)
    ):
        return False
    if absolute_offset and data[absolute_offset - 1] not in b"\n\x00":
        return False
    _advance_rg_line_number_state(state, absolute_offset, deadline)
    lf_line_number = state.lf_count + 1
    # ripgrep --binary releases differ on whether a NUL record boundary also
    # advances line_number. Accept either convention, but never trust a line
    # number that cannot describe this offset in the captured bytes.
    return line_number in {
        lf_line_number,
        lf_line_number + state.nul_count,
    }


def _advance_rg_line_number_state(
    state: _RgLineNumberState, absolute_offset: int, deadline: float
) -> None:
    while state.offset < absolute_offset:
        if time.monotonic() >= deadline:
            raise TimeoutError
        end = min(state.offset + GREP_JSON_CHUNK_BYTES, absolute_offset)
        state.lf_count += state.data.count(b"\n", state.offset, end)
        state.nul_count += state.data.count(b"\x00", state.offset, end)
        state.offset = end
    if time.monotonic() >= deadline:
        raise TimeoutError


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _path_identity_from_stat(value: os.stat_result) -> str:
    return (
        f"stat:{value.st_dev}:{value.st_ino}:{value.st_size}:"
        f"{value.st_mtime_ns}:{value.st_ctime_ns}"
    )


def _log_grep_diagnostics(
    page: GrepPage,
    scan_seconds: float,
    enrichment_seconds: float,
    matched_file_count: int,
) -> None:
    logger.debug(
        "ctxfs grep completed",
        extra={
            "ctxfs_grep_scan_seconds": scan_seconds,
            "ctxfs_grep_enrichment_seconds": enrichment_seconds,
            "ctxfs_grep_matched_file_count": matched_file_count,
            "ctxfs_grep_returned_match_count": len(page.items),
            "ctxfs_grep_stopped_by": page.stopped_by,
        },
    )


def _rollback_filesystem(
    undo_stack: list[FilesystemCallback],
) -> RuntimeError | None:
    errors: list[Exception] = []
    for undo in reversed(undo_stack):
        try:
            undo()
        except Exception as exc:
            errors.append(exc)
    if not errors:
        return None
    rollback_error = RuntimeError("failed to roll back ctxfs filesystem mutation")
    rollback_error.__cause__ = errors[0]
    return rollback_error


def _cleanup_filesystem(cleanup_stack: list[FilesystemCallback]) -> None:
    for cleanup in cleanup_stack:
        try:
            cleanup()
        except Exception:
            logger.warning("failed to clean up ctxfs filesystem journal", exc_info=True)


def _unlink_if_exists(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _catalog_text(value: str, field: str, maximum: int) -> str:
    clean = value.strip()
    if not clean:
        raise ValueError(f"{field} must be non-empty")
    if len(clean) > maximum:
        raise ValueError(f"{field} must be at most {maximum} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in clean):
        raise ValueError(f"{field} cannot contain control characters")
    return clean


def _optional_catalog_text(value: str | None, field: str, maximum: int) -> str | None:
    if value is None:
        return None
    return _catalog_text(value, field, maximum)


def _optional_description(value: str | None) -> str | None:
    if value is None:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("description cannot contain control characters")
    clean = value.strip()
    if len(clean) > 1024:
        raise ValueError("description must be at most 1024 characters")
    return clean


def _catalog_key(name: str, *, fallback: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    normalized = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return (normalized or fallback)[:63].rstrip("-")


def _suffixed_key(base: str, suffix: int) -> str:
    if suffix == 1:
        return base
    ending = f"-{suffix}"
    return f"{base[: 63 - len(ending)].rstrip('-')}{ending}"


def _machine_from_row(row: sqlite3.Row) -> Machine:
    return Machine(
        machine_id=row["machine_id"],
        machine_key=row["machine_key"],
        name=row["name"],
        description=row["description"],
        state=MachineState(row["state"]),
        platform=row["platform"],
        ctxd_version=row["ctxd_version"],
        credential_key_id=row["credential_key_id"],
        registered_at=row["registered_at"],
    )


def _folder_from_row(row: sqlite3.Row) -> TrackedFolder:
    return TrackedFolder(
        folder_id=row["folder_id"],
        machine_id=row["machine_id"],
        folder_key=row["folder_key"],
        name=row["name"],
        description=row["description"],
        state=FolderState(row["state"]),
        local_registration_id=row["local_registration_id"],
        registered_at=row["registered_at"],
    )


def _replay_machine(
    row: sqlite3.Row,
    requested: tuple[str, str | None, str | None, str | None],
) -> Machine:
    stored = (
        row["registration_name"],
        row["registration_description"],
        row["registration_platform"],
        row["registration_ctxd_version"],
    )
    if stored != requested:
        raise CatalogConflictError(
            "local_registration_id is already registered with different machine metadata"
        )
    return _machine_from_row(row)


def _replay_folder(
    row: sqlite3.Row,
    requested: tuple[str, str | None],
) -> TrackedFolder:
    stored = (row["registration_name"], row["registration_description"])
    if stored != requested:
        raise CatalogConflictError(
            "local_registration_id is already registered with different folder metadata"
        )
    return _folder_from_row(row)


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = ?
        """,
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def _has_scoped_source_key_index(connection: sqlite3.Connection) -> bool:
    for index in connection.execute("PRAGMA index_list(entries)").fetchall():
        if not index["unique"]:
            continue
        columns = [
            row["name"]
            for row in connection.execute(f"PRAGMA index_info({index['name']})")
        ]
        if columns == ["user_id", "writer_id", "source_key"]:
            return True
    return False


def _remove_empty_parents(path: Path, stop_at: Path) -> None:
    stop_at = stop_at.resolve()
    current = path
    while True:
        try:
            current.resolve().relative_to(stop_at)
        except ValueError:
            return
        if current.resolve() == stop_at:
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent
