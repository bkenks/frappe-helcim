"""Test doubles for Helcim. No Frappe imports."""

from frappe_helcim.core.client import HelcimError


class FakeResponse:
	def __init__(self, status_code: int = 200, text: str = ""):
		self.status_code = status_code
		self.text = text


class FakeSession:
	"""Stands in for `requests.Session`: records calls and replays queued responses or exceptions."""

	def __init__(self, *results):
		self.results = list(results)
		self.calls = []

	def request(self, method, url, **kwargs):
		self.calls.append({"method": method, "url": url, **kwargs})
		result = self.results.pop(0)
		if isinstance(result, Exception):
			raise result
		return result


class FakeHelcim:
	"""Stands in for `HelcimClient`, holding the transactions, invoices and cards Helcim would know about."""

	def __init__(self, transactions=None, invoices=None, cards=None):
		self.transactions = list(transactions or [])
		self.invoices = list(invoices or [])
		self.cards = list(cards or [])
		self.purchase_result = None  # a transaction dict, or an exception to raise
		self.calls = []

	def _record(self, name, *args):
		self.calls.append((name, *args))

	def called(self, name) -> list:
		return [call for call in self.calls if call[0] == name]

	def connection_test(self):
		self._record("connection_test")
		return {"message": "Connected Successfully"}

	def initialize_checkout(self, payload):
		self._record("initialize_checkout", payload)
		return {"checkoutToken": "checkout-token", "secretToken": "secret-token"}

	def get_card_transaction(self, transaction_id):
		self._record("get_card_transaction", transaction_id)
		for transaction in self.transactions:
			if str(transaction["transactionId"]) == str(transaction_id):
				return transaction
		raise HelcimError("Transaction not found", status_code=404)

	def list_card_transactions(self, invoice_number=None, customer_code=None):
		self._record("list_card_transactions", invoice_number)
		return [t for t in self.transactions if t.get("invoiceNumber") == invoice_number]

	def get_invoices(self, invoice_number):
		self._record("get_invoices", invoice_number)
		return [i for i in self.invoices if i.get("invoiceNumber") == invoice_number]

	def create_customer(self, payload):
		self._record("create_customer", payload)
		return {"id": 501, "customerCode": "CST501", "contactName": payload.get("contactName")}

	def get_customer_by_code(self, customer_code):
		self._record("get_customer_by_code", customer_code)
		return None

	def get_customer_cards(self, customer_id):
		self._record("get_customer_cards", customer_id)
		return list(self.cards)

	def set_default_card(self, customer_id, card_id):
		self._record("set_default_card", customer_id, card_id)

	def delete_card(self, customer_id, card_id):
		self._record("delete_card", customer_id, card_id)
		self.cards = [card for card in self.cards if str(card["id"]) != str(card_id)]

	def purchase(self, payload, idempotency_key):
		self._record("purchase", payload, idempotency_key)
		if isinstance(self.purchase_result, Exception):
			raise self.purchase_result
		return self.purchase_result


def transaction(
	transaction_id=1001, amount=100.0, currency="CAD", invoice_number="INV-1", **overrides
) -> dict:
	"""A card transaction as the Helcim API returns it."""
	result = {
		"transactionId": transaction_id,
		"status": "APPROVED",
		"type": "purchase",
		"amount": amount,
		"currency": currency,
		"invoiceNumber": invoice_number,
		"cardToken": "card-token-1",
		"customerCode": "CST501",
	}
	result.update(overrides)
	return result
