"""Leader-election tests: single active candidate + failover (issue #923)."""

from __future__ import annotations

import os
import threading
import time

import pytest

from rpaforge_orchestrator.leader import DEFAULT_LEADER_LOCK_KEY, PgAdvisoryLeader
from tests._fake_pg import FakePgDatabase


def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


@pytest.fixture()
def db() -> FakePgDatabase:
    return FakePgDatabase()


def _candidate(db: FakePgDatabase, on_change=None) -> PgAdvisoryLeader:
    return PgAdvisoryLeader(
        connect=db.connect,
        poll_interval=0.04,
        reconnect_delay=0.04,
        on_change=on_change,
    )


class TestSingleShot:
    def test_only_one_candidate_acquires_lock(self, db: FakePgDatabase) -> None:
        first = _candidate(db)
        second = _candidate(db)
        try:
            assert first.try_acquire_once() is True
            assert second.try_acquire_once() is False
            assert first.is_leader is True
            assert second.is_leader is False
            first.release_once()
            assert first.is_leader is False
            assert second.try_acquire_once() is True
            assert second.is_leader is True
        finally:
            first.release_once()
            second.release_once()
        assert db.advisory_locks == {}

    def test_invalid_configuration_rejected(self) -> None:
        with pytest.raises(ValueError, match="DSN"):
            PgAdvisoryLeader(None)
        with pytest.raises(ValueError, match="poll_interval"):
            PgAdvisoryLeader(connect=lambda: None, poll_interval=0)


class TestBackgroundElection:
    def test_two_candidates_elect_exactly_one_leader(self, db: FakePgDatabase) -> None:
        events_a: list[bool] = []
        events_b: list[bool] = []
        a = _candidate(db, events_a.append)
        b = _candidate(db, events_b.append)
        a.start()
        b.start()
        try:
            assert _wait_until(lambda: a.is_leader != b.is_leader)
            # Hold across several poll cycles: leadership never doubles.
            for _ in range(6):
                time.sleep(0.05)
                assert (a.is_leader, b.is_leader).count(True) == 1
            assert True in events_a or True in events_b
        finally:
            a.stop()
            b.stop()
        assert a.is_leader is False and b.is_leader is False
        assert db.advisory_locks == {}

    def test_failover_when_leader_stops(self, db: FakePgDatabase) -> None:
        a = _candidate(db)
        b = _candidate(db)
        a.start()
        b.start()
        try:
            assert _wait_until(lambda: a.is_leader != b.is_leader)
            leader, follower = (a, b) if a.is_leader else (b, a)
            leader.stop()
            assert _wait_until(lambda: follower.is_leader)
            assert leader.is_leader is False
            assert follower.is_leader is True
        finally:
            a.stop()
            b.stop()

    def test_failover_when_leader_session_drops(self, db: FakePgDatabase) -> None:
        allow_reconnect = threading.Event()
        allow_reconnect.set()
        first_session = threading.Event()

        def _gated_connect():
            if not first_session.is_set():
                first_session.set()
                return db.connect()
            allow_reconnect.wait(timeout=5.0)
            return db.connect()

        a = PgAdvisoryLeader(
            connect=_gated_connect, poll_interval=0.04, reconnect_delay=0.04
        )
        b = _candidate(db)
        a.start()
        b.start()
        try:
            assert _wait_until(lambda: a.is_leader and not b.is_leader)
            for sid in list(db.sessions):
                if db.advisory_locks.get(DEFAULT_LEADER_LOCK_KEY) == sid:
                    allow_reconnect.clear()
                    db.drop_session(sid)
                    break
            assert _wait_until(lambda: b.is_leader)
            # The follower can grab the freed lock before the old leader's
            # next keepalive tick notices its dead session — wait for it.
            assert _wait_until(lambda: a.snapshot()["last_error"] is not None)
            assert a.is_leader is False

            allow_reconnect.set()
            time.sleep(0.15)
            assert (a.is_leader, b.is_leader).count(True) == 1
            assert b.is_leader is True
        finally:
            allow_reconnect.set()
            a.stop()
            b.stop()


@pytest.mark.skipif(
    not os.environ.get("RPAFORGE_TEST_PG_DSN"),
    reason="set RPAFORGE_TEST_PG_DSN to run real-Postgres leader election e2e",
)
def test_real_postgres_two_candidates_elect_one_leader() -> None:
    dsn = os.environ["RPAFORGE_TEST_PG_DSN"]
    a = PgAdvisoryLeader(dsn, poll_interval=0.1, reconnect_delay=0.1)
    b = PgAdvisoryLeader(dsn, poll_interval=0.1, reconnect_delay=0.1)
    a.start()
    b.start()
    try:
        assert _wait_until(lambda: a.is_leader != b.is_leader, timeout=5.0)
        for _ in range(5):
            time.sleep(0.12)
            assert (a.is_leader, b.is_leader).count(True) == 1
        leader, follower = (a, b) if a.is_leader else (b, a)
        leader.stop()
        assert _wait_until(lambda: follower.is_leader, timeout=5.0)
    finally:
        a.stop()
        b.stop()
