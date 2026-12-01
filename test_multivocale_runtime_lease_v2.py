import unittest
from unittest.mock import patch

import multivocale_runtime_v2 as runtime_module
from multivocale_runtime_v2 import PersistentMultivocaleRuntime


class FakeLeaseEvent:
    def __init__(self):
        self.calls = 0
        self.stopped = False

    def wait(self, _timeout):
        self.calls += 1
        if self.stopped:
            return True
        return self.calls > 1

    def set(self):
        self.stopped = True

    def is_set(self):
        return self.stopped


class FakeThread:
    def __init__(self, target, daemon=None, name=None):
        self.target = target
        self.daemon = daemon
        self.name = name
        self.started = False
        self.finished = False

    def start(self):
        self.started = True
        self.target()
        self.finished = True

    def is_alive(self):
        return self.started and not self.finished

    def join(self, timeout=None):
        return None


class FakeStore:
    def __init__(self, events, fail_renew=False, fail_finish=False):
        self.events = events
        self.fail_renew = fail_renew
        self.fail_finish = fail_finish
        self.renew_calls = 0
        self.batch = {
            "batch_id": "batch-1",
            "sender": "393331234567",
            "mode": "manual",
            "status": "processing",
            "lease_token": None,
            "ready_answer": "Risposta sintetica",
            "files": [],
        }

    def claim_processing(self, batch_id, quiet_seconds, lease_seconds):
        self.events.append(("claim", batch_id, lease_seconds))
        self.batch["status"] = "processing"
        self.batch["lease_token"] = "lease-1"
        return self.batch, {"claimed": True, "lease_token": "lease-1"}

    def renew_lease(self, batch_id, lease_token, lease_seconds):
        self.renew_calls += 1
        self.events.append(("renew", self.renew_calls))
        if self.fail_renew:
            raise RuntimeError("simulated lease renewal failure")
        return self.batch, True

    def get_batch(self, batch_id):
        return self.batch

    def mark_delivery_attempt(self, batch_id, lease_token):
        self.events.append(("delivery_attempt",))
        self.batch["delivery_state"] = "sending"
        return self.batch, True

    def mark_delivery_sent(self, batch_id, lease_token, provider_message_id=None):
        self.events.append(("delivery_sent", provider_message_id))
        self.batch["delivery_state"] = "sent"
        return self.batch, True

    def finish_batch(self, batch_id, lease_token, final_status):
        self.events.append(("finish", final_status))
        if self.fail_finish and final_status == "completed":
            raise RuntimeError("simulated completion persistence failure")
        self.batch["status"] = final_status
        if final_status == "delivery_unknown":
            self.batch["delivery_state"] = "outcome_unknown"
        self.batch["lease_token"] = None
        return self.batch

    def mark_failed(self, batch_id, lease_token):
        self.events.append(("mark_failed",))
        self.batch["status"] = "failed"
        self.batch["lease_token"] = None
        return self.batch


class FakeLegacy:
    MULTIVOCALE_LEASE_SECONDS = 3
    MULTI_BUTTONS = []
    MULTI_START_BUTTONS = []

    def __init__(self, events, send_result=True):
        self.events = events
        self.sent = []
        self.logs = []
        self.send_result = send_result

    def safe_send(self, config, sender, text, buttons=None):
        self.events.append(("send", text))
        self.sent.append(text)
        return self.send_result

    def safe_send_outcome(self, config, sender, text, buttons=None):
        self.safe_send(config, sender, text, buttons)
        if self.send_result:
            return {
                "outcome": "accepted",
                "provider_message_id": "wamid.fake-provider-acceptance",
            }
        return {"outcome": "outcome_unknown"}

    def log(self, message):
        self.logs.append(message)


class RuntimeLeaseHeartbeatTests(unittest.TestCase):
    def _runtime(self, fail_renew=False, fail_finish=False, send_result=True):
        events = []
        legacy = FakeLegacy(events, send_result=send_result)
        store = FakeStore(events, fail_renew=fail_renew, fail_finish=fail_finish)
        runtime = PersistentMultivocaleRuntime(legacy)
        runtime._store = lambda config: store
        runtime._unschedule = lambda config, batch_id: events.append(("unschedule", batch_id))
        runtime._clear_last_audio = lambda config, sender: events.append(("clear_last", sender))
        runtime._delete_batch_objects = lambda config, batch, preserve_key=None: events.append(("cleanup",))
        runtime._promote_queued = lambda config, sender: events.append(("promote", sender))
        return runtime, legacy, store, events

    def test_heartbeat_renews_lease_and_pre_send_check_precedes_reply(self):
        runtime, legacy, store, events = self._runtime()

        with patch.object(runtime_module.threading, "Event", FakeLeaseEvent), patch.object(
            runtime_module.threading, "Thread", FakeThread
        ):
            runtime._process_batch({}, "batch-1", quiet_seconds=0)

        self.assertGreaterEqual(store.renew_calls, 2)
        reply_index = events.index(("send", "Risposta sintetica"))
        renew_indexes = [i for i, event in enumerate(events) if event[0] == "renew"]
        self.assertTrue(any(index < reply_index for index in renew_indexes))
        self.assertIn(("finish", "completed"), events)
        self.assertNotIn("Non sono riuscito a elaborare questa raccolta. Premi Riprova per ritentare senza reinviare i vocali.", legacy.sent)

    def test_failed_lease_renewal_blocks_sending_the_prepared_reply(self):
        runtime, legacy, store, events = self._runtime(fail_renew=True)

        with patch.object(runtime_module.threading, "Event", FakeLeaseEvent), patch.object(
            runtime_module.threading, "Thread", FakeThread
        ):
            runtime._process_batch({}, "batch-1", quiet_seconds=0)

        self.assertEqual(store.renew_calls, 2)
        self.assertNotIn("Risposta sintetica", legacy.sent)
        self.assertIn(("mark_failed",), events)
        self.assertTrue(any("lease rinnovo non riuscito" in message for message in legacy.logs))
        self.assertTrue(any(event[0] == "send" and "Premi Riprova" in event[1] for event in events))

    def test_completion_persistence_failure_does_not_offer_blind_retry(self):
        runtime, legacy, store, events = self._runtime(fail_finish=True)

        with patch.object(runtime_module.threading, "Event", FakeLeaseEvent), patch.object(
            runtime_module.threading, "Thread", FakeThread
        ):
            runtime._process_batch({}, "batch-1", quiet_seconds=0)

        reply_index = events.index(("send", "Risposta sintetica"))
        attempt_index = events.index(("delivery_attempt",))
        finish_index = events.index(("finish", "completed"))
        self.assertLess(attempt_index, reply_index)
        self.assertLess(reply_index, finish_index)
        self.assertIn(("finish", "delivery_unknown"), events)
        self.assertNotIn(("mark_failed",), events)
        self.assertEqual(store.batch["ready_answer"], "Risposta sintetica")
        self.assertTrue(any("reinvio automatico bloccato" in message for message in legacy.logs))
        # Unit tests cannot establish whether Meta accepted a real HTTP request;
        # the conservative guard blocks blind retries and requires reconciliation.

    def test_legacy_boolean_true_is_not_provider_acceptance(self):
        runtime, legacy, store, events = self._runtime(send_result=True)
        # Simulate an older integration that exposes only safe_send() -> bool.
        legacy.safe_send_outcome = None

        with patch.object(runtime_module.threading, "Event", FakeLeaseEvent), patch.object(
            runtime_module.threading, "Thread", FakeThread
        ):
            runtime._process_batch({}, "batch-1", quiet_seconds=0)

        self.assertIn(("finish", "delivery_unknown"), events)
        self.assertNotIn(("delivery_sent", None), events)
        self.assertEqual(store.batch["status"], "delivery_unknown")
        self.assertTrue(any("reinvio automatico bloccato" in message for message in legacy.logs))
        self.assertFalse(any("Premi Riprova" in text for text in legacy.sent))

    def test_failed_or_ambiguous_send_is_not_offered_for_blind_retry(self):
        runtime, legacy, store, events = self._runtime(send_result=False)

        with patch.object(runtime_module.threading, "Event", FakeLeaseEvent), patch.object(
            runtime_module.threading, "Thread", FakeThread
        ):
            runtime._process_batch({}, "batch-1", quiet_seconds=0)

        self.assertIn(("finish", "delivery_unknown"), events)
        self.assertNotIn(("mark_failed",), events)
        self.assertEqual(store.batch["status"], "delivery_unknown")
        self.assertTrue(any("reinvio automatico bloccato" in message for message in legacy.logs))
        self.assertFalse(any("Premi Riprova" in text for text in legacy.sent))


class DueQueuePruningTests(unittest.TestCase):
    def _runtime(self, batch):
        events = []
        runtime = PersistentMultivocaleRuntime(FakeLegacy(events))
        runtime._store = lambda _config: type(
            "StoreStub", (), {"get_batch": lambda _self, _batch_id: batch}
        )()
        runtime._is_queued = lambda _config, _batch: False
        runtime.unscheduled = []
        runtime.processed = []
        runtime._unschedule = lambda _config, batch_id: runtime.unscheduled.append(batch_id)
        runtime._process_batch = lambda _config, batch_id, quiet_seconds: runtime.processed.append(
            (batch_id, quiet_seconds)
        )
        return runtime

    def test_missing_batch_is_removed_from_due_queue(self):
        runtime = self._runtime(None)
        self.assertFalse(runtime._process_due_batch({}, "expired-batch", 5))
        self.assertEqual(runtime.unscheduled, ["expired-batch"])
        self.assertEqual(runtime.processed, [])

    def test_terminal_batch_is_removed_without_processing(self):
        runtime = self._runtime({
            "batch_id": "done",
            "mode": "automatic",
            "status": "completed",
        })
        self.assertFalse(runtime._process_due_batch({}, "done", 5))
        self.assertEqual(runtime.unscheduled, ["done"])
        self.assertEqual(runtime.processed, [])

    def test_live_automatic_batch_is_processed(self):
        runtime = self._runtime({
            "batch_id": "active",
            "mode": "automatic",
            "status": "collecting",
        })
        self.assertTrue(runtime._process_due_batch({}, "active", 7))
        self.assertEqual(runtime.unscheduled, [])
        self.assertEqual(runtime.processed, [("active", 7)])

    def test_queued_batch_is_removed_from_active_due_queue(self):
        runtime = self._runtime({
            "batch_id": "queued",
            "mode": "automatic",
            "status": "collecting",
        })
        runtime._is_queued = lambda _config, _batch: True
        self.assertFalse(runtime._process_due_batch({}, "queued", 5))
        self.assertEqual(runtime.unscheduled, ["queued"])
        self.assertEqual(runtime.processed, [])


if __name__ == "__main__":
    unittest.main()
