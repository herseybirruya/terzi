#!/bin/bash
# Double-click this file in Finder to start Terzi (macOS).
cd "$(dirname "$0")" || exit 1
exec caffeinate -i python3 start.py  # the Mac does not fall asleep during a render
