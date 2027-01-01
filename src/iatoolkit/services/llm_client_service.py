# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from iatoolkit.infra.llm_proxy import LLMProxy
from iatoolkit.repositories.models import Company, LLMQuery
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from sqlalchemy.exc import SQLAlchemyError, OperationalError
from iatoolkit.common.company_access import access_expired
from iatoolkit.common.util import Utility
from iatoolkit.common.model_registry import ModelRegistry
from injector import inject
import time
import markdown2
import nh3
import os
import logging
import json
import yaml
from html import unescape
from iatoolkit.common.exceptions import IAToolkitException, is_worker_timeout_signal
import threading
import re
import html as html_lib
import uuid
import tiktoken
from typing import Dict, Optional, List, Any
from iatoolkit.services.dispatcher_service import Dispatcher
from iatoolkit.services.chart_service import CHART_RESULT_KEY, CHART_MARKER_RE
from iatoolkit.services.storage_service import StorageService
from iatoolkit.services.structured_output_service import StructuredOutputService
from iatoolkit.services.telemetry_service import NoopTelemetryService
from iatoolkit.services.chat_stream import (
    ChatEventSink, RoundStream, StreamMetrics, TurnCancelled, emit_safely, raise_if_cancelled,
)

CONTEXT_ERROR_MESSAGE = 'Tu consulta supera el límite de contexto del modelo. Acota la pregunta o divídela en partes más pequeñas.'
TELEMETRY_MAX_STRING_LENGTH = 1000
TELEMETRY_MAX_COLLECTION_ITEMS = 20
TELEMETRY_MAX_DEPTH = 4
TELEMETRY_REDACTED_VALUE = "[REDACTED]"

class llmClient:
    _llm_clients_cache = {}      # class attribute, for the clients cache
    _clients_cache_lock = threading.Lock()  # secure lock cache access

    # SQL errors the model gets a chance to correct: SQL it wrote that was
    # rejected (INVALID_SQL) and, as before, a database error on it.
    SQL_RETRY_ERROR_TYPES = frozenset({
        IAToolkitException.ErrorType.DATABASE_ERROR,
        IAToolkitException.ErrorType.INVALID_SQL,
    })

    # A tool round is one model response that asks for tools, however many it
    # asks for in parallel. The budget bounds rounds, not calls: a round is what
    # costs a full model call with the whole context, and what a looping model
    # repeats. `llm.max_tool_rounds` in company.yaml overrides the default,
    # clamped to the ceiling so a typo cannot remove the bound.
    DEFAULT_MAX_TOOL_ROUNDS = 25
    MAX_TOOL_ROUNDS_CEILING = 100
    # Rounds in a row where every call failed before the model is made to answer
    # without tools. Retrying a broken tool rarely fixes it and spends the budget.
    MAX_CONSECUTIVE_FAILED_TOOL_ROUNDS = 3
    TOOL_ERROR_MESSAGE_MAX_LENGTH = 2000
    TOOL_ERROR_INSTRUCTION = (
        "La herramienta falló y no devolvió datos. No inventes su resultado. "
        "Si el error lo permite, corrige los argumentos y reintenta; si no, usa otra "
        "herramienta o explica al usuario qué información no se pudo obtener."
    )
    #: What a turn the person stopped records as its output (BL-023).
    TURN_CANCELLED_OUTPUT = "turn cancelled by the user"
    TOOL_LOOP_FAILURES_NOTICE = (
        "AVISO: varias llamadas seguidas a herramientas fallaron. Las herramientas quedan "
        "deshabilitadas para esta respuesta: responde ahora con la información que ya "
        "tienes e indica qué no se pudo obtener."
    )
    # How each tool call ended, stored next to its arguments in `function_calls`
    # under the `result` key, so monitoring tells "called and failed" from
    # "called and answered". A tool can also fail without raising: it returns a
    # payload whose status says so (an external MCP server with no connection,
    # a wiki page withheld).
    TOOL_CALL_RESULT_KEY = "result"
    TOOL_CALL_EXCERPT_MAX_LENGTH = 300
    # The most of one tool output the model reads (~30k tokens). Every round of
    # the loop resends every output, so a few results of hundreds of rows took
    # one turn from 54k to 133k tokens in production (BL-009). Past this, the
    # model is told to narrow the query instead. It was 40k, which cut the
    # signature section off ~40% of the guarantee contracts maxxa's agents read
    # whole (p50 40k, longest 99k characters); a document has no "narrower query".
    MAX_TOOL_OUTPUT_CHARS = 120000
    TOOL_OUTPUT_CUT_NOTICE = (
        "[Resultado cortado: se muestran {shown} de {total} caracteres. No lo completes ni "
        "lo inventes: si necesitas el resto, vuelve a llamar la herramienta pidiendo menos "
        "(filtros, agregaciones, LIMIT o por partes).]"
    )
    TOOL_RESULT_FAILED_STATUSES = frozenset({"error", "auth_required", "forbidden", "unavailable"})

    @inject
    def __init__(self,
                 llmquery_repo: LLMQueryRepo,
                 llm_proxy: LLMProxy,
                 model_registry: ModelRegistry,
                 storage_service: StorageService,
                 util: Utility,
                 telemetry_service=None,
                 ):
        self.llmquery_repo = llmquery_repo
        self.llm_proxy = llm_proxy
        self.model_registry = model_registry
        self.storage_service = storage_service
        self.util = util
        self._dispatcher = None # Cache for the lazy-loaded dispatcher
        self._telemetry_service = telemetry_service

        # Lazy init to avoid network/bootstrap failures during app startup.
        self.encoding = None

        # max number of sql retries
        self.MAX_SQL_RETRIES = 1

    @property
    def dispatcher(self) -> 'Dispatcher':
        """Lazy-loads and returns the Dispatcher instance."""
        if self._dispatcher is None:
            # Import what you need, right when you need it.
            from iatoolkit import current_iatoolkit
            from iatoolkit.services.dispatcher_service import Dispatcher
            # Use the global context proxy to get the injector, then get the service
            self._dispatcher = current_iatoolkit().get_injector().get(Dispatcher)
        return self._dispatcher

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


    @property
    def decision_service(self):
        """Resolved on first use, like the dispatcher: most calls never need it."""
        if getattr(self, "_decision_service", None) is None:
            from iatoolkit import current_iatoolkit
            from iatoolkit.services.decision_service import DecisionService

            self._decision_service = current_iatoolkit().get_injector().get(DecisionService)
        return self._decision_service

    def invoke_decision(self,
                        company: Company,
                        user_identifier: str,
                        *,
                        model: str,
                        state: str,
                        decision_spec: dict,
                        question: str,
                        task_id: Optional[int] = None,
                        execution_metadata: Optional[Dict[str, Any]] = None,
                        telemetry_request: Optional[Dict[str, Any]] = None,
                        execution_trace: Optional[Dict[str, Any]] = None,
                        images: Optional[list] = None,
                        attachments: Optional[List[Dict[str, Any]]] = None) -> dict:
        """Runs a decision agent's model (BL-008) and records it like any agent execution.

        Same table, same `stats` keys as a chat turn — `model`, tokens, response
        time — so history, billing, evaluations and reviews read it unchanged;
        `stats.kind = "decision"` tells them apart. The answers go to `response`
        and, for callers, to `structured_output`.
        """
        self._assert_runtime_not_suspended(company)
        company_id = getattr(company, "id", None)
        telemetry_execution = self.telemetry_service.start_execution(telemetry_request)
        telemetry_execution.record_input({"state": state, "questions": (decision_spec or {}).get("questions")})
        base_stats: dict = {"model": model, "kind": "decision"}
        if attachments:
            # What was attached and how it was sent; never the bytes.
            base_stats["attachments"] = {
                "count": len(attachments),
                "images_sent": len(images or []),
            }
        for key, value in (execution_metadata or {}).items():
            if value is not None:
                base_stats[key] = value
        start_time = time.time()
        try:
            result = self.decision_service.decide(
                company.short_name,
                model=model,
                state=state,
                decision_spec=decision_spec,
                user_identifier=user_identifier,
                telemetry_execution=telemetry_execution,
                images=images,
            )
        except Exception as e:
            error_message = getattr(e, "message", None) or str(e)
            query = LLMQuery(user_identifier=user_identifier,
                             company_id=company_id,
                             task_id=task_id,
                             query=question,
                             output=error_message,
                             response={},
                             valid_response=False,
                             function_calls=[],
                             stats={**base_stats, "error": True, "response_time": int(time.time() - start_time)},
                             **self._execution_trace_columns(execution_trace))
            self.llmquery_repo.add_query(query)
            telemetry_execution.finalize(query_id=query.id, success=False, error_message=error_message)
            raise

        summary = result.summary_text()
        stats = {
            **base_stats,
            "resolved_model": result.model,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "total_tokens": result.input_tokens + result.output_tokens,
            "cost_usd": result.cost_usd,
            "latency_ms": result.latency_ms,
            "response_time": int(time.time() - start_time),
        }
        if result.provider:
            stats["provider_name"] = result.provider
        answers = result.answers_dict()
        query = LLMQuery(user_identifier=user_identifier,
                         company_id=company_id,
                         task_id=task_id,
                         query=question,
                         output=summary,
                         valid_response=True,
                         # The keys of `serialize_response`, so every reader of a
                         # recorded execution finds the answers where it looks.
                         response={
                             "format": "decision",
                             "error_message": "",
                             "output": summary,
                             "id": result.response_id,
                             "model": result.model,
                             "status": "completed",
                             "additional_data": {},
                             "structured_output": answers,
                             "schema_valid": True,
                             "schema_errors": [],
                             "schema_mode": None,
                             "schema_applied": False,
                             "decision": result.to_dict(),
                             "state": state,
                             "decision_spec": decision_spec,
                             "attachments": list(attachments or []),
                         },
                         function_calls=[],
                         stats=stats,
                         answer_time=stats["response_time"],
                         **self._execution_trace_columns(execution_trace))
        self.llmquery_repo.add_query(query)
        telemetry_execution.finalize(
            query_id=query.id,
            success=True,
            output_payload={"success": True, "result": {"answers": answers}},
            metrics={"total_tokens": stats["total_tokens"], "response_time": stats["response_time"]},
        )
        telemetry_stats = telemetry_execution.build_stats()
        if telemetry_stats:
            query.stats = {**stats, "telemetry": telemetry_stats}
            self.llmquery_repo.commit()

        return {
            'valid_response': True,
            'answer': self.format_answer(summary.replace("\n", "  \n"), execution_metadata=execution_metadata),
            'stats': stats,
            'answer_format': 'decision',
            'error_message': '',
            'additional_data': {},
            'query_id': query.id,
            'model': model,
            'reasoning_content': '',
            'content_parts': [],
            'structured_output': answers,
            'parsed_output': answers,
            'output_text': summary,
            'schema_valid': True,
            'schema_errors': [],
            'schema_mode': None,
            'schema_applied': False,
            'history_messages': [],
            'decision': result.to_dict(),
            'response_id': result.response_id,
        }

    @staticmethod
    def _assert_runtime_not_suspended(company: Company) -> None:
        """Refuse execution when a company's runtime spend guard is tripped.

        The flag is written by whoever meters the company's consumption; this
        layer only honours it, so nothing here knows about plans or invoices. A
        suspended company keeps full read access — data queries and document
        retrieval never reach a model and cost nothing — only execution stops.

        This runs on the hot path of every execution, so it reads the company
        object already in hand and never queries. It also fails open on purpose:
        a problem reading the flag must never take a customer's operation down.
        """
        # Also here, not only at sign-in: scheduled work runs without anybody signed in.
        if access_expired(company):
            raise IAToolkitException(
                IAToolkitException.ErrorType.INVALID_STATE,
                "The demo of this company has ended.",
            )

        try:
            parameters = getattr(company, "parameters", None) or {}
            guard = parameters.get("runtime_guard") or {}
            if not guard.get("suspended"):
                return
        except Exception:
            return

        raise IAToolkitException(
            IAToolkitException.ErrorType.INVALID_STATE,
            "Runtime execution is paused for this company because the monthly "
            "spend limit was reached. Data access is unaffected.",
        )

    def invoke(self,
               company: Company,
               user_identifier: str,
               question: str,
               context: str,
               tools: list[dict],
               text: dict,
               model: str,
               tool_choice_override: Optional[str] = None,
               context_history: Optional[List[Dict]] = None,
               images: list = None,
               attachments: list = None,
               reasoning: Optional[Dict[str, Any]] = None,
               task_id: Optional[int] = None,
               execution_metadata: Optional[Dict[str, Any]] = None,
               request_metadata: Optional[Dict[str, str]] = None,
               telemetry_request: Optional[Dict[str, Any]] = None,
               response_contract: Optional[Dict[str, Any]] = None,
               execution_trace: Optional[Dict[str, Any]] = None,
               max_tool_rounds: Optional[int] = None,
               event_sink: Optional[ChatEventSink] = None,
               ) -> dict:

        self._assert_runtime_not_suspended(company)

        images = images or []
        attachments = attachments or []
        active_attachments = list(attachments)
        f_calls = []  # keep track of the function calls executed by the LLM
        turn_parts = []  # what the answer shows besides its text: charts, files (BL-025)
        f_call_time = 0
        history_messages = []
        response = None
        # Token usage of every model call made so far. Kept outside the try so a
        # failure halfway through the loop still records what was consumed.
        stats = {}
        stats_fcall = {}
        query_saved = False
        sql_retry_count = 0
        force_tool_name = None
        max_tool_rounds = self._resolve_max_tool_rounds(max_tool_rounds)
        tool_round_count = 0
        tool_error_count = 0
        consecutive_failed_rounds = 0
        tool_loop_stop_reason = None
        company_id = getattr(company, "id", None)
        model_round = 0
        # One entry per model call, for stats["model_calls"]: the totals of a
        # turn do not say which round was expensive or slow.
        model_calls: List[Dict[str, Any]] = []
        # The model call in flight, for the usage of a turn stopped halfway (BL-023).
        round_state: Dict[str, Any] = {}
        # What a live turn looked like to the person, recorded in stats["stream"].
        streams = event_sink is not None and getattr(event_sink, "streams", True) is not False
        stream_metrics = StreamMetrics() if streams else None
        # A turn with an output schema answers in JSON: only its progress is
        # streamed, the final event renders the answer (BL-023).
        stream_answer_text = not (isinstance(response_contract, dict) and response_contract.get("schema"))

        # Resolve per-model defaults and apply overrides (without mutating inputs).
        request_params = self.model_registry.resolve_request_params(
            model=model,
            text=text,
            reasoning=reasoning,
        )
        text_payload = request_params["text"]
        reasoning_payload = request_params["reasoning"]
        telemetry_execution = self.telemetry_service.start_execution(telemetry_request)
        request_source = str((execution_metadata or {}).get("request_source") or "").strip().lower()

        try:
            start_time = time.time()
            # "default": the proxy fills in the company's level, or the platform's.
            reasoning_mode = str((reasoning_payload or {}).get("effort") or "").strip().lower() or "default"
            provider = self._describe_llm_provider(company.short_name, model)
            transport_mode = self.llm_proxy.describe_transport(company.short_name, model)
            logging.info(
                (
                    "calling llm model '%s' with provider '%s'...and %s tokens...and %s images..."
                    "and %s native attachments...and reasoning mode '%s'...and transport '%s'..."
                ),
                model,
                provider,
                self.count_tokens(context, context_history),
                len(images),
                len(attachments),
                reasoning_mode,
                transport_mode,
            )

            # this is the first call to the LLM on the iteration
            try:
                input_messages = [{
                    "role": "user",
                    "content": context
                }]

                initial_tool_choice = tool_choice_override or "auto"
                if not tools:
                    initial_tool_choice = None

                model_round += 1
                call_started_at = time.time()
                response = self._create_round_response(
                    event_sink,
                    model_round,
                    stream_text=stream_answer_text,
                    round_state=round_state,
                    stream_metrics=stream_metrics,
                    company_short_name=company.short_name,
                    model=model,
                    input=input_messages,
                    context_history=context_history,
                    tools=tools,
                    tool_choice=initial_tool_choice,
                    text=text_payload,
                    reasoning=reasoning_payload,
                    images=images,
                    attachments=active_attachments,
                    metadata=request_metadata,
                    telemetry_request=telemetry_request,
                    telemetry_execution=telemetry_execution,
                )
                model_calls.append(self._model_call_stats(model_round, response, call_started_at))
                history_messages.extend(self._build_history_messages_from_response(response))
                stats = self.get_stats(response)

            except TurnCancelled:
                raise
            except Exception as e:
                # if the llm api fails: context, api-key, etc
                # log the error and envolve in our own exception
                error_message = f"Error calling LLM API: {str(e)}"
                logging.error(error_message)

                # in case of context error
                if "context_length_exceeded" in str(e):
                    error_message = CONTEXT_ERROR_MESSAGE

                raise IAToolkitException(IAToolkitException.ErrorType.LLM_ERROR, error_message)

            while True:
                pending_tool_calls = [
                    tool_call for tool_call in (response.output or [])
                    if tool_call.type == "function_call"
                ]
                if not pending_tool_calls:
                    break           # no more function calls, the answer to send back to llm

                if tool_loop_stop_reason:
                    # The model was told to answer without tools and asked for
                    # one anyway (a provider ignored tool_choice='none'). Asking
                    # again would only loop, so keep whatever text it produced.
                    logging.warning(
                        f"[{company.short_name}] model requested tools after the tool loop was "
                        f"stopped ({tool_loop_stop_reason}); returning its last response."
                    )
                    break

                pending_response_history_messages = self._build_history_messages_from_response(response)
                response_assistant_messages = [
                    message
                    for message in pending_response_history_messages
                    if isinstance(message, dict) and message.get("role") == "assistant"
                ]
                if response_assistant_messages:
                    input_messages.extend(response_assistant_messages)

                if tool_round_count >= max_tool_rounds:
                    # Budget spent: none of these calls runs. Every call id still
                    # needs an output, so each one carries the instruction to answer.
                    tool_loop_stop_reason = "tool_budget_exhausted"
                    logging.warning(
                        f"[{company.short_name}] tool budget of {max_tool_rounds} rounds exhausted; "
                        f"skipping {len(pending_tool_calls)} pending tool call(s) and forcing a final answer."
                    )
                    for tool_call in pending_tool_calls:
                        output = self._serialize_tool_output(
                            self._build_tool_budget_exhausted_output(tool_call.name, max_tool_rounds)
                        )
                        for messages in (input_messages, history_messages):
                            messages.append({
                                "type": "function_call_output",
                                "call_id": tool_call.call_id,
                                "status": "completed",
                                "output": output,
                            })
                else:
                    tool_round_count += 1
                    round_failed_calls = 0
                    last_tool_output_message = None

                    for tool_call in pending_tool_calls:
                        raise_if_cancelled(event_sink)
                        # execute the function call through the dispatcher
                        fcall_time = time.time()
                        function_name = tool_call.name
                        tool_call_id = str(getattr(tool_call, "call_id", "") or "").strip()
                        tool_span = None
                        tool_status = None
                        tool_result_for_telemetry = None
                        tool_error_message = None
                        tool_output_type = None
                        tool_attachments_count = 0
                        tool_elapsed_seconds = 0.0
                        tool_native_attachments = []
                        emit_safely(event_sink, "tool_start", {"call_id": tool_call_id, "name": function_name})

                        try:
                            args = json.loads(tool_call.arguments)
                            if not isinstance(args, dict):
                                raise ValueError("tool arguments must be a JSON object")
                        except Exception as e:
                            logging.error(f"[Dispatcher] invalid arguments for tool '{function_name}': {e}")
                            args = None
                        logging.debug(f"[Dispatcher] Parsed args = {args}")

                        try:
                            call_kwargs = dict(args or {})
                            if images:
                                call_kwargs["request_images"] = images

                            tool_span = telemetry_execution.start_child_span(
                                name=f"tool.{function_name}",
                                span_type="tool",
                                event=self._build_tool_telemetry_start_event(
                                    company_short_name=company.short_name,
                                    function_name=function_name,
                                    call_id=tool_call_id,
                                    args=call_kwargs,
                                    request_source=request_source,
                                ),
                            )

                            if args is None:
                                tool_status = "error"
                                tool_error_message = (
                                    f"Los argumentos de '{function_name}' no son un objeto JSON válido."
                                )
                                result = self._build_tool_error_output(
                                    function_name, "INVALID_ARGUMENTS", tool_error_message
                                )
                            else:
                                try:
                                    result = self.dispatcher.dispatch(
                                        company_short_name=company.short_name,
                                        function_name=function_name,
                                        user_identifier=user_identifier,
                                        _iat_runtime_source=request_source,
                                        **call_kwargs
                                    )
                                    force_tool_name = None
                                    tool_status = "completed"
                                except Exception as e:
                                    if is_worker_timeout_signal(e):
                                        raise
                                    if (isinstance(e, IAToolkitException) and
                                            e.error_type in self.SQL_RETRY_ERROR_TYPES and
                                            sql_retry_count < self.MAX_SQL_RETRIES):
                                        sql_retry_count += 1
                                        sql_query_with_error = args.get('query', 'No se pudo extraer la consulta.')
                                        original_db_error = str(e.__cause__) if e.__cause__ else str(e)

                                        # The model wrote SQL that failed and gets a chance to fix
                                        # it: an expected path, so INFO, with the error that caused
                                        # it. If the corrected query fails too, that failure goes
                                        # through the dispatch-error branch below, as a WARNING.
                                        logging.info(
                                            "[%s] Error de SQL en '%s', se pide al LLM que lo corrija "
                                            "(intento %s/%s): %s",
                                            company.short_name,
                                            function_name,
                                            sql_retry_count,
                                            self.MAX_SQL_RETRIES,
                                            " ".join(original_db_error.split())[:500],
                                        )
                                        result = self._create_sql_retry_prompt(function_name, sql_query_with_error, original_db_error)

                                        # force the next call to be this function
                                        force_tool_name = function_name
                                        tool_status = "retry_generated"
                                    else:
                                        # The model gets the error back and decides: fix the
                                        # arguments, try another tool, or tell the user.
                                        error_type = (
                                            e.error_type.name if isinstance(e, IAToolkitException)
                                            else type(e).__name__
                                        )
                                        tool_status = "error"
                                        tool_error_message = f"error en dispatch para tool '{function_name}': {str(e)}"
                                        logging.warning(f"[{company.short_name}] {tool_error_message}")
                                        result = self._build_tool_error_output(function_name, error_type, str(e))

                            if tool_status == "error":
                                round_failed_calls += 1
                                tool_error_count += 1
                            else:
                                result, tool_native_attachments = self._split_tool_result_and_native_attachments(result)
                                active_attachments = self._merge_native_attachments(active_attachments, tool_native_attachments)
                                # A chart (BL-025) travels with the turn; the model reads only its summary.
                                result, tool_chart = self._split_tool_result_chart(result)
                                if tool_chart:
                                    turn_parts.append(tool_chart)
                                # A file a tool generated is shown as a download card.
                                tool_file = self._file_part_from_result(function_name, result)
                                if tool_file:
                                    turn_parts.append(tool_file)
                            tool_result_for_telemetry = result
                            tool_output_type = type(result).__name__
                            tool_attachments_count = len(tool_native_attachments or [])

                            # add the return value into the list of messages
                            tool_output_text = self._cap_tool_output(
                                company.short_name, function_name, self._serialize_tool_output(result))
                            last_tool_output_message = {
                                "type": "function_call_output",
                                "call_id": tool_call.call_id,
                                "status": "completed",
                                "output": tool_output_text
                            }
                            input_messages.append(last_tool_output_message)
                            history_messages.append(dict(last_tool_output_message))
                        finally:
                            tool_elapsed_seconds = time.time() - fcall_time
                            telemetry_execution.log_child_span(
                                tool_span,
                                self._build_tool_telemetry_finish_event(
                                    function_name=function_name,
                                    call_id=tool_call_id,
                                    status=tool_status,
                                    elapsed_seconds=tool_elapsed_seconds,
                                    result=tool_result_for_telemetry,
                                    error_message=tool_error_message,
                                    output_type=tool_output_type,
                                    attachments_count=tool_attachments_count,
                                ),
                            )
                            telemetry_execution.end_child_span(tool_span)
                            emit_safely(event_sink, "tool_end", {
                                "call_id": tool_call_id,
                                "name": function_name,
                                "ok": tool_status not in (None, "error"),
                                "ms": int(round(tool_elapsed_seconds * 1000)),
                            })

                        # log the function call parameters and execution time in secs
                        elapsed = tool_elapsed_seconds
                        f_call_identity = {
                            function_name: args,
                            'time': f'{elapsed:.1f}',
                            self.TOOL_CALL_RESULT_KEY: self._tool_call_result(
                                tool_status,
                                result,
                                tokens=self._count_text_tokens(tool_output_text),
                            ),
                        }
                        f_calls.append(f_call_identity)
                        f_call_time += elapsed

                        logging.info(f"[{company.short_name}] end execution of tool: {function_name} in {elapsed:.1f} secs.")

                    if round_failed_calls == len(pending_tool_calls):
                        consecutive_failed_rounds += 1
                    else:
                        consecutive_failed_rounds = 0

                    if consecutive_failed_rounds >= self.MAX_CONSECUTIVE_FAILED_TOOL_ROUNDS:
                        tool_loop_stop_reason = "repeated_tool_failures"
                        logging.warning(
                            f"[{company.short_name}] {consecutive_failed_rounds} consecutive tool rounds failed; "
                            f"forcing a final answer without tools."
                        )
                        last_tool_output_message["output"] += "\n\n" + self.TOOL_LOOP_FAILURES_NOTICE

                # send results back to the LLM
                tool_choice_value = "auto"
                if tool_loop_stop_reason:
                    tool_choice_value = "none"
                elif force_tool_name:
                    tool_choice_value = "required"

                raise_if_cancelled(event_sink)
                model_round += 1
                call_started_at = time.time()
                response = self._create_round_response(
                    event_sink,
                    model_round,
                    stream_text=stream_answer_text,
                    round_state=round_state,
                    stream_metrics=stream_metrics,
                    company_short_name=company.short_name,
                    model=model,
                    input=input_messages,
                    context_history=context_history,
                    reasoning=reasoning_payload,
                    tool_choice=tool_choice_value,
                    tools=tools,
                    text=text_payload,
                    images=images,
                    attachments=active_attachments,
                    metadata=request_metadata,
                    telemetry_request=telemetry_request,
                    telemetry_execution=telemetry_execution,
                )
                model_calls.append(self._model_call_stats(model_round, response, call_started_at))
                history_messages.extend(self._build_history_messages_from_response(response))
                stats_fcall = self.add_stats(stats_fcall, self.get_stats(response))

            # --- IMAGE PROCESSING ---
            # before save or respond, upload the images to S3 and clean content_parts
            self._process_generated_images(response, company.short_name)

            # save the statistices
            stats['response_time']=int(time.time() - start_time)
            stats['sql_retry_count'] = sql_retry_count
            stats['model'] = model

            combined_stats = self.add_stats(stats, stats_fcall)
            combined_stats["model_calls"] = model_calls
            combined_stats["tool_call_count"] = len(f_calls)
            combined_stats["tool_time_ms_total"] = int(round(f_call_time * 1000))
            combined_stats["tool_round_count"] = tool_round_count
            combined_stats["tool_error_count"] = tool_error_count
            # The size of the conversation at the end of the turn: what the last
            # call read plus what it wrote. Not the sum over rounds, which is what
            # is billed; this is what the next turn will start from (BL-009).
            combined_stats["context_tokens"] = self._context_tokens(response)
            if tool_loop_stop_reason:
                combined_stats["tool_loop_stop_reason"] = tool_loop_stop_reason
            if stream_metrics is not None:
                combined_stats["stream"] = stream_metrics.as_stats()
            if isinstance(execution_metadata, dict):
                combined_stats = dict(combined_stats or {})
                request_source = str(execution_metadata.get("request_source") or "").strip().lower()
                if request_source:
                    combined_stats["request_source"] = request_source
                for key, value in execution_metadata.items():
                    if key == "request_source":
                        continue
                    if value is not None:
                        combined_stats[key] = self._compact_execution_metadata_for_stats(key, value)

            # decode the LLM response
            decoded_response = self.decode_response(response)
            if decoded_response["status"] and not f_calls and self._is_empty_response(response):
                # Only when no tool ran: a turn that already acted may end
                # without text, and failing it would invite to repeat the action.
                logging.warning(f"[{company.short_name}] model '{model}' returned an empty answer.")
                decoded_response["status"] = False
                decoded_response["error_message"] = "LLM ERROR empty: el modelo respondió vacío, intenta de nuevo ..."
            decoded_response = self._apply_response_contract(decoded_response, response_contract)
            # A model that wrote a ```chart block instead of calling iat_chart
            # still gets a real chart (BL-025), validated like the tool's.
            if isinstance(decoded_response.get('answer'), str):
                decoded_response['answer'], fenced_charts = self._charts_from_fenced_blocks(
                    decoded_response['answer'])
                turn_parts.extend(fenced_charts)

            # Extract reasoning from the final response object
            final_reasoning = getattr(response, 'reasoning_content', '')

            # save the query and response
            query = LLMQuery(user_identifier=user_identifier,
                             company_id=company_id,
                             task_id=task_id,
                             query=question,
                             output=decoded_response.get('answer', ''),
                             valid_response=decoded_response.get('status', False),
                             response=self.serialize_response(response, decoded_response, parts=turn_parts),
                             function_calls=f_calls,
                             stats=combined_stats,
                             answer_time=stats['response_time'],
                             **self._execution_trace_columns(execution_trace)
                             )
            self.llmquery_repo.add_query(query)
            query_saved = True
            telemetry_execution.finalize(
                query_id=query.id,
                success=decoded_response.get('status', False),
                output_payload=self._build_root_telemetry_output(decoded_response),
                metrics={
                    "total_tokens": combined_stats.get("total_tokens"),
                    "response_time": combined_stats.get("response_time"),
                    "sql_retry_count": combined_stats.get("sql_retry_count"),
                    "tool_call_count": combined_stats.get("tool_call_count"),
                    "tool_time_ms_total": combined_stats.get("tool_time_ms_total"),
                },
            )
            telemetry_stats = telemetry_execution.build_stats()
            if telemetry_stats:
                query.stats = dict(query.stats or {})
                query.stats["telemetry"] = telemetry_stats
                self.llmquery_repo.commit()
                combined_stats = dict(query.stats or {})
            logging.info(f"finish llm call in {int(time.time() - start_time)} secs..")
            if f_calls:
                logging.info(f"time within the function calls {f_call_time:.1f} secs.")

            result = {
                'valid_response': decoded_response.get('status', False),
                'answer': self.format_answer(
                    decoded_response.get('answer', ''),
                    execution_metadata=execution_metadata,
                    parts=turn_parts,
                ),
                # What the answer draws besides its text (BL-025): each part has
                # an id and a kind, and the answer a slot where it goes.
                'parts': turn_parts,
                # The answer as the model wrote it, before rendering: what a
                # conversation keeps and gives back to the model (BL-001).
                'answer_text': decoded_response.get('answer', '') if isinstance(decoded_response.get('answer'), str) else '',
                'stats': combined_stats,
                'answer_format': decoded_response.get('answer_format', ''),
                'error_message': decoded_response.get('error_message', ''),
                'additional_data': self._extract_additional_data_payload(decoded_response),
                'query_id': query.id,
                'model': model,
                'reasoning_content': final_reasoning,
                'content_parts': response.content_parts,
                'structured_output': decoded_response.get('structured_output'),
                # The JSON the model returned, even when it did not match a
                # best-effort schema (structured_output is then None), so callers
                # that can repair near misses are not left with nothing.
                'parsed_output': decoded_response.get('parsed_json') if isinstance(decoded_response.get('parsed_json'), dict) else None,
                # The model's text as it came, before `answer` renders it to HTML:
                # a bare JSON list (never parsed into parsed_output) is still readable.
                'output_text': decoded_response.get('output_text'),
                'schema_valid': decoded_response.get('schema_valid'),
                'schema_errors': decoded_response.get('schema_errors', []),
                'schema_mode': decoded_response.get('schema_mode'),
                'schema_applied': decoded_response.get('schema_applied', False),
                'history_messages': history_messages,
            }
            if getattr(response, 'id', None):
                result['response_id'] = response.id
            return result
        except TurnCancelled:
            # The person stopped the turn (BL-023): what was consumed is
            # recorded, and the caller keeps the turn out of the history.
            cancelled_stats = self._build_cancelled_usage_stats(
                stats=stats,
                stats_fcall=stats_fcall,
                round_state=round_state,
                model=model,
                execution_metadata=execution_metadata,
                tool_call_count=len(f_calls),
                tool_round_count=tool_round_count,
                tool_error_count=tool_error_count,
            )
            if model_calls:
                cancelled_stats["model_calls"] = model_calls
            if stream_metrics is not None:
                cancelled_stats["stream"] = stream_metrics.as_stats()
            query = LLMQuery(user_identifier=user_identifier,
                             company_id=company_id,
                             task_id=task_id,
                             query=question,
                             output=self.TURN_CANCELLED_OUTPUT,
                             response={},
                             valid_response=False,
                             function_calls=f_calls,
                             stats=cancelled_stats,
                             **self._execution_trace_columns(execution_trace)
                             )
            self.llmquery_repo.add_query(query)
            telemetry_execution.finalize(
                query_id=query.id,
                success=False,
                error_message=self.TURN_CANCELLED_OUTPUT,
            )
            logging.info(
                "[%s] turn cancelled by the user after %s model call(s) and %s tool call(s).",
                company.short_name, model_round, len(f_calls),
            )
            raise
        except SQLAlchemyError as db_error:
            # rollback
            self.llmquery_repo.session.rollback()
            telemetry_execution.finalize(
                success=False,
                error_message=str(db_error),
            )
            logging.error(f"Error de base de datos: {str(db_error)}")
            raise db_error
        except OperationalError as e:
            telemetry_execution.finalize(
                success=False,
                error_message=str(e),
            )
            logging.error(f"Operational error: {str(e)}")
            raise e
        except Exception as e:
            error_message= str(e)

            # The calls that succeeded before the failure were paid for: record
            # them, unless the success row already did (a failure after it was
            # saved would otherwise count the same tokens twice).
            error_stats = {}
            if not query_saved:
                error_stats = self._build_partial_usage_stats(
                    stats=stats,
                    stats_fcall=stats_fcall,
                    model=model,
                    execution_metadata=execution_metadata,
                    tool_call_count=len(f_calls),
                    tool_round_count=tool_round_count,
                    tool_error_count=tool_error_count,
                )
                if error_stats:
                    error_stats["model_calls"] = model_calls

            # log the error in the llm_query table
            query = LLMQuery(user_identifier=user_identifier,
                             company_id=company_id,
                             task_id=task_id,
                             query=question,
                             output=error_message,
                             response={},
                             valid_response=False,
                             function_calls=f_calls,
                             stats=error_stats,
                             **self._execution_trace_columns(execution_trace)
                             )
            self.llmquery_repo.add_query(query)
            telemetry_execution.finalize(
                query_id=query.id,
                success=False,
                error_message=error_message,
            )
            telemetry_stats = telemetry_execution.build_stats()
            if telemetry_stats:
                query.stats = {**error_stats, "telemetry": telemetry_stats}
                self.llmquery_repo.commit()

            # in case of context error
            if "context_length_exceeded" in str(e):
                error_message = CONTEXT_ERROR_MESSAGE
            elif "string_above_max_length" in str(e):
                error_message = 'La respuesta es muy extensa, trata de filtrar/restringuir tu consulta'

            raise IAToolkitException(IAToolkitException.ErrorType.LLM_ERROR, error_message)

    def _create_round_response(self, event_sink: Optional[ChatEventSink], model_round: int,
                               stream_text: bool = True, round_state: Optional[Dict[str, Any]] = None,
                               stream_metrics: Optional[StreamMetrics] = None, **kwargs):
        """One call to the model. With an event sink, the call is announced and its
        outcome reported (BL-023); without one, or with one that does not stream,
        it is the plain proxy call."""
        if event_sink is None or getattr(event_sink, "streams", True) is False:
            return self.llm_proxy.create_response(**kwargs)

        emit_safely(event_sink, "round_start", {"round": model_round})
        round_stream = RoundStream(
            event_sink,
            stream_text=stream_text and self._streams_answer_text(kwargs),
            metrics=stream_metrics,
        )
        if round_state is not None:
            round_state.clear()
            round_state.update({
                "stream": round_stream,
                "input": kwargs.get("input"),
                "context_history": kwargs.get("context_history"),
                "completed": False,
            })
        response = self.llm_proxy.create_response(stream_callbacks=round_stream, **kwargs)
        if round_state is not None:
            round_state["completed"] = True
        has_tool_calls = any(
            getattr(tool_call, "type", None) == "function_call"
            for tool_call in (getattr(response, "output", None) or [])
        )
        emit_safely(event_sink, "round_end", {"round": model_round, "has_tool_calls": has_tool_calls})
        return response

    @staticmethod
    def _streams_answer_text(call_kwargs: Dict[str, Any]) -> bool:
        """Whether the answer's text is worth showing as it arrives: not when
        the model is asked for JSON (an output schema); the final event renders it."""
        text = call_kwargs.get("text") or {}
        response_format = text.get("format") if isinstance(text, dict) else None
        format_type = str((response_format or {}).get("type") or "").strip().lower() if isinstance(response_format, dict) else ""
        return format_type not in ("json_schema", "json_object")

    @staticmethod
    def _build_root_telemetry_output(decoded_response: dict[str, Any] | None) -> dict[str, Any]:
        payload = {
            "success": bool((decoded_response or {}).get("status", False)),
        }

        result: dict[str, Any] = {}
        answer = (decoded_response or {}).get("answer")
        if answer not in (None, ""):
            result["answer"] = answer

        structured_output = (decoded_response or {}).get("structured_output")
        if structured_output is not None:
            result["structured_output"] = structured_output

        if result:
            payload["result"] = result
        return payload

    @staticmethod
    def _context_tokens(response) -> int:
        usage = getattr(response, "usage", None)
        if usage is None:
            return 0
        return int(getattr(usage, "input_tokens", 0) or 0) + int(getattr(usage, "output_tokens", 0) or 0)

    def _build_cancelled_usage_stats(self,
                                     stats: dict,
                                     stats_fcall: dict,
                                     round_state: Dict[str, Any],
                                     model: str,
                                     execution_metadata: Optional[Dict[str, Any]],
                                     tool_call_count: int,
                                     tool_round_count: int,
                                     tool_error_count: int) -> dict:
        """Usage of a turn the person stopped (BL-023).

        Completed model calls report their own usage. A call cut short reports
        none: its input is counted from what was sent and its output from what
        arrived, and the row says the figure is an estimate.
        """
        usage = self.add_stats(stats, stats_fcall)
        usage_estimated = False
        if round_state and not round_state.get("completed"):
            sent = list(round_state.get("context_history") or []) + list(round_state.get("input") or [])
            estimated = {
                "input_tokens": self._count_text_tokens(json.dumps(sent, ensure_ascii=False, default=str)),
                "output_tokens": self._count_text_tokens(
                    getattr(round_state.get("stream"), "received_text", "") or ""
                ),
            }
            estimated["total_tokens"] = estimated["input_tokens"] + estimated["output_tokens"]
            usage = self.add_stats(usage, estimated)
            usage_estimated = True

        usage["model"] = model
        usage["cancelled"] = True
        if usage_estimated:
            usage["usage_estimated"] = True
        usage["tool_call_count"] = tool_call_count
        usage["tool_round_count"] = tool_round_count
        usage["tool_error_count"] = tool_error_count
        request_source = str((execution_metadata or {}).get("request_source") or "").strip().lower()
        if request_source:
            usage["request_source"] = request_source
        return usage

    def _build_partial_usage_stats(self,
                                   stats: dict,
                                   stats_fcall: dict,
                                   model: str,
                                   execution_metadata: Optional[Dict[str, Any]],
                                   tool_call_count: int,
                                   tool_round_count: int,
                                   tool_error_count: int) -> dict:
        """Usage of an execution that failed halfway; empty when no model call succeeded."""
        usage = self.add_stats(stats, stats_fcall)
        if not usage.get("total_tokens") and not usage.get("input_tokens") and not usage.get("output_tokens"):
            return {}

        usage["model"] = model
        usage["failed"] = True
        usage["tool_call_count"] = tool_call_count
        usage["tool_round_count"] = tool_round_count
        usage["tool_error_count"] = tool_error_count
        request_source = str((execution_metadata or {}).get("request_source") or "").strip().lower()
        if request_source:
            usage["request_source"] = request_source
        return usage

    def _resolve_max_tool_rounds(self, value) -> int:
        if isinstance(value, bool):
            value = None
        try:
            rounds = int(value) if value is not None else None
        except (TypeError, ValueError):
            logging.warning(f"Invalid max_tool_rounds {value!r}; using {self.DEFAULT_MAX_TOOL_ROUNDS}.")
            rounds = None
        if rounds is None or rounds < 1:
            return self.DEFAULT_MAX_TOOL_ROUNDS
        return min(rounds, self.MAX_TOOL_ROUNDS_CEILING)

    def _build_tool_error_output(self, function_name: str, error_type: str, message: str) -> dict:
        message = str(message or "").strip() or "Error desconocido."
        if len(message) > self.TOOL_ERROR_MESSAGE_MAX_LENGTH:
            message = message[:self.TOOL_ERROR_MESSAGE_MAX_LENGTH] + "…"
        return {
            "status": "error",
            "tool": function_name,
            "error_type": error_type,
            "message": message,
            "instruction": self.TOOL_ERROR_INSTRUCTION,
        }

    @staticmethod
    def _build_tool_budget_exhausted_output(function_name: str, max_tool_rounds: int) -> dict:
        return {
            "status": "not_executed",
            "tool": function_name,
            "error_type": "TOOL_BUDGET_EXHAUSTED",
            "message": (
                f"Se alcanzó el límite de {max_tool_rounds} rondas de herramientas para esta "
                "respuesta, así que esta llamada no se ejecutó."
            ),
            "instruction": (
                "No pidas más herramientas. Responde ahora con la información que ya tienes "
                "e indica qué quedó pendiente."
            ),
        }

    @classmethod
    def _tool_call_result(cls, tool_status: str | None, result, *, tokens: int | None = None) -> dict:
        """`ok` or `error`, the start of what the tool returned and, when given,
        how many tokens the whole output took in the model's context."""
        failed = tool_status in {"error", "retry_generated"}
        if isinstance(result, dict):
            status = str(result.get("status") or "").strip().lower()
            failed = failed or status in cls.TOOL_RESULT_FAILED_STATUSES
        excerpt = " ".join(cls._serialize_tool_output(result).split())
        if len(excerpt) > cls.TOOL_CALL_EXCERPT_MAX_LENGTH:
            excerpt = excerpt[:cls.TOOL_CALL_EXCERPT_MAX_LENGTH - 1].rstrip() + "…"
        payload = {"status": "error" if failed else "ok", "excerpt": excerpt}
        if tokens is not None:
            payload["tokens"] = tokens
        return payload

    @staticmethod
    def _serialize_tool_output(result) -> str:
        if isinstance(result, str):
            return result

        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            return str(result)

    @classmethod
    def _cap_tool_output(cls, company_short_name: str, function_name: str, text: str) -> str:
        if not isinstance(text, str) or len(text) <= cls.MAX_TOOL_OUTPUT_CHARS:
            return text
        logging.warning(
            f"[{company_short_name}] output of {function_name} cut to {cls.MAX_TOOL_OUTPUT_CHARS} "
            f"of {len(text)} characters."
        )
        notice = cls.TOOL_OUTPUT_CUT_NOTICE.format(shown=cls.MAX_TOOL_OUTPUT_CHARS, total=len(text))
        return f"{text[:cls.MAX_TOOL_OUTPUT_CHARS]}\n{notice}"

    @staticmethod
    def _split_tool_result_and_native_attachments(result):
        if not isinstance(result, dict):
            return result, []

        attachments = result.get("__native_attachments__")
        if not isinstance(attachments, list):
            return result, []

        sanitized = dict(result)
        sanitized.pop("__native_attachments__", None)
        return sanitized, attachments

    @staticmethod
    def _file_part_from_result(function_name: str, result):
        """The download card for a file a tool generated (BL-025): from the
        tool's output contract (kind file, signed URL), or the usual
        `download_link` + `filename` of the file generators."""
        if not isinstance(result, dict):
            return None
        from iatoolkit.services.system_tools import get_system_tool_output_contract
        contract = get_system_tool_output_contract(function_name) or {}
        if contract and contract.get("kind") != "file":
            return None
        url = result.get(contract.get("url_field") or "download_link")
        filename = result.get(contract.get("filename_field") or "filename")
        if not isinstance(url, str) or not url.strip() or not isinstance(filename, str) or not filename.strip():
            return None
        return {
            "id": uuid.uuid4().hex[:12],
            "kind": "file",
            "filename": filename.strip(),
            "url": url.strip(),
            "mime_type": result.get("content_type") or contract.get("mime_type") or "",
            "tool": function_name,
        }

    _FENCED_CHART_RE = re.compile(r"^```chart[ \t]*\n(.*?)\n```[ \t]*$", re.DOTALL | re.MULTILINE)

    @classmethod
    def _charts_from_fenced_blocks(cls, answer: str):
        """```chart blocks with IAToolkit's chart schema and inline data, turned
        into charts and markers (BL-025). A block that is not a valid chart is
        left as the code it is."""
        if "```chart" not in (answer or ""):
            return answer, []
        from iatoolkit.services.chart_service import ChartService
        charts = []
        builder = ChartService(sql_service=None)

        def replace(match: re.Match) -> str:
            try:
                spec = json.loads(match.group(1))
                if not isinstance(spec, dict) or not spec.get("data"):
                    return match.group(0)
                spec.pop("database_key", None)
                spec.pop("query", None)
                created = builder.create_chart("", **spec)
            except Exception as e:
                logging.info("A ```chart block is not a valid chart, left as code: %s", e)
                return match.group(0)
            chart = created[CHART_RESULT_KEY]
            charts.append(chart)
            return created["marker"]

        return cls._FENCED_CHART_RE.sub(replace, answer), charts

    @staticmethod
    def _split_tool_result_chart(result):
        """The chart a tool result carries (BL-025), and the result without it."""
        if not isinstance(result, dict) or CHART_RESULT_KEY not in result:
            return result, None
        sanitized = dict(result)
        chart = sanitized.pop(CHART_RESULT_KEY, None)
        return sanitized, chart if isinstance(chart, dict) else None

    @staticmethod
    def _merge_native_attachments(current_attachments, new_attachments):
        merged = list(current_attachments or [])
        seen = {
            (
                str(item.get("name") or item.get("filename") or "").strip(),
                str(item.get("mime_type") or item.get("type") or "").strip().lower(),
                str(item.get("base64") or item.get("content") or "").strip(),
            )
            for item in merged
            if isinstance(item, dict)
        }

        for attachment in new_attachments or []:
            if not isinstance(attachment, dict):
                continue
            signature = (
                str(attachment.get("name") or attachment.get("filename") or "").strip(),
                str(attachment.get("mime_type") or attachment.get("type") or "").strip().lower(),
                str(attachment.get("base64") or attachment.get("content") or "").strip(),
            )
            if not signature[0] or not signature[2] or signature in seen:
                continue
            seen.add(signature)
            merged.append(attachment)

        return merged

    @staticmethod
    def _build_tool_telemetry_start_event(
        company_short_name: str,
        function_name: str,
        call_id: str,
        args: dict[str, Any],
        request_source: str = "",
    ) -> dict[str, Any]:
        metadata = {
            "company": company_short_name,
            "tool_name": function_name,
        }
        if call_id:
            metadata["call_id"] = call_id
        if request_source:
            metadata["request_source"] = request_source

        return {
            "metadata": metadata,
            "input": {
                "arguments": llmClient._sanitize_tool_payload_for_telemetry(args),
            },
        }

    @staticmethod
    def _build_tool_telemetry_finish_event(
        function_name: str,
        call_id: str,
        status: Optional[str],
        elapsed_seconds: float,
        result: Any = None,
        error_message: Optional[str] = None,
        output_type: Optional[str] = None,
        attachments_count: int = 0,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "tool_name": function_name,
            "status": status or "unknown",
            "elapsed_ms": int(round(max(elapsed_seconds, 0.0) * 1000)),
        }
        if call_id:
            metadata["call_id"] = call_id
        if output_type:
            metadata["output_type"] = output_type
        if attachments_count:
            metadata["attachments_count"] = attachments_count
        if error_message:
            metadata["error_message"] = llmClient._truncate_telemetry_string(str(error_message))

        event: dict[str, Any] = {"metadata": metadata}
        if result is not None:
            event["output"] = {
                "preview": llmClient._sanitize_tool_payload_for_telemetry(result, parent_key="output"),
            }
        return event

    @staticmethod
    def _sanitize_tool_payload_for_telemetry(
        value: Any,
        *,
        parent_key: str = "",
        depth: int = 0,
    ) -> Any:
        if depth >= TELEMETRY_MAX_DEPTH:
            return "[TRUNCATED_DEPTH]"

        if isinstance(value, dict):
            sanitized: dict[str, Any] = {}
            items = list(value.items())
            for index, (key, item) in enumerate(items):
                if index >= TELEMETRY_MAX_COLLECTION_ITEMS:
                    sanitized["__truncated_items__"] = len(items) - TELEMETRY_MAX_COLLECTION_ITEMS
                    break

                key_str = str(key)
                key_name = key_str.strip().lower()
                if llmClient._is_sensitive_telemetry_key(key_name):
                    sanitized[key_str] = TELEMETRY_REDACTED_VALUE
                    continue

                if key_name in {"request_images", "images"} and isinstance(item, list):
                    sanitized[key_str] = {"count": len(item), "content": "[OMITTED_IMAGES]"}
                    continue

                if key_name in {"attachments", "native_attachments", "request_attachments"} and isinstance(item, list):
                    sanitized[key_str] = {"count": len(item), "content": "[OMITTED_ATTACHMENTS]"}
                    continue

                sanitized[key_str] = llmClient._sanitize_tool_payload_for_telemetry(
                    item,
                    parent_key=key_name,
                    depth=depth + 1,
                )
            return sanitized

        if isinstance(value, (list, tuple, set)):
            items = list(value)
            sanitized_items = [
                llmClient._sanitize_tool_payload_for_telemetry(item, parent_key=parent_key, depth=depth + 1)
                for item in items[:TELEMETRY_MAX_COLLECTION_ITEMS]
            ]
            if len(items) > TELEMETRY_MAX_COLLECTION_ITEMS:
                sanitized_items.append(f"[TRUNCATED_ITEMS:{len(items) - TELEMETRY_MAX_COLLECTION_ITEMS}]")
            return sanitized_items

        if isinstance(value, (bytes, bytearray)):
            return f"[BINARY:{len(value)} bytes]"

        if isinstance(value, str):
            if llmClient._looks_like_base64(value) or parent_key in {"base64", "data"}:
                return "[REDACTED_BINARY_TEXT]"
            return llmClient._truncate_telemetry_string(value)

        if isinstance(value, (int, float, bool)) or value is None:
            return value

        return llmClient._truncate_telemetry_string(str(value))

    @staticmethod
    def _is_sensitive_telemetry_key(key_name: str) -> bool:
        if not key_name:
            return False

        return any(
            marker in key_name
            for marker in (
                "api_key",
                "apikey",
                "secret",
                "password",
                "token",
                "authorization",
                "credential",
            )
        )

    @staticmethod
    def _looks_like_base64(value: str) -> bool:
        candidate = str(value or "").strip()
        if len(candidate) < 256 or len(candidate) % 4 != 0:
            return False
        return bool(re.fullmatch(r"[A-Za-z0-9+/=\s]+", candidate))

    @staticmethod
    def _truncate_telemetry_string(value: str, max_length: int = TELEMETRY_MAX_STRING_LENGTH) -> str:
        text = str(value or "")
        if len(text) <= max_length:
            return text
        return f"{text[:max_length]}...[truncated]"

    @staticmethod
    def _build_history_messages_from_response(response) -> list[dict]:
        if response is None:
            return []

        assistant_message = {
            "role": "assistant",
            "content": getattr(response, "output_text", "") or "",
        }

        tool_calls = llmClient._serialize_history_tool_calls(getattr(response, "output", None) or [])
        if tool_calls:
            assistant_message["tool_calls"] = tool_calls

        reasoning_content = str(getattr(response, "reasoning_content", "") or "").strip()
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content

        reasoning_details = getattr(response, "reasoning_details", None)
        if reasoning_details:
            assistant_message["reasoning_details"] = reasoning_details

        has_assistant_payload = (
            bool(assistant_message.get("content"))
            or bool(tool_calls)
            or bool(reasoning_content)
            or bool(reasoning_details)
        )
        if not has_assistant_payload:
            return []

        return [assistant_message]

    @staticmethod
    def _serialize_history_tool_calls(tool_calls) -> list[dict]:
        serialized: list[dict] = []
        for tool_call in tool_calls or []:
            if getattr(tool_call, "type", None) != "function_call":
                continue

            call_id = str(getattr(tool_call, "call_id", "") or "").strip()
            name = str(getattr(tool_call, "name", "") or "").strip()
            arguments = str(getattr(tool_call, "arguments", "{}") or "{}")
            if not call_id or not name:
                continue

            serialized.append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments,
                },
            })

        return serialized

    def _process_generated_images(self, response, company_short_name: str):
        """
        Traverse content_parts, detect images in Base64, upload to S3 and update content_parts.
        """
        if not response.content_parts:
            return

        for part in response.content_parts:
            if part.get('type') == 'image':
                source = part.get('source', {})
                if source.get('type') in ['base64', 'url']:
                    try:
                        if source.get('type') == 'url':
                            url = source.get('url')
                            storage_key = None
                        else:
                            # upload image to S3
                            result = self.storage_service.store_generated_image(
                                company_short_name,
                                source.get('data'),
                                source.get('media_type', 'image/png')
                            )
                            url = result['url']
                            storage_key = result['storage_key']

                        # Update content_part: Now it's a remote reference, not base64 anymore.
                        # We keep 'url' for the frontend to display it itself, and storage_key for internal reference.
                        part['source'] = {
                            'type': 'url',
                            'url': url,
                            'storage_key': storage_key,
                            'media_type': source.get('media_type')
                        }

                        # clean data
                        logging.info(f"Imagen procesada y subida: {url}")

                    except Exception as e:
                        logging.error(f"Fallo al subir imagen generada: {e}")

                        # Fallback: keep the base64 and signal the error
                        part['error'] = "Failed to upload image"


    @staticmethod
    def _is_empty_response(response) -> bool:
        return not str(response.output_text or "").strip() and not response.content_parts

    def decode_response(self, response) -> dict:
        message = response.output_text
        decoded_response = {
            "status": False,
            "output_text": message,
            "answer": "",
            "additional_data": {},
            "answer_format": "",
            "error_message": "",
            "parsed_json": None,
        }

        if response.status != 'completed':
            decoded_response[
                'error_message'] = f'LLM ERROR {response.status}: no se completo tu pregunta, intenta de nuevo ...'
            return decoded_response

        if isinstance(message, dict):
            decoded_response["parsed_json"] = message
            if 'answer' not in message or not self._has_additional_data_key(message):
                decoded_response['error_message'] = 'El llm respondio un diccionario invalido: missing "answer" or "additional_data" key'
                return decoded_response

            additional_data = self._extract_additional_data_payload(message)
            decoded_response['status'] = True
            decoded_response['answer'] = message.get('answer', '')
            decoded_response['additional_data'] = additional_data
            decoded_response['answer_format'] = "dict"
            return decoded_response

        clean_message = re.sub(r'^\s*//.*$', '', message, flags=re.MULTILINE)

        if not ('```json' in clean_message or clean_message.strip().startswith('{')):
            additional_data, clean_answer = self._extract_embedded_additional_data_from_text(clean_message)
            decoded_response['status'] = True
            decoded_response['answer'] = clean_answer
            if additional_data is not None:
                decoded_response['additional_data'] = additional_data
            decoded_response['answer_format'] = "plaintext"
            return decoded_response

        try:
            # prepare the message for json load
            json_string = clean_message.strip()
            if json_string.startswith('```json'):
                json_string = json_string[7:]
            if json_string.endswith('```'):
                json_string = json_string[:-3]

            response_dict = json.loads(json_string.strip())
        except Exception as e:
            # --- ESTRATEGIA DE RESPALDO (FALLBACK) CON RESCATE DE DATOS ---
            decoded_response['error_message'] = f'Error decodificando JSON: {str(e)}'

            # Intenta rescatar el contenido de "answer" con una expresión regular más robusta.
            # Este patrón busca "answer": "..." y captura hasta que encuentra el campo de metadata.
            # re.DOTALL es crucial para que `.` coincida con los saltos de línea en el HTML.
            match = re.search(r'"answer"\s*:\s*"(.*?)"\s*,\s*"(?:additional_data|aditional_data)"', clean_message, re.DOTALL)

            if match:
                # ¡Éxito! Se encontró y extrajo el "answer".
                # Se limpia el contenido de escapes JSON para obtener el HTML puro.
                rescued_answer = match.group(1).replace('\\n', '\n').replace('\\"', '"')

                decoded_response['status'] = True
                decoded_response['answer'] = rescued_answer
                additional_data = self._extract_additional_data_from_jsonish_text(clean_message)
                if additional_data is not None:
                    decoded_response['additional_data'] = additional_data
                decoded_response['answer_format'] = "plaintext_fallback_rescued"
            else:
                # Si la regex no encuentra nada, usar el texto completo como último recurso.
                decoded_response['status'] = True
                decoded_response['answer'] = clean_message
                decoded_response['answer_format'] = "plaintext_fallback_full"
        else:
            # --- SOLO SE EJECUTA SI EL TRY FUE EXITOSO ---
            decoded_response["parsed_json"] = response_dict
            if 'answer' not in response_dict or not self._has_additional_data_key(response_dict):
                decoded_response['error_message'] = f'faltan las claves "answer" o "additional_data" en el JSON'

                # fallback
                decoded_response['status'] = True
                # JSON, not str(): the Python repr ({'a': True}) is not JSON and
                # nobody downstream (a person, a Loop) can read it back.
                decoded_response['answer'] = json.dumps(response_dict, ensure_ascii=False, default=str)
                decoded_response['answer_format'] = "json_fallback"
            else:
                # El diccionario JSON es perfecto.
                additional_data = self._extract_additional_data_payload(response_dict)
                decoded_response['status'] = True
                decoded_response['answer'] = response_dict.get('answer', '')
                decoded_response['additional_data'] = additional_data
                decoded_response['answer_format'] = "json_string"

        return decoded_response

    @staticmethod
    def _has_additional_data_key(payload: dict) -> bool:
        return isinstance(payload, dict) and (
            "additional_data" in payload or "aditional_data" in payload
        )

    @staticmethod
    def _extract_additional_data_payload(payload: dict):
        if not isinstance(payload, dict):
            return {}
        value = (
            payload.get("additional_data")
            if "additional_data" in payload
            else payload.get("aditional_data", {})
        )
        return {} if value is None else value

    @staticmethod
    def _extract_additional_data_from_jsonish_text(text: str):
        if not isinstance(text, str) or not text.strip():
            return None

        match = re.search(r'"(?:additional_data|aditional_data)"\s*:', text)
        if not match:
            return None

        value_start = match.end()
        while value_start < len(text) and text[value_start].isspace():
            value_start += 1
        if value_start >= len(text):
            return None

        raw_value = llmClient._extract_jsonish_value(text, value_start)
        if raw_value is None:
            return None

        for loader in (json.loads, yaml.safe_load):
            try:
                parsed = loader(raw_value)
            except Exception:
                continue
            return {} if parsed is None else parsed

        return None

    @staticmethod
    def _extract_embedded_additional_data_from_text(text: str):
        if not isinstance(text, str) or not text.strip():
            return None, text

        for match in re.finditer(r'"(?:additional_data|aditional_data)"\s*:', text):
            object_start = text.rfind("{", 0, match.start())
            while object_start != -1:
                raw_object = llmClient._extract_jsonish_value(text, object_start)
                if raw_object:
                    for loader in (json.loads, yaml.safe_load):
                        try:
                            parsed = loader(raw_object)
                        except Exception:
                            continue
                        if llmClient._has_additional_data_key(parsed):
                            additional_data = llmClient._extract_additional_data_payload(parsed)
                            clean_text = (text[:object_start] + text[object_start + len(raw_object):]).strip()
                            return additional_data, clean_text

                object_start = text.rfind("{", 0, object_start)

        return None, text

    @staticmethod
    def _extract_jsonish_value(text: str, start: int) -> str | None:
        opener = text[start]
        matching = {"{": "}", "[": "]"}
        if opener in matching:
            stack = [matching[opener]]
            quote = None
            escaped = False

            for pos in range(start + 1, len(text)):
                char = text[pos]
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                    continue

                if char in {"'", '"'}:
                    quote = char
                    continue

                if char in matching:
                    stack.append(matching[char])
                    continue

                if stack and char == stack[-1]:
                    stack.pop()
                    if not stack:
                        return text[start:pos + 1].strip()

            return None

        if opener in {"'", '"'}:
            quote = opener
            escaped = False
            for pos in range(start + 1, len(text)):
                char = text[pos]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    return text[start:pos + 1].strip()
            return None

        value_end = start
        while value_end < len(text) and text[value_end] not in {",", "}", "\n"}:
            value_end += 1

        return text[start:value_end].strip() or None

    def _apply_response_contract(self, decoded_response: dict, response_contract: Optional[Dict[str, Any]]) -> dict:
        if not isinstance(decoded_response, dict):
            return decoded_response

        decoded_response.setdefault("structured_output", None)
        decoded_response.setdefault("schema_valid", None)
        decoded_response.setdefault("schema_errors", [])
        decoded_response.setdefault("schema_mode", None)
        decoded_response.setdefault("schema_applied", False)

        if not isinstance(response_contract, dict):
            return self._apply_legacy_structured_fallback(decoded_response)

        schema = response_contract.get("schema")
        if not isinstance(schema, dict):
            return self._apply_legacy_structured_fallback(decoded_response)

        schema_mode = str(response_contract.get("schema_mode") or "best_effort").strip().lower()
        response_mode = str(response_contract.get("response_mode") or "chat_compatible").strip().lower()
        provider = str(response_contract.get("provider") or "").strip().lower()
        allow_additional_property_repair = provider == "openai_compatible"
        # In strict mode the provider got every optional field as nullable
        # (StructuredOutputService.to_strict_schema): a null there means absent.
        drop_optional_nulls = schema_mode == "strict"
        candidates: list[Any] = []
        seen: set[str] = set()

        def _add_candidate(value: Any):
            if value is None:
                return
            try:
                signature = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
            except Exception:
                signature = str(value)
            if signature in seen:
                return
            seen.add(signature)
            candidates.append(value)

        parsed_json = decoded_response.get("parsed_json")
        _add_candidate(parsed_json)

        if isinstance(parsed_json, dict):
            _add_candidate(parsed_json.get("answer"))
            _add_candidate(self._extract_additional_data_payload(parsed_json))

        _add_candidate(decoded_response.get("additional_data"))
        _add_candidate(decoded_response.get("answer"))
        _add_candidate(decoded_response.get("output_text"))

        evaluations = [
            StructuredOutputService.evaluate_output(
                raw_output=candidate, schema=schema, drop_optional_nulls=drop_optional_nulls,
            )
            for candidate in candidates
        ]
        repaired_evaluations = []
        if allow_additional_property_repair:
            repaired_evaluations = [
                StructuredOutputService.evaluate_output(
                    raw_output=candidate,
                    schema=schema,
                    drop_optional_nulls=drop_optional_nulls,
                    drop_additional_properties=True,
                )
                for candidate in candidates
            ]

        fallback_evaluations = [
            StructuredOutputService.evaluate_output(
                raw_output=decoded_response.get("output_text"),
                schema=schema,
                drop_optional_nulls=drop_optional_nulls,
            )
        ]
        if allow_additional_property_repair:
            fallback_evaluations.append(
                StructuredOutputService.evaluate_output(
                    raw_output=decoded_response.get("output_text"),
                    schema=schema,
                    drop_optional_nulls=drop_optional_nulls,
                    drop_additional_properties=True,
                )
            )

        evaluation = next(
            (
                item
                for item in (evaluations + repaired_evaluations + fallback_evaluations)
                if item.get("schema_valid")
            ),
            (
                evaluations[0]
                if evaluations
                else repaired_evaluations[0]
                if repaired_evaluations
                else fallback_evaluations[0]
            ),
        )

        decoded_response["schema_applied"] = bool(evaluation.get("schema_present"))
        decoded_response["schema_valid"] = bool(evaluation.get("schema_valid"))
        decoded_response["schema_errors"] = evaluation.get("errors") or []
        decoded_response["schema_mode"] = schema_mode

        if not decoded_response["schema_valid"]:
            if schema_mode == "strict":
                raise IAToolkitException(
                    IAToolkitException.ErrorType.LLM_ERROR,
                    f"The response does not match the configured output schema: {'; '.join(decoded_response['schema_errors'])}",
                )
            return decoded_response

        structured_output = evaluation.get("structured_output")
        decoded_response["structured_output"] = structured_output
        decoded_response["status"] = True
        decoded_response["error_message"] = ""

        if response_mode == "structured_only":
            decoded_response["answer"] = ""
            decoded_response["answer_format"] = "structured_only"
            return decoded_response

        if not decoded_response.get("answer"):
            decoded_response["answer"] = StructuredOutputService.render_structured_output_as_html(structured_output)
            decoded_response["answer_format"] = "structured_fallback_html"

        return decoded_response

    def _apply_legacy_structured_fallback(self, decoded_response: dict) -> dict:
        """
        Compatibility fallback:
        if no schema contract was applied, expose additional_data as structured_output when present.
        """
        if not isinstance(decoded_response, dict):
            return decoded_response

        decoded_response.setdefault("structured_output", None)
        decoded_response.setdefault("schema_valid", None)
        decoded_response.setdefault("schema_errors", [])
        decoded_response.setdefault("schema_mode", None)
        decoded_response.setdefault("schema_applied", False)

        if decoded_response.get("structured_output") is not None:
            return decoded_response

        additional_data = self._extract_additional_data_payload(decoded_response)
        if isinstance(additional_data, (dict, list)):
            if isinstance(additional_data, dict) and not additional_data:
                return decoded_response
            if isinstance(additional_data, list) and len(additional_data) == 0:
                return decoded_response
            decoded_response["structured_output"] = additional_data

        return decoded_response

    def serialize_response(self, response, decoded_response, parts=None):
        response_dict = {
            "format": decoded_response.get('answer_format', ''),
            "error_message": decoded_response.get('error_message', ''),
            "output": decoded_response.get('output_text', ''),
            "id": response.id,
            "model": response.model,
            "status": response.status,
            "additional_data": self._extract_additional_data_payload(decoded_response),
            "structured_output": decoded_response.get("structured_output"),
            "schema_valid": decoded_response.get("schema_valid"),
            "schema_errors": decoded_response.get("schema_errors", []),
            "schema_mode": decoded_response.get("schema_mode"),
            "schema_applied": decoded_response.get("schema_applied", False),
        }
        if parts:
            # Kept with the turn so the answer can be drawn again (BL-025).
            response_dict["parts"] = parts
        return response_dict

    def get_stats(self, response):
        stats_dict = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "total_tokens": response.usage.total_tokens,
            **self._cache_stats(response.usage),
        }
        provider_stats = self._build_provider_stats(getattr(response, "provider_metadata", None))
        if provider_stats:
            stats_dict.update(provider_stats)
        return stats_dict

    #: Parts of `input_tokens` the providers price apart. Absent when the
    #: provider does not report them.
    CACHE_STATS_KEYS = ("cached_input_tokens", "cache_write_tokens")

    @classmethod
    def _cache_stats(cls, usage) -> dict:
        figures = {key: getattr(usage, key, None) for key in cls.CACHE_STATS_KEYS}
        return {key: value for key, value in figures.items() if isinstance(value, int)}

    @classmethod
    def _model_call_stats(cls, model_round: int, response, started_at: float) -> dict:
        """What one model call of the turn consumed and how long it took."""
        usage = response.usage
        return {
            "round": model_round,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            **cls._cache_stats(usage),
            "ms": int(round((time.time() - started_at) * 1000)),
            "tool_calls": sum(1 for item in (response.output or []) if item.type == "function_call"),
        }

    @staticmethod
    def _build_provider_stats(provider_metadata: dict | None) -> dict:
        if not isinstance(provider_metadata, dict) or not provider_metadata:
            return {}

        provider = str(provider_metadata.get("provider") or "").strip()
        routed_provider = str(provider_metadata.get("provider_name") or "").strip()

        stats: dict = {}
        if provider:
            stats["provider"] = provider
        if routed_provider:
            stats["routed_provider"] = routed_provider

        openrouter_metadata = provider_metadata.get("openrouter")
        if isinstance(openrouter_metadata, dict) and openrouter_metadata:
            stats["openrouter"] = openrouter_metadata

        provider_call = {}
        if provider:
            provider_call["provider"] = provider
        if routed_provider:
            provider_call["routed_provider"] = routed_provider
        if provider_call:
            stats["provider_calls"] = [provider_call]

        return stats

    def _describe_llm_provider(self, company_short_name: str, model: str) -> str:
        describe_provider = getattr(self.llm_proxy, "describe_provider", None)
        if not callable(describe_provider):
            return "unknown"
        try:
            provider = describe_provider(company_short_name, model)
        except Exception:
            logging.exception("Failed to describe LLM provider for model '%s'", model)
            return "unknown"
        normalized = str(provider or "").strip().lower()
        return normalized or "unknown"

    @staticmethod
    def add_stats(stats1: dict, stats2: dict) -> dict:
        stats1 = dict(stats1 or {})
        stats2 = dict(stats2 or {})
        stats_dict = {
            **stats1,
            **stats2,
            "model": stats2.get('model') or stats1.get('model', ''),
            "input_tokens": (stats1.get('input_tokens') or 0) + (stats2.get('input_tokens') or 0),
            "output_tokens": (stats1.get('output_tokens') or 0) + (stats2.get('output_tokens') or 0),
            "total_tokens": (stats1.get('total_tokens') or 0) + (stats2.get('total_tokens') or 0),
        }
        for key in llmClient.CACHE_STATS_KEYS:
            if key in stats1 or key in stats2:
                stats_dict[key] = (stats1.get(key) or 0) + (stats2.get(key) or 0)
        provider_calls = []
        for stats in (stats1, stats2):
            for provider_call in stats.get("provider_calls") or []:
                if isinstance(provider_call, dict) and provider_call not in provider_calls:
                    provider_calls.append(provider_call)
        if provider_calls:
            stats_dict["provider_calls"] = provider_calls
        return stats_dict

    @staticmethod
    def _execution_trace_columns(execution_trace: Optional[Dict[str, Any]]) -> dict:
        """Maps the caller's execution trace onto the LLMQuery trace columns."""
        if not isinstance(execution_trace, dict):
            return {}

        columns = {}
        prompt_name = str(execution_trace.get("prompt_name") or "").strip()
        if prompt_name:
            columns["prompt_name"] = prompt_name
        prompt_inputs = execution_trace.get("prompt_inputs")
        if isinstance(prompt_inputs, dict):
            columns["prompt_inputs"] = prompt_inputs
        input_files = execution_trace.get("input_files")
        if isinstance(input_files, list) and input_files:
            columns["input_files"] = input_files
        return columns

    @classmethod
    def _compact_execution_metadata_for_stats(cls, key: str, value):
        if key == "tool_router":
            return cls._compact_tool_router_stats(value)
        return value

    @staticmethod
    def _compact_tool_router_stats(metrics):
        if not isinstance(metrics, dict):
            return metrics

        compact = {}
        scalar_keys = (
            "candidate_count",
            "selected_count",
            "selection_mode",
            "fallback_reason",
            "selector_latency_ms",
            "router_skipped",
            "hard_disable_tools",
        )
        for key in scalar_keys:
            if key in metrics:
                compact[key] = metrics.get(key)

        list_count_keys = {
            "configured_tool_names": "configured_count",
            "matched_tool_names": "matched_count",
            "missing_tool_names": "missing_count",
            "forced_tool_names": "forced_count",
            "selected_system_prompt_keys": "selected_system_prompt_count",
        }
        for source_key, target_key in list_count_keys.items():
            value = metrics.get(source_key)
            if isinstance(value, list):
                compact[target_key] = len(value)

        hook_metadata = metrics.get("hook_metadata")
        if isinstance(hook_metadata, dict):
            for key in ("top_k", "top_n", "min_confidence", "shadow_mode"):
                if key in hook_metadata:
                    compact[key] = hook_metadata.get(key)
            selected_tool_names = hook_metadata.get("selected_tool_names")
            if isinstance(selected_tool_names, list):
                compact["hook_selected_count"] = len(selected_tool_names)
            ranked_tools_preview = hook_metadata.get("ranked_tools_preview")
            if isinstance(ranked_tools_preview, list):
                compact["ranked_preview_count"] = len(ranked_tools_preview)

        return compact


    def _create_sql_retry_prompt(self, function_name: str, sql_query: str, db_error: str) -> str:
        return f"""
        ## ERROR DE EJECUCIÓN DE HERRAMIENTA

        **Estado:** Fallido
        **Herramienta:** `{function_name}`

        La ejecución de la consulta SQL falló.

        **Error específico de la base de datos:**
        {db_error}
        **Consulta SQL que causó el error:**
        sql {sql_query}

        **INSTRUCCIÓN OBLIGATORIA:**
        1.  Analiza el error y corrige la consulta SQL anterior. Si dice que una columna o una tabla
            no existe, pide primero sus columnas reales con `iat_sql_schema`; no adivines otro nombre.
        2.  Llama a la herramienta `{function_name}` **OTRA VEZ** con la consulta corregida.
        3.  **NO** respondas al usuario con este mensaje de error. Tu ÚNICA acción debe ser volver a llamar a la herramienta con la solución.
        """

    def format_answer(self, answer: str, execution_metadata: Optional[Dict[str, Any]] = None,
                      parts: Optional[List[Dict[str, Any]]] = None):
        delivery_channel = str((execution_metadata or {}).get("delivery_channel") or "").strip().lower()
        if delivery_channel == "whatsapp":
            # Charts are drawn by the web chat only (BL-025): their markers go.
            return self.format_plaintext(CHART_MARKER_RE.sub("", answer or ""))
        return self.place_parts(self.format_html(answer), parts)

    #: Where a part (a chart, BL-025) is drawn: an empty block the chat fills.
    PART_SLOT_TEMPLATE = '<div class="iat-part" data-part-id="{id}"></div>'

    @classmethod
    def place_parts(cls, html: str, parts: Optional[List[Dict[str, Any]]] = None) -> str:
        """The answer's parts in place: the slots the chat fills (BL-025).

        A chart marker on its own line is its own paragraph and becomes the
        slot; a marker for a chart this turn did not draw is dropped. A file
        whose link the answer already has is drawn there by the chat; one the
        answer never linked, like a chart never placed, goes after the answer,
        so neither is lost."""
        parts = [part for part in (parts or []) if isinstance(part, dict) and part.get("id")]
        known = [str(part["id"]) for part in parts if part.get("kind") != "file"]
        placed: list[str] = []
        for part in parts:
            if part.get("kind") == "file" and part.get("url"):
                url = str(part["url"])
                if url in (html or "") or html_lib.escape(url, quote=True) in (html or ""):
                    placed.append(str(part["id"]))
                else:
                    known.append(str(part["id"]))

        def slot(match: re.Match) -> str:
            part_id = match.group(1)
            if part_id not in known or part_id in placed:
                return ""
            placed.append(part_id)
            return cls.PART_SLOT_TEMPLATE.format(id=part_id)

        marker = CHART_MARKER_RE.pattern
        html = re.sub(r"<p>\s*" + marker + r"\s*</p>", slot, html or "")
        html = re.sub(marker, slot, html)
        html = re.sub(r"<p>\s*</p>", "", html)
        missing = [part_id for part_id in known if part_id not in placed]
        if missing:
            html = html.rstrip() + "\n" + "\n".join(cls.PART_SLOT_TEMPLATE.format(id=part_id) for part_id in missing)
        return html

    #: Block-level HTML a model writes between markdown paragraphs (a table, a
    #: list, a download paragraph). Only top-level blocks: rows and items live
    #: inside them.
    _HTML_BLOCK_TAGS = r"(?:table|ul|ol|dl|div|pre|blockquote|p|h[1-6]|hr|section|details)"
    #: highlightjs-lang keeps fenced code as plain <pre><code>: without it markdown2
    #: highlights with pygments when it happens to be installed, so the same
    #: answer rendered differently per environment (nh3 then drops its classes).
    #: markdown-in-html renders markdown inside an HTML block marked
    #: markdown="1" (see mark_markdown_in_html_containers).
    _MARKDOWN_EXTRAS = ["tables", "fenced-code-blocks", "highlightjs-lang", "cuddled-lists", "strike", "code-friendly",
                        "markdown-in-html"]
    #: Container tags a model wraps markdown in (a prompt asks for
    #: `<div class="seccion">` and the model writes `### Title` and a pipe table
    #: inside). Not details: markdown2 mangles its <summary> when marked.
    _MARKDOWN_CONTAINER_TAGS = r"(?:div|section)"

    @classmethod
    def normalize_html_blocks(cls, text: str) -> str:
        """Makes markdown with HTML blocks in it render as both (BL-023).

        Markdown only treats a line of HTML as a block when it starts the line
        and is set apart by blank lines; models write `</table>` and the next
        paragraph on consecutive lines, and indent HTML (which markdown reads
        as code). Outside fenced code, block tags at the start of a line lose
        their indentation, and get a blank line before an opening tag and after
        a closing one. The chat applies the same rule to the live answer.
        """
        tags = cls._HTML_BLOCK_TAGS
        parts = re.split(r"(^```.*?^```[ \t]*$)", text, flags=re.MULTILINE | re.DOTALL)
        for index in range(0, len(parts), 2):  # even parts are outside code fences
            part = parts[index]
            part = re.sub(rf"(?im)^[ \t]+(?=</?{tags}\b)", "", part)
            part = re.sub(rf"(?i)(</{tags}>)[ \t]*\n(?![ \t]*\n)", r"\1\n\n", part)
            part = re.sub(rf"(?im)([^\n])\n(?=<{tags}\b)", r"\1\n\n", part)
            parts[index] = part
        return "".join(parts)

    @classmethod
    def mark_markdown_in_html_containers(cls, text: str) -> str:
        """Lets markdown inside a <div> or <section> render.

        Markdown passes a block of HTML through untouched, so a model that wraps
        its headings and pipe tables in a <div> got them shown as raw `###` and
        `|`. Each container opening a line (outside fenced code) gets
        markdown="1", which markdown2's markdown-in-html extra reads and drops;
        HTML inside it still passes through as HTML.
        """
        tags = cls._MARKDOWN_CONTAINER_TAGS
        parts = re.split(r"(^```.*?^```[ \t]*$)", text, flags=re.MULTILINE | re.DOTALL)
        for index in range(0, len(parts), 2):  # even parts are outside code fences
            parts[index] = re.sub(
                rf"(?im)^<({tags})\b(?![^>]*\bmarkdown=)([^>]*)>",
                r'<\1 markdown="1"\2>',
                parts[index],
            )
        return "".join(parts)

    def format_html(self, answer: str):
        if not answer:
            return ""

        # Markdown, HTML, or both: models mix them (an HTML table, then markdown
        # bullets). Rendering everything as markdown lets HTML blocks through
        # untouched and still renders the markdown around them; deciding "it has
        # a tag, so it is HTML" left that markdown raw and glued its lines.
        html_answer = self._render_markdown(answer)

        # The result is injected into the chat DOM as HTML (and stored, then shown
        # again in the admin monitoring inspector). The model echoes whatever it
        # was fed - SQL rows, RAG documents, tool results - so an <img onerror>,
        # <svg onload> or javascript: link planted in tenant data would otherwise
        # run in every viewer's browser, including admins'. nh3 is an allowlist
        # sanitizer: it keeps the formatting markdown2 produces (headings, lists,
        # tables, code, links, images) and strips scripts, event handlers,
        # iframes/objects and javascript:/data: URLs.
        cleaned = nh3.clean(html_answer, attributes=self._SANITIZER_ATTRIBUTES,
                            allowed_classes=self._SANITIZER_CLASSES)
        # A class with nothing allowed left in it is noise.
        return cleaned.replace(' class=""', '')

    #: nh3's default allowlist plus `align` on table cells: a markdown table's
    #: column alignment (`---:`), which markdown2 writes as a style nh3 drops.
    _SANITIZER_ATTRIBUTES = {
        **{tag: set(attrs) for tag, attrs in nh3.ALLOWED_ATTRIBUTES.items()},
        "th": set(nh3.ALLOWED_ATTRIBUTES.get("th", set())) | {"align"},
        "td": set(nh3.ALLOWED_ATTRIBUTES.get("td", set())) | {"align"},
    }
    #: The one code class that survives sanitizing: a ```mermaid block, which the
    #: chat draws as a diagram (BL-025). Every other class is dropped.
    _SANITIZER_CLASSES = {"code": {"language-mermaid"}}
    _CELL_ALIGN_STYLE = re.compile(r'\sstyle="text-align:\s*(left|right|center);?"', re.IGNORECASE)

    def _render_markdown(self, answer: str) -> str:
        html_answer = markdown2.markdown(
            self.mark_markdown_in_html_containers(self.normalize_html_blocks(str(answer))),
            extras=self._MARKDOWN_EXTRAS,
        ).strip()
        # Same attribute the live answer gets from marked, so both look the same.
        return self._CELL_ALIGN_STYLE.sub(r' align="\1"', html_answer)

    def format_plaintext(self, answer: str):
        """The answer for a channel without HTML (WhatsApp): its markdown read as
        text, bold and italics in WhatsApp's own marks, links with their URL."""
        if not answer:
            return ""

        normalized = self._render_markdown(answer)
        # A table reads row by row: drop the layout whitespace between its tags.
        normalized = re.sub(r"<table\b.*?</table>", lambda m: re.sub(r">\s+<", "><", m.group(0)),
                            normalized, flags=re.IGNORECASE | re.DOTALL)
        normalized = re.sub(r"</\s*li\s*>\s*", "</li>", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                            lambda m: m.group(2) if m.group(1) in m.group(2) else f"{m.group(2)}: {m.group(1)}",
                            normalized, flags=re.IGNORECASE | re.DOTALL)
        normalized = re.sub(r"<\s*(strong|b)\s*>(.*?)<\s*/\s*\1\s*>", r"*\2*", normalized,
                            flags=re.IGNORECASE | re.DOTALL)
        normalized = re.sub(r"<\s*(em|i)\s*>(.*?)<\s*/\s*\1\s*>", r"_\2_", normalized,
                            flags=re.IGNORECASE | re.DOTALL)
        normalized = re.sub(r"<\s*h[1-6][^>]*>(.*?)<\s*/\s*h[1-6]\s*>", r"*\1*\n", normalized,
                            flags=re.IGNORECASE | re.DOTALL)
        normalized = re.sub(r"</\s*t[hd]\s*>", " | ", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\s*\|\s*</\s*tr\s*>", "\n", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"<\s*br\s*/?\s*>", "\n", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"</\s*p\s*>", "\n\n", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"</\s*div\s*>", "\n", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"<\s*li\s*>", "- ", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"</\s*li\s*>", "\n", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"<[^>]+>", "", normalized)
        normalized = unescape(normalized)
        normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
        normalized = re.sub(r"[ \t]+\n", "\n", normalized)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized)
        return normalized.strip()

    def count_tokens(self, text, history = []):
        return self._count_text_tokens((text or "") + json.dumps(history))

    def _count_text_tokens(self, content: str) -> int:
        """Tokens of `content` with the GPT-4o family tokenizer: an estimate for
        other models, close enough to tell what fills the context."""
        content = content or ""
        try:
            if self.encoding is None:
                try:
                    # Preferred encoder for GPT-4o family.
                    self.encoding = tiktoken.encoding_for_model("gpt-4o")
                except KeyError as model_error:
                    # tiktoken raises KeyError when it can't map the model name to a
                    # tokeniser (e.g. a newer model it doesn't recognize yet) - that's
                    # the only failure this fallback is meant to handle. A broader
                    # `except Exception` here would also swallow unrelated signals like
                    # RQ's injected JobTimeoutException if a job timeout happens to fire
                    # mid-call, silently absorbing the timeout instead of letting the
                    # task fail/retry.
                    logging.warning(f"tiktoken encoding_for_model failed, fallback to cl100k_base: {model_error}")
                    # Local fallback for startup/offline compatibility.
                    self.encoding = tiktoken.get_encoding("cl100k_base")

            tokens = self.encoding.encode(content)
            return len(tokens)
        except Exception as e:
            if is_worker_timeout_signal(e):
                raise
            # Safe approximation to keep request flow alive.
            logging.warning(f"Token counting fallback in use: {e}")
            return max(1, len(content) // 4)
