from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import stripe
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from applications.models import Application, FormDefinition
from memberships.models import MembershipGrade

from .models import BursaryApplication, BursaryPaymentInstallment, BursaryPaymentPlan
from .google_sheets import payment_plan_sheet_values
from .stripe_payments import (
    _metadata,
    create_checkout_session,
    create_installment_schedule,
    link_invoice_to_installment,
    mark_invoice_paid,
)
from .payment_portal import PaymentPortalAccountError, _create_payment_user
from .tests import valid_bursary_multipart_payload


class PaymentPortalPersonalEmailTests(APITestCase):
    def plan(self, email):
        return SimpleNamespace(application=SimpleNamespace(
            email=email,
            first_name="New",
            last_name="Payer",
            mobile_phone_e164="+447400123456",
        ))

    def test_new_account_uses_normalized_personal_email_without_staff_access(self):
        user = _create_payment_user(self.plan("New.Payer@Example.com"))
        self.assertEqual(user.email, "new.payer@example.com")
        self.assertEqual(user.username, "new.payer@example.com")
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.admin_profile.role, "user")

    def test_existing_personal_email_is_reused_without_changing_password(self):
        existing = get_user_model().objects.create_user(
            username="existing-payer", email="Payer@Example.com", password="Existing-482!"
        )
        user = _create_payment_user(self.plan("payer@example.com"))
        self.assertEqual(user.pk, existing.pk)
        self.assertTrue(user.check_password("Existing-482!"))
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_repeated_creation_reuses_the_same_account(self):
        first = _create_payment_user(self.plan("payer@example.com"))
        second = _create_payment_user(self.plan("PAYER@example.com"))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_disabled_email_cannot_create_a_replacement_account(self):
        get_user_model().objects.create_user(
            username="disabled-payer", email="payer@example.com", is_active=False,
        )
        with self.assertRaises(PaymentPortalAccountError):
            _create_payment_user(self.plan("payer@example.com"))
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_duplicate_emails_require_manual_resolution(self):
        for username in ["payer-one", "payer-two"]:
            get_user_model().objects.create_user(
                username=username, email="payer@example.com",
            )
        with self.assertRaises(PaymentPortalAccountError):
            _create_payment_user(self.plan("payer@example.com"))
        self.assertEqual(get_user_model().objects.count(), 2)

    def test_username_collision_does_not_reassign_another_users_email(self):
        existing = get_user_model().objects.create_user(
            username="payer@example.com", email="different@example.com",
        )
        with self.assertRaises(PaymentPortalAccountError):
            _create_payment_user(self.plan("payer@example.com"))
        existing.refresh_from_db()
        self.assertEqual(existing.email, "different@example.com")
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_long_personal_email_uses_short_internal_username(self):
        email = "p" * 64 + "@" + "a" * 60 + "." + "b" * 40 + ".com"
        user = _create_payment_user(self.plan(email))
        self.assertEqual(user.email, email)
        self.assertLessEqual(len(user.username), 150)
        self.assertEqual(_create_payment_user(self.plan(email)).pk, user.pk)


# Never reach the real Stripe account from .env; tests that need Stripe mock it.
@override_settings(STRIPE_SECRET_KEY="", STRIPE_WEBHOOK_SECRET="")
class BursaryPaymentPlanApiTests(APITestCase):
    def setUp(self):
        grade, _ = MembershipGrade.objects.get_or_create(
            code=MembershipGrade.Code.AFFIPC,
            defaults={
                "slug": "affiliate-payment-plan-test",
                "title": "Affiliate",
                "image_url": "",
                "post_nominal": "AffIPC",
                "pathway_title": "Affiliate",
                "pathway_description": "Test membership grade",
            },
        )
        form, _ = FormDefinition.objects.get_or_create(
            code=grade.code,
            version=1,
            defaults={"name": "Affiliate application", "is_active": True},
        )
        self.member = get_user_model().objects.create_user(
            username="payment-plan-member",
            email="member@ipc.com",
            password="test-password",
        )
        Application.objects.create(
            application_reference="IPC-PAYMENT-MEMBER",
            form_definition=form,
            form_version=form.version,
            membership_grade=grade,
            approved_user=self.member,
            status=Application.Status.APPROVED,
            first_name="Amina",
            last_name="Khan",
            email="amina@example.com",
            phone="07400123456",
            country="United Kingdom",
            organisation="Example Projects Ltd",
            code_of_conduct_consent=True,
            privacy_consent=True,
        )
        self.staff = get_user_model().objects.create_user(
            username="payment-plan-reviewer",
            email="reviewer@example.com",
            password="test-password",
            is_staff=True,
        )
        self.client.force_authenticate(self.member)
        response = self.client.post(
            "/api/bursary-applications",
            valid_bursary_multipart_payload(),
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.application = BursaryApplication.objects.get()
        self.application.status = BursaryApplication.Status.APPROVED
        self.application.save(update_fields=["status", "updated_at"])

    def plan_payload(self, **overrides):
        payload = {
            "approved_modules": ["AI", "PMP"],
            "start_date_and_cohorts": "Start in the October 2026 cohort.",
            "study_duration_months": 12,
            "amount_payable": "4000.00",
            "deposit_amount": "400.00",
            "installment_count": 12,
            "billing_interval": "month",
            "installment_amount": "300.00",
            "first_installment_date": "2026-11-20",
            "offer_expires_at": None,
        }
        payload.update(overrides)
        return payload

    def test_stripe_object_metadata_is_normalized_to_a_dictionary(self):
        stripe_object = stripe.StripeObject.construct_from(
            {"metadata": {"bursary_payment_plan_id": "17"}},
            None,
        )

        self.assertEqual(_metadata(stripe_object).get("bursary_payment_plan_id"), "17")

    @override_settings(STRIPE_SECRET_KEY="sk_test_webhook", STRIPE_WEBHOOK_SECRET="whsec_test_webhook")
    @patch("stripe.Webhook.construct_event")
    def test_webhook_accepts_stripe_objects_without_dict_get(self, construct_event):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.get()
        construct_event.return_value = stripe.StripeObject.construct_from({
            "id": "evt_stripe_object_test",
            "type": "customer.subscription.updated",
            "data": {"object": {
                "id": "sub_stripe_object_test",
                "metadata": {"bursary_payment_plan_id": str(plan.pk)},
            }},
        }, None)

        response = self.client.post(
            "/api/stripe/webhook",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="test-signature",
        )

        self.assertEqual(response.status_code, 200, response.data)
        plan.refresh_from_db()
        self.assertEqual(plan.stripe_subscription_id, "sub_stripe_object_test")

    def test_admin_builds_balanced_plan_and_monthly_rows(self):
        self.client.force_authenticate(self.staff)
        response = self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["final_installment_amount"], "300.00")
        self.assertEqual(len(response.data["installments"]), 13)
        self.assertEqual(response.data["installments"][0]["kind"], "deposit")
        self.assertEqual(response.data["installments"][-1]["due_date"], "2027-10-20")
        self.assertEqual(BursaryPaymentInstallment.objects.count(), 13)

    def test_admin_can_choose_each_stripe_billing_interval(self):
        self.client.force_authenticate(self.staff)
        cases = {
            "day": "2026-11-22",
            "week": "2026-12-04",
            "month": "2027-01-20",
            "year": "2028-11-20",
        }
        for billing_interval, last_due_date in cases.items():
            with self.subTest(billing_interval=billing_interval):
                response = self.client.put(
                    f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
                    self.plan_payload(
                        installment_count=3,
                        installment_amount="1200.00",
                        billing_interval=billing_interval,
                    ),
                    format="json",
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["billing_interval"], billing_interval)
                self.assertEqual(response.data["installments"][-1]["due_date"], last_due_date)

    def test_admin_cannot_use_an_unknown_billing_interval(self):
        self.client.force_authenticate(self.staff)
        response = self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(billing_interval="quarter"),
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("billing_interval", response.data)

    def test_admin_cannot_save_plan_that_over_allocates_amount(self):
        self.client.force_authenticate(self.staff)
        response = self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(installment_amount="400.00"),
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("installment_amount", response.data)

    def test_offered_plan_can_be_accepted_only_by_owner(self):
        self.client.force_authenticate(self.staff)
        create_response = self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        public_id = create_response.data["public_id"]
        offer_response = self.client.post(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan/offer",
            {},
            format="json",
        )
        self.assertEqual(offer_response.status_code, 200, offer_response.data)
        plan = BursaryPaymentPlan.objects.get()
        self.assertEqual(plan.portal_user, self.member)
        self.assertIsNotNone(plan.offer_email_sent_at)
        self.assertIn("Payment schedule", mail.outbox[-1].body)
        self.assertIn("/payments", mail.outbox[-1].body)
        html_body = mail.outbox[-1].alternatives[0][0]
        self.assertIn("Sign in using your existing password", html_body)
        self.assertIn("/forgot-password?next=/payments", html_body)
        self.assertIn("Request a secure password link", html_body)
        self.assertNotIn("Create password</a>", html_body)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("test-password"))

        self.client.force_authenticate(self.member)
        accept_response = self.client.post(
            f"/api/bursary-payment-plans/{public_id}/accept",
            {"terms_accepted": True},
            format="json",
        )
        self.assertEqual(accept_response.status_code, 200, accept_response.data)
        self.assertEqual(accept_response.data["status"], BursaryPaymentPlan.Status.ACCEPTED)

        checkout_response = self.client.post(
            f"/api/bursary-payment-plans/{public_id}/checkout",
            {},
            format="json",
        )
        self.assertEqual(checkout_response.status_code, 503, checkout_response.data)

    def test_offer_creates_secure_payment_account_for_applicant_without_one(self):
        self.application.submitted_by = None
        self.application.membership_reference = ""
        self.application.email = "new-payer@example.com"
        self.application.save(update_fields=["submitted_by", "membership_reference", "email", "updated_at"])
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        response = self.client.post(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan/offer",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        plan = BursaryPaymentPlan.objects.select_related("portal_user").get()
        self.assertIsNotNone(plan.portal_user)
        self.assertFalse(plan.portal_user.has_usable_password())
        self.assertEqual(plan.portal_user.email, self.application.email)
        self.assertEqual(plan.portal_user.username, self.application.email)
        self.assertIn(f"Payment portal login: {self.application.email}", mail.outbox[-1].body)
        self.assertIn("Create your password", mail.outbox[-1].body)
        self.assertIn("next=/payments", mail.outbox[-1].body)
        html_body = mail.outbox[-1].alternatives[0][0]
        self.assertIn("Create password</a>", html_body)
        self.assertIn("/reset-password?uid=", html_body)
        self.assertIn("next=/payments", html_body)

        setup_link = next(
            line for line in mail.outbox[-1].body.splitlines()
            if "/reset-password?uid=" in line
        )
        query = parse_qs(urlparse(setup_link).query)
        password_payload = {
            "uid": query["uid"][0],
            "token": query["token"][0],
            "password": "New-Payer-Secure-482!",
        }
        self.client.force_authenticate(user=None)
        confirmation = self.client.post(
            "/api/auth/password-reset/confirm", password_payload, format="json",
        )
        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(self.client.post(
            "/api/auth/password-reset/confirm", password_payload, format="json",
        ).status_code, 400)
        login = self.client.post(
            "/api/auth/login",
            {"email": plan.portal_user.email, "password": password_payload["password"]},
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.data)
        session = self.client.get("/api/auth/session")
        self.assertTrue(session.data["user"]["has_payment_portal"])
        portal = self.client.get("/api/payment-portal")
        self.assertEqual(portal.status_code, 200, portal.data)
        self.assertEqual(len(portal.data["plans"]), 1)
        self.assertEqual(portal.data["plans"][0]["public_id"], str(plan.public_id))

    def test_conflicting_account_does_not_send_offer_or_change_draft(self):
        self.application.submitted_by = None
        self.application.membership_reference = ""
        self.application.email = "disabled-payer@example.com"
        self.application.save(update_fields=["submitted_by", "membership_reference", "email", "updated_at"])
        get_user_model().objects.create_user(
            username="disabled-payer", email=self.application.email, is_active=False,
        )
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(), format="json",
        )
        before_count = len(mail.outbox)
        response = self.client.post(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan/offer",
            {}, format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("disabled", str(response.data))
        plan = BursaryPaymentPlan.objects.get()
        self.assertEqual(plan.status, "draft")
        self.assertIsNone(plan.portal_user_id)
        self.assertEqual(len(mail.outbox), before_count)

    def test_payment_plan_sheet_has_dynamic_month_columns(self):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.select_related("application").prefetch_related("installments").get()
        values = payment_plan_sheet_values([plan])
        self.assertIn("November 2026", values[0])
        self.assertIn("October 2027", values[0])
        row = dict(zip(values[0], values[1]))
        self.assertEqual(row["Deposit (GBP)"], 400.0)
        self.assertEqual(row["November 2026"], 300.0)
        self.assertEqual(row["Balance remaining (GBP)"], 4000.0)

    @patch("scholarships.stripe_payments.stripe_client")
    def test_installment_schedule_charges_saved_payment_method_automatically(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(billing_interval="week"),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.select_related("application").get()
        plan.stripe_customer_id = "cus_test"
        plan.save(update_fields=["stripe_customer_id", "updated_at"])
        stripe = Mock()
        stripe.Product.create.return_value = SimpleNamespace(id="prod_test")
        stripe.Price.create.return_value = SimpleNamespace(id="price_test")
        stripe.SubscriptionSchedule.create.return_value = SimpleNamespace(
            id="sub_sched_test",
            subscription=None,
        )
        stripe_client.return_value = stripe

        create_installment_schedule(plan, "pm_test")

        price_args = stripe.Price.create.call_args.kwargs
        self.assertEqual(price_args["recurring"], {"interval": "week"})
        schedule_args = stripe.SubscriptionSchedule.create.call_args.kwargs
        self.assertEqual(schedule_args["default_settings"]["collection_method"], "charge_automatically")
        self.assertEqual(schedule_args["default_settings"]["default_payment_method"], "pm_test")
        for phase in schedule_args["phases"]:
            self.assertNotIn("iterations", phase)
            self.assertEqual(phase["duration"]["interval"], "week")

    @patch("scholarships.stripe_payments.stripe_client")
    def test_deposit_checkout_saves_card_for_future_automatic_charges(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.select_related("application").get()
        plan.stripe_customer_id = "cus_test"
        plan.save(update_fields=["stripe_customer_id", "updated_at"])
        stripe = Mock()
        stripe.checkout.Session.create.return_value = SimpleNamespace(id="cs_test", url="https://checkout.stripe.test")
        stripe_client.return_value = stripe

        create_checkout_session(plan)

        checkout_args = stripe.checkout.Session.create.call_args.kwargs
        self.assertEqual(checkout_args["mode"], "payment")
        self.assertEqual(checkout_args["payment_intent_data"]["setup_future_usage"], "off_session")
        self.assertTrue(checkout_args["invoice_creation"]["enabled"])
        self.assertEqual(
            checkout_args["invoice_creation"]["invoice_data"]["metadata"]["bursary_payment_plan_id"],
            str(plan.pk),
        )

    @override_settings(STRIPE_SECRET_KEY="sk_test_receipt", STRIPE_WEBHOOK_SECRET="whsec_test_receipt")
    @patch("scholarships.stripe_payments.stripe_client")
    def test_admin_payment_plan_backfills_printable_receipt_for_paid_deposit(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.get()
        plan.status = BursaryPaymentPlan.Status.ACTIVE
        plan.stripe_checkout_session_id = "cs_paid_deposit"
        plan.save(update_fields=["status", "stripe_checkout_session_id", "updated_at"])
        deposit = plan.installments.get(kind=BursaryPaymentInstallment.Kind.DEPOSIT)
        deposit.status = BursaryPaymentInstallment.Status.PAID
        deposit.paid_at = timezone.now()
        deposit.stripe_payment_intent_id = "pi_paid_deposit"
        deposit.save(update_fields=["status", "paid_at", "stripe_payment_intent_id", "updated_at"])

        stripe = Mock()
        stripe.checkout.Session.retrieve.return_value = SimpleNamespace(invoice=None)
        stripe.PaymentIntent.retrieve.return_value = SimpleNamespace(
            latest_charge=SimpleNamespace(receipt_url="https://pay.stripe.com/receipts/paid-deposit"),
        )
        stripe_client.return_value = stripe

        response = self.client.get(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
        )

        self.assertEqual(response.status_code, 200, response.data)
        returned_deposit = response.data["payment_plan"]["installments"][0]
        self.assertEqual(
            returned_deposit["stripe_hosted_invoice_url"],
            "https://pay.stripe.com/receipts/paid-deposit",
        )
        deposit.refresh_from_db()
        self.assertEqual(
            deposit.stripe_hosted_invoice_url,
            "https://pay.stripe.com/receipts/paid-deposit",
        )
        stripe.PaymentIntent.retrieve.assert_called_once_with(
            "pi_paid_deposit",
            expand=["latest_charge"],
        )

    @patch("scholarships.stripe_payments.stripe_client")
    def test_zero_deposit_checkout_collects_a_card_before_starting_schedule(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(
                deposit_amount="0.00",
                installment_count=4,
                installment_amount="1000.00",
            ),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.select_related("application").get()
        plan.stripe_customer_id = "cus_test"
        plan.save(update_fields=["stripe_customer_id", "updated_at"])
        stripe = Mock()
        stripe.checkout.Session.create.return_value = SimpleNamespace(id="cs_setup", url="https://checkout.stripe.test")
        stripe_client.return_value = stripe

        create_checkout_session(plan)

        checkout_args = stripe.checkout.Session.create.call_args.kwargs
        self.assertEqual(checkout_args["mode"], "setup")
        self.assertEqual(checkout_args["payment_method_types"], ["card"])
        self.assertIn("setup_intent_data", checkout_args)

    def test_duplicate_invoice_link_is_consolidated_to_the_first_installment(self):
        self.client.force_authenticate(self.staff)
        self.client.put(
            f"/api/admin/bursary-applications/{self.application.pk}/payment-plan",
            self.plan_payload(),
            format="json",
        )
        plan = BursaryPaymentPlan.objects.get()
        plan.stripe_subscription_id = "sub_duplicate_invoice"
        plan.save(update_fields=["stripe_subscription_id", "updated_at"])
        first = plan.installments.get(sequence=1)
        second = plan.installments.get(sequence=2)
        paid_at = timezone.now()
        first.stripe_invoice_id = "in_duplicate"
        first.stripe_hosted_invoice_url = "https://invoice.test/duplicate"
        first.save(update_fields=["stripe_invoice_id", "stripe_hosted_invoice_url", "updated_at"])
        second.status = BursaryPaymentInstallment.Status.PAID
        second.paid_at = paid_at
        second.stripe_invoice_id = "in_duplicate"
        second.stripe_hosted_invoice_url = "https://invoice.test/duplicate"
        second.save(update_fields=[
            "status", "paid_at", "stripe_invoice_id", "stripe_hosted_invoice_url", "updated_at",
        ])
        invoice = {
            "id": "in_duplicate",
            "subscription": "sub_duplicate_invoice",
            "hosted_invoice_url": "https://invoice.test/duplicate",
        }

        link_invoice_to_installment(invoice)
        mark_invoice_paid(invoice)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, BursaryPaymentInstallment.Status.PAID)
        self.assertEqual(first.paid_at, paid_at)
        self.assertEqual(first.stripe_invoice_id, "in_duplicate")
        self.assertEqual(second.status, BursaryPaymentInstallment.Status.SCHEDULED)
        self.assertEqual(second.stripe_invoice_id, "")
        self.assertEqual(second.stripe_hosted_invoice_url, "")

    def payment_plan_url(self):
        return f"/api/admin/bursary-applications/{self.application.pk}/payment-plan"

    def make_active_plan(self, paid_installments=1):
        self.client.force_authenticate(self.staff)
        self.client.put(self.payment_plan_url(), self.plan_payload(), format="json")
        plan = BursaryPaymentPlan.objects.get()
        plan.status = BursaryPaymentPlan.Status.ACTIVE
        plan.stripe_customer_id = "cus_test"
        plan.stripe_product_id = "prod_old"
        plan.stripe_subscription_schedule_id = "sub_sched_old"
        plan.stripe_subscription_id = "sub_old"
        plan.save()
        plan.installments.filter(sequence__lte=paid_installments).update(status=BursaryPaymentInstallment.Status.PAID)
        return plan

    def active_stripe_mock(self):
        stripe = Mock()
        stripe.SubscriptionSchedule.retrieve.return_value = SimpleNamespace(
            status="active",
            subscription="sub_old",
            default_settings=SimpleNamespace(default_payment_method="pm_saved"),
        )
        stripe.Invoice.list.return_value.auto_paging_iter.return_value = [SimpleNamespace(id="in_unpaid")]
        stripe.Price.create.return_value = SimpleNamespace(id="price_new")
        stripe.SubscriptionSchedule.create.return_value = SimpleNamespace(id="sub_sched_new", subscription=None)
        return stripe

    @patch("scholarships.views.installment_payment_attempts")
    def test_attempt_history_requires_admin_and_scopes_installment_to_application(self, history):
        plan = self.make_active_plan()
        installment = plan.installments.first()
        url = f"{self.payment_plan_url()}/installments/{installment.pk}/attempts"
        history.return_value = {"installment_id": installment.pk, "attempts": []}
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        history.assert_called_once()
        history.reset_mock()
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)
        history.assert_not_called()
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(url).status_code, (401, 403))
        history.assert_not_called()
        self.client.force_authenticate(self.staff)
        # Keep the same valid installment ID, but select a different existing application.
        other = BursaryApplication.objects.get(pk=self.application.pk)
        other.pk = None
        other.application_reference = "IPC-OTHER-ATTEMPTS"
        other.save()
        other_url = f"/api/admin/bursary-applications/{other.pk}/payment-plan/installments/{installment.pk}/attempts"
        self.assertEqual(self.client.get(other_url).status_code, 404)
        history.assert_not_called()

    @patch("scholarships.views.installment_payment_attempts")
    def test_attempt_history_reports_missing_charge_read_permission_without_key_details(self, history):
        plan = self.make_active_plan()
        installment = plan.installments.first()
        history.side_effect = stripe.PermissionError(
            "Key rk_live_private on acct_private requires charge_read permission."
        )
        response = self.client.get(f"{self.payment_plan_url()}/installments/{installment.pk}/attempts")
        self.assertEqual(response.status_code, 502)
        self.assertIn("Charges and Refunds: Read", response.data["detail"])
        self.assertNotIn("rk_live_private", str(response.data))
        self.assertNotIn("acct_private", str(response.data))

    @patch("scholarships.views.installment_payment_attempts")
    def test_attempt_history_stripe_error_is_safe_and_does_not_change_payment(self, history):
        plan = self.make_active_plan()
        installment = plan.installments.first()
        old_status = installment.status
        history.side_effect = stripe.PermissionError("sensitive upstream error")
        response = self.client.get(f"{self.payment_plan_url()}/installments/{installment.pk}/attempts")
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("sensitive", str(response.data))
        installment.refresh_from_db()
        self.assertEqual(installment.status, old_status)

    @override_settings(STRIPE_SECRET_KEY="sk_test_edit", STRIPE_WEBHOOK_SECRET="whsec_test_edit")
    @patch("scholarships.stripe_payments.stripe_client")
    def test_editing_active_plan_keeps_paid_rows_and_replaces_stripe_schedule(self, stripe_client):
        self.make_active_plan(paid_installments=1)
        stripe = self.active_stripe_mock()
        stripe_client.return_value = stripe

        response = self.client.put(
            self.payment_plan_url(),
            self.plan_payload(
                installment_count=6, installment_amount="600.00",
                first_installment_date=max(date(2026, 12, 1), timezone.localdate() + timedelta(days=1)).isoformat(),
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "active")
        self.assertEqual(response.data["final_installment_amount"], "900.00")
        self.assertEqual(response.data["scheduled_total"], "4000.00")
        rows = response.data["installments"]
        self.assertEqual([row["status"] for row in rows[:2]], ["paid", "paid"])
        self.assertEqual(rows[1]["amount"], "300.00")
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[-1]["amount"], "900.00")
        stripe.SubscriptionSchedule.cancel.assert_called_once_with("sub_sched_old", invoice_now=False, prorate=False)
        stripe.Invoice.void_invoice.assert_called_with("in_unpaid")
        stripe.Product.create.assert_not_called()
        schedule_args = stripe.SubscriptionSchedule.create.call_args.kwargs
        self.assertEqual(schedule_args["default_settings"]["default_payment_method"], "pm_saved")
        self.assertEqual(
            [phase["duration"]["interval_count"] for phase in schedule_args["phases"]],
            [4, 1],
        )
        plan = BursaryPaymentPlan.objects.get()
        self.assertEqual(plan.stripe_subscription_schedule_id, "sub_sched_new")
        self.assertEqual(plan.stripe_subscription_id, "")

    @override_settings(STRIPE_SECRET_KEY="sk_test_edit", STRIPE_WEBHOOK_SECRET="whsec_test_edit")
    @patch("scholarships.stripe_payments.stripe_client")
    def test_active_plan_cannot_change_paid_terms(self, stripe_client):
        self.make_active_plan(paid_installments=1)
        stripe_client.return_value = self.active_stripe_mock()
        cases = {
            "currency": {"currency": "USD"},
            "deposit_amount": {"deposit_amount": "500.00", "installment_amount": "291.67"},
            "installment_count": {"installment_count": 1},
        }
        for field, overrides in cases.items():
            with self.subTest(field=field):
                response = self.client.put(self.payment_plan_url(), self.plan_payload(**overrides), format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(field, response.data)
        stripe_client.return_value.SubscriptionSchedule.cancel.assert_not_called()

    def test_editing_accepted_plan_returns_it_to_draft_for_a_new_offer(self):
        self.client.force_authenticate(self.staff)
        self.client.put(self.payment_plan_url(), self.plan_payload(), format="json")
        BursaryPaymentPlan.objects.update(status=BursaryPaymentPlan.Status.ACCEPTED)

        response = self.client.put(
            self.payment_plan_url(),
            self.plan_payload(currency="AED", installment_count=6, installment_amount="600.00"),
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "draft")
        self.assertEqual(response.data["currency"], "AED")
        self.assertEqual(response.data["accepted_at"], None)

    @override_settings(STRIPE_SECRET_KEY="sk_test_edit", STRIPE_WEBHOOK_SECRET="whsec_test_edit")
    @patch("scholarships.stripe_payments.stripe_client")
    def test_plan_cannot_be_edited_after_applicant_completed_checkout(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(self.payment_plan_url(), self.plan_payload(), format="json")
        BursaryPaymentPlan.objects.update(
            status=BursaryPaymentPlan.Status.DEPOSIT_PENDING,
            stripe_checkout_session_id="cs_paid",
        )
        stripe = Mock()
        stripe.checkout.Session.retrieve.return_value = SimpleNamespace(status="complete")
        stripe_client.return_value = stripe

        response = self.client.put(self.payment_plan_url(), self.plan_payload(deposit_amount="1000.00", installment_amount="250.00"), format="json")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(BursaryPaymentPlan.objects.get().deposit_amount, 400)

    @patch("scholarships.stripe_payments.stripe_client")
    def test_checkout_and_installments_use_the_plan_currency(self, stripe_client):
        self.client.force_authenticate(self.staff)
        self.client.put(self.payment_plan_url(), self.plan_payload(currency="SAR"), format="json")
        plan = BursaryPaymentPlan.objects.select_related("application").get()
        plan.stripe_customer_id = "cus_test"
        plan.save(update_fields=["stripe_customer_id", "updated_at"])
        stripe = self.active_stripe_mock()
        stripe.checkout.Session.create.return_value = SimpleNamespace(id="cs_test", url="https://checkout.stripe.test")
        stripe.Product.create.return_value = SimpleNamespace(id="prod_test")
        stripe_client.return_value = stripe

        create_checkout_session(plan)
        create_installment_schedule(plan, "pm_test")

        line_item = stripe.checkout.Session.create.call_args.kwargs["line_items"][0]
        self.assertEqual(line_item["price_data"]["currency"], "sar")
        self.assertEqual(stripe.Price.create.call_args.kwargs["currency"], "sar")
