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


def test_banner_renders_only_outside_production():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    banner = env.get_template("_environment_banner.html")

    assert "iat-environment-banner" not in banner.render(iat_environment=None)
    assert "staging" in banner.render(iat_environment={"name": "staging", "tag": "sg"})


def test_base_layout_prefixes_the_title_and_shows_the_banner():
    source = (TEMPLATES / "base.html").read_text()

    assert "<title>{% if iat_environment %}[{{ iat_environment.tag }}] {% endif %}{% block title %}" in source
    assert "{% include '_environment_banner.html' %}" in source
