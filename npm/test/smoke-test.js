import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const packageRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repositoryRoot = path.resolve(packageRoot, "..");
const metadata = JSON.parse(readFileSync(path.join(packageRoot, "package.json"), "utf8"));
const pyproject = readFileSync(path.join(repositoryRoot, "pyproject.toml"), "utf8");
const pythonVersion = pyproject.match(/^version = "([^"]+)"$/m)?.[1];

assert.equal(metadata.version, pythonVersion, "npm and Python package versions differ");

const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), "ctxd-npm-test-"));
const venvRoot = path.join(temporaryRoot, "venv");
const environment = {
  ...process.env,
  CTXD_NPM_VENV: venvRoot,
  CTXD_NPM_PYTHON_SPEC: repositoryRoot,
};

try {
  const install = spawnSync(process.execPath, [path.join(packageRoot, "scripts", "install.js")], {
    env: environment,
    encoding: "utf8",
  });
  assert.equal(install.status, 0, install.stderr || install.stdout);

  const command = spawnSync(
    process.execPath,
    [path.join(packageRoot, "bin", "ctxd.js"), "--version"],
    { env: environment, encoding: "utf8" }
  );
  assert.equal(command.status, 0, command.stderr || command.stdout);
  assert.equal(command.stdout.trim(), `ctxd ${metadata.version}`);
  console.log(`Verified npm launcher for ctxd ${metadata.version}`);
} finally {
  rmSync(temporaryRoot, { recursive: true, force: true });
}
