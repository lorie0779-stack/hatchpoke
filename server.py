from fastapi import FastAPI, HTTPException, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import anthropic
import json
import os
import random
from dotenv import load_dotenv

load_dotenv()

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Bearer token 驗證：擋隨機機器人直打 Claude API（耗錢）。本機未設 API_TOKEN 則不擋。
API_TOKEN = os.getenv("API_TOKEN", "").strip()
_bearer = HTTPBearer(auto_error=False)


def require_token(creds: HTTPAuthorizationCredentials = Security(_bearer)) -> None:
    if not API_TOKEN:
        return
    if creds is None or creds.scheme.lower() != "bearer" or creds.credentials != API_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")


client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))


class QuizRequest(BaseModel):
    title: str
    language: str = "zh"
    pages: int | None = None


# 健康檢查：給 Fly health check 用，公開不需 token
@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/generate-quiz")
async def generate_quiz(req: QuizRequest, _: None = Security(require_token)):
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
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    # 前端 API_BASE 寫死 localhost:8001，這裡綁同一個 port，避免「照預設 8000 跑卻連不到」
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=8001, reload=True)
