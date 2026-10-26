#!/usr/bin/env bash
set -Eeuo pipefail
# Load centralized proxy environment
if [ -f /home/dark/online24/proxy.env ]; then
    . /home/dark/online24/proxy.env
fi
cd "$(dirname "$0")"
exec ./venv/bin/python3 -u listener.py
