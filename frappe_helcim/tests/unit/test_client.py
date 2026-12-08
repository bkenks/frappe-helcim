import json
import unittest

from frappe_helcim.core.client import HelcimClient, HelcimError, HelcimUnknownOutcome, normalize_error
from frappe_helcim.tests.fakes import FakeResponse, FakeSession


def client_with(*results) -> tuple[HelcimClient, FakeSession]:
	session = FakeSession(*results)
	return HelcimClient("token-123", session=session), session


def ok(body) -> FakeResponse:
	return FakeResponse(200, json.dumps(body))


class TestRequests(unittest.TestCase):
	def test_requires_a_token(self):
		with self.assertRaises(HelcimError):
			HelcimClient("")

	def test_sends_auth_headers_and_timeout(self):
		client, session = client_with(ok({"message": "Connected Successfully"}))
		self.assertEqual(client.connection_test(), {"message": "Connected Successfully"})

		call = session.calls[0]
		self.assertEqual(call["method"], "GET")
		self.assertEqual(call["url"], "https://api.helcim.com/v2/connection-test")
		self.assertEqual(call["headers"]["api-token"], "token-123")
		self.assertEqual(call["headers"]["accept"], "application/json")
		self.assertEqual(call["headers"]["content-type"], "application/json")
		self.assertEqual(call["timeout"], 30)

	def test_initialize_checkout_posts_the_payload(self):
		client, session = client_with(ok({"checkoutToken": "c", "secretToken": "s"}))
		payload = {"paymentType": "purchase", "amount": 10, "currency": "CAD"}
		self.assertEqual(client.initialize_checkout(payload)["checkoutToken"], "c")
		self.assertEqual(session.calls[0]["url"], "https://api.helcim.com/v2/helcim-pay/initialize")
		self.assertEqual(session.calls[0]["json"], payload)

	def test_purchase_sends_the_idempotency_key(self):
		client, session = client_with(ok({"transactionId": 1, "status": "APPROVED"}))
		client.purchase({"amount": 10}, "key-abc")
		self.assertEqual(session.calls[0]["url"], "https://api.helcim.com/v2/payment/purchase")
		self.assertEqual(session.calls[0]["headers"]["idempotency-key"], "key-abc")

	def test_list_filters_and_shapes(self):
		client, session = client_with(
			ok([{"transactionId": 1}]), ok({"data": [{"transactionId": 2}]}), ok({})
		)
		self.assertEqual(client.list_card_transactions(invoice_number="INV-1"), [{"transactionId": 1}])
		self.assertEqual(session.calls[0]["params"], {"invoiceNumber": "INV-1"})
		self.assertEqual(client.list_card_transactions(invoice_number="INV-1"), [{"transactionId": 2}])
		self.assertEqual(client.list_card_transactions(invoice_number="INV-1"), [])

	def test_empty_collection_reported_as_404_is_an_empty_list(self):
		client, _ = client_with(FakeResponse(404, '{"errors": "No invoices found"}'))
		self.assertEqual(client.get_invoices("INV-1"), [])

	def test_get_customer_by_code_matches_exactly(self):
		client, _ = client_with(ok([{"id": 1, "customerCode": "CST10"}, {"id": 2, "customerCode": "CST1"}]))
		self.assertEqual(client.get_customer_by_code("cst1")["id"], 2)

	def test_no_content_response(self):
		client, session = client_with(FakeResponse(204, ""))
		self.assertIsNone(client.delete_card(5, 9))
		self.assertEqual(session.calls[0]["method"], "DELETE")
		self.assertEqual(session.calls[0]["url"], "https://api.helcim.com/v2/customers/5/cards/9")


class TestErrors(unittest.TestCase):
	def assert_error(self, response, message, error_class=HelcimError):
		client, _ = client_with(response)
		with self.assertRaises(HelcimError) as raised:
			client.purchase({}, "key")
		self.assertIs(type(raised.exception), error_class)
		self.assertEqual(str(raised.exception), message)
		self.assertEqual(raised.exception.status_code, response.status_code)

	def test_string_errors(self):
		self.assert_error(FakeResponse(401, '{"errors": "Unauthorized"}'), "Unauthorized")

	def test_field_keyed_errors(self):
		body = {"errors": {"cardData[cardNumber]": "Missing required data", "amount": "Invalid"}}
		self.assert_error(
			FakeResponse(400, json.dumps(body)),
			"cardData[cardNumber]: Missing required data; amount: Invalid",
		)

	def test_list_errors(self):
		self.assert_error(FakeResponse(400, '{"errors": ["First", "Second"]}'), "First; Second")

	def test_recurring_api_errors(self):
		body = {
			"status": "error",
			"errors": {"ERR_VALIDATION_FAILED": [{"code": "x", "message": "Plan not found"}]},
		}
		self.assert_error(FakeResponse(400, json.dumps(body)), "ERR_VALIDATION_FAILED: Plan not found")

	def test_conflict_message(self):
		self.assert_error(
			FakeResponse(409, '{"message": "conflicts with a previous request"}'),
			"conflicts with a previous request",
		)

	def test_plain_text_body(self):
		self.assert_error(FakeResponse(400, "invalid idempotencyKey"), "invalid idempotencyKey")

	def test_empty_body(self):
		self.assert_error(FakeResponse(403, ""), "Helcim returned HTTP 403")

	def test_decline_reported_with_a_server_error_status_is_a_refusal(self):
		self.assert_error(
			FakeResponse(500, '{"errors": "Transaction Declined: DECLINED"}'),
			"Transaction Declined: DECLINED",
		)

	def test_gateway_failure_is_an_unknown_outcome(self):
		self.assert_error(
			FakeResponse(502, "<html>Bad Gateway</html>"), "<html>Bad Gateway</html>", HelcimUnknownOutcome
		)
		self.assert_error(FakeResponse(522, ""), "Helcim returned HTTP 522", HelcimUnknownOutcome)

	def test_transport_failures_are_unknown_outcomes(self):
		for failure in (TimeoutError("timed out"), ConnectionResetError("reset"), OSError("dns")):
			with self.subTest(failure=failure):
				client, _ = client_with(failure)
				with self.assertRaises(HelcimUnknownOutcome):
					client.purchase({}, "key")

	def test_unknown_outcome_is_not_swallowed_by_list_helpers(self):
		client, _ = client_with(TimeoutError("timed out"))
		with self.assertRaises(HelcimUnknownOutcome):
			client.get_invoices("INV-1")


class TestNormalizeError(unittest.TestCase):
	def test_declined_transaction_body(self):
		body = {
			"status": "DECLINED",
			"errors": "Transaction Declined: DECLINED - Suspected duplicate transaction",
		}
		self.assertEqual(
			normalize_error(body), "Transaction Declined: DECLINED - Suspected duplicate transaction"
		)

	def test_body_without_errors(self):
		self.assertEqual(normalize_error({"status": "DECLINED"}), "")


if __name__ == "__main__":
	unittest.main()
