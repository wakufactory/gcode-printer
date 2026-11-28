#!/bin/bash
# macOS 用: このファイルをダブルクリックでサーバー起動
cd "$(dirname "$0")" || exit 1
exec ./start.sh
