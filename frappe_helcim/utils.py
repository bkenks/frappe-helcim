import json

import frappe
from frappe import _

from frappe_helcim.core.client import HelcimClient

GATEWAY = "Helcim"  # Payment Gateway name; payments resolves its controller as "<gateway> Settings"
SERVICE = "Helcim"  # Integration Request service

# Integration Request descriptions
CHECKOUT = "Checkout"
AUTOPAY = "Autopay"


def get_settings():
	return frappe.get_cached_doc("Helcim Settings")


def get_api_token() -> str | None:
	return get_settings().get_password("api_token", raise_exception=False)


def is_configured() -> bool:
	return bool(get_api_token())


def get_client() -> HelcimClient:
	api_token = get_api_token()
	if not api_token:
		frappe.throw(_("Set the API token in Helcim Settings first."))
	return HelcimClient(api_token)


def get_data(request) -> frappe._dict:
	"""Payment details stored on an Integration Request."""
	return frappe._dict(json.loads(request.data or "{}"))


def set_data(request, **changes) -> frappe._dict:
	data = get_data(request)
	data.update(changes)
	request.db_set("data", frappe.as_json(data))
	return data


def invoice_number(data) -> str | None:
	"""The number Helcim files the payment under, and what payments are matched on."""
	return data.get("order_id") or data.get("reference_docname")
