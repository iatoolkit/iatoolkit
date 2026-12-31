# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""How each provider speaks, for `test_adapter_battery.py`.

A wire writes a neutral `Reply` in the provider's own HTTP format and reads the
provider's request back in neutral terms, so one test can be asked of every
adapter through its real SDK, with only the network replaced.
"""

import json
from dataclasses import dataclass, field

import httpx
from anthropic import Anthropic
from google.genai import Client as Gemini
from openai import OpenAI

from src.tests.infra.llm_providers import test_anthropic_adapter as anthropic_sse
from src.tests.infra.llm_providers import test_gemini_adapter as gemini_sse

DONE, CUT, BLOCKED = "done", "cut", "blocked"


@dataclass
class Reply:
    """What the model answers. `calls` are (call id, arguments) of the tool `TOOL`."""

    text: str = ""
    reasoning: str = ""
    calls: list = field(default_factory=list)
    end: str = DONE


TOOL = "iat_sql_query"
INPUT_TOKENS, OUTPUT_TOKENS = 10, 5


def sse(events, done=False):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


class ChatWire:
    """`chat.completions`: a compatible server, DeepSeek and OpenRouter."""

    def __init__(self, model, effort_of=lambda body: None):
        self.model, self.effort = model, effort_of

    def client(self, transport):
        return OpenAI(api_key="test", base_url="http://chat.test/v1", max_retries=0,
                      http_client=httpx.Client(transport=transport))

    def write(self, reply, body):
        finish = {CUT: "length", BLOCKED: "content_filter"}.get(reply.end, "tool_calls" if reply.calls else "stop")
        calls = [{"index": i, "id": call_id, "type": "function",
                  "function": {"name": TOOL, "arguments": json.dumps(arguments)}}
                 for i, (call_id, arguments) in enumerate(reply.calls)]
        message = {"role": "assistant", "content": reply.text or None}
        if calls:
            message["tool_calls"] = calls
        if reply.reasoning:
            message["reasoning"] = message["reasoning_content"] = reply.reasoning
        usage = {"prompt_tokens": INPUT_TOKENS, "completion_tokens": OUTPUT_TOKENS,
                 "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS}
        base = {"id": "chat_1", "created": 1, "model": self.model}
        if not body.get("stream"):
            choice = {"index": 0, "finish_reason": finish, "message": message}
            return httpx.Response(200, json={**base, "object": "chat.completion", "choices": [choice], "usage": usage})
        chunk = {**base, "object": "chat.completion.chunk"}
        return sse([
            {**chunk, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
            {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {**chunk, "choices": [], "usage": usage},
        ], done=True)

    def turns(self, body):
        turns = []
        for message in body["messages"]:
            content = message.get("content")
            if isinstance(content, list):
                content = "".join(part["text"] for part in content if part["type"] == "text")
            if message["role"] == "tool":
                turns.append(("result", message["tool_call_id"], content))
            elif message["role"] == "assistant":
                turns.append(("assistant", content or "", [
                    (call["id"], json.loads(call["function"]["arguments"])) for call in message.get("tool_calls", [])]))
            else:
                turns.append((message["role"], content))
        return turns

    def tool_choice(self, body):
        return body.get("tool_choice", "auto")


class OpenAIWire:
    """The Responses API."""

    model = "gpt-5"

    def client(self, transport):
        return OpenAI(api_key="test", base_url="http://openai.test/v1", max_retries=0,
                      http_client=httpx.Client(transport=transport))

    def write(self, reply, body):
        output = []
        if reply.reasoning:
            output.append({"type": "reasoning", "id": "rs_1", "encrypted_content": "enc",
                           "summary": [{"type": "summary_text", "text": reply.reasoning}]})
        if reply.text:
            output.append({"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": reply.text, "annotations": []}]})
        output.extend({"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": TOOL,
                       "arguments": json.dumps(arguments), "status": "completed"}
                      for call_id, arguments in reply.calls)
        reason = {CUT: "max_output_tokens", BLOCKED: "content_filter"}.get(reply.end)
        response = {
            "id": "resp_1", "object": "response", "created_at": 1, "model": self.model, "output": output,
            "status": "incomplete" if reason else "completed",
            "incomplete_details": {"reason": reason} if reason else None,
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS,
                      "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        }
        if not body.get("stream"):
            return httpx.Response(200, json=response)
        events = []
        if reply.reasoning:
            events.append({"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0,
                           "summary_index": 0, "delta": reply.reasoning})
        if reply.text:
            events.append({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1,
                           "content_index": 0, "delta": reply.text, "logprobs": []})
        events.append({"type": f"response.{response['status']}", "response": response})
        return sse([{**event, "sequence_number": i} for i, event in enumerate(events)])

    def turns(self, body):
        """OpenAI keeps text and calls as separate items: they are put together as one message."""
        turns = []
        for item in body["input"]:
            if item.get("type") == "function_call_output":
                turns.append(("result", item["call_id"], item["output"]))
            elif item.get("type") == "function_call":
                if not turns or turns[-1][0] != "assistant":
                    turns.append(("assistant", "", []))
                turns[-1][2].append((item["call_id"], json.loads(item["arguments"])))
            elif item.get("role") == "assistant":
                turns.append(("assistant", item["content"], []))
            elif item.get("role"):
                turns.append((item["role"], item["content"]))
        return turns

    def tool_choice(self, body):
        return body.get("tool_choice", "auto")

    def effort(self, body):
        return (body.get("reasoning") or {}).get("effort")


class AnthropicWire:
    model = "claude-opus-4-6"  # a model that lets a tool be forced

    def client(self, transport):
        return Anthropic(api_key="test", base_url="http://anthropic.test", max_retries=0,
                         http_client=httpx.Client(transport=transport))

    def write(self, reply, body):
        blocks = [anthropic_sse.thinking(reply.reasoning)] if reply.reasoning else []
        blocks += [anthropic_sse.text(reply.text)] if reply.text else []
        blocks += [anthropic_sse.tool_use(call_id, **arguments) for call_id, arguments in reply.calls]
        stop = {CUT: "max_tokens", BLOCKED: "refusal"}.get(reply.end, "tool_use" if reply.calls else "end_turn")
        return anthropic_sse.answer(*blocks, stop_reason=stop,
                                    usage={"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS})

    def turns(self, body):
        turns = []
        for message in body["messages"]:
            blocks = message["content"]
            text = "".join(block["text"] for block in blocks if block["type"] == "text")
            results = [("result", block["tool_use_id"], block["content"])
                       for block in blocks if block["type"] == "tool_result"]
            if message["role"] == "assistant":
                turns.append(("assistant", text, [
                    (block["id"], block["input"]) for block in blocks if block["type"] == "tool_use"]))
            else:
                turns.extend(results or [("user", text)])
        return turns

    def tool_choice(self, body):
        choice = body["tool_choice"]["type"]
        return "required" if choice == "any" else choice

    def effort(self, body):
        return (body.get("output_config") or {}).get("effort")


class GeminiWire:
    model = "gemini-3.8-flash"

    def client(self, transport):
        return Gemini(api_key="test", http_options={"client_args": {"transport": transport}})

    def write(self, reply, body):
        parts = [gemini_sse.thought(reply.reasoning)] if reply.reasoning else []
        parts += [gemini_sse.text(reply.text)] if reply.text else []
        parts += [gemini_sse.call(call_id, b"signature" if i == 0 else None, **arguments)
                  for i, (call_id, arguments) in enumerate(reply.calls)]
        finish = {CUT: "MAX_TOKENS", BLOCKED: "SAFETY"}.get(reply.end, "STOP")
        return gemini_sse.answer(*parts, finish=finish, usage={
            "promptTokenCount": INPUT_TOKENS, "candidatesTokenCount": OUTPUT_TOKENS,
            "totalTokenCount": INPUT_TOKENS + OUTPUT_TOKENS})

    def turns(self, body):
        turns = []
        for content in body["contents"]:
            parts = content["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("text", "").startswith("File: "))
            results = [part["functionResponse"] for part in parts if "functionResponse" in part]
            if content["role"] == "model":
                calls = [part["functionCall"] for part in parts if "functionCall" in part]
                turns.append(("assistant", text, [(call["id"], call.get("args", {})) for call in calls]))
            elif results:
                turns.extend(("result", result["id"], result["response"]["result"]) for result in results)
            else:
                turns.append(("user", text))
        return turns

    def tool_choice(self, body):
        mode = body["toolConfig"]["functionCallingConfig"]["mode"]
        return {"ANY": "required"}.get(mode, mode.lower())

    def effort(self, body):
        level = body.get("generationConfig", {}).get("thinkingConfig", {}).get("thinking_level")
        return level.lower() if level else None


#: By provider name, as `LLMProxy` knows them.
WIRES = {
    "openai": OpenAIWire(),
    "anthropic": AnthropicWire(),
    "gemini": GeminiWire(),
    "deepseek": ChatWire("deepseek-v4-pro", lambda body: body.get("reasoning_effort")),
    "openrouter": ChatWire("google/gemini-3.8-flash", lambda body: (body.get("reasoning") or {}).get("effort")),
    "openai_compatible": ChatWire("local-model", lambda body: body.get("reasoning_effort") or body.get("reasoning")),
}
