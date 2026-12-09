"""The checkout page and its endpoints, driven over HTTP as a guest.

Requests run through Frappe's WSGI app in-process, so the `FakeHelcim` patch still applies, while routing,
guest access, argument coercion, input sanitising and template rendering are all the real thing.
"""

import frappe
from frappe.tests.test_api import make_request
from frappe.utils import get_test_client

from frappe_helcim import utils
from frappe_helcim.tests.fakes import transaction
from frappe_helcim.tests.utils import HelcimTestCase, event_message

START = "/api/method/frappe_helcim.checkout.start_checkout"
CONFIRM = "/api/method/frappe_helcim.checkout.confirm_payment"


class TestCheckoutOverHTTP(HelcimTestCase):
	def setUp(self):
		super().setUp()
		self.guest = get_test_client(use_cookies=False)
		# The endpoints are rate limited per IP, and every test request comes from the same one.
		frappe.cache.delete_keys("rl:frappe_helcim.checkout.")

	def get(self, path, **params):
		return make_request(target=self.guest.get, args=(path,), kwargs={"query_string": params})

	def post(self, path, **form):
		return make_request(target=self.guest.post, args=(path,), kwargs={"data": form})

	def paid(self, **overrides) -> dict:
		paid = transaction(invoice_number=self.reference.name, **overrides)
		self.helcim.transactions.append(paid)
		return paid

	# Page

	def test_page_renders_the_summary_without_contacting_helcim(self):
		request = self.new_request(description="Payment Request for <b>INV-1</b>")

		response = self.get("/helcim_checkout", token=request.name)
		self.assertEqual(response.status_code, 200, response.headers.get("Location"))
		html = response.text
		self.assertIn(f'data-token="{request.name}"', html)
		self.assertIn("100.00", html)
		self.assertIn("https://secure.helcim.app/helcim-pay/services/start.js", html)
		self.assertIn('id="helcim-save-card"', html)
		# The page script is inlined, and calls its endpoints by path so a proxy can allow just these.
		self.assertIn(f'"{START}"', html)
		self.assertIn(f'"{CONFIRM}"', html)
		# Values from the reference document are escaped.
		self.assertIn("Payment Request for &lt;b&gt;INV-1&lt;/b&gt;", html)
		self.assertNotIn("<b>INV-1</b>", html)
		self.assertEqual(self.helcim.calls, [])

	def test_page_hides_the_save_card_option_when_switched_off(self):
		frappe.db.set_single_value("Helcim Settings", "allow_card_saving", 0)
		frappe.db.commit()
		request = self.new_request()

		response = self.get("/helcim_checkout", token=request.name)
		self.assertEqual(response.status_code, 200)
		self.assertNotIn('id="helcim-save-card"', response.text)

	def test_page_redirects_a_bad_link_to_a_message(self):
		for params in ({}, {"token": "no-such-request"}):
			with self.subTest(params=params):
				response = self.get("/helcim_checkout", **params)
				self.assertIn(response.status_code, (301, 302))
				self.assertIn("/message", response.headers["Location"])

	def test_page_redirects_a_paid_link_to_the_success_page(self):
		request = self.new_request()
		request.db_set("status", "Completed")
		frappe.db.commit()

		response = self.get("/helcim_checkout", token=request.name)
		self.assertIn(response.status_code, (301, 302))
		self.assertIn("/payment-success", response.headers["Location"])

	# Endpoints

	def test_guest_can_pay_and_save_a_card(self):
		self.helcim.cards = [
			{"id": 77, "cardToken": "card-token-1", "cardF6L4": "4124939990", "cardExpiry": "0128"}
		]
		request = self.new_request()

		# Form values arrive as strings.
		started = self.post(START, token=request.name, save_card="1")
		self.assertEqual(started.status_code, 200, started.text)
		self.assertEqual(started.json["message"], {"status": "Ready", "checkout_token": "checkout-token"})
		self.assertEqual(self.helcim.called("initialize_checkout")[0][1]["customerCode"], "CST501")

		confirmed = self.post(CONFIRM, token=request.name, event_message=event_message(self.paid()))
		self.assertEqual(confirmed.status_code, 200, confirmed.text)
		self.assertEqual(confirmed.json["message"]["status"], "Completed")
		self.assertIn("/payment-success?", confirmed.json["message"]["redirect_to"])

		self.assertEqual(self.status_of(request), "Completed")
		self.assertEqual(self.notified, [self.reference.name])

		customer = frappe.get_doc("Helcim Customer", "CST501")
		self.assertEqual(customer.autopay_enabled, 1)
		self.assertTrue(customer.autopay_consent_ip)
		self.assertEqual(customer.cards[0].is_default, 1)

	def test_response_with_special_characters_survives_the_request(self):
		request = self.new_request()
		self.post(START, token=request.name)
		paid = self.paid(cardHolderName="Zoë O'Brien & Sons <Ltd>")

		confirmed = self.post(CONFIRM, token=request.name, event_message=event_message(paid))
		self.assertEqual(confirmed.status_code, 200, confirmed.text)
		self.assertEqual(confirmed.json["message"]["status"], "Completed")

	def test_bad_hash_is_rejected(self):
		request = self.new_request()
		self.post(START, token=request.name)

		response = self.post(
			CONFIRM, token=request.name, event_message=event_message(self.paid(), secret="wrong")
		)
		self.assertEqual(response.status_code, 417)
		self.assertEqual(self.status_of(request), "Queued")
		self.assertEqual(self.notified, [])

	def test_unknown_token_is_not_found(self):
		self.assertEqual(self.post(START, token="no-such-request").status_code, 404)
		self.assertEqual(self.post(CONFIRM, token="no-such-request", event_message="{}").status_code, 404)

	def test_endpoints_refuse_get(self):
		request = self.new_request()
		response = self.get(START, token=request.name)
		self.assertGreaterEqual(response.status_code, 400)
		self.assertEqual(self.helcim.calls, [])
		self.assertIsNone(
			utils.get_data(frappe.get_doc("Integration Request", request.name)).get("checkout_token")
		)

	def test_start_is_rate_limited(self):
		statuses = [self.post(START, token="no-such-request").status_code for _ in range(31)]
		self.assertEqual(statuses[:30], [404] * 30)
		self.assertEqual(statuses[30], 429)
