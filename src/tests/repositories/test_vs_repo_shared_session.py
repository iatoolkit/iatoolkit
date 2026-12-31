from unittest.mock import MagicMock

from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.models import Company
from iatoolkit.repositories.vs_repo import VSRepo
from iatoolkit.services.embedding_service import EmbeddingService
from iatoolkit.services.storage_service import StorageService


def test_query_keeps_the_callers_objects_attached(tmp_path):
    """A search runs in the middle of a task: what the caller loaded must still be saved after it."""
    db_manager = DatabaseManager(f"sqlite:///{tmp_path / 'test.db'}")
    Company.__table__.create(db_manager._engine)
    session = db_manager.get_session()
    session.add(Company(name="Before", short_name="acme"))
    session.commit()
    company = session.query(Company).filter_by(short_name="acme").one()

    embedding_service = MagicMock(spec=EmbeddingService)
    embedding_service.embed_text.return_value = [0.1, 0.2, 0.3]
    repo = VSRepo(db_manager, embedding_service, MagicMock(spec=StorageService))
    # SQLite has no pgvector: only the statements of the search itself are replaced.
    repo.session = MagicMock(wraps=session)
    repo.session.execute = MagicMock()
    repo.session.execute.return_value.fetchall.return_value = []

    assert repo.query("acme", "anything") == []

    assert company in session
    assert not session().in_transaction()
    company.name = "After"
    session.commit()
    db_manager.remove_session()
    assert session.query(Company).filter_by(short_name="acme").one().name == "After"
