"""End to end against ERPNext's real Sales Invoice, Payment Request and Payment Entry.

Only Helcim itself is faked. Skipped on sites without ERPNext.
"""

import unittest
from unittest.mock import patch

import frappe

from frappe_helcim import autopay, checkout, reconcile, utils
from frappe_helcim.core.client import HelcimError, HelcimUnknownOutcome
from frappe_helcim.tests.fakes import FakeHelcim, transaction
from frappe_helcim.tests.utils import configure_settings, event_message

ERPNEXT = "erpnext" in frappe.get_installed_apps()

if ERPNEXT:
	# Importing ERPNext's test utilities creates its test company, customers and accounts.
	from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
	from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
	from erpnext.tests.utils import ERPNextTestSuite as Base
else:
	Base = unittest.TestCase

COMPANY = "_Test Company"
CUSTOMER = "_Test Customer USD"
RECEIVABLE = "_Test Receivable USD - _TC"
JOB_OPTIONS = ("queue", "enqueue_after_commit", "timeout", "job_id", "deduplicate", "is_async", "now")


@unittest.skipUnless(ERPNEXT, "ERPNext is not installed on this site")
class TestWithERPNext(Base):
	def setUp(self):
		super().setUp()
		# The payment code commits at each step. Suppressing that lets tearDown's rollback leave ERPNext's
		# shared test data exactly as it was.
		self.start(patch.object(frappe.db, "commit"))

		configure_settings()
		self.helcim = FakeHelcim()
		self.start(patch("frappe_helcim.utils.get_client", return_value=self.helcim))
		self.send_email = self.start(
			patch("erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email")
		)
		# No worker runs during tests, so jobs are captured and run by hand where a test needs them.
		self.jobs = []
		self.start(
			patch("frappe.enqueue", side_effect=lambda method, **kwargs: self.jobs.append((method, kwargs)))
		)

		self.gateway_account = self.make_gateway_account()

	def tearDown(self):
		super().tearDown()
		frappe.clear_document_cache("Helcim Settings", "Helcim Settings")

	def start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	# Fixtures

	def make_gateway_account(self) -> str:
		filters = {"payment_gateway": utils.GATEWAY, "company": COMPANY, "currency": "USD"}
		existing = frappe.db.get_value("Payment Gateway Account", filters)
		if existing:
			return existing
		return (
			frappe.get_doc(
				{"doctype": "Payment Gateway Account", "payment_account": "_Test Bank USD - _TC", **filters}
			)
			.insert()
			.name
		)

	def invoice(self, **args):
		"""A submitted 100 USD Sales Invoice for the test customer."""
		return create_sales_invoice(
			customer=CUSTOMER, debit_to=RECEIVABLE, currency="USD", conversion_rate=50, rate=100, **args
		)

	def request_payment(self, invoice=None):
		invoice = invoice or self.invoice()
		return make_payment_request(
			dt="Sales Invoice",
			dn=invoice.name,
			recipient_id="helcim-payer@example.com",
			payment_gateway_account=self.gateway_account,
			submit_doc=True,
			return_doc=True,
		)

	def saved_card_customer(self, autopay=1):
		return frappe.get_doc(
			{
				"doctype": "Helcim Customer",
				"customer_code": "CST900",
				"helcim_customer_id": "900",
				"party_type": "Customer",
				"party": CUSTOMER,
				"autopay_enabled": autopay,
				"cards": [
					{
						"helcim_card_id": "10",
						"card_token": "card-token-10",
						"card_f6l4": "4124939990",
						"card_expiry": "0128",
						"is_default": 1,
					}
				],
			}
		).insert()

	def payment_for(self, payment_request, **overrides) -> dict:
		return transaction(amount=100.0, currency="USD", invoice_number=payment_request.name, **overrides)

	# Helpers

	def token_of(self, payment_request) -> str:
		return payment_request.payment_url.split("token=")[1]

	def run_job(self, name: str):
		"""Run a captured background job the way a worker would."""
		matching = [job for job in self.jobs if job[0].endswith("." + name)]
		self.assertEqual(len(matching), 1, f"expected one {name} job, got {self.jobs}")
		self.jobs.remove(matching[0])
		method, kwargs = matching[0]
		return frappe.get_attr(method)(
			**{key: value for key, value in kwargs.items() if key not in JOB_OPTIONS}
		)

	def jobs_named(self, name: str) -> list:
		return [job for job in self.jobs if job[0].endswith("." + name)]

	def assert_paid(self, payment_request, invoice=None):
		payment_request.reload()
		self.assertEqual(payment_request.status, "Paid")
		invoice_name = invoice.name if invoice else payment_request.reference_name
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice_name, "outstanding_amount"), 0)
		payment_entries = frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name, "docstatus": 1},
			pluck="parent",
		)
		self.assertEqual(len(payment_entries), 1)

	def request_status(self, kind: str, payment_request) -> list[str]:
		return frappe.get_all(
			"Integration Request",
			filters={
				"integration_request_service": utils.SERVICE,
				"request_description": kind,
				"reference_docname": payment_request.name,
			},
			pluck="status",
		)

	# Registration

	def test_helcim_is_available_as_a_gateway(self):
		self.assertTrue(frappe.db.exists("Payment Gateway", "Helcim"))
		account = frappe.get_doc("Payment Gateway Account", self.gateway_account)
		self.assertEqual(account.payment_gateway, "Helcim")
		self.assertEqual(account.currency, "USD")

	def test_unsupported_currency_is_refused(self):
		invoice = create_sales_invoice(rate=100)  # INR
		with self.assertRaisesRegex(frappe.ValidationError, "Helcim does not support"):
			make_payment_request(
				dt="Sales Invoice",
				dn=invoice.name,
				payment_gateway_account=self.gateway_account,
				submit_doc=True,
				return_doc=True,
			)

	# Paying from the link

	def test_customer_pays_from_the_emailed_link(self):
		payment_request = self.request_payment()
		self.assertIn("/helcim_checkout?token=", payment_request.payment_url)
		self.send_email.assert_called_once()
		token = self.token_of(payment_request)

		with self.set_user("Guest"):
			started = checkout.start_checkout(token)
		self.assertEqual(started["status"], "Ready")
		payload = self.helcim.called("initialize_checkout")[0][1]
		self.assertEqual(payload["amount"], 100.0)
		self.assertEqual(payload["currency"], "USD")
		self.assertEqual(payload["invoiceRequest"]["invoiceNumber"], payment_request.name)
		self.assertNotIn("customerCode", payload)

		paid = self.payment_for(payment_request)
		self.helcim.transactions.append(paid)
		with self.set_user("Guest"):
			result = checkout.confirm_payment(token, event_message(paid))

		self.assertEqual(result["status"], "Completed")
		self.assertIn("doctype=Payment+Request", result["redirect_to"])
		self.assert_paid(payment_request)
		self.assertEqual(self.request_status(utils.CHECKOUT, payment_request), ["Completed"])

	def test_card_saved_at_checkout_is_linked_to_the_erpnext_customer(self):
		self.helcim.cards = [
			{"id": 77, "cardToken": "card-token-1", "cardF6L4": "4124939990", "cardExpiry": "0128"}
		]
		payment_request = self.request_payment()
		token = self.token_of(payment_request)

		with self.set_user("Guest"):
			checkout.start_checkout(token, save_card=1)
			paid = self.payment_for(payment_request)
			self.helcim.transactions.append(paid)
			checkout.confirm_payment(token, event_message(paid))

		customer = frappe.get_doc("Helcim Customer", "CST501")
		self.assertEqual((customer.party_type, customer.party), ("Customer", CUSTOMER))
		self.assertEqual(customer.autopay_enabled, 1)
		self.assertEqual(customer.cards[0].is_default, 1)
		self.assert_paid(payment_request)

		# The next Payment Request for this customer is charged to that card.
		second = self.request_payment()
		self.assertFalse(second.payment_url)
		self.assertEqual(len(self.jobs_named("charge_payment_request")), 1)

	def test_a_cancelled_payment_request_cannot_be_paid(self):
		payment_request = self.request_payment()
		token = self.token_of(payment_request)
		payment_request.cancel()

		with self.assertRaises(frappe.ValidationError):
			checkout.start_checkout(token)
		self.assertEqual(self.helcim.called("initialize_checkout"), [])

	# Autopay

	def test_autopay_charges_the_saved_card_instead_of_sending_a_link(self):
		self.saved_card_customer()
		payment_request = self.request_payment()

		self.assertFalse(payment_request.payment_url)
		self.send_email.assert_not_called()
		self.assertEqual(payment_request.status, "Requested")  # nothing is charged during the submit

		self.helcim.purchase_result = self.payment_for(payment_request)
		result = self.run_job("charge_payment_request")

		self.assertEqual(result["status"], "Completed")
		_, payload, idempotency_key = self.helcim.called("purchase")[0]
		self.assertEqual(payload["amount"], 100.0)
		self.assertEqual(payload["currency"], "USD")
		self.assertEqual(payload["customerCode"], "CST900")
		self.assertEqual(payload["cardData"], {"cardToken": "card-token-10"})
		self.assertEqual(payload["invoice"]["invoiceNumber"], payment_request.name)
		self.assertEqual(len(idempotency_key), 36)
		self.assert_paid(payment_request)
		self.assertEqual(self.request_status(utils.AUTOPAY, payment_request), ["Completed"])
		self.send_email.assert_not_called()

		# A second run of the job must not charge again.
		self.assertEqual(autopay.charge_payment_request(payment_request.name)["status"], "Skipped")
		self.assertEqual(len(self.helcim.called("purchase")), 1)

	def test_refused_autopay_falls_back_to_the_payment_link(self):
		self.saved_card_customer()
		payment_request = self.request_payment()
		self.helcim.purchase_result = HelcimError("Transaction Declined: DECLINED", status_code=400)

		result = self.run_job("charge_payment_request")
		self.assertEqual(result["status"], "Failed")
		self.assertEqual(self.request_status(utils.AUTOPAY, payment_request), ["Failed"])

		payment_request.reload()
		self.assertEqual(payment_request.status, "Requested")
		self.assertIn("/helcim_checkout?token=", payment_request.payment_url)
		self.send_email.assert_called_once()

		# The customer can then pay from that link.
		token = self.token_of(payment_request)
		paid = self.payment_for(payment_request)
		with self.set_user("Guest"):
			checkout.start_checkout(token)
			self.helcim.transactions.append(paid)
			checkout.confirm_payment(token, event_message(paid))
		self.assert_paid(payment_request)

	def test_unanswered_autopay_is_settled_by_reconciliation_without_a_second_charge(self):
		self.saved_card_customer()
		payment_request = self.request_payment()
		self.helcim.purchase_result = HelcimUnknownOutcome("No response from Helcim: timed out")

		self.assertEqual(self.run_job("charge_payment_request")["status"], "Queued")
		payment_request.reload()
		self.assertEqual(payment_request.status, "Requested")
		self.send_email.assert_not_called()

		# Another attempt while the first is unresolved is refused.
		self.assertEqual(autopay.charge_payment_request(payment_request.name)["status"], "Skipped")
		self.assertEqual(len(self.helcim.called("purchase")), 1)

		# The charge did go through; reconciliation finds it at Helcim.
		self.helcim.transactions.append(self.payment_for(payment_request))
		request = frappe.db.get_value(
			"Integration Request",
			{"request_description": utils.AUTOPAY, "reference_docname": payment_request.name},
		)
		reconcile.reconcile_autopay(request)

		self.assert_paid(payment_request)
		self.assertEqual(len(self.helcim.called("purchase")), 1)
		self.send_email.assert_not_called()

	def test_unanswered_autopay_that_never_went_through_gets_the_payment_link(self):
		self.saved_card_customer()
		payment_request = self.request_payment()
		self.helcim.purchase_result = HelcimUnknownOutcome("No response from Helcim: timed out")
		self.run_job("charge_payment_request")

		request = frappe.db.get_value(
			"Integration Request",
			{"request_description": utils.AUTOPAY, "reference_docname": payment_request.name},
		)
		reconcile.reconcile_autopay(request)

		self.assertEqual(self.request_status(utils.AUTOPAY, payment_request), ["Failed"])
		payment_request.reload()
		self.assertIn("/helcim_checkout?token=", payment_request.payment_url)
		self.send_email.assert_called_once()

	def test_customers_who_did_not_opt_in_get_the_link(self):
		self.saved_card_customer(autopay=0)
		payment_request = self.request_payment()
		self.assertIn("/helcim_checkout?token=", payment_request.payment_url)
		self.assertEqual(self.jobs_named("charge_payment_request"), [])

	# Sales Invoice trigger

	def test_invoice_for_an_autopay_customer_is_collected_automatically(self):
		configure_settings(autopay_invoices="All Sales Invoices")
		self.saved_card_customer()

		invoice = self.invoice()
		self.run_job("create_payment_request")

		payment_request = frappe.get_doc(
			"Payment Request", {"reference_doctype": "Sales Invoice", "reference_name": invoice.name}
		)
		self.assertEqual(payment_request.docstatus, 1)
		self.assertEqual(payment_request.payment_gateway, "Helcim")
		self.assertFalse(payment_request.payment_url)

		self.helcim.purchase_result = self.payment_for(payment_request)
		self.assertEqual(self.run_job("charge_payment_request")["status"], "Completed")
		self.assert_paid(payment_request, invoice)
		self.send_email.assert_not_called()

	def test_invoice_trigger_respects_its_setting_and_the_customers_choice(self):
		self.saved_card_customer()

		configure_settings(autopay_invoices="")
		self.invoice()
		self.assertEqual(self.jobs_named("create_payment_request"), [])

		# Not generated by a Subscription.
		configure_settings(autopay_invoices="Subscription Invoices")
		self.invoice()
		self.assertEqual(self.jobs_named("create_payment_request"), [])

		configure_settings(autopay_invoices="All Sales Invoices")
		frappe.db.set_value("Helcim Customer", "CST900", "autopay_enabled", 0)  # opted out
		self.invoice()
		self.assertEqual(self.jobs_named("create_payment_request"), [])

		frappe.db.set_value("Helcim Customer", "CST900", "autopay_enabled", 1)
		self.invoice()
		self.assertEqual(len(self.jobs_named("create_payment_request")), 1)

	# Charging by hand

	def test_staff_can_charge_a_saved_card_from_the_payment_request(self):
		self.saved_card_customer(autopay=0)
		payment_request = self.request_payment()

		cards = autopay.get_saved_cards(payment_request.name)
		self.assertEqual(cards, [{"card": "10", "label": "•••• 9990 (01/28)", "is_default": 1}])

		self.helcim.purchase_result = self.payment_for(payment_request)
		result = autopay.charge_saved_card(payment_request.name, card="10")
		self.assertEqual(result["status"], "Completed")
		self.assert_paid(payment_request)

	def test_refused_manual_charge_does_not_email_the_customer(self):
		self.saved_card_customer(autopay=0)
		payment_request = self.request_payment()
		self.send_email.reset_mock()
		self.helcim.purchase_result = HelcimError("Transaction Declined: DECLINED", status_code=400)

		result = autopay.charge_saved_card(payment_request.name)
		self.assertEqual(result, {"status": "Failed", "error": "Transaction Declined: DECLINED"})
		self.send_email.assert_not_called()
		payment_request.reload()
		self.assertEqual(payment_request.status, "Requested")
