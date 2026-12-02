import pytest
from unittest.mock import MagicMock, patch
from iatoolkit.services.prompt_service import PromptService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.sql_service import SqlService
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.common.interfaces.asset_storage import AssetRepository, AssetType
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.repositories.models import (Prompt, PromptCategory,
                                           Company)
from iatoolkit.common.exceptions import IAToolkitException


class TestPromptService:
    @staticmethod
    def _build_prompt_mock(prompt_id: int, prompt_name: str, active: bool) -> MagicMock:
        prompt = MagicMock(spec=Prompt)
        prompt.id = prompt_id
        prompt.name = prompt_name
        prompt.description = f"{prompt_name} description"
        prompt.category = None
        prompt.agent_role = "workspace_chat"
        prompt.execution_mode = 'conversational'
        prompt.active = active
        prompt.custom_fields = []
        prompt.order = prompt_id
        prompt.output_schema_mode = 'best_effort'
        prompt.output_response_mode = 'chat_compatible'
        prompt.attachment_mode = 'extracted_only'
        prompt.attachment_parser_provider = 'basic'
        prompt.attachment_fallback = 'extract'
        prompt.llm_model = None
        prompt.queue_tier = 'default'
        prompt.llm_request_options = {}
        prompt.tool_policy = {}
        prompt.context_policy = {}
        prompt.runtime_policy = {}
        prompt.runtime_provider = 'query_service'
        prompt.runtime_config = {}
        return prompt

    @pytest.fixture(autouse=True)
    def setup(self):
        """Configura mocks y la instancia del servicio para cada test."""
        self.llm_query_repo = MagicMock(spec=LLMQueryRepo)
        self.llm_query_repo.session = MagicMock()

        self.profile_repo = MagicMock(spec=ProfileRepo)
        self.mock_i18n_service = MagicMock(spec=I18nService)
        self.mock_asset_repo = MagicMock(spec=AssetRepository)
        self.mock_sql_service = MagicMock(spec=SqlService)
        self.mock_configuration_service = MagicMock(spec=ConfigurationService)
        self.mock_configuration_service.get_configuration.return_value = {}
        self.mock_configuration_service.get_llm_configuration.return_value = (
            "gpt-4o-mini",
            [
                {"id": "gpt-4o-mini", "label": "GPT-4o mini"},
                {"id": "gpt-4.1-mini", "label": "GPT-4.1 mini"},
            ],
        )

        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        self.prompt_service = PromptService(
            llm_query_repo=self.llm_query_repo,
            profile_repo=self.profile_repo,
            i18n_service=self.mock_i18n_service,
            asset_repo=self.mock_asset_repo,
            sql_service=self.mock_sql_service,
            configuration_service=self.mock_configuration_service,
        )
        self.mock_company = MagicMock(spec=Company)
        self.mock_company.id = 1
        self.mock_company.name = 'Test Company'
        self.mock_company.short_name = 'test_co'

    def test_get_prompts_company_not_found(self):
        """Prueba que se devuelve un error cuando la empresa no existe."""
        self.profile_repo.get_company_by_short_name.return_value = None
        result = self.prompt_service.get_prompts(company_short_name='nonexistent_company')
        assert result == {'error': 'translated:errors.company_not_found'}

    def test_get_prompts_no_prompts_exist(self):
        """Prueba que se devuelve una lista vacía cuando la empresa no tiene prompts."""
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_prompts.return_value = []
        result = self.prompt_service.get_prompts(company_short_name='test_company')
        assert result == {'message': []}

    def test_get_prompts_lists_only_the_agents_the_person_may_use(self, monkeypatch):
        from iatoolkit.common import access
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_prompts.return_value = [self._build_prompt_mock(1, 'cobranza', True),
                                                        self._build_prompt_mock(2, 'ventas', True)]
        monkeypatch.setattr(access, "can", lambda company, user, level, rtype, key=None, path=None: key == 'ventas')

        result = self.prompt_service.get_prompts(company_short_name='test_company', user_identifier='ana@acme.cl')

        assert [p['prompt'] for c in result['message'] for p in c['prompts']] == ['ventas']

    def test_get_prompts_filters_inactive_rows_for_chat(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        active_prompt = self._build_prompt_mock(1, 'active_prompt', True)
        inactive_prompt = self._build_prompt_mock(2, 'inactive_prompt', False)
        self.llm_query_repo.get_prompts.return_value = [active_prompt, inactive_prompt]

        result = self.prompt_service.get_prompts(company_short_name='test_company')

        assert result == {
            'message': [{
                'category_name': self.prompt_service.DEFAULT_CATEGORY_LABEL,
                'category_order': 0,
                'prompts': [{
                    'prompt': 'active_prompt',
                    'description': 'active_prompt description',
                    'category': None,
                    'agent_role': 'workspace_chat',
                    'execution_mode': 'conversational',
                    'active': True,
                    'custom_fields': [],
                    'order': 1,
                    'output_schema_mode': 'best_effort',
                    'output_response_mode': 'chat_compatible',
                    'attachment_mode': 'extracted_only',
                    'attachment_parser_provider': 'basic',
                    'attachment_fallback': 'extract',
                    'llm_model': None,
                    'queue_tier': 'default',
                    'timeout_seconds': None,
                    'llm_request_options': {},
                    'tool_policy': {},
                    'context_policy': {
                        'company_context_blocks': {
                            'markdown_context': True,
                        },
                        'runtime_instructions': {
                            'enabled': True,
                        }
                    },
                    'runtime_provider': 'query_service',
                    'runtime_config': {},
                    'agent_type': 'conversational',
                }],
            }]
        }

    def test_get_prompts_include_all_keeps_inactive_rows_for_admin(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        active_prompt = self._build_prompt_mock(1, 'active_prompt', True)
        inactive_prompt = self._build_prompt_mock(2, 'inactive_prompt', False)
        self.llm_query_repo.get_prompts.return_value = [active_prompt, inactive_prompt]

        result = self.prompt_service.get_prompts(company_short_name='test_company', include_all=True)
        prompt_names = [prompt['prompt'] for prompt in result['message'][0]['prompts']]

        assert prompt_names == ['active_prompt', 'inactive_prompt']

    # --- Tests para get_system_prompt ---

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_success(self, mock_build_payload):
        """Prueba la obtención exitosa de los prompts de sistema concatenados."""
        self.mock_sql_service.get_db_names.return_value = ["main_db"]
        mock_build_payload.return_value = {
            "content": "Contenido 1\nContenido 2",
            "selected_keys": ["query_main", "sql_rules"],
            "sections": [
                {"section": "identity", "content": "Contenido 1", "selected_keys": ["query_main"]},
                {"section": "data_access_rules", "content": "Contenido 2", "selected_keys": ["sql_rules"]},
            ],
        }

        result = self.prompt_service.get_system_prompt(company_id=1, company_short_name="test_co")

        assert result == "Contenido 1\nContenido 2"
        mock_build_payload.assert_called_once_with(
            {"can_query_sql"},
            query_text=None,
            execution_mode="chat",
            response_mode="chat_compatible",
            agent_role=None,
        )

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_payload_resolves_company_short_name_from_id(self, mock_build_payload):
        self.mock_company.short_name = "resolved_short_name"
        self.profile_repo.get_company_by_id.return_value = self.mock_company
        self.mock_sql_service.get_db_names.return_value = []
        mock_build_payload.return_value = {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }

        payload = self.prompt_service.get_system_prompt_payload(company_id=1)

        assert payload == {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }
        self.profile_repo.get_company_by_id.assert_called_once_with(1)
        mock_build_payload.assert_called_once_with(
            set(),
            query_text=None,
            execution_mode="chat",
            response_mode="chat_compatible",
            agent_role=None,
        )

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_payload_forwards_query_text(self, mock_build_payload):
        self.mock_sql_service.get_db_names.return_value = []
        mock_build_payload.return_value = {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }

        payload = self.prompt_service.get_system_prompt_payload(
            company_id=1,
            company_short_name="test_co",
            query_text="dame una tabla html",
        )

        assert payload == {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }
        mock_build_payload.assert_called_once_with(
            set(),
            query_text="dame una tabla html",
            execution_mode="chat",
            response_mode="chat_compatible",
            agent_role=None,
        )

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_payload_uses_capabilities_override_when_provided(self, mock_build_payload):
        mock_build_payload.return_value = {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }

        payload = self.prompt_service.get_system_prompt_payload(
            company_id=1,
            company_short_name="test_co",
            query_text="usa sql",
            capabilities_override={"can_query_sql"},
        )

        assert payload == {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }
        self.mock_sql_service.get_db_names.assert_not_called()
        mock_build_payload.assert_called_once_with(
            {"can_query_sql"},
            query_text="usa sql",
            execution_mode="chat",
            response_mode="chat_compatible",
            agent_role=None,
        )

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_payload_forwards_agent_role(self, mock_build_payload):
        mock_build_payload.return_value = {
            "content": "Contenido base",
            "selected_keys": ["query_main"],
            "sections": [{"section": "identity", "content": "Contenido base", "selected_keys": ["query_main"]}],
        }

        payload = self.prompt_service.get_system_prompt_payload(
            company_id=1,
            company_short_name="test_co",
            execution_mode="agent",
            response_mode="chat_compatible",
            agent_role="channels",
        )

        assert payload["selected_keys"] == ["query_main"]
        mock_build_payload.assert_called_once_with(
            set(),
            query_text=None,
            execution_mode="agent",
            response_mode="chat_compatible",
            agent_role="channels",
        )

    def test_get_system_prompt_payload_raises_when_company_does_not_exist(self):
        self.profile_repo.get_company_by_id.return_value = None

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.get_system_prompt_payload(company_id=999)

        assert exc_info.value.error_type == IAToolkitException.ErrorType.DOCUMENT_NOT_FOUND

    @patch('iatoolkit.services.prompt_service.build_system_prompt_payload')
    def test_get_system_prompt_handles_catalog_exception(self, mock_build_payload):
        self.mock_sql_service.get_db_names.return_value = []
        mock_build_payload.side_effect = Exception("catalog error")

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.get_system_prompt(company_id=1, company_short_name="test_co")

        assert exc_info.value.error_type == IAToolkitException.ErrorType.PROMPT_ERROR
        assert "catalog error" in str(exc_info.value)

    def test_resolve_system_prompt_capabilities_adds_postgres_capability_for_uniform_sql(self):
        self.mock_sql_service.get_db_names.return_value = ["erp"]
        self.mock_sql_service.get_database_dialect.return_value = "postgresql"

        capabilities = self.prompt_service.resolve_system_prompt_capabilities(
            "test_co",
            {"can_query_sql", "can_use_memory"},
        )

        assert capabilities == {"can_query_sql", "can_query_sql_postgres", "can_use_memory"}

    def test_resolve_system_prompt_capabilities_adds_redshift_capability_for_uniform_sql(self):
        self.mock_sql_service.get_db_names.return_value = ["warehouse"]
        self.mock_sql_service.get_database_dialect.return_value = "redshift"

        capabilities = self.prompt_service.resolve_system_prompt_capabilities(
            "test_co",
            {"can_query_sql"},
        )

        assert capabilities == {"can_query_sql", "can_query_sql_redshift"}

    def test_resolve_system_prompt_capabilities_keeps_neutral_sql_when_dialects_are_mixed(self):
        self.mock_sql_service.get_db_names.return_value = ["erp", "crm"]
        self.mock_sql_service.get_database_dialect.side_effect = ["postgresql", "mysql"]

        capabilities = self.prompt_service.resolve_system_prompt_capabilities(
            "test_co",
            {"can_query_sql"},
        )

        assert capabilities == {"can_query_sql"}

    # --- Tests para get_prompt_content ---

    def test_get_prompt_content_success(self):
        """Prueba la obtención exitosa del contenido de un prompt específico usando el repo."""
        mock_prompt = Prompt(filename='my_prompt.prompt')
        self.llm_query_repo.get_prompt_by_name.return_value = mock_prompt

        # Configurar el comportamiento del repo mockeado
        self.mock_asset_repo.read_text.return_value = 'Contenido específico del prompt.'

        result = self.prompt_service.get_prompt_content(self.mock_company, 'my_prompt')

        assert result == 'Contenido específico del prompt.'

        # Verificar que se llamó al repo correctamente
        self.mock_asset_repo.read_text.assert_called_once_with(
            self.mock_company.short_name,
            AssetType.PROMPT,
            'my_prompt.prompt'
        )

    def test_get_prompt_content_prompt_not_in_db(self):
        """Prueba que se lanza una excepción si el prompt no se encuentra en la BD."""
        self.llm_query_repo.get_prompt_by_name.return_value = None

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.get_prompt_content(self.mock_company, 'non_existent_prompt')

        assert exc_info.value.error_type == IAToolkitException.ErrorType.DOCUMENT_NOT_FOUND


    def test_get_prompt_content_file_not_found_in_repo(self):
        """Prueba que maneja FileNotFoundError del repositorio."""
        mock_prompt = Prompt(filename='missing.prompt')
        self.llm_query_repo.get_prompt_by_name.return_value = mock_prompt

        # Simular error del repo
        self.mock_asset_repo.read_text.side_effect = FileNotFoundError("File not found")

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.get_prompt_content(self.mock_company, 'missing_prompt')

        assert exc_info.value.error_type == IAToolkitException.ErrorType.FILE_IO_ERROR

    # --- Tests para save_prompt ---

    def test_save_prompt_success(self):
        """
        Prueba save_prompt.
        Verifica escritura de archivo y actualización de BD.
        Ya no verifica sincronización con configuración.
        """
        # Arrange
        prompt_name = "sales_agent"
        input_data = {
            'content': 'You are a sales expert...',
            'description': 'New description',
            'custom_fields': [{'data_key': 'k', 'label': 'l'}],
            'active': False,
            'category': 'Sales',
            'order': 2
        }

        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        # Simular lookup de categoría
        mock_category = MagicMock(spec=PromptCategory)
        mock_category.id = 10
        self.llm_query_repo.get_category_by_name.return_value = mock_category

        # Act
        self.prompt_service.save_prompt('test_co', prompt_name, input_data)

        # Assert
        # 1. Verificar escritura del archivo físico
        self.mock_asset_repo.write_text.assert_called_once_with(
            'test_co', AssetType.PROMPT, 'sales_agent.prompt', 'You are a sales expert...'
        )

        # 2. Verificar llamada a creación/actualización en BD
        # save_prompt crea una instancia de Prompt y llama a create_or_update_prompt
        self.llm_query_repo.create_or_update_prompt.assert_called_once()
        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert isinstance(saved_prompt, Prompt)
        assert saved_prompt.name == prompt_name
        assert saved_prompt.description == 'New description'
        assert saved_prompt.category_id == 10
        assert saved_prompt.active is False

    def test_save_prompt_company_not_found(self):
        """Prueba que save_prompt lanza excepción si la compañía no existe."""
        self.profile_repo.get_company_by_short_name.return_value = None

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('unknown', 'p', {})

        assert exc.value.error_type == IAToolkitException.ErrorType.INVALID_NAME

    def test_save_prompt_defaults_to_workspace_chat_conversational_mode(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'my_prompt',
            {
                'content': 'Prompt text',
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.agent_role == 'workspace_chat'
        assert saved_prompt.execution_mode == 'conversational'

    def test_save_prompt_persists_agent_role(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'collections_agent',
            {
                'content': 'Prompt text',
                'agent_role': 'channels',
                'execution_mode': 'agentic',
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.agent_role == 'channels'
        assert saved_prompt.execution_mode == 'agentic'
        assert saved_prompt.context_policy == {
            "company_context_blocks": {
                "markdown_context": True,
            },
            "runtime_instructions": {
                "enabled": True,
            }
        }
        assert saved_prompt.output_response_mode == "chat_compatible"
        assert saved_prompt.output_schema is None
        assert saved_prompt.output_schema_yaml is None

    def test_save_prompt_persists_context_policy(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'minimal_ops_agent',
            {
                'content': 'Prompt text',
                'agent_role': 'operations',
                'context_policy': {
                    'company_context_blocks': {
                        'markdown_context': False,
                    },
                    'runtime_instructions': {
                        'enabled': False,
                    }
                },
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.context_policy == {
            "company_context_blocks": {
                "markdown_context": False,
            },
            "runtime_instructions": {
                "enabled": False,
            }
        }

    def test_save_prompt_persists_queue_tier(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'background_agent',
            {
                'content': 'Prompt text',
                'queue_tier': 'low',
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.queue_tier == 'low'

    def test_save_prompt_preserves_existing_queue_tier_when_payload_omits_it(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None
        self.llm_query_repo.get_prompt_by_name.return_value = Prompt(
            name='background_agent',
            company_id=self.mock_company.id,
            description='existing',
            filename='background_agent.prompt',
            queue_tier='low',
        )

        self.prompt_service.save_prompt(
            'test_co',
            'background_agent',
            {
                'content': 'Prompt text',
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.queue_tier == 'low'

    def test_normalize_execution_timeout_value(self):
        assert PromptService.normalize_execution_timeout_value(None) is None
        assert PromptService.normalize_execution_timeout_value("") is None
        assert PromptService.normalize_execution_timeout_value("abc") is None
        assert PromptService.normalize_execution_timeout_value(0) is None
        assert PromptService.normalize_execution_timeout_value(True) is None
        assert PromptService.normalize_execution_timeout_value("600") == 600
        assert PromptService.normalize_execution_timeout_value(5) == 5
        assert PromptService.normalize_execution_timeout_value(1) == 1
        assert PromptService.normalize_execution_timeout_value(99999) == 3600

    def test_runtime_policy_carries_timeout_seconds(self):
        policy = PromptService.normalize_runtime_policy({"timeout_seconds": "900"})
        assert policy["timeout_seconds"] == 900
        assert PromptService.normalize_runtime_policy({})["timeout_seconds"] is None
        assert PromptService.get_runtime_policy_timeout_seconds({"timeout_seconds": 120}) == 120

    def test_save_prompt_persists_timeout_seconds(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'background_agent',
            {'content': 'Prompt text', 'timeout_seconds': 600},
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.runtime_policy["timeout_seconds"] == 600

    def test_save_prompt_preserves_existing_timeout_when_payload_omits_it(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None
        existing = Prompt(
            name='background_agent',
            company_id=self.mock_company.id,
            description='existing',
            filename='background_agent.prompt',
        )
        existing.runtime_policy = {"timeout_seconds": 900}
        self.llm_query_repo.get_prompt_by_name.return_value = existing

        self.prompt_service.save_prompt(
            'test_co',
            'background_agent',
            {'content': 'Prompt text'},
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.runtime_policy["timeout_seconds"] == 900

    def test_save_prompt_persists_workspace_agent_as_agentic(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'workspace_ops_agent',
            {
                'content': 'Prompt text',
                'agent_role': 'workspace_agent',
            }
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.agent_role == 'workspace_agent'
        assert saved_prompt.execution_mode == 'agentic'

    def test_save_prompt_persists_structured_output_schema_yaml_and_json(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'structured_prompt',
            {
                'content': 'Prompt text',
                'output_schema_yaml': """
type: object
required:
  - customer_id
properties:
  customer_id:
    type: string
  score:
    type: number
                """,
                'output_schema_mode': 'strict',
                'output_response_mode': 'structured_only',
                'attachment_mode': 'native_only',
                'attachment_parser_provider': 'basic',
                'attachment_fallback': 'fail',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.output_schema is not None
        assert saved_prompt.output_schema.get("type") == "object"
        assert "customer_id" in (saved_prompt.output_schema.get("properties") or {})
        assert isinstance(saved_prompt.output_schema_yaml, str)
        assert "customer_id" in saved_prompt.output_schema_yaml
        assert saved_prompt.output_schema_mode == "strict"
        assert saved_prompt.output_response_mode == "structured_only"
        assert saved_prompt.attachment_mode == "native_only"
        assert saved_prompt.attachment_parser_provider == "basic"
        assert saved_prompt.attachment_fallback == "fail"

    def test_save_prompt_forces_free_text_output_for_workspace_chat_role(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'chat_prompt',
            {
                'content': 'Prompt text',
                'agent_role': 'workspace_chat',
                'output_schema_yaml': """
type: object
required:
  - customer_id
properties:
  customer_id:
    type: string
                """,
                'output_schema_mode': 'strict',
                'output_response_mode': 'structured_only',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.agent_role == 'workspace_chat'
        assert saved_prompt.output_response_mode == "chat_compatible"
        assert saved_prompt.output_schema is None
        assert saved_prompt.output_schema_yaml is None
        assert saved_prompt.output_schema_mode == "best_effort"

    def test_save_prompt_persists_llm_model(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'model_prompt',
            {
                'content': 'Prompt text',
                'llm_model': 'gpt-4.1-mini',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.llm_model == 'gpt-4.1-mini'

    # --- Decision agents (BL-008) ---

    DECISION_SPEC_YAML = """questions:
  area:
    type: choice
    instructions: ¿Qué área debe atenderlo?
    criteria:
      cobranza: Pagos y facturas.
      legal: Reclamos formales.
"""

    def _decision_models(self):
        self.mock_configuration_service.get_llm_configuration.return_value = (
            'gpt-4.1-mini', [{'id': 'gpt-4.1-mini'}, {'id': 'typesafe/jev-1.14'}],
        )
        self.mock_configuration_service.get_llm_model_config.side_effect = (
            lambda company, model: {'capabilities': {'kind': 'decision'}} if model == 'typesafe/jev-1.14' else {}
        )

    def test_a_new_decision_agent_starts_with_no_questions(self):
        self.llm_query_repo.get_prompt_by_name.return_value = None  # a new agent
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt('test_co', 'clasificar', {'content': 'Caso', 'agent_type': 'decision'})

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.decision_spec == {'questions': {}}

    def test_a_decision_agent_stores_its_questions_and_no_output_schema(self):
        self.llm_query_repo.get_prompt_by_name.return_value = None  # a new agent
        self._decision_models()
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt('test_co', 'clasificar', {
            'content': 'Caso: {{ asunto }}',
            'agent_type': 'decision',
            'decision_spec': self.DECISION_SPEC_YAML,
            'output_schema_yaml': 'type: object',
            'llm_model': 'typesafe/jev-1.14',
        })

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.decision_spec['questions']['area']['criteria']['legal'] == 'Reclamos formales.'
        assert saved_prompt.output_schema is None and saved_prompt.output_schema_yaml is None
        assert saved_prompt.llm_model == 'typesafe/jev-1.14'

    def test_a_decision_agent_rejects_a_chat_model(self):
        self.llm_query_repo.get_prompt_by_name.return_value = None  # a new agent
        self._decision_models()
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('test_co', 'clasificar', {
                'agent_type': 'decision', 'llm_model': 'gpt-4.1-mini',
            })
        assert 'not a decision model' in str(exc.value)

    def test_a_conversational_agent_rejects_a_decision_model(self):
        self.llm_query_repo.get_prompt_by_name.return_value = None  # a new agent
        self._decision_models()
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('test_co', 'chat', {'llm_model': 'typesafe/jev-1.14'})
        assert 'is a decision model' in str(exc.value)

    def test_an_invalid_question_is_rejected_on_save(self):
        self.llm_query_repo.get_prompt_by_name.return_value = None  # a new agent
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('test_co', 'clasificar', {
                'agent_type': 'decision',
                'decision_spec': {'questions': {'area': {'type': 'choice', 'instructions': '?'}}},
            })
        assert 'two options' in str(exc.value)

    def test_the_agent_type_cannot_change(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        conversational = MagicMock(spec=Prompt)
        conversational.decision_spec = None
        self.prompt_service.get_prompt_definition = MagicMock(return_value=conversational)

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('test_co', 'chat', {'decision_spec': self.DECISION_SPEC_YAML})
        assert 'cannot become a decision agent' in str(exc.value)

        decision = MagicMock(spec=Prompt)
        decision.decision_spec = {'questions': {}}
        self.prompt_service.get_prompt_definition = MagicMock(return_value=decision)

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.save_prompt('test_co', 'clasificar', {'decision_spec': None})
        assert 'cannot become a conversational agent' in str(exc.value)

    def test_a_save_that_omits_the_questions_keeps_them(self):
        # Restoring a version or changing the model rewrites the agent field by field.
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        existing = MagicMock(spec=Prompt)
        existing.decision_spec = {'questions': {'q': {'type': 'noul', 'instructions': '?'}}}
        self.prompt_service.get_prompt_definition = MagicMock(return_value=existing)

        self.prompt_service.save_prompt('test_co', 'clasificar', {'content': 'Otro caso'})

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.decision_spec == existing.decision_spec

    def test_decision_agents_are_not_in_the_chat_list(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        chat = self._build_prompt_mock(1, 'chat', True)
        chat.decision_spec = None
        decision = self._build_prompt_mock(2, 'clasificar', True)
        decision.decision_spec = {'questions': {}}
        self.llm_query_repo.get_prompts.return_value = [chat, decision]

        for_chat = self.prompt_service.get_prompts(company_short_name='test_company')
        for_admin = self.prompt_service.get_prompts(company_short_name='test_company', include_all=True)

        assert [p['prompt'] for c in for_chat['message'] for p in c['prompts']] == ['chat']
        assert {p['prompt']: p['agent_type'] for c in for_admin['message'] for p in c['prompts']} == {
            'chat': 'conversational', 'clasificar': 'decision',
        }

    def test_dump_decision_spec_yaml_keeps_the_order(self):
        spec = {'questions': {'b': {'type': 'noul', 'instructions': '¿B?'}, 'a': {'type': 'noul', 'instructions': '¿A?'}}}
        dumped = PromptService.dump_decision_spec_yaml(spec)
        assert dumped.index('b:') < dumped.index('a:')
        assert 'type: yes_no' in dumped and 'noul' not in dumped
        assert '¿B?' in dumped
        assert PromptService.dump_decision_spec_yaml(None) == ''

    def test_save_prompt_persists_queue_tier(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'low_priority_prompt',
            {
                'content': 'Prompt text',
                'queue_tier': 'low',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.queue_tier == 'low'

    def test_save_prompt_preserves_existing_queue_tier_when_omitted(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None
        existing_prompt = MagicMock(spec=Prompt)
        existing_prompt.queue_tier = 'low'
        self.prompt_service.get_prompt_definition = MagicMock(return_value=existing_prompt)

        self.prompt_service.save_prompt(
            'test_co',
            'existing_low_prompt',
            {
                'content': 'Prompt text',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.queue_tier == 'low'

    def test_save_prompt_persists_runtime_provider_and_config(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'openai_agent_prompt',
            {
                'content': 'Prompt text',
                'runtime_provider': 'openai_agents',
                'runtime_config': {
                    'environment': {'type': 'openai_hosted'},
                    'mcp': {'enabled': True, 'server_url': 'https://mcp.example.test'},
                },
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.runtime_provider == 'openai_agents'
        assert saved_prompt.runtime_config == {
            'environment': {'type': 'openai_hosted'},
            'mcp': {'enabled': True, 'server_url': 'https://mcp.example.test'},
        }

    def test_save_prompt_preserves_existing_runtime_provider_when_omitted(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None
        existing_prompt = MagicMock(spec=Prompt)
        existing_prompt.agent_role = 'operations'
        existing_prompt.queue_tier = 'default'
        existing_prompt.context_policy = {}
        existing_prompt.runtime_provider = 'openai_agents'
        existing_prompt.runtime_config = {'environment': {'type': 'openai_hosted'}}
        self.prompt_service.get_prompt_definition = MagicMock(return_value=existing_prompt)

        self.prompt_service.save_prompt(
            'test_co',
            'existing_openai_prompt',
            {
                'content': 'Prompt text',
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.runtime_provider == 'openai_agents'
        assert saved_prompt.runtime_config == {'environment': {'type': 'openai_hosted'}}

    def test_save_prompt_persists_llm_request_options(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'reasoning_prompt',
            {
                'content': 'Prompt text',
                'llm_request_options': {
                    'reasoning_effort': 'high',
                    'store': False,
                    'text_verbosity': 'medium',
                    'prompt_version': '2',
                    'prompt_variant': 'baseline',
                    'telemetry_enabled': True,
                },
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.llm_request_options == {
            'reasoning_effort': 'high',
            'store': False,
            'text_verbosity': 'medium',
            'prompt_version': '2',
            'prompt_variant': 'baseline',
            'telemetry_enabled': True,
        }

    def test_save_prompt_persists_explicit_tool_policy(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'tooling_prompt',
            {
                'content': 'Prompt text',
                'tool_policy': {
                    'mode': 'explicit',
                    'tool_names': ['iat_sql_query', 'crm_lookup', 'iat_sql_query'],
                },
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.tool_policy == {
            'mode': 'explicit',
            'tool_names': ['iat_sql_query', 'crm_lookup'],
        }

    def test_save_prompt_allows_explicit_tool_policy_without_tools(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        self.prompt_service.save_prompt(
            'test_co',
            'empty_tooling_prompt',
            {
                'content': 'Prompt text',
                'tool_policy': {
                    'mode': 'explicit',
                    'tool_names': [],
                },
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.tool_policy == {
            'mode': 'explicit',
            'tool_names': [],
        }

    def test_save_prompt_rejects_invalid_reasoning_effort(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.save_prompt(
                'test_co',
                'bad_reasoning_prompt',
                {
                    'content': 'Prompt text',
                    'llm_request_options': {
                        'reasoning_effort': 'ultra',
                    },
                },
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_PARAMETER
        assert "Unsupported reasoning_effort" in str(exc_info.value)

    def test_save_prompt_rejects_reasoning_effort_none(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.save_prompt(
                'test_co',
                'legacy_reasoning_prompt',
                {
                    'content': 'Prompt text',
                    'llm_request_options': {
                        'reasoning_effort': 'none',
                    },
                },
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_PARAMETER
        assert "Unsupported reasoning_effort" in str(exc_info.value)

    def test_save_prompt_rejects_unknown_llm_model(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None

        with pytest.raises(IAToolkitException) as exc_info:
            self.prompt_service.save_prompt(
                'test_co',
                'bad_model_prompt',
                {
                    'content': 'Prompt text',
                    'llm_model': 'unknown-model',
                },
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_PARAMETER
        assert "Unsupported llm_model" in str(exc_info.value)

    def test_save_prompt_uses_company_default_attachment_policy_when_not_provided(self):
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_category_by_name.return_value = None
        self.mock_configuration_service.get_configuration.return_value = {
            "default_attachment_mode": "native_only",
            "default_attachment_fallback": "fail",
        }

        self.prompt_service.save_prompt(
            "test_co",
            "default_attachment_prompt",
            {
                "content": "Prompt text",
            },
        )

        saved_prompt = self.llm_query_repo.create_or_update_prompt.call_args[0][0]
        assert saved_prompt.attachment_mode == "native_only"
        assert saved_prompt.attachment_parser_provider == "basic"
        assert saved_prompt.attachment_fallback == "fail"

    # --- Tests para sync_company_prompts ---

    @patch('iatoolkit.services.prompt_service.current_iatoolkit')
    def test_sync_company_prompts_enterprise_mode(self, mock_current_toolkit):
        """
        Prueba que si NO es community (Enterprise), sync_company_prompts retorna
        después de registrar prompts de sistema, sin sincronizar prompts de compañía desde YAML.
        """
        # Arrange
        # Simular Enterprise (is_community = False)
        mock_current_toolkit.return_value.is_community = False

        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        # Act
        self.prompt_service.sync_company_prompts('test_co', [], [])

        # No debería intentar buscar categorías ni hacer nada más con los repos
        self.llm_query_repo.create_or_update_prompt_category.assert_not_called()
        self.llm_query_repo.create_or_update_prompt.assert_not_called()


    @patch('iatoolkit.services.prompt_service.current_iatoolkit')
    def test_sync_company_prompts_community_mode(self, mock_current_toolkit):
        """
        Prueba que si ES community, realiza la sincronización completa.
        """
        # Arrange
        mock_current_toolkit.return_value.is_community = True
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        categories_config = ['Sales']
        prompt_list = [{'name': 'p1', 'category': 'Sales', 'description': 'd1'}]

        # Mock category persistence
        mock_cat = MagicMock()
        mock_cat.id = 100
        self.llm_query_repo.create_or_update_prompt_category.return_value = mock_cat

        # Mock existing prompts for cleanup
        self.llm_query_repo.get_prompts.return_value = []

        # Act
        self.prompt_service.sync_company_prompts('test_co', prompt_list, categories_config)

        # Se crean categorías
        self.llm_query_repo.create_or_update_prompt_category.assert_called()
        # Se crean prompts
        self.llm_query_repo.create_or_update_prompt.assert_called()

    # --- Tests para sync_prompt_categories ---

    def test_sync_prompt_categories_success(self):
        """
        Prueba la sincronización de categorías:
        1. Crea/Actualiza las que están en la lista.
        2. Elimina las que existen en BD pero no en la lista.
        """
        # Arrange
        categories_config = ['Cat A', 'Cat B']
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company

        # Mockear las categorías existentes en BD: Cat A y Cat Old (Cat Old debería borrarse)
        cat_a_mock = MagicMock(spec=PromptCategory, id=1, name='Cat A')
        cat_old_mock = MagicMock(spec=PromptCategory, id=99, name='Cat Old')
        self.llm_query_repo.get_all_categories.return_value = [cat_a_mock, cat_old_mock]

        # Simular que create_or_update devuelve un objeto con ID para simular persistencia
        def side_effect_create_cat(cat_obj):
            cat_obj.id = 1 if cat_obj.name == 'Cat A' else 2 # ID 1 existe, ID 2 nuevo
            return cat_obj
        self.llm_query_repo.create_or_update_prompt_category.side_effect = side_effect_create_cat

        # Act
        self.prompt_service.sync_prompt_categories('test_co', categories_config)

        # Assert
        # 1. Verificar llamadas de creación/actualización (deben ser 2: Cat A y Cat B)
        assert self.llm_query_repo.create_or_update_prompt_category.call_count == 2
        calls = self.llm_query_repo.create_or_update_prompt_category.call_args_list
        assert calls[0][0][0].name == 'Cat A'
        assert calls[1][0][0].name == 'Cat B'

        # 2. Verificar eliminación (debe borrar Cat Old porque su ID (99) no estaba en los procesados)
        # IDs procesados: 1 (Cat A) y 2 (Cat B). ID existente: 99.
        self.llm_query_repo.session.delete.assert_called_once_with(cat_old_mock)

        # 3. Commit
        self.llm_query_repo.commit.assert_called_once()

    def test_sync_prompt_categories_db_error(self):
        """Prueba manejo de excepciones y rollback en sync_prompt_categories."""
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.create_or_update_prompt_category.side_effect = Exception("DB Error")

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.sync_prompt_categories('test_co', ['C1'])

        assert exc.value.error_type == IAToolkitException.ErrorType.DATABASE_ERROR
        self.llm_query_repo.rollback.assert_called_once()

    # --- Tests para delete_prompt ---

    def test_delete_prompt_success(self):
        """Prueba borrado exitoso de un prompt."""
        # Arrange
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        mock_prompt = MagicMock(spec=Prompt)
        self.llm_query_repo.get_prompt_by_name.return_value = mock_prompt

        # Act
        self.prompt_service.delete_prompt('test_co', 'myprompt')

        # Assert
        self.llm_query_repo.delete_prompt.assert_called_once_with(mock_prompt)

    def test_delete_prompt_not_found(self):
        """Prueba error DocumentNotFound si el prompt no existe."""
        self.profile_repo.get_company_by_short_name.return_value = self.mock_company
        self.llm_query_repo.get_prompt_by_name.return_value = None

        with pytest.raises(IAToolkitException) as exc:
            self.prompt_service.delete_prompt('test_co', 'missing_prompt')

        assert exc.value.error_type == IAToolkitException.ErrorType.DOCUMENT_NOT_FOUND
