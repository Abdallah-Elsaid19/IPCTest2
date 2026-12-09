"""Read-only Stripe history for a single, server-selected installment."""

from datetime import datetime, timezone
from decimal import Decimal
from itertools import islice

from .stripe_payments import _stripe_value, stripe_client


def _id(value):
    return value if isinstance(value, str) else _stripe_value(value, "id", "")


def _date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None


def installment_payment_attempts(installment):
    result = {
        "installment_id": installment.pk,
        "invoice_number": "",
        "invoice_status": "",
        "next_payment_attempt": None,
        "attempts": [],
        "notice": "",
        "truncated": False,
    }
    invoice_id = installment.stripe_invoice_id
    intent_ids = {installment.stripe_payment_intent_id} - {""}
    stripe = None
    if not invoice_id and not intent_ids and installment.kind == "deposit" and installment.plan.stripe_checkout_session_id:
        stripe = stripe_client()
        session = stripe.checkout.Session.retrieve(installment.plan.stripe_checkout_session_id)
        intent_id = _id(_stripe_value(session, "payment_intent"))
        if intent_id:
            intent_ids.add(intent_id)
    if not invoice_id and not intent_ids:
        result["notice"] = (
            "No Stripe payment is linked to this installment yet."
            if installment.status == "scheduled"
            else "Stripe payment history is unavailable because this payment has no linked invoice or payment reference."
        )
        return result

    stripe = stripe or stripe_client()
    charge_ids = set()
    if invoice_id:
        invoice = stripe.Invoice.retrieve(invoice_id)
        result["invoice_number"] = _stripe_value(invoice, "number", "") or ""
        result["invoice_status"] = _stripe_value(invoice, "status", "") or ""
        if result["invoice_status"] == "open" and _stripe_value(invoice, "auto_advance", False):
            result["next_payment_attempt"] = _date(_stripe_value(invoice, "next_payment_attempt"))
        # Older API versions expose the intent directly; newer versions use InvoicePayment.
        legacy_intent = _id(_stripe_value(invoice, "payment_intent"))
        if legacy_intent:
            intent_ids.add(legacy_intent)
        else:
            payments = list(islice(stripe.InvoicePayment.list(invoice=invoice_id, limit=100).auto_paging_iter(), 101))
            result["truncated"] = len(payments) > 100
            for payment in payments[:100]:
                detail = _stripe_value(payment, "payment", {})
                intent_id = _id(_stripe_value(detail, "payment_intent"))
                charge_id = _id(_stripe_value(detail, "charge"))
                if intent_id:
                    intent_ids.add(intent_id)
                if charge_id:
                    charge_ids.add(charge_id)

    charges = {}
    for intent_id in sorted(intent_ids):
        # Query the exact intent, never a customer's unrelated payments.
        page = stripe.Charge.list(payment_intent=intent_id, limit=100)
        for charge in islice(page.auto_paging_iter(), 201):
            charges[_id(charge)] = charge
        if len(charges) > 200:
            result["truncated"] = True
            break
    for charge_id in sorted(charge_ids - charges.keys()):
        if len(charges) >= 200:
            result["truncated"] = True
            break
        charges[charge_id] = stripe.Charge.retrieve(charge_id)

    ordered = sorted(charges.values(), key=lambda item: (_stripe_value(item, "created", 0), _id(item)), reverse=True)
    for charge in ordered[:200]:
        outcome = _stripe_value(charge, "outcome", {}) or {}
        state = _stripe_value(charge, "status", "pending")
        result["attempts"].append({
            "id": _id(charge),
            "created_at": _date(_stripe_value(charge, "created")),
            "status": state,
            "amount": str(Decimal(_stripe_value(charge, "amount", 0)) / 100),
            "currency": _stripe_value(charge, "currency", installment.plan.currency).upper(),
            "message": (
                _stripe_value(charge, "failure_message")
                or _stripe_value(outcome, "seller_message")
                or {"succeeded": "Payment succeeded.", "failed": "Payment failed.", "pending": "Payment is processing."}.get(state, "")
            ),
            "failure_code": _stripe_value(outcome, "reason") or _stripe_value(charge, "failure_code") or "",
        })
    if not result["attempts"]:
        result["notice"] = "Stripe has no charge attempts available for this payment."
    return result
