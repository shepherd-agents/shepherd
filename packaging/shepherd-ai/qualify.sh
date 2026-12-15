#!/usr/bin/env bash
# Exercise the files supplied by the build, without exposing checkout imports.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
pair=$(cd "${1:?expected path to exact distribution pair}" && pwd)
shift
(( $# > 0 ))
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV VCS_CORE_NESTED_OPERATIONS UV_PYTHON
if [[ $(uname) == Linux ]]; then
  test "$(id -u)" -ne 0
  grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
  if [[ ${RUNNER_ARCH:-} == X64 ]]; then test "$(uname -m)" = x86_64; fi
fi
uname -smr
git --version
for client in "$@"; do
  for file in "$pair"/shepherd_ai-*.whl "$pair"/shepherd_ai-*.tar.gz; do
    (
      test -f "$file"
      scratch=$(mktemp -d)
      cd "$scratch"
      export SHEPHERD_INTERPRETER_LAYERS="$scratch/layers" VCS_CORE_CACHE_HOME="$scratch/cache"
      uv venv --no-config --python "$client" env
      uv pip install --no-config --refresh --python env/bin/python "$file"
      uv pip check --python env/bin/python
      env/bin/python -I -c 'import sys, platform, pygit2; print(platform.python_version(), pygit2.LIBGIT2_VERSION); assert platform.python_version().startswith(sys.argv[1]+".")' "$client"
      smoke="$root/packaging/shepherd-ai/smoke.py"
      story="$root/examples/workspace-handles/continue_after_apply.py"
      env/bin/python -I "$smoke" --help-fixture "$root/docs/_generated/shepherd/cli-help.json"
      env/bin/python -I "$story"
      env/bin/python -I "$story" --backend copy
      test ! -e "$SHEPHERD_INTERPRETER_LAYERS"
      if [[ ${RUNNER_ARCH:-} == ARM64 ]]; then
        env/bin/shepherd runtime install
        env/bin/python -I "$smoke" --prepared
        env/bin/python -I "$story" --prepared
        env/bin/python -I "$story" --prepared --backend copy
      fi
      if [[ "$client" == 3.12 ]]; then
        uv venv --no-config --python "$client" extras
        uv pip install --no-config --python extras/bin/python "$file" "shepherd-ai[all]"
        uv pip check --python extras/bin/python
        extras/bin/python -I "$smoke" --extras
      fi
    )
  done
done
