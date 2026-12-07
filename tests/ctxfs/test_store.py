from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import ctxfs.store as store_module
from ctxfs import (
    CatalogBindingConflictError,
    CatalogConflictError,
    ContentHashMismatchError,
    CtxfsStore,
    DecisionOperation,
    DecisionState,
    DeleteOperation,
    DocClass,
    FolderState,
    MachineState,
    MoveOperation,
    PrefixAuthorizationError,
    Provenance,
    PutOperation,
    SubmissionState,
)
from ctxfs.store import GREP_MAX_JSON_RECORD_BYTES


def test_search_planner_uses_validated_term_and_candidate_budgets() -> None:
    assert store_module.SEARCH_TERM_LIMIT == 16
    assert store_module.SEARCH_RERANK_CANDIDATE_LIMIT == 250


def _put(path: str, source_key: str, text: str) -> PutOperation:
    return PutOperation(
        path=path,
        source_key=source_key,
        source_version="v1",
        doc_class=DocClass.EDITABLE,
        file_format="text/markdown",
        text=text,
        provenance=Provenance(producer="test", producer_version="1"),
    )


def _race_catalog_registrations(monkeypatch, root, registration_ids, register):
    """Start both inserts after both connections have completed their lookup."""
    CtxfsStore(root).close()
    insert_barrier = threading.Barrier(2)
    uuid_lock = threading.Lock()
    uuid_calls = 0
    real_uuid4 = store_module.uuid.uuid4

    def synchronized_uuid4():
        nonlocal uuid_calls
        with uuid_lock:
            uuid_calls += 1
            call_number = uuid_calls
        if call_number <= 2:
            insert_barrier.wait(timeout=5)
        return real_uuid4()

    monkeypatch.setattr(store_module.uuid, "uuid4", synchronized_uuid4)

    def worker(registration_id):
        store = CtxfsStore(root)
        try:
            return register(store, registration_id)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker, value) for value in registration_ids]
        return [future.result(timeout=10) for future in futures]


def test_move_preserves_source_identity_and_object_without_rewriting(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")

    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root1/a/notes.md", "inode-1", "alpha\nneedle\n")],
    )
    before = store.stat("user-1", "local_files/root1/a/notes.md")
    assert before is not None

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-1",
                path="local_files/root1/b/notes.md",
                source_version="v2",
                expected_content_hash=before.content_hash,
            )
        ],
    )

    assert submission.state == "applied"
    assert store.stat("user-1", "local_files/root1/a/notes.md") is None
    after = store.stat("user-1", "local_files/root1/b/notes.md")
    assert after is not None
    assert after.source_key == before.source_key
    assert after.object_id == before.object_id
    assert after.content_hash == before.content_hash
    assert after.source_version == "v2"
    assert store.read("user-1", "local_files/root1/b/notes.md").text == (
        "alpha\nneedle\n"
    )


def test_writer_status_summary_exposes_submission_and_catalog_health(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/app-1")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/app-1/notes.md", "inode-1", "alpha")],
    )
    now = time.time()
    with pytest.raises(KeyError):
        store.submit(
            "user-1",
            "writer-1",
            [
                MoveOperation(
                    source_key="missing-inode",
                    path="local-files/app-1/missing.md",
                    source_version="v2",
                    expected_content_hash="sha256:" + "a" * 64,
                )
            ],
        )
    with store.connection:
        store.connection.execute(
            """
            INSERT INTO submissions(
                submission_id, user_id, writer_id, state, operation_count,
                error, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                "queued-submission",
                "user-1",
                "writer-1",
                SubmissionState.QUEUED.value,
                1,
                now - 30,
                now - 30,
            ),
        )
    entry = store.stat("user-1", "local-files/app-1/notes.md")
    assert entry is not None
    store._tree_path("user-1", entry.path).unlink()

    summary = store.writer_status_summary(
        "user-1",
        "writer-1",
        prefix="local-files/app-1",
        now=now,
    )

    assert summary.submission_state_counts[SubmissionState.APPLIED] == 1
    assert summary.submission_state_counts[SubmissionState.FAILED] == 1
    assert summary.submission_state_counts[SubmissionState.QUEUED] == 1
    assert summary.queue_depth == 1
    assert summary.oldest_unapplied_submission_age_seconds == 30
    assert summary.entry_count == 1
    assert summary.incomplete_entry_count == 1


def test_writer_status_summary_counts_current_decisions(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/app-1")

    store.submit(
        "user-1",
        "writer-1",
        [
            DecisionOperation(
                source_key="file-1",
                source_version="v1",
                path="local-files/app-1/notes.md",
                state=DecisionState.UPLOAD_REQUIRED,
            ),
            DecisionOperation(
                source_key="file-2",
                source_version="v1",
                path="local-files/app-1/archive.md",
                state=DecisionState.TERMINAL_FAILURE,
                failure_code="pdf_parse_failed",
                failure_message="PDF parsing failed",
            ),
        ],
    )
    store.submit(
        "user-1",
        "writer-1",
        [
            DecisionOperation(
                source_key="file-1",
                source_version="v2",
                path="local-files/app-1/notes.md",
                state=DecisionState.STORED,
            )
        ],
    )

    summary = store.writer_status_summary(
        "user-1",
        "writer-1",
        prefix="local-files/app-1",
    )

    assert summary.decision_state_counts == {
        DecisionState.STORED: 1,
        DecisionState.TERMINAL_FAILURE: 1,
    }


def test_exact_reads_return_hashes_and_completeness(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root1/notes.md", "inode-1", "alpha\nneedle beta\n")],
    )

    entry = store.stat("user-1", "local_files/root1/notes.md")
    assert entry is not None

    read = store.read("user-1", "local_files/root1/notes.md")
    assert read.text == "alpha\nneedle beta\n"
    assert read.content_hash == entry.content_hash
    assert read.complete is True

    lines = store.read_lines("user-1", "local_files/root1/notes.md", 2, 4)
    assert lines.lines == ["needle beta"]
    assert lines.content_hash == entry.content_hash
    assert lines.complete is False
    assert lines.stopped_by == "eof"

    matches = store.grep("user-1", "needle", prefix="local_files/root1")
    assert matches.complete is True
    assert len(matches.items) == 1
    assert matches.items[0].path == "local_files/root1/notes.md"
    assert matches.items[0].match_start == 0
    assert matches.items[0].match_end == len("needle")
    assert matches.items[0].content_hash == entry.content_hash


def test_search_index_tracks_put_update_move_and_delete(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                "local-files/root/notes.md",
                "inode-1",
                "# Multipart limits\nThe request supports ten megabytes.",
            )
        ],
    )

    first = store.search("user-1", "multipart request limits")
    assert [item.path for item in first.items] == ["local-files/root/notes.md"]
    assert first.index_fresh is True
    assert first.index_entry_count == first.catalog_entry_count == 1
    first_revision = first.index_revision

    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                "local-files/root/notes.md",
                "inode-1",
                "# Retry policy\nSessions use exponential backoff.",
            )
        ],
    )
    assert store.search("user-1", "multipart request limits").items == []
    updated = store.search("user-1", "session retry backoff")
    assert [item.path for item in updated.items] == ["local-files/root/notes.md"]
    assert updated.index_revision > first_revision

    entry = store.stat("user-1", "local-files/root/notes.md")
    assert entry is not None
    store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-1",
                path="local-files/root/archive.md",
                source_version="v2",
                expected_content_hash=entry.content_hash,
            )
        ],
    )
    moved = store.search("user-1", "session retry backoff")
    assert [item.path for item in moved.items] == ["local-files/root/archive.md"]

    store.submit(
        "user-1",
        "writer-1",
        [DeleteOperation(source_key="inode-1", source_version="v3")],
    )
    deleted = store.search("user-1", "session retry backoff")
    assert deleted.items == []
    assert deleted.index_fresh is True
    assert deleted.index_entry_count == deleted.catalog_entry_count == 0


def test_search_index_status_and_operator_rebuild(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/notes.md", "notes", "# Retry policy\nbackoff")],
    )
    before = store.search_index_status()
    assert before.healthy is True
    assert before.fresh is True
    assert before.build_status == "ready"
    assert before.index_entry_count == before.catalog_entry_count == 1

    with store.connection:
        store.connection.execute("DELETE FROM search_index_entries")
    stale = store.search_index_status()
    assert stale.healthy is False
    assert stale.fresh is False

    rebuilt = store.rebuild_search_index()
    assert rebuilt.healthy is True
    assert rebuilt.fresh is True
    assert rebuilt.revision > before.revision
    assert [
        item.path for item in store.search("user-1", "retry backoff").items
    ] == ["local-files/root/notes.md"]


def test_search_excerpts_default_on_and_can_be_disabled(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                f"local-files/root/{index}.md",
                f"inode-{index}",
                "x" * 200 + " retry backoff policy " + "y" * 200,
            )
            for index in range(2)
        ],
    )

    excerpted_by_default = store.search("user-1", "retry backoff", limit=2)
    assert all(item.excerpt is not None for item in excerpted_by_default.items)

    metadata_only = store.search(
        "user-1", "retry backoff", limit=2, excerpt_bytes=0, excerpt_limit=0
    )
    assert all(item.excerpt is None for item in metadata_only.items)

    excerpted = store.search(
        "user-1",
        "retry backoff",
        limit=2,
        excerpt_bytes=80,
        excerpt_limit=1,
    )
    assert "retry backoff" in excerpted.items[0].excerpt
    assert len(excerpted.items[0].excerpt.encode("utf-8")) <= 80
    assert excerpted.items[0].excerpt_truncated is True
    assert excerpted.items[0].title
    assert set(excerpted.items[0].matched_terms) == {"retry", "backoff"}
    assert excerpted.items[0].recommended_action == "read"
    assert excerpted.items[0].excerpt_start_line == 1
    assert excerpted.items[0].excerpt_end_line == 1
    assert excerpted.items[1].excerpt is None
    with pytest.raises(ValueError, match="both be zero or positive"):
        store.search("user-1", "retry", excerpt_bytes=80, excerpt_limit=0)

    prioritized, _ = store_module._bounded_search_excerpt(
        "common " + "x" * 200 + " decisive qualifier " + "y" * 200,
        ["decisive", "common"],
        80,
    )
    assert "decisive qualifier" in prioritized
    assert not prioritized.startswith("common")

    multiline = "header\n" + "x" * 200 + "\ndecisive qualifier\nfooter"
    _, truncated, start_line, end_line = store_module._bounded_search_excerpt_with_lines(
        multiline, ["decisive"], 60
    )
    assert truncated is True
    assert start_line == 2
    assert end_line >= 3


def test_search_reranker_rewards_coverage_title_and_phrase_evidence() -> None:
    weak = store_module._search_rerank_score(
        base_score=30.0,
        title="Unrelated upload notes",
        text="multipart upload",
        selected_terms=["multipart", "upload", "limit", "request"],
        query="multipart upload request limit",
    )
    decisive = store_module._search_rerank_score(
        base_score=24.0,
        title="Multipart upload request limits",
        text="The multipart upload request limit is ten MiB per file.",
        selected_terms=["multipart", "upload", "limit", "request"],
        query="multipart upload request limit",
    )

    assert decisive > weak


def test_search_telemetry_is_bounded_and_content_free(tmp_path, caplog):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/root")
    secret = "private-query-marker"
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/secret-name.md", "notes", secret)],
    )
    with caplog.at_level("INFO", logger="ctxfs.store"):
        store.search("user-1", secret, excerpt_bytes=100, excerpt_limit=1)
    event = next(record.message for record in caplog.records if "ctxfs_search " in record.message)
    assert "status=completed" in event
    assert "latency_ms=" in event
    assert "fresh=True" in event
    assert "selected_terms=" in event
    assert "response_bytes=" in event
    assert secret not in event
    assert "secret-name" not in event


def test_search_respects_identity_and_prefix_with_revision_safe_pagination(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    for user, writer in (("user-1", "writer-1"), ("user-2", "writer-2")):
        store.register_prefix(user, writer, "local-files")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local-files/a/one.md", "one", "# Alpha\nneedle shared"),
            _put("local-files/a/two.md", "two", "# Beta\nneedle shared"),
            _put("local-files/b/three.md", "three", "# Gamma\nneedle shared"),
        ],
    )
    store.submit(
        "user-2",
        "writer-2",
        [_put("local-files/a/secret.md", "secret", "# Secret\nneedle shared")],
    )

    first = store.search(
        "user-1", "needle shared", prefix="local-files/a", limit=1
    )
    assert len(first.items) == 1
    assert first.complete is False
    assert first.stopped_by == "page_limit"
    assert first.next_offset == 1
    second = store.search(
        "user-1",
        "needle shared",
        prefix="local-files/a",
        limit=1,
        offset=first.next_offset,
        index_revision=first.index_revision,
    )
    assert len(second.items) == 1
    assert {first.items[0].path, second.items[0].path} == {
        "local-files/a/one.md",
        "local-files/a/two.md",
    }
    assert all("secret" not in item.path for item in first.items + second.items)

    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/a/four.md", "four", "# Delta\nneedle shared")],
    )
    with pytest.raises(ValueError, match="revision changed"):
        store.search(
            "user-1",
            "needle shared",
            prefix="local-files/a",
            offset=1,
            index_revision=first.index_revision,
        )


def test_search_uses_one_revision_snapshot_during_concurrent_write(
    tmp_path, monkeypatch
):
    root = tmp_path / "ctxfs"
    reader = CtxfsStore(root)
    reader.register_prefix("user-1", "writer-1", "local-files/root")
    reader.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/notes.md", "notes", "alpha stable")],
    )
    before = reader.search_index_status().revision
    start_write = threading.Event()
    write_done = threading.Event()
    original_stems = store_module._search_porter_stems

    def write() -> None:
        writer = CtxfsStore(root)
        try:
            start_write.wait(timeout=5)
            writer.submit(
                "user-1",
                "writer-1",
                [_put("local-files/root/notes.md", "notes", "beta changed")],
            )
        finally:
            writer.close()
            write_done.set()

    thread = threading.Thread(target=write)
    thread.start()

    def pause_after_revision(connection, terms):
        start_write.set()
        assert write_done.wait(timeout=0.1) is False
        return original_stems(connection, terms)

    monkeypatch.setattr(store_module, "_search_porter_stems", pause_after_revision)
    page = reader.search(
        "user-1", "alpha", excerpt_bytes=0, excerpt_limit=0
    )
    thread.join(timeout=5)
    assert write_done.is_set()
    assert page.index_revision == before
    assert [item.path for item in page.items] == ["local-files/root/notes.md"]
    with pytest.raises(ValueError, match="revision changed"):
        reader.search(
            "user-1",
            "alpha",
            index_revision=page.index_revision,
            excerpt_bytes=0,
            excerpt_limit=0,
        )


def test_search_index_build_rolls_back_on_interruption_and_recovers(
    tmp_path, monkeypatch
):
    root = tmp_path / "ctxfs"
    store = CtxfsStore(root)
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/notes.md", "notes", "# Retry policy\nbackoff")],
    )
    store.close()
    connection = sqlite3.connect(root / "catalog.sqlite3")
    connection.executescript(
        """
        DROP TABLE search_index_vocab;
        DROP TABLE search_index;
        DROP TABLE search_index_entries;
        DROP TABLE search_index_state;
        """
    )
    connection.close()

    original = CtxfsStore._insert_search_document
    with monkeypatch.context() as patch:
        patch.setattr(
            CtxfsStore,
            "_insert_search_document",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("interrupted")),
        )
        unavailable = CtxfsStore(root)
        with pytest.raises(RuntimeError, match="interrupted"):
            unavailable.rebuild_search_index()
        unavailable.close()

    connection = sqlite3.connect(root / "catalog.sqlite3")
    remaining = connection.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'search_index%'"
    ).fetchall()
    connection.close()
    assert remaining == []

    assert CtxfsStore._insert_search_document is original
    recovered = CtxfsStore(root)
    assert recovered.search_index_status().healthy is False
    recovered.rebuild_search_index()
    assert [
        item.path for item in recovered.search("user-1", "retry backoff").items
    ] == ["local-files/root/notes.md"]
    state = recovered.connection.execute(
        "SELECT build_status, schema_version FROM search_index_state WHERE id = 1"
    ).fetchone()
    assert tuple(state) == ("ready", 1)


def test_search_index_rebuilds_state_marked_incomplete(tmp_path):
    root = tmp_path / "ctxfs"
    store = CtxfsStore(root)
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/notes.md", "notes", "# Retry policy\nbackoff")],
    )
    rowid = store.connection.execute(
        "SELECT rowid FROM search_index_entries"
    ).fetchone()[0]
    with store.connection:
        store.connection.execute("DELETE FROM search_index WHERE rowid = ?", (rowid,))
        store.connection.execute("DELETE FROM search_index_entries WHERE rowid = ?", (rowid,))
        store.connection.execute(
            "UPDATE search_index_state SET build_status = 'building' WHERE id = 1"
        )
    store.close()

    recovered = CtxfsStore(root)
    assert recovered.search_index_status().healthy is False
    with pytest.raises(RuntimeError, match="not ready"):
        recovered.search("user-1", "retry backoff")
    recovered.rebuild_search_index()
    assert [
        item.path for item in recovered.search("user-1", "retry backoff").items
    ] == ["local-files/root/notes.md"]


def test_search_index_build_requires_disk_headroom(tmp_path, monkeypatch):
    root = tmp_path / "ctxfs"
    store = CtxfsStore(root)
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/notes.md", "notes", "# Retry policy\nbackoff")],
    )
    store.close()
    connection = sqlite3.connect(root / "catalog.sqlite3")
    connection.executescript(
        """
        DROP TABLE search_index_vocab;
        DROP TABLE search_index;
        DROP TABLE search_index_entries;
        DROP TABLE search_index_state;
        """
    )
    connection.close()
    usage = store_module.shutil.disk_usage(root)
    monkeypatch.setattr(
        store_module.shutil,
        "disk_usage",
        lambda path: usage._replace(free=1),
    )

    available = CtxfsStore(root)
    assert available.read("user-1", "local-files/root/notes.md").text.endswith(
        "backoff"
    )
    with pytest.raises(RuntimeError, match="insufficient free space"):
        available.rebuild_search_index()


def test_failed_submission_rolls_back_catalog_files_and_search_index(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local-files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local-files/root/original.md", "original", "# Alpha\nstable")],
    )
    before = store.search("user-1", "alpha stable")
    original_sync = store._sync_search_document

    def fail_after_index_update(*args, **kwargs):
        changed = original_sync(*args, **kwargs)
        if kwargs["path"] == "local-files/root/new.md":
            raise RuntimeError("injected index failure")
        return changed

    monkeypatch.setattr(store, "_sync_search_document", fail_after_index_update)
    with pytest.raises(RuntimeError, match="injected index failure"):
        store.submit(
            "user-1",
            "writer-1",
            [_put("local-files/root/new.md", "new", "# Beta\ntransient")],
        )

    assert store.stat("user-1", "local-files/root/new.md") is None
    assert not store._tree_path("user-1", "local-files/root/new.md").exists()
    assert store.search("user-1", "beta transient").items == []
    after = store.search("user-1", "alpha stable")
    assert [item.path for item in after.items] == ["local-files/root/original.md"]
    assert after.index_revision == before.index_revision


def test_tree_and_glob_return_bounded_catalog_entries(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root1/a/notes.md", "inode-1", "alpha"),
            _put("local_files/root1/b/report.txt", "inode-2", "beta"),
        ],
    )

    tree = store.tree("user-1", "local_files/root1", limit=1)
    assert [(item.path, item.kind) for item in tree.items] == [
        ("local_files/root1/a", "directory")
    ]
    assert tree.complete is False
    assert tree.stopped_by == "limit"

    full_tree = store.tree("user-1", "local_files/root1")
    assert [(item.path, item.kind) for item in full_tree.items] == [
        ("local_files/root1/a", "directory"),
        ("local_files/root1/a/notes.md", "file"),
        ("local_files/root1/b", "directory"),
        ("local_files/root1/b/report.txt", "file"),
    ]
    assert full_tree.complete is True

    shallow_tree = store.tree("user-1", "local_files/root1", depth=1)
    assert [(item.path, item.kind) for item in shallow_tree.items] == [
        ("local_files/root1/a", "directory"),
        ("local_files/root1/b", "directory"),
    ]
    assert shallow_tree.complete is True

    matches = store.glob("user-1", "*.md", prefix="local_files/root1")
    assert matches.items == []
    assert matches.complete is True

    nested_matches = store.glob("user-1", "**/*.md", prefix="local_files/root1")
    assert [item.path for item in nested_matches.items] == [
        "local_files/root1/a/notes.md"
    ]
    assert nested_matches.complete is True

    anchored_matches = store.glob("user-1", "local_files/root1/**/*.md")
    assert [item.path for item in anchored_matches.items] == [
        "local_files/root1/a/notes.md"
    ]
    assert anchored_matches.complete is True


def test_tree_and_glob_skip_missing_tree_paths(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/a/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "alpha")])
    store._tree_path("user-1", path).unlink()

    assert store.stat("user-1", path) is None
    tree = store.tree("user-1", "local_files/root1")
    assert tree.items == []
    assert tree.complete is False
    assert tree.stopped_by == "catalog_mismatch"
    matches = store.glob("user-1", "**/*.md", prefix="local_files/root1")
    assert matches.items == []
    assert matches.complete is False
    assert matches.stopped_by == "catalog_mismatch"


def test_tree_glob_and_grep_surface_disk_only_paths_as_incomplete(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/orphan.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    tree_path.write_text("needle\n", encoding="utf-8")

    tree = store.tree("user-1", "local_files/root1")
    assert [(item.path, item.kind, item.content_hash) for item in tree.items] == [
        ("local_files/root1/orphan.md", "file", None)
    ]
    assert tree.complete is False
    assert tree.stopped_by == "catalog_mismatch"

    matches = store.glob("user-1", "**/*.md", prefix="local_files/root1")
    assert [item.path for item in matches.items] == [path]
    assert matches.complete is False
    assert matches.stopped_by == "catalog_mismatch"

    grep = store.grep("user-1", "needl[e]", prefix="local_files/root1")
    expected_hash = "sha256:" + hashlib.sha256(b"needle\n").hexdigest()
    assert [(item.path, item.content_hash) for item in grep.items] == [
        (path, expected_hash)
    ]
    assert grep.complete is False
    assert grep.stopped_by == "catalog_mismatch"


@pytest.mark.parametrize("pattern", ["notes*/", "[", "a**b"])
def test_glob_rejects_invalid_patterns(tmp_path, pattern):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root1/notes.md", "inode-1", "alpha")],
    )

    with pytest.raises(ValueError, match="invalid ctxfs glob pattern"):
        store.glob("user-1", pattern, prefix="local_files/root1")


@pytest.mark.parametrize(
    "bad_path",
    ["local_files/root/./notes.md", "local_files/root//notes.md", "C:/notes.md"],
)
def test_paths_reject_invalid_components_before_normalization(tmp_path, bad_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")

    with pytest.raises(ValueError, match="invalid ctxfs path"):
        store.submit("user-1", "writer-1", [_put(bad_path, "inode-1", "content")])

    assert store.ls("user-1", "local_files/root").items == []


def test_root_glob_is_anchored_to_user_root(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root1/a/notes.md", "inode-1", "alpha")],
    )

    matches = store.glob("user-1", "*.md")
    assert matches.items == []

    matches = store.glob("user-1", "**/*.md")
    assert [item.path for item in matches.items] == ["local_files/root1/a/notes.md"]
    assert matches.complete is True


def test_disk_paths_preserve_case_and_unicode_distinct_logical_paths(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/Notes.md", "inode-1", "UPPER"),
            _put("local_files/root/notes.md", "inode-2", "lower"),
            _put("local_files/root/\u00e9.md", "inode-3", "nfc"),
            _put("local_files/root/e\u0301.md", "inode-4", "nfd"),
        ],
    )

    assert store.read("user-1", "local_files/root/Notes.md").text == "UPPER"
    assert store.read("user-1", "local_files/root/notes.md").text == "lower"
    assert store.read("user-1", "local_files/root/\u00e9.md").text == "nfc"
    assert store.read("user-1", "local_files/root/e\u0301.md").text == "nfd"


def test_truncated_read_hash_stays_on_full_document(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "éx")])
    entry = store.stat("user-1", path)
    assert entry is not None

    read = store.read("user-1", path, max_bytes=1)

    assert read.text == ""
    assert read.complete is False
    assert read.stopped_by == "max_bytes"
    assert read.content_hash == entry.content_hash


def test_complete_read_rejects_catalog_hash_mismatch(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "original")])
    store._tree_path("user-1", path).write_text(
        "changed",
        encoding="utf-8",
    )

    with pytest.raises(ContentHashMismatchError, match="expected sha256:"):
        store.read("user-1", path)


def test_truncated_read_rejects_catalog_hash_mismatch(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "original")])
    store._tree_path("user-1", path).write_text(
        "changed",
        encoding="utf-8",
    )

    with pytest.raises(ContentHashMismatchError, match="expected sha256:"):
        store.read("user-1", path, max_bytes=1)


def test_read_lines_rejects_catalog_hash_mismatch(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "original\n")])
    store._tree_path("user-1", path).write_text(
        "changed\n",
        encoding="utf-8",
    )

    with pytest.raises(ContentHashMismatchError, match="expected sha256:"):
        store.read_lines("user-1", path, 1, 1)


def test_prefix_authorization_is_component_terminated(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")

    with pytest.raises(PrefixAuthorizationError):
        store.submit(
            "user-1",
            "writer-1",
            [_put("local_files/root10/notes.md", "inode-1", "wrong root")],
        )

    assert store.stat("user-1", "local_files/root10/notes.md") is None


@pytest.mark.parametrize("bad_character", ["\n", "\t", "\x00", "\x7f"])
def test_paths_reject_control_characters_before_filesystem_access(
    tmp_path,
    bad_character,
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = f"local_files/root/bad{bad_character}name.md"

    with pytest.raises(ValueError, match="invalid ctxfs path"):
        store.submit("user-1", "writer-1", [_put(path, "inode-1", "content")])

    assert store.ls("user-1", "local_files/root").items == []


def test_register_prefix_rejects_overlapping_prefixes_for_different_writers(
    tmp_path,
):
    parent_first = CtxfsStore(tmp_path / "parent-first")
    parent_first.register_prefix("user-1", "writer-a", "local_files/root")
    with pytest.raises(PrefixAuthorizationError):
        parent_first.register_prefix(
            "user-1",
            "writer-b",
            "local_files/root/nested",
        )

    child_first = CtxfsStore(tmp_path / "child-first")
    child_first.register_prefix("user-1", "writer-a", "local_files/root/nested")
    with pytest.raises(PrefixAuthorizationError):
        child_first.register_prefix("user-1", "writer-b", "local_files/root")


def test_register_prefix_is_idempotent_for_same_writer(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")

    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.register_prefix("user-1", "writer-1", "local_files/root")

    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/notes.md", "inode-1", "alpha")],
    )

    assert store.read("user-1", "local_files/root/notes.md").text == "alpha"


def test_source_key_identity_is_scoped_by_writer(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "drive-a", "local_files/drive-a")
    store.register_prefix("user-1", "drive-b", "local_files/drive-b")

    store.submit(
        "user-1",
        "drive-a",
        [_put("local_files/drive-a/notes.md", "file-123", "account a")],
    )
    store.submit(
        "user-1",
        "drive-b",
        [_put("local_files/drive-b/notes.md", "file-123", "account b")],
    )

    assert store.read("user-1", "local_files/drive-a/notes.md").text == "account a"
    assert store.read("user-1", "local_files/drive-b/notes.md").text == "account b"
    drive_a_before = store.stat("user-1", "local_files/drive-a/notes.md")
    assert drive_a_before is not None

    store.submit(
        "user-1",
        "drive-a",
        [
            MoveOperation(
                source_key="file-123",
                path="local_files/drive-a/moved.md",
                source_version="v2",
                expected_content_hash=drive_a_before.content_hash,
            )
        ],
    )

    assert store.stat("user-1", "local_files/drive-a/notes.md") is None
    assert store.read("user-1", "local_files/drive-a/moved.md").text == "account a"
    assert store.read("user-1", "local_files/drive-b/notes.md").text == "account b"

    store.submit(
        "user-1",
        "drive-a",
        [DeleteOperation(source_key="file-123", source_version="v3")],
    )

    assert store.stat("user-1", "local_files/drive-a/moved.md") is None
    assert store.ls("user-1", "local_files/drive-a").items == []
    assert store.read("user-1", "local_files/drive-b/notes.md").text == "account b"


def test_move_with_stale_expected_hash_preserves_source(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    source_path = "local_files/root/source.md"
    destination_path = "local_files/root/moved.md"
    store.submit("user-1", "writer-1", [_put(source_path, "inode-1", "current")])
    before = store.stat("user-1", source_path)
    assert before is not None

    with pytest.raises(ContentHashMismatchError):
        store.submit(
            "user-1",
            "writer-1",
            [
                MoveOperation(
                    source_key="inode-1",
                    path=destination_path,
                    source_version="v2",
                    expected_content_hash=f"sha256:{hashlib.sha256(b'stale').hexdigest()}",
                )
            ],
        )

    after = store.stat("user-1", source_path)
    assert after is not None
    assert after.content_hash == before.content_hash
    assert store.stat("user-1", destination_path) is None
    assert store.read("user-1", source_path).text == "current"


def test_replayed_move_rekeys_after_tree_rename_already_landed(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    source_path = "local_files/root/source.md"
    destination_path = "local_files/root/moved.md"
    store.submit("user-1", "writer-1", [_put(source_path, "inode-1", "current")])
    before = store.stat("user-1", source_path)
    assert before is not None

    store._rename_tree_entry("user-1", source_path, destination_path, [], [])

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-1",
                path=destination_path,
                source_version="v2",
                expected_content_hash=before.content_hash,
            )
        ],
    )

    assert submission.state == "applied"
    assert store.stat("user-1", source_path) is None
    after = store.stat("user-1", destination_path)
    assert after is not None
    assert after.content_hash == before.content_hash
    assert after.source_version == "v2"
    assert store.read("user-1", destination_path).text == "current"


def test_replayed_move_rekeys_when_destination_was_superseded(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    source_path = "local_files/root/source.md"
    destination_path = "local_files/root/moved.md"
    store.submit("user-1", "writer-1", [_put(source_path, "inode-1", "current")])
    before = store.stat("user-1", source_path)
    assert before is not None
    store._tree_path("user-1", source_path).unlink()
    destination = store._tree_path("user-1", destination_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("newer\n", encoding="utf-8")

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-1",
                path=destination_path,
                source_version="v2",
                expected_content_hash=before.content_hash,
            )
        ],
    )

    assert submission.state == "applied"
    after = store.stat("user-1", destination_path)
    assert after is not None
    assert after.source_version == "v2"


def test_failed_batch_does_not_leave_uncataloged_file(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")

    with pytest.raises(PrefixAuthorizationError):
        store.submit(
            "user-1",
            "writer-1",
            [
                _put("local_files/root1/kept-on-disk.txt", "inode-1", "valid"),
                _put("local_files/root2/rejected.txt", "inode-2", "rejected"),
            ],
        )

    assert store.stat("user-1", "local_files/root1/kept-on-disk.txt") is None
    assert store.ls("user-1", "local_files/root1").items == []
    with pytest.raises(FileNotFoundError):
        store.read("user-1", "local_files/root1/kept-on-disk.txt")


def test_put_to_occupied_path_preserves_original_entry(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    path = "local_files/root1/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "original")])
    before = store.stat("user-1", path)
    assert before is not None

    with pytest.raises(FileExistsError):
        store.submit("user-1", "writer-1", [_put(path, "inode-2", "replacement")])

    after = store.stat("user-1", path)
    assert after is not None
    assert after.source_key == "inode-1"
    assert after.content_hash == before.content_hash
    assert store.read("user-1", path).text == "original"
    listing = store.ls("user-1", "local_files/root1")
    assert [(item.path, item.content_hash) for item in listing.items] == [
        (path, before.content_hash)
    ]


def test_move_to_occupied_path_preserves_source_and_destination(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root1")
    source_path = "local_files/root1/source.md"
    destination_path = "local_files/root1/destination.md"
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(source_path, "inode-1", "source"),
            _put(destination_path, "inode-2", "destination"),
        ],
    )
    source_before = store.stat("user-1", source_path)
    destination_before = store.stat("user-1", destination_path)
    assert source_before is not None
    assert destination_before is not None

    with pytest.raises(FileExistsError):
        store.submit(
            "user-1",
            "writer-1",
            [
                MoveOperation(
                    source_key="inode-1",
                    path=destination_path,
                    source_version="v2",
                    expected_content_hash=source_before.content_hash,
                )
            ],
        )

    source_after = store.stat("user-1", source_path)
    destination_after = store.stat("user-1", destination_path)
    assert source_after is not None
    assert destination_after is not None
    assert source_after.content_hash == source_before.content_hash
    assert destination_after.content_hash == destination_before.content_hash
    assert store.read("user-1", source_path).text == "source"
    assert store.read("user-1", destination_path).text == "destination"


def test_grep_skips_missing_tree_paths(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/notes.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-1", "needle")])
    store._tree_path("user-1", path).unlink()

    matches = store.grep("user-1", "needl[e]", prefix="local_files/root")

    assert matches.items == []
    assert matches.complete is True
    assert matches.stopped_by is None


def test_grep_invokes_one_directory_scan_for_the_requested_prefix(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/a.md", "a", "unrelated"),
            _put("local_files/root/b.md", "b", "literal needle"),
            _put("local_files/root/c.md", "c", "unrelated"),
        ],
    )
    targets = []
    original = store._grep_tree_target

    def record_scan(user_id, pattern, target, *args, **kwargs):
        targets.append(target)
        return original(user_id, pattern, target, *args, **kwargs)

    monkeypatch.setattr(store, "_grep_tree_target", record_scan)

    page = store.grep("user-1", "literal needle", prefix="local_files/root")

    assert [match.path for match in page.items] == ["local_files/root/b.md"]
    assert page.complete is True
    assert targets == [store._tree_path("user-1", "local_files/root")]


def test_grep_matches_with_relative_store_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = CtxfsStore(Path("ctxfs"))
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/notes.md", "notes", "alpha\nneedle beta\n")],
    )

    page = store.grep("user-1", "needle", prefix="local_files/root")

    assert [(match.path, match.line_number, match.line) for match in page.items] == [
        ("local_files/root/notes.md", 2, "needle beta")
    ]
    assert page.complete is True
    assert page.stopped_by is None
    assert page.next_cursor is None


def test_grep_does_not_inventory_catalog_or_snapshot_unmatched_files(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(f"local_files/root/{name}.md", name, "haystack\n")
            for name in ("a", "b", "c")
        ],
    )
    original_snapshot = store._snapshot_grep_file
    snapshots = []

    def fail_catalog_inventory(*args, **kwargs):
        raise AssertionError("grep must not enumerate the catalog")

    def record_snapshot(user_id, logical_path, tree_path, deadline):
        snapshots.append(logical_path)
        return original_snapshot(user_id, logical_path, tree_path, deadline)

    monkeypatch.setattr(store, "_iter_entries_under_prefix", fail_catalog_inventory)
    monkeypatch.setattr(store, "_snapshot_grep_file", record_snapshot)

    page = store.grep("user-1", "needle", prefix="local_files/root", limit=10)

    assert page.items == []
    assert page.complete is True
    assert snapshots == []


def test_literal_grep_is_case_sensitive(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/lower.md", "lower", "literal needle\n"),
            _put("local_files/root/upper.md", "upper", "LITERAL NEEDLE\n"),
        ],
    )

    lowercase = store.grep("user-1", "literal needle", prefix="local_files/root")
    uppercase = store.grep("user-1", "LITERAL NEEDLE", prefix="local_files/root")

    assert [match.path for match in lowercase.items] == ["local_files/root/lower.md"]
    assert [match.path for match in uppercase.items] == ["local_files/root/upper.md"]


def test_all_patterns_report_matching_disk_only_paths(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    disk_path = store._tree_path("user-1", "local_files/root/orphan.md")
    disk_path.parent.mkdir(parents=True)
    disk_path.write_text("literal needle\n")

    literal = store.grep("user-1", "literal needle", prefix="local_files/root")
    regex = store.grep("user-1", "literal.*", prefix="local_files/root")

    assert [item.path for item in literal.items] == ["local_files/root/orphan.md"]
    assert literal.stopped_by == "catalog_mismatch"
    assert [item.path for item in regex.items] == ["local_files/root/orphan.md"]
    assert regex.stopped_by == "catalog_mismatch"


def test_grep_snapshots_each_matching_disk_only_path(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    logical_paths = [
        "local_files/root/a.md",
        "local_files/root/b.md",
    ]
    for path in logical_paths:
        disk_path = store._tree_path("user-1", path)
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_text("needle\n")
    snapshots = []
    original = store._snapshot_grep_file

    def record_snapshot(user_id, logical_path, tree_path, deadline):
        snapshots.append(logical_path)
        return original(user_id, logical_path, tree_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", record_snapshot)

    page = store.grep("user-1", "needle", prefix="local_files/root")

    assert [match.path for match in page.items] == logical_paths
    assert page.stopped_by == "catalog_mismatch"
    assert snapshots == logical_paths


def test_new_catalog_does_not_create_grep_index_tables(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")

    table_names = {
        row["name"]
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'grep_index%'"
        ).fetchall()
    }

    assert table_names == set()


def test_grep_pathological_regex_does_not_backtrack_indefinitely(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/notes.md", "inode-1", f"{'a' * 30}!\n")],
    )

    started = time.monotonic()
    matches = store.grep(
        "user-1",
        "(a+)+$",
        prefix="local_files/root",
        timeout_seconds=0.1,
    )
    elapsed = time.monotonic() - started

    assert matches.items == []
    assert matches.complete is True
    assert elapsed < 1.0


@pytest.mark.parametrize("pattern", ["needle", "n..dle", "\\p{L}+"])
def test_grep_matches_canonical_ripgrep_invocation(tmp_path, pattern):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    documents = {
        "local_files/root/a.md": "a needle\nUnicode café\n",
        "local_files/root/nested/b.md": "second needle\n",
        "local_files/root/.hidden.md": "hidden needle\n",
    }
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(path, f"inode-{index}", text)
            for index, (path, text) in enumerate(documents.items())
        ],
    )

    tree_path = store._tree_path("user-1", "local_files/root")
    command = [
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
        str(tree_path),
    ]
    completed = subprocess.run(
        command,
        env=store_module._rg_env(),
        capture_output=True,
        check=False,
    )
    expected = []
    physical_to_logical = {
        str(store._tree_path("user-1", path)): path for path in documents
    }
    for raw_record in completed.stdout.splitlines():
        record = json.loads(raw_record)
        if record["type"] != "match":
            continue
        data = record["data"]
        submatch = data["submatches"][0]
        expected.append(
            (
                physical_to_logical[data["path"]["text"]],
                data["line_number"],
                data["lines"]["text"].rstrip("\n"),
                len(
                    data["lines"]["text"]
                    .encode()[: submatch["start"]]
                    .decode("utf-8", "replace")
                ),
                len(
                    data["lines"]["text"]
                    .encode()[: submatch["end"]]
                    .decode("utf-8", "replace")
                ),
            )
        )

    actual = store.grep("user-1", pattern, prefix="local_files/root")
    assert [
        (item.path, item.line_number, item.line, item.match_start, item.match_end)
        for item in actual.items
    ] == expected


def test_grep_search_launch_matches_canonical_directory_argv(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/a.md", "inode-a", "needle\n")],
    )
    target = store._tree_path("user-1", "local_files/root")
    launched = []
    real_popen = store_module.subprocess.Popen

    def record_popen(command, *args, **kwargs):
        launched.append(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(store_module.subprocess, "Popen", record_popen)

    store.grep("user-1", "needle", prefix="local_files/root")

    assert launched[-1] == [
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
        "needle",
        "--",
        str(target),
    ]


def test_grep_logs_bounded_private_phase_diagnostics(tmp_path, caplog):
    store = CtxfsStore(tmp_path / "ctxfs")
    user_id = "private-user"
    prefix = "local_files/private-root"
    path = f"{prefix}/private-notes.md"
    store.register_prefix(user_id, "writer-1", prefix)
    store.submit(user_id, "writer-1", [_put(path, "inode-a", "secret needle\n")])
    caplog.set_level(logging.DEBUG, logger="ctxfs.store")

    page = store.grep(user_id, "secret needle", prefix=prefix)

    assert len(page.items) == 1
    [record] = [
        record for record in caplog.records if record.message == "ctxfs grep completed"
    ]
    assert record.ctxfs_grep_scan_seconds >= 0
    assert record.ctxfs_grep_enrichment_seconds >= 0
    assert record.ctxfs_grep_matched_file_count == 1
    assert record.ctxfs_grep_returned_match_count == 1
    assert record.ctxfs_grep_stopped_by is None
    rendered = record.getMessage()
    for private_value in (user_id, prefix, path, "secret needle"):
        assert private_value not in rendered


def test_grep_logs_attempted_enrichment_when_snapshot_times_out(
    tmp_path, monkeypatch, caplog
):
    store = CtxfsStore(tmp_path / "ctxfs")
    prefix = "local_files/root"
    store.register_prefix("user-1", "writer-1", prefix)
    store.submit(
        "user-1",
        "writer-1",
        [_put(f"{prefix}/a.md", "inode-a", "needle\n")],
    )

    def delayed_timeout(*args):
        time.sleep(0.01)
        raise TimeoutError

    monkeypatch.setattr(store, "_snapshot_grep_file", delayed_timeout)
    caplog.set_level(logging.DEBUG, logger="ctxfs.store")

    page = store.grep("user-1", "needle", prefix=prefix)

    assert page.stopped_by == "timeout"
    [record] = [
        record for record in caplog.records if record.message == "ctxfs grep completed"
    ]
    assert record.ctxfs_grep_enrichment_seconds > 0
    assert record.ctxfs_grep_scan_seconds >= 0
    assert record.ctxfs_grep_matched_file_count == 1
    assert record.ctxfs_grep_returned_match_count == 0
    assert record.ctxfs_grep_stopped_by == "timeout"


def test_grep_requires_ripgrep(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", "")
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    with pytest.raises(RuntimeError, match="requires ripgrep"):
        store.grep("user-1", "needle", prefix="local_files/root")


def test_grep_validation_timeout_is_bounded_and_resumable(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    real_popen = store_module.subprocess.Popen

    class HungValidation:
        returncode = None
        terminated = False
        timeout = None

        def communicate(self, *, timeout):
            self.timeout = timeout
            raise store_module.subprocess.TimeoutExpired("rg", timeout)

        def poll(self):
            return None if not self.terminated else -15

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.returncode = -15
            return self.returncode

    process = HungValidation()
    monkeypatch.setattr(
        store_module.subprocess, "Popen", lambda *args, **kwargs: process
    )

    page = store.grep("user-1", "needle", timeout_seconds=0.1)

    assert page.stopped_by == "timeout"
    assert page.next_cursor is not None
    assert process.terminated is True
    assert 0 < process.timeout <= 0.1

    monkeypatch.setattr(store_module.subprocess, "Popen", real_popen)
    resumed = store.grep("user-1", "needle", cursor=page.next_cursor)
    assert resumed.complete is True


def test_put_update_removes_superseded_object(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/notes.md"

    store.submit("user-1", "writer-1", [_put(path, "inode-1", "alpha")])
    first = store.stat("user-1", path)
    assert first is not None
    first_object = store._object_path("user-1", first.object_id)
    assert first_object.exists()

    store.submit("user-1", "writer-1", [_put(path, "inode-1", "beta")])
    second = store.stat("user-1", path)

    assert second is not None
    assert second.object_id != first.object_id
    assert store._object_path("user-1", second.object_id).exists()
    assert not first_object.exists()


def test_grep_invalid_utf8_match_offsets_slice_returned_line(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/notes.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    tree_path.write_bytes(b"be\xffta needle\n")

    matches = store.grep("user-1", "needl[e]", prefix="local_files/root")

    assert len(matches.items) == 1
    match = matches.items[0]
    assert match.line == "be\ufffdta needle"
    assert match.line[match.match_start : match.match_end] == "needle"
    assert matches.stopped_by == "catalog_mismatch"


def _canonical_raw_rg_matches(path: Path, pattern: str):
    completed = subprocess.run(
        [
            "rg",
            "--json",
            "--no-follow",
            "--hidden",
            "--no-ignore",
            "--no-config",
            "--binary",
            "-e",
            pattern,
            "--",
            str(path),
        ],
        env=store_module._rg_env(),
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0
    matches = []
    for raw_record in completed.stdout.splitlines():
        record = json.loads(raw_record)
        if record["type"] != "match":
            continue
        data = record["data"]
        submatch = data["submatches"][0]
        lines = data["lines"]
        raw_line = (
            lines["text"].encode("utf-8")
            if "text" in lines
            else base64.b64decode(lines["bytes"], validate=True)
        )
        matches.append(
            (
                data["line_number"],
                raw_line.decode("utf-8", "replace").rstrip("\r\n"),
                len(raw_line[: submatch["start"]].decode("utf-8", "replace")),
                len(raw_line[: submatch["end"]].decode("utf-8", "replace")),
            )
        )
    return matches


@pytest.mark.parametrize("operand", ["directory", "exact_file"])
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"alpha\x00needle omega\n", id="post-nul"),
        pytest.param(b"alpha\rneedle omega\n", id="lone-cr"),
        pytest.param(b"alpha\r\nneedle omega\r\n", id="crlf"),
        pytest.param(b"alpha\nbe\xffta needle", id="unterminated-invalid-utf8"),
    ],
)
def test_grep_raw_record_framing_matches_ripgrep_for_operand_shape(
    tmp_path, operand, data
):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/notes.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    tree_path.write_bytes(data)
    prefix = "local_files/root" if operand == "directory" else path
    raw_operand = tree_path.parent if operand == "directory" else tree_path

    page = store.grep("user-1", "needle", prefix=prefix)

    assert [
        (item.line_number, item.line, item.match_start, item.match_end)
        for item in page.items
    ] == _canonical_raw_rg_matches(raw_operand, "needle")
    assert page.items[0].content_hash == (
        "sha256:" + hashlib.sha256(data).hexdigest()
    )


@pytest.mark.parametrize("operand", ["directory", "exact_file"])
def test_grep_raw_pre_nul_match_matches_ripgrep_for_operand_shape(
    tmp_path, operand
):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/notes.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    data = b"alpha needle\x00omega\n"
    tree_path.write_bytes(data)
    prefix = "local_files/root" if operand == "directory" else path
    raw_operand = tree_path.parent if operand == "directory" else tree_path

    page = store.grep("user-1", "needle", prefix=prefix)

    assert [
        (item.line_number, item.line, item.match_start, item.match_end)
        for item in page.items
    ] == _canonical_raw_rg_matches(raw_operand, "needle")
    assert page.items[0].content_hash == (
        "sha256:" + hashlib.sha256(data).hexdigest()
    )


@pytest.mark.parametrize(
    ("data", "raw_line"),
    [
        pytest.param(
            b"alpha needle\x00omega\n",
            b"alpha neXdle\n",
            id="non-terminal-substitution",
        ),
        pytest.param(
            b"alpha\x00needle\x00omega\n",
            b"alpha\nneedle\n",
            id="internal-nul-as-lf",
        ),
        pytest.param(
            b"alpha needle\x00omega\n",
            b"alpha needleX",
            id="terminal-non-lf",
        ),
    ],
)
def test_grep_match_rejects_noncanonical_nul_record_substitutions(
    data, raw_line
):
    snapshot = store_module._GrepFileSnapshot(
        logical_path="local_files/root/notes.md",
        tree_path=Path("notes.md"),
        data=data,
        content_hash="sha256:" + hashlib.sha256(data).hexdigest(),
        path_identity="stat:1:2:19:3:4",
        catalog_mismatch=False,
        verified=True,
    )
    event = {
        "type": "match",
        "data": {
            "path": {"text": "notes.md"},
            "line_number": 1,
            "absolute_offset": 0,
            "lines": {"bytes": base64.b64encode(raw_line).decode("ascii")},
            "submatches": [{"start": 6, "end": 12}],
        },
    }

    assert store_module._verified_grep_match(event, snapshot) is None


def test_grep_match_rejects_submatch_of_synthetic_nul_record_terminator():
    data = b"alpha needle\x00omega\n"
    snapshot = store_module._GrepFileSnapshot(
        logical_path="local_files/root/notes.md",
        tree_path=Path("notes.md"),
        data=data,
        content_hash="sha256:" + hashlib.sha256(data).hexdigest(),
        path_identity="stat:1:2:19:3:4",
        catalog_mismatch=False,
        verified=True,
    )
    raw_line = b"alpha needle\n"
    event = {
        "type": "match",
        "data": {
            "path": {"text": "notes.md"},
            "line_number": 1,
            "absolute_offset": 0,
            "lines": {"text": raw_line.decode("ascii")},
            "submatches": [{"start": len(raw_line) - 1, "end": len(raw_line)}],
        },
    }

    assert store_module._verified_grep_match(event, snapshot) is None


@pytest.mark.parametrize(
    "absolute_offset",
    [
        pytest.param(None, id="missing"),
        pytest.param("0", id="wrong-type"),
        pytest.param(True, id="bool"),
        pytest.param(-1, id="negative"),
        pytest.param(99, id="past-end"),
        pytest.param(3, id="line-past-end"),
    ],
)
def test_grep_match_with_unusable_absolute_offset_is_unverified(absolute_offset):
    snapshot = store_module._GrepFileSnapshot(
        logical_path="local_files/root/notes.md",
        tree_path=Path("notes.md"),
        data=b"needle\n",
        content_hash="sha256:" + hashlib.sha256(b"needle\n").hexdigest(),
        path_identity="stat:1:2:7:3:4",
        catalog_mismatch=False,
        verified=True,
    )
    event = {
        "type": "match",
        "data": {
            "path": {"text": "notes.md"},
            "line_number": 1,
            "lines": {"text": "needle\n"},
            "submatches": [{"start": 0, "end": 6}],
        },
    }
    if absolute_offset is not None:
        event["data"]["absolute_offset"] = absolute_offset

    assert store_module._verified_grep_match(event, snapshot) is None


@pytest.mark.parametrize(
    ("line_number", "expected"),
    [
        pytest.param(2, True, id="lf-count"),
        pytest.param(3, True, id="lf-and-nul-count"),
        pytest.param(1, False, id="too-low"),
        pytest.param(4, False, id="too-high"),
    ],
)
def test_grep_match_line_number_accepts_supported_binary_conventions(
    line_number, expected
):
    data = b"alpha\x00beta\nneedle\n"
    snapshot = store_module._GrepFileSnapshot(
        logical_path="local_files/root/notes.md",
        tree_path=Path("notes.md"),
        data=data,
        content_hash="sha256:" + hashlib.sha256(data).hexdigest(),
        path_identity="stat:1:2:18:3:4",
        catalog_mismatch=False,
        verified=True,
    )
    event = {
        "type": "match",
        "data": {
            "path": {"text": "notes.md"},
            "line_number": line_number,
            "absolute_offset": 11,
            "lines": {"text": "needle\n"},
            "submatches": [{"start": 0, "end": 6}],
        },
    }

    match = store_module._verified_grep_match(event, snapshot)

    assert (match is not None) is expected


def test_grep_line_number_state_accepts_equal_and_rejects_unsafe_offsets():
    data = b"alpha\nneedle\n"
    state = store_module._RgLineNumberState(data)

    assert store_module._rg_line_number_matches(
        data, 6, 2, state, float("inf")
    )
    assert store_module._rg_line_number_matches(
        data, 6, 2, state, float("inf")
    )
    assert not store_module._rg_line_number_matches(
        data, 0, 1, state, float("inf")
    )
    assert not store_module._rg_line_number_matches(
        data, len(data) + 1, 3, state, float("inf")
    )
    equal_but_unrelated_data = (data + b"x")[:-1]
    assert not store_module._rg_line_number_matches(
        data,
        6,
        2,
        store_module._RgLineNumberState(equal_but_unrelated_data),
        float("inf"),
    )


@pytest.mark.parametrize("operand", ["directory", "exact_file"])
def test_grep_validates_max_size_late_matches_incrementally(
    tmp_path, monkeypatch, operand
):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/notes.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    tail = b"".join(f"needle {index:04d}\n".encode() for index in range(1000))
    padding_size = 5_000_000 - len(tail)
    data = b"x" * (padding_size - 1) + b"\n" + tail
    tree_path.write_bytes(data)
    prefix = "local_files/root" if operand == "directory" else path
    raw_operand = tree_path.parent if operand == "directory" else tree_path
    advances = []
    real_advance = store_module._advance_rg_line_number_state

    def record_advance(state, absolute_offset, deadline):
        advances.append((state.offset, absolute_offset))
        return real_advance(state, absolute_offset, deadline)

    monkeypatch.setattr(
        store_module, "_advance_rg_line_number_state", record_advance
    )

    page = store.grep("user-1", "needle", prefix=prefix)

    assert [
        (item.line_number, item.line, item.match_start, item.match_end)
        for item in page.items
    ] == _canonical_raw_rg_matches(raw_operand, "needle")
    assert len(page.items) == 1000
    assert advances[0][0] == 0
    assert all(previous_end == start for (_, previous_end), (start, _) in zip(
        advances, advances[1:]
    ))
    assert sum(end - start for start, end in advances) == advances[-1][1]


@pytest.mark.parametrize("line_number", [None, "2", 1.0, [], {}, True, 0, -1])
def test_grep_match_rejects_malformed_line_number(line_number):
    snapshot = store_module._GrepFileSnapshot(
        logical_path="local_files/root/notes.md",
        tree_path=Path("notes.md"),
        data=b"needle\n",
        content_hash="sha256:" + hashlib.sha256(b"needle\n").hexdigest(),
        path_identity="stat:1:2:7:3:4",
        catalog_mismatch=False,
        verified=True,
    )
    event = {
        "type": "match",
        "data": {
            "path": {"text": "notes.md"},
            "line_number": line_number,
            "absolute_offset": 0,
            "lines": {"text": "needle\n"},
            "submatches": [{"start": 0, "end": 6}],
        },
    }

    with pytest.raises(RuntimeError, match="invalid JSON"):
        store_module._verified_grep_match(event, snapshot)


def test_grep_rejects_old_line_number_after_same_offset_replacement(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/notes.md"
    tree_path = store._tree_path("user-1", path)
    tree_path.parent.mkdir(parents=True)
    tree_path.write_bytes(b"abc\nneedle\n")
    original_snapshot = store._snapshot_grep_file
    replaced = False

    def snapshot_replacement(user_id, logical_path, matched_path, deadline):
        nonlocal replaced
        if not replaced:
            replaced = True
            matched_path.write_bytes(b"a\nb\nneedle\n")
        return original_snapshot(user_id, logical_path, matched_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", snapshot_replacement)

    page = store.grep("user-1", "needle", prefix="local_files/root", limit=1)

    assert page.items == []
    assert page.stopped_by == "catalog_mismatch"
    assert page.next_cursor is None


def test_grep_does_not_continue_past_writer_replaced_match(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    a_path = "local_files/root/a.md"
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(a_path, "inode-a", "alpha\nneedle old\n"),
            _put("local_files/root/b.md", "inode-b", "needle b\n"),
        ],
    )
    original_snapshot = store._snapshot_grep_file
    replaced = False

    def replace_a_after_ripgrep_event(user_id, logical_path, matched_path, deadline):
        nonlocal replaced
        if logical_path == a_path and not replaced:
            replaced = True
            store.submit(
                "user-1",
                "writer-1",
                [_put(a_path, "inode-a", "needle current\n")],
            )
        return original_snapshot(user_id, logical_path, matched_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", replace_a_after_ripgrep_event)

    page = store.grep(
        "user-1", "needle", prefix="local_files/root", limit=1
    )

    assert replaced is True
    assert page.items == []
    assert page.complete is False
    assert page.stopped_by == "catalog_mismatch"
    assert page.next_cursor is None


def test_grep_returns_limit_without_waiting_for_rg_eof(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    termination_marker = tmp_path / "rg-termination"
    fake_rg.write_text(
        """#!/usr/bin/env python3
import json
import os
import signal
import sys
import time

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

target = sys.argv[-1]
if os.path.basename(target) == "null":
    raise SystemExit(1)
path = next(
    os.path.join(directory, name)
    for directory, _, names in os.walk(target)
    for name in names
)

marker = __TERMINATION_MARKER__
line_number = 0


def record_termination(signum, frame):
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write(f"terminated:{line_number}")
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, record_termination)

with open(path, encoding="utf-8") as handle:
    absolute_offset = 0
    for line_number, line in enumerate(handle, start=1):
        payload = {
            "type": "match",
            "data": {
                "path": {"text": path},
                "line_number": line_number,
                "absolute_offset": absolute_offset,
                "lines": {"text": line},
                "submatches": [{"start": 0, "end": 6}],
            },
        }
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()
        absolute_offset += len(line.encode())
        if line_number == 3:
            time.sleep(5)

with open(marker, "w", encoding="utf-8") as handle:
    handle.write("eof")
""".replace("__TERMINATION_MARKER__", repr(str(termination_marker))),
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    )

    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                "local_files/root/notes.md",
                "inode-1",
                "".join(f"needle {line_number}\n" for line_number in range(1000)),
            )
        ],
    )

    matches = store.grep("user-1", ".", prefix="local_files/root", limit=3)

    assert matches.complete is False
    assert matches.stopped_by == "limit"
    assert [match.line_number for match in matches.items] == [1, 2, 3]
    assert termination_marker.read_text(encoding="utf-8") == "terminated:3"


def test_grep_suppresses_match_when_catalog_hash_disagrees(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/a.md"
    store.submit(
        "user-1",
        "writer-1",
        [_put(path, "inode-a", "needle original\n")],
    )
    store._tree_path("user-1", path).write_text("needle changed\n")

    page = store.grep("user-1", "needle", prefix="local_files/root")

    assert page.items == []
    assert page.complete is False
    assert page.stopped_by == "catalog_mismatch"


@pytest.mark.parametrize(
    ("stream", "diagnostic"),
    [
        ("stderr", b"rg: failed\n"),
        ("stderr", b"\xff"),
        ("stdout", b'{"type":\n'),
    ],
)
def test_grep_maps_diagnostics_before_limit_to_failure(
    tmp_path, monkeypatch, stream, diagnostic
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    fake_rg.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

path = sys.argv[-1]
if os.path.basename(path) == "null":
    raise SystemExit(1)

sys.__STREAM__.buffer.write(__DIAGNOSTIC__)
sys.__STREAM__.buffer.flush()
event = {
    "type": "match",
    "data": {
        "path": {"text": path},
        "line_number": 1,
        "absolute_offset": 0,
        "lines": {"text": "needle\\n"},
        "submatches": [{"start": 0, "end": 6}],
    },
}
sys.stdout.write(json.dumps(event) + "\\n")
sys.stdout.flush()
""".replace("__STREAM__", stream).replace("__DIAGNOSTIC__", repr(diagnostic)),
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/a.md", "inode-a", "needle\n")],
    )

    with pytest.raises(RuntimeError, match="ctxfs grep failed"):
        store.grep("user-1", "needle", prefix="local_files/root", limit=1)


@pytest.mark.parametrize("disk_only", [False, True])
def test_grep_limit_does_not_read_later_files(tmp_path, monkeypatch, disk_only):
    store = CtxfsStore(tmp_path / "ctxfs")
    logical_paths = [f"local_files/root/{name}.md" for name in ("a", "b")]
    if disk_only:
        for logical_path in logical_paths:
            tree_path = store._tree_path("user-1", logical_path)
            tree_path.parent.mkdir(parents=True, exist_ok=True)
            tree_path.write_text("needle\n")
    else:
        store.register_prefix("user-1", "writer-1", "local_files/root")
        store.submit(
            "user-1",
            "writer-1",
            [
                _put(logical_path, f"inode-{index}", "needle\n")
                for index, logical_path in enumerate(logical_paths)
            ],
        )
    original_snapshot = store._snapshot_grep_file
    snapshotted = []
    first_path = store._tree_path("user-1", logical_paths[0])
    later_path = store._tree_path("user-1", logical_paths[1])

    def record_snapshot(user_id, logical_path, tree_path, deadline):
        snapshotted.append(tree_path)
        if tree_path == later_path:
            raise AssertionError("grep read a file after satisfying the limit")
        return original_snapshot(user_id, logical_path, tree_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", record_snapshot)

    page = store.grep("user-1", "needle", prefix="local_files/root", limit=1)

    assert page.stopped_by == "limit"
    assert snapshotted == [first_path]


def test_grep_timeout_does_not_inventory_whole_catalog(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(f"local_files/root/{index:03}.md", f"inode-{index}", "haystack\n")
            for index in range(20)
        ],
    )
    original_iter = store._iter_entries_under_prefix
    inventoried = 0

    def counted_entries(*args):
        nonlocal inventoried
        for entry in original_iter(*args):
            inventoried += 1
            yield entry

    real_monotonic = time.monotonic
    ticks = iter(index * 0.02 for index in range(1000))
    monkeypatch.setattr(store, "_iter_entries_under_prefix", counted_entries)
    monkeypatch.setattr(store_module.time, "monotonic", lambda: next(ticks))

    page = store.grep(
        "user-1", "needl[e]", prefix="local_files/root", timeout_seconds=0.1
    )

    assert page.stopped_by == "timeout"
    assert page.next_cursor is not None
    assert inventoried < 20

    monkeypatch.setattr(store_module.time, "monotonic", real_monotonic)
    resumed = store.grep(
        "user-1",
        "needl[e]",
        prefix="local_files/root",
        cursor=page.next_cursor,
    )
    assert resumed.complete is True


def test_grep_hash_timeout_resumes_before_reading_file(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/a.md", "inode-a", "needle\n")],
    )
    original_snapshot = store._snapshot_grep_file
    attempts = 0

    def timeout_once(user_id, logical_path, tree_path, deadline):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return original_snapshot(user_id, logical_path, tree_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", timeout_once)
    first = store.grep("user-1", "needle", prefix="local_files/root")

    assert first.stopped_by == "timeout"
    assert first.next_cursor is not None
    resumed = store.grep(
        "user-1", "needle", prefix="local_files/root", cursor=first.next_cursor
    )
    assert [match.line for match in resumed.items] == ["needle"]


def test_grep_catalog_mutation_is_reported_without_unverified_match(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/a.md"
    store.submit("user-1", "writer-1", [_put(path, "inode-a", "needle\n")])
    store._tree_path("user-1", path).write_text("changed\n")
    page = store.grep("user-1", ".", prefix="local_files/root")

    assert page.items == []
    assert page.stopped_by == "catalog_mismatch"


def test_grep_disk_inventory_timeout_resumes_disk_only_file(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    disk_path = store._tree_path("user-1", "local_files/root/a.md")
    disk_path.parent.mkdir(parents=True)
    disk_path.write_text("needle\n")
    real_monotonic = time.monotonic
    ticks = iter((0.0, 0.2))
    monkeypatch.setattr(store_module.time, "monotonic", lambda: next(ticks))

    first = store.grep(
        "user-1", "needl[e]", prefix="local_files/root", timeout_seconds=0.1
    )

    assert first.stopped_by == "timeout"
    assert first.next_cursor is not None
    monkeypatch.setattr(store_module.time, "monotonic", real_monotonic)
    resumed = store.grep(
        "user-1", "needl[e]", prefix="local_files/root", cursor=first.next_cursor
    )
    assert [match.line for match in resumed.items] == ["needle"]
    assert resumed.stopped_by == "catalog_mismatch"


def test_grep_search_start_cursor_replays_changed_disk_only_file(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    disk_path = store._tree_path("user-1", "local_files/root/a.md")
    disk_path.parent.mkdir(parents=True)
    disk_path.write_text("needle\n")
    real_monotonic = time.monotonic
    ticks = iter((0.0, 0.0, 0.2))
    monkeypatch.setattr(store_module.time, "monotonic", lambda: next(ticks))

    first = store.grep(
        "user-1", ".", prefix="local_files/root", timeout_seconds=0.1
    )

    assert first.items == []
    assert first.stopped_by == "timeout"
    assert first.next_cursor is not None
    cursor = store_module._decode_grep_cursor(first.next_cursor)
    assert cursor.mode == "search_start"
    disk_path.write_text("changed content\n")
    monkeypatch.setattr(store_module.time, "monotonic", real_monotonic)

    resumed = store.grep(
        "user-1",
        ".",
        prefix="local_files/root",
        cursor=first.next_cursor,
    )
    found = [*first.items, *resumed.items]
    assert [match.line for match in found] == ["changed content"]
    assert resumed.stopped_by == "catalog_mismatch"


def test_grep_pages_resume_without_gaps_or_duplicates(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/a.md", "inode-a", "needle one\nneedle two\n"),
            _put("local_files/root/b.md", "inode-b", "needle three\n"),
        ],
    )

    cursor = None
    found = []
    while True:
        page = store.grep(
            "user-1",
            "needle",
            prefix="local_files/root",
            limit=1,
            cursor=cursor,
        )
        found.extend((match.path, match.line_number) for match in page.items)
        if page.complete:
            break
        assert page.stopped_by == "limit"
        assert page.next_cursor is not None
        cursor = page.next_cursor

    assert found == [
        ("local_files/root/a.md", 1),
        ("local_files/root/a.md", 2),
        ("local_files/root/b.md", 1),
    ]


def test_grep_limit_pages_snapshot_only_anchor_and_new_file_and_carry_mismatch(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/b.md", "inode-b", "needle b\n"),
            _put("local_files/root/c.md", "inode-c", "needle c\n"),
        ],
    )
    disk_only = store._tree_path("user-1", "local_files/root/a.md")
    disk_only.write_text("needle a\n")

    original_snapshot = store._snapshot_grep_file
    page_snapshots: list[list[str]] = []
    current_snapshots: list[str] = []

    def counted_snapshot(user_id, logical_path, tree_path, deadline):
        current_snapshots.append(logical_path)
        return original_snapshot(user_id, logical_path, tree_path, deadline)

    monkeypatch.setattr(store, "_snapshot_grep_file", counted_snapshot)
    cursor = None
    found = []
    pages = []
    while True:
        current_snapshots = []
        page = store.grep(
            "user-1",
            "needle",
            prefix="local_files/root",
            limit=1,
            cursor=cursor,
        )
        page_snapshots.append(current_snapshots)
        pages.append(page)
        found.extend((match.path, match.line_number) for match in page.items)
        if page.next_cursor is None:
            break
        payload = json.loads(
            base64.urlsafe_b64decode(
                page.next_cursor + "=" * (-len(page.next_cursor) % 4)
            )
        )
        assert payload["v"] == 3
        assert payload["c"] is True
        cursor = page.next_cursor

    assert found == [
        ("local_files/root/a.md", 1),
        ("local_files/root/b.md", 1),
        ("local_files/root/c.md", 1),
    ]
    assert page_snapshots == [
        ["local_files/root/a.md"],
        ["local_files/root/a.md", "local_files/root/b.md"],
        ["local_files/root/b.md", "local_files/root/c.md"],
        ["local_files/root/c.md"],
    ]
    assert [page.stopped_by for page in pages] == [
        "limit",
        "limit",
        "limit",
        "catalog_mismatch",
    ]


@pytest.mark.parametrize(
    ("mode", "path", "content", "anchor"),
    [
        ("search_start", "", None, None),
        ("file_start", "a.md", "haystack\n", None),
        ("after_match", "a.md", "needle anchor\n", (1, 0, 6)),
    ],
)
def test_grep_v3_cursor_modes_preserve_carried_catalog_mismatch_at_terminal(
    tmp_path, mode, path, content, anchor
):
    store = CtxfsStore(tmp_path / "ctxfs")
    prefix = "local_files/root"
    store.register_prefix("user-1", "writer-1", prefix)
    store._tree_path("user-1", prefix).mkdir(parents=True, exist_ok=True)
    content_hash = None
    if path:
        logical_path = f"{prefix}/{path}"
        store.submit(
            "user-1",
            "writer-1",
            [_put(logical_path, "inode-a", content)],
        )
        content_hash = store.stat("user-1", logical_path).content_hash
    cursor = store_module._encode_grep_cursor(
        store_module._GrepCursor(
            prefix_hash=f"sha256:{hashlib.sha256(prefix.encode()).hexdigest()}",
            pattern_hash=f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
            path=path,
            content_hash=content_hash,
            mode=mode,
            anchor=anchor,
            catalog_mismatch=True,
        )
    )

    terminal = store.grep(
        "user-1", "needle", prefix=prefix, cursor=cursor
    )

    assert terminal.items == []
    assert terminal.complete is False
    assert terminal.stopped_by == "catalog_mismatch"
    assert terminal.next_cursor is None


@pytest.mark.parametrize(
    ("mode", "path", "content", "anchor"),
    [
        ("search_start", "", None, None),
        ("file_start", "a.md", "haystack\n", None),
        ("after_match", "a.md", "needle anchor\n", (1, 0, 6)),
    ],
)
def test_grep_v3_cursor_modes_preserve_carried_catalog_mismatch_on_timeout(
    tmp_path, monkeypatch, mode, path, content, anchor
):
    store = CtxfsStore(tmp_path / "ctxfs")
    prefix = "local_files/root"
    store.register_prefix("user-1", "writer-1", prefix)
    store._tree_path("user-1", prefix).mkdir(parents=True, exist_ok=True)
    content_hash = None
    if path:
        logical_path = f"{prefix}/{path}"
        store.submit(
            "user-1",
            "writer-1",
            [_put(logical_path, "inode-a", content)],
        )
        content_hash = store.stat("user-1", logical_path).content_hash
    cursor = store_module._encode_grep_cursor(
        store_module._GrepCursor(
            prefix_hash=f"sha256:{hashlib.sha256(prefix.encode()).hexdigest()}",
            pattern_hash=f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
            path=path,
            content_hash=content_hash,
            mode=mode,
            anchor=anchor,
            catalog_mismatch=True,
        )
    )
    monotonic_values = iter([0.0, 0.0, 61.0])
    monkeypatch.setattr(store_module.time, "monotonic", lambda: next(monotonic_values))

    timed_out = store.grep(
        "user-1",
        "needle",
        prefix=prefix,
        cursor=cursor,
        timeout_seconds=60,
    )

    assert timed_out.items == []
    assert timed_out.complete is False
    assert timed_out.stopped_by == "timeout"
    assert timed_out.next_cursor is not None
    resumed = store_module._decode_grep_cursor(timed_out.next_cursor)
    assert resumed.catalog_mismatch is True


def test_grep_resume_carries_catalog_mismatch_before_anchor(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                "local_files/root/b.md",
                "inode-b",
                "needle one\nneedle two\n",
            )
        ],
    )
    disk_only = store._tree_path("user-1", "local_files/root/a.md")
    disk_only.write_text("needle disk only\n")

    first = store.grep(
        "user-1", "needle", prefix="local_files/root", limit=2
    )
    assert [(match.path, match.line_number) for match in first.items] == [
        ("local_files/root/a.md", 1),
        ("local_files/root/b.md", 1),
    ]
    assert first.stopped_by == "limit"
    assert first.next_cursor is not None

    terminal = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        limit=2,
        cursor=first.next_cursor,
    )

    assert [(match.path, match.line_number) for match in terminal.items] == [
        ("local_files/root/b.md", 2)
    ]
    assert terminal.complete is False
    assert terminal.stopped_by == "catalog_mismatch"
    assert terminal.next_cursor is None


@pytest.mark.parametrize("disk_only", [False, True])
def test_grep_timeout_while_seeking_resume_keeps_cursor(
    tmp_path, monkeypatch, disk_only
):
    store = CtxfsStore(tmp_path / "ctxfs")
    paths = [f"local_files/root/{name}.md" for name in ("a", "b", "c")]
    if disk_only:
        for path in paths:
            tree_path = store._tree_path("user-1", path)
            tree_path.parent.mkdir(parents=True, exist_ok=True)
            tree_path.write_text(f"needle {path}\n")
    else:
        store.register_prefix("user-1", "writer-1", "local_files/root")
        store.submit(
            "user-1",
            "writer-1",
            [
                _put(path, f"inode-{index}", f"needle {path}\n")
                for index, path in enumerate(paths)
            ],
        )

    pattern = "needl[e]" if disk_only else "needle"
    first = store.grep("user-1", pattern, prefix="local_files/root", limit=2)
    assert [match.path for match in first.items] == paths[:2]
    assert first.next_cursor is not None

    real_monotonic = time.monotonic
    ticks = iter((0.0, 0.2))
    monkeypatch.setattr(store_module.time, "monotonic", lambda: next(ticks))
    timed_out = store.grep(
        "user-1",
        pattern,
        prefix="local_files/root",
        timeout_seconds=0.1,
        cursor=first.next_cursor,
    )
    assert timed_out.items == []
    assert timed_out.stopped_by == "timeout"
    assert timed_out.next_cursor == first.next_cursor

    monkeypatch.setattr(store_module.time, "monotonic", real_monotonic)
    resumed = store.grep(
        "user-1",
        pattern,
        prefix="local_files/root",
        cursor=timed_out.next_cursor,
    )
    found = [*first.items, *timed_out.items, *resumed.items]
    assert [match.path for match in found] == paths


def test_grep_timeout_before_resume_anchor_keeps_cursor(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(
                "local_files/root/a.md",
                "inode-a",
                "needle one\nneedle two\nneedle three\n",
            ),
            _put("local_files/root/b.md", "inode-b", "needle four\n"),
        ],
    )
    first = store.grep("user-1", "needle", prefix="local_files/root", limit=2)
    assert [(match.path, match.line_number) for match in first.items] == [
        ("local_files/root/a.md", 1),
        ("local_files/root/a.md", 2),
    ]
    assert first.next_cursor is not None

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    fake_rg.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

paths = sys.argv[sys.argv.index("--") + 1:]
if len(paths) == 1 and os.path.basename(paths[0]) == "null":
    raise SystemExit(1)

path = paths[0]
events = [
    {"type": "begin", "data": {"path": {"text": path}}},
    {
        "type": "match",
        "data": {
            "path": {"text": path},
            "line_number": 1,
            "absolute_offset": 0,
            "lines": {"text": "needle one\\n"},
            "submatches": [{"start": 0, "end": 6}],
        },
    },
]
for event in events:
    print(json.dumps(event), flush=True)
time.sleep(5)
""",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    original_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{original_path}")

    timed_out = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        timeout_seconds=0.5,
        cursor=first.next_cursor,
    )

    assert timed_out.items == []
    assert timed_out.complete is False
    assert timed_out.stopped_by == "timeout"
    assert timed_out.next_cursor == first.next_cursor

    monkeypatch.setenv("PATH", original_path)
    resumed = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        cursor=timed_out.next_cursor,
    )
    found = [*first.items, *timed_out.items, *resumed.items]
    assert [(match.path, match.line_number) for match in found] == [
        ("local_files/root/a.md", 1),
        ("local_files/root/a.md", 2),
        ("local_files/root/a.md", 3),
        ("local_files/root/b.md", 1),
    ]
    assert resumed.complete is True


def test_grep_cursor_rejects_changed_file_and_different_query(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/a.md"
    store.submit(
        "user-1",
        "writer-1",
        [_put(path, "inode-a", "needle one\nneedle two\n")],
    )
    first = store.grep("user-1", "needle", prefix="local_files/root", limit=1)
    assert first.next_cursor is not None

    with pytest.raises(ValueError, match="does not match"):
        store.grep(
            "user-1",
            "different",
            prefix="local_files/root",
            cursor=first.next_cursor,
        )
    with pytest.raises(ValueError, match="does not match"):
        store.grep(
            "user-1",
            "needle",
            prefix="local_files",
            cursor=first.next_cursor,
        )

    store.submit(
        "user-1",
        "writer-1",
        [
            _put(path, "inode-a", "needle changed\n").model_copy(
                update={"source_version": "v2"}
            )
        ],
    )
    with pytest.raises(ValueError, match="stale"):
        store.grep(
            "user-1",
            "needle",
            prefix="local_files/root",
            cursor=first.next_cursor,
        )


def test_grep_cursor_stays_bounded_for_long_prefix_and_resumes_gap_free(
    tmp_path,
):
    store = CtxfsStore(tmp_path / "ctxfs")
    prefix = "/".join(f"segment-{index:02d}-{'x' * 40}" for index in range(6))
    path = f"{prefix}/notes.md"
    store.register_prefix("user-1", "writer-1", prefix)
    store.submit(
        "user-1",
        "writer-1",
        [_put(path, "inode-a", "needle one\nneedle two\n")],
    )

    first = store.grep("user-1", "needle", prefix=prefix, limit=1)

    assert [match.line for match in first.items] == ["needle one"]
    assert first.next_cursor is not None
    assert len(first.next_cursor) <= store_module.GREP_MAX_CURSOR_BYTES

    second = store.grep(
        "user-1", "needle", prefix=prefix, limit=1, cursor=first.next_cursor
    )

    assert [match.line for match in second.items] == ["needle two"]


@pytest.mark.parametrize("disk_only", [False, True])
def test_grep_cursor_rejects_absent_anchor_when_pattern_has_no_matches(
    tmp_path, monkeypatch, disk_only
):
    store = CtxfsStore(tmp_path / "ctxfs")
    path = "local_files/root/a.md"
    if disk_only:
        tree_path = store._tree_path("user-1", path)
        tree_path.parent.mkdir(parents=True)
        tree_path.write_text("haystack\n")
    else:
        store.register_prefix("user-1", "writer-1", "local_files/root")
        store.submit(
            "user-1",
            "writer-1",
            [_put(path, "inode-a", "haystack\n")],
        )
    disk_content_hash = f"sha256:{hashlib.sha256(b'haystack' + bytes([10])).hexdigest()}"
    content_hash = (
        store.stat("user-1", path).content_hash
        if not disk_only
        else disk_content_hash
    )
    payload = {
        "v": 3,
        "p": f"sha256:{hashlib.sha256(b'local_files/root').hexdigest()}",
        "q": f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
        "r": "a.md",
        "h": content_hash,
        "m": "after_match",
        "a": [1, 0, 6],
        "c": False,
    }
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    with pytest.raises(ValueError, match="cursor is stale"):
        store.grep("user-1", "needle", prefix="local_files/root", cursor=cursor)


def test_grep_cursor_rejects_boolean_version(tmp_path):
    payload = {
        "v": True,
        "p": f"sha256:{hashlib.sha256(b'').hexdigest()}",
        "q": f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
        "r": "",
        "h": None,
        "m": "search_start",
        "a": None,
    }
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    store = CtxfsStore(tmp_path / "ctxfs")

    with pytest.raises(ValueError, match="invalid ctxfs grep cursor"):
        store.grep("user-1", "needle", cursor=cursor)


def test_grep_cursor_rejects_pre_release_v2_format(tmp_path):
    payload = {
        "v": 2,
        "p": f"sha256:{hashlib.sha256(b'').hexdigest()}",
        "q": f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
        "r": "",
        "h": None,
        "m": "search_start",
        "a": None,
    }
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    store = CtxfsStore(tmp_path / "ctxfs")

    with pytest.raises(ValueError, match="invalid ctxfs grep cursor"):
        store.grep("user-1", "needle", cursor=cursor)


def test_grep_cursor_rejects_file_start_without_disk_identity(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/a.md", "inode-a", "needle first\n"),
            _put("local_files/root/b.md", "inode-b", "needle second\n"),
        ],
    )
    payload = {
        "v": 3,
        "p": f"sha256:{hashlib.sha256(b'local_files/root').hexdigest()}",
        "q": f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
        "r": "b.md",
        "h": None,
        "m": "file_start",
        "a": None,
        "c": False,
    }
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    with pytest.raises(ValueError, match="invalid ctxfs grep cursor"):
        store.grep("user-1", "needle", prefix="local_files/root", cursor=cursor)


@pytest.mark.parametrize("identity_kind", ["content_hash", "stat_identity"])
def test_grep_file_start_cursor_resumes_after_unchanged_no_match_file(
    tmp_path, identity_kind
):
    store = CtxfsStore(tmp_path / "ctxfs")
    prefix = "local_files/root"
    resume_path = f"{prefix}/a.md"
    later_path = f"{prefix}/b.md"
    store.register_prefix("user-1", "writer-1", prefix)
    store.submit(
        "user-1",
        "writer-1",
        [_put(later_path, "inode-b", "needle later\n")],
    )
    resume_tree_path = store._tree_path("user-1", resume_path)
    if identity_kind == "content_hash":
        store.submit(
            "user-1",
            "writer-1",
            [_put(resume_path, "inode-a", "haystack\n")],
        )
        identity = store.stat("user-1", resume_path).content_hash
    else:
        resume_tree_path.parent.mkdir(parents=True, exist_ok=True)
        resume_tree_path.write_text("haystack\n")
        identity = store_module._path_identity_from_stat(resume_tree_path.stat())
    cursor = store_module._encode_grep_cursor(
        store_module._GrepCursor(
            prefix_hash=f"sha256:{hashlib.sha256(prefix.encode()).hexdigest()}",
            pattern_hash=f"sha256:{hashlib.sha256(b'needle').hexdigest()}",
            path="a.md",
            content_hash=identity,
            mode="file_start",
        )
    )

    resumed = store.grep(
        "user-1", "needle", prefix=prefix, cursor=cursor
    )

    assert [(item.path, item.line) for item in resumed.items] == [
        (later_path, "needle later")
    ]
    assert resumed.stopped_by == (
        None if identity_kind == "content_hash" else "catalog_mismatch"
    )

    resume_tree_path.write_text("mutated haystack\n")
    with pytest.raises(ValueError, match="cursor is stale"):
        store.grep("user-1", "needle", prefix=prefix, cursor=cursor)


@pytest.mark.parametrize(
    "timeout_seconds", [0, 0.09, 60.01, float("nan"), float("inf")]
)
def test_grep_rejects_invalid_timeout(tmp_path, timeout_seconds):
    store = CtxfsStore(tmp_path / "ctxfs")
    with pytest.raises(ValueError, match="timeout_seconds"):
        store.grep("user-1", "needle", timeout_seconds=timeout_seconds)


def test_grep_timeout_cursor_retries_interrupted_file(tmp_path, monkeypatch):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/a.md", "inode-a", "needle\n")],
    )
    original = store._grep_tree_target
    timed_out = True

    def grep_once_then_succeed(
        user_id,
        pattern,
        target,
        prefix,
        prefix_hash,
        pattern_hash,
        deadline,
        match_limit,
        **kwargs,
    ):
        nonlocal timed_out
        if timed_out:
            timed_out = False
            deadline = time.monotonic() - 1
        return original(
            user_id,
            pattern,
            target,
            prefix,
            prefix_hash,
            pattern_hash,
            deadline,
            match_limit,
            **kwargs,
        )

    monkeypatch.setattr(store, "_grep_tree_target", grep_once_then_succeed)
    first = store.grep("user-1", "needle", prefix="local_files/root")
    assert first.stopped_by == "timeout"
    assert first.next_cursor is not None

    second = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        cursor=first.next_cursor,
    )
    assert [match.line for match in second.items] == ["needle"]
    assert second.complete is True
    assert second.next_cursor is None


def test_grep_timeout_after_match_resumes_mid_batch_without_duplicates(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/a.md", "inode-a", "needle one\nneedle two\n"),
            _put("local_files/root/b.md", "inode-b", "needle three\n"),
        ],
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    fake_rg.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

paths = sys.argv[sys.argv.index("--") + 1:]
if len(paths) == 1 and os.path.basename(paths[0]) == "null":
    raise SystemExit(1)

target = paths[0]
path = sorted(
    os.path.join(directory, name)
    for directory, _, names in os.walk(target)
    for name in names
)[0]
events = [
    {"type": "begin", "data": {"path": {"text": path}}},
    {
        "type": "match",
        "data": {
            "path": {"text": path},
            "line_number": 1,
            "absolute_offset": 0,
            "lines": {"text": "needle one\\n"},
            "submatches": [{"start": 0, "end": 6}],
        },
    },
]
for event in events:
    print(json.dumps(event), flush=True)
time.sleep(5)
""",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    original_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{original_path}")

    first = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        timeout_seconds=0.5,
    )

    assert [(match.path, match.line_number) for match in first.items] == [
        ("local_files/root/a.md", 1)
    ]
    assert first.stopped_by == "timeout"
    assert first.next_cursor is not None

    monkeypatch.setenv("PATH", original_path)
    second = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        cursor=first.next_cursor,
    )

    found = [*first.items, *second.items]
    assert [(match.path, match.line_number) for match in found] == [
        ("local_files/root/a.md", 1),
        ("local_files/root/a.md", 2),
        ("local_files/root/b.md", 1),
    ]
    assert second.complete is True


def test_grep_timeout_after_begin_retries_active_file_without_gaps(
    tmp_path, monkeypatch
):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [
            _put("local_files/root/a.md", "inode-a", "haystack\n"),
            _put("local_files/root/b.md", "inode-b", "needle one\n"),
            _put("local_files/root/c.md", "inode-c", "needle two\n"),
        ],
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    fake_rg.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

paths = sys.argv[sys.argv.index("--") + 1:]
if len(paths) == 1 and os.path.basename(paths[0]) == "null":
    raise SystemExit(1)

target = paths[0]
path = sorted(
    os.path.join(directory, name)
    for directory, _, names in os.walk(target)
    for name in names
)[1]
print(json.dumps({"type": "begin", "data": {"path": {"text": path}}}),
      flush=True)
time.sleep(5)
""",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    original_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{original_path}")

    timed_out = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        timeout_seconds=0.5,
    )

    assert timed_out.items == []
    assert timed_out.stopped_by == "timeout"
    assert timed_out.next_cursor is not None
    cursor = store_module._decode_grep_cursor(timed_out.next_cursor)
    assert cursor.path == ""
    assert cursor.mode == "search_start"
    assert cursor.anchor is None

    monkeypatch.setenv("PATH", original_path)
    resumed = store.grep(
        "user-1",
        "needle",
        prefix="local_files/root",
        cursor=timed_out.next_cursor,
    )

    found = [*timed_out.items, *resumed.items]
    assert [(match.path, match.line_number) for match in found] == [
        ("local_files/root/b.md", 1),
        ("local_files/root/c.md", 1),
    ]
    assert resumed.complete is True


def test_grep_stops_on_oversized_rg_json_record(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rg = fake_bin / "rg"
    fake_rg.write_text(
        f"""#!/usr/bin/env python3
import os
import sys
import time

if "--version" in sys.argv:
    print("ripgrep 13.0.0")
    raise SystemExit(0)

path = sys.argv[-1]
if os.path.basename(path) == "null":
    raise SystemExit(1)

sys.stdout.buffer.write(b"{{" * {GREP_MAX_JSON_RECORD_BYTES + 1})
sys.stdout.buffer.flush()
time.sleep(5)
""",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    )

    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/notes.md", "inode-1", "needle\n")],
    )

    started = time.monotonic()
    matches = store.grep("user-1", "needle", prefix="local_files/root", limit=3)
    elapsed = time.monotonic() - started

    assert matches.items == []
    assert matches.complete is False
    assert matches.stopped_by == "max_bytes"
    assert elapsed < 1.0


def test_dependent_move_batch_vacates_destinations_before_filling(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path_a = "local_files/root/a.md"
    path_b = "local_files/root/b.md"
    path_c = "local_files/root/c.md"
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(path_a, "inode-a", "alpha"),
            _put(path_b, "inode-b", "beta"),
        ],
    )
    entry_a = store.stat("user-1", path_a)
    entry_b = store.stat("user-1", path_b)
    assert entry_a is not None
    assert entry_b is not None

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-a",
                path=path_b,
                source_version="v2",
                expected_content_hash=entry_a.content_hash,
            ),
            MoveOperation(
                source_key="inode-b",
                path=path_c,
                source_version="v2",
                expected_content_hash=entry_b.content_hash,
            ),
        ],
    )

    assert submission.state == "applied"
    assert store.stat("user-1", path_a) is None
    assert store.read("user-1", path_b).text == "alpha"
    assert store.read("user-1", path_c).text == "beta"


def test_move_cycle_uses_temporary_path(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path_a = "local_files/root/a.md"
    path_b = "local_files/root/b.md"
    store.submit(
        "user-1",
        "writer-1",
        [
            _put(path_a, "inode-a", "alpha"),
            _put(path_b, "inode-b", "beta"),
        ],
    )
    entry_a = store.stat("user-1", path_a)
    entry_b = store.stat("user-1", path_b)
    assert entry_a is not None
    assert entry_b is not None

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            MoveOperation(
                source_key="inode-a",
                path=path_b,
                source_version="v2",
                expected_content_hash=entry_a.content_hash,
            ),
            MoveOperation(
                source_key="inode-b",
                path=path_a,
                source_version="v2",
                expected_content_hash=entry_b.content_hash,
            ),
        ],
    )

    assert submission.state == "applied"
    assert store.read("user-1", path_a).text == "beta"
    assert store.read("user-1", path_b).text == "alpha"
    alpha_matches = store.grep("user-1", "alpha", prefix="local_files/root")
    beta_matches = store.grep("user-1", "beta", prefix="local_files/root")
    assert [match.path for match in alpha_matches.items] == [path_b]
    assert alpha_matches.complete is True
    assert [match.path for match in beta_matches.items] == [path_a]
    assert beta_matches.complete is True


def test_duplicate_move_source_key_fails_before_mutation(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    source_path = "local_files/root/source.md"
    first_path = "local_files/root/first.md"
    second_path = "local_files/root/second.md"
    store.submit("user-1", "writer-1", [_put(source_path, "inode-1", "original")])
    entry = store.stat("user-1", source_path)
    assert entry is not None

    with pytest.raises(ValueError, match="duplicate move source_key"):
        store.submit(
            "user-1",
            "writer-1",
            [
                MoveOperation(
                    source_key="inode-1",
                    path=first_path,
                    source_version="v2",
                    expected_content_hash=entry.content_hash,
                ),
                MoveOperation(
                    source_key="inode-1",
                    path=second_path,
                    source_version="v3",
                    expected_content_hash=entry.content_hash,
                ),
            ],
        )

    assert store.read("user-1", source_path).text == "original"
    assert store.stat("user-1", first_path) is None
    assert store.stat("user-1", second_path) is None


def test_deletes_and_moves_run_before_puts(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    source_path = "local_files/root/source.md"
    replacement_path = "local_files/root/replacement.md"
    store.submit(
        "user-1",
        "writer-1",
        [_put(source_path, "inode-old", "old")],
    )
    old = store.stat("user-1", source_path)
    assert old is not None

    submission = store.submit(
        "user-1",
        "writer-1",
        [
            _put(source_path, "inode-new", "new"),
            MoveOperation(
                source_key="inode-old",
                path=replacement_path,
                source_version="v2",
                expected_content_hash=old.content_hash,
            ),
        ],
    )

    assert submission.state == "applied"
    assert store.read("user-1", source_path).text == "new"
    assert store.read("user-1", replacement_path).text == "old"


def test_put_rejects_nul_text_without_tree_or_catalog_entry(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/notes.md"

    with pytest.raises(ValueError, match="NUL"):
        store.submit("user-1", "writer-1", [_put(path, "inode-1", "alpha\x00beta")])

    assert store.stat("user-1", path) is None
    assert store.ls("user-1", "local_files/root").items == []
    with pytest.raises(FileNotFoundError):
        store.read("user-1", path)


def test_put_normalizes_line_endings_before_storing_and_hashing(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    store.register_prefix("user-1", "writer-1", "local_files/root")
    path = "local_files/root/notes.md"
    normalized_text = "alpha\nbeta\ngamma\n"

    store.submit(
        "user-1",
        "writer-1",
        [_put(path, "inode-1", "alpha\r\nbeta\rgamma\r\n")],
    )
    crlf_entry = store.stat("user-1", path)
    assert crlf_entry is not None
    assert store.read("user-1", path).text == normalized_text

    store.submit("user-1", "writer-1", [_put(path, "inode-1", normalized_text)])
    lf_entry = store.stat("user-1", path)
    assert lf_entry is not None

    assert lf_entry.content_hash == crlf_entry.content_hash
    assert lf_entry.size_bytes == crlf_entry.size_bytes
    assert store.read("user-1", path).text == normalized_text


def test_catalog_registration_persists_and_is_idempotent_across_reopen(tmp_path):
    root = tmp_path / "ctxfs"
    store = CtxfsStore(root)
    machine = store.register_machine(
        "user-1",
        local_registration_id="machine-local-1",
        name="Alice's Mac",
        description="Research laptop",
        platform="macOS arm64",
        ctxd_version="0.1.16",
        now=10,
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-local-1",
        name="Documents",
        description="Notes",
        now=11,
    )
    store.close()

    reopened = CtxfsStore(root)
    replayed_machine = reopened.register_machine(
        "user-1",
        local_registration_id="machine-local-1",
        name="Alice's Mac",
        description="Research laptop",
        platform="macOS arm64",
        ctxd_version="0.1.16",
        now=99,
    )
    replayed_folder = reopened.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-local-1",
        name="Documents",
        description="Notes",
        now=99,
    )

    assert replayed_machine == machine
    assert replayed_folder == folder
    assert machine.machine_key == "alice-s-mac"
    assert machine.state is MachineState.UNKNOWN
    assert folder.folder_key == "documents"
    assert folder.state is FolderState.UNKNOWN
    assert reopened.machines("user-1") == [machine]
    assert reopened.folders("user-1", machine.machine_id) == [folder]


def test_catalog_registration_allows_normalized_empty_descriptions_and_replays(
    tmp_path,
):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1",
        local_registration_id="machine-1",
        name="Laptop",
        description="   ",
        platform=" macOS ",
        ctxd_version=" 1.0 ",
        now=10,
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        description="   ",
        now=11,
    )

    assert machine.description == ""
    assert machine.platform == "macOS"
    assert machine.ctxd_version == "1.0"
    assert folder.description == ""
    assert (
        store.register_machine(
            "user-1",
            local_registration_id="machine-1",
            name=" Laptop ",
            description="",
            platform="macOS",
            ctxd_version="1.0",
            now=12,
        )
        == machine
    )
    assert (
        store.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id="folder-1",
            name=" Documents ",
            description="",
            now=12,
        )
        == folder
    )


def test_catalog_keys_are_unique_in_their_intended_scopes(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    first = store.register_machine(
        "user-1", local_registration_id="machine-1", name="Build Laptop", now=10
    )
    second = store.register_machine(
        "user-1", local_registration_id="machine-2", name="Build Laptop", now=11
    )
    other_user = store.register_machine(
        "user-2", local_registration_id="machine-1", name="Build Laptop", now=12
    )
    first_docs = store.register_folder(
        "user-1",
        first.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        now=20,
    )
    first_docs_2 = store.register_folder(
        "user-1",
        first.machine_id,
        local_registration_id="folder-2",
        name="Documents",
        now=21,
    )
    second_docs = store.register_folder(
        "user-1",
        second.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        now=22,
    )

    assert (first.machine_key, second.machine_key, other_user.machine_key) == (
        "build-laptop",
        "build-laptop-2",
        "build-laptop",
    )
    assert (first_docs.folder_key, first_docs_2.folder_key, second_docs.folder_key) == (
        "documents",
        "documents-2",
        "documents",
    )


def test_concurrent_machine_name_collision_allocates_suffix(monkeypatch, tmp_path):
    root = tmp_path / "ctxfs"

    machines = _race_catalog_registrations(
        monkeypatch,
        root,
        ["machine-1", "machine-2"],
        lambda store, registration_id: store.register_machine(
            "user-1",
            local_registration_id=registration_id,
            name="Build Laptop",
            now=10,
        ),
    )

    assert {machine.machine_key for machine in machines} == {
        "build-laptop",
        "build-laptop-2",
    }
    reopened = CtxfsStore(root)
    assert {machine.machine_id for machine in reopened.machines("user-1")} == {
        machine.machine_id for machine in machines
    }


def test_concurrent_machine_registration_replay_converges(monkeypatch, tmp_path):
    root = tmp_path / "ctxfs"

    machines = _race_catalog_registrations(
        monkeypatch,
        root,
        ["machine-1", "machine-1"],
        lambda store, registration_id: store.register_machine(
            "user-1",
            local_registration_id=registration_id,
            name="Build Laptop",
            now=10,
        ),
    )

    assert machines[0] == machines[1]
    reopened = CtxfsStore(root)
    assert reopened.machines("user-1") == [machines[0]]


def test_concurrent_folder_name_collision_allocates_suffix(monkeypatch, tmp_path):
    root = tmp_path / "ctxfs"
    setup_store = CtxfsStore(root)
    machine = setup_store.register_machine(
        "user-1", local_registration_id="machine-1", name="Build Laptop", now=10
    )
    setup_store.close()

    folders = _race_catalog_registrations(
        monkeypatch,
        root,
        ["folder-1", "folder-2"],
        lambda store, registration_id: store.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id=registration_id,
            name="Documents",
            now=11,
        ),
    )

    assert {folder.folder_key for folder in folders} == {
        "documents",
        "documents-2",
    }
    reopened = CtxfsStore(root)
    assert {
        folder.folder_id for folder in reopened.folders("user-1", machine.machine_id)
    } == {folder.folder_id for folder in folders}


def test_concurrent_folder_registration_replay_converges(monkeypatch, tmp_path):
    root = tmp_path / "ctxfs"
    setup_store = CtxfsStore(root)
    machine = setup_store.register_machine(
        "user-1", local_registration_id="machine-1", name="Build Laptop", now=10
    )
    setup_store.close()

    folders = _race_catalog_registrations(
        monkeypatch,
        root,
        ["folder-1", "folder-1"],
        lambda store, registration_id: store.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id=registration_id,
            name="Documents",
            now=11,
        ),
    )

    assert folders[0] == folders[1]
    reopened = CtxfsStore(root)
    assert reopened.folders("user-1", machine.machine_id) == [folders[0]]


def test_catalog_registration_rejects_conflicting_idempotency_reuse(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1", local_registration_id="machine-1", name="Laptop", now=10
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        now=11,
    )

    with pytest.raises(CatalogConflictError):
        store.register_machine(
            "user-1", local_registration_id="machine-1", name="Other", now=12
        )
    with pytest.raises(CatalogConflictError):
        store.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id="folder-1",
            name="Other",
            now=12,
        )

    assert store.machines("user-1") == [machine]
    assert store.folders("user-1", machine.machine_id) == [folder]


def test_catalog_metadata_updates_preserve_identity_and_keys(tmp_path):
    root = tmp_path / "ctxfs"
    store = CtxfsStore(root)
    machine = store.register_machine(
        "user-1",
        local_registration_id="machine-1",
        name="Laptop",
        description="Old",
        now=10,
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        description="Old",
        now=11,
    )

    renamed_machine = store.update_machine_metadata(
        "user-1", machine.machine_id, name="Studio Mac", description=None
    )
    renamed_folder = store.update_folder_metadata(
        "user-1",
        machine.machine_id,
        folder.folder_id,
        name="Research",
        description=None,
    )

    assert renamed_machine.machine_id == machine.machine_id
    assert renamed_machine.machine_key == machine.machine_key
    assert renamed_machine.name == "Studio Mac"
    assert renamed_machine.description is None
    assert renamed_folder.folder_id == folder.folder_id
    assert renamed_folder.folder_key == folder.folder_key
    assert renamed_folder.name == "Research"
    assert renamed_folder.description is None

    store.close()
    reopened = CtxfsStore(root)
    assert (
        reopened.register_machine(
            "user-1",
            local_registration_id="machine-1",
            name="Laptop",
            description="Old",
            now=12,
        )
        == renamed_machine
    )
    assert (
        reopened.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id="folder-1",
            name="Documents",
            description="Old",
            now=12,
        )
        == renamed_folder
    )
    with pytest.raises(CatalogConflictError):
        reopened.register_machine(
            "user-1",
            local_registration_id="machine-1",
            name="Studio Mac",
            description=None,
            now=12,
        )
    with pytest.raises(CatalogConflictError):
        reopened.register_folder(
            "user-1",
            machine.machine_id,
            local_registration_id="folder-1",
            name="Research",
            description=None,
            now=12,
        )


def test_catalog_metadata_updates_allow_normalized_empty_descriptions(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1",
        local_registration_id="machine-1",
        name="Laptop",
        description="Original machine",
        now=10,
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        description="Original folder",
        now=11,
    )

    updated_machine = store.update_machine_metadata(
        "user-1", machine.machine_id, name=" Laptop ", description="   "
    )
    updated_folder = store.update_folder_metadata(
        "user-1",
        machine.machine_id,
        folder.folder_id,
        name=" Documents ",
        description="   ",
    )

    assert updated_machine.description == ""
    assert updated_folder.description == ""
    assert store.machine("user-1", machine.machine_id) == updated_machine
    assert (
        store.folder("user-1", machine.machine_id, folder.folder_id) == updated_folder
    )


def test_catalog_normalizes_fallback_and_bounded_suffixed_keys(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    fallback = store.register_machine(
        "user-1", local_registration_id="machine-1", name="你好 !!!", now=10
    )
    long_name = "A" * 128
    long_first = store.register_machine(
        "user-1", local_registration_id="machine-2", name=long_name, now=11
    )
    long_second = store.register_machine(
        "user-1", local_registration_id="machine-3", name=long_name, now=12
    )

    assert fallback.machine_key == "machine"
    assert len(long_first.machine_key) == 63
    assert len(long_second.machine_key) == 63
    assert long_second.machine_key.endswith("-2")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", " "),
        ("name", "bad\nname"),
        ("name", "n" * 129),
        ("description", "d" * 1025),
        ("description", "bad\tdescription"),
        ("platform", " "),
        ("platform", "bad\tplatform"),
        ("ctxd_version", " "),
        ("ctxd_version", "v" * 129),
        ("local_registration_id", "bad\x7fid"),
    ],
)
def test_machine_registration_validates_catalog_text(tmp_path, field, value):
    store = CtxfsStore(tmp_path / "ctxfs")
    arguments = {
        "local_registration_id": "machine-1",
        "name": "Laptop",
        "description": None,
        "platform": None,
        "ctxd_version": None,
    }
    arguments[field] = value

    with pytest.raises(ValueError):
        store.register_machine("user-1", **arguments)

    assert store.machines("user-1") == []


@pytest.mark.parametrize(
    ("entry_point", "field", "value"),
    [
        ("register_folder", "name", "n" * 129),
        ("register_folder", "name", "bad\nname"),
        ("register_folder", "description", "d" * 1025),
        ("register_folder", "description", "bad\tdescription"),
        ("update_machine_metadata", "name", "n" * 129),
        ("update_machine_metadata", "name", "bad\nname"),
        ("update_machine_metadata", "description", "d" * 1025),
        ("update_machine_metadata", "description", "bad\tdescription"),
        ("update_folder_metadata", "name", "n" * 129),
        ("update_folder_metadata", "name", "bad\nname"),
        ("update_folder_metadata", "description", "d" * 1025),
        ("update_folder_metadata", "description", "bad\tdescription"),
    ],
)
def test_folder_and_metadata_entry_points_reject_invalid_text_without_mutation(
    tmp_path, entry_point, field, value
):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1",
        local_registration_id="machine-1",
        name="Laptop",
        description="Original machine",
        now=10,
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        description="Original folder",
        now=11,
    )
    metadata = {"name": "Updated", "description": "Updated description"}
    metadata[field] = value

    with pytest.raises(ValueError):
        if entry_point == "register_folder":
            store.register_folder(
                "user-1",
                machine.machine_id,
                local_registration_id="folder-2",
                **metadata,
            )
        elif entry_point == "update_machine_metadata":
            store.update_machine_metadata("user-1", machine.machine_id, **metadata)
        else:
            store.update_folder_metadata(
                "user-1", machine.machine_id, folder.folder_id, **metadata
            )

    assert store.machines("user-1") == [machine]
    assert store.folders("user-1", machine.machine_id) == [folder]


def test_catalog_access_is_identity_scoped(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1", local_registration_id="machine-1", name="Laptop", now=10
    )
    folder = store.register_folder(
        "user-1",
        machine.machine_id,
        local_registration_id="folder-1",
        name="Documents",
        now=11,
    )

    calls = [
        lambda: store.machine("user-2", machine.machine_id),
        lambda: store.folder("user-2", machine.machine_id, folder.folder_id),
        lambda: store.folders("user-2", machine.machine_id),
        lambda: store.register_folder(
            "user-2",
            machine.machine_id,
            local_registration_id="folder-2",
            name="Documents",
        ),
        lambda: store.update_machine_metadata(
            "user-2", machine.machine_id, name="Other", description=None
        ),
        lambda: store.update_folder_metadata(
            "user-2",
            machine.machine_id,
            folder.folder_id,
            name="Other",
            description=None,
        ),
    ]
    for call in calls:
        with pytest.raises(KeyError):
            call()


def test_catalog_lists_deterministically_and_preserves_existing_store_flow(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    later = store.register_machine(
        "user-1", local_registration_id="machine-later", name="Later", now=20
    )
    earlier = store.register_machine(
        "user-1", local_registration_id="machine-earlier", name="Earlier", now=10
    )
    later_folder = store.register_folder(
        "user-1",
        earlier.machine_id,
        local_registration_id="folder-later",
        name="Later",
        now=20,
    )
    earlier_folder = store.register_folder(
        "user-1",
        earlier.machine_id,
        local_registration_id="folder-earlier",
        name="Earlier",
        now=10,
    )

    assert store.machines("user-1") == [earlier, later]
    assert store.folders("user-1", earlier.machine_id) == [
        earlier_folder,
        later_folder,
    ]

    store.register_prefix("user-1", "writer-1", "local_files/root")
    store.submit(
        "user-1",
        "writer-1",
        [_put("local_files/root/notes.md", "inode-1", "still works")],
    )
    assert store.read("user-1", "local_files/root/notes.md").text == "still works"


def test_machine_credential_binding_is_compare_and_set_and_identity_scoped(tmp_path):
    store = CtxfsStore(tmp_path / "ctxfs")
    machine = store.register_machine(
        "user-1", local_registration_id="machine-1", name="Laptop", now=10
    )

    bound = store.bind_machine_credential(
        "user-1",
        machine.machine_id,
        expected_key_id=None,
        new_key_id="key-1",
    )
    assert bound.credential_key_id == "key-1"
    with pytest.raises(CatalogBindingConflictError):
        store.bind_machine_credential(
            "user-1",
            machine.machine_id,
            expected_key_id=None,
            new_key_id="key-2",
        )
    with pytest.raises(KeyError):
        store.bind_machine_credential(
            "user-2",
            machine.machine_id,
            expected_key_id="key-1",
            new_key_id="key-2",
        )

    cleared = store.clear_machine_credential(
        "user-1", machine.machine_id, expected_key_id="key-1"
    )
    assert cleared.credential_key_id is None
    assert (
        store.clear_machine_credential(
            "user-1", machine.machine_id, expected_key_id="key-1"
        ).credential_key_id
        is None
    )
