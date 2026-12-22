#!/bin/bash
# Double-click this file in Finder to start Terzi (macOS). The first start installs what it needs.
cd "$(dirname "$0")" || exit 1
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
if ! command -v python3 >/dev/null; then
  echo "Terzi needs Python: https://www.python.org/downloads/"; exit 1
fi
exec caffeinate -i python3 start.py  # the Mac does not fall asleep during a render
