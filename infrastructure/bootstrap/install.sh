#!/bin/sh
set -eu
DOROTHY_PROJECT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$DOROTHY_PROJECT"
export UV_CACHE_DIR="$DOROTHY_PROJECT/.cache/uv"
export UV_PYTHON_INSTALL_DIR="$DOROTHY_PROJECT/.runtime/python"
if [ ! -x .tools/bin/uv ]; then
  python3 -m pip install --disable-pip-version-check --target .tools uv==0.13.12
fi
.tools/bin/uv python install 3.12.16 --no-bin
.tools/bin/uv sync --frozen --python 3.12.16
scripts/dorothy init
scripts/dorothy doctor
