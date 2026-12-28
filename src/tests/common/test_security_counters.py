# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import pytest

from iatoolkit.common import rate_limiter, security_counters
from iatoolkit.common.security_counters import (
    BLOCKED,
    LOGIN_AFTER_FAILURES,
    LOGIN_FAILED,
    SIGNALS,
    SUSPICIOUS_FAILURES,
)


class _FakeRedis:
    def __init__(self):
        self.values, self.hashes, self.ttls = {}, {}, {}

    def pipeline(self):
        fake, results = self, []

        class _Pipe:
            def incr(self, key):
                fake.values[key] = fake.values.get(key, 0) + 1
                results.append(fake.values[key])

            def hincrby(self, key, field, amount):
                fake.hashes.setdefault(key, {})
                fake.hashes[key][field] = str(int(fake.hashes[key].get(field, 0)) + amount)
                results.append(int(fake.hashes[key][field]))

            def hgetall(self, key):
                results.append(dict(fake.hashes.get(key, {})))

            def ttl(self, key):
                results.append(fake.ttls.get(key, -1))

            def expire(self, key, seconds):
                fake.ttls[key] = seconds
                results.append(True)
                return self

            def execute(self):
                return list(results)
        return _Pipe()

    def get(self, key, default=""):
        return str(self.values[key]) if key in self.values else default

    def remove(self, key):
        self.values.pop(key, None)


class _Clock:
    now = 1_800_000_000

    def time(self):
        return self.now


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(security_counters, "RedisSessionManager", fake)
    monkeypatch.setattr(rate_limiter, "RedisSessionManager", fake)
    monkeypatch.delenv("IAT_RATE_LIMITS", raising=False)
    return fake


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(security_counters, "time", fake)
    return fake


def test_counts_of_the_last_hour_and_day(redis, clock):
    security_counters.count(LOGIN_FAILED)
    clock.now += 2 * 3600
    security_counters.count(LOGIN_FAILED)

    assert security_counters.read()[LOGIN_FAILED] == {"hour": 1, "day": 2}

    clock.now += 23 * 3600
    assert security_counters.read()[LOGIN_FAILED] == {"hour": 0, "day": 1}
    assert set(redis.ttls.values()) == {25 * 3600}


def test_every_signal_is_told_also_when_nothing_happened(redis):
    assert security_counters.read() == {signal: {"hour": 0, "day": 0} for signal in SIGNALS}


def test_a_login_after_many_failures_is_suspicious_once(redis):
    for _ in range(SUSPICIOUS_FAILURES):
        security_counters.login_failed("Ana@example.com")
    security_counters.login_succeeded("ana@example.com")
    security_counters.login_succeeded("ana@example.com")

    counts = security_counters.read()
    assert counts[LOGIN_FAILED]["hour"] == SUSPICIOUS_FAILURES
    assert counts[LOGIN_AFTER_FAILURES]["hour"] == 1
    assert not any("ana" in key.lower() for key in (*redis.values, *redis.hashes, *redis.ttls))


def test_a_few_typos_or_a_password_reset_are_not_suspicious(redis):
    for _ in range(SUSPICIOUS_FAILURES - 1):
        security_counters.login_failed("ana@example.com")
    security_counters.login_succeeded("ana@example.com")
    for _ in range(SUSPICIOUS_FAILURES):
        security_counters.login_failed("ana@example.com")
    security_counters.forget_failures("ana@example.com")
    security_counters.login_succeeded("ana@example.com")

    assert security_counters.read()[LOGIN_AFTER_FAILURES]["day"] == 0


def test_a_block_counts_once_however_many_attempts_follow(redis):
    for _ in range(6):
        rate_limiter.over_limit("login_ip", "1.2.3.4", (3, 60))
    for _ in range(3):
        rate_limiter.record_failure("login_account", "ana@example.com", (3, 60))
        rate_limiter.is_blocked("login_account", "ana@example.com", (3, 60))

    assert security_counters.read()[BLOCKED]["hour"] == 2


def test_without_redis_nothing_breaks_and_the_reader_is_told(monkeypatch):
    class _Down:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ConnectionError("down")
            return fail
    monkeypatch.setattr(security_counters, "RedisSessionManager", _Down())
    monkeypatch.delenv("IAT_RATE_LIMITS", raising=False)

    security_counters.login_failed("ana@example.com")
    security_counters.login_succeeded("ana@example.com")
    security_counters.forget_failures("ana@example.com")
    with pytest.raises(ConnectionError):
        security_counters.read()


def test_off_together_with_the_limits(redis, monkeypatch):
    monkeypatch.setenv("IAT_RATE_LIMITS", "off")
    security_counters.login_failed("ana@example.com")

    assert not redis.hashes and not redis.values
