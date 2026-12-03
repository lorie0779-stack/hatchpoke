from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
import anthropic
import json
import os
import random
from typing import Literal

from dotenv import load_dotenv

from auth import (
    COOKIE_NAME,
    LOCAL_ORIGIN_REGEX,
    NOT_CONFIGURED_DETAIL,
    ORIGIN_FORBIDDEN_DETAIL,
    PAGES_ORIGIN,
    QUIZ_RATE_LIMIT_DETAIL,
    QUIZ_UNAUTHORIZED_DETAIL,
    UNLOCK_RATE_LIMIT_DETAIL,
    UNLOCK_UNAUTHORIZED_DETAIL,
    client_ip,
    is_allowed_origin,
    issue_session_token,
    load_settings,
    passcode_matches,
    quiz_limiter,
    session_is_valid,
    unlock_limiter,
    warn_once,
)

load_dotenv()

app = FastAPI()

# 公開頁在 github.io、API 在 fly.dev，是跨站。allow_credentials 不能搭配 "*"。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[PAGES_ORIGIN],
    allow_origin_regex=LOCAL_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=600,
)

_anthropic: anthropic.AsyncAnthropic | None = None
_anthropic_key: str | None = None


def get_client() -> anthropic.AsyncAnthropic:
    global _anthropic, _anthropic_key
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        warn_once("ANTHROPIC_API_KEY", "hatchpoke fail-closed: ANTHROPIC_API_KEY is unset")
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED_DETAIL)
    if _anthropic is None or _anthropic_key != key:
        _anthropic = anthropic.AsyncAnthropic(api_key=key)
        _anthropic_key = key
    return _anthropic


def _require_origin(request: Request) -> None:
    # 瀏覽器跨站 POST 會帶 Origin，偽造不了。擋掉沒有預檢的 cookie CSRF。
    if not is_allowed_origin(request.headers.get("origin")):
        raise HTTPException(status_code=403, detail=ORIGIN_FORBIDDEN_DETAIL)


def _require_configured():
    settings = load_settings()
    problem = settings.configuration_problem()
    if problem:
        warn_once(problem, f"hatchpoke auth fail-closed: {problem}")
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED_DETAIL)
    return settings


def _request_ip(request: Request) -> str:
    host = request.client.host if request.client else None
    return client_ip(request.headers, host)


def _consume_or_429(limiter, checks: list[tuple[str, int, float]], detail: str) -> None:
    if limiter.allow(checks):
        return
    raise HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(limiter.retry_after(checks))},
    )


def _attach_session_cookie(response: JSONResponse, token: str, max_age: int) -> None:
    # SameSite=None; Secure 才能在 github.io → fly.dev 的跨站 fetch 帶上。
    # Partitioned（CHIPS）讓 Chrome 在第三方 cookie 關閉時仍把這顆 cookie
    # 收在 lorie0779-stack.github.io 這個頂層網站底下。
    # Python 3.12 的 http.cookies 還沒有 Partitioned（3.14 才有），所以後補。
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=True,
        samesite="none",
        path="/",
    )
    name = COOKIE_NAME.encode("ascii")
    for index, (key, value) in enumerate(response.raw_headers):
        if key == b"set-cookie" and value.startswith(name + b"=") and b"Partitioned" not in value:
            response.raw_headers[index] = (key, value + b"; Partitioned")


class QuizRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    language: Literal["zh", "en"] = "zh"
    pages: int | None = Field(default=None, ge=1, le=5000)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("書名是空的")
        return stripped


class UnlockRequest(BaseModel):
    passcode: str = Field(min_length=1, max_length=128)


# 健康檢查：給 Fly health check 用。不需解鎖，否則密鑰沒設時機器會被判死。
@app.get("/health")
def health():
    return {"status": "ok", "auth_configured": load_settings().configured}


@app.get("/api/session")
def session_status(request: Request):
    _require_origin(request)
    settings = load_settings()
    if not settings.configured:
        problem = settings.configuration_problem()
        if problem:
            warn_once(problem, f"hatchpoke auth fail-closed: {problem}")
        return {"unlocked": False, "configured": False}
    unlocked = session_is_valid(
        request.headers.get("authorization"),
        request.cookies.get(COOKIE_NAME),
        settings,
    )
    return {"unlocked": unlocked, "configured": True}


@app.post("/api/unlock")
def unlock(req: UnlockRequest, request: Request):
    _require_origin(request)
    settings = load_settings()
    ip = _request_ip(request)
    checks = [(f"unlock:{ip}", settings.unlock_limit, float(settings.unlock_window))]
    _consume_or_429(unlock_limiter, checks, UNLOCK_RATE_LIMIT_DETAIL)
    # 沒設密鑰時也走 503，不能因為「密碼剛好是空的」而放行。
    configured = _require_configured()
    submitted = req.passcode.strip()
    if not submitted or not passcode_matches(submitted, configured.family_passcode):
        raise HTTPException(status_code=401, detail=UNLOCK_UNAUTHORIZED_DETAIL)
    # 猜對就清掉這個 IP 的失敗計數，避免家長打對了還被自己剛剛的錯字鎖住。
    unlock_limiter.clear_key(f"unlock:{ip}")
    token = issue_session_token(
        configured.session_secret,
        configured.family_passcode,
        configured.session_ttl,
    )
    response = JSONResponse(
        {"ok": True, "token": token, "expires_in": configured.session_ttl}
    )
    _attach_session_cookie(response, token, configured.session_ttl)
    return response


@app.post("/api/generate-quiz")
async def generate_quiz(req: QuizRequest, request: Request):
    _require_origin(request)
    settings = _require_configured()
    if not session_is_valid(
        request.headers.get("authorization"),
        request.cookies.get(COOKIE_NAME),
        settings,
    ):
        raise HTTPException(status_code=401, detail=QUIZ_UNAUTHORIZED_DETAIL)
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        warn_once("ANTHROPIC_API_KEY", "hatchpoke fail-closed: ANTHROPIC_API_KEY is unset")
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED_DETAIL)
    ip = _request_ip(request)
    # 先過身份再計次：沒解鎖的掃描不能把家人的額度打光，也不能打到 Anthropic。
    _consume_or_429(
        quiz_limiter,
        [
            (f"quiz:{ip}", settings.quiz_limit, float(settings.quiz_window)),
            ("quiz:global", settings.quiz_global_limit, float(settings.quiz_global_window)),
        ],
        QUIZ_RATE_LIMIT_DETAIL,
    )

    json_spec = """{
  "questions": [
    { "q": "...", "opts": ["A", "B", "C", "D"], "ans": 0, "hint": "..." }
  ]
}"""

    if req.language == "en":
        pages_hint = f", about {req.pages} pages" if req.pages else ""
        prompt = f"""You are a children's reading-comprehension teacher. Book title: "{req.title}" (an English book{pages_hint}).

Step 1 (required): Use the web_search tool to find the book's REAL content — main characters, key plot turns, theme, and ending.
- If you are not sure about this exact book, you MUST search first. Never invent or guess the plot from the title alone.
- Try searching the title with "plot", "summary", "synopsis", or "review".

Step 2: Using only the real content you found, write 5 reading-comprehension questions for an 8-year-old (about 2nd grade). The 5 questions should cover different aspects — at least:
  1. Who the main character is / what they do
  2. Cause and effect of a key event (why it happens)
  3. A turning point or the ending
  4. A character's feelings or motivation
  5. The theme or lesson of the story

Rules:
- Every question must be grounded in the real plot you found. Do not include people, places, or events that are not in the story.
- No surface questions like "what is the title" or "who is the author".
- Exactly 4 options per question, with exactly 1 correct answer. The other 3 must be plausible-but-wrong distractors that fit the story's world, not random filler.
- Hints should guide thinking without revealing the answer.
- Write every question, option, and hint in English.
- Only if you genuinely cannot find reliable content about this book, fall back to sensible general comprehension questions based on the most likely theme of the title.

Output JSON ONLY (no other text, no markdown fences), in this shape:
{json_spec}
"ans" is the 0-based index of the correct option."""
    else:
        pages_hint = f"，全書約 {req.pages} 頁" if req.pages else ""
        prompt = f"""你是一位兒童閱讀理解出題老師。書名：「{req.title}」（繁體中文書{pages_hint}）。

步驟一（必做）：先用 web_search 工具搜尋這本書的**真實內容**——主要角色、關鍵情節轉折、主題、結局。
- 你對這本書若沒有把握，務必先搜尋再出題，禁止憑書名臆測或杜撰情節。
- 可搜尋書名加「劇情」「內容」「簡介」「心得」等關鍵字。

步驟二：只根據查到的真實內容，為台灣 8 歲（小二）小朋友出 5 道閱讀理解題。五題請涵蓋不同面向，至少包含：
  1. 主要角色是誰／做了什麼
  2. 關鍵情節的因果（為什麼會發生）
  3. 故事的轉折或結局
  4. 角色的心情或動機
  5. 故事想傳達的主題或道理

要求：
- 每一題都必須能從你查到的真實情節找到依據，不可出現故事裡沒有的人事物
- 不准出「書名是什麼」「作者是誰」這種表面題
- 每題剛好 4 個選項，只有 1 個正確；其餘 3 個是「看似合理但與故事不符」的誘答選項，不要明顯亂湊
- 提示要引導孩子思考，不直接說出答案
- 難度適合 8 歲（小學二年級），題目、選項、提示一律用繁體中文
- 萬一真的查不到可靠內容，才退而求其次，依書名最可能的主題出合理的通用理解題

最後只輸出 JSON（不要任何其他文字、不要 markdown 圍欄），格式如下：
{json_spec}
ans 為正確答案的 index（0–3）。"""

    # web_search 是 Anthropic server-side 工具：模型自行上網查書、API 端執行，
    # 回傳含 server_tool_use / web_search_tool_result 區塊，最後才是文字答案。
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 3}]
    messages = [{"role": "user", "content": prompt}]

    try:
        client = get_client()
        # server-side 工具迴圈：pause_turn 代表搜尋回合用盡，需再送一次續跑
        message = None
        for _ in range(4):
            message = await client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=2048,
                tools=tools,
                messages=messages,
            )
            if message.stop_reason != "pause_turn":
                break
            messages.append({"role": "assistant", "content": message.content})

        # 取最後一個非空 text 區塊（搜尋之後的最終 JSON 答案）
        raw = ""
        for block in message.content:
            if getattr(block, "type", None) == "text" and block.text.strip():
                raw = block.text.strip()
        if not raw:
            raise HTTPException(status_code=500, detail="Claude 未回傳文字內容")

        # strip markdown code block if model wraps it
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()
        # 容錯：若前後有雜訊，擷取第一個 { 到最後一個 }
        if not raw.startswith("{") and "{" in raw and "}" in raw:
            raw = raw[raw.index("{"): raw.rindex("}") + 1]

        data = json.loads(raw)

        # 後端打散每題選項：消除 LLM「正解集中在第 2、3 個」的位置偏誤。
        # 用 index 重排（而非 opts.index）以正確處理選項文字重複的情況。
        for q in data.get("questions", []):
            opts = q.get("opts")
            ans = q.get("ans", 0)
            if not isinstance(opts, list) or len(opts) < 2:
                continue
            if not isinstance(ans, int) or not (0 <= ans < len(opts)):
                ans = 0
            order = list(range(len(opts)))
            random.shuffle(order)
            q["opts"] = [opts[i] for i in order]
            q["ans"] = order.index(ans)

        return data
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"Claude 回傳格式錯誤: {e}")
    except HTTPException:
        raise
    except Exception as e:
        detail = str(e)
        key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if key and key in detail:
            detail = "上游出題服務錯誤"
        raise HTTPException(status_code=500, detail=detail)


if __name__ == "__main__":
    # 前端 API_BASE 寫死 localhost:8001，這裡綁同一個 port，避免「照預設 8000 跑卻連不到」
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=8001, reload=True)
