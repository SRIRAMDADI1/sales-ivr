"""Generic LLM agent loop with tools + structured final JSON."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from sales_ivr.errors import LLMOutputInvalid, PipelineTimeout
from sales_ivr.llm.client import (
    ChatMessage,
    LLMResult,
    get_llm_client,
    parse_json_content,
)
from sales_ivr.llm.tools import run_tool, tool_specs
from sales_ivr.models.session import IVRState, LLMUsage
from sales_ivr.runtime import get_config

T = TypeVar("T", bound=BaseModel)


def run_structured_agent(
    *,
    agent_name: str,
    system_prompt: str,
    user_payload: dict[str, Any],
    output_model: type[T],
    state: IVRState,
    tools: Sequence[str] = (),
    use_capable_model: bool = False,
) -> T:
    """Run an LLM agent until it returns JSON matching output_model.

    `tools` names the only tools this agent may call. Tools that depend on the caller's
    state read it from the session, so the model cannot look elsewhere.
    Records all LLMUsage onto state.llm_usage for observability.
    """

    client = get_llm_client()
    config = get_config()
    model = config.llm.deployment_capable if use_capable_model else None

    messages = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(
            role="user",
            content=(
                "Session context (JSON):\n"
                f"{json.dumps(user_payload, default=str)}\n\n"
                "Use tools if needed. When finished, respond with ONLY a JSON object "
                f"matching this schema:\n{json.dumps(output_model.model_json_schema())}"
            ),
        ),
    ]
    usage = LLMUsage(agent_name=agent_name, model=model or config.llm.deployment)

    def call(allow_tools: bool) -> LLMResult:
        if state.deadline is not None and time.monotonic() > state.deadline:
            raise PipelineTimeout(f"Quote deadline passed before {agent_name}.")
        result = client.chat(
            agent_name=agent_name,
            messages=messages,
            tools=tool_specs(tools) if tools and allow_tools else None,
            model=model,
        )
        if result.usage:
            usage.prompt_tokens += result.usage.prompt_tokens
            usage.completion_tokens += result.usage.completion_tokens
            usage.total_tokens += result.usage.total_tokens
            usage.latency_ms += result.usage.latency_ms
            usage.tool_calls += result.usage.tool_calls
            usage.model = result.usage.model
            usage.finish_reason = result.usage.finish_reason
        return result

    def parse(result: LLMResult) -> T:
        try:
            return output_model.model_validate(parse_json_content(result.content))
        except ValidationError as exc:
            raise LLMOutputInvalid(str(exc)) from exc

    try:
        for _ in range(config.runtime.max_agent_tool_rounds + 1):
            result = call(allow_tools=True)
            if not result.tool_calls:
                break
            messages.append(
                ChatMessage(role="assistant", content=result.content, tool_calls=result.tool_calls)
            )
            for tc in result.tool_calls:
                fn = tc["function"]
                messages.append(
                    ChatMessage(
                        role="tool",
                        tool_call_id=tc["id"],
                        name=fn["name"],
                        content=run_tool(
                            fn["name"],
                            fn.get("arguments", "{}"),
                            allowed=tools,
                            state=state.session.caller_profile.state,
                        ),
                    )
                )
        else:
            raise LLMOutputInvalid(f"Agent {agent_name} exceeded tool rounds without final answer")

        try:
            return parse(result)
        except LLMOutputInvalid as exc:
            messages.append(ChatMessage(role="assistant", content=result.content or ""))
            messages.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"Your previous response was invalid ({exc}). "
                        "Return ONLY valid JSON matching the schema."
                    ),
                )
            )
            return parse(call(allow_tools=False))
    finally:
        state.record_usage(usage)
