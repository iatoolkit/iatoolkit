# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
"""Which environment a page is served from, for the people looking at it (BL-036).

A non-production deployment sets IAT_ENVIRONMENT (staging sets it to
`staging`); production leaves it unset and its pages carry no marker. Pages
show a banner and prefix their browser tab title with a short tag, so nobody
mistakes one environment for the other.
"""

import os

ENVIRONMENT_VAR = "IAT_ENVIRONMENT"
PRODUCTION_NAMES = frozenset({"", "production", "prod"})
# Short on purpose: the tab title still has to show the tenant's name.
TAGS = {"staging": "sg"}


def environment_marker() -> dict | None:
    """`{"name", "tag"}` for a non-production environment, None in production."""
    name = os.getenv(ENVIRONMENT_VAR, "").strip().lower()
    if name in PRODUCTION_NAMES:
        return None
    return {"name": name, "tag": TAGS.get(name, name[:3])}
