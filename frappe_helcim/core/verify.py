"""Checks on what HelcimPay.js and the Helcim API report about a payment.

This module has no Frappe imports, so it can be used and tested without a bench.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
from typing import Any

APPROVED_STATUSES = ("APPROVED", "APPROVAL")  # Helcim's docs show both spellings


class TransactionMismatch(Exception):
	"""A Helcim transaction is not the approved payment that was expected."""


def parse_event_message(event_message: Any) -> tuple[dict, str | None]:
	"""Return `(data, hash)` from a HelcimPay.js SUCCESS `eventMessage`.

	Helcim documents two shapes: `{"data": {...}, "hash": "..."}` and
	`{"status": 200, "data": {"data": {...}, "hash": "..."}}`.
	"""
	message = json.loads(event_message) if isinstance(event_message, str) else event_message
	if not isinstance(message, dict):
		raise ValueError("HelcimPay.js response is not an object")

	outer = message.get("data")
	if isinstance(outer, dict) and isinstance(outer.get("data"), dict):
		return outer["data"], outer.get("hash")
	if isinstance(outer, dict):
		return outer, message.get("hash")
	raise ValueError("HelcimPay.js response has no transaction data")


def verify_response_hash(data: dict, response_hash: str | None, secret_token: str) -> bool:
	"""Check the HelcimPay.js response hash: sha256 of the compact JSON of `data` plus the secret token.

	`data` must keep the key order Helcim sent. Helcim builds the JSON with PHP, which escapes `/`, so that
	variant is accepted too.
	"""
	if not response_hash or not secret_token:
		return False

	expected = str(response_hash).lower().encode()
	encoded = json.dumps(data, separators=(",", ":"))
	for candidate in (encoded, encoded.replace("/", "\\/")):
		digest = hashlib.sha256((candidate + secret_token).encode()).hexdigest()
		if hmac.compare_digest(digest.encode(), expected):
			return True
	return False


def is_approved(transaction: dict) -> bool:
	return str(transaction.get("status", "")).upper() in APPROVED_STATUSES


def match_transaction(transaction: dict, amount: Any, currency: str, invoice_number: str) -> None:
	"""Raise `TransactionMismatch` unless `transaction` is an approved purchase for exactly this payment."""
	if not isinstance(transaction, dict):
		raise TransactionMismatch("Helcim did not return a transaction")

	if not is_approved(transaction):
		raise TransactionMismatch(f"Transaction status is {transaction.get('status') or 'missing'}")

	if str(transaction.get("type", "")).lower() != "purchase":
		raise TransactionMismatch(f"Transaction type is {transaction.get('type') or 'missing'}, not purchase")

	if str(transaction.get("currency", "")).upper() != str(currency or "").upper():
		raise TransactionMismatch(
			f"Transaction currency is {transaction.get('currency')}, expected {currency}"
		)

	if _money(transaction.get("amount")) != _money(amount):
		raise TransactionMismatch(f"Transaction amount is {transaction.get('amount')}, expected {amount}")

	# Helcim treats invoice numbers case-insensitively.
	if str(transaction.get("invoiceNumber", "")).strip().lower() != str(invoice_number or "").strip().lower():
		raise TransactionMismatch(
			f"Transaction invoice is {transaction.get('invoiceNumber')}, expected {invoice_number}"
		)


def find_approved_purchase(
	transactions: list, amount: Any, currency: str, invoice_number: str, exclude_ids: set[str] | None = None
) -> dict | None:
	"""Return the first transaction that is an approved purchase for exactly this payment."""
	exclude_ids = exclude_ids or set()
	for transaction in transactions or []:
		if not isinstance(transaction, dict) or transaction_id(transaction) in exclude_ids:
			continue
		try:
			match_transaction(transaction, amount, currency, invoice_number)
		except TransactionMismatch:
			continue
		return transaction
	return None


def transaction_id(transaction: dict) -> str:
	"""Transaction ids arrive as numbers from the API and as strings from HelcimPay.js."""
	value = transaction.get("transactionId")
	if value is None or value == "":
		return ""
	if isinstance(value, float) and value.is_integer():
		value = int(value)
	return str(value)


def _money(value: Any) -> Decimal | None:
	try:
		return Decimal(str(value)).quantize(Decimal("0.01"))
	except InvalidOperation, ValueError:
		return None
