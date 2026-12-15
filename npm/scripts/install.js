#!/usr/bin/env node

import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const packageRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const packageMetadata = JSON.parse(
  readFileSync(path.join(packageRoot, "package.json"), "utf8")
);

function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
    encoding: "utf8",
    stdio: options.capture ? "pipe" : "inherit",
    ...options,
  });
  if (result.error) {
    throw result.error;
  }
  if (result.status !== 0) {
    const detail = options.capture ? (result.stderr || result.stdout || "").trim() : "";
    throw new Error(
      `${command} exited with status ${result.status}${detail ? `: ${detail}` : ""}`
    );
  }
  return result;
}

function pythonCandidates() {
  if (process.env.CTXD_PYTHON) {
    return [{ command: process.env.CTXD_PYTHON, args: [] }];
  }

  const candidates = [
    { command: "python3.12", args: [] },
    { command: "python3.11", args: [] },
    { command: "python3", args: [] },
    { command: "python", args: [] },
  ];
  if (process.platform === "win32") {
    candidates.push(
      { command: "py", args: ["-3.12"] },
      { command: "py", args: ["-3.11"] }
    );
  }
  return candidates;
}

function findPython() {
  const probe = "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')";
  for (const candidate of pythonCandidates()) {
    const result = spawnSync(candidate.command, [...candidate.args, "-c", probe], {
      encoding: "utf8",
      stdio: "pipe",
    });
    if (result.status === 0 && ["3.11", "3.12"].includes(result.stdout.trim())) {
      return candidate;
    }
  }
  throw new Error(
    "ctxd requires Python 3.11 or 3.12. Install a supported Python version " +
      "and rerun npm install, or set CTXD_PYTHON to its executable path."
  );
}

function install() {
  if (process.env.CTXD_NPM_SKIP_INSTALL === "1") {
    console.log("Skipping the ctxd Python installation (CTXD_NPM_SKIP_INSTALL=1).");
    return;
  }

  const venvRoot = process.env.CTXD_NPM_VENV || path.join(packageRoot, ".ctxd-venv");
  const venvPython = process.platform === "win32"
    ? path.join(venvRoot, "Scripts", "python.exe")
    : path.join(venvRoot, "bin", "python");

  if (!existsSync(venvPython)) {
    const python = findPython();
    console.log(`Creating the ctxd Python environment at ${venvRoot}`);
    run(python.command, [...python.args, "-m", "venv", venvRoot]);
  }

  const spec = process.env.CTXD_NPM_PYTHON_SPEC || `ctxd==${packageMetadata.version}`;
  console.log(`Installing ${spec}`);
  run(venvPython, [
    "-m",
    "pip",
    "install",
    "--disable-pip-version-check",
    "--no-input",
    spec,
  ]);
}

try {
  install();
} catch (error) {
  console.error(`Unable to install ctxd: ${error.message}`);
  process.exit(1);
}
