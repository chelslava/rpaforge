"""Dead-letter policies: pure logic, sqlite/pg parity, serve, daemon (issue #897)."""

from __future__ import annotations

import http.client
import io
import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from rpaforge.queues.dead_letter import (
    DeadLetterAction,
    DeadLetterPolicy,
    DeadLetterPolicyEngine,
    decide_dead_letter,
    load_queue_config,
)
from rpaforge.queues.models import QueueItem, QueueItemStatus
from rpaforge.queues.postgres_store import PostgreSQLQueueStore
from rpaforge.queues.sqlite_store import SQLiteQueueStore
from rpaforge.runner.daemon import RunnerDaemon, SQLiteEmbeddedQueue
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.serve import ServeApp, ServeConfig, build_server


def _cmp_ts(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


class _FakeCursor:
    """In-memory interpreter for the SQL shapes PostgreSQLQueueStore issues."""

    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn
        self._rowcount = 0
        self._result: list[tuple] = []

    def execute(self, query: str, params: Any = None) -> None:
        self._result = []
        self._rowcount = 0
        normalized = re.sub(r"\s+", " ", query).strip()
        params = tuple(params or ())
        db = self._conn.db

        if normalized.startswith(("CREATE", "ALTER", "NOTIFY")):
            return

        if normalized.startswith("INSERT INTO work_queue_items"):
            (
                item_id,
                queue_name,
                reference,
                priority,
                payload_json,
                status,
                max_retries,
                defer_until,
                created_at,
                updated_at,
            ) = params
            db["items"][item_id] = {
                "id": item_id,
                "queue_name": queue_name,
                "reference": reference,
                "priority": priority,
                "payload_json": payload_json,
                "status": status,
                "retry_count": 0,
                "max_retries": max_retries,
                "lock_expires_at": None,
                "defer_until": defer_until,
                "error_message": None,
                "created_at": created_at,
                "updated_at": updated_at,
                "cancel_requested": False,
                "dl_requeue_count": 0,
                "dead_lettered_at": None,
                "dl_notified": False,
            }
            self._rowcount = 1
            return

        if normalized.startswith("INSERT INTO queue_dead_letter_policies"):
            queue_name, policy_json, updated_at = params
            db["policies"][queue_name] = (policy_json, updated_at)
            self._rowcount = 1
            return

        if normalized.startswith("DELETE FROM queue_dead_letter_policies"):
            existed = params[0] in db["policies"]
            db["policies"].pop(params[0], None)
            self._rowcount = 1 if existed else 0
            return

        if normalized.startswith("SELECT policy_json FROM queue_dead_letter_policies"):
            entry = db["policies"].get(params[0])
            if entry is not None:
                self._result = [(entry[0],)]
            return

        if normalized.startswith("SELECT queue_name, policy_json, updated_at"):
            self._result = [
                (qname, val[0], val[1]) for qname, val in sorted(db["policies"].items())
            ]
            return

        if normalized.startswith("SELECT status, COUNT(*)"):
            counts: dict[str, int] = {}
            for item in db["items"].values():
                if item["queue_name"] == params[0]:
                    counts[item["status"]] = counts.get(item["status"], 0) + 1
            self._result = list(counts.items())
            return

        if normalized.startswith("UPDATE work_queue_items"):
            if "SET dl_notified = TRUE" in normalized:
                item_id, queue_name = params
                item = db["items"].get(item_id)
                if (
                    item is not None
                    and item["queue_name"] == queue_name
                    and item["status"] == "DeadLetter"
                    and not item["dl_notified"]
                ):
                    item["dl_notified"] = True
                    self._rowcount = 1
                return

            if "dl_requeue_count = dl_requeue_count + 1" in normalized:
                defer_until, updated_at, item_id, queue_name, max_requeues = params
                item = db["items"].get(item_id)
                if (
                    item is not None
                    and item["queue_name"] == queue_name
                    and item["status"] == "DeadLetter"
                    and item["dl_requeue_count"] < max_requeues
                ):
                    item.update(
                        status="New",
                        retry_count=0,
                        error_message=None,
                        lock_expires_at=None,
                        defer_until=defer_until,
                        dl_requeue_count=item["dl_requeue_count"] + 1,
                        dl_notified=False,
                        dead_lettered_at=None,
                        updated_at=updated_at,
                    )
                    self._rowcount = 1
                return

            if "status = 'Expired'" in normalized:
                updated_at, item_id, queue_name = params
                item = db["items"].get(item_id)
                if (
                    item is not None
                    and item["queue_name"] == queue_name
                    and item["status"] == "DeadLetter"
                ):
                    item.update(
                        status="Expired",
                        lock_expires_at=None,
                        defer_until=None,
                        error_message="Dead-letter TTL expired",
                        updated_at=updated_at,
                    )
                    self._rowcount = 1
                return

            if (
                "dl_requeue_count = 0" in normalized
                and "SET status = 'New'" in normalized
            ):
                updated_at, queue_name = params[0], params[1]
                item_id = params[2] if len(params) > 2 else None
                for item in db["items"].values():
                    if (
                        item["queue_name"] == queue_name
                        and item["status"] == "DeadLetter"
                        and (item_id is None or item["id"] == item_id)
                    ):
                        item.update(
                            status="New",
                            retry_count=0,
                            error_message=None,
                            lock_expires_at=None,
                            defer_until=None,
                            dl_requeue_count=0,
                            dead_lettered_at=None,
                            dl_notified=False,
                            updated_at=updated_at,
                        )
                        self._rowcount += 1
                return

            if "SET status = 'Retried', lock_expires_at = NULL" in normalized:
                updated_at, queue_name, now = params
                for item in db["items"].values():
                    if (
                        item["queue_name"] == queue_name
                        and item["status"] == "InProgress"
                        and item["lock_expires_at"] is not None
                        and _cmp_ts(item["lock_expires_at"]) < _cmp_ts(now)
                    ):
                        item["status"] = "Retried"
                        item["lock_expires_at"] = None
                        item["updated_at"] = updated_at
                return

            if "status = 'InProgress', lock_expires_at = %s" in normalized:
                lock_exp, updated_at, item_id = params
                item = db["items"].get(item_id)
                if item is not None and item["status"] in ("New", "Retried"):
                    item.update(
                        status="InProgress",
                        lock_expires_at=lock_exp,
                        updated_at=updated_at,
                    )
                    self._rowcount = 1
                return

            if "retry_count = %s" in normalized:
                (
                    status,
                    retry_count,
                    error_message,
                    defer_until,
                    dead_lettered_at,
                    dl_notified,
                    updated_at,
                    item_id,
                ) = params
                item = db["items"].get(item_id)
                if item is None:
                    return
                item.update(
                    status=status,
                    retry_count=retry_count,
                    error_message=error_message,
                    lock_expires_at=None,
                    defer_until=defer_until,
                    dead_lettered_at=dead_lettered_at,
                    dl_notified=dl_notified,
                    updated_at=updated_at,
                )
                self._rowcount = 1
                return

            raise AssertionError(f"unsupported UPDATE shape: {normalized}")

        if normalized.startswith("SELECT"):
            rows = list(db["items"].values())
            if "WHERE id = %s" in normalized:
                rows = [r for r in rows if r["id"] == params[0]]
            elif "FOR UPDATE SKIP LOCKED" in normalized:
                queue_name, now = params
                rows = [
                    r
                    for r in rows
                    if r["queue_name"] == queue_name
                    and r["status"] in ("New", "Retried")
                    and (
                        r["defer_until"] is None
                        or _cmp_ts(r["defer_until"]) <= _cmp_ts(now)
                    )
                ]
                prio_rank = {"High": 1, "Normal": 2, "Low": 3}
                rows.sort(
                    key=lambda r: (prio_rank.get(r["priority"], 4), r["created_at"])
                )
                rows = rows[:1]
            else:
                if "AND status = %s" in normalized:
                    queue_name, status, limit = params
                    rows = [
                        r
                        for r in rows
                        if r["queue_name"] == queue_name and r["status"] == status
                    ]
                else:
                    queue_name, limit = params
                    rows = [r for r in rows if r["queue_name"] == queue_name]
                rows.sort(key=lambda r: (str(r["created_at"]), r["id"]), reverse=True)
                rows = rows[:limit]
            self._result = [self._row(r) for r in rows]
            return

        raise AssertionError(f"unsupported query shape: {normalized}")

    @staticmethod
    def _row(item: dict[str, Any]) -> tuple:
        return (
            item["id"],
            item["queue_name"],
            item["reference"],
            item["priority"],
            item["payload_json"],
            item["status"],
            item["retry_count"],
            item["max_retries"],
            item["lock_expires_at"],
            item["defer_until"],
            item["error_message"],
            item["created_at"],
            item["updated_at"],
            item["dl_requeue_count"],
            item["dead_lettered_at"],
            item["dl_notified"],
        )

    def fetchone(self) -> tuple | None:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[tuple]:
        return list(self._result)

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class _FakeConnection:
    def __init__(self, shared_db: dict[str, Any] | None = None) -> None:
        self.db = shared_db if shared_db is not None else {"items": {}, "policies": {}}

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        return None


@pytest.fixture(params=["sqlite", "postgres"])
def backend_store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "sqlite":
        return SQLiteQueueStore(db_path=tmp_path / "q.db")
    return PostgreSQLQueueStore(_FakeConnection())


def _make_dead_letter(
    store: Any, queue: str = "jobs", payload: dict[str, Any] | None = None
) -> QueueItem:
    item = store.add_item(
        queue,
        payload if payload is not None else {"diagram_path": "p.process"},
        max_retries=3,
    )
    dead = store.set_item_status(
        item.id, status=QueueItemStatus.FAILED, error_message="boom", retry=False
    )
    assert dead.status == QueueItemStatus.DEAD_LETTER
    return dead


# ---------------------------------------------------------------------------
# Pure logic and validation
# ---------------------------------------------------------------------------


class TestDeadLetterPureLogic:
    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.SUCCESSFUL,
            QueueItemStatus.NEW,
            QueueItemStatus.IN_PROGRESS,
            QueueItemStatus.CANCELLED,
            QueueItemStatus.EXPIRED,
            QueueItemStatus.RETRIED,
        ],
    )
    def test_non_dead_letter_statuses_never_requeued_or_expired(
        self, status: QueueItemStatus
    ) -> None:
        item = QueueItem(
            id="i1",
            queue_name="jobs",
            payload={},
            status=status,
            updated_at="2020-01-01T00:00:00+00:00",
        )
        policy = DeadLetterPolicy(auto_requeue=5, ttl_seconds=1, notify=True)
        decision = decide_dead_letter(
            item, policy, now=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        assert decision.action == DeadLetterAction.NONE
        assert decision.notify is False

    @pytest.mark.parametrize(
        ("count", "auto_requeue", "expected_action"),
        [
            (0, 0, DeadLetterAction.NONE),
            (0, 2, DeadLetterAction.REQUEUE),
            (1, 2, DeadLetterAction.REQUEUE),
            (2, 2, DeadLetterAction.NONE),
            (3, 2, DeadLetterAction.NONE),
        ],
    )
    def test_auto_requeue_budget_table(
        self, count: int, auto_requeue: int, expected_action: DeadLetterAction
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        item = QueueItem(
            id="i",
            queue_name="q",
            payload={},
            status=QueueItemStatus.DEAD_LETTER,
            dl_requeue_count=count,
            dead_lettered_at=(now - timedelta(seconds=10)).isoformat(),
        )
        decision = decide_dead_letter(
            item,
            DeadLetterPolicy(auto_requeue=auto_requeue, backoff_seconds=10),
            now=now,
        )
        assert decision.action == expected_action
        if expected_action == DeadLetterAction.REQUEUE:
            assert decision.defer_seconds == min(3600.0, 10 * (2**count))

    @pytest.mark.parametrize(
        ("age_seconds", "ttl_seconds", "expected"),
        [
            (59, 60, DeadLetterAction.REQUEUE),
            (60, 60, DeadLetterAction.EXPIRE),
            (120, 60, DeadLetterAction.EXPIRE),
        ],
    )
    def test_ttl_boundary_and_precedence(
        self, age_seconds: int, ttl_seconds: int, expected: DeadLetterAction
    ) -> None:
        now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
        item = QueueItem(
            id="i",
            queue_name="q",
            payload={},
            status=QueueItemStatus.DEAD_LETTER,
            dead_lettered_at=(now - timedelta(seconds=age_seconds)).isoformat(),
        )
        decision = decide_dead_letter(
            item,
            DeadLetterPolicy(auto_requeue=5, ttl_seconds=ttl_seconds),
            now=now,
        )
        assert decision.action == expected

    def test_ttl_falls_back_to_updated_at_for_legacy_rows(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        item = QueueItem(
            id="legacy",
            queue_name="q",
            payload={},
            status=QueueItemStatus.DEAD_LETTER,
            dead_lettered_at=None,
            updated_at=(now - timedelta(seconds=100)).isoformat(),
        )
        decision = decide_dead_letter(item, DeadLetterPolicy(ttl_seconds=50), now=now)
        assert decision.action == DeadLetterAction.EXPIRE

    def test_notification_flag_and_dedupe_flag(self) -> None:
        base = QueueItem(
            id="i",
            queue_name="q",
            payload={},
            status=QueueItemStatus.DEAD_LETTER,
        )
        assert decide_dead_letter(base, DeadLetterPolicy()).notify is False
        assert decide_dead_letter(base, DeadLetterPolicy(notify=True)).notify is True
        webhook_only = DeadLetterPolicy(webhook_url="https://example.test/hook")
        assert decide_dead_letter(base, webhook_only).notify is True
        notified = QueueItem(
            **{
                **base.to_dict(),
                "status": QueueItemStatus.DEAD_LETTER,
                "dl_notified": True,
            }
        )
        assert (
            decide_dead_letter(notified, DeadLetterPolicy(notify=True)).notify is False
        )

    @pytest.mark.parametrize(
        "bad",
        [
            {"auto_requeue": -1},
            {"auto_requeue": True},
            {"auto_requeue": 1.5},
            {"auto_requeue": 1001},
            {"backoff_seconds": -1},
            {"backoff_seconds": "60"},
            {"ttl_seconds": 0},
            {"ttl_seconds": -5},
            {"notify": "yes"},
            {"webhook_url": "ftp://example.test"},
            {"webhook_url": ""},
            {"unknown_key": 1},
        ],
    )
    def test_policy_validation_rejects_bad_input(self, bad: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            DeadLetterPolicy.from_dict(bad)

    def test_load_queue_config_formats(self, tmp_path: Path) -> None:
        p1 = tmp_path / "a.json"
        p1.write_text(
            json.dumps({"queues": {"q1": {"auto_requeue": 2}}}), encoding="utf-8"
        )
        assert load_queue_config(p1)["q1"].auto_requeue == 2
        p2 = tmp_path / "b.json"
        p2.write_text(json.dumps({"q2": {"notify": True}}), encoding="utf-8")
        loaded = load_queue_config(p2)
        assert loaded["q2"].notify is True and loaded["q2"].auto_requeue == 0
        p3 = tmp_path / "bad.json"
        p3.write_text(json.dumps({"queues": []}), encoding="utf-8")
        with pytest.raises(ValueError):
            load_queue_config(p3)


# ---------------------------------------------------------------------------
# Store parity and policy engine (parameterized over SQLite and fake-PG)
# ---------------------------------------------------------------------------


class TestStoreParity:
    def test_policy_crud_round_trip_and_isolation(self, backend_store: Any) -> None:
        assert backend_store.get_queue_policy("jobs") is None
        saved = backend_store.set_queue_policy("jobs", {"auto_requeue": 2})
        assert saved["auto_requeue"] == 2 and saved["backoff_seconds"] == 60.0
        assert backend_store.get_queue_policy("jobs")["auto_requeue"] == 2
        assert backend_store.get_queue_policy("other") is None
        listed = backend_store.list_queue_policies()
        assert [entry["queue_name"] for entry in listed] == ["jobs"]
        assert backend_store.delete_queue_policy("jobs") is True
        assert backend_store.delete_queue_policy("jobs") is False
        assert backend_store.get_queue_policy("jobs") is None

    def test_dead_letter_metadata_and_manual_requeue_reset(
        self, backend_store: Any
    ) -> None:
        dead = _make_dead_letter(backend_store)
        assert dead.dead_lettered_at is not None
        assert dead.dl_notified is False
        assert dead.dl_requeue_count == 0
        assert backend_store.get_queue_stats("jobs")["Expired"] == 0

        claimed = backend_store.claim_dead_letter_notification(dead.id, "jobs")
        assert claimed is not None and claimed.dl_notified is True
        assert backend_store.claim_dead_letter_notification(dead.id, "jobs") is None
        assert backend_store.claim_dead_letter_notification(dead.id, "other") is None

        # Setting DeadLetter again must not reset dl_notified / dead_lettered_at.
        again = backend_store.set_item_status(
            dead.id, status=QueueItemStatus.DEAD_LETTER, retry=False
        )
        assert again.dl_notified is True
        assert again.dead_lettered_at == dead.dead_lettered_at

        assert backend_store.requeue_dead_letter("jobs", item_id=dead.id) == 1
        fresh = backend_store.get_item(dead.id)
        assert fresh.status == QueueItemStatus.NEW
        assert fresh.dead_lettered_at is None and fresh.dl_notified is False

    def test_atomic_auto_requeue_budget_and_expire(self, backend_store: Any) -> None:
        dead = _make_dead_letter(backend_store)
        first = backend_store.auto_requeue_dead_letter(
            dead.id, "jobs", 2, defer_seconds=0
        )
        assert first is not None and first.dl_requeue_count == 1
        assert first.status == QueueItemStatus.NEW
        # Concurrent second caller cannot requeue a non-DeadLetter item.
        assert backend_store.auto_requeue_dead_letter(dead.id, "jobs", 2) is None
        backend_store.set_item_status(
            dead.id, status=QueueItemStatus.FAILED, retry=False
        )
        second = backend_store.auto_requeue_dead_letter(
            dead.id, "jobs", 2, defer_seconds=0
        )
        assert second is not None and second.dl_requeue_count == 2
        backend_store.set_item_status(
            dead.id, status=QueueItemStatus.FAILED, retry=False
        )
        assert backend_store.auto_requeue_dead_letter(dead.id, "jobs", 2) is None

        expired = backend_store.expire_dead_letter(dead.id, "jobs")
        assert expired is not None and expired.status == QueueItemStatus.EXPIRED
        assert backend_store.expire_dead_letter(dead.id, "jobs") is None
        assert backend_store.requeue_dead_letter("jobs", item_id=dead.id) == 0
        assert backend_store.get_next_item("jobs", timeout_seconds=0.0) is None


class TestEngineAcceptance:
    def test_auto_requeue_twice_then_left_dead(self, backend_store: Any) -> None:
        backend_store.set_queue_policy(
            "jobs", {"auto_requeue": 2, "backoff_seconds": 0}
        )
        stream = io.StringIO()
        logger = EventLogger(stream=stream, ndjson=True)
        engine = DeadLetterPolicyEngine(backend_store, event_logger=logger)
        dead = _make_dead_letter(backend_store)

        requeues: list[int] = []
        for expected_count in (1, 2):
            summary = engine.tick_queue("jobs")
            assert summary["requeued"] == 1
            item = backend_store.get_item(dead.id)
            assert item.status == QueueItemStatus.NEW
            assert item.dl_requeue_count == expected_count
            picked = backend_store.get_next_item("jobs", timeout_seconds=0.0)
            assert picked is not None and picked.id == dead.id
            failed = backend_store.set_item_status(
                picked.id, status=QueueItemStatus.FAILED, retry=False
            )
            assert failed.status == QueueItemStatus.DEAD_LETTER
            requeues.append(item.dl_requeue_count)

        summary = engine.tick_queue("jobs")
        assert summary["requeued"] == 0
        left = backend_store.get_item(dead.id)
        assert left.status == QueueItemStatus.DEAD_LETTER
        assert left.dl_requeue_count == 2
        assert requeues == [1, 2]
        events = [json.loads(line)["event"] for line in stream.getvalue().splitlines()]
        assert events.count("dead_letter_auto_requeued") == 2

    def test_backoff_defers_pickup(self, backend_store: Any) -> None:
        engine = DeadLetterPolicyEngine(backend_store)
        backend_store.set_queue_policy(
            "jobs", {"auto_requeue": 1, "backoff_seconds": 300}
        )
        dead = _make_dead_letter(backend_store)
        engine.tick_queue("jobs")
        assert backend_store.get_item(dead.id).defer_until is not None
        assert backend_store.get_next_item("jobs", timeout_seconds=0.0) is None

    def test_ttl_expiry_observable_and_successful_untouched(
        self, backend_store: Any
    ) -> None:
        backend_store.set_queue_policy("jobs", {"ttl_seconds": 60, "auto_requeue": 5})
        stream = io.StringIO()
        engine = DeadLetterPolicyEngine(
            backend_store, event_logger=EventLogger(stream=stream, ndjson=True)
        )
        dead = _make_dead_letter(backend_store)
        ok = backend_store.add_item("jobs", {"diagram_path": "ok.process"})
        ok_done = backend_store.set_item_status(
            ok.id, status=QueueItemStatus.SUCCESSFUL
        )

        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        summary = engine.tick_queue("jobs", now=future)
        assert summary["expired"] == 1 and summary["requeued"] == 0
        expired = backend_store.get_item(dead.id)
        assert expired.status == QueueItemStatus.EXPIRED
        assert "TTL" in (expired.error_message or "")
        assert backend_store.get_queue_stats("jobs")["Expired"] == 1
        assert backend_store.get_item(ok_done.id).status == QueueItemStatus.SUCCESSFUL
        # Repeated ticks never touch terminal items again.
        again = engine.tick_queue("jobs", now=future + timedelta(seconds=600))
        assert again == {"notified": 0, "requeued": 0, "expired": 0}
        assert "dead_letter_expired" in stream.getvalue()

    def test_webhook_once_per_transition_deduped_across_loops_and_processes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "shared.db"
        store_a = SQLiteQueueStore(db_path=db_path)
        store_b = SQLiteQueueStore(db_path=db_path)
        store_a.set_queue_policy(
            "jobs",
            {"notify": True, "webhook_url": "https://hooks.example.test/dead"},
        )
        calls: list[tuple[str, str, dict[str, Any]]] = []
        otel_calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "rpaforge.queues.dead_letter.otel.record_queue_dead_letter",
            lambda q, reason="dead_letter": otel_calls.append((q, reason)),
        )

        def sender(url: str, msg: str, payload: dict[str, Any]) -> None:
            calls.append((url, msg, payload))

        engine_a = DeadLetterPolicyEngine(store_a, webhook_sender=sender)
        engine_b = DeadLetterPolicyEngine(store_b, webhook_sender=sender)

        dead = _make_dead_letter(store_a)
        for _ in range(5):
            engine_a.tick_queue("jobs")
            engine_b.tick_queue("jobs")
        assert len(calls) == 1
        assert calls[0][2]["item_id"] == dead.id
        assert len(otel_calls) == 1

        # Second transition into DeadLetter notifies once more (and only once).
        store_a.requeue_dead_letter("jobs", item_id=dead.id)
        store_a.set_item_status(dead.id, status=QueueItemStatus.FAILED, retry=False)
        engine_a.tick_queue("jobs")
        engine_b.tick_queue("jobs")
        assert len(calls) == 2
        assert len(otel_calls) == 2

    def test_webhook_sender_failure_never_raises_and_hides_url(
        self, backend_store: Any
    ) -> None:
        stream = io.StringIO()
        engine = DeadLetterPolicyEngine(
            backend_store,
            event_logger=EventLogger(stream=stream, ndjson=True),
            webhook_sender=lambda *_a: (_ for _ in ()).throw(RuntimeError("refused")),
        )
        secret_url = "https://user:pass@hooks.example.test/secret-token"
        engine.tick_queue(
            "jobs",
            DeadLetterPolicy(webhook_url=secret_url),
        )
        # Store a dead-letter item first and run again with webhook failing.
        _make_dead_letter(backend_store)
        engine.tick_queue("jobs", DeadLetterPolicy(webhook_url=secret_url))
        out = stream.getvalue()
        assert "Dead-letter webhook delivery failed" in out
        assert secret_url not in out and "secret-token" not in out

    def test_shared_fake_pg_connection_two_store_instances_notify_once(self) -> None:
        shared = _FakeConnection()
        store_a = PostgreSQLQueueStore(shared)
        store_b = PostgreSQLQueueStore(_FakeConnection(shared.db))
        calls: list[Any] = []

        def sender(*args: Any) -> None:
            calls.append(args)

        dead = _make_dead_letter(store_a)
        assert dead.status == QueueItemStatus.DEAD_LETTER
        policy = DeadLetterPolicy(notify=True, webhook_url="https://example.test/h")
        for engine in (
            DeadLetterPolicyEngine(store_a, webhook_sender=sender),
            DeadLetterPolicyEngine(store_b, webhook_sender=sender),
        ):
            engine.tick_queue("jobs", policy)
        assert len(calls) == 1


class TestMigration:
    def test_legacy_sqlite_db_gains_columns_and_expired_status(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "legacy.db"
        conn = sqlite3.connect(db)
        conn.execute(
            """
            CREATE TABLE work_queue_items (
                id TEXT PRIMARY KEY, queue_name TEXT NOT NULL, reference TEXT,
                priority TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL,
                retry_count INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 3,
                lock_expires_at TEXT, defer_until TEXT, error_message TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO work_queue_items VALUES ('legacy-1', 'jobs', NULL, 'Normal', '{}', 'DeadLetter', 3, 3, NULL, NULL, 'err', '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        store = SQLiteQueueStore(db_path=db)
        item = store.get_item("legacy-1")
        assert item.status == QueueItemStatus.DEAD_LETTER
        assert item.dl_requeue_count == 0 and item.dl_notified is False
        assert store.get_queue_stats("jobs")["Expired"] == 0
        engine = DeadLetterPolicyEngine(store)
        engine.tick_queue("jobs", DeadLetterPolicy(ttl_seconds=60))
        assert store.get_item("legacy-1").status == QueueItemStatus.EXPIRED


# ---------------------------------------------------------------------------
# Serve endpoints (app-level + real HTTP routing)
# ---------------------------------------------------------------------------


class TestServeSurface:
    def test_policy_endpoints_and_grants_app_level(self, tmp_path: Path) -> None:
        tokens = tmp_path / "tokens.txt"
        tokens.write_text(
            "admin-tok:alice:admin\nread-tok:bob:read\nscoped-tok:carol:admin:other\n",
            encoding="utf-8",
        )
        store = SQLiteQueueStore(db_path=tmp_path / "s.db")
        app = ServeApp(
            ServeConfig(
                queue_name="jobs", db_path=tmp_path / "s.db", token_file=tokens
            ),
            store=store,
        )
        ah = {"authorization_header": "Bearer admin-tok"}

        status, payload = app.queue_policy_payload(
            "jobs", authorization_header="Bearer read-tok"
        )
        assert status == 200 and payload["configured"] is False
        assert payload["policy"]["auto_requeue"] == 0

        status, payload = app.put_queue_policy(
            "jobs", {"auto_requeue": 2, "notify": True}, **ah
        )
        assert status == 200 and payload["policy"]["auto_requeue"] == 2
        assert payload["configured"] is True

        status, _ = app.put_queue_policy("jobs", {"auto_requeue": -1}, **ah)
        assert status == 400
        status, _ = app.put_queue_policy(
            "jobs", {"auto_requeue": 1}, authorization_header="Bearer read-tok"
        )
        assert status == 403
        status, denied = app.put_queue_policy(
            "jobs", {"auto_requeue": 1}, authorization_header="Bearer scoped-tok"
        )
        assert status == 403 and "other" not in denied.get("queue", "")
        status, _ = app.queue_policy_payload(
            "jobs", authorization_header="Bearer scoped-tok"
        )
        assert status == 403

        _make_dead_letter(store)
        status, detail = app.queue_detail_payload("jobs", **ah)
        assert status == 200
        assert detail["dead_letter"]["count"] == 1
        assert detail["policy_configured"] is True
        assert detail["stats"]["DeadLetter"] == 1

        status, deleted = app.delete_queue_policy("jobs", **ah)
        assert status == 200 and deleted["removed"] is True

    def test_http_routes_round_trip(self, tmp_path: Path) -> None:
        store = SQLiteQueueStore(db_path=tmp_path / "http.db")
        config = ServeConfig(
            queue_name="jobs",
            db_path=tmp_path / "http.db",
            token="secret-tok",
            port=0,
        )
        httpd, _app = build_server(config, store=store)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        port = httpd.server_address[1]

        def call(
            method: str,
            path: str,
            body: dict[str, Any] | None = None,
            auth: bool = True,
        ) -> tuple[int, Any]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Authorization": "Bearer secret-tok"} if auth else {}
            payload = json.dumps(body) if body is not None else None
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        try:
            code, body = call("GET", "/queues/jobs/policy")
            assert code == 200 and body["configured"] is False
            code, body = call(
                "PUT", "/queues/jobs/policy", {"auto_requeue": 2, "ttl_seconds": 120}
            )
            assert code == 200 and body["policy"]["ttl_seconds"] == 120
            code, body = call("GET", "/queues/jobs")
            assert code == 200 and body["dead_letter"]["auto_requeue_limit"] == 2
            code, _ = call("GET", "/queues/jobs/policy", auth=False)
            assert code in (401, 403)
            code, body = call("DELETE", "/queues/jobs/policy")
            assert code == 200 and body["removed"] is True
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_serve_seeds_queue_config_file(self, tmp_path: Path) -> None:
        cfg = tmp_path / "queues.json"
        cfg.write_text(
            json.dumps({"queues": {"jobs": {"auto_requeue": 3}}}), encoding="utf-8"
        )
        store = SQLiteQueueStore(db_path=tmp_path / "seed.db")
        app = ServeApp(
            ServeConfig(queue_name="jobs", queue_config_path=cfg), store=store
        )
        assert store.get_queue_policy("jobs")["auto_requeue"] == 3
        dead = _make_dead_letter(store)
        summary = app.evaluate_dead_letter_policies()
        assert summary["requeued"] == 1
        assert store.get_item(dead.id).dl_requeue_count == 1


# ---------------------------------------------------------------------------
# Daemon loop integration and CLI validation
# ---------------------------------------------------------------------------


class TestDaemonIntegration:
    def test_daemon_auto_requeues_via_queue_config(self, tmp_path: Path) -> None:
        db_path = tmp_path / "daemon.db"
        store = SQLiteQueueStore(db_path=db_path)
        store.add_item("jobs", {"diagram_path": ""}, max_retries=1)
        cfg = tmp_path / "queue-config.json"
        cfg.write_text(
            json.dumps({"jobs": {"auto_requeue": 1, "backoff_seconds": 0}}),
            encoding="utf-8",
        )
        daemon = RunnerDaemon(
            "jobs",
            backend=SQLiteEmbeddedQueue(db_path=db_path),
            poll_interval=0.1,
            adaptive_backoff=False,
            max_tasks=2,
            queue_config_path=cfg,
            logger=EventLogger(stream=io.StringIO(), ndjson=True),
        )
        rc = daemon.run()
        assert rc == 0
        items = store.list_items("jobs", limit=10)
        assert len(items) == 1
        assert items[0].status == QueueItemStatus.DEAD_LETTER
        assert items[0].dl_requeue_count == 1
        assert daemon.processed_count == 2

    def test_cli_queue_config_invalid_returns_config_error(
        self, tmp_path: Path
    ) -> None:
        from rpaforge.runner.cli import main

        bad = tmp_path / "bad.json"
        bad.write_text('{"jobs": {"auto_requeue": -3}}', encoding="utf-8")
        rc = main(
            [
                "daemon",
                "--queue",
                "jobs",
                "--db-path",
                str(tmp_path / "q.db"),
                "--queue-config",
                str(bad),
                "--max-tasks",
                "0",
            ]
        )
        from rpaforge.cli.run import RunExitCode

        assert rc == RunExitCode.CONFIGURATION_ERROR
