# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""What a person finds when they enter a company: who it is for and where to start.

The text and the questions are the ``welcome`` section of the company's help content.
A demo also says who it was made for, and until when it is open.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from iatoolkit.common.company_access import DEMO_SHOWCASE, access_expires_at
from iatoolkit.repositories.models import ServiceModel

#: How a demo kept to be shown was told before ``DEMO_SHOWCASE``: by the end of its name.
SHOWCASE_SUFFIX = re.compile(r"\s*\(demo\)\s*$", re.IGNORECASE)
#: Its end is said only when it is close enough to matter to who is trying it.
SAY_END_WITHIN = timedelta(days=45)


def demo_entry(company: Any, now: datetime | None = None) -> dict[str, Any] | None:
    """Who a demo is for and its last day; None when the company is not a demo."""
    if company is None or ServiceModel.of(company) is not ServiceModel.demo:
        return None
    name = str(getattr(company, "name", "") or "").strip()
    parameters = getattr(company, "parameters", None)
    showcase = isinstance(parameters, dict) and parameters.get(DEMO_SHOWCASE) is True
    ends = access_expires_at(company)
    return {
        "name": SHOWCASE_SUFFIX.sub("", name) or name,
        "has_prospect": not (showcase or SHOWCASE_SUFFIX.search(name)),
        "ends_on": ends.date() if ends and ends - (now or datetime.now(timezone.utc)) <= SAY_END_WITHIN else None,
    }


def chat_welcome(config_service: Any, company: Any, profile: dict | None) -> dict[str, Any] | None:
    """The welcome of an empty chat; None leaves the usual greeting."""
    if company is None:
        return None
    content = config_service.get_configuration(company.short_name, "help_content")
    welcome = content.get("welcome") if isinstance(content, dict) else None
    if not isinstance(welcome, dict):
        return None
    questions = [
        {"label": str(item.get("label") or ""), "question": str(item["question"])}
        for item in welcome.get("questions") or [] if isinstance(item, dict) and item.get("question")]
    if not questions:
        return None
    # Names are stored as typed or in lower case, depending on how the account was made.
    first_name = (str((profile or {}).get("user_fullname") or "").split() or [""])[0]
    return {
        "name": company.name,
        "demo": demo_entry(company),
        "first_name": first_name[:1].upper() + first_name[1:],
        "text": str(welcome.get("text") or ""),
        "questions": questions,
    }
