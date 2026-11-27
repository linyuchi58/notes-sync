#!/bin/bash
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1; then
  python3 server.py
else
  echo "找不到 python3，請先安裝：https://www.python.org/downloads/"
  open "https://www.python.org/downloads/"
fi
read -n 1 -s -r -p "按任意鍵關閉視窗"
