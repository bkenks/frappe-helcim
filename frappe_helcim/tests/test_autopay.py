from unittest.mock import patch

import frappe

from frappe_helcim import autopay, checkout, utils
from frappe_helcim.core.client import HelcimError, HelcimUnknownOutcome
from frappe_helcim.tests.fakes import transaction
from frappe_helcim.tests.utils import SERVER_IP, FakePaymentRequest, HelcimTestCase, configure_settings


class TestAutopayHook(HelcimTestCase):
	def submit(self, payment_request):
		with patch("frappe_helcim.autopay.frappe.enqueue") as enqueue:
			return autopay.on_payment_request_submission(payment_request), enqueue

	def test_charges_a_customer_who_opted_in(self):
		self.new_customer()
		payment_request = FakePaymentRequest()

		create_link, enqueue = self.submit(payment_request)

		self.assertFalse(create_link)
		self.assertTrue(payment_request.flags.mute_email)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.args[0], "frappe_helcim.autopay.charge_payment_request")
		self.assertEqual(enqueue.call_args.kwargs["payment_request"], payment_request.name)
		# The card must never be charged inside the submit transaction.
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])

	def assert_payment_link(self, payment_request=None):
		payment_request = payment_request or FakePaymentRequest()
		create_link, enqueue = self.submit(payment_request)
		self.assertTrue(create_link)
		self.assertFalse(payment_request.flags.mute_email)
		enqueue.assert_not_called()

	def test_sends_a_link_without_a_helcim_customer(self):
		self.assert_payment_link()

	def test_sends_a_link_when_the_customer_did_not_opt_in(self):
		self.new_customer(autopay=0)
		self.assert_payment_link()

	def test_sends_a_link_when_the_customer_has_no_card(self):
		self.new_customer(cards=0)
		self.assert_payment_link()

	def test_sends_a_link_when_autopay_is_off(self):
		self.new_customer()
		configure_settings(enable_autopay=0)
		self.assert_payment_link()

	def test_sends_a_link_for_portal_payments_and_other_cases(self):
		self.new_customer()
		portal = FakePaymentRequest()
		portal.flags.portal_payment = True
		self.assert_payment_link(portal)
		self.assert_payment_link(FakePaymentRequest(payment_request_type="Outward"))
		self.assert_payment_link(FakePaymentRequest(currency="EUR"))
		self.assert_payment_link(FakePaymentRequest(party="Guest"))


class TestAutopayCharge(HelcimTestCase):
	def setUp(self):
		super().setUp()
		self.customer = self.new_customer(cards=2)
		self.payment_request = FakePaymentRequest()
		self.start_patch("frappe_helcim.autopay.get_payment_request", return_value=self.payment_request)
		self.send_link = self.start_patch("frappe_helcim.autopay.send_payment_link")
		self.finalize = self.start_patch(
			"frappe_helcim.checkout.finalize", return_value={"status": "Completed"}
		)

		# Integration Requests link to their reference, and there is no Payment Request doctype without ERPNext.
		create_request = checkout.create_request
		self.requests = []

		def create_for_todo(details, description=utils.CHECKOUT):
			request = create_request(
				{**details, "reference_doctype": "ToDo", "reference_docname": self.reference.name},
				description,
			)
			self.requests.append(request)
			return request

		self.start_patch("frappe_helcim.checkout.create_request", side_effect=create_for_todo)

	def approved(self, **overrides) -> dict:
		return transaction(invoice_number=self.payment_request.name, **overrides)

	def test_approved_charge_is_finalized(self):
		self.helcim.purchase_result = self.approved()

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result["status"], "Completed")

		_, payload, idempotency_key = self.helcim.called("purchase")[0]
		self.assertEqual(payload["amount"], 100.0)
		self.assertEqual(payload["currency"], "CAD")
		self.assertEqual(payload["customerCode"], "CST900")
		self.assertEqual(payload["cardData"], {"cardToken": "card-token-10"})  # the default card
		self.assertEqual(payload["ipAddress"], SERVER_IP)
		self.assertEqual(payload["invoice"]["invoiceNumber"], self.payment_request.name)
		self.assertEqual(len(idempotency_key), 36)

		request = self.requests[0]
		self.assertEqual(request.request_description, "Autopay")
		self.finalize.assert_called_once_with(request.name, transaction=self.helcim.purchase_result)
		self.send_link.assert_not_called()

	def test_a_chosen_card_is_charged_instead_of_the_default(self):
		self.helcim.purchase_result = self.approved()
		autopay.charge_payment_request(self.payment_request.name, card="11")
		self.assertEqual(self.helcim.called("purchase")[0][1]["cardData"], {"cardToken": "card-token-11"})

	def test_refused_charge_fails_and_sends_the_payment_link(self):
		self.helcim.purchase_result = HelcimError("Transaction Declined: DECLINED", status_code=400)

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result, {"status": "Failed", "error": "Transaction Declined: DECLINED"})
		self.assertEqual(self.status_of(self.requests[0]), "Failed")
		self.send_link.assert_called_once_with(self.payment_request)
		self.finalize.assert_not_called()

	def test_decline_reported_in_a_successful_response_is_a_refusal(self):
		self.helcim.purchase_result = self.approved(status="DECLINED", errors="Insufficient funds")

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result, {"status": "Failed", "error": "Insufficient funds"})
		self.send_link.assert_called_once()

	def test_manual_charge_does_not_send_a_link_when_refused(self):
		self.helcim.purchase_result = HelcimError("Declined", status_code=400)
		autopay.charge_payment_request(self.payment_request.name, fallback=False)
		self.send_link.assert_not_called()

	def test_refusal_is_ignored_when_helcim_shows_the_payment(self):
		self.helcim.purchase_result = HelcimError("conflicts with a previous request", status_code=409)
		paid = self.approved()
		# Nothing before the charge, the payment after it.
		self.start_patch("frappe_helcim.checkout.find_existing_payment", side_effect=[None, paid])

		autopay.charge_payment_request(self.payment_request.name)
		self.finalize.assert_called_once_with(self.requests[0].name, transaction=paid)
		self.send_link.assert_not_called()

	def test_unanswered_charge_is_left_for_reconciliation(self):
		self.helcim.purchase_result = HelcimUnknownOutcome("No response from Helcim: timed out")

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result["status"], "Queued")
		self.assertEqual(self.status_of(self.requests[0]), "Queued")
		# Sending a link or charging again here could bill the customer twice.
		self.send_link.assert_not_called()
		self.finalize.assert_not_called()
		self.assertEqual(len(self.helcim.called("purchase")), 1)

	def test_approval_for_the_wrong_amount_is_held_for_review(self):
		self.helcim.purchase_result = self.approved(amount=250.0)

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result["status"], "Queued")
		self.requests[0].reload()
		self.assertEqual(utils.get_data(self.requests[0]).needs_review, 1)
		self.send_link.assert_not_called()
		self.finalize.assert_not_called()

	def test_existing_payment_is_recorded_instead_of_charging_again(self):
		paid = self.approved()
		self.helcim.transactions = [paid]

		autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(self.helcim.called("purchase"), [])
		self.finalize.assert_called_once_with(self.requests[0].name, transaction=paid)

	def test_nothing_is_charged_when_the_request_is_not_awaiting_payment(self):
		for values in ({"status": "Paid"}, {"docstatus": 2}, {"payment_gateway": "Stripe"}):
			with self.subTest(values=values):
				self.payment_request.__dict__.update(FakePaymentRequest(**values).__dict__)
				self.assertEqual(
					autopay.charge_payment_request(self.payment_request.name)["status"], "Skipped"
				)
		self.assertEqual(self.helcim.called("purchase"), [])

	def test_nothing_is_charged_without_a_saved_card(self):
		frappe.delete_doc("Helcim Customer", self.customer.name, force=True)

		result = autopay.charge_payment_request(self.payment_request.name)
		self.assertEqual(result["status"], "Failed")
		self.assertEqual(self.helcim.called("purchase"), [])
		self.send_link.assert_called_once()
