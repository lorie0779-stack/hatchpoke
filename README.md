# Hatchpoke

Kyle 的閱讀冒險：讀完一本書、答對閱讀題，收集寶可夢蛋。

靜態頁在 GitHub Pages（`https://lorie0779-stack.github.io/hatchpoke/`），出題 API 在 Fly.io（`https://hatchpoke-api.fly.dev`）。頁面是公開的，**不能**把 Anthropic key 或任何通行碼寫進 `index.html`。

家長在網頁輸入 `FAMILY_PASSCODE`。後端比對成功才發短期 session（HttpOnly cookie，以及給 `sessionStorage` 的簽章 token），`/api/generate-quiz` 沒有有效 session 就不會呼叫 Anthropic。密鑰沒設、太短，或 Anthropic key 沒設時，出題與解鎖都回 **503**（fail closed）。

部署、輪替 Fly secrets、以及為什麼合併 `main` 之後還要重新發布 `gh-pages`，見 [DEPLOY.md](DEPLOY.md)。

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```
