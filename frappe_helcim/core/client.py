"""Helcim API v2 client.

This module has no Frappe imports, so it can be used and tested without a bench.
"""

from __future__ import annotations

import json
from typing import Any

BASE_URL = "https://api.helcim.com/v2"
DEFAULT_TIMEOUT = 30


class HelcimError(Exception):
	"""Helcim answered and refused the request."""

	def __init__(self, message: str, status_code: int | None = None, body: Any = None):
		super().__init__(message)
		self.message = message
		self.status_code = status_code
		self.body = body


class HelcimUnknownOutcome(HelcimError):
	"""No usable answer came back, so the request may or may not have taken effect.

	Callers that move money must not treat this as a decline, and must not retry blindly.
	"""


class HelcimClient:
	def __init__(
		self, api_token: str, session=None, timeout: int = DEFAULT_TIMEOUT, base_url: str = BASE_URL
	):
		if not api_token:
			raise HelcimError("Helcim API token is not set")
		self.api_token = api_token
		self.timeout = timeout
		self.base_url = base_url.rstrip("/")
		self._session = session

	# Account

	def connection_test(self) -> dict:
		return self._request("GET", "connection-test")

	# HelcimPay.js

	def initialize_checkout(self, payload: dict) -> dict:
		"""Return `{"checkoutToken": ..., "secretToken": ...}`, both valid for 60 minutes."""
		return self._request("POST", "helcim-pay/initialize", json_body=payload)

	# Transactions

	def get_card_transaction(self, transaction_id: int | str) -> dict:
		return self._request("GET", f"card-transactions/{transaction_id}")

	def list_card_transactions(
		self, invoice_number: str | None = None, customer_code: str | None = None
	) -> list:
		params = {"invoiceNumber": invoice_number, "customerCode": customer_code}
		return self._list("card-transactions", _drop_none(params))

	def purchase(self, payload: dict, idempotency_key: str) -> dict:
		"""Charge a card. Helcim replays the first response for a repeated key within 5 minutes."""
		return self._request(
			"POST", "payment/purchase", json_body=payload, headers={"idempotency-key": idempotency_key}
		)

	# Invoices

	def get_invoices(self, invoice_number: str) -> list:
		return self._list("invoices", {"invoiceNumber": invoice_number})

	# Customers and cards

	def create_customer(self, payload: dict) -> dict:
		return self._request("POST", "customers", json_body=payload)

	def get_customer_by_code(self, customer_code: str) -> dict | None:
		for customer in self._list("customers", {"customerCode": customer_code}):
			if str(customer.get("customerCode", "")).lower() == customer_code.lower():
				return customer
		return None

	def get_customer_cards(self, customer_id: int | str) -> list:
		return self._list(f"customers/{customer_id}/cards")

	def set_default_card(self, customer_id: int | str, card_id: int | str) -> Any:
		return self._request("PATCH", f"customers/{customer_id}/cards/{card_id}/default")

	def delete_card(self, customer_id: int | str, card_id: int | str) -> Any:
		return self._request("DELETE", f"customers/{customer_id}/cards/{card_id}")

	# Transport

	def _list(self, path: str, params: dict | None = None) -> list:
		"""GET a collection. An empty result may come back as 404 rather than an empty array."""
		try:
			return _as_list(self._request("GET", path, params=params))
		except HelcimUnknownOutcome:
			raise
		except HelcimError as exc:
			if exc.status_code == 404:
				return []
			raise

	def _get_session(self):
		if self._session is None:
			import requests

			self._session = requests.Session()
		return self._session

	def _request(
		self,
		method: str,
		path: str,
		json_body: dict | None = None,
		params: dict | None = None,
		headers: dict | None = None,
	) -> Any:
		request_headers = {
			"api-token": self.api_token,
			"accept": "application/json",
			"content-type": "application/json",
		}
		request_headers.update(headers or {})

		try:
			response = self._get_session().request(
				method,
				f"{self.base_url}/{path}",
				headers=request_headers,
				json=json_body,
				params=params,
				timeout=self.timeout,
			)
		except OSError as exc:
			# Every requests transport error (timeout, connection reset, DNS) is an OSError.
			raise HelcimUnknownOutcome(f"No response from Helcim: {exc}") from exc

		return _parse_response(response.status_code, response.text)


def _parse_response(status_code: int, text: str | None) -> Any:
	text = text or ""
	parsed = _try_json(text)

	if 200 <= status_code < 300:
		return parsed

	message = normalize_error(parsed, text) or f"Helcim returned HTTP {status_code}"
	has_helcim_error = isinstance(parsed, dict) and ("errors" in parsed or "message" in parsed)
	if status_code >= 500 and not has_helcim_error:
		# A gateway or proxy failed, which says nothing about whether Helcim processed the request.
		raise HelcimUnknownOutcome(
			message, status_code=status_code, body=parsed if parsed is not None else text
		)
	raise HelcimError(message, status_code=status_code, body=parsed if parsed is not None else text)


def normalize_error(parsed: Any, text: str = "") -> str:
	"""Flatten the error shapes Helcim uses into one message.

	Seen in Helcim's docs: `{"errors": "text"}`, `{"errors": {"field": "text"}}`, `{"errors": ["text"]}`,
	`{"errors": {"ERR_CODE": [{"message": "text"}]}}` (Recurring API), `{"message": "text"}` (409), and a
	plain-text body (missing idempotency key).
	"""
	if isinstance(parsed, dict):
		if parsed.get("errors"):
			return _flatten(parsed["errors"])
		if parsed.get("message"):
			return _flatten(parsed["message"])
		return ""
	if isinstance(parsed, list):
		return _flatten(parsed)
	return text.strip()[:500]


def _flatten(value: Any) -> str:
	if isinstance(value, dict):
		if isinstance(value.get("message"), str):
			return value["message"]
		parts = []
		for key, item in value.items():
			flattened = _flatten(item)
			if flattened:
				parts.append(f"{key}: {flattened}")
		return "; ".join(parts)
	if isinstance(value, list | tuple):
		return "; ".join(part for part in (_flatten(item) for item in value) if part)
	if value is None:
		return ""
	return str(value)


def _try_json(text: str) -> Any:
	if not text.strip():
		return None
	try:
		return json.loads(text)
	except ValueError:
		return None


def _as_list(result: Any) -> list:
	"""List endpoints return a bare array; tolerate a wrapping object as well."""
	if isinstance(result, list):
		return result
	if isinstance(result, dict):
		for value in result.values():
			if isinstance(value, list):
				return value
	return []


def _drop_none(params: dict) -> dict:
	return {key: value for key, value in params.items() if value is not None}
