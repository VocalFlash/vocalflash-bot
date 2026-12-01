import os
import threading
import unittest
from unittest.mock import patch

from multivocale_runtime_v2 import (
    CLEANUP_KEY,
    DUE_KEY,
    PersistentMultivocaleRuntime,
)
from multivocale_state_v2 import MultivocaleStateStore


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.in_multi = False
        self.ops = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def watch(self, *keys):
        return None

    def unwatch(self):
        return None

    def multi(self):
        self.in_multi = True

    def get(self, key):
        if self.in_multi:
            self.ops.append(("get", key, None, None))
            return self
        return self.redis.get(key)

    def set(self, key, value, ex=None):
        if self.in_multi:
            self.ops.append(("set", key, value, ex))
            return self
        return self.redis.set(key, value, ex=ex)

    def delete(self, key):
        if self.in_multi:
            self.ops.append(("delete", key, None, None))
            return self
        return self.redis.delete(key)

    def execute(self):
        results = []
        for op, key, value, ex in self.ops:
            if op == "set":
                results.append(self.redis.set(key, value, ex=ex))
            elif op == "delete":
                results.append(self.redis.delete(key))
            elif op == "get":
                results.append(self.redis.get(key))
        self.ops = []
        self.in_multi = False
        return results


class FakeLock:
    def acquire(self, blocking=False):
        return True

    def release(self):
        return True


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.zsets = {}

    def pipeline(self):
        return FakePipeline(self)

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def delete(self, key):
        return 1 if self.data.pop(key, None) is not None else 0

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zrem(self, key, member):
        return 1 if self.zsets.setdefault(key, {}).pop(member, None) is not None else 0

    def zrangebyscore(self, key, minimum, maximum, start=0, num=None):
        items = [
            member
            for member, score in sorted(
                self.zsets.get(key, {}).items(),
                key=lambda item: item[1],
            )
            if float(minimum) <= score <= float(maximum)
        ]
        if num is None:
            return items[start:]
        return items[start:start + num]

    def lock(self, *args, **kwargs):
        return FakeLock()


class FakeStorage:
    def __init__(self):
        self.deleted = []
        self.downloads = {}
        self.uploaded = []

    def prepare_upload(self, batch_id, message_id, mime_type):
        key = f"tmp/{batch_id}/{message_id}.ogg"
        return key, "signed-upload:" + key

    def upload_bytes(self, signed_url, audio_bytes, mime_type):
        self.uploaded.append((signed_url, audio_bytes, mime_type))
        return True

    def prepare_download(self, object_key):
        return "signed:" + object_key

    def download_bytes(self, signed_url):
        key = signed_url.split("signed:", 1)[1]
        return self.downloads.get(key, b"audio")

    def delete_object(self, object_key):
        self.deleted.append(object_key)
        return True


class FakeLegacy:
    SESSION_TTL = 1200
    MAX_FILES = 5
    MAX_TOTAL_BYTES = 25 * 1024 * 1024
    AUTO_BATCH_SECONDS = 5.0
    MULTI_BUTTONS = [("vf_finish", "Riepiloga ora")]
    MULTI_START_BUTTONS = [("vf_multi", "Riepiloga più vocali")]

    def __init__(self, redis):
        self.redis = redis
        self.sent = []
        self.logs = []
        self.processed = []

    def get_redis_client(self, _):
        return self.redis

    def collection_message(self, count):
        return f"count={count}"

    def safe_send(self, config, sender, text, buttons=None):
        self.sent.append((sender, text, buttons))
        return True

    def safe_send_outcome(self, config, sender, text, buttons=None):
        self.safe_send(config, sender, text, buttons)
        return {
            "outcome": "accepted",
            "provider_message_id": "wamid.fake-provider-acceptance",
        }

    def log(self, text):
        self.logs.append(text)

    def download_whatsapp_audio(self, audio_id, wa_token, on_size_change=None):
        if on_size_change is not None:
            on_size_change(3)
        return "audio.ogg", b"abc", "audio/ogg"

    def process_audio_with_vocalflash(self, audio_files, api_key):
        self.processed.append((audio_files, api_key))
        return "risposta"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.legacy = FakeLegacy(self.redis)
        self.runtime = PersistentMultivocaleRuntime(self.legacy)
        self.runtime.ensure_coordinator = lambda config: None
        self.storage = FakeStorage()
        self.runtime._storage = lambda: self.storage
        self.config = {
            "redis_url": "redis://test",
            "api_key": "transcribe-key",
            "wa_token": "wa",
        }
        self.sender = "393331234567"

    def test_batch_capacity_is_rejected_before_upload_and_released(self):
        self.legacy.MAX_TOTAL_BYTES = 2

        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-too-large-for-batch",
                "audio": {"id": "media-too-large-for-batch"},
            },
            self.config,
        )

        batch = self.runtime._store(self.config).get_active_batch(self.sender)
        self.assertEqual(batch["files"][0]["status"], "failed")
        self.assertEqual(batch["files"][0]["size_reserved_bytes"], 0)
        self.assertEqual(self.storage.uploaded, [])
        self.assertTrue(
            any("limite di dimensione" in text for _, text, _ in self.legacy.sent)
        )

    def test_shorter_reservation_does_not_shorten_longer_processing_ttl(self):
        store = self.runtime._store(self.config)
        recorded_ttls = []
        original_set = self.redis.set

        def recording_set(key, value, ex=None, nx=False):
            if key.endswith(":global-audio-memory"):
                recorded_ttls.append(ex)
            return original_set(key, value, ex=ex, nx=nx)

        self.redis.set = recording_set
        store.reserve_global_audio_memory(
            "processing-long", 200, 1000, ttl_seconds=900
        )
        store.reserve_global_audio_memory(
            "upload-short", 50, 1000, ttl_seconds=300
        )
        self.assertGreaterEqual(recorded_ttls[-1], 899)

        store.release_global_audio_memory("upload-short")
        self.assertGreaterEqual(recorded_ttls[-1], 899)

    def test_processing_reservation_renewal_extends_expiry(self):
        store = self.runtime._store(self.config)
        now_ms = 1_000_000
        store.reserve_global_audio_memory(
            "processing-renew", 200, 1000, now_ms=now_ms, ttl_seconds=900
        )
        self.assertTrue(
            store.renew_global_audio_memory_reservation(
                "processing-renew", ttl_seconds=900, now_ms=now_ms + 600_000
            )
        )
        raw = self.redis.get(f"{store.prefix}:global-audio-memory")
        reservations = store._decode(raw)
        self.assertEqual(
            reservations["processing-renew"]["expires_at_ms"],
            now_ms + 1_500_000,
        )

    def test_expired_processing_reservation_cannot_be_renewed(self):
        store = self.runtime._store(self.config)
        now_ms = 1_000_000
        store.reserve_global_audio_memory(
            "processing-expired", 200, 1000, now_ms=now_ms, ttl_seconds=10
        )
        self.assertFalse(
            store.renew_global_audio_memory_reservation(
                "processing-expired", ttl_seconds=900, now_ms=now_ms + 10_001
            )
        )

    def test_global_reservation_released_when_download_fails_after_preflight(self):
        def fail_after_reserving(audio_id, wa_token, on_size_change=None):
            on_size_change(3)
            raise TimeoutError("simulated Meta download failure")

        self.legacy.download_whatsapp_audio = fail_after_reserving
        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-download-failure",
                "audio": {"id": "media-download-failure"},
            },
            self.config,
        )

        store = self.runtime._store(self.config)
        raw = self.redis.get(f"{store.prefix}:global-audio-memory")
        self.assertIn(raw, (None, "{}"))
        self.assertEqual(self.storage.uploaded, [])

    def test_global_reservation_released_when_storage_upload_fails(self):
        class FailingStorage(FakeStorage):
            def upload_bytes(inner_self, signed_url, audio_bytes, mime_type):
                store = self.runtime._store(self.config)
                raw = self.redis.get(f"{store.prefix}:global-audio-memory")
                self.assertIsNotNone(raw)
                reservations = store._decode(raw)
                self.assertEqual(sum(item["bytes"] for item in reservations.values()), 6)
                raise TimeoutError("simulated storage upload failure")

        self.runtime._storage = lambda: FailingStorage()
        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-upload-failure",
                "audio": {"id": "media-upload-failure"},
            },
            self.config,
        )

        store = self.runtime._store(self.config)
        raw = self.redis.get(f"{store.prefix}:global-audio-memory")
        self.assertIn(raw, (None, "{}"))

    def test_global_capacity_rejection_does_not_upload_or_leak_reservation(self):
        self.legacy.MAX_GLOBAL_AUDIO_MEMORY_BYTES = 4
        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-global-capacity",
                "audio": {"id": "media-global-capacity"},
            },
            self.config,
        )

        store = self.runtime._store(self.config)
        raw = self.redis.get(f"{store.prefix}:global-audio-memory")
        self.assertIn(raw, (None, "{}"))
        self.assertEqual(self.storage.uploaded, [])
        self.assertTrue(
            any("memoria temporanea" in text for _, text, _ in self.legacy.sent)
        )

    def test_global_reservation_lock_contention_fails_closed_before_upload(self):
        class ContendedLock:
            def acquire(inner_self, blocking=False, blocking_timeout=None):
                return False

            def release(inner_self):
                return True

        self.redis.lock = lambda *args, **kwargs: ContendedLock()
        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-global-lock-contention",
                "audio": {"id": "media-global-lock-contention"},
            },
            self.config,
        )

        self.assertEqual(self.storage.uploaded, [])
        self.assertTrue(
            any("Non sono riuscito a ricevere" in text for _, text, _ in self.legacy.sent)
        )

    def test_global_reservation_release_failure_is_logged_for_ttl_recovery(self):
        store = self.runtime._store(self.config)
        original_release = store.release_global_audio_memory
        self.runtime._store = lambda config: store

        def fail_release(reservation_id):
            raise RuntimeError("simulated Redis lock contention during release")

        store.release_global_audio_memory = fail_release
        self.runtime.handle_audio(
            {
                "from": self.sender,
                "id": "message-global-release-failure",
                "audio": {"id": "media-global-release-failure"},
            },
            self.config,
        )

        self.assertEqual(len(self.storage.uploaded), 1)
        self.assertTrue(
            any("rilascio budget RAM non riuscito" in log for log in self.legacy.logs)
        )
        self.assertIsNotNone(
            self.redis.get(f"{store.prefix}:global-audio-memory"),
            "Failed release must remain bounded by the reservation TTL rather than being silently forgotten.",
        )
        store.release_global_audio_memory = original_release

    def test_missing_namespace_helper_fails_closed_on_render(self):
        with patch.dict(os.environ, {"RENDER_SERVICE_ID": "srv-production"}):
            with self.assertRaisesRegex(RuntimeError, "REDIS_NAMESPACE_HELPER_MISSING"):
                self.runtime._runtime_prefix(self.config)

    def test_same_sender_is_isolated_by_service_and_account_namespace(self):
        self.legacy.redis_namespace = lambda config: config["namespace"]
        config_a = dict(self.config, phone_id="same-phone", namespace="staging-account-a")
        config_b = dict(self.config, phone_id="same-phone", namespace="production-account-a")
        config_c = dict(self.config, phone_id="other-phone", namespace="staging-account-b")

        configs = [config_a, config_b, config_c]
        stores = [self.runtime._store(config) for config in configs]
        ids = ["batch-a", "batch-b", "batch-c"]
        batches = []
        for store, batch_id in zip(stores, ids):
            batch, _ = store.create_or_get_active_batch(
                self.sender, "automatic", batch_id=batch_id, now_ms=1000
            )
            batches.append(batch)

        self.assertEqual(
            [store.get_active_batch(self.sender)["batch_id"] for store in stores],
            ids,
        )
        self.assertEqual(len({store.active_key(self.sender) for store in stores}), 3)

        for index, config in enumerate(configs):
            self.runtime._remember_last_audio(
                config,
                self.sender,
                {"message_id": f"m{index}", "object_key": f"tmp/{index}.ogg"},
            )
            self.runtime._schedule(config, batches[index])
            self.assertIn(ids[index], self.redis.zsets[self.runtime._due_key(config)])

        self.assertEqual(
            [self.runtime._get_last_audio(c, self.sender)["object_key"] for c in configs],
            ["tmp/0.ogg", "tmp/1.ogg", "tmp/2.ogg"],
        )
        self.assertEqual(len({self.runtime._due_key(c) for c in configs}), 3)
        self.assertEqual(len({self.runtime._cleanup_key(c) for c in configs}), 3)
        self.assertEqual(
            [len(self.redis.zsets[self.runtime._cleanup_key(c)]) for c in configs],
            [1, 1, 1],
        )

        # Cleaning one environment must only consume its own cleanup queue.
        self.runtime._clear_last_audio(config_a, self.sender)
        self.runtime._cleanup_due_objects(config_a, now_ms=10**15)
        self.assertIn("tmp/0.ogg", self.storage.deleted)
        self.assertNotIn("tmp/1.ogg", self.storage.deleted)
        self.assertNotIn("tmp/2.ogg", self.storage.deleted)
        self.assertEqual(len(self.redis.zsets[self.runtime._cleanup_key(config_b)]), 1)
        self.assertEqual(len(self.redis.zsets[self.runtime._cleanup_key(config_c)]), 1)

        queued = [
            self.runtime._create_queued_batch(config, self.sender)
            for config in configs
        ]
        self.assertEqual(len({item["batch_id"] for item in queued}), 3)
        self.assertEqual(len({self.runtime._queued_key(c, self.sender) for c in configs}), 3)
        self.assertEqual(
            [self.runtime._decode_text(self.redis.get(self.runtime._queued_key(c, self.sender)))
             for c in configs],
            [item["batch_id"] for item in queued],
        )

    def test_due_time_is_persisted_in_redis(self):
        batch = {
            "batch_id": "b1",
            "sender": self.sender,
            "mode": "automatic",
            "last_arrival_at_ms": 10000,
        }
        self.runtime._schedule(self.config, batch)
        self.assertEqual(self.redis.zsets[DUE_KEY]["b1"], 15000)

    def test_audio_upload_registers_persistent_cleanup(self):
        self.runtime.handle_audio(
            {
                "type": "audio",
                "from": self.sender,
                "id": "m-upload",
                "audio": {"id": "media-1"},
            },
            self.config,
        )
        self.assertEqual(len(self.storage.uploaded), 1)
        self.assertEqual(len(self.redis.zsets[CLEANUP_KEY]), 1)

    def test_last_audio_round_trip_is_persistent(self):
        item = {
            "message_id": "m1",
            "object_key": "tmp/b1/a.ogg",
            "filename": "audio.ogg",
            "mime_type": "audio/ogg",
            "size_bytes": 123,
        }
        self.runtime._remember_last_audio(self.config, self.sender, item)
        self.assertEqual(self.runtime._get_last_audio(self.config, self.sender), item)
        self.assertEqual(len(self.redis.zsets[CLEANUP_KEY]), 1)
        self.runtime._clear_last_audio(self.config, self.sender)
        self.assertIsNone(self.runtime._get_last_audio(self.config, self.sender))

    def test_manual_activation_reuses_previous_single_audio(self):
        item = {
            "message_id": "m1",
            "object_key": "tmp/old/a.ogg",
            "filename": "audio.ogg",
            "mime_type": "audio/ogg",
            "size_bytes": 123,
        }
        self.runtime._remember_last_audio(self.config, self.sender, item)
        self.runtime.activate_manual(self.sender, self.config)
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        batch = store.get_active_batch(self.sender)
        self.assertEqual(batch["mode"], "manual")
        ready = [x for x in batch["files"] if x["status"] == "ready"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["object_key"], item["object_key"])
        self.assertIn("Ho conservato anche il primo vocale", self.legacy.sent[-1][1])

    def test_processing_reserves_global_memory_before_download_and_releases_after(self):
        store = self.runtime._store(self.config)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-processing-budget", now_ms=1000
        )
        store.reserve_audio("b-processing-budget", "m-processing-budget", now_ms=1000)
        store.reserve_audio_bytes(
            "b-processing-budget", "m-processing-budget", 100, 1000
        )
        object_key = "tmp/b-processing-budget/a.ogg"
        store.complete_audio(
            "b-processing-budget",
            "m-processing-budget",
            object_key,
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads[object_key] = b"abc"
        reservation_key = f"{store.prefix}:global-audio-memory"
        observed = []

        original_download = self.storage.download_bytes

        def inspect_download(signed_url):
            raw = self.redis.get(reservation_key)
            reservations = store._decode(raw)
            observed.append(sum(item["bytes"] for item in reservations.values()))
            return original_download(signed_url)

        self.storage.download_bytes = inspect_download
        original_process = self.legacy.process_audio_with_vocalflash

        def inspect_processing(audio_files, api_key):
            reservations = store._decode(self.redis.get(reservation_key))
            self.assertEqual(
                sum(item["bytes"] for item in reservations.values()),
                200,
            )
            return original_process(audio_files, api_key)

        self.legacy.process_audio_with_vocalflash = inspect_processing
        self.runtime._process_batch(
            self.config, "b-processing-budget", quiet_seconds=0
        )

        self.assertEqual(observed, [200])
        self.assertIsNone(self.redis.get(reservation_key))

    def test_processing_capacity_rejection_happens_before_object_download(self):
        self.legacy.MAX_GLOBAL_AUDIO_MEMORY_BYTES = 199
        store = self.runtime._store(self.config)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-processing-capacity", now_ms=1000
        )
        store.reserve_audio("b-processing-capacity", "m-processing-capacity", now_ms=1000)
        store.reserve_audio_bytes(
            "b-processing-capacity", "m-processing-capacity", 100, 1000
        )
        store.complete_audio(
            "b-processing-capacity",
            "m-processing-capacity",
            "tmp/b-processing-capacity/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        downloads = []
        self.storage.download_bytes = lambda signed_url: downloads.append(signed_url) or b"abc"

        self.runtime._process_batch(
            self.config, "b-processing-capacity", quiet_seconds=0
        )

        self.assertEqual(downloads, [])
        self.assertIsNone(
            self.redis.get(f"{store.prefix}:global-audio-memory")
        )
        self.assertEqual(
            store.get_batch("b-processing-capacity")["status"],
            "failed",
        )

    def test_processing_reservation_is_released_when_transcription_fails(self):
        store = self.runtime._store(self.config)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-processing-failure", now_ms=1000
        )
        store.reserve_audio("b-processing-failure", "m-processing-failure", now_ms=1000)
        store.reserve_audio_bytes(
            "b-processing-failure", "m-processing-failure", 100, 1000
        )
        store.complete_audio(
            "b-processing-failure",
            "m-processing-failure",
            "tmp/b-processing-failure/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-processing-failure/a.ogg"] = b"abc"

        def fail_transcription(audio_files, api_key):
            raise TimeoutError("simulated transcription timeout")

        self.legacy.process_audio_with_vocalflash = fail_transcription
        self.runtime._process_batch(
            self.config, "b-processing-failure", quiet_seconds=0
        )

        self.assertIsNone(
            self.redis.get(f"{store.prefix}:global-audio-memory")
        )
        self.assertEqual(
            store.get_batch("b-processing-failure")["status"],
            "failed",
        )

    def test_successful_single_auto_batch_preserves_object_for_multi(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b1", now_ms=1000
        )
        store.reserve_audio("b1", "m1", now_ms=1000)
        store.reserve_audio_bytes("b1", "m1", 100, 1000)
        store.complete_audio(
            "b1", "m1", "tmp/b1/a.ogg", "audio.ogg", "audio/ogg", 100
        )
        self.storage.downloads["tmp/b1/a.ogg"] = b"abc"
        self.runtime._process_batch(self.config, "b1", quiet_seconds=0)
        self.assertEqual(self.legacy.processed[0][0][0][1], b"abc")
        self.assertNotIn("tmp/b1/a.ogg", self.storage.deleted)
        remembered = self.runtime._get_last_audio(self.config, self.sender)
        self.assertEqual(remembered["object_key"], "tmp/b1/a.ogg")
        self.assertIsNone(store.get_active_batch(self.sender))

    def test_successful_multi_batch_deletes_all_objects(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b2", now_ms=1000
        )
        for index in range(2):
            mid = f"m{index}"
            key = f"tmp/b2/{index}.ogg"
            store.reserve_audio("b2", mid, now_ms=1000 + index)
            store.reserve_audio_bytes("b2", mid, 100, 1000)
            store.complete_audio(
                "b2", mid, key, "audio.ogg", "audio/ogg", 100
            )
        self.runtime._process_batch(self.config, "b2", quiet_seconds=0)
        self.assertEqual(
            sorted(self.storage.deleted),
            ["tmp/b2/0.ogg", "tmp/b2/1.ogg"],
        )
        self.assertIsNone(self.runtime._get_last_audio(self.config, self.sender))

    def test_queued_batch_waits_for_promotion(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="active", now_ms=1000
        )
        store.reserve_audio("active", "m0", now_ms=1000)
        store.reserve_audio_bytes("active", "m0", 100, 1000)
        store.complete_audio(
            "active", "m0", "tmp/active/a.ogg", "audio.ogg", "audio/ogg", 100
        )
        store.claim_processing(
            "active", quiet_seconds=0, lease_token="lease", now_ms=2000
        )

        queued = self.runtime._create_queued_batch(self.config, self.sender)
        store.reserve_audio(queued["batch_id"], "m1", now_ms=3000)
        store.reserve_audio_bytes(queued["batch_id"], "m1", 100, 1000)
        queued, _ = store.complete_audio(
            queued["batch_id"],
            "m1",
            "tmp/queued/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.runtime._schedule(self.config, queued)
        self.assertNotIn(queued["batch_id"], self.redis.zsets.get(DUE_KEY, {}))

        store.finish_batch("active", "lease", final_status="completed")
        promoted = self.runtime._promote_queued(self.config, self.sender)
        self.assertEqual(promoted["batch_id"], queued["batch_id"])
        self.assertIn(queued["batch_id"], self.redis.zsets[DUE_KEY])

    def test_expired_unreferenced_last_audio_is_deleted(self):
        item = {
            "message_id": "m1",
            "object_key": "tmp/old/orphan.ogg",
            "filename": "audio.ogg",
            "mime_type": "audio/ogg",
            "size_bytes": 123,
        }
        self.runtime._remember_last_audio(self.config, self.sender, item)
        self.runtime._clear_last_audio(self.config, self.sender)
        self.runtime._cleanup_due_objects(self.config, now_ms=10**15)
        self.assertIn(item["object_key"], self.storage.deleted)
        self.assertEqual(self.redis.zsets[CLEANUP_KEY], {})

    def test_cleanup_waits_while_batch_references_object_then_deletes_orphan(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="failed-batch", now_ms=1000
        )
        store.reserve_audio("failed-batch", "m1", now_ms=1000)
        store.reserve_audio_bytes("failed-batch", "m1", 100, 1000)
        store.complete_audio(
            "failed-batch",
            "m1",
            "tmp/failed/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.runtime._schedule_cleanup(
            self.config, self.sender, "tmp/failed/a.ogg"
        )

        first_due = 10**15
        self.runtime._cleanup_due_objects(self.config, now_ms=first_due)
        self.assertNotIn("tmp/failed/a.ogg", self.storage.deleted)
        self.assertEqual(len(self.redis.zsets[CLEANUP_KEY]), 1)

        self.redis.delete(store.active_key(self.sender))
        self.redis.delete(store.batch_key("failed-batch"))
        self.runtime._cleanup_due_objects(
            self.config, now_ms=first_due + 120000
        )
        self.assertIn("tmp/failed/a.ogg", self.storage.deleted)
        self.assertEqual(self.redis.zsets[CLEANUP_KEY], {})


    def test_ambiguous_send_does_not_offer_blind_retry(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-delivery-ambiguous", now_ms=1000
        )
        store.reserve_audio("b-delivery-ambiguous", "m-ambiguous", now_ms=1000)
        store.reserve_audio_bytes("b-delivery-ambiguous", "m-ambiguous", 100, 1000)
        store.complete_audio(
            "b-delivery-ambiguous",
            "m-ambiguous",
            "tmp/b-delivery-ambiguous/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-delivery-ambiguous/a.ogg"] = b"abc"

        original_safe_send = self.legacy.safe_send

        def accept_then_lose_response(config, sender, text, buttons=None):
            original_safe_send(config, sender, text, buttons)
            if text == "risposta":
                raise TimeoutError("simulated ambiguous provider outcome")
            return True

        self.legacy.safe_send = accept_then_lose_response
        self.runtime._process_batch(
            self.config, "b-delivery-ambiguous", quiet_seconds=0
        )

        final_batch = store.get_batch("b-delivery-ambiguous")
        self.assertEqual(final_batch["status"], "delivery_unknown")
        self.assertEqual(final_batch["delivery_state"], "outcome_unknown")
        self.assertFalse(
            any("Premi Riprova" in sent_text for _, sent_text, _ in self.legacy.sent)
        )
        self.assertIsNone(store.get_active_batch(self.sender))


    def test_lost_lease_before_delivery_does_not_send_summary(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-lost-lease", now_ms=1000
        )
        store.reserve_audio("b-lost-lease", "m-lost-lease", now_ms=1000)
        store.reserve_audio_bytes("b-lost-lease", "m-lost-lease", 100, 1000)
        store.complete_audio(
            "b-lost-lease",
            "m-lost-lease",
            "tmp/b-lost-lease/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-lost-lease/a.ogg"] = b"abc"
        self.runtime._store = lambda config: store

        def reject_lost_lease(batch_id, lease_token, lease_seconds=120):
            raise RuntimeError("simulated lost lease / Redis fencing failure")

        store.renew_lease = reject_lost_lease
        self.runtime._process_batch(
            self.config, "b-lost-lease", quiet_seconds=0
        )

        self.assertFalse(
            any(text == "risposta" for _, text, _ in self.legacy.sent),
            "A summary must not be sent when the pre-delivery lease check fails.",
        )
        self.assertFalse(
            any("Vuoi creare un riepilogo unico" in text for _, text, _ in self.legacy.sent),
            "The follow-up MultiVocale prompt must not be sent without a delivered summary.",
        )


    def test_lost_lease_during_long_processing_second_worker_recovers_stale_worker_cannot_send_or_finalize(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-long-lease", now_ms=1000
        )
        store.reserve_audio("b-long-lease", "m-long-lease", now_ms=1000)
        store.reserve_audio_bytes("b-long-lease", "m-long-lease", 100, 1000)
        store.complete_audio(
            "b-long-lease",
            "m-long-lease",
            "tmp/b-long-lease/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-long-lease/a.ogg"] = b"abc"
        self.runtime._store = lambda config: store
        self.legacy.MULTIVOCALE_LEASE_SECONDS = 3

        processing_started = threading.Event()
        allow_stale_processing_to_finish = threading.Event()
        renewal_failed = threading.Event()
        original_renew = store.renew_lease
        first_token = {"value": None}
        process_calls = {"count": 0}
        process_lock = threading.Lock()

        def controlled_processor(audio_files, api_key):
            with process_lock:
                process_calls["count"] += 1
                call_number = process_calls["count"]
            if call_number == 1:
                first_token["value"] = store.get_batch("b-long-lease")["lease_token"]
                processing_started.set()
                if not allow_stale_processing_to_finish.wait(timeout=5):
                    raise TimeoutError("test timed out waiting to release stale worker")
                return "risposta obsoleta"
            return "risposta"

        def fail_old_lease_renewal(batch_id, lease_token, lease_seconds=120, now_ms=None):
            if lease_token == first_token["value"]:
                renewal_failed.set()
                raise RuntimeError("simulated renewal-thread lease loss")
            return original_renew(
                batch_id, lease_token, lease_seconds=lease_seconds, now_ms=now_ms
            )

        self.legacy.process_audio_with_vocalflash = controlled_processor
        store.renew_lease = fail_old_lease_renewal
        stale_errors = []

        def run_stale_worker():
            try:
                self.runtime._process_batch(
                    self.config, "b-long-lease", quiet_seconds=0
                )
            except Exception as exc:
                stale_errors.append(exc)

        stale_thread = threading.Thread(target=run_stale_worker, daemon=True)
        stale_thread.start()
        self.assertTrue(processing_started.wait(timeout=2), "first worker did not start processing")
        self.assertTrue(renewal_failed.wait(timeout=3), "lease renewal thread did not fail")

        # Simulate lease expiry and recovery by a distinct worker while the
        # first worker is still blocked inside the long-running transcription.
        current = store.get_batch("b-long-lease")
        current["lease_expires_at_ms"] = 0
        self.redis.set(store.batch_key("b-long-lease"), store._encode(current))
        self.runtime._process_batch(self.config, "b-long-lease", quiet_seconds=0)

        recovered = store.get_batch("b-long-lease")
        self.assertEqual(recovered["status"], "completed")
        self.assertNotEqual(recovered["lease_token"], first_token["value"])
        self.assertEqual(
            sum(text == "risposta" for _, text, _ in self.legacy.sent),
            1,
            "Only the recovered worker may send the customer summary.",
        )

        allow_stale_processing_to_finish.set()
        stale_thread.join(timeout=3)
        self.assertFalse(stale_thread.is_alive(), "stale worker did not exit")
        self.assertEqual(stale_errors, [])
        self.assertEqual(
            sum(text == "risposta" for _, text, _ in self.legacy.sent),
            1,
            "Stale worker must not send its summary.",
        )
        self.assertFalse(
            any("Premi Riprova" in text for _, text, _ in self.legacy.sent),
            "Stale worker must not send a misleading retry message.",
        )
        self.assertEqual(
            sum("Vuoi creare un riepilogo unico" in text for _, text, _ in self.legacy.sent),
            1,
            "Only the successful worker may send the MultiVocale follow-up.",
        )
        self.assertEqual(store.get_batch("b-long-lease")["status"], "completed")
        self.assertTrue(
            any("worker obsoleto" in log for log in self.legacy.logs),
            "Stale-worker suppression should be observable in logs.",
        )



    def test_processing_reservation_loss_fails_closed_before_meta_send(self):
        self._assert_processing_reservation_renewal_failure_blocks_delivery(
            failure_mode="missing"
        )

    def test_processing_reservation_redis_failure_fails_closed_before_meta_send(self):
        self._assert_processing_reservation_renewal_failure_blocks_delivery(
            failure_mode="redis"
        )

    def _assert_processing_reservation_renewal_failure_blocks_delivery(self, failure_mode):
        store = self.runtime._store(self.config)
        # _process_batch creates its own store instance. Pin it to this store so
        # the injected Redis renewal fault is applied to the worker's real path.
        self.runtime._store = lambda config: store
        batch_id = "b-processing-reservation-" + failure_mode
        message_id = "m-processing-reservation-" + failure_mode
        object_key = "tmp/" + batch_id + "/a.ogg"
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id=batch_id, now_ms=1000
        )
        store.reserve_audio(batch_id, message_id, now_ms=1000)
        store.reserve_audio_bytes(batch_id, message_id, 100, 1000)
        store.complete_audio(
            batch_id, message_id, object_key, "audio.ogg", "audio/ogg", 100
        )
        self.storage.downloads[object_key] = b"abc"
        self.legacy.MULTIVOCALE_LEASE_SECONDS = 3

        renewal_attempted = threading.Event()
        allow_transcription_to_finish = threading.Event()
        original_renew = store.renew_global_audio_memory_reservation

        def fail_renewal(reservation_id, ttl_seconds=900, now_ms=None):
            renewal_attempted.set()
            if failure_mode == "missing":
                store.release_global_audio_memory(reservation_id)
                return original_renew(
                    reservation_id, ttl_seconds=ttl_seconds, now_ms=now_ms
                )
            raise ConnectionError("simulated temporary Redis outage")

        store.renew_global_audio_memory_reservation = fail_renewal

        def controlled_transcription(audio_files, api_key):
            if not renewal_attempted.wait(timeout=4):
                raise TimeoutError("renewal thread did not run")
            allow_transcription_to_finish.wait(timeout=3)
            return "risposta"

        self.legacy.process_audio_with_vocalflash = controlled_transcription
        errors = []

        def run_worker():
            try:
                self.runtime._process_batch(self.config, batch_id, quiet_seconds=0)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_worker, daemon=True)
        worker.start()
        self.assertTrue(renewal_attempted.wait(timeout=4))
        allow_transcription_to_finish.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "processing worker did not exit")
        self.assertEqual(errors, [])

        final_batch = store.get_batch(batch_id)
        self.assertEqual(final_batch["status"], "failed")
        self.assertNotEqual(final_batch.get("delivery_state"), "sending")
        self.assertEqual(
            self.legacy.sent,
            [],
            "Neither a summary nor a retry prompt may be sent after RAM reservation loss.",
        )
        self.assertIsNone(
            self.redis.get(f"{store.prefix}:global-audio-memory"),
            "The lost reservation must not remain charged after the worker exits.",
        )
        self.assertTrue(
            any("reservation RAM processing" in log for log in self.legacy.logs),
            "The reservation loss must be observable without logging message content.",
        )

    def test_definitive_meta_rejection_allows_only_manual_retry(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-definitive-rejection", now_ms=1000
        )
        store.reserve_audio("b-definitive-rejection", "m-rejected", now_ms=1000)
        store.reserve_audio_bytes("b-definitive-rejection", "m-rejected", 100, 1000)
        store.complete_audio(
            "b-definitive-rejection",
            "m-rejected",
            "tmp/b-definitive-rejection/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-definitive-rejection/a.ogg"] = b"abc"
        outcomes = iter([
            {"outcome": "definitive_rejection", "http_status": 400},
            {"outcome": "accepted", "provider_message_id": "wamid.manual-retry"},
        ])
        self.legacy.safe_send_outcome = lambda *args, **kwargs: next(outcomes)

        self.runtime._process_batch(
            self.config, "b-definitive-rejection", quiet_seconds=0
        )
        rejected = store.get_batch("b-definitive-rejection")
        self.assertEqual(rejected["status"], "failed")
        self.assertEqual(rejected["delivery_state"], "definitive_rejection")
        self.assertEqual(
            store.get_active_batch(self.sender)["batch_id"],
            "b-definitive-rejection",
        )
        self.assertFalse(
            any("Premi Riprova" in text for _, text, _ in self.legacy.sent[:-1])
        )
        self.assertIn("Riprova", self.legacy.sent[-1][1])

        self.runtime.retry(self.sender, self.config)
        completed = store.get_batch("b-definitive-rejection")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["delivery_state"], "sent")
        self.assertEqual(
            completed["provider_message_id"],
            "wamid.manual-retry",
        )
        self.assertIsNone(store.get_active_batch(self.sender))

    def test_typed_unknown_meta_outcome_never_offers_blind_retry(self):
        store = MultivocaleStateStore(self.redis, ttl_seconds=1200, max_files=5)
        store.create_or_get_active_batch(
            self.sender, "automatic", batch_id="b-typed-unknown", now_ms=1000
        )
        store.reserve_audio("b-typed-unknown", "m-unknown", now_ms=1000)
        store.reserve_audio_bytes("b-typed-unknown", "m-unknown", 100, 1000)
        store.complete_audio(
            "b-typed-unknown",
            "m-unknown",
            "tmp/b-typed-unknown/a.ogg",
            "audio.ogg",
            "audio/ogg",
            100,
        )
        self.storage.downloads["tmp/b-typed-unknown/a.ogg"] = b"abc"
        self.legacy.safe_send_outcome = lambda *args, **kwargs: {
            "outcome": "outcome_unknown",
            "http_status": 503,
        }

        self.runtime._process_batch(
            self.config, "b-typed-unknown", quiet_seconds=0
        )

        final_batch = store.get_batch("b-typed-unknown")
        self.assertEqual(final_batch["status"], "delivery_unknown")
        self.assertEqual(final_batch["delivery_state"], "outcome_unknown")
        self.assertFalse(
            any("Riprova" in text for _, text, _ in self.legacy.sent)
        )
        self.assertIsNone(store.get_active_batch(self.sender))


if __name__ == "__main__":
    unittest.main()
