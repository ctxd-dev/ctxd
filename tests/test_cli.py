from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ctxd._metadata import SDK_VERSION
from ctxd.cli import main
from ctxd.config import CtxfsEndpointResolution
from ctxd.exceptions import CtxdAuthError
from ctxd.models import (
    CtxfsBounded,
    CtxfsDirectoryEntry,
    CtxfsEntry,
    CtxfsGrepMatch,
    CtxfsReadLinesResult,
    CtxfsReadResult,
    CtxfsSearchResult,
)


def test_cli_version_prints_sdk_version() -> None:
    stdout = StringIO()
    with redirect_stdout(stdout), pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert stdout.getvalue() == f"ctxd {SDK_VERSION}\n"


def test_cli_help_only_describes_ctxfs_commands() -> None:
    stdout = StringIO()
    with redirect_stdout(stdout), pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    output = stdout.getvalue()
    for command in ("files", "folders", "tracker", "endpoint", "server", "keys"):
        assert command in output
    for removed in ("search", "fetch", "profile", "backend", "install-app"):
        assert removed not in output


def test_status_help_describes_endpoint_health_not_authentication() -> None:
    stdout = StringIO()
    with redirect_stdout(stdout), pytest.raises(SystemExit) as exc:
        main(["status", "--help"])
    assert exc.value.code == 0
    output = stdout.getvalue()
    assert "endpoint health" in output
    assert "default local ctxfs service" in output
    assert "authentication" not in output
    assert "API key" not in output


def test_server_index_status_and_rebuild(tmp_path) -> None:
    root = tmp_path / "ctxfs"
    stdout = StringIO()
    with redirect_stdout(stdout):
        assert main(["server", "index", "--root", str(root), "status", "--json"]) == 0
    status = json.loads(stdout.getvalue())
    assert status["healthy"] is True
    assert status["build_status"] == "ready"

    stdout = StringIO()
    with redirect_stdout(stdout):
        assert main(["server", "index", "--root", str(root), "rebuild", "--json"]) == 0
    rebuilt = json.loads(stdout.getvalue())
    assert rebuilt["healthy"] is True
    assert rebuilt["revision"] > status["revision"]


def test_files_grep_help_teaches_scoped_search_methodology() -> None:
    stdout = StringIO()
    with redirect_stdout(stdout), pytest.raises(SystemExit) as exc:
        main(["files", "grep", "--help"])
    assert exc.value.code == 0
    output = " ".join(stdout.getvalue().replace("-\n", "-").lower().split())
    steps = (
        "inspect tracked roots with ctxd files tree local-files --depth 1",
        "select the relevant canonical local-files/<root_id> path returned by that command",
        "reuse that exact path as --prefix",
        "broaden the prefix only when",
    )
    positions = [output.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "ctxd files tree --depth 1" not in output
    assert "such as slack" not in output
    assert "local-files/slack" not in output


@pytest.mark.parametrize("command", ["search", "fetch", "profile", "backend"])
def test_removed_commands_are_unknown(command: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main([command])
    assert exc.value.code == 2


def test_endpoint_set_validates_and_saves() -> None:
    stdout = StringIO()
    with patch("ctxd.cli.CtxfsClient") as client, patch(
        "ctxd.cli.save_ctxfs_endpoint"
    ) as save, redirect_stdout(stdout):
        assert main(["endpoint", "set", "https://ctxfs.example/"]) == 0
    client.return_value.validate_authentication.assert_called_once_with()
    save.assert_called_once_with("https://ctxfs.example")


def test_login_validates_prompted_key_before_saving() -> None:
    stdout = StringIO()
    with patch.dict("os.environ", {"CTXD_CTXFS_API_KEY": ""}, clear=False), patch(
        "ctxd.cli.resolve_ctxfs_api_key", return_value=None
    ), patch("ctxd.cli.sys.stdin.isatty", return_value=True), patch(
        "ctxd.cli.getpass.getpass", return_value="reader-token"
    ), patch("ctxd.cli.CtxfsClient") as client, patch(
        "ctxd.cli.save_ctxfs_api_key"
    ) as save, redirect_stdout(stdout):
        assert main(["login", "--endpoint", "https://ctxfs.example/"]) == 0

    client.assert_called_once_with(
        endpoint="https://ctxfs.example", api_key="reader-token", timeout=5.0
    )
    client.return_value.validate_authentication.assert_called_once_with()
    save.assert_called_once_with("reader-token", endpoint="https://ctxfs.example")
    assert "reader-token" not in stdout.getvalue()


def test_login_validation_failure_does_not_save() -> None:
    with patch.dict(
        "os.environ", {"CTXD_CTXFS_API_KEY": "bad-token"}, clear=False
    ), patch("ctxd.cli.CtxfsClient") as client, patch(
        "ctxd.cli.save_ctxfs_api_key"
    ) as save:
        client.return_value.validate_authentication.side_effect = CtxdAuthError(
            "unauthorized"
        )

        assert main(["login", "--endpoint", "https://ctxfs.example"]) == 1

    save.assert_not_called()


def test_status_checks_explicit_endpoint_with_endpoint_credentials() -> None:
    stdout = StringIO()
    with patch("ctxd.cli.CtxfsClient") as client, redirect_stdout(stdout):
        assert main(["status", "--endpoint", "https://ctxfs.example/"]) == 0

    client.assert_called_once_with(endpoint="https://ctxfs.example", timeout=5.0)
    client.return_value.status.assert_called_once_with()
    assert stdout.getvalue() == (
        "ctxfs endpoint: https://ctxfs.example\nctxfs healthy: true\n"
    )


def test_status_starts_default_local_ctxfs() -> None:
    stdout = StringIO()
    with patch(
        "ctxd.cli.resolve_ctxfs_endpoint_details",
        return_value=CtxfsEndpointResolution(
            "unix:///tmp/ctxfs.sock", "default-managed-socket", True
        ),
    ), patch("ctxd.cli.ensure_started") as start, patch(
        "ctxd.cli.CtxfsClient"
    ) as client, redirect_stdout(stdout):
        assert main(["status"]) == 0
    start.assert_called_once_with()
    client.return_value.status.assert_called_once_with()
    assert "ctxfs healthy: true" in stdout.getvalue()


def test_tracker_status_prints_sync_health_without_raw_error() -> None:
    state = {
        "running": True,
        "pid": 123,
        "folders": 2,
        "diagnostic_state": "available",
        "last_result": "failed",
        "last_attempt": 20,
        "last_success": 10,
        "complete": None,
        "folders_scanned": None,
        "operations": None,
        "last_error_category": "RuntimeError",
        "last_error_message": "Synchronization failed; retry or run a foreground sync.",
    }
    stdout = StringIO()
    with patch("ctxd.cli.tracker_status", return_value=state), redirect_stdout(stdout):
        assert main(["tracker", "status"]) == 0

    output = stdout.getvalue()
    assert "tracker running: True" in output
    assert "last sync result: failed" in output
    assert "last successful sync: 10" in output
    assert "last sync error: RuntimeError" in output
    assert "secret" not in output


def test_tracker_status_prints_fresh_diagnostic_state() -> None:
    state = {
        "running": True,
        "pid": 123,
        "folders": 0,
        "diagnostic_state": "not-attempted",
    }
    stdout = StringIO()
    with patch("ctxd.cli.tracker_status", return_value=state), redirect_stdout(stdout):
        assert main(["tracker", "status"]) == 0

    assert "sync diagnostics: not-attempted" in stdout.getvalue()
    assert "last sync result" not in stdout.getvalue()


def test_machine_register_uses_environment_token_without_printing_secrets() -> None:
    stdout = StringIO()
    status = SimpleNamespace(
        machine_id="machine-1",
        machine_key="workstation",
        endpoint="https://ctxfs.example",
        as_dict=lambda: {
            "machine_id": "machine-1",
            "machine_key": "workstation",
            "endpoint": "https://ctxfs.example",
        },
    )
    with patch.dict(
        "os.environ", {"CTXD_CTXFS_ENROLLMENT_TOKEN": "enrollment-secret"}
    ), patch("ctxd.cli.configure_machine"), patch(
        "ctxd.cli.register_machine", return_value=(status, False)
    ) as register, redirect_stdout(stdout):
        assert (
            main(
                [
                    "machine",
                    "register",
                    "--endpoint",
                    "https://ctxfs.example",
                    "--name",
                    "Workstation",
                ]
            )
            == 0
        )
    register.assert_called_once_with(
        endpoint="https://ctxfs.example", enrollment_token="enrollment-secret"
    )
    assert "enrollment-secret" not in stdout.getvalue()


def test_machine_status_json_is_local_only_and_secret_free() -> None:
    stdout = StringIO()
    status = Mock()
    status.as_dict.return_value = {
        "registration_state": "registered",
        "machine_id": "machine-1",
    }
    with patch("ctxd.cli.machine_status", return_value=status) as local_status, patch(
        "ctxd.cli.CtxfsClient"
    ) as client, redirect_stdout(stdout):
        assert main(["machine", "status", "--json"]) == 0
    local_status.assert_called_once_with(endpoint=None)
    client.assert_not_called()
    assert json.loads(stdout.getvalue())["registration_state"] == "registered"


def test_files_grep_uses_ctxfs_without_backend_selection() -> None:
    result = CtxfsBounded[CtxfsGrepMatch](items=[], complete=True)
    with patch("ctxd.cli.ensure_started"), patch("ctxd.cli.Client") as client:
        client.return_value.files.grep.return_value = result
        assert (
            main(
                [
                    "files",
                    "grep",
                    "needle",
                    "--timeout-seconds",
                    "7.5",
                ]
            )
            == 0
        )
    client.return_value.files.grep.assert_called_once_with(
        "needle",
        prefix="",
        limit=None,
        timeout_seconds=7.5,
        cursor=None,
    )


def test_scoped_grep_workflow_accepts_canonical_discovery_and_search_prefixes() -> None:
    canonical_root = "local-files/folder-1"
    tree_result = CtxfsBounded[CtxfsDirectoryEntry](
        items=[CtxfsDirectoryEntry(path=canonical_root, kind="directory")],
        complete=True,
    )
    grep_result = CtxfsBounded[CtxfsGrepMatch](items=[], complete=True)
    with patch("ctxd.cli.ensure_started"), patch("ctxd.cli.Client") as client:
        client.return_value.files.tree.return_value = tree_result
        client.return_value.files.grep.return_value = grep_result

        assert main(["files", "tree", "local-files", "--depth", "1"]) == 0
        assert (
            main(
                [
                    "files",
                    "grep",
                    "needle",
                    "--prefix",
                    canonical_root,
                ]
            )
            == 0
        )

    client.return_value.files.tree.assert_called_once_with(
        "local-files", depth=1, limit=None
    )
    client.return_value.files.grep.assert_called_once_with(
        "needle",
        prefix=canonical_root,
        limit=None,
        timeout_seconds=None,
        cursor=None,
    )


def test_files_search_exposes_ranked_pagination_and_evidence_controls() -> None:
    result = CtxfsSearchResult(
        items=[],
        index_revision=7,
        index_entry_count=10,
        catalog_entry_count=10,
        index_fresh=True,
    )
    with patch("ctxd.cli.ensure_started"), patch("ctxd.cli.Client") as client:
        client.return_value.files.search.return_value = result
        assert main(
            [
                "files",
                "search",
                "What changed?",
                "--prefix",
                "local-files/folder-1",
                "--offset",
                "20",
                "--index-revision",
                "7",
            ]
        ) == 0

    client.return_value.files.search.assert_called_once_with(
        "What changed?",
        prefix="local-files/folder-1",
        limit=20,
        offset=20,
        index_revision=7,
        excerpt_bytes=1200,
        excerpt_limit=8,
    )


def _named_folder_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        '{"folders":{"Documents":{"name":"Documents",'
        '"path":"/tmp/Documents","prefix":"local-files/folder-1"}}}'
    )
    return config_path


@pytest.mark.parametrize(
    ("arguments", "method", "expected_args", "expected_kwargs"),
    [
        (
            ["files", "tree", "Documents", "--depth", "2", "--limit", "3"],
            "tree",
            ("local-files/folder-1",),
            {"depth": 2, "limit": 3},
        ),
        (
            ["files", "ls", "Documents/subdir", "--limit", "4"],
            "ls",
            ("local-files/folder-1/subdir",),
            {"limit": 4},
        ),
        (
            ["files", "glob", "*.md", "--prefix", "Documents", "--limit", "5"],
            "glob",
            ("local-files/folder-1/*.md",),
            {"prefix": "local-files/folder-1", "limit": 5},
        ),
        (
            ["files", "stat", "Documents/README.md"],
            "stat",
            ("local-files/folder-1/README.md",),
            {},
        ),
    ],
)
def test_file_metadata_commands_resolve_named_folders_and_emit_json(
    tmp_path: Path,
    arguments: list[str],
    method: str,
    expected_args: tuple[str, ...],
    expected_kwargs: dict[str, int | str],
) -> None:
    config_path = _named_folder_config(tmp_path)
    result = (
        CtxfsEntry(path="local-files/folder-1/README.md", kind="file")
        if method == "stat"
        else CtxfsBounded[CtxfsDirectoryEntry](
            items=[
                CtxfsDirectoryEntry(path="local-files/folder-1/README.md", kind="file")
            ],
            complete=True,
        )
    )
    operation = Mock(return_value=result)
    files = SimpleNamespace(**{method: operation})

    stdout = StringIO()
    with patch.dict(
        "os.environ", {"CTXD_CONFIG_PATH": str(config_path)}, clear=False
    ), patch("ctxd.cli.ensure_started"), patch(
        "ctxd.cli.Client", return_value=SimpleNamespace(files=files)
    ), redirect_stdout(stdout):
        assert main(arguments) == 0

    operation.assert_called_once_with(*expected_args, **expected_kwargs)
    assert '"path": "local-files/folder-1/README.md"' in stdout.getvalue()


def test_files_read_resolves_named_folder_and_warns_when_truncated(
    tmp_path: Path,
) -> None:
    config_path = _named_folder_config(tmp_path)
    read = Mock(
        return_value=CtxfsReadResult(
            path="local-files/folder-1/README.md",
            text="partial",
            complete=False,
            stopped_by="max_bytes",
        )
    )
    stdout = StringIO()
    stderr = StringIO()
    with patch.dict(
        "os.environ", {"CTXD_CONFIG_PATH": str(config_path)}, clear=False
    ), patch("ctxd.cli.ensure_started"), patch(
        "ctxd.cli.Client",
        return_value=SimpleNamespace(files=SimpleNamespace(read=read)),
    ), redirect_stdout(stdout), patch("sys.stderr", stderr):
        assert main(["files", "read", "Documents/README.md", "--max-bytes", "7"]) == 0

    read.assert_called_once_with("local-files/folder-1/README.md", max_bytes=7)
    assert stdout.getvalue() == "partial\n"
    assert stderr.getvalue() == "Warning: output truncated by max_bytes.\n"


def test_files_read_lines_resolves_named_folder_and_emits_requested_lines(
    tmp_path: Path,
) -> None:
    config_path = _named_folder_config(tmp_path)
    read_lines = Mock(
        return_value=CtxfsReadLinesResult(
            path="local-files/folder-1/README.md",
            start_line=2,
            end_line=3,
            lines=["two", "three"],
            complete=True,
        )
    )
    stdout = StringIO()
    with patch.dict(
        "os.environ", {"CTXD_CONFIG_PATH": str(config_path)}, clear=False
    ), patch("ctxd.cli.ensure_started"), patch(
        "ctxd.cli.Client",
        return_value=SimpleNamespace(files=SimpleNamespace(read_lines=read_lines)),
    ), redirect_stdout(stdout):
        assert (
            main(
                [
                    "files",
                    "read-lines",
                    "Documents/README.md",
                    "--start",
                    "2",
                    "--end",
                    "3",
                ]
            )
            == 0
        )

    read_lines.assert_called_once_with(
        "local-files/folder-1/README.md", start_line=2, end_line=3
    )
    assert stdout.getvalue() == "two\nthree\n"
