from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from .payment_attempts import installment_payment_attempts


class PaymentAttemptHistoryTests(SimpleTestCase):
    def setUp(self):
        self.installment = SimpleNamespace(
            pk=7, kind="installment", status="failed", stripe_invoice_id="in_target",
            stripe_payment_intent_id="", plan=SimpleNamespace(currency="GBP", stripe_checkout_session_id=""),
        )
        self.stripe = Mock()
        self.stripe.Invoice.retrieve.return_value = {
            "id": "in_target", "number": "IPC-0002", "status": "open",
            "auto_advance": True, "next_payment_attempt": 1797426060,
        }
        self.stripe.InvoicePayment.list.return_value.auto_paging_iter.return_value = [
            {"payment": {"type": "payment_intent", "payment_intent": "pi_target"}},
        ]
        self.stripe.Charge.list.return_value.auto_paging_iter.return_value = [
            {"id": "ch_failed", "created": 1796821260, "status": "failed", "amount": 40000,
             "currency": "gbp", "failure_code": "card_declined", "failure_message": "Insufficient funds.",
             "outcome": {"reason": "insufficient_funds"}, "billing_details": {"email": "private@example.com"}},
            {"id": "ch_earlier", "created": 1796734860, "status": "failed", "amount": 40000,
             "currency": "gbp", "failure_code": "card_declined", "outcome": None},
        ]
        patcher = patch("scholarships.payment_attempts.stripe_client", return_value=self.stripe)
        self.client = patcher.start()
        self.addCleanup(patcher.stop)

    def test_fetches_historical_attempts_for_only_the_linked_invoice(self):
        result = installment_payment_attempts(self.installment)
        self.stripe.InvoicePayment.list.assert_called_once_with(invoice="in_target", limit=100)
        self.stripe.Charge.list.assert_called_once_with(payment_intent="pi_target", limit=100)
        self.assertEqual([row["id"] for row in result["attempts"]], ["ch_failed", "ch_earlier"])
        self.assertEqual(result["attempts"][0]["amount"], "400")
        self.assertEqual(result["attempts"][0]["failure_code"], "insufficient_funds")
        self.assertEqual(result["attempts"][0]["message"], "Insufficient funds.")
        self.assertNotIn("billing_details", result["attempts"][0])
        self.assertIsNotNone(result["next_payment_attempt"])
        self.assertEqual(result["invoice_number"], "IPC-0002")

    def test_legacy_invoice_uses_its_payment_intent(self):
        self.stripe.Invoice.retrieve.return_value["payment_intent"] = {"id": "pi_legacy"}
        installment_payment_attempts(self.installment)
        self.stripe.InvoicePayment.list.assert_not_called()
        self.stripe.Charge.list.assert_called_once_with(payment_intent="pi_legacy", limit=100)

    def test_multiple_payment_intents_are_deduplicated_and_sorted(self):
        self.stripe.InvoicePayment.list.return_value.auto_paging_iter.return_value = [
            {"payment": {"payment_intent": "pi_one"}},
            {"payment": {"payment_intent": "pi_two"}},
            {"payment": {"payment_intent": "pi_two"}},
        ]
        def charges(**kwargs):
            newest = kwargs["payment_intent"] == "pi_two"
            page = Mock()
            page.auto_paging_iter.return_value = [{
                "id": "ch_new" if newest else "ch_old", "created": 200 if newest else 100,
                "status": "succeeded" if newest else "failed", "amount": 40000, "currency": "gbp",
            }]
            return page
        self.stripe.Charge.list.side_effect = charges
        result = installment_payment_attempts(self.installment)
        self.assertEqual([row["id"] for row in result["attempts"]], ["ch_new", "ch_old"])
        self.assertEqual(self.stripe.Charge.list.call_count, 2)

    def test_paid_or_disabled_invoice_does_not_show_a_stale_retry(self):
        for updates in ({"status": "paid"}, {"status": "open", "auto_advance": False}):
            with self.subTest(updates=updates):
                self.stripe.Invoice.retrieve.return_value.update(updates)
                self.assertIsNone(installment_payment_attempts(self.installment)["next_payment_attempt"])

    def test_deposit_reads_exact_saved_intent(self):
        self.installment.stripe_invoice_id = ""
        self.installment.stripe_payment_intent_id = "pi_deposit"
        installment_payment_attempts(self.installment)
        self.stripe.Invoice.retrieve.assert_not_called()
        self.stripe.Charge.list.assert_called_once_with(payment_intent="pi_deposit", limit=100)

    def test_failed_deposit_can_find_intent_from_checkout(self):
        self.installment.kind = "deposit"
        self.installment.stripe_invoice_id = ""
        self.installment.plan.stripe_checkout_session_id = "cs_deposit"
        self.stripe.checkout.Session.retrieve.return_value = {"payment_intent": "pi_failed_deposit"}
        installment_payment_attempts(self.installment)
        self.stripe.Charge.list.assert_called_once_with(payment_intent="pi_failed_deposit", limit=100)

    def test_unlinked_scheduled_installment_makes_no_stripe_requests(self):
        self.installment.status = "scheduled"
        self.installment.stripe_invoice_id = ""
        result = installment_payment_attempts(self.installment)
        self.client.assert_not_called()
        self.assertEqual(result["attempts"], [])
        self.assertIn("No Stripe payment", result["notice"])

    def test_missing_historical_reference_is_not_reported_as_no_attempts(self):
        self.installment.stripe_invoice_id = ""
        result = installment_payment_attempts(self.installment)
        self.assertIn("unavailable", result["notice"])

    def test_history_limit_is_explicit_and_not_silently_truncated(self):
        self.stripe.Charge.list.return_value.auto_paging_iter.return_value = (
            {"id": f"ch_{index}", "created": 1000 - index, "status": "failed", "amount": 40000, "currency": "gbp"}
            for index in range(250)
        )
        result = installment_payment_attempts(self.installment)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["attempts"]), 200)

    def test_invoice_with_direct_charge_is_supported(self):
        self.stripe.InvoicePayment.list.return_value.auto_paging_iter.return_value = [
            {"payment": {"type": "charge", "charge": "ch_direct"}},
        ]
        self.stripe.Charge.retrieve.return_value = {
            "id": "ch_direct", "created": 100, "status": "succeeded", "amount": 40000, "currency": "gbp",
        }
        result = installment_payment_attempts(self.installment)
        self.assertEqual(result["attempts"][0]["status"], "succeeded")
        self.stripe.Charge.list.assert_not_called()
