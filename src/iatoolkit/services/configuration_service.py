# iatoolkit/services/configuration_service.py
# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit

from iatoolkit.repositories.models import Company
from iatoolkit.common.interfaces.asset_storage import AssetRepository, AssetType
from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.common.model_registry import ModelRegistry, direct_deepseek_error
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.common.util import Utility
from iatoolkit.services.structured_output_service import StructuredOutputService
from injector import inject
import logging
import os
import re
from urllib.parse import urlparse


class ConfigurationService:
    """
    Orchestrates the configuration of a Company by reading its YAML files
    and using the BaseCompany's protected methods to register settings.
    """

    @inject
    def __init__(self,
                 asset_repo: AssetRepository,
                 llm_query_repo: LLMQueryRepo,
                 profile_repo: ProfileRepo,
                 utility: Utility,
                 secret_provider: SecretProvider,
                 model_registry: ModelRegistry):
        self.asset_repo = asset_repo
        self.llm_query_repo = llm_query_repo
        self.profile_repo = profile_repo
        self.utility = utility
        self.secret_provider = secret_provider
        self.model_registry = model_registry
        self._loaded_configs = {}   # cache for store loaded configurations

    def _ensure_config_loaded(self, company_short_name: str):
        """
        Checks if the configuration for a company is in the cache.
        If not, it loads it from files and stores it.
        """
        if company_short_name not in self._loaded_configs:
            self._loaded_configs[company_short_name] = self._load_and_merge_configs(company_short_name)

    @staticmethod
    def _normalize_model_entry(model_entry) -> dict:
        if isinstance(model_entry, dict):
            return dict(model_entry)
        model_id = str(model_entry or "").strip()
        if not model_id:
            return {}
        return {"id": model_id}

    @staticmethod
    def _validate_openrouter_provider_preferences(add_error, section: str, provider_cfg) -> None:
        if not isinstance(provider_cfg, dict):
            add_error(section, "Must be a dictionary.")
            return

        for list_key in ("order", "only", "ignore"):
            if list_key not in provider_cfg:
                continue
            raw_value = provider_cfg.get(list_key)
            if not isinstance(raw_value, list) or any(not isinstance(item, str) or not item.strip() for item in raw_value):
                add_error(f"{section}.{list_key}", "Must be a list of non-empty strings.")

        for bool_key in ("allow_fallbacks", "require_parameters", "zdr"):
            if bool_key in provider_cfg and not isinstance(provider_cfg.get(bool_key), bool):
                add_error(f"{section}.{bool_key}", "Must be a boolean.")

        if "data_collection" in provider_cfg:
            data_collection = str(provider_cfg.get("data_collection") or "").strip().lower()
            if data_collection not in {"allow", "deny"}:
                add_error(f"{section}.data_collection", "Must be 'allow' or 'deny'.")

        if "sort" in provider_cfg:
            sort_value = provider_cfg.get("sort")
            if isinstance(sort_value, str):
                if sort_value.strip().lower() not in {"price", "throughput", "latency"}:
                    add_error(
                        f"{section}.sort",
                        "Must be one of: ['latency', 'price', 'throughput'], or a dictionary."
                    )
            elif isinstance(sort_value, dict):
                sort_by = str(sort_value.get("by") or "").strip().lower()
                if sort_by and sort_by not in {"price", "throughput", "latency"}:
                    add_error(f"{section}.sort.by", "Must be one of: ['latency', 'price', 'throughput'].")
                partition = sort_value.get("partition")
                if partition is not None and str(partition).strip().lower() not in {"provider", "model", "none"}:
                    add_error(f"{section}.sort.partition", "Must be one of: ['model', 'none', 'provider'].")
            else:
                add_error(
                    f"{section}.sort",
                    "Must be one of: ['latency', 'price', 'throughput'], or a dictionary."
                )

    @staticmethod
    def _validate_llm_gateway_entry(
        add_error,
        section: str,
        gateway_cfg,
        *,
        allow_providers: bool,
        require_complete_config: bool,
    ) -> None:
        if not isinstance(gateway_cfg, dict):
            add_error(section, "Must be a dictionary.")
            return

        allowed_gateway_providers = {"openai", "anthropic", "gemini", "openrouter"}
        allowed_gateway_modes = {"provider_native"}
        allowed_gateway_vendors = {"cloudflare"}
        allowed_credential_modes = {"provider_key_in_request", "cloudflare_managed"}
        secret_ref_keys = (
            "account_id",
            "account_id_secret_ref",
            "account_id_env",
            "cloudflare_api_token_secret_ref",
            "cloudflare_api_token_env",
        )

        enabled = gateway_cfg.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            add_error(f"{section}.enabled", "Must be a boolean.")

        vendor = gateway_cfg.get("vendor")
        normalized_vendor = ""
        if vendor is not None:
            if not isinstance(vendor, str) or not vendor.strip():
                add_error(f"{section}.vendor", "Must be a non-empty string.")
            else:
                normalized_vendor = vendor.strip().lower()
                if normalized_vendor not in allowed_gateway_vendors:
                    add_error(
                        f"{section}.vendor",
                        f"Unsupported vendor '{normalized_vendor}'. Must be one of: {sorted(allowed_gateway_vendors)}.",
                    )

        mode = gateway_cfg.get("mode")
        normalized_mode = "provider_native"
        if mode is not None:
            if not isinstance(mode, str) or not mode.strip():
                add_error(f"{section}.mode", "Must be a non-empty string.")
                normalized_mode = ""
            else:
                normalized_mode = mode.strip().lower()
                if normalized_mode not in allowed_gateway_modes:
                    add_error(
                        f"{section}.mode",
                        f"Unsupported value '{normalized_mode}'. Must be one of: {sorted(allowed_gateway_modes)}.",
                    )

        gateway_id = gateway_cfg.get("gateway_id")
        if gateway_id is not None and (not isinstance(gateway_id, str) or not gateway_id.strip()):
            add_error(f"{section}.gateway_id", "Must be a non-empty string.")

        byok_alias = gateway_cfg.get("byok_alias")
        if byok_alias is not None and (not isinstance(byok_alias, str) or not byok_alias.strip()):
            add_error(f"{section}.byok_alias", "Must be a non-empty string.")

        authenticated_gateway = gateway_cfg.get("authenticated_gateway")
        if authenticated_gateway is not None and not isinstance(authenticated_gateway, bool):
            add_error(f"{section}.authenticated_gateway", "Must be a boolean.")

        credential_mode = gateway_cfg.get("credential_mode")
        if credential_mode is not None:
            if not isinstance(credential_mode, str) or not credential_mode.strip():
                add_error(f"{section}.credential_mode", "Must be a non-empty string.")
            elif credential_mode.strip().lower() not in allowed_credential_modes:
                add_error(
                    f"{section}.credential_mode",
                    "Unsupported value. Must be 'provider_key_in_request' or 'cloudflare_managed'.",
                )

        if allow_providers:
            providers_cfg = gateway_cfg.get("providers")
            if providers_cfg is not None and not isinstance(providers_cfg, dict):
                add_error(f"{section}.providers", "Must be a dictionary.")
            elif isinstance(providers_cfg, dict):
                for provider_name, provider_gateway_cfg in providers_cfg.items():
                    normalized_provider_name = str(provider_name or "").strip().lower()
                    if normalized_provider_name not in allowed_gateway_providers:
                        add_error(
                            f"{section}.providers.{provider_name}",
                            (
                                f"Unsupported provider '{normalized_provider_name}'. "
                                f"Must be one of: {sorted(allowed_gateway_providers)}."
                            ),
                        )
                        continue
                    ConfigurationService._validate_llm_gateway_entry(
                        add_error,
                        f"{section}.providers.{normalized_provider_name}",
                        provider_gateway_cfg,
                        allow_providers=False,
                        require_complete_config=False,
                    )
        elif "providers" in gateway_cfg:
            add_error(f"{section}.providers", "Nested provider overrides are not supported here.")

        is_enabled = gateway_cfg.get("enabled") is True
        if require_complete_config and is_enabled and not normalized_vendor:
            add_error(f"{section}.vendor", "Missing required key: 'vendor'.")
        if require_complete_config and is_enabled and not str(gateway_cfg.get("gateway_id") or "").strip():
            add_error(f"{section}.gateway_id", "Missing required key: 'gateway_id'.")
        if require_complete_config and is_enabled and not any(
            str(gateway_cfg.get(key) or "").strip() for key in secret_ref_keys[:3]
        ):
            add_error(
                f"{section}.account_id",
                "One of 'account_id', 'account_id_secret_ref', or 'account_id_env' is required when enabled.",
            )
        if is_enabled and gateway_cfg.get("authenticated_gateway") is True:
            if not any(str(gateway_cfg.get(key) or "").strip() for key in secret_ref_keys[3:]):
                add_error(
                    f"{section}.cloudflare_api_token_secret_ref",
                    (
                        "One of 'cloudflare_api_token_secret_ref' or 'cloudflare_api_token_env' "
                        "is required when 'authenticated_gateway' is true."
                    ),
                )

    def load_configuration(self, company_short_name: str):
        """
        Main entry point for configuring a company instance.
        This method is invoked by the dispatcher for each registered company.
        And for the configurator, for editing the configuration of a company.
        """
        logging.info(f"⚙️  Starting configuration for company '{company_short_name}'...")

        # 1. Load the main configuration file and supplementary content files
        config = self._load_and_merge_configs(company_short_name)
        if config:
            # 2. create/update company in database
            self._register_company_database(config)

            # 3. Register tools
            self._register_tools(company_short_name, config)

            # 4. Register prompt categories and prompts
            self._register_prompts(company_short_name, config)

            # 5. Register Knowledge base information
            self._register_knowledge_base(company_short_name, config)

        # Keep runtime cache aligned with the latest loaded configuration.
        self._loaded_configs[company_short_name] = config or {}

        # Final step: validate the configuration against platform
        errors = self._validate_configuration(company_short_name, config)

        logging.info(f"✅ Company '{company_short_name}' configured successfully.")
        return config, errors

    def invalidate_configuration_cache(self, company_short_name: str):
        self._loaded_configs.pop(company_short_name, None)

    def get_configuration(self, company_short_name: str, content_key: str):
        """
        Public method to provide a specific section of a company's configuration.
        It uses a cache to avoid reading files from disk on every call.
        """
        self._ensure_config_loaded(company_short_name)
        return self._loaded_configs[company_short_name].get(content_key)

    def update_configuration_key(self, company_short_name: str, key: str, value) -> tuple[dict, list[str]]:
        """
        Updates a specific key in the company's configuration file, validates the result,
        and saves it to the asset repository if valid.

        Args:
            company_short_name: The company identifier.
            key: The configuration key to update (supports dot notation, e.g., 'llm.model').
            value: The new value for the key.

        Returns:
            A tuple containing the updated configuration dict and a list of error strings (if any).
        """
        # 1. Load raw config from file (to avoid working with merged supplementary files if possible,
        # but for simplicity we load the main yaml structure)
        main_config_filename = "company.yaml"

        if not self.asset_repo.exists(company_short_name, AssetType.CONFIG, main_config_filename):
            raise FileNotFoundError(f"Configuration file not found for {company_short_name}")

        yaml_content = self.asset_repo.read_text(company_short_name, AssetType.CONFIG, main_config_filename)
        config = self.utility.load_yaml_from_string(yaml_content) or {}

        # 2. Update the key in the dictionary
        self._set_nested_value(config, key, value)

        # 3. Validate the new configuration structure
        errors = self._validate_configuration(company_short_name, config)

        if errors:
            logging.warning(f"Configuration update failed validation: {errors}")
            return config, errors

        # 4. Save back to repository
        # Assuming Utility has a method to dump YAML. If not, standard yaml library would be needed.
        # For this example, we assume self.utility.dump_yaml_to_string exists.
        new_yaml_content = self.utility.dump_yaml_to_string(config)
        self.asset_repo.write_text(company_short_name, AssetType.CONFIG, main_config_filename, new_yaml_content)

        # 5. Invalidate cache so next reads get the new version
        if company_short_name in self._loaded_configs:
            del self._loaded_configs[company_short_name]

        return config, []

    def remove_configuration_key(self, company_short_name: str, key: str) -> tuple[dict, list[str]]:
        """
        Removes a key (dot notation) from company.yaml, so a setting that went back
        to its default leaves no empty section behind. A missing key is not an error.
        """
        main_config_filename = "company.yaml"
        if not self.asset_repo.exists(company_short_name, AssetType.CONFIG, main_config_filename):
            raise FileNotFoundError(f"Configuration file not found for {company_short_name}")

        yaml_content = self.asset_repo.read_text(company_short_name, AssetType.CONFIG, main_config_filename)
        config = self.utility.load_yaml_from_string(yaml_content) or {}

        *parents, last = key.split('.')
        current = config
        for part in parents:
            current = current.get(part) if isinstance(current, dict) else None
        if not isinstance(current, dict) or last not in current:
            return config, []
        current.pop(last)

        errors = self._validate_configuration(company_short_name, config)
        if errors:
            logging.warning(f"Configuration update failed validation: {errors}")
            return config, errors

        self.asset_repo.write_text(company_short_name, AssetType.CONFIG, main_config_filename,
                                   self.utility.dump_yaml_to_string(config))
        if company_short_name in self._loaded_configs:
            del self._loaded_configs[company_short_name]
        return config, []

    def add_configuration_key(self, company_short_name: str, parent_key: str, key: str, value) -> tuple[dict, list[str]]:
        """
        Adds a new key-value pair under a specific parent key in the configuration.

        Args:
            company_short_name: The company identifier.
            parent_key: The parent configuration key under which to add the new key (e.g., 'llm').
            key: The new key name to add.
            value: The value for the new key.

        Returns:
            A tuple containing the updated configuration dict and a list of error strings (if any).
        """
        # 1. Load raw config from file
        main_config_filename = "company.yaml"

        if not self.asset_repo.exists(company_short_name, AssetType.CONFIG, main_config_filename):
            raise FileNotFoundError(f"Configuration file not found for {company_short_name}")

        yaml_content = self.asset_repo.read_text(company_short_name, AssetType.CONFIG, main_config_filename)
        config = self.utility.load_yaml_from_string(yaml_content) or {}

        # 2. Construct full path and set the value
        # If parent_key is provided, we append the new key to it (e.g., 'llm.new_setting')
        full_path = f"{parent_key}.{key}" if parent_key else key
        self._set_nested_value(config, full_path, value)

        # 3. Validate the new configuration structure
        errors = self._validate_configuration(company_short_name, config)

        if errors:
            logging.warning(f"Configuration add failed validation: {errors}")
            return config, errors

        # 4. Save back to repository
        new_yaml_content = self.utility.dump_yaml_to_string(config)
        self.asset_repo.write_text(company_short_name, AssetType.CONFIG, main_config_filename, new_yaml_content)

        # 5. Invalidate cache
        if company_short_name in self._loaded_configs:
            del self._loaded_configs[company_short_name]

        return config, []

    def validate_configuration(self, company_short_name: str) -> list[str]:
        """
        Public method to trigger validation of the current configuration.
        """
        config = self._load_and_merge_configs(company_short_name)
        return self._validate_configuration(company_short_name, config)

    def _register_company_database(self, config: dict) -> Company:
        # register the company in the database: create_or_update logic
        if not config:
            return None

        # create or update the company in database
        company_obj = Company(short_name=config.get('id'),
                              name=config.get('name'),
                              parameters=config.get('parameters', {}))
        company = self.profile_repo.create_company(company_obj)

        # save company object with the configuration
        config['company'] = company

        return company

    def register_data_sources(self,
                              company_short_name: str,
                              config: dict = None):
        """
        Resolves runtime SQL registrations from the SQL source catalog table.

        Public method: Can be called externally after initialization (e.g. by Enterprise)
        to re-register sources once new factories (like 'bridge') are available.
        """

        # If config is not provided, try to load it from cache
        if config is None:
            self._ensure_config_loaded(company_short_name)
            config = self._loaded_configs.get(company_short_name)

        if not config:
            return

        from iatoolkit import current_iatoolkit
        from iatoolkit.services.sql_source_service import SqlSourceService
        sql_source_service = current_iatoolkit().get_injector().get(SqlSourceService)

        result = sql_source_service.refresh_runtime(company_short_name)
        logging.debug(
            "🛢️ Runtime SQL sources refreshed for '%s': registered=%s skipped=%s",
            company_short_name,
            result.get("registered", 0),
            result.get("skipped", 0),
        )

    def _sync_sql_sources(self, company_short_name: str, config: dict):
        from iatoolkit import current_iatoolkit
        from iatoolkit.services.sql_source_service import SqlSourceService
        sql_source_service = current_iatoolkit().get_injector().get(SqlSourceService)

        data_sources = config.get('data_sources', {}) if isinstance(config, dict) else {}
        sql_sources = data_sources.get('sql', []) if isinstance(data_sources, dict) else []
        sync_result = sql_source_service.sync_from_yaml(company_short_name, sql_sources)
        logging.debug(
            "🧩 SQL source sync for '%s': upserted=%s deleted=%s skipped=%s",
            company_short_name,
            sync_result.get("upserted", 0),
            sync_result.get("deleted", 0),
            sync_result.get("skipped", 0),
        )

    def _register_tools(self, company_short_name: str, config: dict):
        """creates in the database each tool defined in the YAML."""
        # Lazy import and resolve ToolService locally
        from iatoolkit import current_iatoolkit
        from iatoolkit.services.tool_service import ToolService
        tool_service = current_iatoolkit().get_injector().get(ToolService)

        tools_config = config.get('tools', [])
        tool_service.sync_company_tools(company_short_name, tools_config)

    def _register_prompts(self, company_short_name: str, config: dict):
        """
         Delegates prompt synchronization to PromptService.
         """
        # Lazy import to avoid circular dependency
        from iatoolkit import current_iatoolkit
        from iatoolkit.services.prompt_service import PromptService
        prompt_service = current_iatoolkit().get_injector().get(PromptService)

        prompt_list, categories_config = self._get_prompt_config(config)
        prompt_service.sync_company_prompts(
            company_short_name=company_short_name,
            prompt_list=prompt_list,
            categories_config=categories_config,
        )

    def _register_knowledge_base(self, company_short_name: str, config: dict):
        # Lazy import to avoid circular dependency
        from iatoolkit import current_iatoolkit
        from iatoolkit.services.knowledge_base_service import KnowledgeBaseService

        if not current_iatoolkit().is_community:
            return

        knowledge_base = current_iatoolkit().get_injector().get(KnowledgeBaseService)

        kb_config = config.get('knowledge_base', {})
        categories_config = kb_config.get('collections', [])

        # sync collection types in database
        knowledge_base.sync_collection_types(company_short_name, categories_config)

    def _validate_configuration(self, company_short_name: str, config: dict):
        """
        Validates the structure and consistency of the company.yaml configuration.
        It checks for required keys, valid values, and existence of related files.
        Raises IAToolkitException if any validation error is found.
        """
        errors = []

        # Helper to collect errors
        def add_error(section, message):
            errors.append(f"[{section}] {message}")

        if not config:
            add_error("General", "Configuration file missing or with errors, check the application logs.")
            return errors

        # 1. Top-level keys
        if not config.get("id"):
            add_error("General", "Missing required key: 'id'")
        elif config["id"] != company_short_name:
            add_error("General",
                      f"'id' ({config['id']}) does not match the company short name ('{company_short_name}').")
        if not config.get("name"):
            add_error("General", "Missing required key: 'name'")

        mcp_config = config.get("mcp")
        if mcp_config is not None:
            if not isinstance(mcp_config, dict):
                add_error("mcp", "Must be a dictionary.")
            else:
                self._validate_mcp_url_config(mcp_config, add_error)

        # Masking of pii columns in SQL results (BL-034, R11).
        privacy_config = config.get("privacy")
        if privacy_config is not None:
            if not isinstance(privacy_config, dict):
                add_error("privacy", "Must be a dictionary.")
            else:
                from iatoolkit.services.pii_masking_service import MODES as PII_MASKING_MODES, normalize_mode
                if normalize_mode(privacy_config.get("pii_masking")) is None:
                    add_error("privacy.pii_masking", f"Must be one of: {list(PII_MASKING_MODES)}.")
                # Retention of personal data (BL-034, R9).
                from iatoolkit.services.privacy.retention_service import parse_retention
                for retention_error in parse_retention(privacy_config)[1]:
                    section, _, message = retention_error.partition(": ")
                    add_error(section, message)

        # The model the tenant picked for each system agent (see SystemAgentRunner).
        system_agents = config.get("system_agents")
        if system_agents is not None:
            if not isinstance(system_agents, dict):
                add_error("system_agents", "Must be a dictionary of agent keys.")
            else:
                for agent_key, agent_config in system_agents.items():
                    if not isinstance(agent_config, dict):
                        add_error(f"system_agents.{agent_key}", "Must be a dictionary.")
                    elif agent_config.get("model") is not None and not isinstance(agent_config.get("model"), str):
                        add_error(f"system_agents.{agent_key}.model", "Must be a single model name.")

        # Memoria's settings: which document types do not feed its wiki (BL-014).
        memory_config = config.get("memory")
        if memory_config is not None:
            if not isinstance(memory_config, dict):
                add_error("memory", "Must be a dictionary.")
            else:
                excluded = memory_config.get("excluded_document_types")
                if excluded is not None and (
                        not isinstance(excluded, list) or not all(isinstance(value, str) for value in excluded)):
                    add_error("memory.excluded_document_types", "Must be a list of document types.")

        # 2. LLM section
        if not isinstance(config.get("llm"), dict):
            add_error("llm", "Missing or invalid 'llm' section.")
        else:
            if not config.get("llm", {}).get("model"):
                add_error("llm", "Missing required key: 'model'")
            elif not isinstance(config.get("llm", {}).get("model"), str):
                # 'model' names the one model that answers when nothing else
                # picks one. A list here reads as valid YAML and travels all the
                # way to the provider SDK, where it surfaces as
                # "'list' object has no attribute 'lower'" — a config mistake
                # wearing a runtime error's clothes.
                add_error(
                    "llm.model",
                    "Must be a single model name. To offer several, list them under 'available_models'.",
                )
            if not config.get("llm", {}).get("provider_api_keys"):
                add_error("llm", "Missing required key: 'provider_api_keys'")
            allowed_reasoning_efforts = {"minimal", "low", "medium", "high", "xhigh"}
            supported_llm_providers = {
                "openai",
                "gemini",
                "xai",
                "anthropic",
                "openai_compatible",
                "openrouter",
            }
            llm_defaults_mode = str(config.get("llm", {}).get("default_attachment_mode", "extracted_only")).strip().lower()
            llm_defaults_fallback = str(config.get("llm", {}).get("default_attachment_fallback", "extract")).strip().lower()
            allowed_attachment_modes = {"extracted_only", "native_only", "native_plus_extracted"}
            allowed_attachment_fallbacks = {"extract", "fail"}
            if llm_defaults_mode not in allowed_attachment_modes:
                add_error(
                    "llm.default_attachment_mode",
                    f"Unsupported value '{llm_defaults_mode}'. Must be one of: {sorted(allowed_attachment_modes)}."
                )
            if llm_defaults_fallback not in allowed_attachment_fallbacks:
                add_error(
                    "llm.default_attachment_fallback",
                    f"Unsupported value '{llm_defaults_fallback}'. Must be one of: {sorted(allowed_attachment_fallbacks)}."
                )
            if "reasoning_effort" in config.get("llm", {}):
                llm_reasoning_effort = str(config.get("llm", {}).get("reasoning_effort") or "").strip().lower()
                if llm_reasoning_effort not in allowed_reasoning_efforts:
                    add_error(
                        "llm.reasoning_effort",
                        f"Unsupported value '{llm_reasoning_effort}'. Must be one of: {sorted(allowed_reasoning_efforts)}."
                    )

            llm_available_models = config.get("llm", {}).get("available_models") or []
            openai_compatible_in_use = False
            openrouter_in_use = False
            for index, model_entry in enumerate(llm_available_models):
                normalized_model = self._normalize_model_entry(model_entry)
                provider = str(normalized_model.get("provider") or "").strip().lower()
                model_specific_config = normalized_model.get("config")
                if provider == "deepseek":
                    add_error(f"llm.available_models[{index}].provider", direct_deepseek_error(normalized_model.get("id")))
                elif provider and provider not in supported_llm_providers:
                    add_error(
                        f"llm.available_models[{index}].provider",
                        f"Unsupported provider '{provider}'. Must be one of: {sorted(supported_llm_providers)}."
                    )
                if model_specific_config is not None and not isinstance(model_specific_config, dict):
                    add_error(f"llm.available_models[{index}].config", "Must be a dictionary.")
                if provider == "openai_compatible":
                    openai_compatible_in_use = True
                if provider == "openrouter":
                    openrouter_in_use = True
                    if isinstance(model_specific_config, dict):
                        if "routing" in model_specific_config:
                            self._validate_openrouter_provider_preferences(
                                add_error,
                                f"llm.available_models[{index}].config.routing",
                                model_specific_config.get("routing"),
                            )
                        if "openrouter_provider" in model_specific_config:
                            add_error(
                                f"llm.available_models[{index}].config.openrouter_provider",
                                "Unsupported key. Use 'config.routing' instead.",
                            )
                elif isinstance(model_specific_config, dict) and (
                    "routing" in model_specific_config or "openrouter_provider" in model_specific_config
                ):
                    if "routing" in model_specific_config:
                        add_error(
                            f"llm.available_models[{index}].config.routing",
                            "Only supported when the model provider is 'openrouter'.",
                        )
                    if "openrouter_provider" in model_specific_config:
                        add_error(
                            f"llm.available_models[{index}].config.openrouter_provider",
                            "Unsupported key. Use 'config.routing' instead.",
                        )

            # Decision models (BL-008): an optional data policy sent as OpenRouter's
            # `provider` routing object, and the endpoint path. Absent means no
            # restriction and the default path.
            decisions_cfg = config.get("llm", {}).get("decisions")
            if decisions_cfg is not None:
                if not isinstance(decisions_cfg, dict):
                    add_error("llm.decisions", "Must be a dictionary.")
                else:
                    if decisions_cfg.get("provider") is not None and not isinstance(decisions_cfg.get("provider"), dict):
                        add_error("llm.decisions.provider", "Must be a dictionary (e.g. {zdr: true}).")
                    raw_max_images = decisions_cfg.get("max_images")
                    if raw_max_images is not None and (
                        isinstance(raw_max_images, bool) or not isinstance(raw_max_images, int)
                        or not 1 <= raw_max_images <= 20
                    ):
                        add_error("llm.decisions.max_images", "Must be an integer between 1 and 20.")
                    raw_path = decisions_cfg.get("path")
                    if raw_path is not None and (not isinstance(raw_path, str) or not raw_path.strip().startswith("/")):
                        add_error("llm.decisions.path", "Must be a path starting with '/'.")

            providers_cfg = config.get("llm", {}).get("providers")
            if providers_cfg is not None and not isinstance(providers_cfg, dict):
                add_error("llm.providers", "Must be a dictionary.")
            else:
                providers_cfg = providers_cfg or {}

            if openai_compatible_in_use:
                provider_cfg = providers_cfg.get("openai_compatible")
                if not isinstance(provider_cfg, dict):
                    add_error(
                        "llm.providers.openai_compatible",
                        "Provider configuration is required and must be a dictionary.",
                    )
                else:
                    has_base_url = any(
                        str(provider_cfg.get(key) or "").strip()
                        for key in ("base_url", "base_url_env", "base_url_secret_ref")
                    )
                    if not has_base_url:
                        add_error(
                            "llm.providers.openai_compatible",
                            "One of 'base_url', 'base_url_env', or 'base_url_secret_ref' is required.",
                        )
                    raw_base_url = str(provider_cfg.get("base_url") or "").strip()
                    if raw_base_url:
                        parsed = urlparse(raw_base_url)
                        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                            add_error(
                                "llm.providers.openai_compatible.base_url",
                                "Must be an absolute HTTP or HTTPS URL.",
                            )

            if openrouter_in_use:
                provider_cfg = config.get("llm", {}).get("openrouter")
                if not isinstance(provider_cfg, dict):
                    add_error(
                        "llm.openrouter",
                        "Provider configuration is required and must be a dictionary.",
                    )
                else:
                    has_base_url = any(
                        str(provider_cfg.get(key) or "").strip()
                        for key in ("base_url", "base_url_env", "base_url_secret_ref")
                    )
                    if not has_base_url:
                        add_error(
                            "llm.openrouter",
                            "One of 'base_url', 'base_url_env', or 'base_url_secret_ref' is required.",
                        )

                    raw_base_url = str(provider_cfg.get("base_url") or "").strip()
                    if raw_base_url:
                        parsed = urlparse(raw_base_url)
                        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                            add_error(
                                "llm.openrouter.base_url",
                                "Must be an absolute HTTP or HTTPS URL.",
                            )

                    raw_http_referer = provider_cfg.get("http_referer")
                    if raw_http_referer is not None:
                        if not isinstance(raw_http_referer, str) or not raw_http_referer.strip():
                            add_error("llm.openrouter.http_referer", "Must be a non-empty string.")
                        else:
                            parsed = urlparse(raw_http_referer.strip())
                            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                                add_error(
                                    "llm.openrouter.http_referer",
                                    "Must be an absolute HTTP or HTTPS URL.",
                                )

                    raw_x_title = provider_cfg.get("x_title")
                    if raw_x_title is not None and (not isinstance(raw_x_title, str) or not raw_x_title.strip()):
                        add_error("llm.openrouter.x_title", "Must be a non-empty string.")

            telemetry_cfg = config.get("llm", {}).get("telemetry")
            if telemetry_cfg is not None:
                if not isinstance(telemetry_cfg, dict):
                    add_error("llm.telemetry", "Must be a dictionary.")
                else:
                    telemetry_enabled = telemetry_cfg.get("enabled", False)
                    if not isinstance(telemetry_enabled, bool):
                        add_error("llm.telemetry.enabled", "Must be a boolean.")

                    telemetry_provider = telemetry_cfg.get("provider")
                    normalized_telemetry_provider = ""
                    if telemetry_provider is not None:
                        if not isinstance(telemetry_provider, str) or not telemetry_provider.strip():
                            add_error("llm.telemetry.provider", "Must be a non-empty string.")
                        else:
                            normalized_telemetry_provider = telemetry_provider.strip().lower()
                            if normalized_telemetry_provider not in {"braintrust"}:
                                add_error(
                                    "llm.telemetry.provider",
                                    "Unsupported provider. Must be 'braintrust'.",
                                )
                    elif telemetry_enabled:
                        add_error("llm.telemetry.provider", "Missing required key: 'provider'.")

                    if normalized_telemetry_provider == "braintrust":
                        braintrust_cfg = telemetry_cfg.get("braintrust")
                        if not isinstance(braintrust_cfg, dict):
                            add_error("llm.telemetry.braintrust", "Must be a dictionary.")
                        else:
                            if telemetry_enabled:
                                project = braintrust_cfg.get("project")
                                if not isinstance(project, str) or not project.strip():
                                    add_error("llm.telemetry.braintrust.project", "Must be a non-empty string.")

                                api_key = braintrust_cfg.get("api_key")
                                if not isinstance(api_key, str) or not api_key.strip():
                                    add_error("llm.telemetry.braintrust.api_key", "Must be a non-empty string.")

                            api_url = braintrust_cfg.get("api_url")
                            if api_url is not None:
                                if not isinstance(api_url, str) or not api_url.strip():
                                    add_error("llm.telemetry.braintrust.api_url", "Must be a non-empty string.")
                                else:
                                    parsed = urlparse(api_url.strip())
                                    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                                        add_error(
                                            "llm.telemetry.braintrust.api_url",
                                            "Must be an absolute HTTP or HTTPS URL.",
                                        )

            gateway_cfg = config.get("llm", {}).get("gateway")
            if gateway_cfg is not None:
                self._validate_llm_gateway_entry(
                    add_error,
                    "llm.gateway",
                    gateway_cfg,
                    allow_providers=True,
                    require_complete_config=True,
                )

        # 3. Embedding Provider
        if isinstance(config.get("embedding_provider"), dict):
            if not config.get("embedding_provider", {}).get("provider"):
                add_error("embedding_provider", "Missing required key: 'provider'")
            if not config.get("embedding_provider", {}).get("model"):
                add_error("embedding_provider", "Missing required key: 'model'")
            if (
                    "warmup_on_startup" in config.get("embedding_provider", {})
                    and not isinstance(config.get("embedding_provider", {}).get("warmup_on_startup"), bool)
            ):
                add_error("embedding_provider.warmup_on_startup", "Must be a boolean.")

        embedding_providers_cfg = config.get("embedding_providers")
        if embedding_providers_cfg is not None:
            if not isinstance(embedding_providers_cfg, dict):
                add_error("embedding_providers", "Section must be a dictionary.")
            else:
                for provider_key, provider_cfg in embedding_providers_cfg.items():
                    if not isinstance(provider_cfg, dict):
                        add_error(f"embedding_providers.{provider_key}", "Provider configuration must be a dictionary.")
                        continue
                    if "warmup_on_startup" in provider_cfg and not isinstance(provider_cfg.get("warmup_on_startup"), bool):
                        add_error(f"embedding_providers.{provider_key}.warmup_on_startup", "Must be a boolean.")

        # 3b. Visual Embedding Provider (Optional)
        if config.get("visual_embedding_provider"):
            if not isinstance(config.get("visual_embedding_provider"), dict):
                add_error("visual_embedding_provider", "Section must be a dictionary.")
            else:
                provider = config.get("visual_embedding_provider", {}).get("provider")
                if not provider:
                    add_error("visual_embedding_provider", "Missing required key: 'provider'")
                if provider != 'custom_class' and not config.get("visual_embedding_provider", {}).get("model"):
                    add_error("visual_embedding_provider", "Missing required key: 'model'")

        # 4. Data Sources
        for i, source in enumerate(config.get("data_sources", {}).get("sql", [])):
            if not source.get("database"):
                add_error(f"data_sources.sql[{i}]", "Missing required key: 'database'")

            connection_type = source.get("connection_type")
            has_db_ref = bool(source.get("connection_string_secret_ref") or source.get("connection_string_env"))
            if connection_type == 'direct' and not has_db_ref:
                add_error(
                    f"data_sources.sql[{i}]",
                    "Missing required key: 'connection_string_secret_ref' (or legacy 'connection_string_env')"
                )
            elif connection_type == 'bridge' and not source.get("bridge_id"):
                add_error(f"data_sources.sql[{i}]", "Missing bridge_id'")

        # 5. Tools
        for i, tool in enumerate(config.get("tools", [])):
            function_name = tool.get("function_name")
            if not function_name:
                add_error(f"tools[{i}]", "Missing required key: 'function_name'")

            # check that function exist in dispatcher
            if not tool.get("description"):
                add_error(f"tools[{i}]", "Missing required key: 'description'")
            if not isinstance(tool.get("params"), dict):
                add_error(f"tools[{i}]", "'params' key must be a dictionary.")
            execution_config = tool.get("execution_config")
            if execution_config is not None:
                if not isinstance(execution_config, dict):
                    add_error(f"tools[{i}].execution_config", "Must be a dictionary.")
                else:
                    # side_effects drives evaluations; destructive / open_world / title
                    # feed the MCP tool annotations.
                    for flag in ("side_effects", "destructive", "open_world"):
                        if flag in execution_config and not isinstance(execution_config[flag], bool):
                            add_error(f"tools[{i}].execution_config.{flag}", "Must be true or false.")
                    if "title" in execution_config and not isinstance(execution_config["title"], str):
                        add_error(f"tools[{i}].execution_config.title", "Must be a string.")

        # 6. Prompts
        prompt_list, categories_config = self._get_prompt_config(config)

        category_set = set(categories_config)
        allowed_agent_roles = {
            "workspace_chat",
            "workspace_agent",
            "channels",
            "operations",
        }
        allowed_queue_tiers = {"default", "low"}
        allowed_runtime_providers = {"query_service", "openai_agents"}
        allowed_output_schema_modes = {"best_effort", "strict"}
        allowed_output_response_modes = {"chat_compatible", "structured_only"}
        allowed_attachment_modes = {"extracted_only", "native_only", "native_plus_extracted"}
        allowed_attachment_parser_providers = {"auto", "docling", "basic"}
        allowed_attachment_fallbacks = {"extract", "fail"}
        allowed_reasoning_efforts = {"minimal", "low", "medium", "high", "xhigh"}
        allowed_text_verbosity = {"low", "medium", "high"}
        default_llm_model = str(config.get("llm", {}).get("model") or "").strip()
        allowed_llm_models = set()
        if default_llm_model:
            allowed_llm_models.add(default_llm_model)
        for llm_model in config.get("llm", {}).get("available_models", []) or []:
            if isinstance(llm_model, dict):
                model_id = str(llm_model.get("id") or "").strip()
            else:
                model_id = str(llm_model or "").strip()
            if model_id:
                allowed_llm_models.add(model_id)
        for i, prompt in enumerate(prompt_list):
            prompt_name = prompt.get("name")
            if not prompt_name:
                add_error(f"prompts[{i}]", "Missing required key: 'name'")
            else:
                prompt_filename = f"{prompt_name}.prompt"
                if not self.asset_repo.exists(company_short_name, AssetType.PROMPT, prompt_filename):
                    add_error(f"prompts/{prompt_name}:", f"Prompt file not found: {prompt_filename}")

                prompt_description = prompt.get("description")
                if not prompt_description:
                    add_error(f"prompts[{i}]", "Missing required key: 'description'")

            prompt_cat = prompt.get("category")
            runtime_policy = prompt.get("runtime_policy") or {}
            if not isinstance(runtime_policy, dict):
                add_error(f"prompts[{i}].runtime_policy", "Must be a dictionary.")
                continue

            agent_role = str(runtime_policy.get("role", "") or "").strip().lower()
            if agent_role and agent_role not in allowed_agent_roles:
                add_error(
                    f"prompts[{i}].runtime_policy.role",
                    f"Unsupported runtime_policy.role '{agent_role}'. Must be one of: {sorted(allowed_agent_roles)}.",
                )
                continue

            queue_tier = str(runtime_policy.get("queue_tier", "") or "").strip().lower()
            if queue_tier and queue_tier not in allowed_queue_tiers:
                add_error(
                    f"prompts[{i}].runtime_policy.queue_tier",
                    f"Unsupported runtime_policy.queue_tier '{queue_tier}'. Must be one of: {sorted(allowed_queue_tiers)}.",
                )
                continue

            runtime_provider = str(runtime_policy.get("runtime_provider", "") or "").strip().lower()
            if runtime_provider and runtime_provider not in allowed_runtime_providers:
                add_error(
                    f"prompts[{i}].runtime_policy.runtime_provider",
                    "Unsupported runtime_policy.runtime_provider "
                    f"'{runtime_provider}'. Must be one of: {sorted(allowed_runtime_providers)}.",
                )
                continue

            runtime_config = runtime_policy.get("runtime_config")
            if runtime_config is not None and not isinstance(runtime_config, dict):
                add_error(f"prompts[{i}].runtime_policy.runtime_config", "Must be a dictionary.")
                continue

            if prompt_cat and prompt_cat not in category_set:
                add_error(f"prompts[{i}]", f"Category '{prompt_cat}' is not defined in 'prompt_categories'.")

            schema_mode = str(prompt.get("output_schema_mode", "best_effort")).strip().lower()
            if schema_mode not in allowed_output_schema_modes:
                add_error(
                    f"prompts[{i}]",
                    f"Unsupported output_schema_mode '{schema_mode}'. Must be one of: {sorted(allowed_output_schema_modes)}."
                )

            response_mode = str(prompt.get("output_response_mode", "chat_compatible")).strip().lower()
            if response_mode not in allowed_output_response_modes:
                add_error(
                    f"prompts[{i}]",
                    f"Unsupported output_response_mode '{response_mode}'. Must be one of: {sorted(allowed_output_response_modes)}."
                )

            attachment_mode = str(prompt.get("attachment_mode", "extracted_only")).strip().lower()
            if attachment_mode not in allowed_attachment_modes:
                add_error(
                    f"prompts[{i}]",
                    f"Unsupported attachment_mode '{attachment_mode}'. Must be one of: {sorted(allowed_attachment_modes)}."
                )

            attachment_fallback = str(prompt.get("attachment_fallback", "extract")).strip().lower()
            if attachment_fallback not in allowed_attachment_fallbacks:
                add_error(
                    f"prompts[{i}]",
                    f"Unsupported attachment_fallback '{attachment_fallback}'. Must be one of: {sorted(allowed_attachment_fallbacks)}."
                )

            attachment_parser_provider = str(prompt.get("attachment_parser_provider", "auto")).strip().lower()
            if attachment_parser_provider not in allowed_attachment_parser_providers:
                add_error(
                    f"prompts[{i}]",
                    f"Unsupported attachment_parser_provider '{attachment_parser_provider}'. Must be one of: {sorted(allowed_attachment_parser_providers)}."
                )

            prompt_llm_model = str(prompt.get("llm_model") or "").strip()
            if prompt_llm_model:
                if not allowed_llm_models:
                    add_error(
                        f"prompts[{i}]",
                        "llm_model is set but no company LLM models are configured.",
                    )
                elif prompt_llm_model not in allowed_llm_models:
                    add_error(
                        f"prompts[{i}]",
                        f"Unsupported llm_model '{prompt_llm_model}'. Must be one of: {sorted(allowed_llm_models)}."
                    )

            llm_request_options = prompt.get("llm_request_options")
            if llm_request_options is not None:
                if not isinstance(llm_request_options, dict):
                    add_error(f"prompts[{i}].llm_request_options", "Must be an object.")
                else:
                    allowed_option_keys = {
                        "reasoning_effort",
                        "store",
                        "text_verbosity",
                        "prompt_version",
                        "prompt_variant",
                        "telemetry_enabled",
                    }
                    unknown_option_keys = sorted(
                        key for key in llm_request_options.keys() if key not in allowed_option_keys
                    )
                    if unknown_option_keys:
                        add_error(
                            f"prompts[{i}].llm_request_options",
                            f"Unsupported keys: {unknown_option_keys}.",
                        )

                    reasoning_effort = str(llm_request_options.get("reasoning_effort") or "").strip().lower()
                    if reasoning_effort and reasoning_effort not in allowed_reasoning_efforts:
                        add_error(
                            f"prompts[{i}].llm_request_options.reasoning_effort",
                            f"Unsupported value '{reasoning_effort}'. Must be one of: {sorted(allowed_reasoning_efforts)}.",
                        )

                    if "store" in llm_request_options and not isinstance(llm_request_options.get("store"), bool):
                        add_error(
                            f"prompts[{i}].llm_request_options.store",
                            "Must be a boolean.",
                        )

                    text_verbosity = str(llm_request_options.get("text_verbosity") or "").strip().lower()
                    if text_verbosity and text_verbosity not in allowed_text_verbosity:
                        add_error(
                            f"prompts[{i}].llm_request_options.text_verbosity",
                            f"Unsupported value '{text_verbosity}'. Must be one of: {sorted(allowed_text_verbosity)}.",
                        )

                    if "prompt_version" in llm_request_options:
                        prompt_version = str(llm_request_options.get("prompt_version") or "").strip()
                        if not prompt_version:
                            add_error(
                                f"prompts[{i}].llm_request_options.prompt_version",
                                "Must be a non-empty string.",
                            )

                    if "prompt_variant" in llm_request_options:
                        prompt_variant = str(llm_request_options.get("prompt_variant") or "").strip()
                        if not prompt_variant:
                            add_error(
                                f"prompts[{i}].llm_request_options.prompt_variant",
                                "Must be a non-empty string.",
                            )

                    if "telemetry_enabled" in llm_request_options and not isinstance(
                        llm_request_options.get("telemetry_enabled"),
                        bool,
                    ):
                        add_error(
                            f"prompts[{i}].llm_request_options.telemetry_enabled",
                            "Must be a boolean.",
                        )

            tool_policy = prompt.get("tool_policy")
            if tool_policy is not None:
                if not isinstance(tool_policy, dict):
                    add_error(f"prompts[{i}].tool_policy", "Must be an object.")
                else:
                    allowed_tool_policy_keys = {"mode", "tool_names"}
                    unknown_tool_policy_keys = sorted(
                        key for key in tool_policy.keys() if key not in allowed_tool_policy_keys
                    )
                    if unknown_tool_policy_keys:
                        add_error(
                            f"prompts[{i}].tool_policy",
                            f"Unsupported keys: {unknown_tool_policy_keys}.",
                        )

                    tool_policy_mode = str(tool_policy.get("mode") or "inherit").strip().lower()
                    if tool_policy_mode not in {"inherit", "explicit"}:
                        add_error(
                            f"prompts[{i}].tool_policy.mode",
                            "Unsupported value "
                            f"'{tool_policy_mode}'. Must be one of: {sorted(['explicit', 'inherit'])}.",
                        )

                    tool_names = tool_policy.get("tool_names", [])
                    if tool_names is None:
                        tool_names = []
                    if not isinstance(tool_names, list):
                        add_error(f"prompts[{i}].tool_policy.tool_names", "Must be a list.")
                    else:
                        normalized_tool_names = []
                        for tool_name_index, tool_name in enumerate(tool_names):
                            if not isinstance(tool_name, str) or not tool_name.strip():
                                add_error(
                                    f"prompts[{i}].tool_policy.tool_names[{tool_name_index}]",
                                    "Must be a non-empty string.",
                                )
                            else:
                                normalized_tool_names.append(tool_name.strip())

            output_schema = prompt.get("output_schema")
            if output_schema is not None:
                if not isinstance(output_schema, dict):
                    add_error(f"prompts[{i}]", "'output_schema' must be an object.")
                else:
                    try:
                        StructuredOutputService.normalize_schema(output_schema)
                    except Exception as schema_error:
                        add_error(f"prompts[{i}]", f"Invalid output_schema: {schema_error}")

        # 7. User Feedback
        feedback_config = config.get("parameters", {}).get("user_feedback", {})
        if feedback_config.get("channel") == "email" and not feedback_config.get("destination"):
            add_error("parameters.user_feedback", "When channel is 'email', a 'destination' is required.")

        # 8. Knowledge Base
        kb_config = config.get("knowledge_base", {})
        if kb_config and not isinstance(kb_config, dict):
            add_error("knowledge_base", "Section must be a dictionary.")
        elif kb_config:
            search_mode = kb_config.get("search_mode")
            if search_mode is not None and str(search_mode).strip().lower() not in {"vector", "hybrid"}:
                add_error("knowledge_base.search_mode", "Must be 'vector' or 'hybrid'.")

            parsing_provider = kb_config.get("parsing_provider")
            allowed_parsing_providers = {"auto", "docling", "basic"}
            if parsing_provider is not None:
                if not isinstance(parsing_provider, str):
                    add_error("knowledge_base.parsing_provider", "Must be a string.")
                elif parsing_provider.strip().lower() not in allowed_parsing_providers:
                    add_error("knowledge_base.parsing_provider",
                              f"Unsupported provider '{parsing_provider}'. Must be one of: {sorted(allowed_parsing_providers)}")

            collections_config = kb_config.get("collections", [])
            if collections_config is not None:
                if not isinstance(collections_config, list):
                    add_error("knowledge_base.collections", "Must be a list.")
                else:
                    for i, item in enumerate(collections_config):
                        if isinstance(item, str):
                            if not item.strip():
                                add_error(f"knowledge_base.collections[{i}]", "Collection name cannot be empty.")
                        elif isinstance(item, dict):
                            name = item.get("name")
                            if not isinstance(name, str) or not name.strip():
                                add_error(f"knowledge_base.collections[{i}].name",
                                          "Missing required key: 'name' (non-empty string).")
                            parser_provider = item.get("parser_provider")
                            if parser_provider is not None:
                                if not isinstance(parser_provider, str):
                                    add_error(f"knowledge_base.collections[{i}].parser_provider",
                                              "Must be a string if provided.")
                                elif parser_provider.strip().lower() not in allowed_parsing_providers:
                                    add_error(f"knowledge_base.collections[{i}].parser_provider",
                                              f"Unsupported provider '{parser_provider}'. Must be one of: {sorted(allowed_parsing_providers)}")
                        else:
                            add_error(f"knowledge_base.collections[{i}]",
                                      "Each collection must be a string or an object with keys like {name, parser_provider}.")

            docling_config = kb_config.get("docling")
            if docling_config is not None:
                if not isinstance(docling_config, dict):
                    add_error("knowledge_base.docling", "Must be a dictionary.")

            metadata_search_fields = kb_config.get("metadata_search_fields")
            if metadata_search_fields is not None:
                if not isinstance(metadata_search_fields, list):
                    add_error("knowledge_base.metadata_search_fields", "Must be a list.")
                else:
                    for i, item in enumerate(metadata_search_fields):
                        if isinstance(item, str):
                            if not item.strip():
                                add_error(
                                    f"knowledge_base.metadata_search_fields[{i}]",
                                    "Metadata field name cannot be empty."
                                )
                        elif isinstance(item, dict):
                            key = item.get("key")
                            if not isinstance(key, str) or not key.strip():
                                add_error(
                                    f"knowledge_base.metadata_search_fields[{i}].key",
                                    "Missing required key: 'key' (non-empty string)."
                                )
                            label = item.get("label")
                            if label is not None and (not isinstance(label, str) or not label.strip()):
                                add_error(
                                    f"knowledge_base.metadata_search_fields[{i}].label",
                                    "Must be a non-empty string if provided."
                                )
                            match = item.get("match")
                            if match is not None:
                                if not isinstance(match, str):
                                    add_error(
                                        f"knowledge_base.metadata_search_fields[{i}].match",
                                        "Must be a string if provided."
                                    )
                                elif match.strip().lower() not in {"exact", "contains"}:
                                    add_error(
                                        f"knowledge_base.metadata_search_fields[{i}].match",
                                        "Must be one of: ['contains', 'exact']."
                                    )
                        else:
                            add_error(
                                f"knowledge_base.metadata_search_fields[{i}]",
                                "Each metadata search field must be a string or an object with keys like {key, label, match}."
                            )

            prod_connector = kb_config.get("connectors", {}).get("production", {})
            if prod_connector.get("type") == "s3":
                for key in ["bucket", "prefix"]:
                    if not prod_connector.get(key):
                        add_error("knowledge_base.connectors.production", f"S3 connector is missing '{key}'.")

                has_access_key = bool(
                    prod_connector.get("aws_access_key_id_secret_ref") or prod_connector.get("aws_access_key_id_env")
                )
                has_secret_key = bool(
                    prod_connector.get("aws_secret_access_key_secret_ref") or prod_connector.get("aws_secret_access_key_env")
                )
                has_region = bool(
                    prod_connector.get("aws_region_secret_ref") or prod_connector.get("aws_region_env")
                )
                if not has_access_key:
                    add_error(
                        "knowledge_base.connectors.production",
                        "S3 connector is missing 'aws_access_key_id_secret_ref' (or legacy 'aws_access_key_id_env')."
                    )
                if not has_secret_key:
                    add_error(
                        "knowledge_base.connectors.production",
                        "S3 connector is missing 'aws_secret_access_key_secret_ref' (or legacy 'aws_secret_access_key_env')."
                    )
                if not has_region:
                    add_error(
                        "knowledge_base.connectors.production",
                        "S3 connector is missing 'aws_region_secret_ref' (or legacy 'aws_region_env')."
                    )

        # 9. Mail Provider
        mail_config = config.get("mail_provider", {})
        if mail_config:
            provider = mail_config.get("provider", "iatoolkit_mail")
            if provider not in ["iatoolkit_mail", "smtp"]:
                add_error(
                    "mail_provider",
                    f"Unsupported provider: '{provider}'. Must be 'iatoolkit_mail' or 'smtp'."
                )

        # 10. Storage Provider
        storage_config = config.get("storage_provider", {})
        if storage_config:
            provider = storage_config.get("provider")
            if not provider:
                add_error("storage_provider", "Missing required key: 'provider'")
            elif provider not in ["s3", "google_cloud_storage"]:
                add_error("storage_provider", f"Unsupported provider: '{provider}'. Must be 's3' or 'google_cloud_storage'.")

            if not storage_config.get("bucket"):
                add_error("storage_provider", "Missing required key: 'bucket'")

            # Validation for specific providers
            if provider == "s3":
                s3_conf = storage_config.get("s3", {})
                # Check for env var names, not values
                if not s3_conf:
                    add_error("storage_provider.s3", "Missing s3 configuration.")

            if provider == "google_cloud_storage":
                gcs_conf = storage_config.get("google_cloud_storage", {})
                if not gcs_conf.get("service_account_path"):
                    add_error("storage_provider.google_cloud_storage", "Missing 'service_account_path'")


        # 11. Help Files
        for key, filename in config.get("help_files", {}).items():
            if not filename:
                add_error(f"help_files.{key}", "Filename cannot be empty.")
                continue
            if not self.asset_repo.exists(company_short_name, AssetType.CONFIG, filename):
                add_error(f"help_files.{key}", f"Help file not found: {filename}")

        # 12. Web Search
        web_search = config.get("web_search")
        if web_search is not None:
            if not isinstance(web_search, dict):
                add_error("web_search", "Section must be a dictionary.")
            else:
                enabled = web_search.get("enabled", True)
                if not isinstance(enabled, bool):
                    add_error("web_search.enabled", "Must be a boolean.")

                provider = web_search.get("provider")
                normalized_provider = None
                if provider is not None:
                    if not isinstance(provider, str) or not provider.strip():
                        add_error("web_search.provider", "Must be a non-empty string.")
                    else:
                        normalized_provider = provider.strip().lower()
                        if normalized_provider not in {"brave"}:
                            add_error("web_search.provider", "Unsupported provider. Must be 'brave'.")
                elif enabled:
                    add_error("web_search.provider", "Missing required key: 'provider'.")

                max_results = web_search.get("max_results")
                if max_results is not None:
                    if not isinstance(max_results, int) or max_results <= 0 or max_results > 20:
                        add_error("web_search.max_results", "Must be an integer between 1 and 20.")

                timeout_ms = web_search.get("timeout_ms")
                if timeout_ms is not None:
                    if not isinstance(timeout_ms, int) or timeout_ms <= 0 or timeout_ms > 120000:
                        add_error("web_search.timeout_ms", "Must be an integer between 1 and 120000.")

                providers_cfg = web_search.get("providers")
                if providers_cfg is not None and not isinstance(providers_cfg, dict):
                    add_error("web_search.providers", "Must be a dictionary.")

                if normalized_provider:
                    provider_cfg = (providers_cfg or {}).get(normalized_provider)
                    if not isinstance(provider_cfg, dict):
                        add_error(f"web_search.providers.{normalized_provider}",
                                  "Provider configuration is required and must be a dictionary.")
                    elif normalized_provider == "brave":
                        secret_ref = provider_cfg.get("secret_ref")
                        if not isinstance(secret_ref, str) or not secret_ref.strip():
                            add_error("web_search.providers.brave.secret_ref",
                                      "Missing required key: 'secret_ref'.")

                        api_base_url = provider_cfg.get("api_base_url")
                        if api_base_url is not None:
                            if not isinstance(api_base_url, str) or not api_base_url.strip():
                                add_error("web_search.providers.brave.api_base_url",
                                          "Must be a non-empty string.")
                            else:
                                parsed = urlparse(api_base_url)
                                if parsed.scheme.lower() != "https" or not parsed.netloc:
                                    add_error("web_search.providers.brave.api_base_url",
                                              "Must be an absolute HTTPS URL.")


        # If any errors were found, log all messages and raise an exception
        if errors:
            error_summary = f"Configuration file '{company_short_name}/config/company.yaml' for '{company_short_name}' has validation errors:\n" + "\n".join(
                f" - {e}" for e in errors)
            logging.error(error_summary)

        return errors

    @staticmethod
    def _validate_mcp_url_config(mcp_config: dict, add_error) -> None:
        for key in ("server_url", "public_server_url", "public_url", "public_base_url", "base_url", "public_base"):
            if key not in mcp_config or mcp_config.get(key) in (None, ""):
                continue
            raw_url = str(mcp_config.get(key) or "").strip()
            if not raw_url:
                continue
            if any(ch.isspace() for ch in raw_url):
                add_error(f"mcp.{key}", "Whitespace is not allowed.")
                continue
            parsed = urlparse(raw_url)
            if parsed.scheme != "https" or not parsed.netloc:
                add_error(f"mcp.{key}", "URL must be absolute HTTPS.")


    def _set_nested_value(self, data: dict, key: str, value):
        """
        Helper to set a value in a nested dictionary or list using dot notation (e.g. 'llm.model', 'tools.0.name').
        Handles traversal through both dictionaries and lists.
        """
        keys = key.split('.')
        current = data

        # Traverse up to the parent of the target key
        for i, k in enumerate(keys[:-1]):
            if isinstance(current, dict):
                # If it's a dict, we can traverse or create the path
                current = current.setdefault(k, {})
            elif isinstance(current, list):
                # If it's a list, we MUST use an integer index
                try:
                    idx = int(k)
                    # Allow accessing existing index
                    current = current[idx]
                except (ValueError, IndexError) as e:
                    raise ValueError(
                        f"Invalid path: cannot access index '{k}' in list at '{'.'.join(keys[:i + 1])}'") from e
            else:
                raise ValueError(
                    f"Invalid path: '{k}' is not a container (got {type(current)}) at '{'.'.join(keys[:i + 1])}'")

        # Set the final value
        last_key = keys[-1]
        if isinstance(current, dict):
            current[last_key] = value
        elif isinstance(current, list):
            try:
                idx = int(last_key)
                # If index equals length, it means append
                if idx == len(current):
                    current.append(value)
                elif 0 <= idx < len(current):
                    current[idx] = value
                else:
                    raise IndexError(f"Index {idx} out of range for list of size {len(current)}")
            except (ValueError, IndexError) as e:
                raise ValueError(f"Invalid path: cannot assign to index '{last_key}' in list") from e
        else:
            raise ValueError(f"Cannot assign value to non-container type {type(current)} at '{key}'")

    def is_chat_streaming_enabled(self, company_short_name: str) -> bool:
        """Whether the chat web shows the turn live (BL-023). The IAToolkit standard:
        on unless company.yaml sets `parameters.chat_streaming: false`."""
        try:
            parameters = self.get_configuration(company_short_name, "parameters") or {}
        except Exception:
            return True
        if not isinstance(parameters, dict):
            return True
        return parameters.get("chat_streaming") is not False

    def is_chat_execution_receipt_enabled(self, company_short_name: str) -> bool:
        """Whether the chat shows, under an answer, what it did to get there (the
        execution receipt). The IAToolkit standard: on unless company.yaml sets
        `parameters.chat_execution_receipt: false`, for a company that does not
        want its users to see the tools' arguments (SQL included)."""
        return self._parameter_not_false(company_short_name, "chat_execution_receipt")

    def is_chat_execution_receipt_summary_enabled(self, company_short_name: str) -> bool:
        """Whether the receipt offers "Explain in words": a system agent tells in
        a few sentences what the steps did (BL-035, Fase 3), in the chat and in
        the admin's monitoring. On unless company.yaml sets
        `parameters.chat_execution_receipt_summary: false` (each explanation is
        a model call), and only with the receipt itself on."""
        if not self.is_chat_execution_receipt_enabled(company_short_name):
            return False
        return self._parameter_not_false(company_short_name, "chat_execution_receipt_summary")

    def _parameter_not_false(self, company_short_name: str, key: str) -> bool:
        """A switch that is on unless `parameters.<key>` is exactly false."""
        try:
            parameters = self.get_configuration(company_short_name, "parameters") or {}
        except Exception:
            return True
        if not isinstance(parameters, dict):
            return True
        return parameters.get(key) is not False

    def get_llm_configuration(self, company_short_name: str):
        """
        Convenience helper to obtain the 'llm' configuration block for a company.
        Kept separate from get_configuration() to avoid coupling tests that
        assert the number of calls to get_configuration().
        """
        default_llm_model = None
        available_llm_models = []
        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm")
        if llm_config:
            default_llm_model = llm_config.get("model")
            available_llm_models = self.get_llm_model_descriptors(company_short_name)

        # fallback: if no explicit list of models is provided, use the default model
        if not available_llm_models and default_llm_model:
            available_llm_models = [self._build_llm_model_descriptor({
                "id": default_llm_model,
                "label": default_llm_model,
                "description": "Modelo por defecto configurado para esta compañía."
            })]
        return default_llm_model, available_llm_models

    def _build_llm_model_descriptor(self, model_entry) -> dict:
        normalized = self._normalize_model_entry(model_entry)
        model_id = str(normalized.get("id") or "").strip()
        if not model_id:
            return {}

        provider = self.model_registry.normalize_provider(
            provider=normalized.get("provider"),
            model=model_id,
        )
        capabilities = self.model_registry.get_capabilities(
            model_id,
            provider=provider,
            capabilities=self.model_registry.catalog_capabilities(normalized),
        )
        descriptor = dict(normalized)
        descriptor["id"] = model_id
        descriptor["label"] = str(descriptor.get("label") or model_id).strip()
        descriptor["description"] = str(descriptor.get("description") or "").strip()
        descriptor["provider"] = provider
        descriptor.update(capabilities)
        return descriptor

    def get_llm_model_descriptors(self, company_short_name: str) -> list[dict]:
        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm") or {}
        raw_models = llm_config.get("available_models") or []
        descriptors = [
            self._build_llm_model_descriptor(model_entry)
            for model_entry in raw_models
        ]
        return [item for item in descriptors if item.get("id")]

    def get_llm_model_config(self, company_short_name: str, model_id: str | None) -> dict | None:
        candidate = str(model_id or "").strip()
        if not candidate:
            return None

        default_llm_model, available_llm_models = self.get_llm_configuration(company_short_name)
        for model_entry in available_llm_models or []:
            normalized = self._normalize_model_entry(model_entry)
            if str(normalized.get("id") or "").strip() == candidate:
                return normalized

        if str(default_llm_model or "").strip() == candidate:
            return {"id": candidate}

        return None

    def get_llm_provider_config(self, company_short_name: str, provider: str | None) -> dict:
        candidate = str(provider or "").strip()
        if not candidate:
            return {}

        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm") or {}
        direct_provider_cfg = llm_config.get(candidate)
        if isinstance(direct_provider_cfg, dict):
            return dict(direct_provider_cfg)

        providers_cfg = llm_config.get("providers")
        if not isinstance(providers_cfg, dict):
            return {}

        provider_cfg = providers_cfg.get(candidate)
        return dict(provider_cfg) if isinstance(provider_cfg, dict) else {}

    def get_llm_gateway_config(self, company_short_name: str, provider: str | None = None) -> dict:
        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm") or {}
        gateway_cfg = llm_config.get("gateway")
        if not isinstance(gateway_cfg, dict):
            return {}

        resolved_gateway_cfg = {
            key: value
            for key, value in gateway_cfg.items()
            if key != "providers"
        }

        candidate = str(provider or "").strip().lower()
        if not candidate:
            return dict(resolved_gateway_cfg)

        provider_overrides = gateway_cfg.get("providers")
        if not isinstance(provider_overrides, dict):
            return dict(resolved_gateway_cfg)

        provider_gateway_cfg = provider_overrides.get(candidate)
        if not isinstance(provider_gateway_cfg, dict):
            return dict(resolved_gateway_cfg)

        merged_gateway_cfg = dict(resolved_gateway_cfg)
        merged_gateway_cfg.update(provider_gateway_cfg)
        return merged_gateway_cfg

    def get_llm_telemetry_config(self, company_short_name: str) -> dict:
        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm") or {}
        telemetry_cfg = llm_config.get("telemetry")
        return dict(telemetry_cfg) if isinstance(telemetry_cfg, dict) else {}

    def get_llm_request_defaults(self, company_short_name: str, model_key: str | None = None) -> dict:
        _ = model_key
        self._ensure_config_loaded(company_short_name)
        llm_config = self._loaded_configs[company_short_name].get("llm") or {}
        defaults = {"text": {}, "reasoning": {}}

        reasoning_effort = str(llm_config.get("reasoning_effort") or "").strip().lower()
        if reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
            defaults["reasoning"]["effort"] = reasoning_effort

        return defaults


    def _load_and_merge_configs(self, company_short_name: str) -> dict:
        """
        Loads the main company.yaml and merges data from supplementary files
        specified in the 'content_files' section using AssetRepository.
        """
        main_config_filename = "company.yaml"

        # Requests carry the tenant in the URL, so anything on the internet can ask this
        # service to load a configuration for a name of its choosing. A scanner walking a
        # wordlist of leaked-secret filenames (.env.json, .env.backup1, ...) reached here
        # through the language before_request hook: every probe logged a warning about a
        # missing company.yaml and left an entry in _loaded_configs keyed by its own input.
        if not self._is_well_formed_company_short_name(company_short_name):
            logging.debug("Ignoring configuration request for malformed tenant name: %r", company_short_name)
            return self._minimal_configuration(company_short_name)

        # verify existence of the main configuration file
        if not self.asset_repo.exists(company_short_name, AssetType.CONFIG, main_config_filename):
            logging.warning(
                "Main configuration file not found for company '%s': %s",
                company_short_name,
                main_config_filename,
            )
            return self._minimal_configuration(company_short_name)

        # read text and parse
        yaml_content = self.asset_repo.read_text(company_short_name, AssetType.CONFIG, main_config_filename)
        config = self.utility.load_yaml_from_string(yaml_content)
        if not config:
            return {}

        # Load and merge supplementary content files (e.g., onboarding_cards)
        for key, filename in config.get('help_files', {}).items():
            if self.asset_repo.exists(company_short_name, AssetType.CONFIG, filename):
                supp_content = self.asset_repo.read_text(company_short_name, AssetType.CONFIG, filename)
                config[key] = self.utility.load_yaml_from_string(supp_content)
            else:
                logging.warning(f"⚠️  Warning: Content file not found: {filename}")
                config[key] = None

        return config

    #: A tenant short name as the platform issues them. Anything else is not a tenant that
    #: could exist, so it is rejected before it reaches the asset repository or the cache.
    COMPANY_SHORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

    @classmethod
    def _is_well_formed_company_short_name(cls, company_short_name) -> bool:
        # Normalized the way the platform itself normalizes a tenant before looking it up,
        # so a caller passing a name with padding or casing is not treated as hostile.
        normalized = str(company_short_name or "").strip().lower()
        return bool(cls.COMPANY_SHORT_NAME_RE.match(normalized))

    @staticmethod
    def _minimal_configuration(company_short_name: str) -> dict:
        """The smallest configuration that still lets IAToolkit boot.

        Solves a chicken/egg problem when migrating configuration from the filesystem to
        the database in an enterprise installation - see the create_assets CLI command.
        """
        return {
            'id': company_short_name,
            'name': company_short_name,
            'llm': {'model': 'gpt-5.2', 'provider_api_keys': {'openai': ''}},
            'data_sources': {'sql': []},
            'tools': [],
            'prompts': {'prompt_categories': [], 'prompt_list': []},
            'branding': {},
            'onboarding_cards': [],
            'help_content': {
                'example_questions': [],
                'data_sources': [],
                'best_practices': [],
                'capabilities': {'can_do': [], 'cannot_do': []},
            },
        }

    def _get_prompt_config(self, config):
        prompts_config = config.get('prompts', {})
        if isinstance(prompts_config, dict):
            prompt_list = prompts_config.get('prompt_list', [])
            categories_config = prompts_config.get('prompt_categories', [])
        else:
            prompt_list = config.get('prompts', [])
            categories_config = config.get('prompt_categories', [])

        return prompt_list, categories_config
