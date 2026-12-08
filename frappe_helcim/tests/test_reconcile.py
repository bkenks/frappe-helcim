import frappe
from frappe.utils import add_to_date, now_datetime

from frappe_helcim import reconcile, utils
from frappe_helcim.core.client import HelcimUnknownOutcome
from frappe_helcim.tests.fakes import transaction
from frappe_helcim.tests.utils import FakePaymentRequest, HelcimTestCase


class TestReconcile(HelcimTestCase):
	def paid(self) -> dict:
		paid = transaction(invoice_number=self.reference.name)
		self.helcim.transactions.append(paid)
		return paid

	def age(self, request, **ago) -> None:
		then = add_to_date(now_datetime(), **{unit: -amount for unit, amount in ago.items()})
		frappe.db.set_value(
			"Integration Request", request.name, {"creation": then, "modified": then}, update_modified=False
		)
		frappe.db.commit()

	def started_checkout(self):
		request = self.new_request()
		utils.set_data(request, checkout_token="checkout-token")
		frappe.db.commit()
		return request

	# Checkout

	def test_records_a_payment_the_browser_never_reported(self):
		request = self.started_checkout()
		self.paid()

		reconcile.run()
		self.assertEqual(self.status_of(request), "Completed")
		self.assertEqual(self.notified, [self.reference.name])

	def test_leaves_an_unpaid_checkout_open(self):
		request = self.started_checkout()
		reconcile.run()
		self.assertEqual(self.status_of(request), "Queued")
		self.assertEqual(self.notified, [])

	def test_does_not_ask_helcim_about_links_nobody_opened(self):
		self.new_request()
		reconcile.run()
		self.assertEqual(self.helcim.calls, [])

	def test_stops_looking_a_day_after_the_session_was_opened(self):
		request = self.started_checkout()
		self.paid()
		self.age(request, hours=25)

		reconcile.run()
		self.assertEqual(self.status_of(request), "Queued")

	# Authorized

	def test_retries_a_payment_that_could_not_be_applied(self):
		request = self.new_request()
		request.db_set({"status": "Authorized", "request_id": "1001"})
		frappe.db.commit()

		reconcile.run()
		self.assertEqual(self.status_of(request), "Completed")
		self.assertEqual(self.notified, [self.reference.name])

	# Autopay

	def unanswered_charge(self, minutes_ago=30):
		request = self.new_request(description=utils.AUTOPAY)
		request.db_set("error", "No response from Helcim: timed out")
		self.age(request, minutes=minutes_ago)

		self.payment_request = FakePaymentRequest()
		self.start_patch("frappe_helcim.autopay.get_payment_request", return_value=self.payment_request)
		self.send_link = self.start_patch("frappe_helcim.autopay.send_payment_link")
		return request

	def test_records_an_unanswered_charge_that_went_through(self):
		request = self.unanswered_charge()
		self.paid()

		reconcile.run()
		self.assertEqual(self.status_of(request), "Completed")
		self.send_link.assert_not_called()

	def test_fails_an_unanswered_charge_that_did_not_go_through_and_sends_the_link(self):
		request = self.unanswered_charge()

		reconcile.run()
		self.assertEqual(self.status_of(request), "Failed")
		self.send_link.assert_called_once_with(self.payment_request)

	def test_does_not_send_a_link_when_the_request_is_no_longer_awaiting_payment(self):
		request = self.unanswered_charge()
		self.payment_request.status = "Paid"

		reconcile.run()
		self.assertEqual(self.status_of(request), "Failed")
		self.send_link.assert_not_called()

	def test_waits_before_judging_a_recent_charge(self):
		request = self.unanswered_charge(minutes_ago=2)
		reconcile.run()
		self.assertEqual(self.status_of(request), "Queued")
		self.send_link.assert_not_called()

	def test_leaves_charges_held_for_review(self):
		request = self.unanswered_charge()
		utils.set_data(request, needs_review=1)
		self.age(request, minutes=30)

		reconcile.run()
		self.assertEqual(self.status_of(request), "Queued")
		self.send_link.assert_not_called()

	# Failure handling

	def test_helcim_being_unreachable_changes_nothing(self):
		checkout_request = self.started_checkout()
		autopay_request = self.unanswered_charge()

		def unreachable(*args, **kwargs):
			raise HelcimUnknownOutcome("timed out")

		self.helcim.list_card_transactions = unreachable

		reconcile.run()
		self.assertEqual(self.status_of(checkout_request), "Queued")
		self.assertEqual(self.status_of(autopay_request), "Queued")
		self.send_link.assert_not_called()

	def test_does_nothing_until_configured(self):
		self.started_checkout()
		self.paid()
		self.start_patch("frappe_helcim.utils.is_configured", return_value=False)

		reconcile.run()
		self.assertEqual(self.helcim.calls, [])
