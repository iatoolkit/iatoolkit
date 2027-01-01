# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from iatoolkit.infra.redis_session_manager import RedisSessionManager
from typing import List, Dict, Optional
import json
import logging


class UserSessionContextService:
    """
    Gestiona el contexto de la sesión del usuario usando un único Hash de Redis por sesión.
    Esto mejora la atomicidad y la eficiencia.
    """

    #: A conversation's history lives in its own hash (BL-001) and expires when
    #: nobody uses it: the database keeps the conversation, and a reopened one
    #: is rebuilt from it.
    CONVERSATION_HISTORY_TTL_SECONDS = 24 * 3600

    def _get_session_key(self, company_short_name: str, user_identifier: str, model: str = None,
                         conversation_id: str = None) -> Optional[str]:
        """Devuelve la clave única de Redis para el Hash de sesión del usuario."""
        user_identifier = (user_identifier or "").strip()
        if not company_short_name or not user_identifier:
            return None

        model_key = "" if not model else f"-{model}"
        conversation_key = "" if not conversation_id else f"/conv:{conversation_id}"
        return f"session:{company_short_name}/{user_identifier}{model_key}{conversation_key}"

    def clear_all_context(self, company_short_name: str, user_identifier: str, model: str = None):
        """Clears LLM-related context for a user (history and response IDs), preserving profile_data."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model)
        if session_key:
            # 'profile_data' should not be deleted
            RedisSessionManager.hdel(session_key, "context_version")
            RedisSessionManager.hdel(session_key, "context_history")
            RedisSessionManager.hdel(session_key, "context_tokens")
            # Left by the server-side history removed in BL-009; still cleared so
            # sessions created before it do not keep them.
            RedisSessionManager.hdel(session_key, "last_response_id")
            RedisSessionManager.hdel(session_key, "initial_response_id")
            RedisSessionManager.hdel(session_key, "selected_system_prompt_keys")

    def clear_llm_history(self, company_short_name: str, user_identifier: str, model: str = None,
                          conversation_id: str = None):
        """Clears only the LLM history (context_history, plus the legacy server-side ids)."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if session_key:
            RedisSessionManager.hdel(
                session_key, "last_response_id", "initial_response_id", "context_history", "context_tokens",
                "history_message_id"
            )

    def save_history_message_id(self, company_short_name: str, user_identifier: str, message_id: int,
                                model: str = None, conversation_id: str = None):
        """The last message of the conversation this model's history holds; 0 when it had none yet."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if session_key:
            RedisSessionManager.hset(session_key, "history_message_id", str(int(message_id or 0)))

    def get_history_message_id(self, company_short_name: str, user_identifier: str, model: str = None,
                               conversation_id: str = None) -> Optional[int]:
        """None when it is not known up to where the history goes."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if not session_key:
            return None
        try:
            return int(RedisSessionManager.hget(session_key, "history_message_id"))
        except (TypeError, ValueError):
            return None

    def save_context_tokens(self,
                            company_short_name: str,
                            user_identifier: str,
                            context_tokens: int,
                            model: str = None,
                            conversation_id: str = None):
        """The context size the provider reported for the last turn (BL-009)."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if session_key:
            RedisSessionManager.hset(session_key, "context_tokens", str(int(context_tokens or 0)))

    def get_context_tokens(self, company_short_name: str, user_identifier: str, model: str = None,
                           conversation_id: str = None) -> int:
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if not session_key:
            return 0
        try:
            return int(RedisSessionManager.hget(session_key, "context_tokens") or 0)
        except (TypeError, ValueError):
            return 0

    def save_context_history(
            self,
            company_short_name: str,
            user_identifier: str,
            context_history: List[Dict],
            model: str = None,
            conversation_id: str = None,
    ):
        """Serializes and stores the context history for this user/model combination."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if session_key:
            try:
                history_json = json.dumps(context_history)
                RedisSessionManager.hset(session_key, "context_history", history_json)
                if conversation_id:
                    RedisSessionManager.expire(session_key, self.CONVERSATION_HISTORY_TTL_SECONDS)
            except (TypeError, ValueError) as e:
                logging.error(f"Error serializing context_history for {session_key}: {e}")

    def get_context_history(
            self,
            company_short_name: str,
            user_identifier: str,
            model: str = None,
            conversation_id: str = None,
    ) -> Optional[List[Dict]]:
        """Reads and deserializes the context history for this user/model combination."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model,
                                            conversation_id=conversation_id)
        if not session_key:
            return []

        history_json = RedisSessionManager.hget(session_key, "context_history")
        if not history_json:
            return []

        try:
            return json.loads(history_json)
        except json.JSONDecodeError:
            return []

    def save_profile_data(self, company_short_name: str, user_identifier: str, data: dict):
        session_key = self._get_session_key(company_short_name, user_identifier)
        if session_key:
            try:
                data_json = json.dumps(data)
                RedisSessionManager.hset(session_key, 'profile_data', data_json)
            except (TypeError, ValueError) as e:
                logging.error(f"Error al serializar profile_data para {session_key}: {e}")

    def get_profile_data(self, company_short_name: str, user_identifier: str) -> dict:
        session_key = self._get_session_key(company_short_name, user_identifier)
        if not session_key:
            return {}

        data_json = RedisSessionManager.hget(session_key, 'profile_data')
        if not data_json:
            return {}

        try:
            return json.loads(data_json)
        except json.JSONDecodeError:
            return {}

    def save_selected_system_prompt_keys(self, company_short_name: str, user_identifier: str, keys: list[str]):
        session_key = self._get_session_key(company_short_name, user_identifier)
        if not session_key:
            return

        normalized: list[str] = []
        for item in keys or []:
            if not isinstance(item, str):
                continue
            key = item.strip()
            if not key or key in normalized:
                continue
            normalized.append(key)

        try:
            keys_json = json.dumps(normalized)
            RedisSessionManager.hset(session_key, "selected_system_prompt_keys", keys_json)
        except (TypeError, ValueError) as e:
            logging.error(f"Error serializing selected_system_prompt_keys for {session_key}: {e}")

    def get_selected_system_prompt_keys(self, company_short_name: str, user_identifier: str) -> list[str]:
        session_key = self._get_session_key(company_short_name, user_identifier)
        if not session_key:
            return []

        raw = RedisSessionManager.hget(session_key, "selected_system_prompt_keys")
        if not raw:
            return []

        try:
            values = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            return []

        if not isinstance(values, list):
            return []

        normalized: list[str] = []
        for item in values:
            if not isinstance(item, str):
                continue
            key = item.strip()
            if not key or key in normalized:
                continue
            normalized.append(key)
        return normalized

    def save_access_stamp(self, company_short_name: str, user_identifier: str, stamp: str | None):
        """The company's access stamp the person's cached context was built with (BL-010)."""
        session_key = self._get_session_key(company_short_name, user_identifier)
        if session_key and stamp:
            RedisSessionManager.hset(session_key, "access_stamp", stamp)

    def get_access_stamp(self, company_short_name: str, user_identifier: str) -> Optional[str]:
        session_key = self._get_session_key(company_short_name, user_identifier)
        if not session_key:
            return None
        return RedisSessionManager.hget(session_key, "access_stamp")

    def save_context_version(self,
            company_short_name: str,
            user_identifier: str,
            version: str,
            model: str = None,
        ):
        """Saves the context version for this user/model combination."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model)
        if session_key:
            RedisSessionManager.hset(session_key, "context_version", version)

    def get_context_version(self,
            company_short_name: str,
            user_identifier: str,
            model: str = None,
            ) -> Optional[str]:
        """Returns the context version for this user/model combination."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model)
        if not session_key:
            return None
        return RedisSessionManager.hget(session_key, "context_version")

    def save_prepared_context(self,
            company_short_name: str,
            user_identifier: str,
            context: str,
            version: str,
            model: str = None,
            ):
        """Stores a pre-rendered system context and its version, ready to be sent to the LLM."""
        session_key = self._get_session_key(company_short_name, user_identifier, model=model)
        if session_key:
            RedisSessionManager.hset(session_key, "prepared_context", context)
            RedisSessionManager.hset(session_key, "prepared_context_version", version)

    def get_and_clear_prepared_context(self,
            company_short_name: str,
            user_identifier: str,
            model: str = None,
            ) -> tuple:
        """
        Atomically retrieves the prepared context and its version and then deletes them
        to guarantee they are consumed only once.
        """
        session_key = self._get_session_key(company_short_name, user_identifier, model=model)
        if not session_key:
            return None, None

        pipe = RedisSessionManager.pipeline()
        pipe.hget(session_key, "prepared_context")
        pipe.hget(session_key, "prepared_context_version")
        pipe.hdel(session_key, "prepared_context", "prepared_context_version")
        results = pipe.execute()

        # results[0] is the context, results[1] is the version
        if not results:
            return None, None

        context = RedisSessionManager.normalize_value(results[0]) if len(results) > 0 else None
        version = RedisSessionManager.normalize_value(results[1]) if len(results) > 1 else None
        return context, version

    # --- Métodos de Bloqueo ---
    def acquire_lock(self, lock_key: str, expire_seconds: int) -> bool:
        """Intenta adquirir un lock. Devuelve True si se adquiere, False si no."""
        # SET con NX (solo si no existe) y EX (expiración) es una operación atómica.
        return RedisSessionManager.set(lock_key, "1", ex=expire_seconds, nx=True)

    def release_lock(self, lock_key: str):
        """Libera un lock."""
        RedisSessionManager.remove(lock_key)

    def is_locked(self, lock_key: str) -> bool:
        """Verifica si un lock existe."""
        return RedisSessionManager.exists(lock_key)
