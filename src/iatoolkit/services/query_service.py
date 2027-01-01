# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from iatoolkit.services.llm_client_service import llmClient
from iatoolkit.services.chat_stream import ChatEventSink, TurnCancelled
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.tool_service import ToolService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.dispatcher_service import Dispatcher
from iatoolkit.services.user_session_context_service import UserSessionContextService
from iatoolkit.services.history_manager_service import HistoryManagerService
from iatoolkit.services.context_builder_service import ContextBuilderService
from iatoolkit.services.attachment_policy_service import AttachmentPolicyService
from iatoolkit.services.memory_lookup_policy_service import MemoryLookupPolicyService
from iatoolkit.services.telemetry_service import NoopTelemetryService
from iatoolkit.services.prompt_service import PromptService
from iatoolkit.services.structured_output_service import StructuredOutputService
from iatoolkit.common.model_registry import ModelRegistry
from iatoolkit.common.exceptions import IAToolkitException
from injector import inject
import logging
from typing import Optional, Callable
import time
import json
import re
from dataclasses import dataclass
from iatoolkit.common import access
from iatoolkit.common.decision_types import is_decision_model


@dataclass
class HistoryHandle:
    """Encapsulates the state needed to manage history for a single turn."""
    company_short_name: str
    user_identifier: str
    type: str
    model: str | None = None
    request_params: dict = None
    # The conversation whose history this turn uses (BL-001); None = the
    # person's single history, as before conversations.
    conversation_id: str | None = None


class _TurnStages:
    """Logs the stages of a turn once it is taking long, with the time since it started."""

    def __init__(self, company_short_name: str, prompt_name: str | None, task_id: int | None, threshold_ms: int):
        self.company_short_name = company_short_name
        self.prompt_name = prompt_name
        self.task_id = task_id
        self.threshold_ms = threshold_ms
        self.request_source: str | None = None
        self.started_at = time.time()

    def log(self, stage_name: str):
        elapsed_ms = int(round((time.time() - self.started_at) * 1000))
        if elapsed_ms < self.threshold_ms:
            return
        logging.debug(
            "llm_query stage company=%s prompt=%s stage=%s elapsed_ms=%s task_id=%s source=%s",
            self.company_short_name,
            self.prompt_name or "-",
            stage_name,
            elapsed_ms,
            self.task_id if self.task_id is not None else "-",
            self.request_source or "-",
        )


class QueryService:
    _tool_selector_hook: Callable | None = None
    SQL_TOOL_NAME = "iat_sql_query"
    DOCUMENT_SEARCH_TOOL_NAME = "iat_document_search"
    MEMORY_TOOL_NAMES = {"iat_memory_search", "iat_memory_get_page", "iat_memory_save"}
    _STAGE_LOG_THRESHOLD_MS = 250

    @inject
    def __init__(self,
                 dispatcher: Dispatcher,
                 tool_service: ToolService,
                 llm_client: llmClient,
                 profile_repo: ProfileRepo,
                 i18n_service: I18nService,
                 session_context: UserSessionContextService,
                 configuration_service: ConfigurationService,
                 history_manager: HistoryManagerService,
                 model_registry: ModelRegistry,
                 context_builder: ContextBuilderService,
                 attachment_policy_service: AttachmentPolicyService | None = None,
                 memory_lookup_policy_service: MemoryLookupPolicyService | None = None,
                 telemetry_service=None,
                 ):
        self.profile_repo = profile_repo
        self.tool_service = tool_service
        self.i18n_service = i18n_service
        self.dispatcher = dispatcher
        self.session_context = session_context
        self.configuration_service = configuration_service
        self.llm_client = llm_client
        self.history_manager = history_manager
        self.model_registry = model_registry
        self.context_builder = context_builder
        self.attachment_policy_service = attachment_policy_service
        self.memory_lookup_policy_service = memory_lookup_policy_service or MemoryLookupPolicyService()
        self._telemetry_service = telemetry_service

    @property
    def telemetry_service(self):
        if self._telemetry_service is None:
            try:
                from iatoolkit import current_iatoolkit
                from iatoolkit.services.telemetry_service import TelemetryService

                self._telemetry_service = current_iatoolkit().get_injector().get(TelemetryService)
            except Exception:
                self._telemetry_service = NoopTelemetryService()
        return self._telemetry_service

    @classmethod
    def register_tool_selector_hook(cls, hook: Callable | None):
        """Registers an optional hook that can reduce the tools list before LLM invocation."""
        cls._tool_selector_hook = hook

    @classmethod
    def clear_tool_selector_hook(cls):
        cls._tool_selector_hook = None

    def _select_tools_for_llm(self,
                              company_short_name: str,
                              company,
                              user_identifier: str,
                              question: str,
                              tools: list[dict]) -> list[dict]:
        """
        Optional enterprise hook to reduce candidate tools (top-k routing).
        Fallback behavior is always the full tool list for compatibility.
        """
        hook = type(self)._tool_selector_hook
        if not callable(hook):
            return tools

        try:
            selected_tools = hook(
                company_short_name=company_short_name,
                company=company,
                user_identifier=user_identifier,
                question=question,
                tools=tools,
            )
        except Exception:
            logging.exception(
                "Tool selector hook failed for company '%s'. Falling back to full tool list.",
                company_short_name,
            )
            return tools

        if not isinstance(selected_tools, list) or not selected_tools:
            return tools
        if any(not isinstance(item, dict) or not item.get("name") for item in selected_tools):
            return tools

        return selected_tools

    def _select_tools_for_llm_with_metrics(self,
                                           company_short_name: str,
                                           company,
                                           user_identifier: str,
                                           question: str,
                                           tools: list[dict]) -> tuple[list[dict], dict]:
        started_at = time.time()
        candidate_count = len(tools) if isinstance(tools, list) else 0
        metrics = {
            "candidate_count": candidate_count,
            "selected_count": candidate_count,
            "selection_mode": "all_tools",
            "fallback_reason": "hook_not_registered",
            "selector_latency_ms": 0,
        }

        def _finalize(selected_tools: list[dict], *, reason: str | None, mode: str = "all_tools", hook_metadata: dict | None = None):
            metrics["selected_count"] = len(selected_tools) if isinstance(selected_tools, list) else candidate_count
            metrics["selection_mode"] = mode
            metrics["fallback_reason"] = reason
            metrics["selector_latency_ms"] = max(0, int((time.time() - started_at) * 1000))
            if hook_metadata:
                metrics["hook_metadata"] = hook_metadata
            return selected_tools, metrics

        if not isinstance(tools, list) or not tools:
            return _finalize(tools or [], reason="no_tools")

        hook = type(self)._tool_selector_hook
        if not callable(hook):
            return _finalize(tools, reason="hook_not_registered")

        try:
            hook_response = hook(
                company_short_name=company_short_name,
                company=company,
                user_identifier=user_identifier,
                question=question,
                tools=tools,
            )
        except Exception:
            logging.exception(
                "Tool selector hook failed for company '%s'. Falling back to full tool list.",
                company_short_name,
            )
            return _finalize(tools, reason="hook_error")

        hook_metadata = None
        selected_tools = hook_response
        if isinstance(hook_response, dict):
            selected_tools = hook_response.get("tools")
            hook_metadata_candidate = hook_response.get("metadata")
            if isinstance(hook_metadata_candidate, dict):
                hook_metadata = hook_metadata_candidate

        if not isinstance(selected_tools, list):
            return _finalize(tools, reason="invalid_hook_response", hook_metadata=hook_metadata)
        if not selected_tools:
            return _finalize(tools, reason="empty_selection", hook_metadata=hook_metadata)
        if any(not isinstance(item, dict) or not item.get("name") for item in selected_tools):
            return _finalize(tools, reason="invalid_tool_schema", hook_metadata=hook_metadata)

        return _finalize(selected_tools, reason=None, mode="router_selected", hook_metadata=hook_metadata)

    def _resolve_model(self,
                       company_short_name: str,
                       model: Optional[str],
                       prompt_output_contract: dict | None = None) -> str:
        # Priority: 1. Explicit model override -> 2. Prompt model -> 3. Company config
        # The default is asked of the same resolution the model picker uses, not of
        # the raw `llm.model` key: on a company backed by the model catalogue the
        # default travels with its entitlements, so a YAML default the company can
        # no longer use does not keep being sent.
        default_model, available = self.configuration_service.get_llm_configuration(company_short_name)
        enabled = self._enabled_model_ids(available)

        explicit_model = str(model or "").strip() or None
        if explicit_model:
            self._raise_if_not_enabled(company_short_name, explicit_model, enabled)
            return explicit_model

        if isinstance(prompt_output_contract, dict):
            prompt_model = str(prompt_output_contract.get("llm_model") or "").strip()
            if prompt_model:
                if not enabled or prompt_model in enabled:
                    return prompt_model
                # An agent configured with a model the company has since lost
                # keeps running on the company default rather than going down.
                logging.warning(
                    "Company '%s': agent model '%s' is no longer enabled; using the company default.",
                    company_short_name,
                    prompt_model,
                )

        return self._coerce_model_name(default_model, company_short_name)

    def ensure_model_enabled(self, company_short_name: str, model: Optional[str]) -> None:
        """
        Rejects a model the caller names that the company cannot use.

        A company with a list of models (declared, from the model catalogue, or
        the single default) may only run those: otherwise a request could run
        any model on the platform's key. An empty list means no restriction.
        """
        explicit_model = str(model or "").strip()
        if not explicit_model:
            return
        _, available = self.configuration_service.get_llm_configuration(company_short_name)
        self._raise_if_not_enabled(company_short_name, explicit_model, self._enabled_model_ids(available))

    @staticmethod
    def _raise_if_not_enabled(company_short_name: str, model: str, enabled: set[str]) -> None:
        if enabled and model not in enabled:
            raise IAToolkitException(
                IAToolkitException.ErrorType.INVALID_PARAMETER,
                f"Model '{model}' is not enabled for company '{company_short_name}'.",
            )

    @staticmethod
    def _enabled_model_ids(available) -> set[str]:
        ids = set()
        for entry in available or []:
            if isinstance(entry, dict):
                model_id = str(entry.get("id") or "").strip()
            else:
                model_id = str(entry or "").strip()
            if model_id:
                ids.add(model_id)
        return ids

    @staticmethod
    def _coerce_model_name(raw_model, company_short_name: str) -> Optional[str]:
        """The configured default as a model name, or None.

        A malformed `llm.model` — a list is the one seen in the wild — used to
        travel untouched into the provider SDK and fail there as
        "'list' object has no attribute 'lower'", which reads like a bug in the
        toolkit rather than a line to fix in the company's configuration. The
        first usable entry is taken so the company keeps working, and the log
        says what to correct.
        """
        if isinstance(raw_model, str):
            return raw_model.strip() or None
        if raw_model is None:
            return None
        if isinstance(raw_model, (list, tuple)):
            for item in raw_model:
                candidate = str(item or "").strip()
                if candidate:
                    logging.warning(
                        "Company '%s' declares llm.model as a %s; using '%s'. "
                        "It must be a single model name — list alternatives under llm.available_models.",
                        company_short_name,
                        type(raw_model).__name__,
                        candidate,
                    )
                    return candidate
            return None

        candidate = str(raw_model).strip()
        if not candidate:
            return None
        logging.warning(
            "Company '%s' declares llm.model as a %s; using '%s'. It must be a single model name.",
            company_short_name,
            type(raw_model).__name__,
            candidate,
        )
        return candidate

    def _normalize_selected_system_prompt_keys(self, keys) -> list[str]:
        if not isinstance(keys, list):
            return []
        normalized: list[str] = []
        for item in keys:
            if isinstance(item, str):
                candidate = item.strip()
                if candidate:
                    normalized.append(candidate)
        return normalized

    def _get_provider(self, company_short_name: str, model: str) -> str:
        try:
            model_config = self.configuration_service.get_llm_model_config(company_short_name, model) or {}
        except Exception:
            model_config = {}

        configured_provider = str(model_config.get("provider") or "").strip().lower()
        if configured_provider:
            return configured_provider

        get_provider_fn = getattr(self.model_registry, "get_provider", None)
        if not callable(get_provider_fn):
            return "unknown"
        try:
            provider = get_provider_fn(model)
            return provider or "unknown"
        except Exception:
            return "unknown"

    def _resolve_prompt_output_contract(self, company, prompt_name: str | None) -> dict:
        if not prompt_name:
            return {}
        try:
            contract = self.context_builder.get_prompt_output_contract(company, prompt_name)
            if not isinstance(contract, dict):
                return {}
            schema = contract.get("schema")
            if not isinstance(schema, dict):
                contract["schema"] = None
            contract["schema_mode"] = str(contract.get("schema_mode") or "best_effort").strip().lower()
            contract["response_mode"] = str(contract.get("response_mode") or "chat_compatible").strip().lower()
            raw_attachment_mode = contract.get("attachment_mode")
            raw_attachment_fallback = contract.get("attachment_fallback")
            contract["attachment_mode"] = (
                str(raw_attachment_mode).strip().lower() if raw_attachment_mode is not None else None
            )
            raw_runtime_policy = contract.get("runtime_policy")
            if isinstance(raw_runtime_policy, dict):
                runtime_policy = PromptService.normalize_runtime_policy(raw_runtime_policy)
                runtime_role_explicit = True
            else:
                runtime_policy = PromptService.normalize_runtime_policy({
                    "role": contract.get("agent_role"),
                    "queue_tier": contract.get("queue_tier"),
                    "context": contract.get("context_policy"),
                })
                runtime_role_explicit = contract.get("agent_role") is not None
            normalized_agent_role = runtime_policy["role"]
            contract["runtime_policy"] = runtime_policy
            contract["agent_role"] = normalized_agent_role
            contract["execution_mode"] = PromptService.execution_mode_for_agent_role(normalized_agent_role)
            if runtime_role_explicit and normalized_agent_role in {"workspace_chat", "channels"}:
                contract["response_mode"] = "chat_compatible"
                contract["schema"] = None
                contract["schema_mode"] = "best_effort"
            raw_attachment_parser_provider = contract.get("attachment_parser_provider")
            contract["attachment_parser_provider"] = (
                str(raw_attachment_parser_provider).strip().lower()
                if raw_attachment_parser_provider is not None else None
            )
            contract["attachment_fallback"] = (
                str(raw_attachment_fallback).strip().lower() if raw_attachment_fallback is not None else None
            )
            raw_llm_request_options = contract.get("llm_request_options")
            normalized_llm_request_options = {}
            if isinstance(raw_llm_request_options, dict):
                reasoning_effort = str(raw_llm_request_options.get("reasoning_effort") or "").strip().lower()
                if reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
                    normalized_llm_request_options["reasoning_effort"] = reasoning_effort
                if isinstance(raw_llm_request_options.get("store"), bool):
                    normalized_llm_request_options["store"] = raw_llm_request_options["store"]
                text_verbosity = str(raw_llm_request_options.get("text_verbosity") or "").strip().lower()
                if text_verbosity:
                    normalized_llm_request_options["text_verbosity"] = text_verbosity
                prompt_version = str(raw_llm_request_options.get("prompt_version") or "").strip()
                if prompt_version:
                    normalized_llm_request_options["prompt_version"] = prompt_version
                prompt_variant = str(raw_llm_request_options.get("prompt_variant") or "").strip()
                if prompt_variant:
                    normalized_llm_request_options["prompt_variant"] = prompt_variant
                if isinstance(raw_llm_request_options.get("telemetry_enabled"), bool):
                    normalized_llm_request_options["telemetry_enabled"] = raw_llm_request_options["telemetry_enabled"]
            contract["llm_request_options"] = normalized_llm_request_options
            raw_resource_bindings = contract.get("resource_bindings")
            normalized_resource_bindings = []
            if isinstance(raw_resource_bindings, list):
                for item in raw_resource_bindings:
                    if not isinstance(item, dict):
                        continue
                    resource_type = str(item.get("resource_type") or "").strip().lower()
                    resource_key = str(item.get("resource_key") or "").strip()
                    if not resource_type or not resource_key:
                        continue
                    normalized_resource_bindings.append({
                        "resource_type": resource_type,
                        "resource_key": resource_key,
                        "binding_order": int(item.get("binding_order") or 0),
                        "metadata_json": dict(item.get("metadata_json") or {}),
                    })
            contract["resource_bindings"] = normalized_resource_bindings
            contract["tool_policy"] = self._normalize_prompt_tool_policy(contract.get("tool_policy"))
            contract["context_policy"] = runtime_policy["context"]
            contract["provider"] = self._get_provider(company.short_name, contract.get("llm_model") or "")
            return contract
        except Exception as e:
            logging.debug(
                "Could not resolve prompt output contract for '%s' in company '%s': %s",
                prompt_name,
                company.short_name if company else "-",
                e,
            )
            return {}

    @staticmethod
    def _normalize_prompt_tool_policy(tool_policy: dict | None) -> dict:
        if not isinstance(tool_policy, dict):
            return {"mode": "inherit", "tool_names": []}

        mode = str(tool_policy.get("mode") or "inherit").strip().lower()
        if mode not in {"inherit", "explicit"}:
            mode = "inherit"

        raw_tool_names = tool_policy.get("tool_names", [])
        if not isinstance(raw_tool_names, list):
            raw_tool_names = []

        normalized_tool_names: list[str] = []
        for item in raw_tool_names:
            if not isinstance(item, str):
                continue
            candidate = item.strip()
            if candidate and candidate not in normalized_tool_names:
                normalized_tool_names.append(candidate)

        if mode == "inherit":
            normalized_tool_names = []

        return {
            "mode": mode,
            "tool_names": normalized_tool_names,
        }

    def _apply_prompt_tool_policy(
        self,
        *,
        company_short_name: str,
        prompt_output_contract: dict | None,
        tools: list[dict],
        include_forced_tools: bool = True,
    ) -> tuple[list[dict], dict | None]:
        policy = self._normalize_prompt_tool_policy((prompt_output_contract or {}).get("tool_policy"))
        if policy["mode"] != "explicit":
            return tools, None

        configured_tool_names = policy.get("tool_names") or []
        if not configured_tool_names:
            metrics = {
                "candidate_count": len(tools) if isinstance(tools, list) else 0,
                "selected_count": 0,
                "selection_mode": "prompt_explicit",
                "fallback_reason": None,
                "selector_latency_ms": 0,
                "router_skipped": True,
                "configured_tool_names": [],
                "matched_tool_names": [],
                "missing_tool_names": [],
                "forced_tool_names": [],
                "hard_disable_tools": True,
            }
            return [], metrics

        configured_tool_name_set = set(configured_tool_names)
        forced_tool_names = []
        if include_forced_tools:
            forced_tool_names = self.tool_service.get_always_include_tool_names(company_short_name, tools)
        forced_tool_name_set = set(forced_tool_names)

        selected_tools: list[dict] = []
        matched_tool_names: list[str] = []
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            tool_name = str(tool.get("name") or "").strip()
            if not tool_name:
                continue
            if tool_name not in configured_tool_name_set and tool_name not in forced_tool_name_set:
                continue
            selected_tools.append(tool)
            if tool_name in configured_tool_name_set and tool_name not in matched_tool_names:
                matched_tool_names.append(tool_name)

        missing_tool_names = [
            tool_name for tool_name in configured_tool_names
            if tool_name not in matched_tool_names
        ]
        metrics = {
            "candidate_count": len(tools) if isinstance(tools, list) else 0,
            "selected_count": len(selected_tools),
            "selection_mode": "prompt_explicit",
            "fallback_reason": None,
            "selector_latency_ms": 0,
            "router_skipped": True,
            "configured_tool_names": configured_tool_names,
            "matched_tool_names": matched_tool_names,
            "missing_tool_names": missing_tool_names,
            "forced_tool_names": forced_tool_names,
        }
        return selected_tools, metrics

    @staticmethod
    def _append_effective_tools_instruction(user_turn_prompt: str, tools: list[dict], *, explicit_only: bool = False) -> str:
        if not explicit_only:
            return user_turn_prompt

        lines = [
            "### Enabled Tools For This Request",
            "Only the tools listed below are enabled for this request. Ignore any other tools mentioned elsewhere.",
        ]

        if not tools:
            lines.append("- No tools are enabled for this request.")
        else:
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                tool_name = str(tool.get("name") or "").strip()
                if not tool_name:
                    continue
                description = str(tool.get("description") or "").strip()
                if description:
                    lines.append(f"- {tool_name}: {description}")
                else:
                    lines.append(f"- {tool_name}")

        return f"{user_turn_prompt}\n\n" + "\n".join(lines)

    @staticmethod
    def _is_agentic_execution(prompt_output_contract: dict | None) -> bool:
        execution_mode = str((prompt_output_contract or {}).get("execution_mode") or "").strip().lower()
        return execution_mode == "agentic"

    @staticmethod
    def _is_workspace_chat_role(agent_role: str | None) -> bool:
        normalized = str(agent_role or "").strip().lower()
        return normalized in {"workspace_chat", "workspace_agent"}

    @staticmethod
    def _is_channel_role(agent_role: str | None) -> bool:
        normalized = str(agent_role or "").strip().lower()
        return normalized == "channels"

    @staticmethod
    def _is_agent_session_execution(
        *,
        prompt_name: str | None,
        client_data: dict | None,
        prompt_output_contract: dict | None,
    ) -> bool:
        if not prompt_name or not isinstance(client_data, dict):
            return False
        if str(client_data.get("conversation_runtime") or "").strip().lower() != "agent_session":
            return False
        return bool(prompt_output_contract) and QueryService._is_channel_role(
            (prompt_output_contract or {}).get("agent_role")
        )

    @staticmethod
    def _get_tool_names(tools: list[dict] | None) -> list[str]:
        tool_names: list[str] = []
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            tool_name = str(tool.get("name") or "").strip()
            if not tool_name or tool_name in tool_names:
                continue
            tool_names.append(tool_name)
        return tool_names

    @staticmethod
    def _get_prompt_resource_bindings_by_type(
        prompt_output_contract: dict | None,
        resource_type: str,
    ) -> list[str]:
        selected_keys: list[str] = []
        for binding in (prompt_output_contract or {}).get("resource_bindings") or []:
            if not isinstance(binding, dict):
                continue
            binding_type = str(binding.get("resource_type") or "").strip().lower()
            resource_key = str(binding.get("resource_key") or "").strip()
            if binding_type != resource_type or not resource_key or resource_key in selected_keys:
                continue
            selected_keys.append(resource_key)
        return selected_keys

    def _validate_agent_resource_scope(self, prompt_output_contract: dict | None, tools: list[dict]) -> str | None:
        if not self._is_agentic_execution(prompt_output_contract):
            return None

        tool_names = set(self._get_tool_names(tools))
        prompt_name = str((prompt_output_contract or {}).get("prompt_name") or "").strip()
        prompt_label = prompt_name or "agent"

        if self.SQL_TOOL_NAME in tool_names:
            sql_sources = self._get_prompt_resource_bindings_by_type(prompt_output_contract, "sql_source")
            if not sql_sources:
                return (
                    f"Agent prompt '{prompt_label}' has tool '{self.SQL_TOOL_NAME}' enabled "
                    f"but no SQL sources are bound."
                )

        if self.DOCUMENT_SEARCH_TOOL_NAME in tool_names:
            rag_collections = self._get_prompt_resource_bindings_by_type(prompt_output_contract, "rag_collection")
            if not rag_collections:
                return (
                    f"Agent prompt '{prompt_label}' has tool '{self.DOCUMENT_SEARCH_TOOL_NAME}' enabled "
                    f"but no RAG collections are bound."
                )

        return None

    @staticmethod
    def _prepend_agent_runtime_context(user_turn_prompt: str, agent_system_context: str | None) -> str:
        if not agent_system_context:
            return user_turn_prompt
        return (
            "### Agent Runtime Context\n"
            f"{agent_system_context}\n\n"
            "### Agent Turn\n"
            f"{user_turn_prompt}"
        )

    def _resolve_prompt_request_overrides(
        self,
        *,
        company_short_name: str,
        effective_model: str,
        prompt_output_contract: dict | None,
        runtime_request_options: dict | None,
        ignore_history: bool,
        tools: list[dict],
    ) -> tuple[dict, dict | None, bool | None, dict]:
        provider = self._get_provider(company_short_name, effective_model)
        prompt_options = dict((prompt_output_contract or {}).get("llm_request_options") or {})
        runtime_options = dict(runtime_request_options or {})
        request_option_keys = {"reasoning_effort", "store", "text_verbosity"}
        request_options = {
            key: value for key, value in prompt_options.items() if key in request_option_keys
        }
        request_options.update({
            key: value for key, value in runtime_options.items() if key in request_option_keys
        })
        metadata = {
            "provider": provider,
            "requested": dict(request_options or {}),
            "applied": {},
        }

        if not request_options:
            return {}, None, metadata

        get_capabilities_fn = getattr(self.model_registry, "get_capabilities", None)
        capabilities = (
            get_capabilities_fn(effective_model, provider=provider)
            if callable(get_capabilities_fn)
            else None
        )
        if not isinstance(capabilities, dict):
            capabilities = {}

        reasoning_provider_supported = bool(
            capabilities.get("supports_reasoning_effort", provider in (
                "openai",
                "xai",
                "openrouter",
                "anthropic",
                "gemini",
            ))
        )
        text_verbosity_provider_supported = bool(
            capabilities.get("supports_text_verbosity", provider in ("openai", "xai", "openrouter"))
        )
        text_overrides = {}
        reasoning_overrides = None
        ignored_option_keys = []

        reasoning_effort = str(request_options.get("reasoning_effort") or "").strip().lower()
        if reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
            if reasoning_provider_supported:
                reasoning_overrides = {"effort": reasoning_effort}
                metadata["applied"]["reasoning_effort"] = reasoning_effort
            else:
                ignored_option_keys.append("reasoning_effort")

        text_verbosity = str(request_options.get("text_verbosity") or "").strip().lower()
        if text_verbosity:
            if text_verbosity_provider_supported:
                text_overrides["verbosity"] = text_verbosity
                metadata["applied"]["text_verbosity"] = text_verbosity
            else:
                ignored_option_keys.append("text_verbosity")

        if "store" in request_options:
            # IAToolkit owns the history (BL-009): nothing is stored at the
            # provider, so the option is accepted for old prompts and ignored.
            ignored_option_keys.append("store")

        if ignored_option_keys:
            metadata["ignored_keys"] = sorted(set(ignored_option_keys))
        if not metadata["applied"] and ignored_option_keys:
            metadata["ignored"] = True
            metadata["reason"] = "provider_unsupported"

        return text_overrides, reasoning_overrides, metadata

    @staticmethod
    def _resolve_prompt_request_metadata(prompt_output_contract: dict | None) -> dict[str, str] | None:
        prompt_name = str((prompt_output_contract or {}).get("prompt_name") or "").strip()
        if not prompt_name:
            return None

        prompt_options = dict((prompt_output_contract or {}).get("llm_request_options") or {})
        prompt_version = str(prompt_options.get("prompt_version") or "1").strip() or "1"
        prompt_variant = str(prompt_options.get("prompt_variant") or "default").strip() or "default"

        return {
            "prompt_name": prompt_name[:512],
            "prompt_version": prompt_version[:512],
            "prompt_variant": prompt_variant[:512],
        }

    def _resolve_telemetry_request(
        self,
        *,
        company_short_name: str,
        user_identifier: str,
        effective_model: str,
        provider: str,
        task_id: int | None,
        prompt_output_contract: dict | None,
        execution_metadata: dict | None = None,
        request_metadata: dict | None = None,
    ) -> dict:
        return self.telemetry_service.resolve_execution_request(
            company_short_name=company_short_name,
            prompt_output_contract=prompt_output_contract,
            model=effective_model,
            provider=provider,
            task_id=task_id,
            user_identifier=user_identifier,
            execution_metadata=execution_metadata,
            request_metadata=request_metadata,
        )

    @staticmethod
    def _append_memory_search_instruction(prompt: str, should_suggest_memory_search: bool) -> str:
        if not should_suggest_memory_search:
            return prompt
        return (
            f"{prompt}\n\n"
            "If the answer may depend on how things are done in this company, call `iat_memory_search` before answering."
        ).strip()

    def _resolve_company_max_tool_rounds(self, company_short_name: str) -> int | None:
        """`llm.max_tool_rounds` from company.yaml; None lets the client apply its default."""
        llm_config = self.configuration_service.get_configuration(company_short_name, "llm") or {}
        value = llm_config.get("max_tool_rounds") if isinstance(llm_config, dict) else None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def _sends_context_as_system(self, company_short_name: str) -> bool:
        """`llm.system_context_role: system` in company.yaml; anything else keeps the user role."""
        llm_config = self.configuration_service.get_configuration(company_short_name, "llm") or {}
        value = llm_config.get("system_context_role") if isinstance(llm_config, dict) else None
        return str(value or "").strip().lower() == "system"

    @staticmethod
    def _with_system_context(context_history: list | None) -> list | None:
        """The history with its prepared context, always the first message, in the system role.

        Only the request changes: the stored history keeps the user role, so the
        setting can be switched at any time without rebuilding conversations.
        """
        if not context_history or context_history[0].get("role") != "user":
            return context_history
        return [{**context_history[0], "role": "system"}, *context_history[1:]]

    def _resolve_company_attachment_defaults(self, company_short_name: str, prompt_name: str | None = None) -> dict:
        llm_config = self.configuration_service.get_configuration(company_short_name, "llm") or {}

        # Chat without prompt_name uses a more native-first fallback when the company
        # does not explicitly declare attachment defaults in company.yaml.
        if prompt_name:
            fallback_mode = "extracted_only"
            fallback_fallback = "extract"
        else:
            fallback_mode = "native_only"
            fallback_fallback = "fail"

        raw_mode = llm_config.get("default_attachment_mode", fallback_mode)
        raw_fallback = llm_config.get("default_attachment_fallback", fallback_fallback)

        if self.attachment_policy_service:
            return {
                "attachment_mode": self.attachment_policy_service.normalize_mode(raw_mode),
                "attachment_fallback": self.attachment_policy_service.normalize_fallback(raw_fallback),
            }

        return {
            "attachment_mode": str(raw_mode or fallback_mode).strip().lower() or fallback_mode,
            "attachment_fallback": str(raw_fallback or fallback_fallback).strip().lower() or fallback_fallback,
        }

    def _resolve_effective_attachment_policy(
            self,
            company_short_name: str,
            prompt_output_contract: dict | None,
            prompt_name: str | None = None
    ) -> dict:
        prompt_policy = prompt_output_contract or {}
        company_defaults = self._resolve_company_attachment_defaults(company_short_name, prompt_name=prompt_name)
        candidate_mode = prompt_policy.get("attachment_mode") or company_defaults.get("attachment_mode")
        candidate_fallback = prompt_policy.get("attachment_fallback") or company_defaults.get("attachment_fallback")

        if self.attachment_policy_service:
            return {
                "attachment_mode": self.attachment_policy_service.normalize_mode(candidate_mode),
                "attachment_fallback": self.attachment_policy_service.normalize_fallback(candidate_fallback),
            }

        return {
            "attachment_mode": str(candidate_mode or "extracted_only").strip().lower() or "extracted_only",
            "attachment_fallback": str(candidate_fallback or "extract").strip().lower() or "extract",
        }

    def _sanitize_schema_name(self, raw_name: str) -> str:
        candidate = re.sub(r"[^a-zA-Z0-9_]", "_", (raw_name or "").strip())
        candidate = candidate.strip("_")
        if not candidate:
            candidate = "prompt_output_schema"
        return candidate[:64]

    def _build_output_text_schema_payload(self, company_short_name: str, model: str, contract: dict) -> dict:
        schema = contract.get("schema") if isinstance(contract, dict) else None
        if not isinstance(schema, dict):
            return {}

        provider = self._get_provider(company_short_name, model)
        schema_mode = str(contract.get("schema_mode") or "best_effort").strip().lower()
        # Strict structured outputs only accept closed objects with every property
        # required; a schema written with optional fields would get a 400. The
        # provider gets that shape (optional fields nullable) and the answer is
        # mapped back to the stored schema when it is validated.
        provider_schema = StructuredOutputService.to_strict_schema(schema) if schema_mode == "strict" else schema
        if provider in ("openai", "xai"):
            return {
                "format": {
                    "type": "json_schema",
                    "name": self._sanitize_schema_name(contract.get("prompt_name") or "prompt_output"),
                    "schema": provider_schema,
                    "strict": schema_mode == "strict",
                }
            }

        if provider == "gemini":
            # Gemini structured output (native): keep app-side strict validation as source of truth.
            return {
                "response_mime_type": "application/json",
                "response_schema": schema,
            }

        if provider == "openai_compatible":
            # JSON mode is what most servers have; strict JSON Schema is not.
            # We still append the schema contract to the prompt so nested required keys
            # are explicit for the model.
            return {
                "response_format": {
                    "type": "json_object",
                }
            }

        if provider == "openrouter":
            return {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": self._sanitize_schema_name(contract.get("prompt_name") or "prompt_output"),
                        "strict": schema_mode == "strict",
                        "schema": provider_schema,
                    },
                }
            }

        return {}

    def _append_structured_schema_instruction(self, user_turn_prompt: str, contract: dict) -> str:
        schema = contract.get("schema")
        if not isinstance(schema, dict):
            return user_turn_prompt

        schema_json = json.dumps(schema, ensure_ascii=False)
        required_paths = self._collect_required_schema_paths(schema)
        required_paths_block = ""
        if required_paths:
            required_paths_block = (
                "Required keys that must never be omitted"
                " (use null when the schema allows null): "
                f"{', '.join(required_paths)}.\n"
            )
        return (
            f"{user_turn_prompt}\n\n"
            "### OUTPUT CONTRACT (MANDATORY)\n"
            "Return ONLY one valid JSON object matching this schema.\n"
            "Do not include markdown fences, explanations, or extra text.\n"
            "Do NOT use wrapper keys like `answer` or `additional_data`.\n"
            "Every required key must be present exactly once.\n"
            "If a required field is unknown and the schema allows null, return null instead of omitting the key.\n"
            "Ignore any previous output-format instruction that conflicts with this contract.\n"
            f"{required_paths_block}"
            f"Schema: {schema_json}\n"
        )

    def _collect_required_schema_paths(self, schema: dict, prefix: str = "") -> list[str]:
        if not isinstance(schema, dict):
            return []

        schema_type = schema.get("type")
        if isinstance(schema_type, list) and "object" not in schema_type:
            return []
        if isinstance(schema_type, str) and schema_type != "object":
            return []

        properties = schema.get("properties")
        required = schema.get("required")
        if not isinstance(properties, dict) or not isinstance(required, list):
            return []

        paths: list[str] = []
        for field in required:
            if not isinstance(field, str):
                continue
            child_schema = properties.get(field)
            path = f"{prefix}.{field}" if prefix else field
            paths.append(path)
            if isinstance(child_schema, dict):
                paths.extend(self._collect_required_schema_paths(child_schema, prefix=path))

        return paths

    def _access_changed_since_context(self, company_short_name: str, user_identifier: str) -> bool:
        if not access.Access.registered():
            return False
        current = access.stamp(company_short_name)
        if not current:
            return False
        try:
            built_with = self.session_context.get_access_stamp(company_short_name, user_identifier)
        except Exception:
            return False
        return built_with is not None and built_with != current

    def _ensure_valid_history(self, company,
                              user_identifier: str,
                              effective_model: str,
                              question: str,
                              user_turn_prompt: str,
                              ignore_history: bool,
                              conversation=None,
                              ) -> tuple[Optional[HistoryHandle], Optional[dict]]:
        """
            Manages the history strategy and rebuilds context if necessary.
            Returns: (HistoryHandle, error_response)
        """
        if conversation is not None:
            return self._ensure_conversation_history(company, user_identifier, effective_model, question,
                                                     user_turn_prompt, conversation)

        # Initialize the handle with base context info
        handle = HistoryHandle(
            company_short_name=company.short_name,
            user_identifier=user_identifier,
            type=HistoryManagerService.TYPE_CLIENT_SIDE,
            model=effective_model
        )

        # pass the handle to populate request_params
        needs_rebuild = self.history_manager.populate_request_params(
            handle, user_turn_prompt, ignore_history
        )
        # A context built before an access change describes tools, SQL sources or
        # collections the person may no longer use (or misses new ones): rebuild it.
        if not needs_rebuild and self._access_changed_since_context(company.short_name, user_identifier):
            needs_rebuild = True

        if needs_rebuild:
            # The expected path when the cached context expired or access changed;
            # a rebuild that fails returns context_rebuild_failed below.
            logging.info(
                "No valid history for %s/%s. Rebuilding context...",
                company.short_name, user_identifier,
            )

            # try to rebuild the context
            self.prepare_context(
                company_short_name=company.short_name,
                user_identifier=user_identifier,
                query_text=question,
            )
            self.set_context_for_llm(company_short_name=company.short_name, user_identifier=user_identifier,
                                     model=effective_model)

            # Retry populating params with the same handle
            needs_rebuild = self.history_manager.populate_request_params(
                handle, user_turn_prompt, ignore_history
            )

            if needs_rebuild:
                error_key = 'errors.services.context_rebuild_failed'
                error_message = self.i18n_service.t(error_key, company_short_name=company.short_name,
                                                    user_identifier=user_identifier)
                return None, {'error': True, "error_message": error_message}

        return handle, None

    #: Messages a reopened conversation is rebuilt from (BL-001): its latest
    #: turns as text, within the history budget the manager then applies. With
    #: a compaction summary, fewer: the summary already holds the older ones.
    REHYDRATE_MAX_MESSAGES = 40
    REHYDRATE_MAX_MESSAGES_WITH_SUMMARY = 10

    @property
    def conversation_service(self):
        service = getattr(self, "_conversation_service", None)
        if service is None:
            from iatoolkit import current_iatoolkit
            from iatoolkit.services.conversation_service import ConversationService
            service = current_iatoolkit().get_injector().get(ConversationService)
            self._conversation_service = service
        return service

    @conversation_service.setter
    def conversation_service(self, service):
        self._conversation_service = service

    def _rehydrate_conversation(self, company_short_name: str, user_identifier: str, model: str,
                                conversation) -> bool:
        summary = str((conversation.meta or {}).get("compaction_summary") or "").strip()
        limit = self.REHYDRATE_MAX_MESSAGES_WITH_SUMMARY if summary else self.REHYDRATE_MAX_MESSAGES
        messages = self.conversation_service.recent_turns(conversation, limit)
        started = self.history_manager.start_conversation_history(
            company_short_name, user_identifier, model, conversation.public_id, summary=summary,
            turns=self._turns_as_text(messages))
        if started:
            self.session_context.save_history_message_id(
                company_short_name, user_identifier, max((message.id for message in messages), default=0),
                model=model, conversation_id=conversation.public_id)
        return started

    def _turns_as_text(self, messages: list) -> list[dict]:
        return [
            {"role": message.role, "content": self.conversation_service.text_of(message)}
            for message in messages
            # A question the person stopped got no answer: it is not part of the conversation.
            if not (message.meta or {}).get("stopped")
        ]

    def _catch_up_conversation(self, company_short_name: str, user_identifier: str, model: str,
                               conversation) -> bool:
        """Brings this model's history up to the conversation's last message.

        Each model keeps its own history, so the turns another model answered
        (or an agent ran) are missing from it when the person comes back to
        this one. False when it has to be rebuilt instead: it is not known up
        to where it goes, or it misses more than a rebuild would read.
        """
        where = {"model": model, "conversation_id": conversation.public_id}
        if not self.session_context.get_context_history(company_short_name, user_identifier, **where):
            return False
        last_id = self.session_context.get_history_message_id(company_short_name, user_identifier, **where)
        if last_id is None:
            return False
        missed = self.conversation_service.messages_after(conversation, last_id, self.REHYDRATE_MAX_MESSAGES + 1)
        if not missed:
            return True
        if len(missed) > self.REHYDRATE_MAX_MESSAGES:
            return False
        self.history_manager.append_missed_turns(company_short_name, user_identifier, model,
                                                 conversation.public_id, self._turns_as_text(missed))
        self.session_context.save_history_message_id(company_short_name, user_identifier, missed[-1].id, **where)
        return True

    def _ensure_conversation_history(self, company, user_identifier: str, effective_model: str, question: str,
                                     user_turn_prompt: str, conversation
                                     ) -> tuple[Optional[HistoryHandle], Optional[dict]]:
        """The history of one conversation (BL-001).

        Redis may have forgotten it (TTL), the person may have reopened it or
        switched to a model that was not in it: it is rebuilt from the database,
        on top of the person's prepared context, which is itself rebuilt when
        missing or when access changed since it was built. A model that was in
        it before only gets the turns it missed.
        """
        company_short_name = company.short_name
        handle = HistoryHandle(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            type=HistoryManagerService.TYPE_CLIENT_SIDE,
            model=effective_model,
            conversation_id=conversation.public_id,
        )
        access_changed = self._access_changed_since_context(company_short_name, user_identifier)
        if (
            not access_changed
            and self._catch_up_conversation(company_short_name, user_identifier, effective_model, conversation)
            and not self.history_manager.populate_request_params(handle, user_turn_prompt, False)
        ):
            return handle, None

        has_context = bool(self.session_context.get_context_history(company_short_name, user_identifier,
                                                                    model=effective_model))
        if access_changed or not has_context:
            logging.info(f"Rebuilding the context of {company_short_name}/{user_identifier} "
                         f"for conversation {conversation.public_id}.")
            self.prepare_context(company_short_name=company_short_name, user_identifier=user_identifier,
                                 query_text=question)
            self.set_context_for_llm(company_short_name=company_short_name, user_identifier=user_identifier,
                                     model=effective_model)

        rebuilt = self._rehydrate_conversation(company_short_name, user_identifier, effective_model, conversation)
        if rebuilt:
            rebuilt = not self.history_manager.populate_request_params(handle, user_turn_prompt, False)
        if not rebuilt:
            error_message = self.i18n_service.t('errors.services.context_rebuild_failed',
                                                company_short_name=company_short_name,
                                                user_identifier=user_identifier)
            return None, {'error': True, "error_message": error_message}
        return handle, None

    @staticmethod
    def build_execution_trace(*,
                               prompt_name: str | None,
                               client_data: dict | None,
                               input_files: list | None) -> dict:
        """
        What an agent execution needs to be replayed later. Inputs are taken
        as the caller sent them, before build_user_turn_prompt merges them with
        the user profile; keys starting with "_" are internal plumbing.
        """
        trace = {}
        normalized_prompt_name = str(prompt_name or "").strip()
        if normalized_prompt_name:
            trace["prompt_name"] = normalized_prompt_name
            safe_client_data = client_data if isinstance(client_data, dict) else {}
            trace["prompt_inputs"] = {
                key: value
                for key, value in safe_client_data.items()
                if not str(key or "").startswith("_")
            }
        if isinstance(input_files, list) and input_files:
            trace["input_files"] = [dict(item) for item in input_files if isinstance(item, dict)]
        return trace

    def _invoke_llm_with_history(self,
                                 *,
                                 company,
                                 company_short_name: str,
                                 user_identifier: str,
                                 effective_model: str,
                                 task_id: Optional[int],
                                 effective_question: str,
                                 user_turn_prompt: str,
                                 tools: list[dict],
                                 tool_choice_override: str | None,
                                 text_payload: dict,
                                 reasoning: dict | None,
                                 images: list,
                                 attachment_plan: dict,
                                 execution_metadata: dict,
                                 request_metadata: dict | None,
                                 telemetry_request: dict | None,
                                 prompt_output_contract: dict,
                                 history_handle: HistoryHandle,
                                 ignore_history: bool,
                                 execution_trace: dict | None = None,
                                 event_sink: ChatEventSink | None = None) -> tuple[dict, HistoryHandle]:
        context_history = history_handle.request_params.get('context_history')
        max_tool_rounds = self._resolve_company_max_tool_rounds(company_short_name)

        response = self.llm_client.invoke(
            company=company,
            user_identifier=user_identifier,
            model=effective_model,
            task_id=task_id,
            context_history=context_history,
            question=effective_question,
            context=user_turn_prompt,
            tools=tools,
            tool_choice_override=tool_choice_override,
            text=text_payload,
            images=images,
            attachments=attachment_plan.get("native_attachments", []),
            reasoning=reasoning,
            execution_metadata=execution_metadata,
            request_metadata=request_metadata,
            telemetry_request=telemetry_request,
            response_contract=prompt_output_contract if prompt_output_contract.get("schema") else None,
            execution_trace=execution_trace,
            max_tool_rounds=max_tool_rounds,
            **({"event_sink": event_sink} if event_sink is not None else {}),
        )
        return response, history_handle

    def init_context(self, company_short_name: str,
                     user_identifier: str,
                     model: str = None) -> dict:
        """
        Forces a context rebuild for a given user and (optionally) model.

        - Clears LLM-related context for the resolved model.
        - Regenerates the static company/user context.
        - Starts the model's history with it (no model call).
        """

        # 1. Resolve the effective model for this user/company
        effective_model = self._resolve_model(company_short_name, model)

        # 2. Clear only the LLM-related context for this model
        self.session_context.clear_all_context(company_short_name, user_identifier, model=effective_model)
        logging.info(
            f"Context for {company_short_name}/{user_identifier} "
            f"(model={effective_model}) has been cleared."
        )

        # 3. Static LLM context is now clean, we can prepare it again (model-agnostic)
        self.prepare_context(
            company_short_name=company_short_name,
            user_identifier=user_identifier
        )

        # 4. Start the model's history with the new context
        response = self.set_context_for_llm(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            model=effective_model
        )

        return response

    def prepare_context(
        self,
        company_short_name: str,
        user_identifier: str,
        query_text: str | None = None,
    ) -> dict:
        """
        Prepares the static context (Company + User Profile + Tools) and checks if it needs to be rebuilt.
        Delegates construction to ContextBuilderService.
        """
        if not user_identifier:
            return {'rebuild_needed': True, 'error': 'Invalid user identifier'}

        # Delegate context construction to the builder
        context_build_result = self.context_builder.build_system_context(
            company_short_name, user_identifier, query_text=query_text
        )
        if isinstance(context_build_result, tuple) and len(context_build_result) == 3:
            final_system_context, user_profile, selected_system_prompt_keys = context_build_result
        else:
            final_system_context, user_profile = context_build_result
            selected_system_prompt_keys = []

        if not final_system_context:
            logging.error(f"Failed to build system context for {company_short_name}")
            return {'rebuild_needed': True}

        # save the user information in the session context
        # it's needed for the jinja predefined prompts (filtering)
        self.session_context.save_profile_data(company_short_name, user_identifier, user_profile)
        self.session_context.save_selected_system_prompt_keys(
            company_short_name,
            user_identifier,
            selected_system_prompt_keys if isinstance(selected_system_prompt_keys, list) else [],
        )

        # calculate the context version using the builder
        current_version = self.context_builder.compute_context_version(final_system_context)

        # get the current version from the session cache
        try:
            prev_version = self.session_context.get_context_version(company_short_name, user_identifier)
        except Exception:
            prev_version = None

        # Determine if we need to persist the prepared context again.
        rebuild_is_needed = (prev_version != current_version)

        # The access the context was built with: when it changes, the context is rebuilt.
        self.session_context.save_access_stamp(company_short_name, user_identifier, access.stamp(company_short_name))

        # Save the prepared context and its version for `set_context_for_llm` to use.
        self.session_context.save_prepared_context(company_short_name,
                                                   user_identifier,
                                                   final_system_context,
                                                   current_version)
        return {'rebuild_needed': rebuild_is_needed}

    def prepare_agent_context(
        self,
        company_short_name: str,
        user_identifier: str,
        prompt_name: str,
        *,
        query_text: str | None = None,
    ) -> dict:
        if not user_identifier:
            return {'rebuild_needed': True, 'error': 'Invalid user identifier'}
        if not prompt_name:
            return {'rebuild_needed': True, 'error': 'Invalid prompt name'}

        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if not company:
            return {'rebuild_needed': True, 'error': f"Company '{company_short_name}' not found"}

        prompt_output_contract = self._resolve_prompt_output_contract(company, prompt_name)
        if not prompt_output_contract:
            return {'rebuild_needed': True, 'error': f"Prompt '{prompt_name}' not found"}

        tools = self.tool_service.get_tools_for_llm(company, user_identifier=user_identifier)
        is_agent_execution = self._is_agentic_execution(prompt_output_contract)
        tools, _tool_router_metrics = self._apply_prompt_tool_policy(
            company_short_name=company_short_name,
            prompt_output_contract=prompt_output_contract,
            tools=tools,
            include_forced_tools=not is_agent_execution,
        )

        validation_error = self._validate_agent_resource_scope(prompt_output_contract, tools)
        if validation_error:
            return {'rebuild_needed': True, 'error': validation_error}

        final_system_context, user_profile, selected_system_prompt_keys = self.context_builder.build_agent_system_context(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            prompt_name=prompt_name,
            enabled_tools=tools,
            prompt_output_contract=prompt_output_contract,
            query_text=query_text,
        )
        if not final_system_context:
            logging.error(
                "Failed to build agent context for %s/%s prompt=%s",
                company_short_name,
                user_identifier,
                prompt_name,
            )
            return {'rebuild_needed': True}

        self.session_context.save_profile_data(company_short_name, user_identifier, user_profile)
        self.session_context.save_selected_system_prompt_keys(
            company_short_name,
            user_identifier,
            selected_system_prompt_keys if isinstance(selected_system_prompt_keys, list) else [],
        )

        current_version = self.context_builder.compute_context_version(final_system_context)
        try:
            prev_version = self.session_context.get_context_version(company_short_name, user_identifier)
        except Exception:
            prev_version = None

        rebuild_is_needed = (prev_version != current_version)
        self.session_context.save_prepared_context(
            company_short_name,
            user_identifier,
            final_system_context,
            current_version,
        )
        return {'rebuild_needed': rebuild_is_needed}

    def set_context_for_llm(self,
                            company_short_name: str,
                            user_identifier: str,
                            model: str = ''):
        """
        Starts the model-specific history with the pre-built static context as its
        first message. Nothing is sent to the model: the context travels with the
        first turn (BL-009), so a login costs no model call.
        """
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if not company:
            logging.error(f"Company not found: {company_short_name} in set_context_for_llm")
            return

        # --- Model Resolution ---
        effective_model = self._resolve_model(company_short_name, model)

        # Lock per (company, user, model) to avoid concurrent rebuilds for the same model
        lock_key = f"lock:context:{company_short_name}/{user_identifier}/{effective_model}"
        if not self.session_context.acquire_lock(lock_key, expire_seconds=60):
            logging.warning(
                f"try to rebuild context for user {user_identifier} while is still in process, ignored.")
            return

        try:
            start_time = time.time()

            # get the prepared context and version from the session cache
            prepared_context, version_to_save = self.session_context.get_and_clear_prepared_context(company_short_name,
                                                                                                    user_identifier)
            if not prepared_context:
                return

            logging.info(
                f"starting the history of model {effective_model} for: {company_short_name}/{user_identifier}...")

            # The context becomes the first message of the history; no model call.
            response_data = self.history_manager.initialize_context(
                company_short_name, user_identifier, prepared_context, effective_model
            )

            if version_to_save:
                self.session_context.save_context_version(company_short_name, user_identifier, version_to_save)

            logging.info(
                f"Context for: {company_short_name}/{user_identifier} settled in {int(time.time() - start_time)} sec.")

            return response_data

        except Exception as e:
            logging.exception(f"Error in finalize_context_rebuild for {company_short_name}: {e}")
            raise e
        finally:
            # release the lock
            self.session_context.release_lock(lock_key)

    def init_agent_session(
        self,
        company_short_name: str,
        user_identifier: str,
        prompt_name: str,
        *,
        model: str | None = None,
        query_text: str | None = None,
    ) -> dict:
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if not company:
            return {
                "error": True,
                "error_message": self.i18n_service.t(
                    'errors.company_not_found',
                    company_short_name=company_short_name,
                ),
            }
        prompt_output_contract = self._resolve_prompt_output_contract(company, prompt_name)
        if not prompt_output_contract:
            return {
                "error": True,
                "error_message": "Prompt not found.",
            }
        if not self._is_channel_role(prompt_output_contract.get("agent_role")):
            return {
                "error": True,
                "error_message": "Prompt role does not allow channel sessions.",
            }

        effective_model = self._resolve_model(company_short_name, model, prompt_output_contract)
        prepare_result = self.prepare_agent_context(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            prompt_name=prompt_name,
            query_text=query_text,
        )
        if prepare_result.get("error"):
            return {
                "error": True,
                "error_message": str(prepare_result.get("error")),
            }
        response = self.set_context_for_llm(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            model=effective_model,
        )
        return response or {}

    def has_live_context(
        self,
        company_short_name: str,
        user_identifier: str,
        *,
        model: str | None = None,
    ) -> bool:
        if not company_short_name or not user_identifier:
            return False
        effective_model = self._resolve_model(company_short_name, model)
        try:
            context_history = self.session_context.get_context_history(
                company_short_name,
                user_identifier,
                model=effective_model or None,
            ) or []
            return bool(context_history)
        except Exception:
            return False

    def _run_decision_agent(self,
                            *,
                            company,
                            user_identifier: str,
                            model: Optional[str],
                            prompt_name: str,
                            client_data: dict,
                            task_id: Optional[int],
                            files: list,
                            prompt_output_contract: dict,
                            execution_trace: dict | None) -> dict:
        company_short_name = company.short_name
        if not str(model or "").strip() and not str(prompt_output_contract.get("llm_model") or "").strip():
            return {"error": True,
                    "error_message": f"Agent '{prompt_name}' has no decision model: choose one in its settings."}

        effective_model = self._resolve_model(company_short_name, model, prompt_output_contract)
        if effective_model and not access.can(company_short_name, user_identifier, access.USE, "model",
                                              effective_model):
            return {"error": True, "status_code": 403,
                    "error_message": self.i18n_service.t('errors.access.model_denied', model=effective_model)}

        safe_client_data = client_data if isinstance(client_data, dict) else {}
        state = self.context_builder.render_decision_case(
            company=company,
            user_identifier=user_identifier,
            client_data=safe_client_data,
            prompt_name=prompt_name,
        )
        question = json.dumps({'prompt': prompt_name, 'data': safe_client_data}, default=str)

        # Attachments follow the agent's attachment mode: extracted text joins the
        # case, images (and PDF pages, in native mode) travel as images.
        prepared = self.context_builder.prepare_decision_attachments(
            company,
            files or [],
            mode=prompt_output_contract.get("attachment_mode"),
            max_images=self._decision_max_images(company_short_name),
        )
        if prepared.text:
            state = f"{state}\n\n{prepared.text}" if state else prepared.text

        execution_metadata: dict = {}
        request_source = str(safe_client_data.get("source") or "").strip().lower() or None
        if request_source:
            execution_metadata["request_source"] = request_source
        request_metadata = self._resolve_prompt_request_metadata(prompt_output_contract)
        telemetry_request = self._resolve_telemetry_request(
            company_short_name=company_short_name,
            user_identifier=user_identifier,
            effective_model=effective_model,
            provider="openrouter",
            task_id=task_id,
            prompt_output_contract=prompt_output_contract,
            execution_metadata=execution_metadata,
            request_metadata=request_metadata,
        )
        return self.llm_client.invoke_decision(
            company,
            user_identifier,
            model=effective_model,
            state=state,
            decision_spec=prompt_output_contract.get("decision_spec") or {},
            question=question,
            task_id=task_id,
            execution_metadata=execution_metadata,
            telemetry_request=telemetry_request,
            execution_trace=execution_trace,
            images=prepared.images,
            attachments=prepared.manifest,
        )

    def _decision_max_images(self, company_short_name: str) -> int:
        from iatoolkit.services.decision_attachments import DEFAULT_MAX_IMAGES

        llm_config = self.configuration_service.get_configuration(company_short_name, "llm") or {}
        decisions = llm_config.get("decisions") if isinstance(llm_config, dict) else None
        raw = decisions.get("max_images") if isinstance(decisions, dict) else None
        try:
            return int(raw) if raw is not None else DEFAULT_MAX_IMAGES
        except (TypeError, ValueError):
            return DEFAULT_MAX_IMAGES

    def llm_query(self,
                  company_short_name: str,
                  user_identifier: str,
                  model: Optional[str] = None,
                  llm_request_options: dict | None = None,
                  prompt_name: str = None,
                  question: str = '',
                  client_data: dict = {},
                  task_id: Optional[int] = None,
                  ignore_history: bool = False,
                  files: list = [],
                  input_files: list | None = None,
                  event_sink: ChatEventSink | None = None,
                  conversation_id: str | None = None,
                  create_conversation: bool = False,
                  instruction: str | None = None,
                  ) -> dict:
        """One turn. With `conversation_id` (or `create_conversation`) the turn
        belongs to a conversation (BL-001): it uses that conversation's history
        and is recorded in it, answered, failed or stopped. Without them it is
        the person's single history, as always.

        `instruction` is what the person asks of an agent for this run only: it
        travels with `prompt_name`, beside the agent's own prompt."""
        instruction = str(instruction or "").strip() if prompt_name else ""
        extra = {"instruction": instruction} if instruction else {}
        if event_sink is not None:
            extra["event_sink"] = event_sink
        if not (conversation_id or create_conversation):
            return self._llm_query_turn(
                company_short_name, user_identifier, model=model, llm_request_options=llm_request_options,
                prompt_name=prompt_name, question=question, client_data=client_data, task_id=task_id,
                ignore_history=ignore_history, files=files, input_files=input_files, **extra)

        if not prompt_name and not question:
            return {"error": True, "error_message": self.i18n_service.t('services.start_query')}
        try:
            if conversation_id:
                conversation = self.conversation_service.get_for_user(company_short_name, user_identifier,
                                                                      conversation_id)
                if conversation is None:
                    return {"error": True, "status_code": 404,
                            "error_message": self.i18n_service.t('errors.conversations.not_found')}
            else:
                source = str((client_data or {}).get("source") or "chat_ui") if isinstance(client_data, dict) else "chat_ui"
                conversation = self.conversation_service.create(
                    company_short_name, user_identifier,
                    title=self.conversation_service.initial_title(question, prompt_name),
                    source=source, model=model or None, prompt_name=prompt_name)
        except Exception as e:
            logging.exception(e)
            return {"error": True, "error_message": f"{str(e)}"}

        response = self._llm_query_turn(
            company_short_name, user_identifier, model=model, llm_request_options=llm_request_options,
            prompt_name=prompt_name, question=question, client_data=client_data, task_id=task_id,
            ignore_history=False, files=files, input_files=input_files, conversation=conversation,
            **extra)
        return self._record_conversation_turn(
            company_short_name, conversation, user_identifier, instruction or question, prompt_name, files, response,
            prompt_params=self._declared_prompt_params(company_short_name, prompt_name, client_data))

    def _declared_prompt_params(self, company_short_name: str, prompt_name: str | None,
                                client_data: dict | None) -> dict:
        """The values the person gave to the agent's own fields, to show them
        when the conversation is opened again. Nothing else of client_data."""
        if not prompt_name or not isinstance(client_data, dict):
            return {}
        try:
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            prompt = self.context_builder.prompt_service.get_prompt_definition(company, prompt_name)
            keys = [str(field.get("data_key") or "") for field in (prompt.custom_fields or [])
                    if isinstance(field, dict)]
        except Exception as e:
            logging.warning(f"Could not read the fields of agent {prompt_name}: {e}")
            return {}
        return {key: str(client_data[key]) for key in keys
                if key and isinstance(client_data.get(key), (str, int, float)) and str(client_data[key]).strip()}

    @staticmethod
    def _add_instruction(user_turn_prompt: str, effective_question: str, instruction: str) -> tuple[str, str]:
        """The person's instruction for this run, in the agent's turn and in the
        question that is routed and logged."""
        user_turn_prompt = f"{user_turn_prompt}\n\n### Indicación del usuario para esta ejecución:\n{instruction}"
        try:
            logged = json.loads(effective_question)
        except (TypeError, ValueError):
            logged = None
        if isinstance(logged, dict):
            effective_question = json.dumps({**logged, "instruction": instruction}, default=str)
        return user_turn_prompt, effective_question

    def _history_turn_prompt(self, user_turn_prompt: str, attachment_plan: dict | None) -> str:
        """The turn as the history keeps it: the prompt plus the text of its native attachments.

        Native attachments go to the model beside the prompt, not in it, so the
        stored turn lost them and the next question about the file found
        nothing (seen in production: a 112k-token PDF turn followed by a 30k
        one). Their extracted text goes into the history instead.
        """
        native_attachments = (attachment_plan or {}).get("native_attachments") or []
        if not native_attachments:
            return user_turn_prompt
        try:
            attachments_context = self.context_builder.build_native_attachments_history_context(native_attachments)
        except Exception as e:
            # The turn is saved without them rather than not at all.
            logging.warning(f"Could not add the native attachments to the history: {e}")
            return user_turn_prompt
        if not attachments_context:
            return user_turn_prompt
        return f"{user_turn_prompt}\n{attachments_context}"

    #: Carries from the turn to its record which model's history holds it; never leaves llm_query.
    HISTORY_MODEL_KEY = "_history_model"

    def _record_conversation_turn(self, company_short_name: str, conversation, user_identifier: str, question: str,
                                  prompt_name: str | None, files: list | None, response: dict,
                                  prompt_params: dict | None = None) -> dict:
        """The turn, kept in its conversation: answered, failed or stopped."""
        response = response if isinstance(response, dict) else {}
        history_model = response.pop(self.HISTORY_MODEL_KEY, None)
        question_text = str(question or "") or str(prompt_name or "")
        attachments = [
            {"name": str(item.get("filename") or item.get("name") or "")}
            for item in (files or []) if isinstance(item, dict)
        ] or None
        common = {"question": question_text, "user_identifier": user_identifier, "prompt_name": prompt_name,
                  "attachments": attachments, "prompt_params": prompt_params}
        try:
            if response.get("cancelled"):
                user_message = self.conversation_service.append_cancelled_turn(conversation, **common)
                assistant_message = None
            elif response.get("error") or not response.get("valid_response", True):
                user_message, assistant_message = self.conversation_service.append_failed_turn(
                    conversation, error_message=str(response.get("error_message") or ""),
                    llm_query_id=response.get("query_id"), **common)
            else:
                user_message, assistant_message = self.conversation_service.append_turn(
                    conversation, answer_text=str(response.get("answer_text") or ""),
                    llm_query_id=response.get("query_id"), **common)
        except Exception as e:
            # The person got the answer; losing it from the conversation is logged, never raised.
            logging.exception(f"Could not record the turn in conversation {conversation.public_id}: {e}")
            user_message = assistant_message = None

        last_message = assistant_message or user_message
        if history_model and last_message is not None:
            # The turn is already in this model's history: the next one does not add it again.
            try:
                self.session_context.save_history_message_id(
                    company_short_name, user_identifier, last_message.id,
                    model=history_model, conversation_id=conversation.public_id)
            except Exception as e:
                logging.warning(f"Could not mark the history of conversation {conversation.public_id}: {e}")

        response["conversation_id"] = conversation.public_id
        response["conversation"] = conversation.to_dict()
        if user_message is not None:
            response["user_message_id"] = user_message.id
        if assistant_message is not None:
            response["assistant_message_id"] = assistant_message.id
        return response

    def _llm_query_turn(self,
                        company_short_name: str,
                        user_identifier: str,
                        model: Optional[str] = None,
                        llm_request_options: dict | None = None,
                        prompt_name: str = None,
                        question: str = '',
                        client_data: dict = {},
                        task_id: Optional[int] = None,
                        ignore_history: bool = False,
                        files: list = [],
                        input_files: list | None = None,
                        event_sink: ChatEventSink | None = None,
                        conversation=None,
                        instruction: str | None = None,
                        ) -> dict:
        stages = _TurnStages(company_short_name, prompt_name, task_id, self._STAGE_LOG_THRESHOLD_MS)
        try:
            execution_trace = self.build_execution_trace(
                prompt_name=prompt_name,
                client_data=client_data,
                input_files=input_files,
            )
            logging.debug(
                "llm_query entered company=%s prompt=%s task_id=%s",
                company_short_name,
                prompt_name or "-",
                task_id if task_id is not None else "-",
            )

            company = self.profile_repo.get_company_by_short_name(short_name=company_short_name)
            logging.debug(
                "llm_query company_resolved company=%s prompt=%s found=%s",
                company_short_name,
                prompt_name or "-",
                bool(company),
            )
            error_response = self._check_turn_request(
                company, company_short_name, user_identifier, prompt_name, question)
            if error_response:
                return error_response

            # output contract
            prompt_output_contract = self._resolve_prompt_output_contract(company, prompt_name)
            stages.log("prompt_output_contract")

            # A decision agent (BL-008) does not talk to an LLM: its template renders
            # the case and a decision model answers its questions. Every entry point
            # (chat, API, MCP, invocations, tasks) arrives here, so this is the one
            # place it is diverted.
            if prompt_output_contract.get("decision_spec") is not None:
                return self._run_decision_agent(
                    company=company,
                    user_identifier=user_identifier,
                    model=model,
                    prompt_name=prompt_name,
                    client_data=client_data,
                    task_id=task_id,
                    files=files,
                    prompt_output_contract=prompt_output_contract,
                    execution_trace=execution_trace,
                )
            is_agent_session_execution = self._is_agent_session_execution(
                prompt_name=prompt_name,
                client_data=client_data,
                prompt_output_contract=prompt_output_contract,
            )
            is_agent_execution = self._is_agentic_execution(prompt_output_contract) and not is_agent_session_execution
            effective_model = self._resolve_model(company_short_name, model, prompt_output_contract)
            error_response = self._check_turn_model(company_short_name, user_identifier, effective_model)
            if error_response:
                return error_response
            output_schema = self._build_output_text_schema_payload(
                company_short_name,
                effective_model,
                prompt_output_contract,
            )
            stages.log("output_contract_and_model")

            # attachment policy
            provider = self._get_provider(company_short_name, effective_model)
            prompt_output_contract["provider"] = provider
            attachment_plan = self._build_turn_attachment_plan(
                company_short_name=company_short_name,
                prompt_name=prompt_name,
                provider=provider,
                effective_model=effective_model,
                files=files,
                prompt_output_contract=prompt_output_contract,
                task_id=task_id,
                stages=stages,
            )
            if attachment_plan.get("errors"):
                attachment_errors = "; ".join(attachment_plan["errors"])
                logging.warning(
                    "Attachment policy rejected files for company '%s' prompt '%s': %s",
                    company_short_name,
                    prompt_name,
                    attachment_errors,
                )
                return {
                    "error": True,
                    "error_message": f"No se pudieron procesar los archivos adjuntos: {attachment_errors}",
                }

            # --- Build User-Facing Prompt (Delegated to Builder) ---
            user_turn_prompt, effective_question, images = self.context_builder.build_user_turn_prompt(
                company=company,
                user_identifier=user_identifier,
                client_data=client_data,
                files=attachment_plan.get("files_for_context", []),
                prompt_name=None if is_agent_session_execution else prompt_name,
                question=question
            )
            if instruction and not is_agent_session_execution:
                user_turn_prompt, effective_question = self._add_instruction(
                    user_turn_prompt, effective_question, instruction)
            stages.log("build_user_turn_prompt")

            if prompt_output_contract.get("schema") and (
                not output_schema or provider in ("gemini", "openai_compatible")
            ):
                user_turn_prompt = self._append_structured_schema_instruction(
                    user_turn_prompt=user_turn_prompt,
                    contract=prompt_output_contract,
                )

            tools, tool_router_metrics, user_turn_prompt = self._resolve_turn_tools(
                company=company,
                company_short_name=company_short_name,
                user_identifier=user_identifier,
                prompt_output_contract=prompt_output_contract,
                is_agent_execution=is_agent_execution,
                effective_question=effective_question,
                user_turn_prompt=user_turn_prompt,
                stages=stages,
            )
            context_as_system = self._sends_context_as_system(company_short_name)

            # --- History Management (Strategy Pattern) ---
            if is_agent_execution:
                history_handle = HistoryHandle(
                    company_short_name=company_short_name,
                    user_identifier=user_identifier,
                    type="stateless",
                    model=effective_model,
                    request_params={},
                )
            else:
                history_handle, error_response = self._ensure_valid_history(
                    company=company,
                    user_identifier=user_identifier,
                    effective_model=effective_model,
                    question=effective_question,
                    user_turn_prompt=user_turn_prompt,
                    ignore_history=ignore_history,
                    conversation=conversation,
                )
                if error_response:
                    return error_response
                stages.log("ensure_valid_history")

            memory_lookup_decision = self.memory_lookup_policy_service.resolve(
                question=effective_question,
                tools=tools,
                tool_router_metrics=tool_router_metrics,
            )
            stages.log("memory_lookup_policy")
            user_turn_prompt = self._append_memory_search_instruction(
                user_turn_prompt,
                memory_lookup_decision.should_suggest_memory_search,
            )

            if is_agent_execution:
                validation_error = self._validate_agent_resource_scope(prompt_output_contract, tools)
                if validation_error:
                    return {"error": True, "error_message": validation_error}

                user_turn_prompt, selected_system_prompt_keys = self._add_agent_context(
                    company_short_name=company_short_name,
                    user_identifier=user_identifier,
                    prompt_name=prompt_name,
                    tools=tools,
                    prompt_output_contract=prompt_output_contract,
                    effective_question=effective_question,
                    user_turn_prompt=user_turn_prompt,
                    history_handle=history_handle,
                    context_as_system=context_as_system,
                )
                stages.log("build_agent_system_context")
            else:
                if context_as_system:
                    history_handle.request_params = {
                        **history_handle.request_params,
                        "context_history": self._with_system_context(
                            history_handle.request_params.get("context_history")
                        ),
                    }
                selected_system_prompt_keys = self._chat_system_prompt_keys(
                    company, company_short_name, user_identifier, effective_question)
                stages.log("resolve_system_prompt_keys")

            if selected_system_prompt_keys:
                tool_router_metrics = dict(tool_router_metrics or {})
                tool_router_metrics["selected_system_prompt_keys"] = selected_system_prompt_keys

            text_overrides, reasoning_overrides, request_options_metadata = (
                self._resolve_prompt_request_overrides(
                    company_short_name=company_short_name,
                    effective_model=effective_model,
                    prompt_output_contract=prompt_output_contract,
                    runtime_request_options=llm_request_options,
                    ignore_history=ignore_history,
                    tools=tools,
                )
            )
            text_payload = dict(output_schema or {})
            text_payload.update(text_overrides or {})
            request_metadata = self._resolve_prompt_request_metadata(prompt_output_contract)

            execution_metadata = self._build_execution_metadata(
                company_short_name=company_short_name,
                prompt_name=prompt_name,
                provider=provider,
                client_data=client_data,
                tool_router_metrics=tool_router_metrics,
                context_as_system=context_as_system,
                memory_lookup_decision=memory_lookup_decision,
                prompt_output_contract=prompt_output_contract,
                request_options_metadata=request_options_metadata,
                request_metadata=request_metadata,
                attachment_plan=attachment_plan,
            )
            stages.request_source = execution_metadata.get("request_source")
            telemetry_request = self._resolve_telemetry_request(
                company_short_name=company_short_name,
                user_identifier=user_identifier,
                effective_model=effective_model,
                provider=provider,
                task_id=task_id,
                prompt_output_contract=prompt_output_contract,
                execution_metadata=execution_metadata,
                request_metadata=request_metadata,
            )
            stages.log("prepare_invoke")

            response, history_handle = self._invoke_llm_with_history(
                company=company,
                company_short_name=company_short_name,
                user_identifier=user_identifier,
                effective_model=effective_model,
                task_id=task_id,
                effective_question=effective_question,
                user_turn_prompt=user_turn_prompt,
                tools=tools,
                tool_choice_override=memory_lookup_decision.tool_choice_override,
                text_payload=text_payload,
                reasoning=reasoning_overrides,
                images=images,
                attachment_plan=attachment_plan,
                execution_metadata=execution_metadata,
                request_metadata=request_metadata,
                telemetry_request=telemetry_request,
                prompt_output_contract=prompt_output_contract,
                history_handle=history_handle,
                ignore_history=ignore_history,
                execution_trace=execution_trace,
                **({"event_sink": event_sink} if event_sink is not None else {}),
            )
            stages.log("invoke_with_history_recovery")

            if not response.get('valid_response'):
                response['error'] = True

            # save history using the manager passing the handle. A turn the
            # person stopped, even right as it finished, never reached them:
            # it stays out of the history (BL-023).
            turn_cancelled = event_sink is not None and event_sink.is_cancelled() is True
            if not is_agent_execution and not turn_cancelled:
                self.history_manager.update_history(
                    history_handle,
                    self._history_turn_prompt(user_turn_prompt, attachment_plan),
                    response,
                )
                if conversation is not None:
                    response[self.HISTORY_MODEL_KEY] = effective_model

            return response
        except TurnCancelled:
            return {'error': True, 'cancelled': True, "error_message": "cancelled"}
        except Exception as e:
            logging.exception(e)
            return {'error': True, "error_message": f"{str(e)}"}

    def _check_turn_request(self, company, company_short_name: str, user_identifier: str,
                            prompt_name: str | None, question: str) -> dict | None:
        """The error that stops the turn before anything is prepared, or None."""
        if not company:
            return {"error": True,
                    "error_message": self.i18n_service.t('errors.company_not_found',
                                                         company_short_name=company_short_name)}

        if not prompt_name and not question:
            return {"error": True,
                    "error_message": self.i18n_service.t('services.start_query')}

        # Using an agent is a level-1 permission over it (BL-010, Fase 1): the chat,
        # the API and MCP all run through here.
        if prompt_name and not access.can(company_short_name, user_identifier, access.USE, "agent", prompt_name):
            return {"error": True, "status_code": 403,
                    "error_message": self.i18n_service.t('errors.access.agent_denied', prompt_name=prompt_name)}
        return None

    def _check_turn_model(self, company_short_name: str, user_identifier: str,
                          effective_model: str | None) -> dict | None:
        """The error of a model this person, or this kind of turn, cannot use; or None."""
        # Using a model is a level-1 permission over it (BL-010, Fase 2).
        if effective_model and not access.can(company_short_name, user_identifier, access.USE, "model",
                                              effective_model):
            return {"error": True, "status_code": 403,
                    "error_message": self.i18n_service.t('errors.access.model_denied', model=effective_model)}
        if effective_model and is_decision_model(
            self.configuration_service.get_llm_model_config(company_short_name, effective_model)
        ):
            return {"error": True,
                    "error_message": f"Model '{effective_model}' is a decision model: it only runs decision agents."}
        return None

    def _build_turn_attachment_plan(self, *, company_short_name: str, prompt_name: str | None, provider: str,
                                    effective_model: str, files: list | None, prompt_output_contract: dict,
                                    task_id: int | None, stages: "_TurnStages") -> dict:
        """Which files go to the model as they are and which as extracted text."""
        policy = self._resolve_effective_attachment_policy(
            company_short_name=company_short_name,
            prompt_output_contract=prompt_output_contract,
            prompt_name=prompt_name,
        )
        attachment_plan = {
            "files_for_context": files or [],
            "native_attachments": [],
            "errors": [],
            "policy": policy,
            "capabilities": {},
            "stats": {
                "total_files": len(files or []),
                "native_sent_count": 0,
                "extract_candidates": len(files or []),
                "fallback_to_extract": 0,
                "errors": 0,
            },
        }
        if self.attachment_policy_service:
            attachment_plan = self.attachment_policy_service.build_attachment_plan(
                company_short_name=company_short_name,
                provider=provider,
                files=files or [],
                policy=policy,
                model=effective_model,
            )
        stages.log("attachment_plan")

        logging.debug(
            "Attachment plan task=%s prompt='%s' provider=%s policy=%s total_files=%s files_for_context=%s native_attachments=%s native_names=%s context_names=%s",
            task_id if task_id is not None else "-",
            prompt_name or "-",
            provider,
            attachment_plan.get("policy", {}),
            attachment_plan.get("stats", {}).get("total_files"),
            len(attachment_plan.get("files_for_context", []) or []),
            len(attachment_plan.get("native_attachments", []) or []),
            [str(item.get("name") or item.get("filename") or "").strip() for item in (attachment_plan.get("native_attachments", []) or [])],
            [str(item.get("filename") or item.get("name") or "").strip() for item in (attachment_plan.get("files_for_context", []) or [])],
        )
        return attachment_plan

    def _resolve_turn_tools(self, *, company, company_short_name: str, user_identifier: str,
                            prompt_output_contract: dict, is_agent_execution: bool, effective_question: str,
                            user_turn_prompt: str, stages: "_TurnStages") -> tuple[list, dict | None, str]:
        """(tools, metrics of their selection, the prompt with what it must say about them)."""
        # get the tools availables for this company
        tools = self.tool_service.get_tools_for_llm(company, user_identifier=user_identifier)
        stages.log("load_tools")
        tools, tool_router_metrics = self._apply_prompt_tool_policy(
            company_short_name=company_short_name,
            prompt_output_contract=prompt_output_contract,
            tools=tools,
            include_forced_tools=not is_agent_execution,
        )
        stages.log("apply_prompt_tool_policy")
        if tool_router_metrics is None:
            tools, tool_router_metrics = self._select_tools_for_llm_with_metrics(
                company_short_name=company_short_name,
                company=company,
                user_identifier=user_identifier,
                question=effective_question,
                tools=tools,
            )
            stages.log("tool_router")
        else:
            user_turn_prompt = self._append_effective_tools_instruction(
                user_turn_prompt,
                tools,
                explicit_only=True,
            )
            stages.log("append_effective_tools_instruction")
        return tools, tool_router_metrics, user_turn_prompt

    def _add_agent_context(self, *, company_short_name: str, user_identifier: str, prompt_name: str | None,
                           tools: list, prompt_output_contract: dict, effective_question: str,
                           user_turn_prompt: str, history_handle: HistoryHandle,
                           context_as_system: bool) -> tuple[str, list[str]]:
        """Adds the agent's context to the turn: (prompt, selected system prompt keys). Raises when it cannot be built."""
        try:
            agent_system_context, _, selected_system_prompt_keys = (
                self.context_builder.build_agent_system_context(
                    company_short_name=company_short_name,
                    user_identifier=user_identifier,
                    prompt_name=prompt_name,
                    enabled_tools=tools,
                    prompt_output_contract=prompt_output_contract,
                    query_text=effective_question,
                )
            )
        except Exception as e:
            # Without its context the agent would answer without its rules, its SQL
            # sources or its collections, and nobody would know: the run fails.
            logging.error("Agent '%s' of '%s' not run, its context could not be built: %s",
                          prompt_name, company_short_name, e)
            raise RuntimeError(
                self.i18n_service.t('errors.services.agent_context_failed', prompt_name=prompt_name)) from e
        if context_as_system and agent_system_context:
            history_handle.request_params = {
                "context_history": [{"role": "system", "content": agent_system_context}]
            }
        else:
            user_turn_prompt = self._prepend_agent_runtime_context(
                user_turn_prompt,
                agent_system_context,
            )
        return user_turn_prompt, self._normalize_selected_system_prompt_keys(selected_system_prompt_keys)

    def _chat_system_prompt_keys(self, company, company_short_name: str, user_identifier: str,
                                 effective_question: str) -> list[str]:
        """The system prompts behind the chat's context, for the stats; never stops the turn."""
        selected_system_prompt_keys = []
        try:
            selected_system_prompt_keys = self._normalize_selected_system_prompt_keys(
                self.session_context.get_selected_system_prompt_keys(
                    company_short_name,
                    user_identifier,
                )
            )
        except Exception as e:
            logging.debug(
                "Could not read selected system prompt keys from session telemetry cache (company='%s'): %s",
                company_short_name,
                e,
            )
        if selected_system_prompt_keys:
            return selected_system_prompt_keys

        try:
            selected_system_prompt_keys = self._normalize_selected_system_prompt_keys(
                self.context_builder.get_selected_system_prompt_keys(
                    company,
                    query_text=effective_question,
                )
            )
            self.session_context.save_selected_system_prompt_keys(
                company_short_name,
                user_identifier,
                selected_system_prompt_keys,
            )
            return selected_system_prompt_keys
        except Exception as e:
            logging.debug(
                "Could not resolve selected system prompt keys for telemetry (company='%s'): %s",
                company_short_name,
                e,
            )
            return []

    def _build_execution_metadata(self, *, company_short_name: str, prompt_name: str | None, provider: str,
                                  client_data: dict | None, tool_router_metrics: dict | None,
                                  context_as_system: bool, memory_lookup_decision, prompt_output_contract: dict,
                                  request_options_metadata: dict, request_metadata: dict | None,
                                  attachment_plan: dict) -> dict:
        """How the turn was resolved, kept in the query's stats."""
        safe_client_data = client_data if isinstance(client_data, dict) else {}
        execution_metadata = {"tool_router": tool_router_metrics}
        if context_as_system:
            execution_metadata["system_context_role"] = "system"
        request_source = str(safe_client_data.get("source") or "").strip().lower() or None
        if request_source:
            execution_metadata["request_source"] = request_source
        communication_context = safe_client_data.get("_communication")
        communication_channel = ""
        if isinstance(communication_context, dict):
            communication_channel = str(communication_context.get("channel") or "").strip().lower()
        delivery_channel = str(safe_client_data.get("channel") or communication_channel or "").strip().lower() or None
        if delivery_channel:
            execution_metadata["delivery_channel"] = delivery_channel
        if memory_lookup_decision.reason:
            execution_metadata["tool_policy"] = {
                "tool_choice_override": memory_lookup_decision.tool_choice_override,
                "should_suggest_memory_search": memory_lookup_decision.should_suggest_memory_search,
                "reason": memory_lookup_decision.reason,
            }
            if memory_lookup_decision.confidence is not None:
                execution_metadata["tool_policy"]["confidence"] = memory_lookup_decision.confidence
            if memory_lookup_decision.metadata:
                execution_metadata["tool_policy"]["metadata"] = memory_lookup_decision.metadata
        if prompt_output_contract.get("schema"):
            execution_metadata["structured_output"] = {
                "enabled": True,
                "schema_mode": prompt_output_contract.get("schema_mode", "best_effort"),
                "response_mode": prompt_output_contract.get("response_mode", "chat_compatible"),
                "provider": provider,
            }
        if (
            request_options_metadata.get("requested")
            or request_options_metadata.get("applied")
            or request_options_metadata.get("ignored")
            or request_options_metadata.get("store_forced_reason")
        ):
            execution_metadata["llm_request_options"] = request_options_metadata
        if request_metadata:
            execution_metadata["request_metadata"] = request_metadata
        execution_metadata["attachments"] = {
            "policy": attachment_plan.get("policy", {}),
            "stats": attachment_plan.get("stats", {}),
            "provider": provider,
            "company_defaults": self._resolve_company_attachment_defaults(company_short_name, prompt_name=prompt_name),
        }
        return execution_metadata

    def preview_prompt_context(self,
                               company_short_name: str,
                               user_identifier: str,
                               prompt_name: str,
                               *,
                               client_data: dict | None = None,
                               question: str = "") -> dict:
        try:
            company = self.profile_repo.get_company_by_short_name(short_name=company_short_name)
            if not company:
                return {
                    "error": True,
                    "status_code": 404,
                    "error_message": self.i18n_service.t(
                        'errors.company_not_found',
                        company_short_name=company_short_name,
                    ),
                }

            if not prompt_name:
                return {
                    "error": True,
                    "status_code": 400,
                    "error_message": "Prompt name is required.",
                }

            prompt_output_contract = self._resolve_prompt_output_contract(company, prompt_name)
            if not prompt_output_contract:
                return {
                    "error": True,
                    "status_code": 404,
                    "error_message": "Prompt not found.",
                }

            safe_client_data = client_data if isinstance(client_data, dict) else {}
            effective_model = self._resolve_model(company_short_name, None, prompt_output_contract)
            output_schema = self._build_output_text_schema_payload(
                company_short_name,
                effective_model,
                prompt_output_contract,
            )
            provider = self._get_provider(company_short_name, effective_model)

            user_turn_prompt, effective_question, _images = self.context_builder.build_user_turn_prompt(
                company=company,
                user_identifier=user_identifier,
                client_data=safe_client_data,
                files=[],
                prompt_name=prompt_name,
                question=question or "",
            )

            if prompt_output_contract.get("schema") and (
                not output_schema or provider in ("gemini", "openai_compatible")
            ):
                user_turn_prompt = self._append_structured_schema_instruction(
                    user_turn_prompt=user_turn_prompt,
                    contract=prompt_output_contract,
                )

            is_agent_execution = self._is_agentic_execution(prompt_output_contract)
            tools = self.tool_service.get_tools_for_llm(company, user_identifier=user_identifier)
            tools, tool_router_metrics = self._apply_prompt_tool_policy(
                company_short_name=company_short_name,
                prompt_output_contract=prompt_output_contract,
                tools=tools,
                include_forced_tools=not is_agent_execution,
            )
            if tool_router_metrics is None:
                tools, tool_router_metrics = self._select_tools_for_llm_with_metrics(
                    company_short_name=company_short_name,
                    company=company,
                    user_identifier=user_identifier,
                    question=effective_question,
                    tools=tools,
                )
            else:
                user_turn_prompt = self._append_effective_tools_instruction(
                    user_turn_prompt,
                    tools,
                    explicit_only=True,
                )

            memory_lookup_decision = self.memory_lookup_policy_service.resolve(
                question=effective_question,
                tools=tools,
                tool_router_metrics=tool_router_metrics,
            )
            user_turn_prompt = self._append_memory_search_instruction(
                user_turn_prompt,
                memory_lookup_decision.should_suggest_memory_search,
            )

            runtime_context = ""
            selected_system_prompt_keys: list[str] = []
            preview_note = None

            if is_agent_execution:
                validation_error = self._validate_agent_resource_scope(prompt_output_contract, tools)
                if validation_error:
                    return {
                        "error": True,
                        "status_code": 400,
                        "error_message": validation_error,
                    }

                runtime_context, _, selected_system_prompt_keys = self.context_builder.build_agent_system_context(
                    company_short_name=company_short_name,
                    user_identifier=user_identifier,
                    prompt_name=prompt_name,
                    enabled_tools=tools,
                    prompt_output_contract=prompt_output_contract,
                    query_text=effective_question,
                )
                final_input_preview = self._prepend_agent_runtime_context(
                    user_turn_prompt,
                    runtime_context,
                )
                if self._sends_context_as_system(company_short_name):
                    preview_note = "The agent runtime context travels apart, as the system message."
                history_type = "stateless"
            else:
                runtime_context, _, selected_system_prompt_keys = self.context_builder.build_system_context(
                    company_short_name,
                    user_identifier,
                    query_text=effective_question,
                )
                final_input_preview = (
                    "### Chat Runtime Context\n"
                    f"{runtime_context}\n\n"
                    "### Chat Turn\n"
                    f"{user_turn_prompt}"
                ) if runtime_context else user_turn_prompt
                history_type = HistoryManagerService.TYPE_CLIENT_SIDE
                preview_note = (
                    "This conversational preview shows the logical system context and turn. "
                    "The context travels as the first message of the conversation history."
                )

            token_count = 0
            try:
                token_count = int(self.llm_client.count_tokens(final_input_preview or ""))
            except Exception:
                token_count = 0

            selected_system_prompt_keys = self._normalize_selected_system_prompt_keys(
                selected_system_prompt_keys
            )

            return {
                "prompt_name": prompt_name,
                "execution_mode": prompt_output_contract.get("execution_mode") or "conversational",
                "agent_role": prompt_output_contract.get("agent_role") or "workspace_chat",
                "response_mode": prompt_output_contract.get("response_mode") or "chat_compatible",
                "history_type": history_type,
                "provider": provider,
                "effective_model": effective_model,
                "tool_policy": self._normalize_prompt_tool_policy(prompt_output_contract.get("tool_policy")),
                "context_policy": PromptService.normalize_context_policy(
                    prompt_output_contract.get("context_policy"),
                    prompt_output_contract.get("agent_role"),
                ),
                "resource_bindings": list(prompt_output_contract.get("resource_bindings") or []),
                "selected_system_prompt_keys": selected_system_prompt_keys,
                "tool_names": self._get_tool_names(tools),
                "tool_router": tool_router_metrics or {},
                "memory_lookup": {
                    "tool_choice_override": memory_lookup_decision.tool_choice_override,
                    "should_suggest_memory_search": memory_lookup_decision.should_suggest_memory_search,
                    "reason": memory_lookup_decision.reason,
                    "confidence": memory_lookup_decision.confidence,
                    "metadata": memory_lookup_decision.metadata,
                },
                "token_count": token_count,
                "runtime_context": runtime_context or "",
                "user_turn_prompt": user_turn_prompt,
                "final_input_preview": final_input_preview,
                "note": preview_note,
            }
        except Exception as e:
            logging.exception(e)
            return {'error': True, "status_code": 500, "error_message": f"{str(e)}"}

    def preview_chat_context(self,
                             company_short_name: str,
                             user_identifier: str,
                             *,
                             question: str = "") -> dict:
        try:
            company = self.profile_repo.get_company_by_short_name(short_name=company_short_name)
            if not company:
                return {
                    "error": True,
                    "status_code": 404,
                    "error_message": self.i18n_service.t(
                        'errors.company_not_found',
                        company_short_name=company_short_name,
                    ),
                }

            effective_model = self._resolve_model(company_short_name, None, {})
            provider = self._get_provider(company_short_name, effective_model)
            history_type = HistoryManagerService.TYPE_CLIENT_SIDE
            tools = self.tool_service.get_tools_for_llm(company, user_identifier=user_identifier)
            runtime_context, _user_profile, selected_system_prompt_keys = self.context_builder.build_system_context(
                company_short_name,
                user_identifier,
                query_text=question or None,
            )
            selected_system_prompt_keys = self._normalize_selected_system_prompt_keys(
                selected_system_prompt_keys
            )

            context_version = ""
            cached_context_version = ""
            if runtime_context:
                context_version = self.context_builder.compute_context_version(runtime_context)
            try:
                cached_context_version = str(
                    self.session_context.get_context_version(company_short_name, user_identifier) or ""
                ).strip()
            except Exception:
                cached_context_version = ""
            token_count = 0
            try:
                token_count = int(self.llm_client.count_tokens(runtime_context or ""))
            except Exception:
                token_count = 0

            return {
                "mode": "chat",
                "execution_mode": "conversational",
                "response_mode": "chat_compatible",
                "history_type": history_type,
                "provider": provider,
                "effective_model": effective_model,
                "selected_system_prompt_keys": selected_system_prompt_keys,
                "tool_names": self._get_tool_names(tools),
                "context_version": context_version,
                "cached_context_version": cached_context_version,
                "token_count": token_count,
                "context": runtime_context or "",
            }
        except Exception as e:
            logging.exception(e)
            return {'error': True, "status_code": 500, "error_message": f"{str(e)}"}
