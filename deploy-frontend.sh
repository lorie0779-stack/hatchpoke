#!/usr/bin/env bash
# hatchpoke 前端一鍵部署到 GitHub Pages（推 index.html + egg SVG 到 gh-pages 分支）
# 只推前端靜態檔，不含 server.py / .env / 密鑰。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"

TMP="$(mktemp -d)"
echo "▶ 複製前端靜態檔到暫存…"
cp "$ROOT/index.html" "$TMP/"
mkdir -p "$TMP/assets"
cp "$ROOT"/assets/egg-green.png "$ROOT"/assets/egg-orange.png "$ROOT"/assets/egg-purple.png "$ROOT"/assets/nest.png "$ROOT"/assets/cave-bg.jpg "$TMP/assets/" 2>/dev/null || true
touch "$TMP/.nojekyll"

echo "▶ 推 gh-pages…"
cd "$TMP"
git init -q && git checkout -q -b gh-pages
git add -f -A
git -c user.email="lorie0779@gmail.com" -c user.name="lorie" commit -q -m "deploy $(date +%F_%T)"
git remote add origin https://github.com/lorie0779-stack/hatchpoke.git
git -c http.version=HTTP/1.1 -c http.postBuffer=524288000 push -f -q origin gh-pages
echo "✓ 完成 → https://lorie0779-stack.github.io/hatchpoke/"
rm -rf "$TMP"
