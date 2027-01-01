"""A turn that lives in a conversation (BL-001, PR-3)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from iatoolkit.repositories.conversation_repo import ConversationRepo
from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.models import Company, ConversationMessage
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.conversation_service import ConversationService
from iatoolkit.services.history_manager_service import HistoryManagerService
from iatoolkit.services.query_service import QueryService
from tests.services.test_conversation_history import MemorySession, _manager

ANA, BETO = "ana@acme.cl", "beto@acme.cl"


@pytest.fixture
def env():
    db = DatabaseManager("sqlite:///:memory:")
    db.create_all()
    session = db.get_session()
    session.add(Company(name="Acme", short_name="acme"))
    session.commit()
    conversations = ConversationService(ConversationRepo(db), ProfileRepo(db))
    service = QueryService.__new__(QueryService)
    service.conversation_service = conversations
    service.i18n_service = MagicMock(**{"t.side_effect": lambda key, **kw: key})
    service.history_manager = MagicMock(spec=HistoryManagerService)
    service.session_context = MagicMock()
    service._turn = MagicMock(return_value={"valid_response": True, "answer": "<p>42</p>",
                                            "answer_text": "**42**", "query_id": None})
    service._llm_query_turn = service._turn
    return SimpleNamespace(service=service, conversations=conversations)


class TestTurnInAConversation:
    def test_a_turn_without_a_conversation_is_as_before(self, env):
        env.service.llm_query("acme", ANA, question="hola")

        assert "conversation" not in env.service._turn.call_args.kwargs

    def test_create_conversation_starts_one_and_records_the_turn(self, env):
        response = env.service.llm_query("acme", ANA, question="¿cuántas garantías hubo en 2026?",
                                         create_conversation=True, client_data={"source": "chat_ui"})

        conversation = env.conversations.get_for_user("acme", ANA, response["conversation_id"])
        assert conversation.title == "¿cuántas garantías hubo en 2026?"
        assert env.service._turn.call_args.kwargs["conversation"].public_id == conversation.public_id
        messages = env.conversations.messages(conversation)
        assert [(m.role, m.content) for m in messages] == [
            (ConversationMessage.ROLE_USER, "¿cuántas garantías hubo en 2026?"),
            (ConversationMessage.ROLE_ASSISTANT, "**42**"),
        ]
        assert response["user_message_id"] == messages[0].id
        assert response["assistant_message_id"] == messages[1].id
        assert response["conversation"]["title"] == conversation.title

    def test_an_agent_run_keeps_its_instruction_and_its_fields(self, env):
        prompt = SimpleNamespace(custom_fields=[{"data_key": "fecha", "label": "Fecha"}, {"data_key": "sucursal"}])
        env.service.profile_repo = MagicMock()
        env.service.context_builder = MagicMock()
        env.service.context_builder.prompt_service.get_prompt_definition.return_value = prompt

        response = env.service.llm_query(
            "acme", ANA, prompt_name="informe_mora", instruction="solo Santiago", create_conversation=True,
            client_data={"source": "chat_ui", "fecha": "2026-11-30", "sucursal": " ", "otro": "x"})

        assert env.service._turn.call_args.kwargs["instruction"] == "solo Santiago"
        conversation = env.conversations.get_for_user("acme", ANA, response["conversation_id"])
        # The conversation is named after the agent, not after the instruction.
        assert conversation.title == "informe mora"
        shown = env.conversations.messages_for_display(conversation)[0]
        assert shown["prompt_name"] == "informe_mora"
        assert shown["content"] == "solo Santiago"
        assert shown["prompt_params"] == {"fecha": "2026-11-30"}
        # A model that reads the conversation knows which agent ran.
        message = env.conversations.messages(conversation)[0]
        assert env.conversations.text_of(message) == "informe_mora: solo Santiago"

    def test_an_agent_run_without_instruction_is_as_before(self, env):
        response = env.service.llm_query("acme", ANA, prompt_name="informe_mora", create_conversation=True)

        assert "instruction" not in env.service._turn.call_args.kwargs
        message = env.conversations.messages(
            env.conversations.get_for_user("acme", ANA, response["conversation_id"]))[0]
        assert message.content == "informe_mora"
        assert env.conversations.text_of(message) == "informe_mora"

    def test_an_instruction_without_an_agent_is_ignored(self, env):
        env.service.llm_query("acme", ANA, question="hola", instruction="solo Santiago")

        assert "instruction" not in env.service._turn.call_args.kwargs

    def test_a_second_turn_continues_the_conversation(self, env):
        first = env.service.llm_query("acme", ANA, question="uno", create_conversation=True)
        second = env.service.llm_query("acme", ANA, question="dos", conversation_id=first["conversation_id"])

        conversation = env.conversations.get_for_user("acme", ANA, first["conversation_id"])
        assert second["conversation_id"] == first["conversation_id"]
        assert [m.content for m in env.conversations.messages(conversation)] == ["uno", "**42**", "dos", "**42**"]

    def test_someone_elses_conversation_is_not_found(self, env):
        first = env.service.llm_query("acme", ANA, question="uno", create_conversation=True)

        response = env.service.llm_query("acme", BETO, question="dos", conversation_id=first["conversation_id"])

        assert response["error"] is True and response["status_code"] == 404
        assert env.service._turn.call_count == 1

    def test_a_failed_turn_keeps_the_question_and_the_error(self, env):
        env.service._turn.return_value = {"error": True, "error_message": "el modelo falló"}

        response = env.service.llm_query("acme", ANA, question="x", create_conversation=True)

        messages = env.conversations.messages(env.conversations.get_for_user("acme", ANA, response["conversation_id"]))
        assert [(m.role, m.content) for m in messages] == [
            (ConversationMessage.ROLE_USER, "x"), (ConversationMessage.ROLE_SYSTEM_EVENT, "el modelo falló")]

    def test_a_stopped_turn_keeps_only_the_question(self, env):
        env.service._turn.return_value = {"error": True, "cancelled": True, "error_message": "cancelled"}

        response = env.service.llm_query("acme", ANA, question="x", create_conversation=True)

        [message] = env.conversations.messages(env.conversations.get_for_user("acme", ANA, response["conversation_id"]))
        assert message.meta == {"stopped": True}
        assert "assistant_message_id" not in response


class TestConversationHistoryIsRebuilt:
    def _service(self, env, has_context=True):
        service = env.service
        service._access_changed_since_context = MagicMock(return_value=False)
        service.prepare_context = MagicMock()
        service.set_context_for_llm = MagicMock()
        service.session_context.get_context_history.return_value = (
            [{"role": "user", "content": "CONTEXTO"}] if has_context else [])
        # Redis forgot the conversation; once rebuilt, it is there.
        service.session_context.get_history_message_id.return_value = None
        service.history_manager.populate_request_params.side_effect = [False]
        service.history_manager.start_conversation_history.return_value = True
        return service

    def _conversation(self, env):
        conversation = env.conversations.create("acme", ANA)
        env.conversations.append_turn(conversation, question="q1", answer_text="a1", llm_query_id=None,
                                      user_identifier=ANA)
        env.conversations.append_cancelled_turn(conversation, question="detenida", user_identifier=ANA)
        env.conversations.append_turn(conversation, question="q2", answer_text="a2", llm_query_id=None,
                                      user_identifier=ANA)
        return conversation

    def test_from_its_turns_without_the_stopped_ones(self, env):
        service = self._service(env)
        conversation = self._conversation(env)
        company = SimpleNamespace(short_name="acme")

        handle, error = service._ensure_valid_history(company, ANA, "gpt-5.2", "q3", "q3", False,
                                                      conversation=conversation)

        assert error is None and handle.conversation_id == conversation.public_id
        args = service.history_manager.start_conversation_history.call_args
        assert args.args == ("acme", ANA, "gpt-5.2", conversation.public_id)
        assert [t["content"] for t in args.kwargs["turns"]] == ["q1", "a1", "q2", "a2"]
        service.prepare_context.assert_not_called()

    def test_with_its_summary_and_fewer_turns(self, env):
        service = self._service(env)
        conversation = self._conversation(env)
        env.conversations.save_meta(conversation, compaction_summary="Hablaron de ventas.")

        service._ensure_valid_history(SimpleNamespace(short_name="acme"), ANA, "gpt-5.2", "q", "q", False,
                                      conversation=conversation)

        assert service.history_manager.start_conversation_history.call_args.kwargs["summary"] == "Hablaron de ventas."

    def test_the_prepared_context_is_rebuilt_first_when_missing(self, env):
        service = self._service(env, has_context=False)

        service._ensure_valid_history(SimpleNamespace(short_name="acme"), ANA, "gpt-5.2", "q", "q", False,
                                      conversation=self._conversation(env))

        service.prepare_context.assert_called_once()
        service.set_context_for_llm.assert_called_once()

    def test_a_history_in_redis_is_used_as_it_is(self, env):
        service = self._service(env)
        conversation = self._conversation(env)
        service.session_context.get_history_message_id.return_value = env.conversations.messages(conversation)[-1].id
        service.history_manager.populate_request_params.side_effect = [False]

        handle, error = service._ensure_valid_history(SimpleNamespace(short_name="acme"), ANA, "gpt-5.2", "q", "q",
                                                      False, conversation=conversation)

        assert error is None
        service.history_manager.start_conversation_history.assert_not_called()


class TestSwitchingModels:
    """Each model keeps its own history; coming back to one, it knows what the others said."""

    TERRA, DEEPSEEK = "gpt-6.1-terra", "deepseek-v4.1-flash"

    @pytest.fixture
    def chat(self, env):
        service = env.service
        session = MemorySession()
        for model in (self.TERRA, self.DEEPSEEK):
            session.save_context_history("acme", ANA, [{"role": "user", "content": "CONTEXTO"}], model=model)
        service.session_context = session
        service.history_manager = _manager(session)
        service._access_changed_since_context = MagicMock(return_value=False)
        company = SimpleNamespace(short_name="acme")
        sent = []

        def turn(company_short_name, user, model=None, question="", prompt_name=None, conversation=None, **kwargs):
            if prompt_name:  # an agent runs apart from the history
                return {"valid_response": True, "answer_text": f"informe de {prompt_name}", "query_id": None}
            handle, error = service._ensure_valid_history(company, user, model, question, question, False,
                                                          conversation=conversation)
            assert error is None
            sent.append([m.get("content") or m.get("output") for m in handle.request_params["context_history"]])
            if question == "falla":
                return {"error": True, "error_message": "caído"}
            response = {"valid_response": True, "answer": f"R:{question}", "answer_text": f"R:{question}",
                        "query_id": None}
            if question == "con tool":
                response["history_messages"] = [
                    {"type": "function_call_output", "call_id": "1", "output": "FILAS"},
                    {"role": "assistant", "content": "R:con tool"}]
            service.history_manager.update_history(handle, question, response)
            response[service.HISTORY_MODEL_KEY] = model
            return response

        service._llm_query_turn = turn
        service._declared_prompt_params = MagicMock(return_value={})
        return SimpleNamespace(service=service, sent=sent, session=session)

    def _ask(self, chat, model, question="", **kwargs):
        where = {"conversation_id": self.conversation_id} if getattr(self, "conversation_id", None) else {
            "create_conversation": True}
        response = chat.service.llm_query("acme", ANA, model=model, question=question, **where, **kwargs)
        self.conversation_id = response["conversation_id"]
        return response

    def test_coming_back_to_a_model_it_sees_what_the_other_one_said(self, chat):
        self._ask(chat, self.TERRA, "con tool")
        self._ask(chat, self.DEEPSEEK, "q2")
        self._ask(chat, self.TERRA, "q3")
        self._ask(chat, self.DEEPSEEK, "q4")

        assert chat.sent[1] == ["CONTEXTO", "con tool", "R:con tool"]
        # What terra already had stays, its tool result included; what it missed is added once.
        assert chat.sent[2] == ["CONTEXTO", "con tool", "FILAS", "R:con tool", "q2", "R:q2"]
        assert chat.sent[3] == ["CONTEXTO", "con tool", "R:con tool", "q2", "R:q2", "q3", "R:q3"]

    def test_staying_on_a_model_nothing_is_repeated(self, chat):
        for question in ("q1", "q2", "q3"):
            response = self._ask(chat, self.TERRA, question)

        assert chat.sent[2] == ["CONTEXTO", "q1", "R:q1", "q2", "R:q2"]
        assert chat.service.HISTORY_MODEL_KEY not in response

    def test_a_question_that_failed_on_another_model_is_known(self, chat):
        self._ask(chat, self.TERRA, "q1")
        self._ask(chat, self.DEEPSEEK, "falla")
        self._ask(chat, self.TERRA, "reintenta")

        assert chat.sent[2] == ["CONTEXTO", "q1", "R:q1", "falla"]

    def test_the_run_of_an_agent_is_known_by_the_chat_that_follows(self, chat):
        self._ask(chat, self.TERRA, "q1")
        self._ask(chat, self.TERRA, prompt_name="informe_mora")
        self._ask(chat, self.TERRA, "q2")

        assert chat.sent[1] == ["CONTEXTO", "q1", "R:q1", "informe_mora", "informe de informe_mora"]

    def test_a_history_of_unknown_reach_or_too_far_behind_is_rebuilt(self, chat):
        self._ask(chat, self.TERRA, "con tool")
        history = chat.session._hash("acme", ANA, self.TERRA, self.conversation_id)
        del history["history_message_id"]  # written before this was kept
        self._ask(chat, self.TERRA, "q2")
        assert chat.sent[1] == ["CONTEXTO", "con tool", "R:con tool"]

        chat.service.REHYDRATE_MAX_MESSAGES = 2
        self._ask(chat, self.DEEPSEEK, "q3")
        self._ask(chat, self.DEEPSEEK, "q4")
        self._ask(chat, self.TERRA, "q5")
        assert chat.sent[4] == ["CONTEXTO", "q4", "R:q4"]
