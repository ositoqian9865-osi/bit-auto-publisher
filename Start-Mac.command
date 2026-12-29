#!/bin/bash
cd "$(dirname "$0")" || exit 1
for py in python3.12 python3.13 python3.11 python3; do
  if command -v "$py" >/dev/null; then "$py" launch.py; exit $?; fi
done
echo "Install Python 3.12 from python.org"
