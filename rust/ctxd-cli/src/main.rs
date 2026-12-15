use std::env;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

const PYTHON_PROBE: &str =
    "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')";

#[derive(Debug)]
struct PythonCommand {
    program: OsString,
    prefix_args: Vec<OsString>,
}

impl PythonCommand {
    fn new(program: impl Into<OsString>, prefix_args: &[&str]) -> Self {
        Self {
            program: program.into(),
            prefix_args: prefix_args.iter().map(OsString::from).collect(),
        }
    }

    fn command(&self) -> Command {
        let mut command = Command::new(&self.program);
        command.args(&self.prefix_args);
        command
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => ExitCode::from(code),
        Err(error) => {
            eprintln!("ctxd: {error}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<u8, String> {
    let venv = venv_path()?;
    let executable = ctxd_executable(&venv);
    if !executable.is_file() {
        install_ctxd(&venv)?;
    }

    launch(&executable, env::args_os().skip(1))
}

fn install_ctxd(venv: &Path) -> Result<(), String> {
    let venv_python = venv_python(venv);
    if !venv_python.is_file() {
        let python = find_python()?;
        if let Some(parent) = venv.parent() {
            fs::create_dir_all(parent)
                .map_err(|error| format!("unable to create {}: {error}", parent.display()))?;
        }
        eprintln!(
            "Creating an isolated Python environment at {}",
            venv.display()
        );
        let mut command = python.command();
        command.args([OsStr::new("-m"), OsStr::new("venv"), venv.as_os_str()]);
        run_checked(&mut command, "create the Python environment")?;
    }

    let spec = env::var_os("CTXD_CARGO_PYTHON_SPEC")
        .unwrap_or_else(|| OsString::from(format!("ctxd=={}", env!("CARGO_PKG_VERSION"))));
    eprintln!("Installing {}", spec.to_string_lossy());
    let mut command = Command::new(&venv_python);
    command.args([
        OsStr::new("-m"),
        OsStr::new("pip"),
        OsStr::new("install"),
        OsStr::new("--quiet"),
        OsStr::new("--disable-pip-version-check"),
        OsStr::new("--no-input"),
        spec.as_os_str(),
    ]);
    run_checked(&mut command, "install ctxd")
}

fn find_python() -> Result<PythonCommand, String> {
    let candidates = if let Some(explicit) = env::var_os("CTXD_PYTHON") {
        vec![PythonCommand::new(explicit, &[])]
    } else {
        let mut candidates = vec![
            PythonCommand::new("python3.12", &[]),
            PythonCommand::new("python3.11", &[]),
            PythonCommand::new("python3", &[]),
            PythonCommand::new("python", &[]),
        ];
        if cfg!(windows) {
            candidates.push(PythonCommand::new("py", &["-3.12"]));
            candidates.push(PythonCommand::new("py", &["-3.11"]));
        }
        candidates
    };

    for candidate in candidates {
        let output = candidate.command().args(["-c", PYTHON_PROBE]).output();
        if let Ok(output) = output
            && output.status.success()
            && supported_python_version(&String::from_utf8_lossy(&output.stdout))
        {
            return Ok(candidate);
        }
    }

    Err(
        "Python 3.11 or 3.12 is required. Install a supported Python version, or set \
         CTXD_PYTHON to its executable path."
            .to_owned(),
    )
}

fn supported_python_version(output: &str) -> bool {
    matches!(output.trim(), "3.11" | "3.12")
}

fn venv_path() -> Result<PathBuf, String> {
    if let Some(path) = env::var_os("CTXD_CARGO_VENV") {
        return Ok(PathBuf::from(path));
    }

    let base = if cfg!(target_os = "windows") {
        env::var_os("LOCALAPPDATA").map(PathBuf::from)
    } else if cfg!(target_os = "macos") {
        home_dir().map(|home| home.join("Library").join("Application Support"))
    } else if let Some(path) = env::var_os("XDG_DATA_HOME") {
        Some(PathBuf::from(path))
    } else {
        home_dir().map(|home| home.join(".local").join("share"))
    }
    .ok_or_else(|| "unable to determine the user data directory".to_owned())?;

    Ok(base
        .join("ctxd")
        .join("cargo")
        .join(env!("CARGO_PKG_VERSION"))
        .join("venv"))
}

fn home_dir() -> Option<PathBuf> {
    env::var_os("HOME")
        .or_else(|| env::var_os("USERPROFILE"))
        .map(PathBuf::from)
}

fn venv_python(venv: &Path) -> PathBuf {
    if cfg!(windows) {
        venv.join("Scripts").join("python.exe")
    } else {
        venv.join("bin").join("python")
    }
}

fn ctxd_executable(venv: &Path) -> PathBuf {
    if cfg!(windows) {
        venv.join("Scripts").join("ctxd.exe")
    } else {
        venv.join("bin").join("ctxd")
    }
}

fn run_checked(command: &mut Command, action: &str) -> Result<(), String> {
    let status = command
        .status()
        .map_err(|error| format!("unable to {action}: {error}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("unable to {action}: process exited with {status}"))
    }
}

#[cfg(unix)]
fn launch(executable: &Path, args: impl Iterator<Item = OsString>) -> Result<u8, String> {
    use std::os::unix::process::CommandExt;

    let error = Command::new(executable).args(args).exec();
    Err(format!(
        "unable to start the Python ctxd executable at {}: {error}",
        executable.display()
    ))
}

#[cfg(not(unix))]
fn launch(executable: &Path, args: impl Iterator<Item = OsString>) -> Result<u8, String> {
    let status = Command::new(executable)
        .args(args)
        .status()
        .map_err(|error| {
            format!(
                "unable to start the Python ctxd executable at {}: {error}",
                executable.display()
            )
        })?;
    Ok(status.code().unwrap_or(1).try_into().unwrap_or(1))
}

#[cfg(test)]
mod tests {
    use super::supported_python_version;

    #[test]
    fn accepts_supported_python_versions() {
        assert!(supported_python_version("3.11\n"));
        assert!(supported_python_version("3.12\n"));
    }

    #[test]
    fn rejects_unsupported_python_versions() {
        assert!(!supported_python_version("3.10\n"));
        assert!(!supported_python_version("3.13\n"));
        assert!(!supported_python_version("not a version"));
    }
}
