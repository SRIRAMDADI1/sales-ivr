import json
import types

import openai
import pytest

from sales_ivr.errors import LLMCallFailed, LLMUnavailable
from sales_ivr.llm import ChatMessage, azure_llm_enabled, get_llm_client
from sales_ivr.llm import client as client_mod


class FakeAzure:
    failures: list = []
    calls = 0

    def __init__(self, **kwargs):
        assert kwargs["timeout"] > 0
        self.chat = types.SimpleNamespace(completions=self)

    def create(self, **_):
        type(self).calls += 1
        if self.failures:
            raise self.failures.pop(0)
        message = types.SimpleNamespace(content=json.dumps({"reply": "hi"}), tool_calls=None)
        choice = types.SimpleNamespace(message=message, finish_reason="stop")
        return types.SimpleNamespace(choices=[choice], usage=None)


@pytest.fixture
def azure(monkeypatch):
    monkeypatch.setattr(openai, "AzureOpenAI", FakeAzure)
    monkeypatch.setattr(client_mod, "resolve_azure_credentials", lambda: ("k", "https://e/"))
    now = types.SimpleNamespace(value=1000.0)
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now.value)
    FakeAzure.failures = []
    FakeAzure.calls = 0
    return now


def test_a_transient_probe_failure_recovers_by_itself(azure):
    FakeAzure.failures = [TimeoutError("blip")]
    assert azure_llm_enabled() is False
    assert azure_llm_enabled() is False
    assert FakeAzure.calls == 1  # no hammering while it waits
    azure.value += client_mod.TRANSIENT_RETRY_SECONDS + 1
    assert azure_llm_enabled() is True


def test_a_configuration_failure_waits_longer_but_also_expires(azure):
    FakeAzure.failures = [RuntimeError("DeploymentNotFound")]
    assert azure_llm_enabled() is False
    azure.value += client_mod.TRANSIENT_RETRY_SECONDS + 1
    assert azure_llm_enabled() is False
    azure.value += client_mod.CONFIG_RETRY_SECONDS
    assert azure_llm_enabled() is True


def test_call_errors_are_typed_and_one_failure_does_not_disable_the_client(azure):
    client = get_llm_client()
    message = [ChatMessage(role="user", content="x")]
    FakeAzure.failures = [TimeoutError("slow")]
    with pytest.raises(LLMCallFailed):
        client.chat(agent_name="A", messages=message)
    assert client.chat(agent_name="A", messages=message).content

    FakeAzure.failures = [RuntimeError("unauthorized")]
    with pytest.raises(LLMUnavailable):
        client.chat(agent_name="A", messages=message)
    with pytest.raises(LLMUnavailable):
        get_llm_client()
