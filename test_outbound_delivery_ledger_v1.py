import unittest

from outbound_delivery_ledger_v1 import logical_intent_key, transition


WAMID = "wamid.contract-test"


class OutboundLedgerContractTests(unittest.TestCase):
    def test_logical_key_is_stable_and_scoped_by_revision(self):
        key = logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "1")
        self.assertEqual(key, logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "1"))
        self.assertNotEqual(key, logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "2"))

    def test_identity_rejects_empty_fields(self):
        with self.assertRaises(ValueError):
            logical_intent_key("tenant", "whatsapp", "", "summary", "1")
        with self.assertRaises(ValueError):
            logical_intent_key("tenant", "whatsapp", "source", "summary", " ")

    def test_claim_and_provider_acceptance_requires_wamid(self):
        self.assertEqual(transition("queued", "claim")["state"], "sending")
        for invalid_id in (None, "", "missing", "wamid."):
            with self.subTest(provider_message_id=invalid_id):
                with self.assertRaises(ValueError):
                    transition("sending", "provider_accepted", provider_message_id=invalid_id)
        accepted = transition("sending", "provider_accepted", provider_message_id=WAMID)
        self.assertEqual(accepted["state"], "accepted_by_provider")
        self.assertEqual(accepted["provider_message_id"], WAMID)

    def test_ambiguous_result_cannot_be_retried_blindly(self):
        unknown = transition("sending", "ambiguous_result")
        self.assertEqual(unknown["state"], "outcome_unknown")
        with self.assertRaises(ValueError):
            transition("outcome_unknown", "explicit_retry")
        with self.assertRaises(ValueError):
            transition("outcome_unknown", "operator_confirmed_not_accepted", operator_evidence="none")

    def test_unknown_requires_auditable_operator_resolution(self):
        result = transition(
            "outcome_unknown",
            "operator_confirmed_not_accepted",
            operator_evidence="checked Meta status and provider logs",
        )
        self.assertEqual(result["state"], "queued")
        self.assertEqual(result["resolution"], "operator_confirmed_not_accepted")
        with self.assertRaises(ValueError):
            transition(
                "accepted_by_provider",
                "operator_confirmed_not_accepted",
                operator_evidence="valid evidence but wrong state",
            )

    def test_callbacks_require_wamid_and_progress_monotonically(self):
        with self.assertRaises(ValueError):
            transition("accepted_by_provider", "callback_delivered")
        delivered = transition("accepted_by_provider", "callback_delivered", provider_message_id=WAMID)
        self.assertEqual(delivered["state"], "delivered")
        read = transition("delivered", "callback_read", provider_message_id=WAMID)
        self.assertEqual(read["state"], "read")
        late_delivered = transition("read", "callback_delivered", provider_message_id=WAMID)
        self.assertEqual(late_delivered["state"], "read")
        self.assertTrue(late_delivered["callback_noop"])

    def test_callback_can_reconcile_unknown_without_retry(self):
        reconciled = transition("outcome_unknown", "callback_delivered", provider_message_id=WAMID)
        self.assertEqual(reconciled["state"], "delivered")
        self.assertEqual(reconciled["provider_message_id"], WAMID)

    def test_duplicate_callback_is_idempotent(self):
        duplicate = transition("delivered", "callback_delivered", provider_message_id=WAMID)
        self.assertEqual(duplicate["state"], "delivered")
        self.assertTrue(duplicate["callback_noop"])

    def test_definitive_rejection_allows_only_explicit_retry(self):
        failed = transition("sending", "definitive_rejection")
        self.assertEqual(failed["state"], "failed_definitive")
        self.assertEqual(transition("failed_definitive", "explicit_retry")["state"], "queued")

    def test_permanent_failure_is_terminal_and_unknown_state_is_rejected(self):
        failed = transition("queued", "permanent_failure")
        self.assertEqual(failed["state"], "failed_permanent")
        with self.assertRaises(ValueError):
            transition("failed_permanent", "explicit_retry")
        with self.assertRaises(ValueError):
            transition("not_a_state", "claim")


if __name__ == "__main__":
    unittest.main()
