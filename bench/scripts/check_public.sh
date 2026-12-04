#!/usr/bin/env bash
# Fail if anything under bench/ names a private host, address or path.
set -euo pipefail
cd "$(dirname "$0")/.."
pattern='protrener|podwarden\.h|ollama\.h|\b10\.10\.[0-9]+\.[0-9]+\b|/Users/|kvsig-dev/wire'
# Exclude this script (it holds the pattern), the lockfile and build/cache directories.
if grep -rEn --exclude-dir=.venv --exclude-dir=.pytest_cache --exclude-dir=.ruff_cache \
  --exclude-dir=__pycache__ --exclude=check_public.sh --exclude=uv.lock -e "$pattern" .; then
  echo "check_public: private strings found under bench/" >&2
  exit 1
fi
echo "check_public: clean"
