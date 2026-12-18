#!/usr/bin/env bash
# The candidate build and each development cell share the same consumer runner.
set -euo pipefail
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV VCS_CORE_NESTED_OPERATIONS UV_PYTHON
git --version
exec uv run --no-project --python 3.12 python -I "$(dirname "$0")/qualify.py" consumers "$@"
