# 部署與密鑰輪替

公開的 GitHub Pages 原始碼裡曾經有一組靜態 `API_TOKEN`，瀏覽器出題時把它放進 `Authorization: Bearer`。倉庫和 Pages 都是公開的，任何人都可以拿那組字串打 `POST /api/generate-quiz`，後端就會去叫 Anthropic。

現在改成：

1. 前端不再持有任何通行碼。
2. 家長輸入 `FAMILY_PASSCODE`，後端用常數時間比較。
3. 通過後發一枚 HMAC session：`HttpOnly` + `Secure` + `SameSite=None` + `Partitioned` cookie，回應正文裡也有同一枚短效 token（給 `sessionStorage`）。
4. github.io 和 fly.dev 不同站。瀏覽器常常會丟掉第三方 cookie，所以 cookie 與 token 兩條都留。Kyle 在同一個分頁裡連續出題不用重打；cookie 有被收下時，關掉再開在壽命內也不用重打。
5. `FAMILY_PASSCODE` 或 `SESSION_SECRET` 沒設、或短於下限，`/api/unlock` 和 `/api/generate-quiz` 回 **503**，不會呼叫 Anthropic。`/health` 仍回 200，避免 Fly 把機器判死。
6. 出題有每 IP 與全站的速率限制。計數在通過身份之後，沒解鎖的掃描不會把家人的額度打光。
7. 舊的 `API_TOKEN` 環境變數**不再被接受**。就算忘記從 Fly 刪掉，新程式也不認那組字串。

`gh-pages` 上的舊 `index.html` 在重新發布之前仍含那組 token。Git 歷史裡也還在。不要重用它，也不要為了清歷史去 force-push `main`。

## 必要環境變數

| 變數 | 作用 | 沒設或太短時 |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | 後端叫 Claude | 出題 503 |
| `FAMILY_PASSCODE` | 家長密碼，至少 4 字元（建議 8+） | 解鎖與出題 503 |
| `SESSION_SECRET` | HMAC 密鑰，至少 16 字元 | 解鎖與出題 503 |

換 `FAMILY_PASSCODE` 或 `SESSION_SECRET` 都會讓已發出的 session 失效（token 裡綁了密碼指紋，簽章鍵也換了）。

速率與 session 壽命有預設值，見 `.env.example`。設成 0、負數或非整數時回到預設，**限制不會被關掉**。超過上限時會被壓到上限（出題每 IP 100、全站 500、解鎖每 IP 30、時間窗最長 1 天、session 最長 7 天）。

速率限制記在單一 process 的記憶體裡。`Dockerfile` 是 `--workers 1`。Fly 若開出第二台機器，彼此不共用計數，全站上限會按機器數放大。目前 `min_machines_running = 0`，平常只有一台。

## 本機

```bash
cp .env.example .env
# 編輯 .env，不要 commit

pip install -r requirements.txt -r requirements-dev.txt
pytest

# 終端 1
uvicorn server:app --host 127.0.0.1 --port 8001 --reload
# 或：python server.py

# 終端 2。不要用 file:// 打開 index.html，那個 Origin 是 null，後端會拒。
python -m http.server 5500
```

瀏覽器開 `http://localhost:5500` 或 `http://127.0.0.1:5500`。CORS 只允許 `https://lorie0779-stack.github.io` 以及 `localhost` / `127.0.0.1` / `[::1]`。

## Fly secrets 輪替

先做後端，再做前端。後端一換，舊 token 就不能再花 Anthropic 的錢；舊頁面在前端重新發布前會出題失敗，這是預期的。

在倉庫目錄、已登入 `flyctl` 的情況下：

```bash
# 看現在有哪些 secret 的「名字」（不會印出值）
fly secrets list

# 新的 session 密鑰。不要把輸出貼進 git、PR 或聊天紀錄。
openssl rand -base64 32

fly secrets set \
  ANTHROPIC_API_KEY="sk-ant-在這裡貼真正的key" \
  FAMILY_PASSCODE="換成至少 4 字元、建議 8 字元以上的家庭密碼" \
  SESSION_SECRET="$(openssl rand -base64 32)"

# 拿掉已公開的舊通行碼。新程式不認它，但不要繼續留在平台上。
fly secrets unset API_TOKEN

fly deploy
```

`fly secrets set` / `unset` 會重啟機器。部署完確認：

```bash
curl -sS https://hatchpoke-api.fly.dev/health
# {"status":"ok","auth_configured":true}
```

`auth_configured` 為 `false` 代表 `FAMILY_PASSCODE` 或 `SESSION_SECRET` 沒過下限，出題會 503。看機器 log 裡的 `hatchpoke auth fail-closed`（只寫哪個變數有問題，不寫值）。

只換家庭密碼（同時換 session 密鑰，讓舊 session 立刻失效）：

```bash
fly secrets set \
  FAMILY_PASSCODE="新的家庭密碼" \
  SESSION_SECRET="$(openssl rand -base64 32)"
```

確認舊的靜態 token 已經沒用（應為 401 或 403，而不是 200）：

```bash
curl -sS -o /dev/null -w "%{http_code}\n" \
  -H "Origin: https://lorie0779-stack.github.io" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer 已從公開頁面洩漏的舊token" \
  -d '{"title":"小王子","language":"zh"}' \
  https://hatchpoke-api.fly.dev/api/generate-quiz
```

## 重新發布 GitHub Pages

合併 `main` **不會**更新 Pages。Pages 目前從 `gh-pages` 分支提供檔案，那條分支上的 `index.html` 仍是舊的，裡面還有已洩漏的 token。

後端 `fly deploy` 完成後，從**已合併的 main** 由倉庫擁有者本機執行：

```bash
./deploy-frontend.sh
```

這個腳本只把 `index.html` 和 `assets/` force-push 到 `gh-pages`（原本的部署方式）。它不會推 `main`，也不要拿它去改寫 `main` 的歷史。

發布後確認線上原始碼已經沒有舊通行碼：

```bash
curl -sS https://lorie0779-stack.github.io/hatchpoke/ | grep -q API_TOKEN \
  && echo STILL_PRESENT || echo CLEAN
```

看到 `CLEAN` 再讓 Kyle 重新整理頁面。第一次出題會出現「請家長解鎖」。同一個分頁之後不用再輸入。

## 行為摘要

- `GET /health`：公開。給 Fly health check。
- `GET /api/session`：這個瀏覽器有沒有有效 session。沒有也回 200，`unlocked: false`。
- `POST /api/unlock`：`{"passcode":"..."}`。錯是 401，太多次是 429，沒設定是 503。
- `POST /api/generate-quiz`：要有效 session。沒有是 401，太頻繁是 429，沒設定是 503。
- 上述三個 API 都要帶瀏覽器自己送的 `Origin`（Pages 或本機）。別的網站是 403，用來擋 cookie CSRF。`curl` 要自己加 `-H "Origin: https://lorie0779-stack.github.io"`。
