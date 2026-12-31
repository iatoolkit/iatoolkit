# tests/services/test_configuration_services.py

import logging
import pytest
from unittest.mock import Mock, patch, call
import copy

from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.common.interfaces.asset_storage import AssetRepository, AssetType
from iatoolkit.common.util import Utility
from iatoolkit.base_company import BaseCompany
from iatoolkit.repositories.models import Company
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.common.model_registry import ModelRegistry

# A complete and valid mock configuration, passing all validation rules.
MOCK_VALID_CONFIG = {
    'id': 'acme',
    'name': 'ACME Corp',
    'locale': 'en_US',
    'llm': {
        'model': 'gpt-5',
        'available_models': [
            {
                'id': 'gpt-5',
                'label': 'GPT-5',
                'description': 'Default model',
            }
        ],
        'provider_api_keys': {'openai': 'TEST_OPENAI_API_KEY'}
    },
    'embedding_provider': {
        'provider': 'openai',
        'model': 'text-embedding-test',
        'api_key_name': 'TEST_OPENAI_API_KEY'
    },
    'data_sources': {
        'sql': [{
            'database': 'test_db',
            'connection_string_env': 'TEST_DB_URI',
            'schema': 'sample_db'
        }]
    },
    'tools': [{
        'function_name': 'get_stock',
        'description': 'Gets stock price',
        'params': {'type': 'object'}
    }],

    'prompts': {
        'prompt_categories': ['General', 'official'],
        'prompt_list': [
            {
                'category': 'General',
                'name': 'sales_report',
                'description': 'Generates a sales report',
                'order': 1
            }
        ]
    },
    'parameters': {
        'cors_origin': ['https://acme.com'],
        'user_feedback': {
            'channel': 'email',
            'destination': 'feedback@acme.com'
        }
    },
    'mail_provider': {
        'provider': 'iatoolkit_mail',
        'sender_email': 'no-reply@acme.com',
        'sender_name': 'ACME IA',
        'iatoolkit_mail': {'api_key_secret_ref': 'TEST_BREVO_API'}
    },
    'help_files': {
        'onboarding_cards': 'onboarding.yaml'
    },
    'knowledge_base': {
        'connectors': {
            'production': {
                'type': 's3',
                'bucket': 'test-bucket',
                'prefix': 'test-prefix',
                'aws_access_key_id_env': 'TEST_AWS_ID',
                'aws_secret_access_key_env': 'TEST_AWS_KEY',
                'aws_region_env': 'TEST_AWS_REGION'
            }
        }
    }
}

# Simula el contenido de onboarding.yaml
MOCK_ONBOARDING_CONFIG = [
    {'icon': 'fas fa-rocket', 'title': 'Welcome!'}
]


class TestConfigurationService:
    """
    Unit tests for the ConfigurationService.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """
        Pytest fixture that runs before each test to create mocks for all dependencies
        and instantiate the ConfigurationService.
        """
        self.mock_utility = Mock(spec=Utility)
        self.mock_llm_query_repo = Mock(spec=LLMQueryRepo)
        self.profile_repo = Mock(spec=ProfileRepo)
        self.mock_asset_repo = Mock(spec=AssetRepository)
        self.mock_secret_provider = Mock(spec=SecretProvider)
        self.model_registry = ModelRegistry()

        self.mock_company_instance = Mock(spec=BaseCompany)
        self.mock_company = Company(id=1, short_name='ACME')
        self.profile_repo.create_company.return_value = self.mock_company
        self.mock_company_instance.company = self.mock_company

        self.service = ConfigurationService(utility=self.mock_utility,
                                            llm_query_repo=self.mock_llm_query_repo,
                                            profile_repo=self.profile_repo,
                                            asset_repo=self.mock_asset_repo,
                                            secret_provider=self.mock_secret_provider,
                                            model_registry=self.model_registry)
        self.COMPANY_NAME = 'acme'

    @patch('iatoolkit.current_iatoolkit')
    def test_load_configuration_happy_path(self, mock_current_iatoolkit):
        """
        GIVEN a valid configuration
        WHEN load_configuration is called
        THEN it should delegate creation to ToolService and PromptService via lazy loading.
        """
        # --- Mock Lazy Loading of Services ---
        mock_injector = Mock()
        mock_current_iatoolkit.return_value.get_injector.return_value = mock_injector

        mock_tool_service = Mock()
        mock_prompt_service = Mock()
        mock_sql_service = Mock()
        mock_sql_source_service = Mock()

        # Simulate injector.get returning correct service based on requested class
        def get_side_effect(service_class):
            if "ToolService" in str(service_class):
                return mock_tool_service
            if "PromptService" in str(service_class):
                return mock_prompt_service
            if "SqlSourceService" in str(service_class):
                return mock_sql_source_service
            if "SqlService" in str(service_class):
                return mock_sql_service
            return Mock()
        mock_injector.get.side_effect = get_side_effect

        # 1. Simular existencia de archivos
        self.mock_asset_repo.exists.return_value = True

        # 2. Simular contenido de archivos (texto)
        self.mock_asset_repo.read_text.return_value = "yaml content"

        # 3. Simular el parser de Utility
        def read_text_side_effect(company, asset_type, filename):
            if filename == "company.yaml": return "company_yaml_content"
            if filename == "onboarding.yaml": return "onboarding_yaml_content"
            return ""

        self.mock_asset_repo.read_text.side_effect = read_text_side_effect

        def load_yaml_side_effect(content):
            if content == "company_yaml_content": return MOCK_VALID_CONFIG
            if content == "onboarding_yaml_content": return MOCK_ONBOARDING_CONFIG
            return {}

        self.mock_utility.load_yaml_from_string.side_effect = load_yaml_side_effect

        # --- Act ---
        self.service.load_configuration(self.COMPANY_NAME)

        # --- Assert ---
        # Validar llamadas al repo
        self.mock_asset_repo.exists.assert_any_call(self.COMPANY_NAME, AssetType.CONFIG, "company.yaml")
        self.mock_asset_repo.read_text.assert_any_call(self.COMPANY_NAME, AssetType.CONFIG, "company.yaml")

        # Validar validación de prompts (el paso final)
        self.mock_asset_repo.exists.assert_any_call(self.COMPANY_NAME, AssetType.PROMPT, "sales_report.prompt")

        # 2. Verify ToolService delegation
        mock_tool_service.sync_company_tools.assert_called_once_with(
            self.COMPANY_NAME,
            MOCK_VALID_CONFIG['tools']
        )

        # 3. Verify PromptService delegation
        mock_prompt_service.sync_company_prompts.assert_called_once_with(
            company_short_name=self.COMPANY_NAME,
            prompt_list=MOCK_VALID_CONFIG['prompts']['prompt_list'],
            categories_config=MOCK_VALID_CONFIG['prompts']['prompt_categories']
        )
        mock_sql_source_service.sync_from_yaml.assert_not_called()

    def test_get_configuration_uses_cache_on_second_call(self):
        """
        GIVEN configuration loaded from files
        WHEN get_configuration is called multiple times
        THEN file-reading logic executes only on the first call.
        """
        # Setup mocks
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = MOCK_VALID_CONFIG

        # First Call
        result1 = self.service.get_configuration(self.COMPANY_NAME, 'name')
        assert result1 == 'ACME Corp'
        assert self.mock_asset_repo.read_text.call_count >= 1

        # Reset counts
        self.mock_asset_repo.read_text.reset_mock()

        # Second Call
        result2 = self.service.get_configuration(self.COMPANY_NAME, 'id')
        assert result2 == 'acme'

        # Verify NO calls to repo (cache used)
        self.mock_asset_repo.read_text.assert_not_called()

    @patch('iatoolkit.current_iatoolkit')
    def test_load_configuration_handles_empty_sections(self, mock_current_iatoolkit):
        """
        GIVEN missing optional sections (tools, prompts) in the config file
        WHEN load_configuration is called
        THEN it delegates empty lists to services without errors.
        """
        # --- Mocks setup ---
        mock_injector = Mock()
        mock_current_iatoolkit.return_value.get_injector.return_value = mock_injector

        mock_tool_service = Mock()
        mock_prompt_service = Mock()
        mock_sql_service = Mock()
        mock_sql_source_service = Mock()

        def get_side_effect(service_class):
            if "ToolService" in str(service_class):
                return mock_tool_service
            if "PromptService" in str(service_class):
                return mock_prompt_service
            if "SqlSourceService" in str(service_class):
                return mock_sql_source_service
            if "SqlService" in str(service_class):
                return mock_sql_service
            return Mock()

        mock_injector.get.side_effect = get_side_effect

        # --- Arrange Minimal Config ---
        minimal_config = {
            'id': 'minimal_co',
            'name': 'Minimal Co',
            'llm': {
                'model': 'test',
                'provider_api_keys': {'openai': 'dummy'}
            },
            'embedding_provider': {
                'provider': 'test',
                'model': 'test',
                'api_key_name': 'TEST'
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml_content"
        self.mock_utility.load_yaml_from_string.return_value = minimal_config

        # --- Act ---
        self.service.load_configuration('minimal_co')

        # --- Assert ---
        mock_tool_service.sync_company_tools.assert_called_once_with('minimal_co', [])
        mock_prompt_service.sync_company_prompts.assert_called_once_with(
            company_short_name='minimal_co',
            prompt_list=[],
            categories_config=[]
        )
        mock_sql_source_service.sync_from_yaml.assert_not_called()

    @patch('iatoolkit.current_iatoolkit')
    def test_register_data_sources_refreshes_runtime_without_yaml_sync(self, mock_current_iatoolkit):
        mock_injector = Mock()
        mock_current_iatoolkit.return_value.get_injector.return_value = mock_injector
        mock_sql_source_service = Mock()
        mock_sql_source_service.refresh_runtime.return_value = {"registered": 1, "skipped": 0}
        mock_injector.get.return_value = mock_sql_source_service
        self.service._loaded_configs[self.COMPANY_NAME] = copy.deepcopy(MOCK_VALID_CONFIG)

        self.service.register_data_sources(self.COMPANY_NAME)

        mock_sql_source_service.sync_from_yaml.assert_not_called()
        mock_sql_source_service.refresh_runtime.assert_called_once_with(self.COMPANY_NAME)

    # --- New Tests for Update and Validation ---

    def test_update_configuration_key_success(self):
        """
        GIVEN a valid update for a configuration key
        WHEN update_configuration_key is called
        THEN it should update the config, dump it to string, and write to asset repo.
        """
        # Arrange
        # 1. Configuración inicial válida (Deep copy para evitar efectos secundarios)
        initial_config = copy.deepcopy(MOCK_VALID_CONFIG)

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "original_yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config
        self.mock_utility.dump_yaml_to_string.return_value = "updated_yaml"

        # Pre-fill cache to verify invalidation
        self.service._loaded_configs[self.COMPANY_NAME] = initial_config

        # Act
        # Update nested key 'llm.model'
        updated_config, errors = self.service.update_configuration_key(self.COMPANY_NAME, "llm.model", "gpt-6")

        # Assert
        assert errors == []
        assert updated_config['llm']['model'] == 'gpt-6'

        # Verify writing back to repo
        self.mock_asset_repo.write_text.assert_called_once_with(
            self.COMPANY_NAME, AssetType.CONFIG, "company.yaml", "updated_yaml"
        )

        # Verify utility calls
        self.mock_utility.load_yaml_from_string.assert_called()
        # Ensure dump was called with the modified config object
        self.mock_utility.dump_yaml_to_string.assert_called()
        args, _ = self.mock_utility.dump_yaml_to_string.call_args
        assert args[0]['llm']['model'] == 'gpt-6'

        # Verify cache invalidation
        assert self.COMPANY_NAME not in self.service._loaded_configs

    def test_update_configuration_key_list_index(self):
        """
        GIVEN a configuration with a list
        WHEN update_configuration_key is called with an index path (e.g. tools.0.description)
        THEN it should update the correct item in the list.
        """
        # Arrange
        initial_config = copy.deepcopy(MOCK_VALID_CONFIG)
        # Ensure we have a list to test against with all required fields (params is required by validation)
        initial_config['tools'] = [
            {'function_name': 'func1', 'description': 'old desc', 'params': {}},
            {'function_name': 'func2', 'description': 'another desc', 'params': {}}
        ]

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config
        self.mock_utility.dump_yaml_to_string.return_value = "new_yaml"

        # Act
        updated_config, errors = self.service.update_configuration_key(
            self.COMPANY_NAME,
            "tools.0.description",
            "new description"
        )

        # Assert
        assert errors == []
        assert updated_config['tools'][0]['description'] == "new description"
        assert updated_config['tools'][1]['description'] == "another desc"  # Should remain untouched

    def test_update_configuration_key_invalid_list_index(self):
        """
        GIVEN a list path with invalid index
        WHEN update_configuration_key is called
        THEN it should raise an exception (ValueError).
        """
        initial_config = {'my_list': ['a', 'b']}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config

        # Act & Assert
        with pytest.raises(ValueError, match="Invalid path"):
            self.service.update_configuration_key(self.COMPANY_NAME, "my_list.99", "val")

    def test_add_configuration_key_success(self):
        """
        GIVEN a valid request to add a configuration key under a section
        WHEN add_configuration_key is called
        THEN it should update the config, save it to repo, and invalidate cache.
        """
        # Arrange
        initial_config = copy.deepcopy(MOCK_VALID_CONFIG)

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "original_yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config
        self.mock_utility.dump_yaml_to_string.return_value = "updated_yaml"

        # Pre-fill cache to verify invalidation later
        self.service._loaded_configs[self.COMPANY_NAME] = initial_config

        # Act
        # Add 'max_tokens' under 'llm'
        updated_config, errors = self.service.add_configuration_key(
            self.COMPANY_NAME, "llm", "max_tokens", 2048
        )

        # Assert
        assert errors == []
        assert updated_config['llm']['max_tokens'] == 2048

        # Verify writing back to repo
        self.mock_asset_repo.write_text.assert_called_once_with(
            self.COMPANY_NAME, AssetType.CONFIG, "company.yaml", "updated_yaml"
        )

        # Verify utility dump call
        args, _ = self.mock_utility.dump_yaml_to_string.call_args
        assert args[0]['llm']['max_tokens'] == 2048

        # Verify cache invalidation
        assert self.COMPANY_NAME not in self.service._loaded_configs

    def test_add_configuration_key_root_level(self):
        """
        GIVEN a request to add a key at root level (empty parent_key)
        WHEN add_configuration_key is called
        THEN it should add the key at the top level of the config.
        """
        # Arrange
        initial_config = copy.deepcopy(MOCK_VALID_CONFIG)
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config
        self.mock_utility.dump_yaml_to_string.return_value = "new_yaml"

        # Act
        updated_config, errors = self.service.add_configuration_key(
            self.COMPANY_NAME, "", "new_root_feature", True
        )

        # Assert
        assert errors == []
        assert updated_config["new_root_feature"] is True
        self.mock_asset_repo.write_text.assert_called_once()

    def test_add_configuration_key_validation_failure(self):
        """
        GIVEN a change that creates an invalid configuration state
        WHEN add_configuration_key is called
        THEN it should return errors and NOT save to the repository.
        """
        # Arrange
        initial_config = copy.deepcopy(MOCK_VALID_CONFIG)
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = initial_config

        # Act
        # We try to 'add' (overwrite) a required key with an invalid value
        updated_config, errors = self.service.add_configuration_key(
            self.COMPANY_NAME, "llm", "model", ""
        )

        # Assert
        assert len(errors) > 0
        assert any("Missing required key: 'model'" in e for e in errors)

        # Verify NO write happened
        self.mock_asset_repo.write_text.assert_not_called()

    def test_validate_configuration_success(self):
        """
        GIVEN a valid configuration file
        WHEN validate_configuration is called
        THEN it should return an empty list of errors.
        """
        # Arrange
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        # Importante: usar deepcopy aquí también
        self.mock_utility.load_yaml_from_string.return_value = copy.deepcopy(MOCK_VALID_CONFIG)

        # Act
        errors = self.service.validate_configuration(self.COMPANY_NAME)

        # Assert
        assert errors == []

    def test_validate_configuration_rejects_a_list_as_the_default_model(self):
        """`llm.model` names one model; a list there reads as valid YAML and
        only fails much later, inside the provider SDK."""
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["model"] = ["gpt-5.5"]

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.model" in e and "single model name" in e for e in errors)

    def test_validate_configuration_checks_the_decisions_section(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["decisions"] = {"provider": "zdr", "path": "api/alpha/decisions"}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.decisions.provider" in e for e in errors)
        assert any("llm.decisions.path" in e for e in errors)

    def test_validate_configuration_accepts_a_decisions_policy(self):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["llm"]["decisions"] = {"provider": {"zdr": True}, "path": "/api/alpha/decisions"}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config

        assert self.service.validate_configuration(self.COMPANY_NAME) == []

    def test_remove_configuration_key_drops_the_key_and_saves(self):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["system_agents"] = {"memory_compiler": {"model": "gpt-5.5"}}
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config
        self.mock_utility.dump_yaml_to_string.return_value = "saved"

        saved, errors = self.service.remove_configuration_key(self.COMPANY_NAME, "system_agents")

        assert errors == [] and "system_agents" not in saved
        self.mock_asset_repo.write_text.assert_called_once()

    def test_remove_configuration_key_of_a_missing_key_writes_nothing(self):
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = copy.deepcopy(MOCK_VALID_CONFIG)

        _, errors = self.service.remove_configuration_key(self.COMPANY_NAME, "system_agents.memory_compiler")

        assert errors == []
        self.mock_asset_repo.write_text.assert_not_called()

    def test_validate_configuration_checks_the_system_agents_section(self):
        """system_agents.<key>.model is the model the tenant picked for a system agent."""
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["system_agents"] = {"memory_compiler": {"model": "gpt-5.5"}, "memory_correction": {"model": None}}
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config
        assert self.service.validate_configuration(self.COMPANY_NAME) == []

        config["system_agents"] = {"memory_compiler": {"model": ["gpt-5.5"]}, "memory_correction": "gpt-5.5"}
        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("system_agents.memory_compiler.model" in e for e in errors)
        assert any("system_agents.memory_correction" in e and "dictionary" in e for e in errors)

    def test_validate_configuration_accepts_mcp_server_url(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["mcp"] = {"server_url": "https://mcp.acme.example/acme/mcp"}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_mcp_server_url(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["mcp"] = {"server_url": "http://mcp.acme.example/acme/mcp"}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("mcp.server_url" in e and "absolute HTTPS" in e for e in errors)

    @pytest.mark.parametrize("value, valid", [("mask", True), ("mask_and_restore", True), (False, True), ("off", True), ("restore", False)])
    def test_validate_configuration_checks_pii_masking_mode(self, value, valid):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["privacy"] = {"pii_masking": value}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("privacy.pii_masking" in e for e in errors) is not valid

    def test_validate_configuration_checks_retention_days(self):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["privacy"] = {"retention": {"conversations_days": 365, "audit_days": 0}}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("privacy.retention.audit_days" in e for e in errors)
        assert not any("conversations_days" in e for e in errors)

    def test_validate_configuration_accepts_embedding_provider_startup_warmup(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["embedding_provider"]["warmup_on_startup"] = True
        valid_config["embedding_providers"] = {
            "routing": {
                "provider": "huggingface",
                "model": "BAAI/bge-m3",
                "tool_name": "routing_embeddings",
                "warmup_on_startup": True,
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_embedding_provider_startup_warmup(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["embedding_provider"]["warmup_on_startup"] = "yes"
        invalid_config["embedding_providers"] = {
            "routing": {
                "provider": "huggingface",
                "model": "BAAI/bge-m3",
                "tool_name": "routing_embeddings",
                "warmup_on_startup": "yes",
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("embedding_provider.warmup_on_startup" in e for e in errors)
        assert any("embedding_providers.routing.warmup_on_startup" in e for e in errors)

    def test_validate_configuration_accepts_prompt_attachment_policy_values(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["prompts"]["prompt_list"][0]["attachment_mode"] = "native_plus_extracted"
        valid_config["prompts"]["prompt_list"][0]["attachment_parser_provider"] = "basic"
        valid_config["prompts"]["prompt_list"][0]["attachment_fallback"] = "extract"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_accepts_prompt_llm_request_options(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["prompts"]["prompt_list"][0]["llm_request_options"] = {
            "reasoning_effort": "high",
            "store": False,
            "text_verbosity": "medium",
            "prompt_version": "2",
            "prompt_variant": "baseline",
            "telemetry_enabled": True,
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_accepts_prompt_runtime_provider(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["prompts"]["prompt_list"][0]["runtime_policy"] = {
            "role": "operations",
            "queue_tier": "default",
            "runtime_provider": "openai_agents",
            "runtime_config": {"environment": {"type": "openai_hosted"}},
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_prompt_runtime_provider(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["runtime_policy"] = {
            "runtime_provider": "openrouter",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("runtime_policy.runtime_provider" in e for e in errors)

    def test_validate_configuration_rejects_non_object_prompt_runtime_config(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["runtime_policy"] = {
            "runtime_config": "openai_hosted",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("runtime_policy.runtime_config" in e for e in errors)

    def test_validate_configuration_accepts_braintrust_telemetry(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["telemetry"] = {
            "enabled": True,
            "provider": "braintrust",
            "braintrust": {
                "project": "acme-prod",
                "api_key": "BRAINTRUST_API_KEY",
                "api_url": "https://api.braintrust.dev",
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_telemetry_provider(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["telemetry"] = {
            "enabled": True,
            "provider": "langfuse",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.telemetry.provider" in e for e in errors)

    def test_get_llm_telemetry_config_returns_dict(self):
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = {
            **copy.deepcopy(MOCK_VALID_CONFIG),
            "llm": {
                **copy.deepcopy(MOCK_VALID_CONFIG["llm"]),
                "telemetry": {
                    "enabled": True,
                    "provider": "braintrust",
                    "braintrust": {
                        "project": "acme-prod",
                        "api_key": "BRAINTRUST_API_KEY",
                    },
                },
            },
        }

        telemetry_config = self.service.get_llm_telemetry_config(self.COMPANY_NAME)

        assert telemetry_config == {
            "enabled": True,
            "provider": "braintrust",
            "braintrust": {
                "project": "acme-prod",
                "api_key": "BRAINTRUST_API_KEY",
            },
        }

    def test_validate_configuration_accepts_prompt_tool_policy(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["prompts"]["prompt_list"][0]["tool_policy"] = {
            "mode": "explicit",
            "tool_names": ["iat_sql_query", "crm_lookup"],
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_prompt_reasoning_effort(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["llm_request_options"] = {
            "reasoning_effort": "ultra",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("reasoning_effort" in e for e in errors)

    def test_validate_configuration_allows_explicit_tool_policy_without_tools(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["tool_policy"] = {
            "mode": "explicit",
            "tool_names": [],
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert not any("tool_policy.tool_names" in e for e in errors)

    def test_validate_configuration_rejects_invalid_prompt_attachment_mode(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["attachment_mode"] = "native_all_the_way"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("attachment_mode" in e for e in errors)

    def test_validate_configuration_rejects_prompt_attachment_mode_auto(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["attachment_mode"] = "auto"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("attachment_mode" in e for e in errors)

    def test_validate_configuration_rejects_invalid_prompt_attachment_parser_provider(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0]["attachment_parser_provider"] = "ancient_magic"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("attachment_parser_provider" in e for e in errors)

    def test_validate_configuration_accepts_llm_default_attachment_policy(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["default_attachment_mode"] = "native_plus_extracted"
        valid_config["llm"]["default_attachment_fallback"] = "extract"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_accepts_llm_default_reasoning_effort(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["reasoning_effort"] = "high"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_llm_default_attachment_policy(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["default_attachment_mode"] = "invalid_mode"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.default_attachment_mode" in e for e in errors)

    def test_validate_configuration_rejects_invalid_llm_default_reasoning_effort(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["reasoning_effort"] = "ultra"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.reasoning_effort" in e for e in errors)

    def test_get_llm_request_defaults_returns_reasoning_effort(self):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["llm"]["reasoning_effort"] = "xhigh"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config

        defaults = self.service.get_llm_request_defaults(self.COMPANY_NAME)

        assert defaults == {
            "text": {},
            "reasoning": {"effort": "xhigh"},
        }

    def test_validate_configuration_accepts_openai_compatible_provider_metadata(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["available_models"].append({
            "id": "llama-3.3-70b-instruct",
            "label": "Llama 3.3 70B",
            "description": "Open source model",
            "provider": "openai_compatible",
        })
        valid_config["llm"]["provider_api_keys"]["openai_compatible"] = "OSS_API_KEY"
        valid_config["llm"]["providers"] = {
            "openai_compatible": {
                "base_url": "https://oss.example.com/v1"
            }
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_openai_compatible_without_base_url(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["available_models"].append({
            "id": "llama-3.3-70b-instruct",
            "label": "Llama 3.3 70B",
            "description": "Open source model",
            "provider": "openai_compatible",
        })
        invalid_config["llm"]["provider_api_keys"]["openai_compatible"] = "OSS_API_KEY"
        invalid_config["llm"]["providers"] = {
            "openai_compatible": {}
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.providers.openai_compatible" in e for e in errors)

    def test_validate_configuration_accepts_openrouter_provider_metadata(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
        })
        valid_config["llm"]["provider_api_keys"]["openrouter"] = "OPENROUTER_API_KEY"
        valid_config["llm"]["openrouter"] = {
            "base_url": "https://openrouter.ai/api/v1",
            "http_referer": "https://example.com/iatoolkit",
            "x_title": "IAToolkit",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_accepts_cloudflare_gateway_config(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["gateway"] = {
            "enabled": True,
            "vendor": "cloudflare",
            "mode": "provider_native",
            "gateway_id": "primary-gateway",
            "account_id_secret_ref": "CLOUDFLARE_ACCOUNT_ID",
            "authenticated_gateway": True,
            "cloudflare_api_token_secret_ref": "CLOUDFLARE_API_TOKEN",
            "credential_mode": "provider_key_in_request",
            "providers": {
                "anthropic": {
                    "enabled": True,
                    "credential_mode": "cloudflare_managed",
                }
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_defaults_cloudflare_gateway_mode_to_provider_native(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["gateway"] = {
            "enabled": True,
            "vendor": "cloudflare",
            "gateway_id": "primary-gateway",
            "account_id_secret_ref": "CLOUDFLARE_ACCOUNT_ID",
            "credential_mode": "provider_key_in_request",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_cloudflare_gateway_without_required_fields(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["gateway"] = {
            "enabled": True,
            "vendor": "cloudflare",
            "mode": "provider_native",
            "providers": {
                "unsupported-provider": {
                    "enabled": True,
                }
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)

        assert any("llm.gateway.gateway_id" in e for e in errors)
        assert any("llm.gateway.account_id" in e for e in errors)
        assert any("llm.gateway.providers.unsupported-provider" in e for e in errors)

    def test_validate_configuration_accepts_openrouter_gateway_override(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["gateway"] = {
            "enabled": True,
            "vendor": "cloudflare",
            "mode": "provider_native",
            "gateway_id": "primary-gateway",
            "account_id_secret_ref": "CLOUDFLARE_ACCOUNT_ID",
            "authenticated_gateway": True,
            "cloudflare_api_token_secret_ref": "CLOUDFLARE_API_TOKEN",
            "credential_mode": "provider_key_in_request",
            "providers": {
                "openrouter": {
                    "enabled": True,
                    "credential_mode": "cloudflare_managed",
                }
            },
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_accepts_openrouter_model_routing_config(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
            "config": {
                "routing": {
                    "order": ["openai"],
                    "allow_fallbacks": False,
                    "require_parameters": True,
                    "data_collection": "deny",
                    "sort": "latency",
                }
            },
        })
        valid_config["llm"]["provider_api_keys"]["openrouter"] = "OPENROUTER_API_KEY"
        valid_config["llm"]["openrouter"] = {
            "base_url": "https://openrouter.ai/api/v1",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_openrouter_without_base_url(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
        })
        invalid_config["llm"]["provider_api_keys"]["openrouter"] = "OPENROUTER_API_KEY"
        invalid_config["llm"]["openrouter"] = {}

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.openrouter" in e for e in errors)

    def test_validate_configuration_rejects_invalid_openrouter_model_routing_config(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
            "config": {
                "routing": {
                    "order": "openai",
                    "allow_fallbacks": "no",
                    "data_collection": "maybe",
                    "sort": "cheapest",
                }
            },
        })
        invalid_config["llm"]["provider_api_keys"]["openrouter"] = "OPENROUTER_API_KEY"
        invalid_config["llm"]["openrouter"] = {
            "base_url": "https://openrouter.ai/api/v1",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.available_models[1].config.routing.order" in e for e in errors)
        assert any("llm.available_models[1].config.routing.allow_fallbacks" in e for e in errors)
        assert any("llm.available_models[1].config.routing.data_collection" in e for e in errors)
        assert any("llm.available_models[1].config.routing.sort" in e for e in errors)

    def test_validate_configuration_rejects_legacy_openrouter_provider_key(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
            "config": {
                "openrouter_provider": {
                    "order": ["openai"],
                    "allow_fallbacks": False,
                }
            },
        })
        invalid_config["llm"]["provider_api_keys"]["openrouter"] = "OPENROUTER_API_KEY"
        invalid_config["llm"]["openrouter"] = {
            "base_url": "https://openrouter.ai/api/v1",
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.available_models[1].config.openrouter_provider" in e for e in errors)
        assert any("Use 'config.routing' instead" in e for e in errors)

    def test_get_llm_model_config_returns_provider_metadata(self):
        self.service._loaded_configs[self.COMPANY_NAME] = copy.deepcopy(MOCK_VALID_CONFIG)
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["available_models"].append({
            "id": "llama-3.3-70b-instruct",
            "label": "Llama 3.3 70B",
            "description": "Open source model",
            "provider": "openai_compatible",
        })
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["providers"] = {
            "openai_compatible": {
                "base_url": "https://oss.example.com/v1"
            }
        }

        model_config = self.service.get_llm_model_config(self.COMPANY_NAME, "llama-3.3-70b-instruct")
        provider_config = self.service.get_llm_provider_config(self.COMPANY_NAME, "openai_compatible")

        assert model_config["provider"] == "openai_compatible"
        assert provider_config["base_url"] == "https://oss.example.com/v1"

    def test_get_llm_provider_config_reads_direct_openrouter_block(self):
        self.service._loaded_configs[self.COMPANY_NAME] = copy.deepcopy(MOCK_VALID_CONFIG)
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
        })
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["openrouter"] = {
            "base_url": "https://openrouter.ai/api/v1",
            "http_referer": "https://example.com/iatoolkit",
            "x_title": "IAToolkit",
        }

        model_config = self.service.get_llm_model_config(self.COMPANY_NAME, "openai/gpt-5.2")
        provider_config = self.service.get_llm_provider_config(self.COMPANY_NAME, "openrouter")

        assert model_config["provider"] == "openrouter"
        assert provider_config["base_url"] == "https://openrouter.ai/api/v1"
        assert provider_config["http_referer"] == "https://example.com/iatoolkit"

    def test_validate_configuration_says_how_to_use_deepseek(self):
        config = copy.deepcopy(MOCK_VALID_CONFIG)
        config["llm"]["available_models"] = [{"id": "deepseek-v4-pro", "label": "x", "provider": "deepseek"}]
        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = config

        errors = self.service.validate_configuration(self.COMPANY_NAME)

        assert any("'deepseek/deepseek-v4-pro' with provider 'openrouter'" in error for error in errors)

    def test_get_llm_gateway_config_merges_provider_overrides(self):
        self.service._loaded_configs[self.COMPANY_NAME] = copy.deepcopy(MOCK_VALID_CONFIG)
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["gateway"] = {
            "enabled": True,
            "vendor": "cloudflare",
            "mode": "provider_native",
            "gateway_id": "primary-gateway",
            "account_id_secret_ref": "CLOUDFLARE_ACCOUNT_ID",
            "credential_mode": "provider_key_in_request",
            "providers": {
                "anthropic": {
                    "credential_mode": "cloudflare_managed",
                }
            },
        }

        default_gateway_config = self.service.get_llm_gateway_config(self.COMPANY_NAME)
        anthropic_gateway_config = self.service.get_llm_gateway_config(self.COMPANY_NAME, "anthropic")

        assert default_gateway_config["credential_mode"] == "provider_key_in_request"
        assert "providers" not in default_gateway_config
        assert anthropic_gateway_config["credential_mode"] == "cloudflare_managed"
        assert anthropic_gateway_config["gateway_id"] == "primary-gateway"
        assert anthropic_gateway_config["mode"] == "provider_native"

    def test_get_llm_model_config_preserves_openrouter_model_routing_config(self):
        self.service._loaded_configs[self.COMPANY_NAME] = copy.deepcopy(MOCK_VALID_CONFIG)
        self.service._loaded_configs[self.COMPANY_NAME]["llm"]["available_models"].append({
            "id": "openai/gpt-5.2",
            "label": "GPT-5.2 via OpenRouter",
            "description": "OpenRouter model",
            "provider": "openrouter",
            "config": {
                "routing": {
                    "order": ["openai"],
                    "allow_fallbacks": False,
                    "require_parameters": True,
                }
            },
        })

        model_config = self.service.get_llm_model_config(self.COMPANY_NAME, "openai/gpt-5.2")

        assert model_config["config"]["routing"] == {
            "order": ["openai"],
            "allow_fallbacks": False,
            "require_parameters": True,
        }

    def test_validate_configuration_rejects_llm_default_attachment_mode_auto(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["llm"]["default_attachment_mode"] = "auto"

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("llm.default_attachment_mode" in e for e in errors)

    def test_validate_configuration_with_errors(self):
        """
        GIVEN an invalid configuration file
        WHEN validate_configuration is called
        THEN it should return a list of validation errors.
        """
        # Arrange
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        del invalid_config['name'] # Remove required field

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        # Act
        errors = self.service.validate_configuration(self.COMPANY_NAME)

        # Assert
        assert len(errors) > 0
        assert any("Missing required key: 'name'" in e for e in errors)

    def test_validate_configuration_accepts_collection_object_format(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["knowledge_base"]["parsing_provider"] = "auto"
        valid_config["knowledge_base"]["collections"] = [
            {"name": "contracts", "parser_provider": "docling"},
            "legacy_collection",
        ]

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_invalid_collection_parser_provider(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["knowledge_base"]["collections"] = [
            {"name": "contracts", "parser_provider": "unsupported_provider"},
        ]

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("knowledge_base.collections[0].parser_provider" in e for e in errors)

    def test_validate_configuration_accepts_web_search_section(self):
        valid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        valid_config["web_search"] = {
            "enabled": True,
            "provider": "brave",
            "max_results": 5,
            "timeout_ms": 10000,
            "providers": {
                "brave": {
                    "api_base_url": "https://api.search.brave.com/res/v1/web/search",
                    "secret_ref": "BRAVE_SEARCH_API_KEY",
                }
            }
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = valid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert errors == []

    def test_validate_configuration_rejects_web_search_missing_secret_ref(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["web_search"] = {
            "enabled": True,
            "provider": "brave",
            "providers": {
                "brave": {
                    "api_base_url": "https://api.search.brave.com/res/v1/web/search",
                }
            }
        }

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert any("web_search.providers.brave.secret_ref" in e for e in errors)

    def test_validate_configuration_allows_visible_prompt_without_category(self):
        invalid_config = copy.deepcopy(MOCK_VALID_CONFIG)
        invalid_config["prompts"]["prompt_list"][0].pop("category", None)

        self.mock_asset_repo.exists.return_value = True
        self.mock_asset_repo.read_text.return_value = "yaml"
        self.mock_utility.load_yaml_from_string.return_value = invalid_config

        errors = self.service.validate_configuration(self.COMPANY_NAME)
        assert all("Missing required key: 'category'" not in e for e in errors)


class TestConfigurationServiceTenantNameGuard:
    """The tenant name arrives from the URL, so it is attacker-controlled.

    A scanner walking a wordlist of leaked-secret filenames (.env.json, .env.backup1, ...)
    reaches the configuration service through the language before_request hook, which runs
    on every request regardless of authentication. Each probe used to log a warning about a
    missing company.yaml and leave an entry in the config cache keyed by its own input.
    """

    def _service(self):
        return ConfigurationService(
            utility=Mock(spec=Utility),
            llm_query_repo=Mock(spec=LLMQueryRepo),
            profile_repo=Mock(spec=ProfileRepo),
            asset_repo=Mock(spec=AssetRepository),
            secret_provider=Mock(spec=SecretProvider),
            model_registry=ModelRegistry(),
        )

    @pytest.mark.parametrize("short_name", ["neuroscope", "maxxa", "mois_analytics", "polo-maitencillo", " Neuroscope "])
    def test_real_tenant_names_are_accepted(self, short_name):
        assert ConfigurationService._is_well_formed_company_short_name(short_name) is True

    @pytest.mark.parametrize(
        "short_name",
        [".env.json", ".env.backup1", ".env", "../etc/passwd", "", None, "a" * 64, "has space"],
    )
    def test_names_a_tenant_could_never_have_are_rejected(self, short_name):
        assert ConfigurationService._is_well_formed_company_short_name(short_name) is False

    def test_a_malformed_name_never_reaches_the_asset_repository(self):
        # The asset lookup is the expensive part and, on a database-backed installation,
        # a query per probe.
        service = self._service()

        config = service._load_and_merge_configs(".env.backup1")

        service.asset_repo.exists.assert_not_called()
        assert config["id"] == ".env.backup1"

    def test_a_real_tenant_without_configuration_still_warns(self, caplog):
        # The warning is worth keeping for an actual tenant: that one is a misconfiguration
        # someone has to fix, not noise from the internet.
        service = self._service()
        service.asset_repo.exists.return_value = False

        with caplog.at_level(logging.WARNING):
            service._load_and_merge_configs("neuroscope")

        assert any("neuroscope" in record.message for record in caplog.records)


def test_model_descriptors_take_the_catalogue_capabilities():
    service = ConfigurationService(
        utility=Mock(spec=Utility),
        llm_query_repo=Mock(spec=LLMQueryRepo),
        profile_repo=Mock(spec=ProfileRepo),
        asset_repo=Mock(spec=AssetRepository),
        secret_provider=Mock(spec=SecretProvider),
        model_registry=ModelRegistry(),
    )

    reasoning = service._build_llm_model_descriptor({
        "id": "gpt-5", "provider": "openai",
        "capabilities": {"supported_parameters": ["reasoning", "verbosity"], "input_modalities": ["text"]},
    })
    plain = service._build_llm_model_descriptor({
        "id": "gpt-4.1", "provider": "openai",
        "capabilities": {"supported_parameters": ["tools"], "input_modalities": ["text"]},
    })
    unknown = service._build_llm_model_descriptor({"id": "gpt-4.1", "provider": "openai"})

    # What the chat's model selector reads to show the reasoning control.
    assert reasoning["supports_reasoning_effort"] is True
    assert plain["supports_reasoning_effort"] is False
    assert unknown["supports_reasoning_effort"] is True
