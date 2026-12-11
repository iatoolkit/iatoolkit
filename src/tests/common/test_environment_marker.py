from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from iatoolkit.common.environment_marker import environment_marker

TEMPLATES = Path(__file__).resolve().parents[2] / "iatoolkit" / "templates"


@pytest.mark.parametrize("value", [None, "", "production", "PROD", "  "])
def test_production_has_no_marker(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("IAT_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("IAT_ENVIRONMENT", value)

    assert environment_marker() is None


def test_staging_uses_a_short_tag_so_the_tab_keeps_the_tenant_name(monkeypatch):
    monkeypatch.setenv("IAT_ENVIRONMENT", " Staging ")

    assert environment_marker() == {"name": "staging", "tag": "sg"}


def test_another_environment_gets_a_tag_from_its_name(monkeypatch):
    monkeypatch.setenv("IAT_ENVIRONMENT", "development")

    assert environment_marker() == {"name": "development", "tag": "dev"}


def test_tag_renders_only_outside_production():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    tag = env.get_template("_environment_tag.html")

    assert tag.render(iat_environment=None).strip() == ""
    assert ">staging</span>" in tag.render(iat_environment={"name": "staging", "tag": "sg"})


def test_base_layout_prefixes_the_title():
    source = (TEMPLATES / "base.html").read_text()

    assert "<title>{% if iat_environment %}[{{ iat_environment.tag }}] {% endif %}{% block title %}" in source


@pytest.mark.parametrize("header", ["_chat_header.html", "_company_header.html"])
def test_headers_tag_the_tenant_name(header):
    assert "{% include '_environment_tag.html' %}" in (TEMPLATES / header).read_text()
