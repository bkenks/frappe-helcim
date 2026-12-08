import hashlib
import json
import unittest

from frappe_helcim.core import verify
from frappe_helcim.core.verify import TransactionMismatch
from frappe_helcim.tests.fakes import transaction

SECRET = "secret-token"

# Key order and string values as HelcimPay.js sends them.
RESPONSE_DATA = {
	"transactionId": "20163175",
	"dateCreated": "2026-12-08 14:17:24",
	"cardBatchId": "2915466",
	"status": "APPROVED",
	"type": "purchase",
	"amount": "100",
	"currency": "CAD",
	"cardHolderName": "Zoë O'Brien",
	"invoiceNumber": "INV-1",
}


def helcim_hash(data: dict, secret: str = SECRET) -> str:
	"""Helcim's documented Python example for validating a HelcimPay.js response."""
	cleaned = json.dumps(json.loads(json.dumps(data)), separators=(",", ":"))
	return hashlib.sha256((cleaned + secret).encode()).hexdigest()


class TestResponseHash(unittest.TestCase):
	def test_accepts_helcims_hash(self):
		self.assertTrue(verify.verify_response_hash(RESPONSE_DATA, helcim_hash(RESPONSE_DATA), SECRET))

	def test_accepts_uppercase_hash(self):
		self.assertTrue(
			verify.verify_response_hash(RESPONSE_DATA, helcim_hash(RESPONSE_DATA).upper(), SECRET)
		)

	def test_accepts_php_escaped_slashes(self):
		data = {**RESPONSE_DATA, "cardHolderName": "A/B Holdings"}
		php_json = json.dumps(data, separators=(",", ":")).replace("/", "\\/")
		php_hash = hashlib.sha256((php_json + SECRET).encode()).hexdigest()
		self.assertTrue(verify.verify_response_hash(data, php_hash, SECRET))

	def test_rejects_altered_data(self):
		altered = {**RESPONSE_DATA, "amount": "1"}
		self.assertFalse(verify.verify_response_hash(altered, helcim_hash(RESPONSE_DATA), SECRET))

	def test_rejects_wrong_secret(self):
		self.assertFalse(
			verify.verify_response_hash(RESPONSE_DATA, helcim_hash(RESPONSE_DATA), "other-secret")
		)

	def test_rejects_missing_hash_or_secret(self):
		self.assertFalse(verify.verify_response_hash(RESPONSE_DATA, None, SECRET))
		self.assertFalse(verify.verify_response_hash(RESPONSE_DATA, helcim_hash(RESPONSE_DATA), ""))

	def test_rejects_non_ascii_hash_without_raising(self):
		self.assertFalse(verify.verify_response_hash(RESPONSE_DATA, "é" * 64, SECRET))


class TestParseEventMessage(unittest.TestCase):
	def test_flat_shape(self):
		message = json.dumps({"data": RESPONSE_DATA, "hash": "abc"})
		self.assertEqual(verify.parse_event_message(message), (RESPONSE_DATA, "abc"))

	def test_nested_shape(self):
		message = json.dumps({"status": 200, "data": {"data": RESPONSE_DATA, "hash": "abc"}})
		self.assertEqual(verify.parse_event_message(message), (RESPONSE_DATA, "abc"))

	def test_accepts_an_already_parsed_object(self):
		self.assertEqual(
			verify.parse_event_message({"data": RESPONSE_DATA, "hash": "abc"}), (RESPONSE_DATA, "abc")
		)

	def test_keeps_helcims_key_order_so_the_hash_still_matches(self):
		message = json.dumps({"data": RESPONSE_DATA, "hash": helcim_hash(RESPONSE_DATA)})
		data, response_hash = verify.parse_event_message(message)
		self.assertTrue(verify.verify_response_hash(data, response_hash, SECRET))

	def test_rejects_unusable_messages(self):
		for message in ("not json", "[]", '"text"', "{}", '{"data": "text"}'):
			with self.subTest(message=message), self.assertRaises(ValueError):
				verify.parse_event_message(message)


class TestMatchTransaction(unittest.TestCase):
	def match(self, **overrides):
		verify.match_transaction(transaction(**overrides), amount=100, currency="CAD", invoice_number="INV-1")

	def test_accepts_the_expected_payment(self):
		self.match()

	def test_accepts_alternate_approval_spelling(self):
		self.match(status="APPROVAL")

	def test_accepts_string_amount_and_other_case(self):
		self.match(amount="100.00", currency="cad", invoiceNumber="inv-1", type="PURCHASE")

	def test_rejects_each_mismatch(self):
		mismatches = [
			{"status": "DECLINED"},
			{"status": None},
			{"type": "preauth"},
			{"type": "refund"},
			{"currency": "USD"},
			{"amount": 99.99},
			{"amount": 100.01},
			{"amount": None},
			{"amount": "abc"},
			{"invoiceNumber": "INV-10"},
			{"invoiceNumber": ""},
		]
		for overrides in mismatches:
			with self.subTest(overrides=overrides), self.assertRaises(TransactionMismatch):
				self.match(**overrides)

	def test_rejects_a_missing_transaction(self):
		with self.assertRaises(TransactionMismatch):
			verify.match_transaction(None, amount=100, currency="CAD", invoice_number="INV-1")


class TestFindApprovedPurchase(unittest.TestCase):
	def find(self, transactions, **kwargs):
		return verify.find_approved_purchase(transactions, 100, "CAD", "INV-1", **kwargs)

	def test_skips_declines_and_other_invoices(self):
		approved = transaction(transaction_id=3)
		found = self.find(
			[
				transaction(transaction_id=1, status="DECLINED"),
				transaction(2, invoice_number="INV-2"),
				approved,
			]
		)
		self.assertIs(found, approved)

	def test_skips_excluded_ids(self):
		self.assertIsNone(self.find([transaction(transaction_id=7)], exclude_ids={"7"}))

	def test_returns_none_without_a_match(self):
		self.assertIsNone(self.find([]))
		self.assertIsNone(self.find(None))


class TestTransactionId(unittest.TestCase):
	def test_normalises_numbers_and_strings(self):
		self.assertEqual(verify.transaction_id({"transactionId": 42}), "42")
		self.assertEqual(verify.transaction_id({"transactionId": 42.0}), "42")
		self.assertEqual(verify.transaction_id({"transactionId": "42"}), "42")
		self.assertEqual(verify.transaction_id({}), "")


if __name__ == "__main__":
	unittest.main()
