import json
# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit

import logging

import pytest
from unittest.mock import MagicMock, patch
from iatoolkit.services.query_service import QueryService, HistoryHandle
from iatoolkit.services.decision_attachments import DecisionImage, PreparedAttachments
from iatoolkit.services.user_session_context_service import UserSessionContextService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.history_manager_service import HistoryManagerService
from iatoolkit.services.context_builder_service import ContextBuilderService
from iatoolkit.repositories.models import Company
from iatoolkit.services.llm_client_service import llmClient
from iatoolkit.services.dispatcher_service import Dispatcher
from iatoolkit.services.tool_service import ToolService
from iatoolkit.common.model_registry import ModelRegistry
from iatoolkit.services.attachment_policy_service import AttachmentPolicyService
from iatoolkit.services.telemetry_service import TelemetryService
from iatoolkit.common.exceptions import IAToolkitException

# --- Constantes para los Tests ---
MOCK_COMPANY_SHORT_NAME = "test_company"
MOCK_LOCAL_USER_ID = "user-123"


class TestQueryService:
    """
    Test suite for the refactored QueryService.
    Now verifies orchestration and delegation to ContextBuilderService.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """Set up a consistent, mocked environment for each test."""
        # --- Mocks para dependencias directas ---
        self.mock_llm_client = MagicMock(spec=llmClient)
        self.mock_profile_repo = MagicMock(spec=ProfileRepo)
        self.mock_dispatcher = MagicMock(spec=Dispatcher)
        self.mock_tool_service = MagicMock(spec=ToolService)
        self.mock_i18n_service = MagicMock(spec=I18nService)
        self.mock_session_context = MagicMock(spec=UserSessionContextService)
        self.mock_configuration_service = MagicMock(spec=ConfigurationService)
        self.mock_history_manager = MagicMock(spec=HistoryManagerService)
        self.model_registry = MagicMock(spec=ModelRegistry)
        self.mock_telemetry_service = MagicMock(spec=TelemetryService)
        self.model_registry.get_provider.return_value = "openai"
        self.mock_configuration_service.get_llm_model_config.return_value = None
        # The company default is read through the same resolution the model
        # picker uses, so the double answers from whatever llm block a test set.
        self.mock_configuration_service.get_llm_configuration.side_effect = (
            lambda company_short_name: (
                (self.mock_configuration_service.get_configuration.return_value or {}).get("model"),
                [],
            )
        )
        self.mock_llm_client.count_tokens.return_value = 123
        self.mock_telemetry_service.resolve_execution_request.return_value = {}

        # New dependency mock
        self.mock_context_builder = MagicMock(spec=ContextBuilderService)
        self.mock_attachment_policy_service = MagicMock(spec=AttachmentPolicyService)
        self.mock_attachment_policy_service.normalize_mode.side_effect = (
            lambda mode: str(mode or "extracted_only").strip().lower()
            if str(mode or "extracted_only").strip().lower() in {"extracted_only", "native_only", "native_plus_extracted", "auto"}
            else "extracted_only"
        )
        self.mock_attachment_policy_service.normalize_fallback.side_effect = (
            lambda fallback: str(fallback or "extract").strip().lower()
            if str(fallback or "extract").strip().lower() in {"extract", "fail"}
            else "extract"
        )
        self.mock_attachment_policy_service.get_company_default_policy.side_effect = (
            lambda company_short_name: {
                "attachment_mode": "extracted_only",
                "attachment_fallback": "extract",
            }
        )
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = (
            lambda company_short_name, provider, files, policy, model=None: {
                "files_for_context": files or [],
                "native_attachments": [],
                "errors": [],
                "policy": {
                    "attachment_mode": (policy or {}).get("attachment_mode") or "extracted_only",
                    "attachment_fallback": (policy or {}).get("attachment_fallback") or "extract",
                },
                "capabilities": {},
                "stats": {
                    "total_files": len(files or []),
                    "native_sent_count": 0,
                    "extract_candidates": len(files or []),
                    "fallback_to_extract": 0,
                    "errors": 0,
                },
            }
        )

        QueryService.clear_tool_selector_hook()

        # --- Instancia del servicio bajo prueba ---
        self.service = QueryService(
            dispatcher=self.mock_dispatcher,
            tool_service=self.mock_tool_service,
            llm_client=self.mock_llm_client,
            profile_repo=self.mock_profile_repo,
            i18n_service=self.mock_i18n_service,
            session_context=self.mock_session_context,
            configuration_service=self.mock_configuration_service,
            history_manager=self.mock_history_manager,
            model_registry=self.model_registry,
            context_builder=self.mock_context_builder,
            attachment_policy_service=self.mock_attachment_policy_service,
            telemetry_service=self.mock_telemetry_service,
        )

        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        self.mock_company = Company(id=1, short_name=MOCK_COMPANY_SHORT_NAME)
        self.mock_profile_repo.get_company_by_short_name.return_value = self.mock_company

        # Configuración común para context builder mock
        self.mock_final_context = "built_system_context_string"
        self.mock_user_profile = {"id": MOCK_LOCAL_USER_ID, "name": "Test User"}

        self.mock_context_builder.build_system_context.return_value = (
            self.mock_final_context, self.mock_user_profile, ["query_main", "format_styles"]
        )
        self.mock_context_builder.get_selected_system_prompt_keys.return_value = ["query_main", "format_styles"]
        self.mock_session_context.get_selected_system_prompt_keys.return_value = ["query_main", "format_styles"]
        self.mock_context_builder.compute_context_version.return_value = "v_hash_123"
        self.mock_configuration_service.get_configuration.return_value = {"model": "company-default-model"}

    # --- Tests para prepare_context ---

    def test_prepare_context_delegates_to_builder_and_saves(self):
        """Prueba que prepare_context usa el builder y guarda el resultado."""
        mock_version = "v_hash_123"

        # Simular que la versión actual coincide con la cacheada (no rebuild needed)
        self.mock_session_context.get_context_version.return_value = mock_version

        result = self.service.prepare_context(MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID)

        # 1. Verifica delegación al builder
        self.mock_context_builder.build_system_context.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME, MOCK_LOCAL_USER_ID, query_text=None
        )
        self.mock_context_builder.compute_context_version.assert_called_once_with(
            self.mock_final_context
        )

        # 2. Verifica interacción con session context
        self.mock_session_context.save_profile_data.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME, MOCK_LOCAL_USER_ID, self.mock_user_profile
        )
        self.mock_session_context.save_selected_system_prompt_keys.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME, MOCK_LOCAL_USER_ID, ["query_main", "format_styles"]
        )
        self.mock_session_context.save_prepared_context.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME, MOCK_LOCAL_USER_ID, self.mock_final_context, mock_version
        )

        assert result == {'rebuild_needed': False}

    def test_prepare_context_returns_rebuild_needed_on_version_mismatch(self):
        """Prueba que indica reconstrucción si las versiones difieren."""
        self.mock_session_context.get_context_version.return_value = "v_old_version"
        self.mock_context_builder.compute_context_version.return_value = "v_new_version"

        result = self.service.prepare_context(MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID)

        assert result == {'rebuild_needed': True}

    def test_prepare_context_handles_builder_failure(self):
        """Prueba que maneja el caso donde el builder no devuelve contexto."""
        self.mock_context_builder.build_system_context.return_value = (None, None)

        result = self.service.prepare_context(MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID)

        assert result == {'rebuild_needed': True} # O manejo de error según lógica
        self.mock_session_context.save_prepared_context.assert_not_called()

    # --- Tests para set_context_for_llm ---

    def test_set_context_for_llm_delegates_to_manager(self):
        """Prueba que set_context_for_llm usa el manager para inicializar el contexto."""
        mock_version = "v_prep_abc"
        self.mock_session_context.acquire_lock.return_value = True
        self.mock_session_context.get_and_clear_prepared_context.return_value = (self.mock_final_context, mock_version)

        self.mock_configuration_service.get_configuration.return_value = {'model': 'gpt-test'}
        self.mock_history_manager.initialize_context.return_value = {'response_id': 'init_123'}

        result = self.service.set_context_for_llm(MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID)

        # Verifica persistencia de versión y release de lock
        self.mock_session_context.save_context_version.assert_called_once()
        self.mock_session_context.release_lock.assert_called_once()
        assert result == {'response_id': 'init_123'}

    # --- Tests para init_context ---

    def test_init_context_orchestrates_clearing_and_rebuilding(self):
        """Prueba que init_context llama a los métodos correctos en la secuencia correcta."""
        with patch.object(self.service, 'prepare_context') as mock_prepare, \
                patch.object(self.service, 'set_context_for_llm',
                             return_value={'response_id': 'new_id_123'}) as mock_set_context:
            result = self.service.init_context(
                company_short_name=MOCK_COMPANY_SHORT_NAME,
                user_identifier=MOCK_LOCAL_USER_ID,
                model="gpt-test-model"
            )

        self.mock_session_context.clear_all_context.assert_called_once()
        mock_prepare.assert_called_once()
        mock_set_context.assert_called_once()
        assert result == {'response_id': 'new_id_123'}

    # --- Tests para llm_query ---

    def test_llm_query_happy_path(self):
        """Prueba una llamada a llm_query exitosa delegando al builder."""

        # 1. Mock de Context Builder (User Turn)
        user_prompt = "User prompt with context"
        effective_q = "Hi"
        images = []
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            user_prompt, effective_q, images
        )

        # 2. Mock de History Manager
        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False  # No rebuild needed
        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect

        # 3. Mock de LLM Client
        mock_response = {'valid_response': True, 'answer': 'Hello'}
        self.mock_llm_client.invoke.return_value = mock_response

        # Act
        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            client_data={"source": "iatoolkit_mcp"},
        )

        # Assert
        # Verificar llamada al builder
        self.mock_context_builder.build_user_turn_prompt.assert_called_once()

        # Verificar llamada al LLM con los datos del builder
        self.mock_llm_client.invoke.assert_called_once()
        kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert kwargs['context'] == user_prompt
        assert kwargs['question'] == effective_q
        assert kwargs['context_history'] == [{'role': 'user', 'content': 'ctx'}]
        assert 'previous_response_id' not in kwargs
        assert kwargs["execution_metadata"]["request_source"] == "iatoolkit_mcp"
        assert kwargs["execution_metadata"]["tool_router"]["selected_system_prompt_keys"] == [
            "query_main", "format_styles"
        ]
        self.mock_session_context.get_selected_system_prompt_keys.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
        )
        self.mock_context_builder.get_selected_system_prompt_keys.assert_not_called()

        # Verificar actualización de historia
        self.mock_history_manager.update_history.assert_called_once()
        # Without an event sink, invoke is called as it always was (BL-023).
        assert 'event_sink' not in kwargs

    def test_llm_query_hands_the_event_sink_to_invoke(self):
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "Hi", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': []}
            return False
        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}
        sink = MagicMock()

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            event_sink=sink,
        )

        assert self.mock_llm_client.invoke.call_args.kwargs['event_sink'] is sink

    def _populate_history(self):
        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': []}
            return False
        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "Hi", [])

    def test_a_cancelled_turn_stays_out_of_the_history(self):
        from iatoolkit.services.chat_stream import TurnCancelled
        self._populate_history()
        self.mock_llm_client.invoke.side_effect = TurnCancelled()

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi", model='gpt-test', event_sink=MagicMock(),
        )

        assert result == {'error': True, 'cancelled': True, 'error_message': 'cancelled'}
        self.mock_history_manager.update_history.assert_not_called()

    def test_a_turn_stopped_as_it_finished_stays_out_of_the_history(self):
        self._populate_history()
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}
        sink = MagicMock()
        sink.is_cancelled.return_value = True

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi", model='gpt-test', event_sink=sink,
        )

        assert result['answer'] == 'Hello'
        self.mock_history_manager.update_history.assert_not_called()

    def test_llm_query_rejects_a_model_the_company_has_not_enabled(self):
        self.mock_configuration_service.get_llm_configuration.side_effect = None
        self.mock_configuration_service.get_llm_configuration.return_value = (
            "gpt-5-mini", [{"id": "gpt-5-mini"}],
        )

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model="gpt-4o",
        )

        assert result["error"] is True
        assert "gpt-4o" in result["error_message"]
        self.mock_llm_client.invoke.assert_not_called()

    # --- Decision agents (BL-008) ---

    def _decision_agent_setup(self, llm_model="typesafe/jev-1.14"):
        self.decision_spec = {"questions": {"area": {"type": "noul", "instructions": "¿Es cobranza?"}}}
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "clasificar_correo",
            "decision_spec": self.decision_spec,
            "llm_model": llm_model,
        }
        self.mock_configuration_service.get_llm_configuration.side_effect = None
        self.mock_configuration_service.get_llm_configuration.return_value = (
            "gpt-5-mini", [{"id": "gpt-5-mini"}, {"id": "typesafe/jev-1.14"}],
        )
        self.mock_context_builder.render_decision_case.return_value = "Asunto: factura vencida"
        self.mock_context_builder.prepare_decision_attachments.return_value = PreparedAttachments()
        self.mock_llm_client.invoke_decision.return_value = {"valid_response": True, "structured_output": {}}

    def test_a_decision_agent_runs_its_decision_model_instead_of_the_llm(self):
        self._decision_agent_setup()

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="clasificar_correo",
            client_data={"asunto": "factura vencida", "source": "api"},
        )

        assert result == {"valid_response": True, "structured_output": {}}
        self.mock_llm_client.invoke.assert_not_called()
        self.mock_context_builder.build_user_turn_prompt.assert_not_called()
        self.mock_history_manager.update_history.assert_not_called()
        self.mock_context_builder.render_decision_case.assert_called_once_with(
            company=self.mock_company,
            user_identifier=MOCK_LOCAL_USER_ID,
            client_data={"asunto": "factura vencida", "source": "api"},
            prompt_name="clasificar_correo",
        )
        kwargs = self.mock_llm_client.invoke_decision.call_args.kwargs
        assert kwargs["model"] == "typesafe/jev-1.14"
        assert kwargs["state"] == "Asunto: factura vencida"
        assert kwargs["decision_spec"] == self.decision_spec
        assert kwargs["execution_metadata"] == {"request_source": "api"}
        assert kwargs["execution_trace"]["prompt_name"] == "clasificar_correo"

    def test_a_decision_agent_without_a_model_says_so(self):
        self._decision_agent_setup(llm_model=None)

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="clasificar_correo",
        )

        assert result["error"] is True
        assert "no decision model" in result["error_message"]
        self.mock_llm_client.invoke_decision.assert_not_called()

    def test_a_decision_agent_sends_its_attachments_by_the_agent_mode(self):
        self._decision_agent_setup()
        self.mock_context_builder.get_prompt_output_contract.return_value["attachment_mode"] = "native_plus_extracted"
        self.mock_configuration_service.get_configuration.return_value = {"decisions": {"max_images": 3}}
        image = DecisionImage(name="img_1", data=b"jpeg", source="factura.pdf", page=1)
        self.mock_context_builder.prepare_decision_attachments.return_value = PreparedAttachments(
            images=[image],
            text="Documento adjunto 'factura.pdf':\nTotal $ 1.250.000",
            manifest=[{"name": "factura.pdf", "sent_as": "text+pages"}],
        )
        files = [{"filename": "factura.pdf", "content": "eA=="}]

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="clasificar_correo",
            files=files,
        )

        prepare_kwargs = self.mock_context_builder.prepare_decision_attachments.call_args
        assert prepare_kwargs.args[1] == files
        assert prepare_kwargs.kwargs == {"mode": "native_plus_extracted", "max_images": 3}
        kwargs = self.mock_llm_client.invoke_decision.call_args.kwargs
        assert kwargs["state"] == "Asunto: factura vencida\n\nDocumento adjunto 'factura.pdf':\nTotal $ 1.250.000"
        assert kwargs["images"] == [image]
        assert kwargs["attachments"] == [{"name": "factura.pdf", "sent_as": "text+pages"}]

    def test_a_chat_cannot_run_on_a_decision_model(self):
        self.mock_configuration_service.get_llm_configuration.side_effect = None
        self.mock_configuration_service.get_llm_configuration.return_value = (
            "gpt-5-mini", [{"id": "gpt-5-mini"}, {"id": "typesafe/jev-1.14"}],
        )
        self.mock_configuration_service.get_llm_model_config.side_effect = (
            lambda company, model: {"capabilities": {"kind": "decision"}} if model == "typesafe/jev-1.14" else None
        )

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hola",
            model="typesafe/jev-1.14",
        )

        assert result["error"] is True
        assert "decision model" in result["error_message"]
        self.mock_llm_client.invoke.assert_not_called()

    def test_llm_query_passes_delivery_channel_for_whatsapp_runtime(self):
        user_prompt = "User prompt with context"
        effective_q = "Hi"
        images = []
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            user_prompt, effective_q, images
        )

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            client_data={
                "source": "whatsapp",
                "channel": "whatsapp",
            },
        )

        kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert kwargs["execution_metadata"]["request_source"] == "whatsapp"
        assert kwargs["execution_metadata"]["delivery_channel"] == "whatsapp"

    def test_llm_query_forwards_telemetry_request_to_llm_client(self):
        user_prompt = "User prompt with context"
        effective_q = "Hi"
        images = []
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            user_prompt, effective_q, images
        )

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "llm_request_options": {"telemetry_enabled": True},
        }
        self.mock_telemetry_service.resolve_execution_request.return_value = {
            "requested": True,
            "enabled": True,
            "provider": "braintrust",
            "project": "acme-prod",
        }
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            prompt_name="sales_prompt",
        )

        self.mock_telemetry_service.resolve_execution_request.assert_called_once()
        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["telemetry_request"] == {
            "requested": True,
            "enabled": True,
            "provider": "braintrust",
            "project": "acme-prod",
        }

    def test_llm_query_forwards_execution_trace_for_prompt_executions(self):
        self.mock_context_builder.build_user_turn_prompt.return_value = ("User prompt", "Hi", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_context_builder.get_prompt_output_contract.return_value = {"prompt_name": "sales_prompt"}
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}
        input_files = [{"filename": "a.pdf", "type": "application/pdf", "storage_key": "companies/x/invocation_inputs/1/a.pdf"}]

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            model='gpt-test',
            prompt_name="sales_prompt",
            client_data={"customer_id": "c-1", "_communication": {"channel": "whatsapp"}},
            input_files=input_files,
        )

        trace = self.mock_llm_client.invoke.call_args.kwargs["execution_trace"]
        assert trace == {
            "prompt_name": "sales_prompt",
            "prompt_inputs": {"customer_id": "c-1"},
            "input_files": input_files,
        }

    def test_llm_query_gives_the_agent_the_instruction_of_the_person(self):
        logged = json.dumps({"prompt": "sales_prompt", "data": {}})
        self.mock_context_builder.build_user_turn_prompt.return_value = ("Agent prompt", logged, [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_context_builder.get_prompt_output_contract.return_value = {"prompt_name": "sales_prompt"}
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            model='gpt-test',
            prompt_name="sales_prompt",
            instruction="Solo Santiago",
        )

        sent = self.mock_llm_client.invoke.call_args.kwargs
        assert sent["context"].startswith("Agent prompt")
        assert "### Indicación del usuario para esta ejecución:\nSolo Santiago" in sent["context"]
        assert json.loads(sent["question"]) == {"prompt": "sales_prompt", "data": {}, "instruction": "Solo Santiago"}

    def test_llm_query_chat_execution_trace_has_no_prompt_fields(self):
        self.mock_context_builder.build_user_turn_prompt.return_value = ("User prompt", "Hi", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            client_data={"source": "chat"},
        )

        assert self.mock_llm_client.invoke.call_args.kwargs["execution_trace"] == {}

    def test_llm_query_passes_chat_request_source_to_telemetry_service(self):
        user_prompt = "User prompt with context"
        effective_q = "Hi"
        images = []
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            user_prompt, effective_q, images
        )

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': [{'role': 'user', 'content': 'ctx'}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_context_builder.get_prompt_output_contract.return_value = {}
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'Hello'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="Hi",
            model='gpt-test',
            client_data={"source": "chat_ui"},
        )

        self.mock_telemetry_service.resolve_execution_request.assert_called_once()
        telemetry_kwargs = self.mock_telemetry_service.resolve_execution_request.call_args.kwargs
        assert telemetry_kwargs["execution_metadata"]["request_source"] == "chat_ui"

    def test_llm_query_sends_native_attachments_when_policy_requires_it(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "schema": None,
            "attachment_mode": "native_only",
            "attachment_fallback": "extract",
        }
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [],
            "native_attachments": [
                {
                    "name": "sales.csv",
                    "mime_type": "text/csv",
                    "base64": "U0FNUExF",
                }
            ],
            "errors": [],
            "policy": {"attachment_mode": "native_only", "attachment_fallback": "extract"},
            "capabilities": {"supports_native_files": True},
            "stats": {
                "total_files": 1,
                "native_sent_count": 1,
                "extract_candidates": 0,
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["valid_response"] is True
        self.mock_context_builder.build_user_turn_prompt.assert_called_once()
        build_kwargs = self.mock_context_builder.build_user_turn_prompt.call_args.kwargs
        assert build_kwargs["files"] == []
        assert self.mock_attachment_policy_service.build_attachment_plan.call_args.kwargs["model"] == "gpt-test"

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert len(invoke_kwargs["attachments"]) == 1
        assert invoke_kwargs["attachments"][0]["name"] == "sales.csv"
        assert invoke_kwargs["execution_metadata"]["attachments"]["stats"]["native_sent_count"] == 1

    def _native_pdf_plan(self):
        return {
            "files_for_context": [],
            "native_attachments": [
                {"name": "contrato.pdf", "mime_type": "application/pdf", "base64": "UERG"}
            ],
            "errors": [],
            "policy": {"attachment_mode": "native_only", "attachment_fallback": "extract"},
            "capabilities": {"supports_native_files": True},
            "stats": {"total_files": 1, "native_sent_count": 1, "extract_candidates": 0,
                      "fallback_to_extract": 0, "errors": 0},
        }

    def _ask_with_native_pdf(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_attachment_policy_service.build_attachment_plan.return_value = self._native_pdf_plan()
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}
        return self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="¿qué dice la cláusula 5?",
            files=[{"filename": "contrato.pdf", "base64": "UERG"}],
            model="gpt-test",
        )

    def test_llm_query_keeps_native_attachment_text_in_the_history(self):
        """A native PDF reaches the model on its turn only: its text must stay for the next one."""
        self.mock_context_builder.build_native_attachments_history_context.return_value = (
            "\n<document name='contrato.pdf'>\nCláusula 5\n</document>\n"
        )

        result = self._ask_with_native_pdf()

        assert result["valid_response"] is True
        # The model still gets the prompt alone, with the file beside it.
        assert self.mock_llm_client.invoke.call_args.kwargs["context"] == "prompt"
        self.mock_context_builder.build_native_attachments_history_context.assert_called_once_with(
            self._native_pdf_plan()["native_attachments"]
        )
        stored_prompt = self.mock_history_manager.update_history.call_args.args[1]
        assert stored_prompt.startswith("prompt\n")
        assert "Cláusula 5" in stored_prompt

    def test_llm_query_saves_the_turn_when_native_attachment_text_fails(self):
        self.mock_context_builder.build_native_attachments_history_context.side_effect = Exception("boom")

        result = self._ask_with_native_pdf()

        assert result["valid_response"] is True
        assert self.mock_history_manager.update_history.call_args.args[1] == "prompt"

    def test_llm_query_without_native_attachments_stores_the_prompt_as_is(self):
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="hola",
            model="gpt-test",
        )

        self.mock_context_builder.build_native_attachments_history_context.assert_not_called()
        assert self.mock_history_manager.update_history.call_args.args[1] == "prompt"

    def test_llm_query_returns_error_when_attachment_policy_fails(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "schema": None,
            "attachment_mode": "native_only",
            "attachment_fallback": "fail",
        }
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [],
            "native_attachments": [],
            "errors": ["Attachment 'sales.csv' cannot be sent as native file for provider 'openai'."],
            "policy": {"attachment_mode": "native_only", "attachment_fallback": "fail"},
            "capabilities": {"supports_native_files": False},
            "stats": {
                "total_files": 1,
                "native_sent_count": 0,
                "extract_candidates": 0,
                "fallback_to_extract": 0,
                "errors": 1,
            },
        }

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["error"] is True
        assert "No se pudieron procesar los archivos adjuntos" in result["error_message"]
        self.mock_context_builder.build_user_turn_prompt.assert_not_called()
        self.mock_llm_client.invoke.assert_not_called()

    def test_llm_query_without_prompt_name_uses_company_default_attachment_policy(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_attachment_policy_service.get_company_default_policy.side_effect = None
        self.mock_attachment_policy_service.get_company_default_policy.return_value = {
            "attachment_mode": "native_only",
            "attachment_fallback": "fail",
        }
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [],
            "native_attachments": [{"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}],
            "errors": [],
            "policy": {"attachment_mode": "native_only", "attachment_fallback": "fail"},
            "capabilities": {"supports_native_files": True},
            "stats": {
                "total_files": 1,
                "native_sent_count": 1,
                "extract_candidates": 0,
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["valid_response"] is True
        policy_kwargs = self.mock_attachment_policy_service.build_attachment_plan.call_args.kwargs["policy"]
        assert policy_kwargs["attachment_mode"] == "native_only"
        assert policy_kwargs["attachment_fallback"] == "fail"

    def test_llm_query_without_prompt_name_uses_native_fail_fallback_when_company_defaults_missing(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_configuration_service.get_configuration.return_value = {"model": "gpt-test"}
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [],
            "native_attachments": [{"name": "sales.csv", "mime_type": "text/csv", "base64": "U0FNUExF"}],
            "errors": [],
            "policy": {"attachment_mode": "native_only", "attachment_fallback": "fail"},
            "capabilities": {"supports_native_files": True},
            "stats": {
                "total_files": 1,
                "native_sent_count": 1,
                "extract_candidates": 0,
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["valid_response"] is True
        policy_kwargs = self.mock_attachment_policy_service.build_attachment_plan.call_args.kwargs["policy"]
        assert policy_kwargs["attachment_mode"] == "native_only"
        assert policy_kwargs["attachment_fallback"] == "fail"
        execution_attachments = self.mock_llm_client.invoke.call_args.kwargs["execution_metadata"]["attachments"]
        assert execution_attachments["company_defaults"]["attachment_mode"] == "native_only"
        assert execution_attachments["company_defaults"]["attachment_fallback"] == "fail"

    def test_llm_query_prompt_policy_overrides_company_defaults(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_attachment_policy_service.get_company_default_policy.side_effect = None
        self.mock_attachment_policy_service.get_company_default_policy.return_value = {
            "attachment_mode": "native_only",
            "attachment_fallback": "fail",
        }
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "schema": None,
            "attachment_mode": "extracted_only",
            "attachment_fallback": "extract",
        }
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [{"filename": "sales.csv", "base64": "U0FNUExF"}],
            "native_attachments": [],
            "errors": [],
            "policy": {"attachment_mode": "extracted_only", "attachment_fallback": "extract"},
            "capabilities": {"supports_native_files": True},
            "stats": {
                "total_files": 1,
                "native_sent_count": 0,
                "extract_candidates": 1,
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["valid_response"] is True
        policy_kwargs = self.mock_attachment_policy_service.build_attachment_plan.call_args.kwargs["policy"]
        assert policy_kwargs["attachment_mode"] == "extracted_only"
        assert policy_kwargs["attachment_fallback"] == "extract"

    def test_llm_query_with_prompt_name_keeps_legacy_company_fallback_when_defaults_missing(self):
        self.mock_attachment_policy_service.build_attachment_plan.side_effect = None
        self.mock_configuration_service.get_configuration.return_value = {"model": "gpt-test"}
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "schema": None,
            "attachment_mode": None,
            "attachment_fallback": None,
        }
        self.mock_attachment_policy_service.build_attachment_plan.return_value = {
            "files_for_context": [{"filename": "sales.csv", "base64": "U0FNUExF"}],
            "native_attachments": [],
            "errors": [],
            "policy": {"attachment_mode": "extracted_only", "attachment_fallback": "extract"},
            "capabilities": {"supports_native_files": True},
            "stats": {
                "total_files": 1,
                "native_sent_count": 0,
                "extract_candidates": 1,
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_history_manager.populate_request_params.side_effect = (
            lambda handle, prompt, ignore: setattr(handle, "request_params", {"context_history": None}) or False
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="ventas 2025",
            files=[{"filename": "sales.csv", "base64": "U0FNUExF"}],
            model="gpt-test",
        )

        assert result["valid_response"] is True
        policy_kwargs = self.mock_attachment_policy_service.build_attachment_plan.call_args.kwargs["policy"]
        assert policy_kwargs["attachment_mode"] == "extracted_only"
        assert policy_kwargs["attachment_fallback"] == "extract"
        execution_attachments = self.mock_llm_client.invoke.call_args.kwargs["execution_metadata"]["attachments"]
        assert execution_attachments["company_defaults"]["attachment_mode"] == "extracted_only"
        assert execution_attachments["company_defaults"]["attachment_fallback"] == "extract"

    def test_llm_query_rebuilds_context_if_needed(self, caplog):
        """Prueba que llm_query reconstruye el contexto si el history manager lo indica."""
        caplog.set_level(logging.INFO)

        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_llm_client.invoke.return_value = {'valid_response': True}

        # Simular: Primer llamada devuelve True (rebuild needed), segunda False (ok)
        self.mock_history_manager.populate_request_params.side_effect = [True, False]

        with patch.object(self.service, 'prepare_context') as mock_prepare, \
                patch.object(self.service, 'set_context_for_llm') as mock_set_context:

            self.service.llm_query(MOCK_COMPANY_SHORT_NAME, MOCK_LOCAL_USER_ID, question="Hi")

            mock_prepare.assert_called_once()
            mock_set_context.assert_called_once()
            assert self.mock_history_manager.populate_request_params.call_count == 2

        # An expired context is the expected path: INFO, not a WARNING that
        # Elastic APM would record as an error.
        rebuild_levels = [r.levelno for r in caplog.records if "Rebuilding context" in r.getMessage()]
        assert rebuild_levels == [logging.INFO]

    def test_a_context_built_before_an_access_change_is_rebuilt(self, monkeypatch):
        from iatoolkit.common import access
        monkeypatch.setattr(access.Access, "registered", classmethod(lambda cls: True))
        monkeypatch.setattr(access, "stamp", lambda company: "new")
        self.mock_session_context.get_access_stamp.return_value = "old"
        assert self.service._access_changed_since_context("acme", "ana@acme.cl") is True

        self.mock_session_context.get_access_stamp.return_value = "new"
        assert self.service._access_changed_since_context("acme", "ana@acme.cl") is False
        self.mock_session_context.get_access_stamp.return_value = None  # a session from before: left alone
        assert self.service._access_changed_since_context("acme", "ana@acme.cl") is False

    def test_llm_query_refuses_an_agent_the_person_may_not_use(self, monkeypatch):
        from iatoolkit.common import access
        monkeypatch.setattr(access, "can", lambda *args, **kwargs: False)

        result = self.service.llm_query("acme", "ana@acme.cl", prompt_name="cobranza")

        assert result["error"] is True
        assert result["status_code"] == 403
        assert "errors.access.agent_denied" in result["error_message"]

    def test_llm_query_fails_if_company_not_found(self):
        self.mock_profile_repo.get_company_by_short_name.return_value = None
        result = self.service.llm_query("invalid_company", "user")
        assert result['error'] is True
        assert "translated:errors.company_not_found" in result['error_message']

    def test_llm_query_applies_tool_selector_hook_when_registered(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "tool_one", "description": "one", "parameters": {}, "strict": True},
            {"type": "function", "name": "tool_two", "description": "two", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "authors metrics", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        hook_kwargs = {}

        def selector_hook(**kwargs):
            hook_kwargs.update(kwargs)
            return [kwargs["tools"][1]]

        QueryService.register_tool_selector_hook(selector_hook)

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="authors metrics",
            model='gpt-test'
        )

        assert result["valid_response"] is True
        self.mock_llm_client.invoke.assert_called_once()
        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert [tool["name"] for tool in invoke_kwargs["tools"]] == ["tool_two"]
        assert hook_kwargs["company_short_name"] == MOCK_COMPANY_SHORT_NAME
        assert "execution_metadata" in invoke_kwargs
        assert "tool_router" in invoke_kwargs["execution_metadata"]
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selection_mode"] == "router_selected"
        assert hook_kwargs["question"] == "authors metrics"

    def test_llm_query_falls_back_to_all_tools_when_selector_hook_fails(self):
        full_tools = [
            {"type": "function", "name": "tool_one", "description": "one", "parameters": {}, "strict": True},
            {"type": "function", "name": "tool_two", "description": "two", "parameters": {}, "strict": True},
        ]
        self.mock_tool_service.get_tools_for_llm.return_value = full_tools
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "authors metrics", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        def selector_hook(**kwargs):
            _ = kwargs
            raise RuntimeError("selector failure")

        QueryService.register_tool_selector_hook(selector_hook)

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="authors metrics",
            model='gpt-test'
        )

        assert result["valid_response"] is True
        self.mock_llm_client.invoke.assert_called_once()
        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert [tool["name"] for tool in invoke_kwargs["tools"]] == ["tool_one", "tool_two"]
        assert invoke_kwargs["execution_metadata"]["tool_router"]["fallback_reason"] == "hook_error"

    def test_llm_query_uses_prompt_explicit_tool_policy_and_skips_router(self):
        full_tools = [
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
            {"type": "function", "name": "tool_two", "description": "two", "parameters": {}, "strict": True},
        ]
        self.mock_tool_service.get_tools_for_llm.return_value = full_tools
        self.mock_tool_service.get_always_include_tool_names.return_value = ["iat_sql_query"]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "authors metrics", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": ["crm_lookup", "missing_tool"],
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        selector_hook = MagicMock(return_value=[full_tools[2]])
        QueryService.register_tool_selector_hook(selector_hook)

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="authors metrics",
            model='gpt-test'
        )

        assert result["valid_response"] is True
        selector_hook.assert_not_called()
        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert [tool["name"] for tool in invoke_kwargs["tools"]] == ["iat_sql_query", "crm_lookup"]
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selection_mode"] == "prompt_explicit"
        assert invoke_kwargs["execution_metadata"]["tool_router"]["router_skipped"] is True
        assert invoke_kwargs["execution_metadata"]["tool_router"]["missing_tool_names"] == ["missing_tool"]
        assert "Enabled Tools For This Request" in invoke_kwargs["context"]
        assert "Only the tools listed below are enabled for this request." in invoke_kwargs["context"]

    def test_llm_query_uses_prompt_explicit_empty_tool_policy_without_forced_tools(self):
        full_tools = [
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
        ]
        self.mock_tool_service.get_tools_for_llm.return_value = full_tools
        self.mock_tool_service.get_always_include_tool_names.return_value = ["iat_sql_query"]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "authors metrics", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": [],
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        selector_hook = MagicMock(return_value=[full_tools[1]])
        QueryService.register_tool_selector_hook(selector_hook)

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            question="authors metrics",
            model='gpt-test'
        )

        assert result["valid_response"] is True
        selector_hook.assert_not_called()
        self.mock_tool_service.get_always_include_tool_names.assert_not_called()
        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["tools"] == []
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selection_mode"] == "prompt_explicit"
        assert invoke_kwargs["execution_metadata"]["tool_router"]["router_skipped"] is True
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selected_count"] == 0
        assert invoke_kwargs["execution_metadata"]["tool_router"]["hard_disable_tools"] is True
        assert "Enabled Tools For This Request" in invoke_kwargs["context"]
        assert "No tools are enabled for this request." in invoke_kwargs["context"]

    def test_llm_query_resolves_selected_system_prompt_keys_from_builder_when_session_cache_is_empty(self):
        self.mock_session_context.get_selected_system_prompt_keys.return_value = []
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "tool_one", "description": "one", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "question", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="question",
            model='gpt-test'
        )

        self.mock_context_builder.get_selected_system_prompt_keys.assert_called_once_with(
            self.mock_company,
            query_text="question",
        )
        self.mock_session_context.save_selected_system_prompt_keys.assert_called_with(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
            ["query_main", "format_styles"],
        )

    def test_llm_query_ignores_invalid_selected_system_prompt_keys_from_session_cache(self):
        self.mock_session_context.get_selected_system_prompt_keys.return_value = MagicMock()
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "tool_one", "description": "one", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.get_selected_system_prompt_keys.return_value = ["query_main"]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "question", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="question",
            model='gpt-test'
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selected_system_prompt_keys"] == ["query_main"]

    def test_llm_query_passes_openai_json_schema_text_payload_when_prompt_contract_is_configured(self):
        self.model_registry.get_provider.return_value = "openai"
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "scored_prompt",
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

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="scored_prompt",
            model="gpt-5"
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert "format" in invoke_kwargs["text"]
        assert invoke_kwargs["text"]["format"]["type"] == "json_schema"
        assert invoke_kwargs["text"]["format"]["strict"] is True
        assert invoke_kwargs["response_contract"]["schema_mode"] == "strict"
        assert invoke_kwargs["response_contract"]["response_mode"] == "structured_only"

    def test_llm_query_uses_prompt_llm_model_when_request_model_is_missing(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_model": "gpt-4.1-mini",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["model"] == "gpt-4.1-mini"

    def test_llm_query_request_model_takes_precedence_over_prompt_llm_model(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_model": "gpt-4.1-mini",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gpt-5",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["model"] == "gpt-5"

    def test_llm_query_applies_prompt_request_options_for_openai_provider(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "reasoning_effort": "high",
                "store": True,
                "text_verbosity": "high",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gpt-5",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["text"] == {"verbosity": "high"}
        assert invoke_kwargs["reasoning"] == {"effort": "high"}
        # `store` is accepted for old prompts and ignored: nothing is stored at
        # the provider (BL-009).
        assert "store" not in invoke_kwargs
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["applied"] == {
            "reasoning_effort": "high",
            "text_verbosity": "high",
        }
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["ignored_keys"] == ["store"]

    def test_llm_query_applies_supported_prompt_request_options_for_openrouter_provider(self):
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "openrouter"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "reasoning_effort": "high",
                "store": True,
                "text_verbosity": "high",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="openai/gpt-5.2",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["text"] == {"verbosity": "high"}
        assert invoke_kwargs["reasoning"] == {"effort": "high"}
        assert "store" not in invoke_kwargs
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["applied"] == {
            "reasoning_effort": "high",
            "text_verbosity": "high",
        }

    def test_llm_query_applies_prompt_reasoning_effort_without_verbosity(self):
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "anthropic"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "reasoning_effort": "high",
                "text_verbosity": "high",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="claude-opus-4-6",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["reasoning"] == {"effort": "high"}
        assert invoke_kwargs["text"] == {}
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["applied"] == {
            "reasoning_effort": "high",
        }
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["ignored_keys"] == ["text_verbosity"]

    def test_llm_query_does_not_apply_prompt_reasoning_effort_for_openai_compatible_provider(self):
        """
        This asserted the opposite, and the assertion described a path that could
        never complete: the effort reached OpenAICompatibleChatAdapter, which put it
        into `chat.completions.create(reasoning=...)`, and the OpenAI SDK rejects
        that argument outright. Both ends were mock-verified and the middle crashed.
        A generic OpenAI-compatible endpoint now gets no reasoning field at all.
        """
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "openai_compatible"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "reasoning_effort": "xhigh",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="meta-llama/Llama-3.1-8B-Instruct",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs.get("reasoning") is None
        assert "reasoning_effort" not in invoke_kwargs["execution_metadata"]["llm_request_options"]["applied"]

    def test_llm_query_passes_prompt_tracking_metadata(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "prompt_version": "4",
                "prompt_variant": "fewshot",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gpt-5",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["request_metadata"] == {
            "prompt_name": "sales_prompt",
            "prompt_version": "4",
            "prompt_variant": "fewshot",
        }
        assert invoke_kwargs["execution_metadata"]["request_metadata"] == {
            "prompt_name": "sales_prompt",
            "prompt_version": "4",
            "prompt_variant": "fewshot",
        }

    def test_llm_query_uses_default_prompt_tracking_metadata(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {},
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gpt-5",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["request_metadata"] == {
            "prompt_name": "sales_prompt",
            "prompt_version": "1",
            "prompt_variant": "default",
        }

    def test_llm_query_ignores_prompt_request_options_for_unsupported_provider(self):
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "openai_compatible"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "reasoning_effort": "high",
                "store": False,
                "text_verbosity": "high",
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="local-model",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["text"] == {}
        assert invoke_kwargs["reasoning"] is None
        assert "store" not in invoke_kwargs
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["ignored"] is True
        assert invoke_kwargs["execution_metadata"]["llm_request_options"]["reason"] == "provider_unsupported"

    def test_llm_query_ignores_a_store_option_and_reports_it(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "llm_request_options": {
                "store": False,
            },
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gpt-5",
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert "store" not in invoke_kwargs
        options = invoke_kwargs["execution_metadata"]["llm_request_options"]
        assert options["ignored_keys"] == ["store"]
        assert options["applied"] == {}

    def test_llm_query_passes_gemini_response_schema_payload_when_prompt_contract_is_configured(self):
        self.model_registry.get_provider.return_value = "gemini"
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sales_prompt",
            "schema": {
                "type": "object",
                "required": ["sales_2025"],
                "properties": {
                    "sales_2025": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sales_prompt",
            model="gemini-2.5-flash"
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert "prompt content" in invoke_kwargs["context"]
        assert "OUTPUT CONTRACT (MANDATORY)" in invoke_kwargs["context"]
        assert "format" not in invoke_kwargs["text"]
        assert invoke_kwargs["text"]["response_mime_type"] == "application/json"
        assert invoke_kwargs["text"]["response_schema"]["required"] == ["sales_2025"]
        assert invoke_kwargs["response_contract"]["schema_mode"] == "strict"
        assert invoke_kwargs["response_contract"]["response_mode"] == "structured_only"

    def test_llm_query_passes_openai_compatible_json_mode_and_reinforces_required_nested_keys(self):
        self.model_registry.get_provider.return_value = "openai_compatible"
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "paper_prompt",
            "schema": {
                "type": "object",
                "required": ["doi", "evidence"],
                "properties": {
                    "doi": {
                        "type": ["string", "null"],
                    },
                    "evidence": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["doi"],
                        "properties": {
                            "doi": {
                                "type": ["string", "null"],
                            },
                        },
                    },
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="paper_prompt",
            model="meta-llama/Llama-3.1-8B-Instruct"
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["text"]["response_format"]["type"] == "json_object"
        assert "OUTPUT CONTRACT (MANDATORY)" in invoke_kwargs["context"]
        assert "Every required key must be present exactly once." in invoke_kwargs["context"]
        assert "evidence.doi" in invoke_kwargs["context"]
        assert invoke_kwargs["response_contract"]["provider"] == "openai_compatible"

    def test_llm_query_passes_openrouter_json_schema_payload_when_prompt_contract_is_configured(self):
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "openrouter"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "paper_prompt",
            "schema": {
                "type": "object",
                "required": ["doi"],
                "properties": {
                    "doi": {"type": ["string", "null"]},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="paper_prompt",
            model="openai/gpt-5.2"
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["text"]["response_format"]["type"] == "json_schema"
        assert invoke_kwargs["text"]["response_format"]["json_schema"]["name"] == "paper_prompt"
        assert invoke_kwargs["text"]["response_format"]["json_schema"]["strict"] is True
        assert invoke_kwargs["text"]["response_format"]["json_schema"]["schema"]["required"] == ["doi"]
        assert invoke_kwargs["response_contract"]["provider"] == "openrouter"

    def test_llm_query_forces_free_text_output_for_channel_role_even_if_schema_exists(self):
        self.mock_configuration_service.get_llm_model_config.return_value = {"provider": "openrouter"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt content", "question", [])
        self.mock_context_builder.build_agent_system_context.return_value = ("Agent Context", {}, [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "channel_prompt",
            "agent_role": "channels",
            "schema": {
                "type": "object",
                "required": ["doi"],
                "properties": {
                    "doi": {"type": ["string", "null"]},
                },
            },
            "schema_mode": "strict",
            "response_mode": "structured_only",
        }

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="channel_prompt",
            model="openai/gpt-5.2"
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert "response_format" not in invoke_kwargs["text"]
        assert invoke_kwargs["response_contract"] is None

    def test_llm_query_forces_memory_search_for_explicit_memory_intent(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_memory_search", "description": "memory", "parameters": {}, "strict": True},
            {"type": "function", "name": "tool_two", "description": "other", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "usa mi memoria sobre onboarding", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="usa mi memoria sobre onboarding",
            model='gpt-test'
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["tool_choice_override"] == "iat_memory_search"
        assert "call `iat_memory_search` before answering" in invoke_kwargs["context"]
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["reason"] == "fallback_memory_keywords"
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["confidence"] == 0.45
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["should_suggest_memory_search"] is True

    def test_llm_query_does_not_force_memory_search_without_explicit_memory_intent(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_memory_search", "description": "memory", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "qué opinas del onboarding", [])

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="qué opinas del onboarding",
            model='gpt-test'
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["tool_choice_override"] is None
        assert "tool_policy" not in invoke_kwargs["execution_metadata"]

    def test_llm_query_suggests_memory_search_from_router_memory_ranking_without_forcing_it(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_memory_search", "description": "memory", "parameters": {}, "strict": True},
            {"type": "function", "name": "tool_two", "description": "other", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            "prompt",
            "que tengo pensado para implementar esta semana en iatoolkit",
            [],
        )

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        def selector_hook(**kwargs):
            _ = kwargs
            return {
                "tools": kwargs["tools"],
                "metadata": {
                    "top_k": 8,
                    "selected_tool_names": ["iat_memory_search", "tool_two"],
                    "ranked_tools_preview": [
                        {"name": "iat_memory_search", "score": 0.81},
                        {"name": "tool_two", "score": 0.44},
                    ],
                },
            }

        QueryService.register_tool_selector_hook(selector_hook)
        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="que tengo pensado para implementar esta semana en iatoolkit",
            model='gpt-test'
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["tool_choice_override"] is None
        assert "call `iat_memory_search` before answering" in invoke_kwargs["context"]
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["reason"] == "router_ranked_memory_tool"
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["confidence"] == 0.81
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["should_suggest_memory_search"] is True
        assert invoke_kwargs["execution_metadata"]["tool_policy"]["metadata"] == {
            "memory_tool_rank": 1,
            "top_k": 8,
        }

    def test_llm_query_does_not_suggest_memory_when_document_search_competes(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_memory_search", "description": "memory", "parameters": {}, "strict": True},
            {"type": "function", "name": "iat_document_search", "description": "docs", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            "prompt",
            "que dice la documentacion interna sobre onboarding",
            [],
        )

        def populate_side_effect(handle, prompt, ignore):
            handle.request_params = {'context_history': None}
            return False

        def selector_hook(**kwargs):
            _ = kwargs
            return {
                "tools": kwargs["tools"],
                "metadata": {
                    "top_k": 8,
                    "selected_tool_names": ["iat_memory_search", "iat_document_search"],
                    "ranked_tools_preview": [
                        {"name": "iat_memory_search", "score": 0.88},
                        {"name": "iat_document_search", "score": 0.84},
                    ],
                },
            }

        QueryService.register_tool_selector_hook(selector_hook)
        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect
        self.mock_llm_client.invoke.return_value = {'valid_response': True, 'answer': 'ok'}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            question="que dice la documentacion interna sobre onboarding",
            model='gpt-test'
        )

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["tool_choice_override"] is None
        assert "call `iat_memory_search` before answering" not in invoke_kwargs["context"]
        assert "tool_policy" not in invoke_kwargs["execution_metadata"]

    def test_llm_query_agent_uses_stateless_runtime_context_and_skips_history(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
        ]
        self.mock_tool_service.get_always_include_tool_names.return_value = ["iat_sql_query"]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "investiga clientes", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "research_agent",
            "execution_mode": "agentic",
            "agent_role": "operations",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": ["crm_lookup"],
            },
            "resource_bindings": [],
        }
        self.mock_context_builder.build_agent_system_context.return_value = (
            "Agent Minimal Context",
            {"id": MOCK_LOCAL_USER_ID},
            ["query_main"],
        )
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="research_agent",
            question="investiga clientes",
            model="gpt-test",
        )

        assert result["valid_response"] is True
        self.mock_history_manager.populate_request_params.assert_not_called()
        self.mock_history_manager.update_history.assert_not_called()
        self.mock_session_context.get_selected_system_prompt_keys.assert_not_called()
        self.mock_tool_service.get_always_include_tool_names.assert_not_called()
        self.mock_context_builder.build_agent_system_context.assert_called_once()
        build_kwargs = self.mock_context_builder.build_agent_system_context.call_args.kwargs
        assert [tool["name"] for tool in build_kwargs["enabled_tools"]] == ["crm_lookup"]

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert "previous_response_id" not in invoke_kwargs
        assert invoke_kwargs["context_history"] is None
        assert invoke_kwargs["context"].startswith(
            "### Agent Runtime Context\nAgent Minimal Context\n\n### Agent Turn\n"
        )
        assert [tool["name"] for tool in invoke_kwargs["tools"]] == ["crm_lookup"]
        assert invoke_kwargs["execution_metadata"]["tool_router"]["selected_system_prompt_keys"] == ["query_main"]

    def test_an_agent_whose_context_cannot_be_built_is_not_run(self, caplog):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "research_agent", "execution_mode": "agentic", "agent_role": "operations",
            "schema": None, "schema_mode": "best_effort", "response_mode": "chat_compatible",
            "tool_policy": {"mode": "explicit", "tool_names": []}, "resource_bindings": [],
        }
        self.mock_context_builder.build_agent_system_context.side_effect = ValueError("plantilla rota")
        self.service.i18n_service.t.side_effect = lambda key, **kwargs: f"{key} {kwargs}"

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="research_agent", question="investiga clientes", model="gpt-test")

        assert result["error"] is True
        assert result["error_message"] == "errors.services.agent_context_failed {'prompt_name': 'research_agent'}"
        self.mock_llm_client.invoke.assert_not_called()
        assert "plantilla rota" in caplog.text and MOCK_COMPANY_SHORT_NAME in caplog.text

    def test_agent_context_travels_as_system_when_the_company_asks_for_it(self):
        self.mock_configuration_service.get_configuration.return_value = {
            "model": "gpt-test", "system_context_role": "system"}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "investiga clientes", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "research_agent", "execution_mode": "agentic", "agent_role": "operations",
            "schema": None, "schema_mode": "best_effort", "response_mode": "chat_compatible",
            "tool_policy": {"mode": "explicit", "tool_names": []}, "resource_bindings": [],
        }
        self.mock_context_builder.build_agent_system_context.return_value = ("Agent Minimal Context", {}, [])
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        self.service.llm_query(company_short_name=MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID,
                               prompt_name="research_agent", question="investiga clientes", model="gpt-test")

        sent = self.mock_llm_client.invoke.call_args.kwargs
        assert sent["context_history"] == [{"role": "system", "content": "Agent Minimal Context"}]
        assert "Agent Minimal Context" not in sent["context"]
        assert sent["execution_metadata"]["system_context_role"] == "system"

    @pytest.mark.parametrize("configured, role", [("system", "system"), ("user", "user"), (None, "user")])
    def test_chat_context_role_changes_only_in_the_request(self, configured, role):
        self.mock_configuration_service.get_configuration.return_value = {
            "model": "gpt-test", "system_context_role": configured}
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("hola", "hola", [])
        stored = [{"role": "user", "content": "ctx"}, {"role": "user", "content": "before"},
                  {"role": "assistant", "content": "answer"}]

        def populate(handle, prompt, ignore):
            handle.request_params = {"context_history": stored}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        self.service.llm_query(company_short_name=MOCK_COMPANY_SHORT_NAME, user_identifier=MOCK_LOCAL_USER_ID,
                               question="hola", model="gpt-test")

        sent = self.mock_llm_client.invoke.call_args.kwargs
        assert [message["role"] for message in sent["context_history"]] == [role, "user", "assistant"]
        assert ("system_context_role" in sent["execution_metadata"]) is (role == "system")
        assert stored[0] == {"role": "user", "content": "ctx"}

    def test_llm_query_agent_requires_sql_resource_binding(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "consulta ventas", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "sql_agent",
            "execution_mode": "agentic",
            "agent_role": "operations",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": ["iat_sql_query"],
            },
            "resource_bindings": [],
        }

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="sql_agent",
            question="consulta ventas",
            model="gpt-test",
        )

        assert result["error"] is True
        assert "iat_sql_query" in result["error_message"]
        self.mock_context_builder.build_agent_system_context.assert_not_called()
        self.mock_llm_client.invoke.assert_not_called()
        self.mock_history_manager.populate_request_params.assert_not_called()
        self.mock_history_manager.update_history.assert_not_called()

    def test_llm_query_agent_requires_rag_collection_binding(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_document_search", "description": "docs", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "busca contratos", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "docs_agent",
            "execution_mode": "agentic",
            "agent_role": "operations",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": ["iat_document_search"],
            },
            "resource_bindings": [],
        }

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="docs_agent",
            question="busca contratos",
            model="gpt-test",
        )

        assert result["error"] is True
        assert "iat_document_search" in result["error_message"]
        self.mock_context_builder.build_agent_system_context.assert_not_called()
        self.mock_llm_client.invoke.assert_not_called()
        self.mock_history_manager.populate_request_params.assert_not_called()
        self.mock_history_manager.update_history.assert_not_called()

    def test_init_agent_session_prepares_and_sets_context_for_agent_profile(self):
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "collections_agent",
            "execution_mode": "agentic",
            "agent_role": "channels",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "inherit",
                "tool_names": [],
            },
            "resource_bindings": [],
        }

        with patch.object(
            self.service,
            "prepare_agent_context",
            return_value={"rebuild_needed": True},
        ) as mock_prepare_agent_context, patch.object(
            self.service,
            "set_context_for_llm",
            return_value={"response_id": "agent_ctx_123"},
        ) as mock_set_context_for_llm:
            result = self.service.init_agent_session(
                company_short_name=MOCK_COMPANY_SHORT_NAME,
                user_identifier=MOCK_LOCAL_USER_ID,
                prompt_name="collections_agent",
                model="gpt-test",
                query_text="hola",
            )

        assert result == {"response_id": "agent_ctx_123"}
        mock_prepare_agent_context.assert_called_once_with(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="collections_agent",
            query_text="hola",
        )
        mock_set_context_for_llm.assert_called_once_with(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            model="gpt-test",
        )

    def test_has_live_context_reads_the_client_side_history(self):
        self.mock_session_context.get_context_history.return_value = [{"role": "user", "content": "hola"}]

        assert self.service.has_live_context(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
            model="gpt-test",
        ) is True

        self.mock_session_context.get_context_history.return_value = []

        assert self.service.has_live_context(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
            model="gpt-test",
        ) is False

    def test_llm_query_agent_session_reuses_history_and_skips_prompt_reinjection(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = (
            "customer turn prompt",
            "de que se trata la oferta",
            [],
        )
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "collections_agent",
            "execution_mode": "agentic",
            "agent_role": "channels",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "inherit",
                "tool_names": [],
            },
            "resource_bindings": [],
        }
        self.mock_llm_client.invoke.return_value = {
            "valid_response": True,
            "answer": "ok",
        }

        def populate_side_effect(handle, prompt, ignore_history):
            assert handle.type != "stateless"
            handle.request_params = {"context_history": [{"role": "user", "content": "existing ctx"}]}
            return False

        self.mock_history_manager.populate_request_params.side_effect = populate_side_effect

        result = self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="collections_agent",
            question="de que se trata la oferta",
            model="gpt-test",
            client_data={"conversation_runtime": "agent_session"},
        )

        assert result["valid_response"] is True
        self.mock_context_builder.build_user_turn_prompt.assert_called_once()
        build_kwargs = self.mock_context_builder.build_user_turn_prompt.call_args.kwargs
        assert build_kwargs["prompt_name"] is None
        self.mock_context_builder.build_agent_system_context.assert_not_called()
        self.mock_history_manager.populate_request_params.assert_called_once()

        invoke_kwargs = self.mock_llm_client.invoke.call_args.kwargs
        assert invoke_kwargs["context_history"] == [{"role": "user", "content": "existing ctx"}]
        assert invoke_kwargs["context"] == "customer turn prompt"

    def test_llm_query_agent_session_requires_channel_capable_role(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt", "q", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "collections_agent",
            "execution_mode": "agentic",
            "agent_role": "operations",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {"mode": "inherit", "tool_names": []},
            "resource_bindings": [],
        }
        self.mock_llm_client.invoke.return_value = {"valid_response": True, "answer": "ok"}

        self.service.llm_query(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="collections_agent",
            question="de que se trata la oferta",
            model="gpt-test",
            client_data={"conversation_runtime": "agent_session"},
        )

        build_kwargs = self.mock_context_builder.build_user_turn_prompt.call_args.kwargs
        assert build_kwargs["prompt_name"] == "collections_agent"

    def test_preview_prompt_context_agentic_uses_runtime_context(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
        ]
        self.mock_tool_service.get_always_include_tool_names.return_value = ["iat_sql_query"]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt body", "investiga clientes", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "research_agent",
            "execution_mode": "agentic",
            "agent_role": "operations",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "explicit",
                "tool_names": ["crm_lookup"],
            },
            "resource_bindings": [],
        }
        self.mock_context_builder.build_agent_system_context.return_value = (
            "Agent Minimal Context",
            {"id": MOCK_LOCAL_USER_ID},
            ["core_identity"],
        )

        result = self.service.preview_prompt_context(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="research_agent",
            client_data={"topic": "clientes"},
        )

        assert result["execution_mode"] == "agentic"
        assert result["agent_role"] == "operations"
        assert result["history_type"] == "stateless"
        assert result["runtime_context"] == "Agent Minimal Context"
        assert result["selected_system_prompt_keys"] == ["core_identity"]
        assert result["tool_names"] == ["crm_lookup"]
        assert result["token_count"] == 123
        assert result["final_input_preview"].startswith(
            "### Agent Runtime Context\nAgent Minimal Context\n\n### Agent Turn\nprompt body"
        )
        self.mock_history_manager.populate_request_params.assert_not_called()
        self.mock_context_builder.build_agent_system_context.assert_called_once()

    def test_preview_prompt_context_conversational_returns_logical_chat_preview(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt body", "quien soy yo", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "chat_agent",
            "execution_mode": "conversational",
            "agent_role": "workspace_chat",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "inherit",
                "tool_names": [],
            },
            "resource_bindings": [],
        }
        self.mock_context_builder.build_system_context.return_value = (
            "Chat System Context",
            {"id": MOCK_LOCAL_USER_ID},
            ["core_identity", "chat_state_rules"],
        )

        result = self.service.preview_prompt_context(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="chat_agent",
        )

        assert result["execution_mode"] == "conversational"
        assert result["runtime_context"] == "Chat System Context"
        assert result["history_type"] == HistoryManagerService.TYPE_CLIENT_SIDE
        assert result["selected_system_prompt_keys"] == ["core_identity", "chat_state_rules"]
        assert result["note"]
        assert result["final_input_preview"].startswith(
            "### Chat Runtime Context\nChat System Context\n\n### Chat Turn\nprompt body"
        )
        self.mock_context_builder.build_system_context.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
            query_text="quien soy yo",
        )

    def test_preview_prompt_context_workspace_agent_uses_agentic_runtime(self):
        self.mock_tool_service.get_tools_for_llm.return_value = []
        self.mock_context_builder.build_user_turn_prompt.return_value = ("prompt body", "quien soy yo", [])
        self.mock_context_builder.get_prompt_output_contract.return_value = {
            "prompt_name": "workspace_ops_agent",
            "execution_mode": "conversational",
            "agent_role": "workspace_agent",
            "schema": None,
            "schema_mode": "best_effort",
            "response_mode": "chat_compatible",
            "tool_policy": {
                "mode": "inherit",
                "tool_names": [],
            },
            "resource_bindings": [],
        }
        self.mock_context_builder.build_agent_system_context.return_value = (
            "Agent Runtime Context",
            {"id": MOCK_LOCAL_USER_ID},
            ["core_identity"],
        )

        result = self.service.preview_prompt_context(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
            prompt_name="workspace_ops_agent",
        )

        assert result["agent_role"] == "workspace_agent"
        assert result["execution_mode"] == "agentic"
        assert result["history_type"] == "stateless"
        self.mock_context_builder.build_agent_system_context.assert_called_once()

    def test_preview_chat_context_returns_built_context(self):
        self.mock_tool_service.get_tools_for_llm.return_value = [
            {"type": "function", "name": "crm_lookup", "description": "crm", "parameters": {}, "strict": True},
            {"type": "function", "name": "iat_sql_query", "description": "sql", "parameters": {}, "strict": True},
        ]
        self.mock_context_builder.build_system_context.return_value = (
            "Chat System Context",
            {"id": MOCK_LOCAL_USER_ID},
            ["core_identity", "sql_core"],
        )
        self.mock_context_builder.compute_context_version.return_value = "ctx_hash_123"
        self.mock_session_context.get_context_version.return_value = "ctx_hash_123"

        result = self.service.preview_chat_context(
            company_short_name=MOCK_COMPANY_SHORT_NAME,
            user_identifier=MOCK_LOCAL_USER_ID,
        )

        assert result["mode"] == "chat"
        assert result["execution_mode"] == "conversational"
        assert result["context"] == "Chat System Context"
        assert result["selected_system_prompt_keys"] == ["core_identity", "sql_core"]
        assert result["tool_names"] == ["crm_lookup", "iat_sql_query"]
        assert result["context_version"] == "ctx_hash_123"
        assert result["cached_context_version"] == "ctx_hash_123"
        assert result["token_count"] == 123
        self.mock_context_builder.build_system_context.assert_called_once_with(
            MOCK_COMPANY_SHORT_NAME,
            MOCK_LOCAL_USER_ID,
            query_text=None,
        )


class TestTheCompanyDefaultModel:
    """What answers when neither the caller nor the prompt names a model.

    It is read through `get_llm_configuration`, the same resolution the model
    picker uses, so a company backed by the model catalogue gets the default its
    entitlements carry rather than a `llm.model` line that may name a model it
    can no longer use.
    """

    def setup_method(self):
        self.configuration_service = MagicMock(spec=ConfigurationService)
        self.service = QueryService.__new__(QueryService)
        self.service.configuration_service = self.configuration_service

    def _default(self, raw_model):
        self.configuration_service.get_llm_configuration.return_value = (raw_model, [])
        return self.service._resolve_model("acme", None, None)

    def test_the_configured_default_answers(self):
        assert self._default("gpt-5-mini") == "gpt-5-mini"

    def test_an_explicit_model_wins_over_the_default(self):
        self.configuration_service.get_llm_configuration.return_value = ("gpt-5-mini", [])

        assert self.service._resolve_model("acme", "claude-5", None) == "claude-5"

    def test_the_prompt_model_wins_over_the_default(self):
        self.configuration_service.get_llm_configuration.return_value = ("gpt-5-mini", [])

        resolved = self.service._resolve_model("acme", None, {"llm_model": "claude-5"})

        assert resolved == "claude-5"

    def test_a_default_written_as_a_list_still_names_a_model(self):
        # Seen in the wild: `llm.model:` with a single item under it. Untouched,
        # the list reached the provider SDK and failed there as
        # "'list' object has no attribute 'lower'", far from the line at fault.
        assert self._default(["gpt-5.5"]) == "gpt-5.5"

    def test_an_empty_default_resolves_to_nothing(self):
        assert self._default([]) is None
        assert self._default(None) is None
        assert self._default("   ") is None


class TestModelsTheCompanyHasEnabled:
    """A model the company has not enabled is never sent to the provider.

    Without the check, an explicit model ran on the platform's key whatever the
    company's entitlements said. An empty list of models means no restriction.
    """

    ENABLED = [{"id": "gpt-5-mini"}, {"id": "claude-5"}]

    def setup_method(self):
        self.configuration_service = MagicMock(spec=ConfigurationService)
        self.configuration_service.get_llm_configuration.return_value = ("gpt-5-mini", self.ENABLED)
        self.service = QueryService.__new__(QueryService)
        self.service.configuration_service = self.configuration_service

    def test_an_explicit_enabled_model_is_used(self):
        assert self.service._resolve_model("acme", "claude-5", None) == "claude-5"

    def test_an_explicit_model_not_enabled_is_rejected(self):
        with pytest.raises(IAToolkitException) as exc_info:
            self.service._resolve_model("acme", "gpt-4o", None)

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_PARAMETER
        assert "gpt-4o" in exc_info.value.message
        assert "acme" in exc_info.value.message

    def test_without_a_list_of_models_any_explicit_model_is_used(self):
        self.configuration_service.get_llm_configuration.return_value = (None, [])

        assert self.service._resolve_model("acme", "gpt-4o", None) == "gpt-4o"

    def test_the_implicit_list_of_the_default_alone_restricts_too(self):
        self.configuration_service.get_llm_configuration.return_value = ("gpt-5-mini", ["gpt-5-mini"])

        with pytest.raises(IAToolkitException):
            self.service._resolve_model("acme", "gpt-4o", None)

    def test_an_agent_model_no_longer_enabled_falls_back_to_the_default(self, caplog):
        resolved = self.service._resolve_model("acme", None, {"llm_model": "gpt-4o"})

        assert resolved == "gpt-5-mini"
        assert "no longer enabled" in caplog.text

    def test_an_enabled_agent_model_is_used(self):
        assert self.service._resolve_model("acme", None, {"llm_model": "claude-5"}) == "claude-5"

    def test_ensure_model_enabled_rejects_and_accepts(self):
        with pytest.raises(IAToolkitException):
            self.service.ensure_model_enabled("acme", "gpt-4o")

        self.service.ensure_model_enabled("acme", "claude-5")
        self.service.ensure_model_enabled("acme", "")
        self.service.ensure_model_enabled("acme", None)


class TestStrictOutputSchemaPayload:
    """The schema sent to providers with strict structured outputs."""

    SCHEMA = {
        "type": "object",
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}, "reason": {"type": "string"}},
    }

    def _payload(self, provider, schema_mode):
        from iatoolkit.services.query_service import QueryService

        service = QueryService.__new__(QueryService)
        service._get_provider = lambda company, model: provider
        return service._build_output_text_schema_payload(
            "acme", "m", {"schema": dict(self.SCHEMA), "schema_mode": schema_mode, "prompt_name": "agent"},
        )

    def test_strict_sends_the_strict_shape_to_openai(self):
        sent = self._payload("openai", "strict")["format"]

        assert sent["strict"] is True
        assert sent["schema"]["additionalProperties"] is False
        assert sent["schema"]["required"] == ["ok", "reason"]
        assert sent["schema"]["properties"]["reason"]["type"] == ["string", "null"]

    def test_strict_sends_the_strict_shape_to_openrouter(self):
        sent = self._payload("openrouter", "strict")["response_format"]["json_schema"]

        assert sent["strict"] is True
        assert sent["schema"]["required"] == ["ok", "reason"]

    def test_best_effort_sends_the_schema_as_written(self):
        sent = self._payload("openai", "best_effort")["format"]

        assert sent["strict"] is False
        assert sent["schema"] == self.SCHEMA
