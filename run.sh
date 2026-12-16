#!/bin/sh
# Launches Basalt-O-Matic with the system python (the one that has PySide6)
exec /usr/bin/python3 "$(dirname "$0")/main.py" "$@"