# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""When a demo company stops being usable.

A demo has an end date. The date is written by whoever manages the company's terms,
under ``Company.parameters[ACCESS_EXPIRES_AT]``, and is honoured here: people cannot
sign in, API keys stop working and no model runs. Nothing is deleted, so moving the
date gives everything back.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from iatoolkit.repositories.models import ServiceModel

#: ISO date-time in UTC. Read for demos only: whatever it says, a customer is never cut.
ACCESS_EXPIRES_AT = "access_expires_at"

#: True for a demo of the made-up company itself, kept to be shown by whoever sells. Any
#: other demo carries the name of the prospect it was made for.
DEMO_SHOWCASE = "demo_showcase"

#: Keys of ``Company.parameters`` that the platform writes. The rest mirrors the
#: ``parameters`` section of company.yaml, which is copied over on every load: these
#: survive that copy, and the file cannot set them for a company that already exists.
PLATFORM_PARAMETERS = frozenset({
    ACCESS_EXPIRES_AT,
    "billing_terms_required",
    "demo_industry",
    DEMO_SHOWCASE,
    "runtime_guard",
})


def merge_company_parameters(stored: Any, from_file: Any) -> dict:
    """The file's parameters, with what the platform had stored kept."""
    stored = stored if isinstance(stored, dict) else {}
    from_file = from_file if isinstance(from_file, dict) else {}
    return {
        **{key: value for key, value in from_file.items() if key not in PLATFORM_PARAMETERS},
        **{key: value for key, value in stored.items() if key in PLATFORM_PARAMETERS},
    }


def access_expires_at(company: Any) -> datetime | None:
    """The moment a demo's access ends, or None when it does not end."""
    if company is None or ServiceModel.of(company) is not ServiceModel.demo:
        return None
    parameters = getattr(company, "parameters", None)
    raw = parameters.get(ACCESS_EXPIRES_AT) if isinstance(parameters, dict) else None
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        # A date nobody can read must not take a company down.
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def access_expired(company: Any, now: datetime | None = None) -> bool:
    ends = access_expires_at(company)
    return ends is not None and (now or datetime.now(timezone.utc)) > ends
