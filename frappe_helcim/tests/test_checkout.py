import frappe

from frappe_helcim import checkout, utils
from frappe_helcim.core.client import HelcimUnknownOutcome
from frappe_helcim.tests.fakes import transaction
from frappe_helcim.tests.utils import PAYER_EMAIL, HelcimTestCase, event_message


class TestCheckout(HelcimTestCase):
	def paid(self, **overrides) -> dict:
		"""A transaction at Helcim that pays this test's request."""
		paid = transaction(invoice_number=self.reference.name, **overrides)
		self.helcim.transactions.append(paid)
		return paid

	# Payment link

	def test_payment_url_carries_only_a_token(self):
		url = frappe.get_doc("Helcim Settings").get_payment_url(**self.details())
		path, token = url.split("?token=")
		self.assertTrue(path.endswith("/helcim_checkout"))

		request = frappe.get_doc("Integration Request", token)
		self.assertEqual(request.status, "Queued")
		self.assertEqual(request.integration_request_service, "Helcim")
		self.assertEqual(request.reference_docname, self.reference.name)
		self.assertEqual(utils.get_data(request).amount, 100.0)

	def test_unknown_token_is_rejected(self):
		for token in (None, "", "no-such-request"):
			with self.subTest(token=token), self.assertRaises(frappe.DoesNotExistError):
				checkout.get_checkout_request(token)

	# Starting a session

	def test_start_creates_a_helcim_invoice_for_a_new_number(self):
		request = self.new_request()
		result = checkout.start_checkout(request.name)
		self.assertEqual(result, {"status": "Ready", "checkout_token": "checkout-token"})

		payload = self.helcim.called("initialize_checkout")[0][1]
		self.assertEqual(payload["paymentType"], "purchase")
		self.assertEqual(payload["amount"], 100.0)
		self.assertEqual(payload["currency"], "CAD")
		self.assertEqual(payload["invoiceRequest"]["invoiceNumber"], self.reference.name)
		self.assertEqual(payload["invoiceRequest"]["lineItems"][0]["total"], 100.0)
		self.assertNotIn("invoiceNumber", payload)
		self.assertNotIn("customerCode", payload)

		request.reload()
		self.assertEqual(utils.get_data(request).checkout_token, "checkout-token")

	def test_start_links_an_invoice_helcim_already_has(self):
		self.helcim.invoices = [{"invoiceNumber": self.reference.name}]
		checkout.start_checkout(self.new_request().name)

		payload = self.helcim.called("initialize_checkout")[0][1]
		self.assertEqual(payload["invoiceNumber"], self.reference.name)
		self.assertNotIn("invoiceRequest", payload)

	def test_start_settles_a_payment_helcim_already_has(self):
		request = self.new_request()
		self.paid()

		result = checkout.start_checkout(request.name)
		self.assertEqual(result["status"], "Completed")
		self.assertIn("/payment-success?", result["redirect_to"])
		self.assertEqual(self.notified, [self.reference.name])
		self.assertEqual(self.helcim.called("initialize_checkout"), [])

	def test_start_does_not_reopen_a_settled_request(self):
		request = self.new_request()
		request.db_set("status", "Completed")
		frappe.db.commit()

		self.assertEqual(checkout.start_checkout(request.name)["status"], "Completed")
		self.assertEqual(self.helcim.calls, [])

	# Confirming

	def test_confirm_settles_exactly_once(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		message = event_message(self.paid())

		first = checkout.confirm_payment(request.name, message)
		second = checkout.confirm_payment(request.name, message)

		self.assertEqual(first["status"], "Completed")
		self.assertEqual(second["status"], "Completed")
		self.assertEqual(self.notified, [self.reference.name])

		request.reload()
		self.assertEqual(request.status, "Completed")
		self.assertEqual(request.request_id, "1001")

	def test_confirm_accepts_the_nested_response_shape(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		result = checkout.confirm_payment(request.name, event_message(self.paid(), nested=True))
		self.assertEqual(result["status"], "Completed")

	def test_confirm_rejects_a_bad_hash(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		message = event_message(self.paid(), secret="not-the-secret")

		with self.assertRaises(frappe.ValidationError):
			checkout.confirm_payment(request.name, message)
		self.assertEqual(self.notified, [])
		self.assertEqual(self.status_of(request), "Queued")

	def test_confirm_rejects_a_payment_for_a_different_amount(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		message = event_message(self.paid(amount=1.0))

		with self.assertRaises(frappe.ValidationError):
			checkout.confirm_payment(request.name, message)
		self.assertEqual(self.notified, [])
		self.assertEqual(self.status_of(request), "Queued")

	def test_confirm_rejects_a_transaction_recorded_on_another_request(self):
		paid = self.paid()
		first = self.new_request()
		# Same invoice number and amount, different reference document.
		second = self.new_request(reference_docname=self.new_reference())

		checkout.finalize(first.name, transaction=paid)
		with self.assertRaises(frappe.ValidationError):
			checkout.confirm_payment(second.name, event_message(paid))
		self.assertEqual(self.status_of(second), "Queued")
		self.assertEqual(self.notified, [self.reference.name])

	def test_confirm_rejects_a_non_numeric_transaction_id(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		message = event_message({"transactionId": "../customers", "amount": "100"})

		with self.assertRaises(frappe.ValidationError):
			checkout.confirm_payment(request.name, message)
		self.assertEqual(self.helcim.called("get_card_transaction"), [])

	def test_confirm_reports_pending_when_helcim_cannot_be_reached(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		message = event_message(self.paid())
		self.helcim.get_card_transaction = _raise(HelcimUnknownOutcome("timed out"))

		result = checkout.confirm_payment(request.name, message)
		self.assertEqual(result["status"], "Pending")
		self.assertEqual(self.status_of(request), "Queued")
		self.assertEqual(self.notified, [])

	# Settling

	def test_payment_survives_a_failing_reference_document(self):
		request = self.new_request()
		self.notify.side_effect = RuntimeError("Payment Entry could not be created")

		result = checkout.finalize(request.name, transaction=self.paid())
		self.assertEqual(result["status"], "Authorized")
		self.assertEqual(self.status_of(request), "Authorized")
		self.assertEqual(frappe.db.get_value("Integration Request", request.name, "request_id"), "1001")

		self.notify.side_effect = lambda data: self.notified.append(data.get("reference_docname"))
		self.assertEqual(checkout.settle(request.name)["status"], "Completed")
		self.assertEqual(self.status_of(request), "Completed")
		self.assertEqual(self.notified, [self.reference.name])

	# Saving a card

	def test_save_card_creates_the_customer_and_records_consent(self):
		self.helcim.cards = [
			{"id": 77, "cardToken": "card-token-1", "cardF6L4": "4124939990", "cardExpiry": "0128"}
		]
		request = self.new_request()

		checkout.start_checkout(request.name, save_card=1)
		payload = self.helcim.called("initialize_checkout")[0][1]
		self.assertEqual(payload["customerCode"], "CST501")
		self.assertEqual(payload["setAsDefaultPaymentMethod"], 1)
		self.assertEqual(payload["hideExistingPaymentDetails"], 1)  # a guest is not shown saved cards

		checkout.confirm_payment(request.name, event_message(self.paid()))

		customer = frappe.get_doc("Helcim Customer", "CST501")
		self.assertEqual(customer.email, PAYER_EMAIL)
		self.assertEqual(customer.autopay_enabled, 1)
		self.assertTrue(customer.autopay_consent_at)
		self.assertEqual(len(customer.cards), 1)
		self.assertEqual(customer.cards[0].card_token, "card-token-1")
		self.assertEqual(customer.cards[0].is_default, 1)

	def test_card_is_not_saved_without_the_checkbox(self):
		request = self.new_request()
		checkout.start_checkout(request.name)
		checkout.confirm_payment(request.name, event_message(self.paid()))

		self.assertEqual(self.helcim.called("create_customer"), [])
		self.assertFalse(frappe.db.exists("Helcim Customer", "CST501"))

	def test_card_saving_can_be_switched_off(self):
		frappe.db.set_single_value("Helcim Settings", "allow_card_saving", 0)
		frappe.clear_document_cache("Helcim Settings", "Helcim Settings")
		request = self.new_request()

		checkout.start_checkout(request.name, save_card=1)
		self.assertNotIn("customerCode", self.helcim.called("initialize_checkout")[0][1])


def _raise(exception):
	def raiser(*args, **kwargs):
		raise exception

	return raiser
