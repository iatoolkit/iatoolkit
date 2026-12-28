# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""An HTTP tool waits on someone else's service: its request must not keep a
database connection meanwhile. With a real pool, not a mock of it."""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from injector import Injector
from sqlalchemy import create_engine, text
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import QueuePool

from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.infra.call_service import CallServiceClient
from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.http_tool_service import HttpToolService

REQUESTS = 4

DIRECT = {"request": {"method": "GET", "url": "https://api.example.com/orders"}}
BRIDGE = {"transport": "bridge", "bridge_id": "b1", "request": {"method": "GET", "target": "erp", "path": "/orders"}}


@pytest.fixture
def db_manager(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'pool.db'}", register_pgvector=False)
    # One connection for every request, so one that keeps it blocks the rest.
    engine = create_engine(manager.engine_url, poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=1,
                           connect_args={"check_same_thread": False})
    manager.scoped_session = scoped_session(sessionmaker(bind=engine, autoflush=False, expire_on_commit=False))
    yield manager
    engine.dispose()


@pytest.mark.parametrize("execution_config", [DIRECT, BRIDGE], ids=["direct", "bridge"])
def test_requests_waiting_on_the_external_service_do_not_use_up_the_pool(db_manager, execution_config):
    # The external service answers only once every request is waiting on it.
    all_waiting = threading.Barrier(REQUESTS, timeout=3)

    def slow_service(*_args, **_kwargs):
        all_waiting.wait()
        return {"ok": True}, 200

    call_service = MagicMock(spec=CallServiceClient)
    call_service.get.side_effect = slow_service
    config_service = MagicMock(spec=ConfigurationService)
    config_service.get_configuration.return_value = {}
    service = HttpToolService(
        call_service=call_service,
        secret_provider=MagicMock(spec=SecretProvider),
        config_service=config_service,
        db_manager=db_manager,
    )
    service.register_transport("bridge", slow_service)

    def request(_number):
        try:
            # What every request does first: check the caller's key, read the tool.
            db_manager.get_session().execute(text("SELECT 1"))
            return service.execute(company_short_name="acme", tool_name="orders",
                                   execution_config=execution_config, input_data={})
        finally:
            db_manager.remove_session()

    with patch.object(HttpToolService, "_validate_target_url"), ThreadPoolExecutor(REQUESTS) as threads:
        futures = [threads.submit(request, number) for number in range(REQUESTS)]

    assert [future.exception() for future in futures] == [None] * REQUESTS
    assert [future.result()["status"] for future in futures] == ["success"] * REQUESTS


def test_the_injector_gives_the_service_the_database_manager(db_manager):
    def bindings(binder):
        binder.bind(DatabaseManager, to=db_manager)
        binder.bind(SecretProvider, to=MagicMock(spec=SecretProvider))
        binder.bind(CallServiceClient, to=MagicMock(spec=CallServiceClient))
        binder.bind(ConfigurationService, to=MagicMock(spec=ConfigurationService))

    assert Injector(bindings).get(HttpToolService).db_manager is db_manager
