from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from iatoolkit.common.demo_entry import chat_welcome, demo_entry

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


def company(name="Banco Andino", service_model="demo", ends="2027-01-31T23:59:59+00:00", **parameters):
    return SimpleNamespace(short_name="banco_andino", name=name, service_model=service_model,
                           parameters={"access_expires_at": ends, **parameters})


def config(content):
    service = MagicMock()
    service.get_configuration.return_value = content
    return service


WELCOME = {"welcome": {"text": "Conectado a una financiera.", "questions": [
    {"label": "Con los datos", "question": "¿Cómo va la mora?"}, {"label": "sin pregunta"}]}}


def test_a_demo_carries_the_name_of_its_prospect_and_its_last_day():
    assert demo_entry(company(), NOW) == {"name": "Banco Andino", "has_prospect": True, "ends_on": date(2027, 1, 31)}


def test_a_demo_kept_to_be_shown_is_for_nobody_and_does_not_say_a_far_end():
    for shown in (company("Financiera Puelmar", ends="2028-12-31T23:59:59", demo_showcase=True),
                  company("Financiera Puelmar (demo)", ends="2028-12-31T23:59:59")):
        assert demo_entry(shown, NOW) == {"name": "Financiera Puelmar", "has_prospect": False, "ends_on": None}


def test_a_customer_is_not_a_demo():
    assert demo_entry(company(service_model="hosted"), NOW) is None
    assert demo_entry(None) is None


def test_the_welcome_greets_by_first_name_and_drops_what_is_not_a_question():
    welcome = chat_welcome(config(WELCOME), company(), {"user_fullname": "maría josé pérez"})
    assert welcome["first_name"] == "María"
    assert welcome["questions"] == [{"label": "Con los datos", "question": "¿Cómo va la mora?"}]
    assert welcome["demo"]["name"] == "Banco Andino"


def test_a_company_that_is_not_a_demo_can_have_a_welcome_too():
    welcome = chat_welcome(config(WELCOME), company(service_model="hosted"), None)
    assert welcome["demo"] is None and welcome["first_name"] == ""


def test_without_questions_the_usual_greeting_stays():
    for content in (None, {}, {"welcome": None}, {"welcome": {"text": "Hola", "questions": []}}):
        assert chat_welcome(config(content), company(), {}) is None
    assert chat_welcome(config(WELCOME), None, {}) is None
