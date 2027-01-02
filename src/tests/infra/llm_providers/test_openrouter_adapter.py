# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from unittest.mock import MagicMock

from iatoolkit.infra.llm_providers.openrouter_adapter import OpenRouterAdapter
from iatoolkit.infra.llm_response import LLMResponse, ToolCall
from iatoolkit.services.llm_client_service import llmClient


class TestOpenRouterAdapter:
    def setup_method(self):
        self.mock_openrouter_client = MagicMock()
        self.adapter = OpenRouterAdapter(openrouter_client=self.mock_openrouter_client)

    @staticmethod
    def _create_mock_response(
        content="Hello",
        tool_calls=None,
        reasoning_content="reasoning trace",
        reasoning=None,
        reasoning_details=None,
        openrouter_metadata=None,
    ):
        mock_response = MagicMock()
        mock_response.id = "chatcmpl-openrouter-123"
        mock_response.model = "openai/gpt-5.2"

        mock_message = MagicMock()
        mock_message.content = content
        mock_message.tool_calls = tool_calls
        mock_message.reasoning_content = reasoning_content
        mock_message.reasoning = reasoning
        mock_message.reasoning_details = reasoning_details

        mock_choice = MagicMock()
        mock_choice.message = mock_message

        mock_response.choices = [mock_choice]
        mock_response.usage.prompt_tokens = 11
        mock_response.usage.completion_tokens = 6
        mock_response.usage.total_tokens = 17
        mock_response.openrouter_metadata = openrouter_metadata
        return mock_response

    def test_create_response_builds_multimodal_message_parts_for_images_and_files(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Summarize this"}],
            images=[{
                "name": "chart.png",
                "mime_type": "image/png",
                "base64": "aGVsbG8=",
            }],
            attachments=[{
                "name": "report.pdf",
                "mime_type": "application/pdf",
                "base64": "aGVsbG8=",
            }],
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["model"] == "openai/gpt-5.2"

        message = call_kwargs["messages"][0]
        assert message["role"] == "user"
        assert message["content"] == [
            {"type": "text", "text": "Summarize this"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,aGVsbG8="},
            },
            {
                "type": "file",
                "file": {
                    "filename": "report.pdf",
                    "file_data": "data:application/pdf;base64,aGVsbG8=",
                },
            },
        ]

    def test_create_response_does_not_force_pdf_parser_plugin_for_pdf_attachments(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="qwen/qwen3.8-27b",
            input=[{"role": "user", "content": "Summarize this"}],
            attachments=[{
                "name": "report.pdf",
                "mime_type": "application/pdf",
                "base64": "aGVsbG8=",
            }],
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert "plugins" not in call_kwargs.get("extra_body", {})

    def test_create_response_does_not_filter_providers_for_pdf_attachments(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="qwen/qwen3.8-27b",
            input=[{"role": "user", "content": "Summarize this"}],
            attachments=[{
                "name": "report.pdf",
                "mime_type": "application/pdf",
                "base64": "aGVsbG8=",
            }],
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert "provider" not in call_kwargs.get("extra_body", {})

    def test_create_response_preserves_explicit_provider_options_for_pdf_attachments(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="qwen/qwen3.8-27b",
            input=[{"role": "user", "content": "Summarize this"}],
            attachments=[{
                "name": "report.pdf",
                "mime_type": "application/pdf",
                "base64": "aGVsbG8=",
            }],
            provider={"ignore": ["deepinfra"], "sort": "price"},
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        provider_opts = call_kwargs["extra_body"]["provider"]
        assert provider_opts["sort"] == "price"
        assert provider_opts["ignore"] == ["deepinfra"]

    def test_create_response_respects_explicit_plugins_over_pdf_default(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="qwen/qwen3.8-27b",
            input=[{"role": "user", "content": "Summarize this"}],
            attachments=[{
                "name": "report.pdf",
                "mime_type": "application/pdf",
                "base64": "aGVsbG8=",
            }],
            plugins=[{"id": "response-healing"}],
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["extra_body"]["plugins"] == [{"id": "response-healing"}]

    def test_create_response_omits_file_parser_plugin_without_pdf_attachments(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="qwen/qwen3.8-27b",
            input=[{"role": "user", "content": "Hello"}],
            attachments=[{
                "name": "notes.txt",
                "mime_type": "text/plain",
                "base64": "aGVsbG8=",
            }],
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert "plugins" not in call_kwargs.get("extra_body", {})

    def test_create_response_passes_json_schema_reasoning_metadata_and_parallel_tools(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response(content="{}")

        result = self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Return structured json"}],
            text={
                "verbosity": "high",
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "prompt_output",
                        "strict": True,
                        "schema": {"type": "object"},
                    },
                },
            },
            reasoning={"effort": "high"},
            metadata={"prompt_name": "sales_prompt"},
            parallel_tool_calls=True,
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["response_format"]["type"] == "json_schema"
        assert call_kwargs["metadata"] == {"prompt_name": "sales_prompt"}
        assert call_kwargs["verbosity"] == "high"
        assert call_kwargs["parallel_tool_calls"] is True
        assert call_kwargs["extra_body"]["reasoning"] == {"effort": "high"}

        assert isinstance(result, LLMResponse)
        assert result.output_text == "{}"
        assert result.reasoning_content == "reasoning trace"

    def test_create_response_maps_openrouter_provider_metadata(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response(
            content="{}",
            openrouter_metadata={
                "provider_name": "Fireworks",
                "endpoint_id": "fireworks/qwen",
                "is_byok": False,
            },
        )

        result = self.adapter.create_response(
            model="qwen/qwen3.8-2.4t-a95b",
            input=[{"role": "user", "content": "Hello"}],
        )

        assert result.provider_metadata == {
            "provider": "openrouter",
            "provider_name": "Fireworks",
            "openrouter": {
                "provider_name": "Fireworks",
                "endpoint_id": "fireworks/qwen",
                "is_byok": False,
            },
        }

    def test_create_response_reads_the_provider_named_at_the_top_of_the_body(self):
        answer = self._create_mock_response(content="{}")
        answer.provider = "DeepInfra"
        self.mock_openrouter_client.chat.completions.create.return_value = answer

        result = self.adapter.create_response(model="m", input=[{"role": "user", "content": "Hello"}])

        assert result.provider_metadata == {"provider": "openrouter", "provider_name": "DeepInfra"}

    def test_create_response_builds_reasoning_payload_from_reasoning_effort_kwarg(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Hello"}],
            reasoning_effort="high",
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["extra_body"]["reasoning"] == {"effort": "high"}

    def test_create_response_passthroughs_openrouter_request_options(self):
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response()

        self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Hello"}],
            models=["openai/gpt-5.2", "anthropic/claude-sonnet-4.5"],
            provider={"require_parameters": True, "sort": "price"},
            plugins=[{"id": "response-healing"}],
            service_tier="auto",
            session_id="sess_123",
            temperature=0.2,
            top_p=0.9,
            max_tokens=250,
            max_completion_tokens=300,
            seed=7,
            stop=["END"],
            stream=False,
            stream_options={"include_usage": True},
            modalities=["text"],
            user="user-123",
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["service_tier"] == "auto"
        assert call_kwargs["temperature"] == 0.2
        assert call_kwargs["top_p"] == 0.9
        assert call_kwargs["max_tokens"] == 250
        assert call_kwargs["max_completion_tokens"] == 300
        assert call_kwargs["seed"] == 7
        assert call_kwargs["stop"] == ["END"]
        assert call_kwargs["stream"] is False
        assert call_kwargs["stream_options"] == {"include_usage": True}
        assert call_kwargs["modalities"] == ["text"]
        assert call_kwargs["user"] == "user-123"
        assert call_kwargs["extra_body"]["models"] == ["openai/gpt-5.2", "anthropic/claude-sonnet-4.5"]
        assert call_kwargs["extra_body"]["provider"] == {"require_parameters": True, "sort": "price"}
        assert call_kwargs["extra_body"]["plugins"] == [{"id": "response-healing"}]
        assert call_kwargs["extra_body"]["session_id"] == "sess_123"

    def test_create_response_maps_named_tool_choice_and_tool_calls(self):
        mock_tool_call = MagicMock()
        mock_tool_call.type = "function"
        mock_tool_call.id = "call_123"
        mock_tool_call.function.name = "search_web"
        mock_tool_call.function.arguments = '{"query":"python"}'
        self.mock_openrouter_client.chat.completions.create.return_value = self._create_mock_response(
            content=None,
            tool_calls=[mock_tool_call],
        )

        result = self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Search python"}],
            tools=[{"type": "function", "function": {"name": "search_web"}}],
            tool_choice="search_web",
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["tool_choice"] == {
            "type": "function",
            "function": {"name": "search_web"},
        }
        assert len(result.output) == 1
        assert isinstance(result.output[0], ToolCall)
        assert result.output[0].call_id == "call_123"
        assert result.output[0].name == "search_web"
        assert result.status == "tool_calls"

    def test_create_response_preserves_openrouter_reasoning_for_tool_follow_up(self):
        mock_tool_call = MagicMock()
        mock_tool_call.type = "function"
        mock_tool_call.id = "call_123"
        mock_tool_call.function.name = "search_web"
        mock_tool_call.function.arguments = '{"query":"python"}'

        self.mock_openrouter_client.chat.completions.create.side_effect = [
            self._create_mock_response(
                content="I should search first",
                tool_calls=[mock_tool_call],
                reasoning_content=None,
                reasoning="Need current information.",
            ),
            self._create_mock_response(content="done"),
        ]

        tools = [{"type": "function", "function": {"name": "search_web"}}]
        result = self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Search python"}],
            tools=tools,
            tool_choice="auto",
        )

        assert result.status == "tool_calls"
        assert result.reasoning_content == "Need current information."

        self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[*llmClient._build_history_messages_from_response(result), {
                "type": "function_call_output",
                "call_id": "call_123",
                "output": '{"answer":"python"}',
            }],
            tools=tools,
            tool_choice="auto",
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args_list[1].kwargs
        assert call_kwargs["messages"][0] == {
            "role": "assistant",
            "content": "I should search first",
            "reasoning": "Need current information.",
            "tool_calls": [{
                "id": "call_123",
                "type": "function",
                "function": {
                    "name": "search_web",
                    "arguments": '{"query":"python"}',
                },
            }],
        }
        assert call_kwargs["messages"][1] == {
            "role": "tool",
            "content": '{"answer":"python"}',
            "tool_call_id": "call_123",
        }

    def test_create_response_preserves_openrouter_reasoning_details_for_tool_follow_up(self):
        mock_tool_call = MagicMock()
        mock_tool_call.type = "function"
        mock_tool_call.id = "call_123"
        mock_tool_call.function.name = "search_web"
        mock_tool_call.function.arguments = '{"query":"python"}'
        reasoning_details = [{"type": "reasoning.text", "text": "Need current information."}]

        self.mock_openrouter_client.chat.completions.create.side_effect = [
            self._create_mock_response(
                content="I should search first",
                tool_calls=[mock_tool_call],
                reasoning_content=None,
                reasoning="Need current information.",
                reasoning_details=reasoning_details,
            ),
            self._create_mock_response(content="done"),
        ]

        tools = [{"type": "function", "function": {"name": "search_web"}}]
        result = self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[{"role": "user", "content": "Search python"}],
            tools=tools,
            tool_choice="auto",
        )

        assert result.reasoning_content == "Need current information."
        assert result.reasoning_details == reasoning_details

        self.adapter.create_response(
            model="openai/gpt-5.2",
            input=[*llmClient._build_history_messages_from_response(result), {
                "type": "function_call_output",
                "call_id": "call_123",
                "output": '{"answer":"python"}',
            }],
            tools=tools,
            tool_choice="auto",
        )

        call_kwargs = self.mock_openrouter_client.chat.completions.create.call_args_list[1].kwargs
        assert call_kwargs["messages"][0]["reasoning_details"] == reasoning_details
        assert "reasoning" not in call_kwargs["messages"][0]
