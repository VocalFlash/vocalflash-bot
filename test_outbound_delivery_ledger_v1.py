import unittest

from outbound_delivery_ledger_v1 import logical_intent_key, transition


class OutboundLedgerContractTests(unittest.TestCase):
    def test_logical_key_is_stable_and_scoped_by_revision(self):
        key = logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "1")
        self.assertEqual(key, logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "1"))
        self.assertNotEqual(key, logical_intent_key("tenant-1", "whatsapp", "wamid.in", "assistant_reply", "2"))

    def test_identity_rejects_empty_fields(self):
        with self.assertRaises(ValueError):
            logical_intent_key("tenant", "whatsapp", "", "summary", "1")

    def test_claim_and_provider_acceptance_requires_wamid(self):
        self.assertEqual(transition("queued", "claim")["state"], "sending")
        with self.assertRaises(ValueError):
            transition("sending", "provider_accepted", provider_message_id="missing")
        accepted = transition("sending", "provider_accepted", provider_message_id="wamid.contract-test")
        self.assertEqual(accepted["state"], "accepted_by_provider")

    def test_ambiguous_result_cannot_be_retried_blindly(self):
        unknown = transition("sending", "ambiguous_result")
        self.assertEqual(unknown["state"], "outcome_unknown")
        with self.assertRaises(ValueError):
            transition("outcome_unknown", "explicit_retry")
        with self.assertRaises(ValueError):
            transition("outcome_unknown", "operator_confirmed_not_accepted", operator_evidence="no evidence")

    def test_unknown_requires_auditable_operator_resolution(self):
        result = transition(
            "outcome_unknown",
            "operator_confirmed_not_accepted",
            operator_evidence="checked Meta status and provider logs",
        )
        self.assertEqual(result["state"], "queued")
        self.assertEqual(result["resolution"], "operator_confirmed_not_accepted")

    def test_callbacks_are_monotonic_and_idempotent_contract_rejects_regression(self):
        delivered = transition("accepted_by_provider", "callback_delivered")
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual(transition("delivered", "callback_read")["state"], "read")
        with self.assertRaises(ValueError):
            transition("delivered", "callback_delivered")

    def test_definitive_rejection_allows_only_explicit_retry(self):
        failed = transition("sending", "definitive_rejection")
        self.assertEqual(failed["state"], "failed_definitive")
        self.assertEqual(transition("failed_definitive", "explicit_retry")["state"], "queued")


if __name__ == "__main__":
    unittest.main()
