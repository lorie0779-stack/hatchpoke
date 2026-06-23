from fastapi import FastAPI, HTTPException, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import anthropic
import json
import os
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
    lang_hint = "中文繁體" if req.language == "zh" else "英文"
    pages_hint = f"，全書約 {req.pages} 頁" if req.pages else ""

    prompt = f"""你是一位兒童閱讀理解出題老師。
請根據書名「{req.title}」（{lang_hint}{pages_hint}），為一個 8 歲台灣小朋友出 5 道閱讀測驗題。

要求：
- 題目要貼近故事內容與主題，不能出「書名是什麼」這種表面題
- 每題 4 個選項（只有 1 個正確答案）
- 提示要引導孩子思考，不能直接說出答案
- 難度適合 8 歲（小學二年級）
- 題目與選項一律用繁體中文

請以 JSON 格式回傳，格式如下：
{{
  "questions": [
    {{
      "q": "題目文字",
      "opts": ["選項A", "選項B", "選項C", "選項D"],
      "ans": 0,
      "hint": "提示文字"
    }}
  ]
}}

ans 為正確答案的 index（0–3）。只回傳 JSON，不要任何其他文字。"""

    try:
        message = await client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = message.content[0].text.strip()
        # strip markdown code block if model wraps it
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        data = json.loads(raw)
        return data
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"Claude 回傳格式錯誤: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    # 前端 API_BASE 寫死 localhost:8001，這裡綁同一個 port，避免「照預設 8000 跑卻連不到」
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=8001, reload=True)
