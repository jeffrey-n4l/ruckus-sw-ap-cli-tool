#!/bin/bash
# Double-click to start the Ruckus CLI Runner GUI.
# Keep this file in the project folder (next to src/ and requirements.txt).

cd "$(dirname "$0")" || exit 1

# Pick a Python 3.10+ that has Tk. Prefer python.org / Homebrew installs over
# Apple's /usr/bin/python3 (old Tk that misbehaves).
PY=""
for candidate in \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    "$(command -v python3)" \
    /usr/bin/python3; do
  [ -x "$candidate" ] || continue
  if "$candidate" -c 'import sys, tkinter; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$candidate"
    break
  fi
done

if [ -z "$PY" ]; then
  echo "Could not find Python 3.10+ with Tk."
  echo "Install Python from https://www.python.org/downloads/ and try again."
  read -n 1 -s -r -p "Press any key to close..."
  exit 1
fi

# Install the two packages the first time, if they're missing.
if ! "$PY" -c 'import paramiko, openpyxl' 2>/dev/null; then
  echo "Installing required packages (paramiko, openpyxl) for $PY ..."
  if ! "$PY" -m pip install --user -r requirements.txt; then
    echo
    echo "Package install failed. Run this in Terminal, then try again:"
    echo "  $PY -m pip install -r \"$(pwd)/requirements.txt\""
    read -n 1 -s -r -p "Press any key to close..."
    exit 1
  fi
fi

echo "Starting Ruckus CLI Runner ($PY) - this window can stay in the background."
"$PY" src/ruckus_cli_runner.py
status=$?

if [ $status -ne 0 ]; then
  echo
  echo "The app exited with an error (code $status). See the messages above."
  read -n 1 -s -r -p "Press any key to close..."
fi
exit $status
