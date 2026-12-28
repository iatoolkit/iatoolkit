# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""
How many times something that looks like an attack happened, in the last hour and day.

The limits (`rate_limiter`) and the signup guard stop an attempt and leave a line in the
log that nobody reads. Here the same moments are counted in Redis, so a monitor can tell.
Only numbers are kept: no email, address or key is readable from them.

Never gets in the way: with Redis down nothing is counted and the request goes on.
IAT_RATE_LIMITS=off turns it off together with the limits (automated end-to-end tests).
"""

import hashlib
import logging
import os
import time

from iatoolkit.infra.redis_session_manager import RedisSessionManager

LOGIN_FAILED = "login_failed"
#: An account or an address that used up one of the limits, once per window.
BLOCKED = "blocked"
API_KEY_INVALID = "api_key_invalid"
SIGNUP_REJECTED = "signup_rejected"
#: A password that was right after many that were not: maybe it was guessed.
LOGIN_AFTER_FAILURES = "login_after_failures"
SIGNALS = (LOGIN_FAILED, BLOCKED, API_KEY_INVALID, SIGNUP_REJECTED, LOGIN_AFTER_FAILURES)

#: Failures of an account within an hour of each other that make its next login suspicious.
#: The limit blocks an account at 10 in 15 minutes, so it has to be below that.
SUSPICIOUS_FAILURES = 8

KEY_PREFIX = "iat:security"
BUCKET_SECONDS = 5 * 60
HOUR, DAY = 60 * 60, 24 * 60 * 60


def enabled() -> bool:
    return os.getenv("IAT_RATE_LIMITS", "on").strip().lower() not in ("off", "false", "0")


def _bucket_key(bucket: int) -> str:
    return f"{KEY_PREFIX}:{bucket}"


def _failures_key(account: str) -> str:
    # Hashed so emails are not readable from Redis keys.
    digest = hashlib.sha256(account.strip().lower().encode("utf-8")).hexdigest()[:32]
    return f"{KEY_PREFIX}:failures:{digest}"


def count(signal: str) -> None:
    if not enabled():
        return
    try:
        key = _bucket_key(int(time.time()) // BUCKET_SECONDS)
        pipe = RedisSessionManager.pipeline()
        pipe.hincrby(key, signal, 1)
        pipe.expire(key, DAY + HOUR)
        pipe.execute()
    except Exception as exc:
        logging.warning("security counters unavailable (%s)", type(exc).__name__)


def login_failed(account: str | None) -> None:
    count(LOGIN_FAILED)
    if not account or not enabled():
        return
    try:
        pipe = RedisSessionManager.pipeline()
        pipe.incr(_failures_key(account))
        pipe.expire(_failures_key(account), HOUR)
        pipe.execute()
    except Exception as exc:
        logging.warning("security counters unavailable (%s)", type(exc).__name__)


def login_succeeded(account: str | None) -> None:
    if not account or not enabled():
        return
    try:
        failures = int(RedisSessionManager.get(_failures_key(account), "0") or 0)
    except Exception as exc:
        logging.warning("security counters unavailable (%s)", type(exc).__name__)
        return
    if failures >= SUSPICIOUS_FAILURES:
        logging.warning("event=login_after_failures failures=%s", failures)
        count(LOGIN_AFTER_FAILURES)
    if failures:
        forget_failures(account)


def forget_failures(account: str | None) -> None:
    """After a login, and after a password reset: whoever did it reads that mailbox."""
    if not account or not enabled():
        return
    try:
        RedisSessionManager.remove(_failures_key(account))
    except Exception as exc:
        logging.warning("security counters unavailable (%s)", type(exc).__name__)


def read() -> dict[str, dict[str, int]]:
    """Each signal with its count of the last hour and of the last day. Raises when Redis
    does not answer: a monitor must not take that for a quiet day."""
    now = int(time.time()) // BUCKET_SECONDS
    pipe = RedisSessionManager.pipeline()
    ages = range(DAY // BUCKET_SECONDS + 1)
    for age in ages:
        pipe.hgetall(_bucket_key(now - age))
    totals = {signal: {"hour": 0, "day": 0} for signal in SIGNALS}
    for age, bucket in zip(ages, pipe.execute()):
        for signal, times in bucket.items():
            if signal in totals:
                totals[signal]["day"] += int(times)
                if age <= HOUR // BUCKET_SECONDS:
                    totals[signal]["hour"] += int(times)
    return totals
