#!/usr/bin/env node

import { existsSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";

const packageRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const venvRoot = process.env.CTXD_NPM_VENV || path.join(packageRoot, ".ctxd-venv");
const executable = process.platform === "win32"
  ? path.join(venvRoot, "Scripts", "ctxd.exe")
  : path.join(venvRoot, "bin", "ctxd");

if (!existsSync(executable)) {
  console.error(
    "ctxd's Python environment is missing. Reinstall @ctxd-dev/ctxd without " +
      "npm's --ignore-scripts option."
  );
  process.exit(1);
}

const child = spawn(executable, process.argv.slice(2), { stdio: "inherit" });

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => child.kill(signal));
}

child.on("error", (error) => {
  console.error(`Unable to start ctxd: ${error.message}`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 1);
});
