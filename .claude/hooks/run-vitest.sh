#!/bin/bash
# PostToolUse hook: run vitest when a Frontend source file is edited.
path=$(python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('tool_input',{}).get('file_path',''))" 2>/dev/null)
[[ "$path" == *Frontend/src/*.js* ]] && [[ "$path" != *__tests__* ]] || exit 0
cd /home/exouser/Documents/ProjWeb/flood-slr-visualization/Frontend
command -v npm >/dev/null || { echo "vitest hook skipped: npm not installed on this host" >&2; exit 0; }
npm test -- --reporter=verbose 2>&1 | tail -40
exit "${PIPESTATUS[0]}"
