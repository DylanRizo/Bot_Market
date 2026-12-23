import io
import json
import unittest

import pytest
from datetime import date, timedelta
from unittest.mock import MagicMock, Mock, patch

import marketplace_leads
import marketplace_listings
from sgi_monitor import SYNC_PATH, build_snapshot, send_snapshot, SgiError
import sgi_monitor as monitor


class MonitorTest(unittest.TestCase):
    def test_snapshot_uses_only_commercial_lead_fields(self):
        today = date.today().isoformat()
        store = MagicMock()
        store.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (2,)
        store.worker_state.return_value = {"status": "idle"}
        store.summary.return_value = {"counts": {}}
        store.list_queue.return_value = []
        store.list_alerts.return_value = [
            {"id": "alert", "severity": "warning", "code": "TEST",
             "message": "internal detail", "account": "shop", "created_at": today}
        ]
        report = {
            "accounts": [{"last_14": 2}],
            "awaiting_reply": 2,
            "products": [{"family_key": "demo_item", "clicks": 10, "leads": 2,
                          "rate": 20, "focus": True}],
            "unanswered": [
                {"family_key": "demo_item", "account": "shop", "last_activity": today, "started_on": today,
                 "title": "raw title", "thread": "thread-id", "buyer": "buyer name"},
                {"family_key": "demo_item", "account": "shop",
                 "last_activity": (date.today() - timedelta(days=5)).isoformat(), "started_on": ""},
            ],
        }
        listing = {"key": "shop::123", "account": "shop", "title": "Demo",
                   "family_key": "demo_item", "status": "in_stock", "listed_on": today,
                   "clicks_14d": 10, "recommendation": "keep"}
        with (
            patch.object(marketplace_leads, "report", return_value=report),
            patch.object(marketplace_leads, "listing_leads", return_value=({"shop"}, {})),
            patch.object(marketplace_listings, "list_listings", return_value=[listing]),
            patch.object(marketplace_listings, "pending_actions", return_value=[]),
            patch("sgi_monitor.health_snapshot", return_value={}),
            patch("sgi_monitor.load_safety", return_value={"level": "conservative"}),
        ):
            snapshot = build_snapshot(store, {"accounts": [], "enabled": False, "mode": "supervised"})
        self.assertEqual(snapshot["worker"]["safetyLevel"], "conservative")
        self.assertEqual(snapshot["listings"]["items"][0]["leads14d"], 0)
        self.assertEqual(snapshot["leads"]["products"][0]["activeListings"], 1)
        self.assertEqual(snapshot["leads"]["unanswered"][0]["title"], "demo item")
        self.assertEqual(snapshot["leads"]["awaitingReply"], 2)
        self.assertEqual(snapshot["leads"]["unansweredRecent"], 1)
        self.assertEqual(len(snapshot["leads"]["unanswered"]), 2)
        for value in ("raw title", "thread-id", "buyer name", "internal detail"):
            self.assertNotIn(value, json.dumps(snapshot))

    def test_sends_monitor_only_without_requesting_commands(self):
        key = "x" * 43
        opener = Mock(return_value=io.BytesIO(b'{"data":{"pendingCommands":[]}}'))
        send_snapshot("https://sgi.example.com", key, "demo-bot", "Demo bot", {}, open_request=opener)
        args, kwargs = opener.call_args
        request = args[0]
        self.assertEqual(request.full_url, "https://sgi.example.com" + SYNC_PATH)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + key)
        self.assertNotIn("commandProtocolVersion", json.loads(request.data))
        self.assertEqual(kwargs["timeout"], 5)

    def test_rejects_unexpected_commands(self):
        opener = Mock(return_value=io.BytesIO(b'{"data":{"pendingCommands":[{}]}}'))
        with self.assertRaisesRegex(SgiError, "sin órdenes"):
            send_snapshot("https://sgi.example.com", "x" * 43, "demo-bot", "Demo bot", {}, open_request=opener)


def test_real_store_counts_current_unanswered_and_pending_replies(store):
    marketplace_leads.ensure_schema(store)
    today = date.today().isoformat()
    old = (date.today() - timedelta(days=15)).isoformat()
    with store.connect() as connection:
        for thread, activity, awaiting, never in [
            ("new", today, 1, 1),
            ("answered", today, 0, 0),
            ("ongoing", today, 1, 0),
            ("old", old, 1, 1),
        ]:
            connection.execute(
                """INSERT INTO leads
                   (account, thread, title, family_key, started_on, last_activity,
                    awaiting_reply, never_answered, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("shop", thread, "Private conversation title", "demo_item", activity,
                 activity, awaiting, never, activity, activity),
            )
    snapshot = build_snapshot(store, {"accounts": [], "enabled": False, "mode": "supervised"})
    assert snapshot["leads"]["total14d"] == 3
    assert snapshot["leads"]["awaitingReply"] == 2
    assert snapshot["leads"]["unansweredRecent"] == 1
    assert snapshot["leads"]["unanswered"][0]["startedOn"] == ""
    assert "Private conversation title" not in json.dumps(snapshot)


def test_snapshot_marks_twins_before_truncating_listings(store, monkeypatch):
    def listing(i, title):
        return {
            "key": str(i), "account": "test", "title": title, "family_key": "demo",
            "listed_on": date.today().isoformat(), "status": "in_stock",
            "clicks_14d": 0, "recommendation": "keep",
        }

    rows = [listing(i, f"Producto {i}") for i in range(50)]
    rows.append(listing(50, "Producto 0"))
    monkeypatch.setattr(marketplace_listings, "list_listings", lambda store: rows)
    snapshot = build_snapshot(store, {"accounts": [], "enabled": False, "mode": "supervised"})
    items = snapshot["listings"]["items"]
    assert len(items) == 50
    assert [item["key"] for item in items if item["isExactTwin"]] == ["0"]
    assert items[1]["isExactTwin"] is False


def test_monitor_uses_its_own_secret_name_and_file():
    with patch.object(monitor, "save_secret") as save:
        monitor.save_monitor_key("x" * 43)
    assert save.call_args.args[0] == "sgi_monitor_key"
    assert save.call_args.args[1] == monitor.MONITOR_SECRET_PATH
    assert monitor.MONITOR_SECRET_PATH.name == ".sgi_monitor_key.bin"


def test_disabled_monitor_does_not_read_secret_or_build_snapshot():
    with (
        patch.object(monitor, "load_settings", return_value={"sgi": {}}),
        patch.object(monitor, "load_secret") as secret,
        patch.object(monitor, "build_snapshot") as snapshot,
    ):
        assert monitor.send_configured_snapshot(Mock(), {}) is False
    secret.assert_not_called()
    snapshot.assert_not_called()


def test_enabled_monitor_uses_platform_secret_store_without_catalog_key(monkeypatch):
    monkeypatch.delenv(monitor.MONITOR_KEY_ENV, raising=False)
    settings = {"sgi": {"base_url": "https://sgi.example.com", "monitor": {
        "enabled": True, "instance_key": "demo-bot", "instance_name": "Demo bot",
    }}}
    with (
        patch.object(monitor, "load_settings", return_value=settings),
        patch.object(monitor, "load_secret", return_value="x" * 43) as secret,
        patch.object(monitor, "build_snapshot", return_value={}),
        patch.object(monitor, "send_snapshot") as send,
    ):
        assert monitor.send_configured_snapshot(Mock(), {}) is True
    secret.assert_called_once_with("sgi_monitor_key", monitor.MONITOR_SECRET_PATH)
    assert send.call_args.args[:4] == ("https://sgi.example.com", "x" * 43, "demo-bot", "Demo bot")



def test_snapshot_reports_schedule_running_item_and_queue_detail(store):
    from conftest import enqueue_job

    enqueue_job(store, status="running", name="Calcetas", dedupe_key="a")
    enqueue_job(store, status="planned", approved=False, detail="Volver a publicar", dedupe_key="b",
                fingerprint="huella-2")
    config = {"accounts": [], "enabled": True, "mode": "semiautomatic", "active_days": [1, 3],
              "start_time": "08:00", "end_time": "12:00", "max_per_day": 2, "interval_minutes": 90}
    snapshot = build_snapshot(store, config)
    assert snapshot["worker"]["status"] == "running" and snapshot["worker"]["currentItem"] == "Calcetas"
    assert snapshot["schedule"]["activeDays"] == [1, 3]
    assert (snapshot["schedule"]["startTime"], snapshot["schedule"]["endTime"]) == ("08:00", "12:00")
    assert any(item["detail"] == "Volver a publicar" for item in snapshot["queue"]["upcoming"])


def test_busy_pulse_reports_results_without_asking_for_commands():
    response = Mock(return_value=io.BytesIO(json.dumps({"data": {"pendingCommands": []}}).encode()))
    results = [{"id": "x", "status": "COMPLETED", "detail": "ok"}]
    send_snapshot("https://sgi.example.com", "x" * 43, "demo-bot", "Demo", {}, control_enabled=True,
                  accept_commands=False, command_results=results, open_request=response)
    body = json.loads(response.call_args.args[0].data)
    assert "commandProtocolVersion" not in body and body["commandResults"] == results
    busy_with_orders = Mock(return_value=io.BytesIO(json.dumps({"data": {"pendingCommands": [{}]}}).encode()))
    with pytest.raises(SgiError):
        send_snapshot("https://sgi.example.com", "x" * 43, "demo-bot", "Demo", {}, control_enabled=True,
                      accept_commands=False, open_request=busy_with_orders)


def test_pulse_runs_orders_only_when_the_worker_is_free(store):
    import marketplace_scheduler_worker as worker

    calls = []

    def send(store, config, *, accept_commands, timeout):
        calls.append(accept_commands)
        return True

    pending = Mock(side_effect=[1, 0])
    assert worker.monitor_pulse(store, send, pending) == "orders"
    assert calls == [True, True]  # pulso normal y entrega inmediata del resultado
    calls.clear()
    assert worker.monitor_pulse(store, send, Mock(return_value=0)) == "idle"
    calls.clear()
    with worker.WORK_LOCK:
        assert worker.monitor_pulse(store, send, Mock(return_value=5)) == "busy"
    assert calls == [False]
    assert not worker.WORK_LOCK.locked()


# --- ritmo del pulso: dejar dormir a Render y Neon ---------------------------

def test_el_pulso_deja_dormir_a_neon_y_a_render():
    import marketplace_scheduler_worker as worker

    pacer = worker.PulsePacer()
    in_hours = pacer.next_wait("idle", True, 0)
    off_hours = pacer.next_wait("idle", False, 0)
    assert in_hours > 5 * 60  # Neon se suspende a los 5 minutos
    assert in_hours < 15 * 60  # Render sigue despierto en horario
    assert off_hours > 15 * 60  # de noche duermen los dos


def test_tras_una_orden_atiende_rapido_y_luego_vuelve_al_ritmo_normal():
    import marketplace_scheduler_worker as worker

    pacer = worker.PulsePacer()
    assert pacer.next_wait("orders", False, 1000) == worker.MONITOR_ACTIVE_SECONDS
    assert pacer.next_wait("idle", False, 1060) == worker.MONITOR_ACTIVE_SECONDS
    later = 1000 + worker.MONITOR_ACTIVE_WINDOW_SECONDS
    assert pacer.next_wait("idle", False, later) == worker.MONITOR_OFF_HOURS_SECONDS


@pytest.mark.parametrize("result", ["error", "busy"])
def test_insiste_con_tope_si_el_sgi_despierta_o_el_bot_esta_ocupado(result):
    import marketplace_scheduler_worker as worker

    pacer = worker.PulsePacer()
    waits = [pacer.next_wait(result, False, 0) for _ in range(worker.MONITOR_MAX_RETRIES + 1)]
    assert waits == [worker.MONITOR_RETRY_SECONDS] * worker.MONITOR_MAX_RETRIES + [worker.MONITOR_OFF_HOURS_SECONDS]
    pacer.next_wait(result, True, 0)
    assert pacer.next_wait("idle", True, 0) == worker.MONITOR_IN_HOURS_SECONDS
    assert pacer.next_wait(result, True, 0) == worker.MONITOR_RETRY_SECONDS  # un exito renueva los intentos


def test_el_hilo_espera_lo_que_marca_el_horario(store, monkeypatch):
    import threading
    from types import SimpleNamespace

    import marketplace_scheduler_worker as worker

    waits, done = [], threading.Event()

    class Stop:
        def wait(self, seconds):
            waits.append(seconds)
            done.set()
            return True

    monkeypatch.setattr(worker, "monitor_pulse", lambda current: "idle")
    monkeypatch.setattr(worker, "schedule_window", lambda config: (False, None))
    monkeypatch.setattr(worker, "threading", SimpleNamespace(Event=Stop, Thread=threading.Thread))
    worker.start_monitor_thread(store)
    assert done.wait(5)
    assert waits == [worker.MONITOR_OFF_HOURS_SECONDS]
