# ctxd-cli

Cargo installer and launcher for the
[ctxd local context CLI](https://github.com/ctxd-dev/ctxd).

## Requirements

- Rust 1.85 or later for installation through Cargo
- Python 3.11 or 3.12 for running ctxd

## Install

```bash
cargo install ctxd-cli
ctxd --version
```

On its first run, the launcher creates an isolated Python environment in the
user data directory and installs the matching `ctxd` release from PyPI. Set
`CTXD_PYTHON` to the path of a supported Python executable when it cannot be
found automatically.

The Cargo package is a CLI installer, not a Rust library. Rust applications
that need ctxfs should use its HTTP or Unix-socket protocol directly.
