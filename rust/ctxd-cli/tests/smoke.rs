use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

#[test]
fn installs_local_python_package_and_reports_version() {
    let unique = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock must be after the Unix epoch")
        .as_nanos();
    let temporary_root =
        std::env::temp_dir().join(format!("ctxd-cargo-smoke-{}-{unique}", std::process::id()));
    let venv = temporary_root.join("venv");
    let repository = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..");

    let mut command = Command::new(env!("CARGO_BIN_EXE_ctxd"));
    command.arg("--version").env("CTXD_CARGO_VENV", &venv);
    if repository.join("pyproject.toml").is_file() {
        command.env("CTXD_CARGO_PYTHON_SPEC", &repository);
    }
    let output = command.output().expect("ctxd launcher must start");

    let cleanup = fs::remove_dir_all(&temporary_root);
    assert!(
        output.status.success(),
        "launcher failed\nstdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&output.stdout).trim(),
        format!("ctxd {}", env!("CARGO_PKG_VERSION"))
    );
    cleanup.expect("temporary launcher environment must be removable");
}
