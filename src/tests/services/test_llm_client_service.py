# tests/test_llm_client.py

import pytest
import logging
from unittest.mock import patch, MagicMock
from sqlalchemy.orm.exc import DetachedInstanceError
from iatoolkit.services.llm_client_service import llmClient
from iatoolkit.services.storage_service import StorageService
from iatoolkit.common.model_registry import ModelRegistry
from iatoolkit.infra.llm_response import LLMResponse, ToolCall, Usage
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.repositories.models import Company
from iatoolkit.services.telemetry_service import TelemetryExecution
import json


class TestLLMClient:

    # --- Decision agents (BL-008) ---

    def _decision_result(self):
        from iatoolkit.common.decision_types import DecisionResult
        return DecisionResult.from_response(
            {
                "model": "typesafe/jev-1.14-20261014",
                "answers": {"es_cobranza": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 300, "output_tokens": 2, "cost": 0.00002},
                "id": "gen-dec-1",
                "provider": "TypeSafe",
            },
            requested_model="typesafe/jev-1.14",
            latency_ms=480,
        )

    def test_invoke_decision_records_the_execution_like_any_agent(self):
        decision_service = MagicMock()
        decision_service.decide.return_value = self._decision_result()
        self.client._decision_service = decision_service
        spec = {"questions": {"es_cobranza": {"type": "noul", "instructions": "?"}}}

        result = self.client.invoke_decision(
            self.company, "ana@acme.cl",
            model="typesafe/jev-1.14", state="Asunto: factura", decision_spec=spec,
            question='{"prompt": "clasificar"}', task_id=7,
            execution_metadata={"request_source": "api"},
            execution_trace={"prompt_name": "clasificar", "prompt_inputs": {"asunto": "factura"}},
        )

        decision_service.decide.assert_called_once()
        assert decision_service.decide.call_args.kwargs["state"] == "Asunto: factura"
        query = self.llmquery_repo.add_query.call_args.args[0]
        assert query.valid_response is True
        assert query.task_id == 7
        assert query.prompt_name == "clasificar"
        assert query.output == "es_cobranza: sí (confianza 0.80)"
        assert query.stats["kind"] == "decision"
        # Billing reads the catalogue key, not the dated model that answered.
        assert query.stats["model"] == "typesafe/jev-1.14"
        assert query.stats["resolved_model"] == "typesafe/jev-1.14-20261014"
        assert query.stats["input_tokens"] == 300 and query.stats["total_tokens"] == 302
        assert query.stats["request_source"] == "api"
        assert query.response["decision"]["answers"]["es_cobranza"]["value"] is True
        assert query.response["structured_output"]["es_cobranza"]["value"] is True
        assert query.response["format"] == "decision"
        assert query.response["state"] == "Asunto: factura"

        assert "attachments" not in query.stats
        assert query.response["attachments"] == []

        assert result["valid_response"] is True
        assert result["structured_output"]["es_cobranza"]["confidence"] == pytest.approx(0.8)
        assert result["decision"]["provider"] == "TypeSafe"
        assert result["answer_format"] == "decision"

    def test_invoke_decision_records_what_was_attached_but_never_the_bytes(self):
        from iatoolkit.services.decision_attachments import DecisionImage
        decision_service = MagicMock()
        decision_service.decide.return_value = self._decision_result()
        self.client._decision_service = decision_service
        image = DecisionImage(name="img_1", data=b"jpeg-bytes", source="factura.pdf", page=1)
        manifest = [{"name": "factura.pdf", "bytes": 1200, "sha256": "ab" * 32, "pages": 1, "sent_as": "pages"}]

        self.client.invoke_decision(
            self.company, "ana@acme.cl", model="typesafe/jev-1.14", state="caso",
            decision_spec={"questions": {"es_cobranza": {"type": "noul", "instructions": "?"}}},
            question="q", images=[image], attachments=manifest,
        )

        assert decision_service.decide.call_args.kwargs["images"] == [image]
        query = self.llmquery_repo.add_query.call_args.args[0]
        assert query.stats["attachments"] == {"count": 1, "images_sent": 1}
        assert query.response["attachments"] == manifest
        assert "jpeg-bytes" not in json.dumps(query.response, default=str)

    def test_invoke_decision_records_a_failure_and_raises(self):
        decision_service = MagicMock()
        decision_service.decide.side_effect = IAToolkitException(
            IAToolkitException.ErrorType.MODEL, "Model 'x' is not a decision model enabled for this company."
        )
        self.client._decision_service = decision_service

        with pytest.raises(IAToolkitException):
            self.client.invoke_decision(
                self.company, "ana@acme.cl", model="x", state="s",
                decision_spec={"questions": {}}, question="q",
            )

        query = self.llmquery_repo.add_query.call_args.args[0]
        assert query.valid_response is False
        assert query.stats["kind"] == "decision" and query.stats["error"] is True
        assert "not a decision model" in query.output
    def setup_method(self):
        """Setup común para todos los tests"""
        # Mocks de dependencias inyectadas
        self.dispatcher_mock = MagicMock()
        self.llmquery_repo = MagicMock()
        self.util_mock = MagicMock()
        self.model_registry_mock = MagicMock(spec=ModelRegistry)
        self.storage_service_mock = MagicMock(spec=StorageService)
        self.mock_proxy = MagicMock()
        self.mock_proxy.describe_provider.return_value = "unknown"
        self.mock_proxy.describe_transport.return_value = "direct"
        self.injector_mock = MagicMock()
        self.telemetry_service_mock = MagicMock()
        self.model_registry_mock.resolve_request_params.return_value = {
            "text": {},
            "reasoning": {},
        }
        self.telemetry_service_mock.start_execution.return_value = TelemetryExecution()

        # Mock company
        self.company = Company(id=1, name='Test Company', short_name='test_company')

        # Mock de variables de entorno
        self.env_patcher = patch.dict('os.environ', {'LLM_MODEL': 'gpt-4o'})
        self.env_patcher.start()

        # Mock tiktoken
        self.tiktoken_patcher = patch('iatoolkit.services.llm_client_service.tiktoken')
        self.mock_tiktoken = self.tiktoken_patcher.start()
        self.mock_tiktoken.encoding_for_model.return_value = MagicMock()

        # Instance of the client under test
        self.client = llmClient(
            llmquery_repo=self.llmquery_repo,
            util=self.util_mock,
            llm_proxy=self.mock_proxy,
            model_registry=self.model_registry_mock,
            storage_service=self.storage_service_mock,
            telemetry_service=self.telemetry_service_mock,
        )

        # Respuesta mock estándar del LLM
        self.mock_llm_response = LLMResponse(
            id='response_123', model='gpt-4o', status='completed',
            output_text=json.dumps({"answer": "Test response", "additional_data": {}}),
            output=[], usage=Usage(input_tokens=100, output_tokens=50, total_tokens=150)
        )

    def teardown_method(self):
        """Limpieza después de cada test"""
        patch.stopall()

    def test_invoke_success(self):
        """Test de una llamada invoke exitosa."""
        self.mock_proxy.create_response.return_value = self.mock_llm_response

        result = self.client.invoke(
            company=self.company, user_identifier='user1', model='gpt-5',question='q', context='c', tools=[], text={}, images=[]
        )

        self.mock_proxy.create_response.assert_called_once()
        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['images'] == []
        assert call_kwargs['attachments'] == []

        assert result['valid_response'] is True
        assert 'Test response' in result['answer']
        assert result['response_id'] == 'response_123'
        assert result["additional_data"] == {}
        assert result['history_messages'] == [
            {
                "role": "assistant",
                "content": json.dumps({"answer": "Test response", "additional_data": {}}),
            }
        ]

        assert 'content_parts' in result
        assert len(result['content_parts']) > 0

        self.llmquery_repo.add_query.assert_called_once()
        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.response["additional_data"] == {}

    def test_invoke_logs_resolved_provider(self, caplog):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.mock_proxy.describe_provider.return_value = "openrouter"

        with caplog.at_level(logging.INFO):
            self.client.invoke(
                company=self.company,
                user_identifier='user1',
                model='deepseek/deepseek-v4.1-flash',
                question='q',
                context='c',
                tools=[],
                text={},
                images=[{"base64": "abc"}],
            )

        assert "calling llm model 'deepseek/deepseek-v4.1-flash' with provider 'openrouter'" in caplog.text

    def test_invoke_persists_telemetry_stats_when_execution_returns_trace(self):
        telemetry_execution = TelemetryExecution(
            enabled=True,
            record_stats=True,
            provider="braintrust",
            project="acme-prod",
        )
        telemetry_execution.finalize = MagicMock()
        telemetry_execution.build_stats = MagicMock(return_value={
            "enabled": True,
            "provider": "braintrust",
            "project": "acme-prod",
            "trace_url": "https://braintrust.dev/app/trace/123",
        })
        self.telemetry_service_mock.start_execution.return_value = telemetry_execution
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.llmquery_repo.add_query.side_effect = lambda query: setattr(query, "id", 42)

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            telemetry_request={
                "requested": True,
                "enabled": True,
                "provider": "braintrust",
                "project": "acme-prod",
            },
        )

        telemetry_execution.finalize.assert_called_once()
        assert self.llmquery_repo.commit.call_count == 1
        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.stats["telemetry"]["provider"] == "braintrust"
        assert result["stats"]["telemetry"]["trace_url"] == "https://braintrust.dev/app/trace/123"

        finalize_kwargs = telemetry_execution.finalize.call_args.kwargs
        assert finalize_kwargs["query_id"] == 42
        assert finalize_kwargs["success"] is True
        assert finalize_kwargs["output_payload"] == {
            "success": True,
            "result": {
                "answer": "Test response",
            },
        }
        assert finalize_kwargs["metrics"]["total_tokens"] == 150

    def test_invoke_persists_openrouter_routed_provider_stats(self):
        self.mock_proxy.create_response.return_value = LLMResponse(
            id='response_123',
            model='qwen/qwen3.8-2.4t-a95b',
            status='completed',
            output_text=json.dumps({"answer": "Test response", "additional_data": {}}),
            output=[],
            usage=Usage(input_tokens=100, output_tokens=50, total_tokens=150),
            provider_metadata={
                "provider": "openrouter",
                "provider_name": "Fireworks",
                "openrouter": {
                    "provider_name": "Fireworks",
                    "endpoint_id": "fireworks/qwen",
                    "is_byok": False,
                },
            },
        )

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='qwen/qwen3.8-2.4t-a95b',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
        )

        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.stats["provider"] == "openrouter"
        assert saved_query.stats["routed_provider"] == "Fireworks"
        assert saved_query.stats["openrouter"]["endpoint_id"] == "fireworks/qwen"
        assert saved_query.stats["provider_calls"] == [{
            "provider": "openrouter",
            "routed_provider": "Fireworks",
        }]
        assert result["stats"]["routed_provider"] == "Fireworks"

    def test_build_root_telemetry_output_keeps_only_success_answer_and_structured_output(self):
        payload = llmClient._build_root_telemetry_output(
            {
                "status": True,
                "answer": "Respuesta",
                "structured_output": {"customer_id": "c-1"},
                "answer_format": "json",
                "additional_data": {"ignored": True},
                "schema_valid": True,
            }
        )

        assert payload == {
            "success": True,
            "result": {
                "answer": "Respuesta",
                "structured_output": {"customer_id": "c-1"},
            },
        }

    def test_invoke_persists_request_source_in_query_stats(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.llmquery_repo.add_query.side_effect = lambda query: setattr(query, "id", 42)

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            execution_metadata={"request_source": "iatoolkit_mcp"},
        )

        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.stats["request_source"] == "iatoolkit_mcp"
        assert result["stats"]["request_source"] == "iatoolkit_mcp"

    def test_invoke_persists_execution_trace_columns(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.llmquery_repo.add_query.side_effect = lambda query: setattr(query, "id", 42)
        input_files = [{"filename": "a.pdf", "type": "application/pdf", "storage_key": "companies/x/invocation_inputs/1/a.pdf"}]

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            execution_trace={
                "prompt_name": "sales_prompt",
                "prompt_inputs": {"customer_id": "c-1"},
                "input_files": input_files,
            },
        )

        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.prompt_name == "sales_prompt"
        assert saved_query.prompt_inputs == {"customer_id": "c-1"}
        assert saved_query.input_files == input_files
        assert saved_query.input_files_purged_at is None

    def test_invoke_without_execution_trace_leaves_trace_columns_empty(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.llmquery_repo.add_query.side_effect = lambda query: setattr(query, "id", 42)

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
        )

        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        assert saved_query.prompt_name is None
        assert saved_query.prompt_inputs is None
        assert saved_query.input_files is None

    def test_invoke_compacts_tool_router_metadata_in_query_stats(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.llmquery_repo.add_query.side_effect = lambda query: setattr(query, "id", 42)

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            execution_metadata={
                "tool_router": {
                    "candidate_count": 30,
                    "selected_count": 2,
                    "selection_mode": "prompt_explicit",
                    "fallback_reason": None,
                    "selector_latency_ms": 0,
                    "router_skipped": True,
                    "configured_tool_names": ["contract_signatures", "gestor_search"],
                    "matched_tool_names": ["contract_signatures", "gestor_search"],
                    "missing_tool_names": [],
                    "forced_tool_names": ["iat_memory_search"],
                    "hook_metadata": {
                        "top_k": 8,
                        "selected_tool_names": ["contract_signatures", "gestor_search"],
                        "ranked_tools_preview": [
                            {"name": "contract_signatures", "score": 0.91},
                            {"name": "gestor_search", "score": 0.72},
                        ],
                    },
                }
            },
        )

        saved_query = self.llmquery_repo.add_query.call_args.args[0]
        tool_router_stats = saved_query.stats["tool_router"]
        assert tool_router_stats == {
            "candidate_count": 30,
            "selected_count": 2,
            "selection_mode": "prompt_explicit",
            "fallback_reason": None,
            "selector_latency_ms": 0,
            "router_skipped": True,
            "configured_count": 2,
            "matched_count": 2,
            "missing_count": 0,
            "forced_count": 1,
            "top_k": 8,
            "hook_selected_count": 2,
            "ranked_preview_count": 2,
        }
        assert "configured_tool_names" not in tool_router_stats
        assert "matched_tool_names" not in tool_router_stats
        assert "hook_metadata" not in tool_router_stats
        assert result["stats"]["tool_router"] == tool_router_stats

    def test_invoke_formats_whatsapp_answers_as_plaintext(self):
        self.mock_proxy.create_response.return_value = LLMResponse(
            id='response_wa', model='gpt-4o', status='completed',
            output_text=json.dumps({
                "answer": "<p>Hola Fernando.</p><p>Linea dos<br>Linea tres</p>",
                "additional_data": {},
            }),
            output=[], usage=Usage(input_tokens=100, output_tokens=50, total_tokens=150)
        )

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            execution_metadata={"delivery_channel": "whatsapp"},
        )

        assert result["answer"] == "Hola Fernando.\n\nLinea dos\nLinea tres"

    def test_invoke_keeps_html_for_non_whatsapp_channels(self):
        self.mock_proxy.create_response.return_value = LLMResponse(
            id='response_html', model='gpt-4o', status='completed',
            output_text=json.dumps({
                "answer": "Hola **Fernando**",
                "additional_data": {},
            }),
            output=[], usage=Usage(input_tokens=100, output_tokens=50, total_tokens=150)
        )

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            execution_metadata={"delivery_channel": "chat"},
        )

        assert result["answer"] == "<p>Hola <strong>Fernando</strong></p>"

    def test_invoke_forwards_telemetry_request_to_llm_proxy(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        telemetry_request = {
            "requested": True,
            "enabled": True,
            "provider": "braintrust",
            "project": "acme-prod",
        }

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            telemetry_request=telemetry_request,
        )

        first_call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert first_call_kwargs["telemetry_request"] == telemetry_request
        assert first_call_kwargs["telemetry_execution"] is self.telemetry_service_mock.start_execution.return_value

    def test_invoke_passes_reasoning_override_to_model_registry(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        self.model_registry_mock.resolve_request_params.return_value = {
            "text": {"verbosity": "medium"},
            "reasoning": {"effort": "high"},
        }

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={"verbosity": "medium"},
            reasoning={"effort": "high"},
            images=[],
        )

        self.model_registry_mock.resolve_request_params.assert_called_once_with(
            model='gpt-5',
            text={"verbosity": "medium"},
            reasoning={"effort": "high"},
        )
        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['reasoning'] == {"effort": "high"}
        assert call_kwargs['text'] == {"verbosity": "medium"}

    def test_invoke_passes_request_metadata_to_proxy(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            request_metadata={
                "prompt_name": "sales_prompt",
                "prompt_version": "3",
                "prompt_variant": "control",
            },
        )

        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs["metadata"] == {
            "prompt_name": "sales_prompt",
            "prompt_version": "3",
            "prompt_variant": "control",
        }

    def test_invoke_sends_neither_a_previous_response_nor_store(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response

        result = self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
        )

        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert 'previous_response_id' not in call_kwargs
        assert 'store' not in call_kwargs
        assert result['response_id'] == 'response_123'

    def test_invoke_passes_tool_choice_override_to_initial_llm_call(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[{"name": "iat_memory_search"}],
            tool_choice_override='iat_memory_search',
            text={},
            images=[],
        )

        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['tool_choice'] == 'iat_memory_search'

    def test_invoke_without_tools_does_not_send_tool_choice(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
        )

        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['tools'] == []
        assert call_kwargs['tool_choice'] is None

    def test_invoke_processes_generated_images(self):
        """Test que verifica que las imágenes generadas se suben al storage y se actualiza la respuesta."""
        # 1. Configurar respuesta del LLM con una imagen en Base64
        base64_data = "SGVsbG8="  # 'Hello' en base64
        mime_type = "image/png"

        mock_response = LLMResponse(
            id='resp_img', model='gpt-4o', status='completed',
            output_text='{"answer": "Look at this", "additional_data": {}}',
            output=[], usage=Usage(10, 10, 20),
            content_parts=[
                {'type': 'text', 'text': 'Look at this'},
                {
                    'type': 'image',
                    'source': {
                        'type': 'base64',
                        'media_type': mime_type,
                        'data': base64_data
                    }
                }
            ]
        )
        self.mock_proxy.create_response.return_value = mock_response

        # 2. Configurar el mock de storage para devolver URLs simuladas
        self.storage_service_mock.store_generated_image.return_value = {
            'storage_key': 'companies/test_company/generated_images/uuid.png',
            'url': 'https://s3.amazonaws.com/bucket/uuid.png?token=...'
        }

        # 3. Invocar
        result = self.client.invoke(
            company=self.company, user_identifier='user1', question='q', context='c', tools=[], text={}, model='gpt-5', images=[]
        )

        # 4. Validar llamada a storage service
        self.storage_service_mock.store_generated_image.assert_called_once_with(
            'test_company', base64_data, mime_type
        )

        # 5. Validar que la respuesta final contiene la URL y no el base64
        content_parts = result['content_parts']
        assert len(content_parts) == 2

        image_part = content_parts[1]
        assert image_part['type'] == 'image'
        # El tipo de fuente debe haber cambiado a 'url'
        assert image_part['source']['type'] == 'url'
        assert image_part['source']['url'] == 'https://s3.amazonaws.com/bucket/uuid.png?token=...'
        assert image_part['source']['storage_key'] == 'companies/test_company/generated_images/uuid.png'
        # Asegurarse que el campo data (base64) ya no existe para ahorrar espacio
        assert 'data' not in image_part['source']


    def test_invoke_success_with_images(self):
        """Test de una llamada invoke exitosa con imagenes."""
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        fake_images = [{'name': 'x.png', 'base64': '...'}]

        result = self.client.invoke(
            company=self.company, user_identifier='user1', model='gpt-5',question='q', context='c', tools=[], text={}, images=fake_images
        )

        self.mock_proxy.create_response.assert_called_once()
        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['images'] == fake_images
        assert call_kwargs['attachments'] == []

        assert result['valid_response'] is True
        self.llmquery_repo.add_query.assert_called_once()

    def test_invoke_handles_function_calls(self):
        """Tests that invoke correctly handles function calls."""
        # 1. Create a mock for the dispatcher service
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.return_value = '{"status": "ok"}'

        # 2. Create a mock injector that knows how to provide the dispatcher mock
        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        # 3. Create a mock IAToolkit instance
        toolkit_mock = MagicMock()
        # Make its _get_injector() method return our mock injector
        toolkit_mock.get_injector.return_value = injector_mock

        fake_images = [{'name': 'x.png', 'base64': '...'}]

        # 4. Use patch to replace `current_iatoolkit` with our mock toolkit
        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            # 5. Define the sequence of LLM responses
            tool_call = ToolCall('call1', 'function_call', 'test_func', '{"a": 1}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            # 6. Invoke the client. Now, when it calls current_iatoolkit, it will get our mock.
            result = self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[{}], text={}, images=fake_images
            )

        # 7. Assertions
        assert self.mock_proxy.create_response.call_count == 2

        # Verify that the dispatcher was correctly retrieved and called (including request_images)
        dispatcher_mock.dispatch.assert_called_once_with(
            company_short_name='test_company',
            function_name='test_func',
            user_identifier='user1',
            _iat_runtime_source='',
            request_images=fake_images,
            a=1
        )

        # Verify that the function output was reinjected into the history
        second_call_args = self.mock_proxy.create_response.call_args_list[1].kwargs
        assistant_tool_call_message = second_call_args['input'][1]
        function_output_message = second_call_args['input'][2]
        assert assistant_tool_call_message == {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call1",
                    "type": "function",
                    "function": {
                        "name": "test_func",
                        "arguments": '{"a": 1}',
                    },
                }
            ],
        }
        assert function_output_message.get('type') == 'function_call_output'
        assert function_output_message.get('output') == '{"status": "ok"}'
        assert second_call_args['attachments'] == []
        assert result['history_messages'] == [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {
                            "name": "test_func",
                            "arguments": '{"a": 1}',
                        },
                    }
                ],
            },
            {
                "type": "function_call_output",
                "call_id": "call1",
                "status": "completed",
                "output": '{"status": "ok"}',
            },
            {
                "role": "assistant",
                "content": json.dumps({"answer": "Test response", "additional_data": {}}),
            },
        ]

    def test_invoke_cuts_a_tool_output_past_the_cap_before_the_model_reads_it(self):
        """BL-009: every round resends every output, so one huge result is cut with a notice."""
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.return_value = "r" * (self.client.MAX_TOOL_OUTPUT_CHARS * 2)
        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock
        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            tool_call = ToolCall('call1', 'function_call', 'test_func', '{"a": 1}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]
            result = self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[{}], text={}
            )

        sent = self.mock_proxy.create_response.call_args_list[1].kwargs['input'][2]['output']
        stored = next(m for m in result['history_messages'] if m.get('type') == 'function_call_output')['output']
        assert sent == stored
        assert len(sent) < self.client.MAX_TOOL_OUTPUT_CHARS + 400
        assert "Resultado cortado" in sent

    def test_invoke_records_tool_child_span_for_successful_dispatch(self):
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.return_value = {
            "status": "ok",
            "api_key": "super-secret",
            "__native_attachments__": [
                {"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}
            ],
        }

        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        telemetry_execution = MagicMock()
        tool_span = MagicMock()
        telemetry_execution.start_child_span.return_value = tool_span
        telemetry_execution.build_stats.return_value = None
        self.telemetry_service_mock.start_execution.return_value = telemetry_execution

        fake_images = [{'name': 'x.png', 'base64': '...'}]

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            tool_call = ToolCall('call1', 'function_call', 'test_func', '{"a": 1}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            self.client.invoke(
                company=self.company,
                user_identifier='user1',
                model='gpt-5',
                question='q',
                context='c',
                tools=[{}],
                text={},
                images=fake_images,
                execution_metadata={"request_source": "chat_ui"},
            )

        start_event = telemetry_execution.start_child_span.call_args.kwargs["event"]
        assert start_event["metadata"]["tool_name"] == "test_func"
        assert start_event["metadata"]["request_source"] == "chat_ui"
        assert start_event["input"]["arguments"]["request_images"] == {
            "count": 1,
            "content": "[OMITTED_IMAGES]",
        }

        finish_event = telemetry_execution.log_child_span.call_args.args[1]
        assert finish_event["metadata"]["status"] == "completed"
        assert finish_event["metadata"]["output_type"] == "dict"
        assert finish_event["metadata"]["attachments_count"] == 1
        assert finish_event["output"]["preview"]["status"] == "ok"
        assert finish_event["output"]["preview"]["api_key"] == "[REDACTED]"
        telemetry_execution.end_child_span.assert_called_once_with(tool_span)

    def test_invoke_records_tool_child_span_error_when_dispatch_fails(self):
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.side_effect = Exception("boom")

        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        telemetry_execution = MagicMock()
        tool_span = MagicMock()
        telemetry_execution.start_child_span.return_value = tool_span
        telemetry_execution.build_stats.return_value = None
        self.telemetry_service_mock.start_execution.return_value = telemetry_execution

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            tool_call = ToolCall('call1', 'function_call', 'test_func', '{"a": 1}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            self.client.invoke(
                company=self.company,
                user_identifier='user1',
                model='gpt-5',
                question='q',
                context='c',
                tools=[{}],
                text={},
                images=[],
            )

        finish_event = telemetry_execution.log_child_span.call_args.args[1]
        assert finish_event["metadata"]["status"] == "error"
        assert "error en dispatch para tool 'test_func'" in finish_event["metadata"]["error_message"]
        telemetry_execution.end_child_span.assert_called_once_with(tool_span)

    @pytest.mark.parametrize(
        "error_type",
        [IAToolkitException.ErrorType.DATABASE_ERROR, IAToolkitException.ErrorType.INVALID_SQL],
    )
    def test_invoke_records_tool_child_span_for_sql_retry_generation(self, caplog, error_type):
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.side_effect = IAToolkitException(
            error_type,
            "syntax error near FROM",
        )

        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        telemetry_execution = MagicMock()
        tool_span = MagicMock()
        telemetry_execution.start_child_span.return_value = tool_span
        telemetry_execution.build_stats.return_value = None
        self.telemetry_service_mock.start_execution.return_value = telemetry_execution

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock), \
                caplog.at_level(logging.INFO):
            tool_call = ToolCall('call1', 'function_call', 'run_sql', '{"query": "select * from sales"}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            self.client.invoke(
                company=self.company,
                user_identifier='user1',
                model='gpt-5',
                question='q',
                context='c',
                tools=[{}],
                text={},
                images=[],
            )

        finish_event = telemetry_execution.log_child_span.call_args.args[1]
        assert finish_event["metadata"]["status"] == "retry_generated"
        assert "ERROR DE EJECUCIÓN DE HERRAMIENTA" in finish_event["output"]["preview"]
        telemetry_execution.end_child_span.assert_called_once_with(tool_span)

        # A correction is an expected path: logged at INFO, with the tool and the
        # error, under a fixed template so APM groups every correction together.
        retry_records = [r for r in caplog.records if str(r.msg).startswith("[%s] Error de SQL en '%s'")]
        assert len(retry_records) == 1
        assert retry_records[0].levelno == logging.INFO
        assert "'run_sql'" in retry_records[0].getMessage()
        assert "syntax error near FROM" in retry_records[0].getMessage()

    def test_invoke_passes_native_attachments_to_llm_proxy(self):
        self.mock_proxy.create_response.return_value = self.mock_llm_response
        native_attachments = [
            {"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}
        ]

        self.client.invoke(
            company=self.company,
            user_identifier='user1',
            model='gpt-5',
            question='q',
            context='c',
            tools=[],
            text={},
            images=[],
            attachments=native_attachments,
        )

        self.mock_proxy.create_response.assert_called_once()
        call_kwargs = self.mock_proxy.create_response.call_args.kwargs
        assert call_kwargs['attachments'] == native_attachments

    def test_invoke_reinjects_native_attachments_returned_by_tool(self):
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.return_value = {
            "status": "success",
            "page": {"page_id": 14, "title": "Reporte"},
            "__native_attachments__": [
                {"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}
            ],
        }

        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            tool_call = ToolCall('call1', 'function_call', 'iat_memory_get_page', '{"page_id": 14}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[{}], text={}, images=[]
            )

        second_call_args = self.mock_proxy.create_response.call_args_list[1].kwargs
        function_output_message = second_call_args['input'][2]
        parsed_output = json.loads(function_output_message.get('output'))
        assert "__native_attachments__" not in parsed_output
        assert second_call_args['attachments'] == [
            {"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}
        ]

    def test_invoke_serializes_dict_function_output_as_json(self):
        dispatcher_mock = MagicMock()
        dispatcher_mock.dispatch.return_value = {"status": "ok", "count": 2}

        injector_mock = MagicMock()
        injector_mock.get.return_value = dispatcher_mock

        toolkit_mock = MagicMock()
        toolkit_mock.get_injector.return_value = injector_mock

        with patch('iatoolkit.current_iatoolkit', return_value=toolkit_mock):
            tool_call = ToolCall('call1', 'function_call', 'test_func', '{"a": 1}')
            response_with_tools = LLMResponse('r1', 'gpt-4o', 'completed', '', [tool_call], Usage(10, 5, 15))
            self.mock_proxy.create_response.side_effect = [response_with_tools, self.mock_llm_response]

            self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[{}], text={}, images=[]
            )

        second_call_args = self.mock_proxy.create_response.call_args_list[1].kwargs
        function_output_message = second_call_args['input'][2]
        parsed_output = json.loads(function_output_message.get('output'))
        assert parsed_output == {"status": "ok", "count": 2}

    def test_invoke_llm_api_error_propagates(self):
        """Test que los errores de la API del LLM se propagan como IAToolkitException."""
        self.mock_proxy.create_response.side_effect = Exception("API Communication Error")

        with pytest.raises(IAToolkitException, match="Error calling LLM API"):
            self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[], text={}, images=[]
            )
        # Verificar que se guarda un registro de error en la BD
        self.llmquery_repo.add_query.assert_called_once()
        log_arg = self.llmquery_repo.add_query.call_args[0][0]
        assert log_arg.valid_response is False
        assert "API Communication Error" in log_arg.output

    def test_invoke_error_log_keeps_execution_trace(self):
        self.mock_proxy.create_response.side_effect = Exception("API Communication Error")

        with pytest.raises(IAToolkitException, match="Error calling LLM API"):
            self.client.invoke(
                company=self.company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[], text={}, images=[],
                execution_trace={"prompt_name": "sales_prompt", "prompt_inputs": {"customer_id": "c-1"}},
            )

        log_arg = self.llmquery_repo.add_query.call_args[0][0]
        assert log_arg.valid_response is False
        assert log_arg.prompt_name == "sales_prompt"
        assert log_arg.prompt_inputs == {"customer_id": "c-1"}

    def test_invoke_logs_error_with_captured_company_id_when_company_becomes_detached(self):
        class FlakyCompany:
            short_name = "test_company"
            name = "Test Company"

            def __init__(self):
                self._reads = 0

            @property
            def id(self):
                self._reads += 1
                if self._reads == 1:
                    return 77
                raise DetachedInstanceError("detached")

        flaky_company = FlakyCompany()
        self.mock_proxy.create_response.side_effect = Exception("API Communication Error")

        with pytest.raises(IAToolkitException, match="Error calling LLM API"):
            self.client.invoke(
                company=flaky_company, user_identifier='user1', model='gpt-5', question='q', context='c', tools=[], text={}, images=[]
            )

        log_arg = self.llmquery_repo.add_query.call_args[0][0]
        assert log_arg.company_id == 77

    def test_the_client_never_initializes_context_at_the_provider(self):
        # The context travels as the first message of the client-side history
        # (BL-009); a separate call to send it existed only for server-side history.
        assert not hasattr(self.client, "set_company_context")

    def test_decode_response_valid_json(self):
        """Test de decodificación de una respuesta JSON válida."""
        response = LLMResponse('r1', 'm1', 'completed', '```json\n{"answer": "hola"}\n```', [], Usage(1, 1, 2))

        # Simular una respuesta con fallback
        with patch('json.loads', return_value={'answer': 'hola'}):
            decoded = self.client.decode_response(response)
            assert decoded['answer_format'] == 'json_fallback'

        # Simular una respuesta completa y válida
        with patch('json.loads', return_value={'answer': 'hola', 'additional_data': {}}):
            decoded = self.client.decode_response(response)
            assert decoded['status'] is True
            assert decoded['answer'] == 'hola'
            assert decoded['answer_format'] == 'json_string'
            assert decoded["additional_data"] == {}

    def test_json_fallback_keeps_the_answer_as_json(self):
        """A JSON answer without the chat envelope (a structured agent run with a
        chat role, so no schema is applied) is kept as JSON, not as a Python repr."""
        payload = {"filas": 3, "total": 5202.75, "ok": True, "nota": None, "resumen": "Tres filas, ñandú"}
        response = LLMResponse('r1', 'm1', 'completed', '```json\n' + json.dumps(payload) + '\n```', [], Usage(1, 1, 2))

        decoded = self.client.decode_response(response)

        assert decoded['answer_format'] == 'json_fallback' and decoded['status'] is True
        assert json.loads(decoded['answer']) == payload
        assert "ñandú" in decoded['answer'] and "True" not in decoded['answer']
        assert decoded['parsed_json'] == payload

    def test_decode_response_accepts_canonical_additional_data(self):
        response = LLMResponse(
            'r1',
            'm1',
            'completed',
            json.dumps({"answer": "hola", "additional_data": {"customer_id": "c-1"}}),
            [],
            Usage(1, 1, 2),
        )

        decoded = self.client.decode_response(response)

        assert decoded["status"] is True
        assert decoded["answer"] == "hola"
        assert decoded["additional_data"] == {"customer_id": "c-1"}

    def test_decode_response_rescues_legacy_additional_data_from_json_fallback(self):
        response = LLMResponse(
            'r1',
            'm1',
            'completed',
            (
                '{"answer": "<table><tr><td>ok</td></tr></table>", '
                '"aditional_data": {\'check_list\': false, \'problems\': \'faltan poderes\'}}'
            ),
            [],
            Usage(1, 1, 2),
        )

        decoded = self.client.decode_response(response)

        assert decoded["status"] is True
        assert decoded["answer"] == "<table><tr><td>ok</td></tr></table>"
        assert decoded["answer_format"] == "plaintext_fallback_rescued"
        assert decoded["additional_data"] == {
            "check_list": False,
            "problems": "faltan poderes",
        }

    def test_decode_response_extracts_embedded_additional_data_from_plaintext(self):
        response = LLMResponse(
            'r1',
            'm1',
            'completed',
            (
                "<ul>\n"
                "  <li>rut: 76053255-K</li>\n"
                "  <li>company_name: LONCOTEC S.A.</li>\n"
                "</ul>\n"
                '{"additional_data":{"rut":"76053255-K","company_name":"LONCOTEC S.A.",'
                '"annual_sales":312000000}}'
            ),
            [],
            Usage(1, 1, 2),
        )

        decoded = self.client.decode_response(response)

        assert decoded["status"] is True
        assert decoded["answer_format"] == "plaintext"
        assert decoded["answer"] == (
            "<ul>\n"
            "  <li>rut: 76053255-K</li>\n"
            "  <li>company_name: LONCOTEC S.A.</li>\n"
            "</ul>"
        )
        assert decoded["additional_data"] == {
            "rut": "76053255-K",
            "company_name": "LONCOTEC S.A.",
            "annual_sales": 312000000,
        }

    def test_apply_response_contract_sets_structured_output_on_valid_schema(self):
        decoded = {
            "status": False,
            "output_text": '{"customer_id":"c-100"}',
            "answer": "",
            "additional_data": {},
            "answer_format": "plaintext",
            "error_message": "legacy error",
        }
        contract = {
            "schema": {
                "type": "object",
                "required": ["customer_id"],
                "properties": {
                    "customer_id": {"type": "string"},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        result = self.client._apply_response_contract(decoded, contract)

        assert result["status"] is True
        assert result["schema_applied"] is True
        assert result["schema_valid"] is True
        assert result["structured_output"]["customer_id"] == "c-100"
        assert result["answer"] == ""
        assert result["answer_format"] == "structured_only"

    def test_apply_response_contract_strict_maps_optional_nulls_back_to_absent(self):
        # A strict provider schema made "segment" nullable; the stored one did not.
        decoded = {
            "status": False,
            "output_text": '{"customer_id":"c-100","segment":null}',
            "answer": "",
            "additional_data": {},
            "answer_format": "plaintext",
        }
        contract = {
            "schema": {
                "type": "object",
                "required": ["customer_id"],
                "properties": {
                    "customer_id": {"type": "string"},
                    "segment": {"type": "string"},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        result = self.client._apply_response_contract(decoded, contract)

        assert result["schema_valid"] is True
        assert result["structured_output"] == {"customer_id": "c-100"}

    def test_apply_response_contract_accepts_answer_with_additional_data_payload(self):
        decoded = {
            "status": True,
            "output_text": json.dumps({
                "answer": "ok",
                "additional_data": {"customer_id": "c-100"},
            }),
            "parsed_json": {
                "answer": "ok",
                "additional_data": {"customer_id": "c-100"},
            },
            "answer": "ok",
            "additional_data": {"customer_id": "c-100"},
            "answer_format": "json_string",
            "error_message": "",
        }
        contract = {
            "schema": {
                "type": "object",
                "required": ["customer_id"],
                "properties": {
                    "customer_id": {"type": "string"},
                },
            },
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
        }

        result = self.client._apply_response_contract(decoded, contract)

        assert result["schema_applied"] is True
        assert result["schema_valid"] is True
        assert result["structured_output"] == {"customer_id": "c-100"}
        # Keeps chat-compatible answer but exposes structured payload.
        assert result["answer"] == "ok"

    def test_apply_response_contract_raises_on_strict_schema_mismatch(self):
        decoded = {
            "status": True,
            "output_text": '{"score": 10}',
            "answer": "fallback",
            "additional_data": {},
            "answer_format": "plaintext",
            "error_message": "",
        }
        contract = {
            "schema": {
                "type": "object",
                "required": ["customer_id"],
                "properties": {
                    "customer_id": {"type": "string"},
                },
            },
            "schema_mode": "strict",
            "response_mode": "chat_compatible",
        }

        with pytest.raises(IAToolkitException):
            self.client._apply_response_contract(decoded, contract)

    def test_apply_response_contract_accepts_json_payload_embedded_in_answer_field(self):
        decoded = {
            "status": True,
            "output_text": json.dumps({
                "answer": "{\"sales_2025\":[{\"id\":1,\"country\":\"Chile\",\"sales\":100.5}]}",
                "additional_data": {},
            }),
            "parsed_json": {
                "answer": "{\"sales_2025\":[{\"id\":1,\"country\":\"Chile\",\"sales\":100.5}]}",
                "additional_data": {},
            },
            "answer": "{\"sales_2025\":[{\"id\":1,\"country\":\"Chile\",\"sales\":100.5}]}",
            "additional_data": {},
            "answer_format": "json_string",
            "error_message": "",
        }
        contract = {
            "schema": {
                "type": "object",
                "required": ["sales_2025"],
                "properties": {
                    "sales_2025": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["id", "country", "sales"],
                            "properties": {
                                "id": {"type": "integer"},
                                "country": {"type": "string"},
                                "sales": {"type": "number"},
                            },
                        },
                    }
                },
            },
            "schema_mode": "strict",
            "response_mode": "chat_compatible",
        }

        result = self.client._apply_response_contract(decoded, contract)

        assert result["schema_applied"] is True
        assert result["schema_valid"] is True
        assert result["structured_output"]["sales_2025"][0]["country"] == "Chile"

    def test_apply_response_contract_prunes_additional_properties_for_openai_compatible(self):
        decoded = {
            "status": True,
            "output_text": '{"paper_title":"Study title","authors":["A. One"],"publication_date":"2021","diseases_studied":["depression"],"patient_count":10,"mri_types":["structural_mri"],"brain_atlases":[],"other":"noise"}',
            "answer": "",
            "additional_data": {},
            "answer_format": "plaintext",
            "error_message": "",
        }
        contract = {
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "paper_title",
                    "authors",
                    "publication_date",
                    "diseases_studied",
                    "patient_count",
                    "mri_types",
                    "brain_atlases",
                ],
                "properties": {
                    "paper_title": {"type": ["string", "null"]},
                    "authors": {"type": "array", "items": {"type": "string"}},
                    "publication_date": {"type": ["string", "null"]},
                    "diseases_studied": {"type": "array", "items": {"type": "string"}},
                    "patient_count": {"type": ["integer", "null"]},
                    "mri_types": {"type": "array", "items": {"type": "string"}},
                    "brain_atlases": {"type": "array", "items": {"type": "string"}},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
            "provider": "openai_compatible",
        }

        result = self.client._apply_response_contract(decoded, contract)

        assert result["schema_applied"] is True
        assert result["schema_valid"] is True
        assert result["structured_output"]["paper_title"] == "Study title"
        assert "other" not in result["structured_output"]

    def test_apply_response_contract_keeps_strict_failure_for_native_schema_providers(self):
        decoded = {
            "status": True,
            "output_text": '{"paper_title":"Study title","other":"noise"}',
            "answer": "",
            "additional_data": {},
            "answer_format": "plaintext",
            "error_message": "",
        }
        contract = {
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["paper_title"],
                "properties": {
                    "paper_title": {"type": ["string", "null"]},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
            "provider": "openai",
        }

        with pytest.raises(IAToolkitException):
            self.client._apply_response_contract(decoded, contract)

    def test_apply_response_contract_uses_additional_data_when_no_contract(self):
        decoded = {
            "status": True,
            "output_text": '{"answer":"ok","additional_data":{"employees":[{"id":1}]}}',
            "answer": "ok",
            "additional_data": {"employees": [{"id": 1}]},
            "answer_format": "json_string",
            "error_message": "",
        }

        result = self.client._apply_response_contract(decoded, None)

        assert result["structured_output"] == {"employees": [{"id": 1}]}
        assert result["schema_applied"] is False
        assert result["schema_valid"] is None


class TestFormatHtmlSanitization:
    """format_html output is injected into the chat DOM as HTML and stored for the
    admin inspector; the model echoes tenant data (SQL rows, RAG docs, tool
    results), so anything executable planted there must be stripped."""

    def setup_method(self):
        self.tiktoken_patcher = patch('iatoolkit.services.llm_client_service.tiktoken')
        self.tiktoken_patcher.start()
        self.client = llmClient(
            llmquery_repo=MagicMock(),
            util=MagicMock(),
            llm_proxy=MagicMock(),
            model_registry=MagicMock(spec=ModelRegistry),
            storage_service=MagicMock(spec=StorageService),
            telemetry_service=MagicMock(),
        )

    def teardown_method(self):
        patch.stopall()

    @pytest.mark.parametrize("payload", [
        '<img src=x onerror="alert(1)">',
        '<svg onload=alert(1)></svg>',
        '<a href="javascript:alert(1)">click</a>',
        '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
        '<p onmouseover=alert(1)>hover</p>',
        '<script>alert(1)</script><b>after</b>',
    ])
    def test_format_html_strips_executable_markup_from_raw_html_answers(self, payload):
        html = self.client.format_html(payload)

        lowered = html.lower()
        assert "<script" not in lowered
        assert "onerror" not in lowered and "onload" not in lowered and "onmouseover" not in lowered
        assert "javascript:" not in lowered
        assert "<iframe" not in lowered and "<svg" not in lowered

    def test_format_html_strips_executable_markup_embedded_in_markdown(self):
        # Pure markdown (no literal tags, so it takes the markdown2 branch) whose
        # rendered link would carry a javascript: URL.
        html = self.client.format_html('# Title\n\nSee [here](javascript:alert(1)) now\n\n- item')

        assert "<h1>" in html and "<li>" in html
        assert "javascript:" not in html.lower()
        assert "here" in html

    def test_format_html_keeps_markdown_formatting_and_safe_links(self):
        html = self.client.format_html(
            "## Report\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n[docs](https://example.com/x) and `code`"
        )

        assert "<h2>" in html
        assert "<code>" in html
        assert 'href="https://example.com/x"' in html


class TestFormatHtmlMixedMarkdownAndHtml:
    """Models mix an HTML table with markdown around it (BL-023 testing on
    Render): both must render, the markdown included."""

    def setup_method(self):
        self.client = llmClient.__new__(llmClient)

    def test_markdown_after_an_html_table_is_rendered(self):
        html = self.client.format_html(
            "Comparé los meses.\n"
            "<table><thead><tr><th>Mes</th></tr></thead>\n"
            "<tbody><tr><td>Enero</td></tr></tbody></table>\n"
            "Lo que muestran los números:\n"
            "- **La caída fue estructural.** Sin excepción.\n"
            "- **El mejor mes** fue febrero.\n\n"
            "Una corrección: son **65 líneas**."
        )

        assert "<table>" in html and "<td>Enero</td>" in html
        assert "<li><strong>La caída fue estructural.</strong> Sin excepción.</li>" in html
        assert "<strong>65 líneas</strong>" in html
        assert "**" not in html
        assert "números:-" not in html

    def test_indented_html_is_not_turned_into_code(self):
        html = self.client.format_html(
            "<p>Resumen:</p>\n    <table class=\"table\">\n  <tbody>\n    <tr><td>1</td></tr>\n  </tbody>\n</table>"
        )

        assert "<pre>" not in html and "<code>" not in html
        assert "<td>1</td>" in html

    def test_a_pure_html_answer_keeps_its_markup(self):
        html = self.client.format_html(
            '<p>✅ Tu archivo ventas.xlsx ha sido generado:</p>\n'
            '<a href="https://example.com/ventas.xlsx" download>\n    📥 Descargar\n</a>'
        )

        assert "<p>✅ Tu archivo ventas.xlsx ha sido generado:</p>" in html
        assert 'href="https://example.com/ventas.xlsx"' in html
        assert "<pre>" not in html

    def test_markdown_tables_render(self):
        html = self.client.format_html("| Mes | 2024 |\n|---|---|\n| Enero | 1 |")

        assert "<table>" in html and "<td>Enero</td>" in html

    def test_markdown_inside_a_div_is_rendered(self):
        # A prompt asks for <div class="categoria"> sections and the model writes
        # its headings, tables and bullets inside them.
        html = self.client.format_html(
            '<div class="ficha-categorias">\n'
            '<div class="categoria">\n'
            '### Top clientes\n'
            '| Cliente | Volumen |\n|---|---|\n| Pacific | 236 |\n'
            '</div>\n'
            '<div class="categoria">\n'
            '### Observaciones\n'
            '- **Liderazgo:** ajustado\n'
            '</div>\n'
            '</div>'
        )

        assert "<h3>Top clientes</h3>" in html
        assert "<table>" in html and "<td>Pacific</td>" in html
        assert "<li><strong>Liderazgo:</strong> ajustado</li>" in html
        assert "###" not in html and "|---|" not in html
        assert "markdown=" not in html

    def test_markdown_inside_a_section_is_rendered(self):
        html = self.client.format_html("<section>\n## Resumen\n\n1. uno\n2. dos\n</section>")

        assert "<h2>Resumen</h2>" in html
        assert "<li>uno</li>" in html

    def test_html_inside_a_div_stays_html(self):
        html = self.client.format_html(
            '<div class="x">\n  <table class="table">\n    <tbody>\n      <tr><td>1</td></tr>\n'
            '    </tbody>\n  </table>\n  <p>Texto <b>b</b></p>\n</div>'
        )

        assert "<td>1</td>" in html and "<p>Texto <b>b</b></p>" in html
        assert "<pre>" not in html and "<code>" not in html

    def test_a_div_inside_fenced_code_is_left_alone(self):
        html = self.client.format_html('```html\n<div class="x">\n### no\n</div>\n```')

        assert "markdown=" not in html
        assert "&lt;div class=&quot;x&quot;&gt;" in html or '&lt;div class="x"&gt;' in html

    def test_underscores_inside_words_are_not_emphasis(self):
        html = self.client.format_html("La columna fecha_venta y NO_LO_SE.")

        assert "fecha_venta" in html and "NO_LO_SE" in html
        assert "<em>" not in html

    def test_fenced_code_is_left_as_written(self):
        html = self.client.format_html("Ejemplo:\n\n```sql\nSELECT a,\n       b\nFROM t;\n```")

        assert "SELECT a,\n       b\nFROM t;" in html


class TestMarkdownAsTheAnswerFormat:
    """Models answer in markdown (BL-023, PR-6): column alignment survives the
    sanitizer, and channels without HTML get readable text."""

    def setup_method(self):
        self.client = llmClient.__new__(llmClient)

    def test_a_mermaid_block_keeps_its_language_for_the_chat_to_draw(self):
        html = self.client.format_html("```mermaid\nflowchart LR\n  A --> B\n```\n\n```python\nprint(1)\n```")

        assert '<code class="language-mermaid">flowchart LR' in html
        # Only mermaid keeps a class: any other language stays plain code.
        assert html.count("class=") == 1

    def test_column_alignment_survives_sanitizing(self):
        html = self.client.format_html("| Año | Monto |\n|:---:|---:|\n| 2024 | $1.000 |")

        assert '<th align="center">Año</th>' in html
        assert '<td align="right">$1.000</td>' in html
        assert "style=" not in html

    def test_other_attributes_are_still_stripped_from_cells(self):
        html = self.client.format_html('<table><tr><td onclick="x()" style="color:red" align="right">1</td></tr></table>')

        assert 'align="right"' in html
        assert "onclick" not in html and "style" not in html

    def test_plaintext_reads_markdown_for_whatsapp(self):
        text = self.client.format_plaintext(
            "### Ventas USA\n\n"
            "| Año | Monto |\n|---|---:|\n| 2024 | $1.000 |\n| 2025 | $800 |\n\n"
            "- **Caída:** fuerte en Q3.\n"
            "- Ver [el reporte](https://example.com/r).\n\n"
            "Cierre."
        )

        assert text == (
            "*Ventas USA*\n\n"
            "Año | Monto\n2024 | $1.000\n2025 | $800\n\n"
            "- *Caída:* fuerte en Q3.\n"
            "- Ver el reporte: https://example.com/r.\n\n"
            "Cierre."
        )

    def test_plaintext_still_reads_html(self):
        text = self.client.format_plaintext(
            '<p>Hola <a href="https://a.cl">https://a.cl</a></p><ul><li>uno</li><li>dos</li></ul>'
        )

        assert text == "Hola https://a.cl\n\n- uno\n- dos"
