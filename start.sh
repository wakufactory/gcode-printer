#!/bin/bash
# G-code プリンタサーバー起動 (Mac / Linux)
cd "$(dirname "$0")" || exit 1
PY=python3
if $PY -c "import shapely" >/dev/null 2>&1; then
  exec $PY server/app.py
fi
# 依存 (shapely) が無い環境 (Homebrew Python 等では pip 直入れが
# 弾かれる) ではフォルダ内の venv に入れてそちらで起動する
echo "依存パッケージ用の venv を用意します (初回のみ)…"
if [ ! -x .venv/bin/python ]; then
  $PY -m venv .venv || { echo "venv の作成に失敗しました"; exit 1; }
fi
# numpy / Pillow は lace_gcode/image_to_dots.py 用 (同じ .venv で実行し直す)
.venv/bin/python -m pip install -q shapely numpy Pillow || {
  echo "依存パッケージのインストールに失敗しました"
  exit 1
}
exec .venv/bin/python server/app.py
