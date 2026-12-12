#!/usr/bin/env bash
# Run a frontend tool from frontend/ on staged files passed by pre-commit.
set -euo pipefail
tool=("$1"); shift
while [[ $# -gt 0 && "$1" == -* ]]; do tool+=("$1"); shift; done
files=()
for f in "$@"; do files+=("${f#frontend/}"); done
cd "$(dirname "$0")/../frontend"
exec npx --no-install "${tool[@]}" "${files[@]}"
