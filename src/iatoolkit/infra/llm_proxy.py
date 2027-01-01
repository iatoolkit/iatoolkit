# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.


from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.infra.llm_providers.openai_adapter import OpenAIAdapter
from iatoolkit.infra.llm_providers.gemini_adapter import GeminiAdapter
from iatoolkit.infra.llm_providers.openai_compatible_chat_adapter import OpenAICompatibleChatAdapter
from iatoolkit.infra.llm_providers.openrouter_adapter import OpenRouterAdapter
from iatoolkit.infra.llm_providers.anthropic_adapter import AnthropicAdapter
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.common.util import Utility
from iatoolkit.infra.llm_response import LLMResponse
from iatoolkit.common.model_registry import ModelRegistry, direct_deepseek_error
from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.common.secret_resolver import resolve_secret
from iatoolkit.infra.llm_gateway_resolver import LLMGatewayResolver
from iatoolkit.services.telemetry_service import NoopTelemetryService

from openai import OpenAI, Timeout         # For OpenAI and xAI (OpenAI-compatible)

from typing import Dict, List, Any, Tuple
import os
import threading
import logging
from injector import inject


class LLMProxy:
    """
    Proxy for routing calls to the correct LLM adapter and managing the creation of LLM clients.
    """

    # Class-level cache for low-level clients (per provider + API key)
    _clients_cache: Dict[Tuple[Any, ...], Any] = {}
    _clients_cache_lock = threading.Lock()

    # Provider identifiers
    PROVIDER_OPENAI = "openai"
    PROVIDER_GEMINI = "gemini"
    PROVIDER_XAI = "xai"
    PROVIDER_ANTHROPIC = "anthropic"
    PROVIDER_OPENAI_COMPATIBLE = "openai_compatible"
    PROVIDER_OPENROUTER = "openrouter"
    DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
    DEFAULT_READ_TIMEOUT_SECONDS = 300.0
    DEFAULT_MAX_RETRIES = 0

    @inject
    def __init__(
        self,
        util: Utility,
        configuration_service: ConfigurationService,
        model_registry: ModelRegistry,
        secret_provider: SecretProvider,
        gateway_resolver: LLMGatewayResolver | None = None,
        telemetry_service=None,
    ):
        """
        Init a new instance of the proxy. It can be a base factory or a working instance with configured clients.
        Pre-built clients can be injected for tests or special environments.
        """
        self.util = util
        self.configuration_service = configuration_service
        self.model_registry = model_registry
        self.secret_provider = secret_provider
        self.gateway_resolver = gateway_resolver or LLMGatewayResolver(
            configuration_service=configuration_service,
            secret_provider=secret_provider,
        )
        self._telemetry_service = telemetry_service

        # adapter cache by (provider, api_key, base_url)
        self.adapters: Dict[Tuple[Any, ...], Any] = {}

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

    @staticmethod
    def _release_database_transaction() -> None:
        """
        Hands the request's database connection back to the pool before the
        provider call. Resolved lazily, like telemetry: the proxy is also built
        outside a running toolkit (tests, scripts), where there is nothing to
        release.
        """
        try:
            from iatoolkit import current_iatoolkit
            from iatoolkit.repositories.database_manager import DatabaseManager

            db_manager = current_iatoolkit().get_injector().get(DatabaseManager)
        except Exception:
            return
        db_manager.release_idle_transaction()

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------

    def create_response(self, company_short_name: str, model: str, input: List[Dict], **kwargs) -> LLMResponse:
        """
        Route the call to the correct adapter based on the model name.
        This method is the single entry point used by the rest of the application.
        """
        if not company_short_name:
            raise IAToolkitException(
                IAToolkitException.ErrorType.API_KEY,
                "company_short_name is required in kwargs to resolve LLM credentials."
            )

        telemetry_request = kwargs.pop("telemetry_request", None)
        telemetry_execution = kwargs.pop("telemetry_execution", None)
        # Live text of a chat turn (BL-023). Taken out before the request
        # overrides so it never reaches a provider as a request parameter, and
        # handed only to adapters that stream; the rest answer as always.
        stream_callbacks = kwargs.pop("stream_callbacks", None)

        # Determine the provider based on the model name
        provider = self._resolve_provider_for_company_model(
            company_short_name=company_short_name,
            model=model,
        )
        model_config = self.configuration_service.get_llm_model_config(company_short_name, model) or {}
        provider_config = self.configuration_service.get_llm_provider_config(company_short_name, provider) or {}

        adapter = self._get_or_create_adapter(
            provider=provider,
            company_short_name=company_short_name,
            telemetry_request=telemetry_request,
            model_config=model_config,
        )

        request_kwargs = self._apply_provider_request_overrides(
            provider=provider,
            provider_config=provider_config,
            request_kwargs=kwargs,
        )
        request_kwargs = self._apply_model_request_overrides(
            provider=provider,
            model_config=model_config,
            request_kwargs=request_kwargs,
        )
        request_kwargs = self._apply_provider_default_routing(
            provider=provider,
            provider_config=provider_config,
            request_kwargs=request_kwargs,
        )
        request_kwargs = self._apply_company_request_defaults(
            company_short_name=company_short_name,
            model=model,
            provider=provider,
            request_kwargs=request_kwargs,
        )
        request_kwargs = self._apply_model_capabilities(
            model=model,
            provider=provider,
            model_config=model_config,
            request_kwargs=request_kwargs,
        )
        if telemetry_execution is not None:
            request_kwargs["telemetry_execution"] = telemetry_execution
        # Never a provider-level `stream` from a company or model override: the
        # adapters read whole responses unless they stream on purpose.
        request_kwargs.pop("stream", None)
        request_kwargs.pop("stream_options", None)
        if stream_callbacks is not None and getattr(adapter, "supports_streaming", False):
            request_kwargs["stream_callbacks"] = stream_callbacks

        # Everything the call needs from the database is resolved by now; the
        # model can take minutes, and the connection should not wait with it.
        self._release_database_transaction()

        # Delegate to the adapter (OpenAI, Gemini, OpenRouter, Anthropic, etc.)
        return adapter.create_response(
            model=self._wire_model(model, model_config),
            input=input,
            **request_kwargs,
        )

    def resolve_client_config(
        self,
        company_short_name: str,
        provider: str,
        model_config: Dict[str, Any] | None = None,
    ) -> dict:
        """The credentials, endpoint, headers and timeouts a call to `provider` uses.

        Public for the callers that reach a provider outside the chat adapters —
        the decision models (BL-008) are served by OpenRouter on an endpoint the
        OpenAI SDK does not speak — so they pay with the same key, through the
        same gateway and with the same timeouts as every other call.
        """
        return self._get_client_config(company_short_name, provider, model_config=model_config)

    @staticmethod
    def wire_model(model: str, model_config: Dict[str, Any] | None) -> str:
        return LLMProxy._wire_model(model, model_config)

    def describe_transport(self, company_short_name: str, model: str) -> str:
        provider = self._resolve_provider_for_company_model(
            company_short_name=company_short_name,
            model=model,
        )
        gateway_cfg = self.configuration_service.get_llm_gateway_config(company_short_name, provider) or {}
        if not isinstance(gateway_cfg, dict) or gateway_cfg.get("enabled") is not True:
            return "direct"

        vendor = str(gateway_cfg.get("vendor") or "").strip().lower()
        mode = str(gateway_cfg.get("mode") or "provider_native").strip().lower() or "provider_native"
        if not vendor:
            return "direct"
        return f"{vendor}/{mode}"

    def describe_provider(self, company_short_name: str, model: str) -> str:
        return self._resolve_provider_for_company_model(
            company_short_name=company_short_name,
            model=model,
        )

    # -------------------------------------------------------------------------
    # Provider resolution
    # -------------------------------------------------------------------------

    def _resolve_provider_from_model(self, model: str) -> str:
        """
        Determine which provider must be used for a given model name.
        This uses Utility helper methods, so you can keep all naming logic in one place.
        """
        provider_key = self.model_registry.get_provider(model)

        if provider_key == "openai":
            return self.PROVIDER_OPENAI
        if provider_key == "gemini":
            return self.PROVIDER_GEMINI
        if provider_key == "xai":
            return self.PROVIDER_XAI
        if provider_key == "anthropic":
            return self.PROVIDER_ANTHROPIC
        if provider_key == "openrouter":
            return self.PROVIDER_OPENROUTER

        if str(model or "").strip().lower().startswith("deepseek"):
            raise IAToolkitException(IAToolkitException.ErrorType.MODEL, direct_deepseek_error(model))

        raise IAToolkitException(
            IAToolkitException.ErrorType.MODEL,
            f"Unknown or unsupported model: {model}"
        )

    def _resolve_provider_for_company_model(self, company_short_name: str, model: str) -> str:
        model_config = self.configuration_service.get_llm_model_config(company_short_name, model) or {}
        configured_provider = str(model_config.get("provider") or "").strip().lower()
        if configured_provider == "deepseek":
            raise IAToolkitException(IAToolkitException.ErrorType.MODEL, direct_deepseek_error(model))
        if configured_provider:
            return configured_provider
        return self._resolve_provider_from_model(model)

    # -------------------------------------------------------------------------
    # Adapter management
    # -------------------------------------------------------------------------

    def _get_or_create_adapter(
        self,
        provider: str,
        company_short_name: str,
        telemetry_request: Dict[str, Any] | None = None,
        model_config: Dict[str, Any] | None = None,
    ) -> Any:
        """
        Return an adapter instance for the given provider.
        If none exists yet, create it using a cached or new low-level client.

        ``model_config`` is threaded through because whose key pays is decided
        per model, not per provider: a company can resell one model through the
        platform and fund another with a key of its own, and both may be served
        by the same provider. The client cache is keyed by the resolved api key,
        so two models of one provider on different keys get different clients
        instead of sharing the first one created.
        """
        client_config = self._get_client_config(company_short_name, provider, model_config=model_config)
        api_key = client_config["api_key"]
        base_url = client_config.get("base_url") or ""
        default_headers = client_config.get("default_headers") or {}
        connect_timeout_seconds = client_config["connect_timeout_seconds"]
        read_timeout_seconds = client_config["read_timeout_seconds"]
        max_retries = client_config["max_retries"]
        client = self._get_or_create_client(
            provider,
            api_key,
            base_url=base_url,
            default_headers=default_headers,
            connect_timeout_seconds=connect_timeout_seconds,
            read_timeout_seconds=read_timeout_seconds,
            max_retries=max_retries,
        )

        wrapped_client = self.telemetry_service.wrap_client_for_request(
            llm_provider=provider,
            client=client,
            request=telemetry_request,
        )
        if wrapped_client is not client:
            return self._build_adapter(provider, wrapped_client)

        adapter_cache_key = (
            provider,
            api_key or "",
            base_url,
            tuple(sorted(default_headers.items())),
            connect_timeout_seconds,
            read_timeout_seconds,
            max_retries,
        )

        if adapter_cache_key in self.adapters and self.adapters[adapter_cache_key] is not None:
            return self.adapters[adapter_cache_key]

        adapter = self._build_adapter(provider, client)
        self.adapters[adapter_cache_key] = adapter
        return adapter

    def _build_adapter(self, provider: str, client: Any) -> Any:
        if provider == self.PROVIDER_OPENAI:
            return OpenAIAdapter(client)
        if provider == self.PROVIDER_GEMINI:
            return GeminiAdapter(client)
        if provider == self.PROVIDER_OPENAI_COMPATIBLE:
            return OpenAICompatibleChatAdapter(client, provider_label="OpenAI-compatible")
        if provider == self.PROVIDER_OPENROUTER:
            return OpenRouterAdapter(client)
        if provider == self.PROVIDER_ANTHROPIC:
            return AnthropicAdapter(client)

        raise IAToolkitException(
            IAToolkitException.ErrorType.MODEL,
            f"Provider not supported in _get_or_create_adapter: {provider}"
        )

    def _apply_provider_request_overrides(
        self,
        provider: str,
        provider_config: Dict[str, Any],
        request_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        effective_kwargs = dict(request_kwargs or {})

        if provider not in {self.PROVIDER_OPENAI_COMPATIBLE, self.PROVIDER_OPENROUTER}:
            return effective_kwargs

        if provider_config.get("disable_tools") is True:
            if effective_kwargs.get("tools"):
                effective_kwargs["tools"] = []
            if "tool_choice" in effective_kwargs:
                effective_kwargs["tool_choice"] = None

        return effective_kwargs

    def _apply_model_request_overrides(
        self,
        provider: str,
        model_config: Dict[str, Any],
        request_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        effective_kwargs = dict(request_kwargs or {})

        if provider != self.PROVIDER_OPENROUTER or not isinstance(model_config, dict):
            return effective_kwargs

        model_runtime_config = model_config.get("config")
        if not isinstance(model_runtime_config, dict):
            return effective_kwargs

        openrouter_provider = model_runtime_config.get("routing")
        if not isinstance(openrouter_provider, dict) or not openrouter_provider:
            return effective_kwargs

        existing_provider = effective_kwargs.get("provider")
        if isinstance(existing_provider, dict):
            merged_provider = dict(openrouter_provider)
            merged_provider.update(existing_provider)
            effective_kwargs["provider"] = merged_provider
        elif existing_provider is None:
            effective_kwargs["provider"] = dict(openrouter_provider)

        return effective_kwargs

    def _apply_provider_default_routing(
        self,
        provider: str,
        provider_config: Dict[str, Any],
        request_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Company-wide OpenRouter routing default, configured once under
        `llm.openrouter.routing` instead of repeated on every model.
        Applied after model-level routing so precedence stays
        caller-explicit > per-model routing > this provider-wide default.
        """
        effective_kwargs = dict(request_kwargs or {})

        if provider != self.PROVIDER_OPENROUTER or not isinstance(provider_config, dict):
            return effective_kwargs

        default_routing = provider_config.get("routing")
        if not isinstance(default_routing, dict) or not default_routing:
            return effective_kwargs

        existing_provider = effective_kwargs.get("provider")
        if isinstance(existing_provider, dict):
            merged_provider = dict(default_routing)
            merged_provider.update(existing_provider)
            effective_kwargs["provider"] = merged_provider
        elif existing_provider is None:
            effective_kwargs["provider"] = dict(default_routing)

        return effective_kwargs

    def _apply_company_request_defaults(
        self,
        company_short_name: str,
        model: str,
        provider: str,
        request_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        effective_kwargs = dict(request_kwargs or {})

        get_capabilities_fn = getattr(self.model_registry, "get_capabilities", None)
        capabilities = (
            get_capabilities_fn(model, provider=provider)
            if callable(get_capabilities_fn)
            else None
        )
        if not isinstance(capabilities, dict):
            capabilities = {}

        supports_reasoning_effort = bool(
            capabilities.get("supports_reasoning_effort", provider in {
                self.PROVIDER_OPENAI,
                self.PROVIDER_XAI,
                self.PROVIDER_OPENROUTER,
                self.PROVIDER_ANTHROPIC,
                self.PROVIDER_GEMINI,
            })
        )
        if not supports_reasoning_effort:
            return effective_kwargs

        explicit_reasoning_effort = str(effective_kwargs.get("reasoning_effort") or "").strip().lower()
        if explicit_reasoning_effort:
            return effective_kwargs

        request_defaults = self.configuration_service.get_llm_request_defaults(
            company_short_name, model
        ) or {}
        default_reasoning = dict(request_defaults.get("reasoning") or {})
        default_reasoning_effort = str(default_reasoning.get("effort") or "").strip().lower()
        if not default_reasoning_effort:
            # Nothing configured by the company: the platform's own default.
            default_reasoning_effort = self._platform_reasoning_effort(model)
        if not default_reasoning_effort:
            return effective_kwargs

        current_reasoning = effective_kwargs.get("reasoning")
        if current_reasoning is None:
            effective_kwargs["reasoning"] = {"effort": default_reasoning_effort}
            return effective_kwargs

        if not isinstance(current_reasoning, dict):
            return effective_kwargs

        current_reasoning_effort = str(current_reasoning.get("effort") or "").strip().lower()
        if current_reasoning_effort:
            return effective_kwargs

        merged_reasoning = dict(current_reasoning)
        merged_reasoning["effort"] = default_reasoning_effort
        effective_kwargs["reasoning"] = merged_reasoning
        return effective_kwargs

    def _platform_reasoning_effort(self, model: str) -> str:
        get_defaults_fn = getattr(self.model_registry, "get_request_defaults", None)
        defaults = get_defaults_fn(model) if callable(get_defaults_fn) else None
        reasoning = defaults.get("reasoning") if isinstance(defaults, dict) else None
        return str((reasoning or {}).get("effort") or "").strip().lower()

    def _apply_model_capabilities(
        self,
        model: str,
        provider: str,
        model_config: Dict[str, Any] | None,
        request_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Drops the parameters the model itself does not accept (BL-009, Fase F).

        The steps before this one decide by provider: every OpenAI model gets a
        reasoning effort and a verbosity, which a model that does not reason
        (gpt-4.1, gpt-5-chat) refuses. When the catalogue knows the model, its
        `supported_parameters` have the last word. When it does not, nothing
        changes: the provider's rules stay as they were.
        """
        catalog_capabilities = ModelRegistry.catalog_capabilities(model_config)
        if catalog_capabilities is None:
            return request_kwargs

        capabilities = self.model_registry.get_capabilities(
            model, provider=provider, capabilities=catalog_capabilities
        )
        effective_kwargs = dict(request_kwargs or {})
        if not capabilities.get("supports_reasoning_effort"):
            effective_kwargs.pop("reasoning", None)
            effective_kwargs.pop("reasoning_effort", None)
        if not capabilities.get("supports_text_verbosity"):
            text = effective_kwargs.get("text")
            if isinstance(text, dict) and "verbosity" in text:
                effective_kwargs["text"] = {key: value for key, value in text.items() if key != "verbosity"}
        if provider == self.PROVIDER_OPENAI:
            # Whether the model's reasoning can travel between calls: the adapter
            # asks for it only then, instead of guessing from the model's name.
            effective_kwargs["carries_reasoning"] = bool(capabilities.get("supports_reasoning_effort"))
        return effective_kwargs

    # -------------------------------------------------------------------------
    # Client cache
    # -------------------------------------------------------------------------

    def _get_or_create_client(
        self,
        provider: str,
        api_key: str | None,
        base_url: str = "",
        default_headers: Dict[str, str] | None = None,
        *,
        connect_timeout_seconds: float | None = None,
        read_timeout_seconds: float | None = None,
        max_retries: int | None = None,
    ) -> Any:
        """
        Return a low-level client for the given provider and API key.
        Uses a class-level cache to avoid recreating clients.
        """
        connect_timeout_seconds = self._normalize_positive_float(
            connect_timeout_seconds,
            self.DEFAULT_CONNECT_TIMEOUT_SECONDS,
        )
        read_timeout_seconds = self._normalize_positive_float(
            read_timeout_seconds,
            self.DEFAULT_READ_TIMEOUT_SECONDS,
        )
        max_retries = self._normalize_non_negative_int(
            max_retries,
            self.DEFAULT_MAX_RETRIES,
        )
        cache_key = (
            provider,
            api_key or "",
            base_url or "",
            tuple(sorted((default_headers or {}).items())),
            connect_timeout_seconds,
            read_timeout_seconds,
            max_retries,
        )

        with self._clients_cache_lock:
            if cache_key in self._clients_cache:
                logging.debug(
                    "Reusing LLM client provider='%s' base_url='%s' connect_timeout=%s read_timeout=%s max_retries=%s headers=%s",
                    provider,
                    base_url or "(default)",
                    connect_timeout_seconds,
                    read_timeout_seconds,
                    max_retries,
                    self._summarize_headers(default_headers),
                )
                return self._clients_cache[cache_key]

            client = self._create_client_for_provider(
                provider,
                api_key,
                base_url=base_url,
                default_headers=default_headers,
                connect_timeout_seconds=connect_timeout_seconds,
                read_timeout_seconds=read_timeout_seconds,
                max_retries=max_retries,
            )
            logging.debug(
                "Created LLM client provider='%s' base_url='%s' connect_timeout=%s read_timeout=%s max_retries=%s headers=%s",
                provider,
                base_url or "(default)",
                connect_timeout_seconds,
                read_timeout_seconds,
                max_retries,
                self._summarize_headers(default_headers),
            )
            self._clients_cache[cache_key] = client
            return client

    def _create_client_for_provider(
        self,
        provider: str,
        api_key: str | None,
        base_url: str = "",
        default_headers: Dict[str, str] | None = None,
        *,
        connect_timeout_seconds: float | None = None,
        read_timeout_seconds: float | None = None,
        max_retries: int | None = None,
    ) -> Any:
        """
        Actually create the low-level client for a provider.
        This is the only place where provider-specific client construction lives.
        """
        timeout = self._build_openai_timeout(
            connect_timeout_seconds=connect_timeout_seconds,
            read_timeout_seconds=read_timeout_seconds,
        )
        max_retries = self._normalize_non_negative_int(
            max_retries,
            self.DEFAULT_MAX_RETRIES,
        )

        if provider == self.PROVIDER_OPENAI:
            # Standard OpenAI client for GPT models
            return OpenAI(
                api_key=api_key or "",
                base_url=base_url or None,
                timeout=timeout,
                max_retries=max_retries,
                default_headers=default_headers or None,
            )

        if provider == self.PROVIDER_XAI:
            # xAI Grok is OpenAI-compatible; we can use the OpenAI client with a different base_url.
            return OpenAI(
                api_key=api_key or "",
                base_url="https://api.x.ai/v1",
                timeout=timeout,
                max_retries=max_retries,
                default_headers=default_headers or None,
            )

        if provider == self.PROVIDER_OPENAI_COMPATIBLE:
            if not base_url:
                raise IAToolkitException(
                    IAToolkitException.ErrorType.CONFIG_ERROR,
                    "Provider 'openai_compatible' requires a configured base_url."
                )
            return OpenAI(
                api_key=api_key or "",
                base_url=base_url,
                timeout=timeout,
                max_retries=max_retries,
                default_headers=default_headers or None,
            )

        if provider == self.PROVIDER_OPENROUTER:
            if not base_url:
                raise IAToolkitException(
                    IAToolkitException.ErrorType.CONFIG_ERROR,
                    "Provider 'openrouter' requires a configured base_url."
                )
            return OpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
                max_retries=max_retries,
                default_headers=default_headers or None,
            )

        if provider == self.PROVIDER_GEMINI:
            from google.genai import Client

            def set_timeouts(request) -> None:
                # The SDK takes one timeout and also sends it to Google as the
                # deadline of the whole answer. It is ours: the wait to connect,
                # and the wait between two pieces of a stream.
                request.headers.pop("X-Server-Timeout", None)
                request.extensions["timeout"] = timeout.as_dict()

            gemini_http_options = {
                "api_version": "v1beta",
                "client_args": {"event_hooks": {"request": [set_timeouts]}},
            }
            if base_url:
                gemini_http_options["base_url"] = base_url
                gemini_http_options["api_version"] = "v1"
            if default_headers:
                gemini_http_options["headers"] = dict(default_headers)

            return Client(api_key=api_key, http_options=gemini_http_options)

        if provider == self.PROVIDER_ANTHROPIC:
            try:
                from anthropic import Anthropic
            except Exception as ex:
                raise IAToolkitException(
                    IAToolkitException.ErrorType.LLM_ERROR,
                    "Anthropic SDK is not installed. Add 'anthropic' to requirements."
                ) from ex

            return Anthropic(
                api_key=api_key,
                base_url=base_url or None,
                timeout=timeout,
                max_retries=max_retries,
                default_headers=default_headers or None,
            )

        raise IAToolkitException(
            IAToolkitException.ErrorType.MODEL,
            f"Provider not supported in _create_client_for_provider: {provider}"
        )

    def _get_client_config(
        self,
        company_short_name: str,
        provider: str,
        model_config: Dict[str, Any] | None = None,
    ) -> dict:
        provider_config = self.configuration_service.get_llm_provider_config(company_short_name, provider) or {}
        secret_ref = self._model_credential_ref(model_config)
        route_api_key_env = str(self._model_route(model_config).get("api_key_env") or "").strip() or None
        provider_api_key = self._get_api_key_from_config(
            company_short_name,
            provider,
            required=False,
            secret_ref=secret_ref,
            route_api_key_env=route_api_key_env,
        )
        gateway_transport = self.gateway_resolver.resolve(
            company_short_name=company_short_name,
            provider=provider,
            provider_api_key=provider_api_key,
        )
        if gateway_transport.get("enabled"):
            logging.debug(
                "LLM gateway enabled for company='%s' provider='%s' vendor='%s' mode='%s' credential_mode='%s'",
                company_short_name,
                provider,
                gateway_transport.get("vendor"),
                gateway_transport.get("mode"),
                gateway_transport.get("credential_mode"),
            )
        if not gateway_transport.get("enabled"):
            provider_api_key = provider_api_key or self._get_api_key_from_config(
                company_short_name,
                provider,
                required=True,
                secret_ref=secret_ref,
                route_api_key_env=route_api_key_env,
            )
        configured_base_url = self._get_base_url_from_config(company_short_name, provider, model_config=model_config)
        configured_headers = self._get_default_headers_from_config(company_short_name, provider)
        effective_base_url = gateway_transport.get("base_url") or configured_base_url
        effective_headers = dict(configured_headers)
        effective_headers.update(gateway_transport.get("default_headers") or {})
        return {
            "api_key": gateway_transport.get("api_key", provider_api_key) if gateway_transport.get("enabled") else provider_api_key,
            "base_url": effective_base_url,
            "default_headers": effective_headers,
            "connect_timeout_seconds": self._resolve_provider_float(
                provider_config,
                ("connect_timeout_seconds",),
                self.DEFAULT_CONNECT_TIMEOUT_SECONDS,
                minimum=0.1,
            ),
            "read_timeout_seconds": self._resolve_provider_float(
                provider_config,
                ("read_timeout_seconds", "request_timeout_seconds", "timeout_seconds"),
                self.DEFAULT_READ_TIMEOUT_SECONDS,
                minimum=0.1,
            ),
            "max_retries": self._resolve_provider_int(
                provider_config,
                ("max_retries",),
                self.DEFAULT_MAX_RETRIES,
                minimum=0,
            ),
        }

    @staticmethod
    def _summarize_headers(headers: Dict[str, str] | None) -> Dict[str, str]:
        summarized = {}
        for key, value in dict(headers or {}).items():
            normalized_key = str(key or "").strip().lower()
            if normalized_key in {"authorization", "cf-aig-authorization", "x-api-key"}:
                summarized[str(key)] = "<redacted>"
            else:
                summarized[str(key)] = str(value)
        return summarized

    @classmethod
    def _build_openai_timeout(
        cls,
        *,
        connect_timeout_seconds: float | None,
        read_timeout_seconds: float | None,
    ) -> Timeout:
        connect_timeout_seconds = cls._normalize_positive_float(
            connect_timeout_seconds,
            cls.DEFAULT_CONNECT_TIMEOUT_SECONDS,
        )
        read_timeout_seconds = cls._normalize_positive_float(
            read_timeout_seconds,
            cls.DEFAULT_READ_TIMEOUT_SECONDS,
        )
        return Timeout(
            connect=connect_timeout_seconds,
            read=read_timeout_seconds,
            write=read_timeout_seconds,
            pool=read_timeout_seconds,
        )

    @classmethod
    def _resolve_provider_float(
        cls,
        provider_config: Dict[str, Any],
        keys: tuple[str, ...],
        default: float,
        *,
        minimum: float,
    ) -> float:
        for key in keys:
            if key in provider_config:
                return cls._normalize_positive_float(provider_config.get(key), default, minimum=minimum)
        return cls._normalize_positive_float(default, default, minimum=minimum)

    @classmethod
    def _resolve_provider_int(
        cls,
        provider_config: Dict[str, Any],
        keys: tuple[str, ...],
        default: int,
        *,
        minimum: int,
    ) -> int:
        for key in keys:
            if key in provider_config:
                return cls._normalize_non_negative_int(provider_config.get(key), default, minimum=minimum)
        return cls._normalize_non_negative_int(default, default, minimum=minimum)

    @staticmethod
    def _normalize_positive_float(value, default: float, *, minimum: float = 0.1) -> float:
        try:
            parsed = float(value)
            if parsed >= minimum:
                return parsed
        except (TypeError, ValueError):
            pass
        return float(default)

    @staticmethod
    def _normalize_non_negative_int(value, default: int, *, minimum: int = 0) -> int:
        try:
            parsed = int(value)
            if parsed >= minimum:
                return parsed
        except (TypeError, ValueError):
            pass
        return int(default)

    # -------------------------------------------------------------------------
    # Configuration helpers
    # -------------------------------------------------------------------------
    @staticmethod
    def _model_route(model_config: Dict[str, Any] | None) -> Dict[str, Any]:
        """The endpoint and credential variable this model carries, if any.

        Comes from the catalogue entry, so two models of the same provider can sit
        on two different endpoints — which is what `openai_compatible` could not do
        while the endpoint lived in each company's own configuration file.

        Empty means "ask the company's configuration", which is what every model
        did before entries had routes.
        """
        route = (model_config or {}).get("route_config") if isinstance(model_config, dict) else None
        return dict(route) if isinstance(route, dict) else {}

    @staticmethod
    def _wire_model(model: str, model_config: Dict[str, Any] | None) -> str:
        """The name the endpoint itself answers to, which is not always our key.

        Catalogue keys are lowercased on write, because one key identifies a model
        across entitlements, rate cards and usage rows. A server is free to be
        case-sensitive: a vLLM endpoint serving `meta-llama/Llama-3.1-8B-Instruct`
        answers `404 - The model does not exist` to the lowercased key.

        So an entry may carry the exact served name in its route, and only the value
        on the wire changes. Everything metered stays keyed by the catalogue key,
        which is what keeps one model from splitting into two usage lines.
        """
        route = LLMProxy._model_route(model_config)
        served_name = str(route.get("model_name") or "").strip()
        return served_name or model

    @staticmethod
    def _model_credential_ref(model_config: Dict[str, Any] | None) -> str | None:
        """The secret this model is entitled to run on, when the company owns it.

        `credential_owner` and `secret_key_name` come from the company's
        catalogue entitlement, and until now nothing on the request path read
        them: the key was resolved only from `llm.provider_api_keys`, by name. So
        a model the catalogue said the platform pays for could still run on a
        customer's key — whenever the customer had stored a secret under the same
        name as the platform's variable — and be invoiced as platform-served.

        Only `company` ownership overrides. `platform` deliberately falls through
        to the deployment's mapping, which is what "we pay for this" means.
        """
        if not isinstance(model_config, dict):
            return None
        if str(model_config.get("credential_owner") or "").strip().lower() != "company":
            return None
        return str(model_config.get("secret_key_name") or "").strip() or None

    def _get_api_key_from_config(
        self,
        company_short_name: str,
        provider: str,
        *,
        required: bool = True,
        secret_ref: str | None = None,
        route_api_key_env: str | None = None,
    ) -> str:
        """
        Read the LLM API key from company configuration and environment variables.

        Resolución de prioridad:
        1. llm.provider_api_keys[provider] -> env var específica por proveedor.
        2. llm.api-key                      -> env var global (compatibilidad hacia atrás).
        """
        llm_config = self.configuration_service.get_configuration(company_short_name, "llm")

        if not llm_config:
            # Mantener compatibilidad con los tests: el mensaje debe indicar
            # que no hay API key configurada.
            raise IAToolkitException(
                IAToolkitException.ErrorType.API_KEY,
                f"Company '{company_short_name}' doesn't have an API key configured."
            )

        provider_keys = llm_config.get("provider_api_keys") or {}
        env_var_name = None

        # Tres orígenes, en este orden, y el orden es la decisión:
        #
        # 1) El secreto de la habilitación del modelo, cuando la empresa trae su
        #    propia key. Es la decisión explícita y por modelo de quién paga, así
        #    que gana sobre todo lo demás.
        # 2) La credencial de la ruta del catálogo, leída del entorno del
        #    deployment y **no** del store de secretos de la empresa: el endpoint es
        #    del operador, y un cliente que guarde un secreto con ese nombre no
        #    debería apropiárselo en silencio. Quien quiera pagar con su key usa (1).
        # 3) El mapeo del archivo de la empresa, que es el respaldo para todo lo que
        #    no tiene ruta propia — es decir, todo lo que existía antes de esto.
        if secret_ref:
            env_var_name = secret_ref

        if not env_var_name and route_api_key_env:
            route_value = str(os.getenv(route_api_key_env) or "").strip()
            if route_value:
                return route_value
            if not required:
                return ""
            raise IAToolkitException(
                IAToolkitException.ErrorType.API_KEY,
                f"Environment variable '{route_api_key_env}', named by the catalogue entry "
                f"for provider '{provider}', is not set in this deployment."
            )

        if not env_var_name and provider_keys and isinstance(provider_keys, dict):
            env_var_name = provider_keys.get(provider)

        # Compatibilidad hacia atrás: api-key global cuando no hay una por proveedor.
        if not env_var_name and llm_config.get("api-key"):
            env_var_name = llm_config["api-key"]

        if not env_var_name:
            if not required:
                return ""
            raise IAToolkitException(
                IAToolkitException.ErrorType.API_KEY,
                f"Company '{company_short_name}' doesn't have an API key configured "
                f"for provider '{provider}'."
            )

        api_key_value = resolve_secret(
            self.secret_provider,
            company_short_name,
            env_var_name,
            default="",
        )

        if not api_key_value:
            if not required:
                return ""
            raise IAToolkitException(
                IAToolkitException.ErrorType.API_KEY,
                f"Environment variable '{env_var_name}' for company '{company_short_name}' "
                f"and provider '{provider}' is not set or is empty."
            )

        return api_key_value

    def _get_base_url_from_config(
        self,
        company_short_name: str,
        provider: str,
        model_config: Dict[str, Any] | None = None,
    ) -> str:
        if provider not in {self.PROVIDER_OPENAI_COMPATIBLE, self.PROVIDER_OPENROUTER}:
            return ""

        # The entry's own endpoint wins: it is the operator's decision about this
        # model, while the company's configuration is a default for the provider.
        route_base_url = str(self._model_route(model_config).get("base_url") or "").strip()
        if route_base_url:
            return route_base_url

        provider_config = self.configuration_service.get_llm_provider_config(company_short_name, provider) or {}
        if not isinstance(provider_config, dict):
            provider_config = {}

        base_url = str(provider_config.get("base_url") or "").strip()
        if not base_url:
            base_url_secret_ref = str(provider_config.get("base_url_secret_ref") or "").strip()
            if base_url_secret_ref:
                base_url = str(
                    resolve_secret(self.secret_provider, company_short_name, base_url_secret_ref, default="") or ""
                ).strip()
        if not base_url:
            base_url_env = str(provider_config.get("base_url_env") or "").strip()
            if base_url_env:
                base_url = str(
                    resolve_secret(self.secret_provider, company_short_name, base_url_env, default="") or ""
                ).strip()

        if not base_url:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                f"Company '{company_short_name}' doesn't have a base_url configured for provider '{provider}'."
            )

        return base_url

    def _get_default_headers_from_config(self, company_short_name: str, provider: str) -> dict:
        if provider != self.PROVIDER_OPENROUTER:
            return {}

        provider_config = self.configuration_service.get_llm_provider_config(company_short_name, provider) or {}
        if not isinstance(provider_config, dict):
            provider_config = {}

        headers: dict[str, str] = {}

        http_referer = str(provider_config.get("http_referer") or "").strip()
        if http_referer:
            headers["HTTP-Referer"] = http_referer

        x_title = str(provider_config.get("x_title") or "").strip()
        if x_title:
            headers["X-Title"] = x_title
            headers["X-OpenRouter-Title"] = x_title

        return headers

    @classmethod
    def clear_low_level_clients_cache(cls):
        with cls._clients_cache_lock:
            cls._clients_cache.clear()

    def clear_runtime_cache(self):
        self.adapters.clear()
