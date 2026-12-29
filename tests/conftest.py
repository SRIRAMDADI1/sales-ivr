import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Keep pytest from binding the metrics port.
os.environ["METRICS_PORT"] = "0"
os.environ.pop("REDIS_URL", None)
os.environ.pop("CLIENT_IP_HEADER", None)
# Blank values win over .env, so an ordinary test run can never make a paid call.
if "--live" not in sys.argv:
    os.environ["AZURE_OPENAI_API_KEY"] = ""
    os.environ["AZURE_OPENAI_ENDPOINT"] = ""

from sales_ivr.llm import LLMResult, reset_llm_client, set_llm_client  # noqa: E402
from sales_ivr.models.session import LLMUsage  # noqa: E402
from sales_ivr.web.sessions import get_store  # noqa: E402


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="run tests that call Azure and cost money")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--live"):
        return
    for item in items:
        if "live" in item.keywords:
            item.add_marker(pytest.mark.skip(reason="needs --live"))


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSE_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    get_store.cache_clear()
    reset_llm_client()
    yield
    reset_llm_client()
    get_store.cache_clear()


class ScriptedLLM:
    """Answers per agent. A value may be a dict, an exception, or a list used in order."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def chat(self, *, agent_name, messages, tools=None, response_format=None, model=None):
        self.calls.append({"agent": agent_name, "messages": messages, "tools": tools})
        answer = self.answers[agent_name]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if "tool" in answer:
            call = {
                "id": "t1",
                "type": "function",
                "function": {"name": answer["tool"], "arguments": json.dumps(answer.get("args", {}))},
            }
            return LLMResult(content=None, tool_calls=[call])
        return LLMResult(
            content=json.dumps(answer),
            usage=LLMUsage(agent_name=agent_name, model="fake", total_tokens=10),
        )

    @property
    def agents(self):
        return [call["agent"] for call in self.calls]


@pytest.fixture
def script():
    def install(**answers):
        client = ScriptedLLM(**answers)
        set_llm_client(client)
        return client

    return install
