"""測試用的密鑰與限流預設。必須在 import server 之前寫進環境。"""

import os

os.environ["FAMILY_PASSCODE"] = "correct-horse"
os.environ["SESSION_SECRET"] = "unit-test-session-secret"
os.environ["ANTHROPIC_API_KEY"] = "test-anthropic-key"
os.environ["QUIZ_RATE_LIMIT_COUNT"] = "100"
os.environ["QUIZ_RATE_LIMIT_WINDOW"] = "600"
os.environ["QUIZ_GLOBAL_LIMIT_COUNT"] = "100"
os.environ["QUIZ_GLOBAL_LIMIT_WINDOW"] = "3600"
os.environ["UNLOCK_RATE_LIMIT_COUNT"] = "100"
os.environ["UNLOCK_RATE_LIMIT_WINDOW"] = "900"
os.environ.pop("FLY_APP_NAME", None)

import pytest
from fastapi.testclient import TestClient

import auth
import server


@pytest.fixture(autouse=True)
def _reset_runtime_state():
    auth.quiz_limiter.reset()
    auth.unlock_limiter.reset()
    auth._warned.clear()
    yield
    auth.quiz_limiter.reset()
    auth.unlock_limiter.reset()
    auth._warned.clear()


@pytest.fixture
def client():
    with TestClient(server.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def claude(monkeypatch):
    """預設不打真的 Anthropic。沒被呼叫代表請求在出題前就被擋下。"""
    state = {"calls": 0}

    class Block:
        type = "text"
        text = (
            '{"questions":[{"q":"誰是主角？","opts":["甲","乙","丙","丁"],'
            '"ans":0,"hint":"看開頭"}]}'
        )

    class Message:
        stop_reason = "end_turn"
        content = [Block()]

    async def create(**kwargs):
        state["calls"] += 1
        state["kwargs"] = kwargs
        return Message()

    class Messages:
        pass

    messages = Messages()
    messages.create = create

    class Client:
        pass

    fake = Client()
    fake.messages = messages
    monkeypatch.setattr(server, "get_client", lambda: fake)
    return state
