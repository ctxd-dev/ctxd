# @ctxd-dev/ctxd

npm installer and launcher for the
[ctxd local context CLI](https://github.com/ctxd-dev/ctxd).

## Requirements

- Node.js 20 or later
- Python 3.11 or 3.12

## Install

```bash
npm install --global @ctxd-dev/ctxd
ctxd --version
```

The npm installer creates an isolated Python environment inside the npm package
and installs the same version of `ctxd` from PyPI. Set `CTXD_PYTHON` to the path
of a supported Python executable when it cannot be found automatically.

Do not install this package with `--ignore-scripts`; its installation script is
responsible for creating the isolated Python environment.
