"""Hourly reconciliation with Helcim.

There are no webhooks, so this job is what guarantees a payment Helcim has taken ends up recorded: when a
customer closes the tab before the browser reports back, when a saved-card charge got no answer, or when the
reference document could not be updated at the time.
"""

import frappe
from frappe.utils import add_to_date, now_datetime

from frappe_helcim import autopay, checkout, utils
from frappe_helcim.core.client import HelcimError

CHECKOUT_WINDOW_HOURS = 24  # how long after a checkout session was opened to keep looking for its payment
AUTOPAY_GRACE_MINUTES = 10  # Helcim replays idempotent requests for 5 minutes; wait that out first
RETRY_WINDOW_DAYS = 7  # after this a stuck request is left for a person to resolve


def run() -> None:
	if not utils.is_configured():
		return

	now = now_datetime()
	retry_after = add_to_date(now, days=-RETRY_WINDOW_DAYS)

	for name in _requests(["status", "=", "Authorized"], ["modified", ">=", retry_after]):
		_attempt(settle_authorized, name)

	for name in _requests(
		["status", "=", "Queued"],
		["request_description", "=", utils.CHECKOUT],
		["modified", ">=", add_to_date(now, hours=-CHECKOUT_WINDOW_HOURS)],
	):
		_attempt(reconcile_checkout, name)

	for name in _requests(
		["status", "=", "Queued"],
		["request_description", "=", utils.AUTOPAY],
		["creation", ">=", retry_after],
		["creation", "<=", add_to_date(now, minutes=-AUTOPAY_GRACE_MINUTES)],
	):
		_attempt(reconcile_autopay, name)


def settle_authorized(name: str) -> None:
	"""Helcim took the payment but the reference document was not updated. Try again."""
	checkout.settle(name)


def reconcile_checkout(name: str) -> None:
	"""A checkout session was opened but never confirmed. Record its payment if Helcim has one."""
	request = frappe.get_doc("Integration Request", name)
	data = utils.get_data(request)
	if not data.get("checkout_token"):
		return

	try:
		if checkout.is_settled(request, data):
			return
	except frappe.ValidationError:
		# The reference was cancelled or deleted. A payment taken for it anyway still has to surface,
		# which it does as an Authorized request that cannot be applied.
		pass

	existing = checkout.find_existing_payment(utils.get_client(), data)
	if existing:
		checkout.finalize(name, transaction=existing)


def reconcile_autopay(name: str) -> None:
	"""A saved-card charge got no answer. Record it if it went through, otherwise send the payment link."""
	request = frappe.get_doc("Integration Request", name)
	data = utils.get_data(request)
	if data.get("needs_review"):
		return

	existing = checkout.find_existing_payment(utils.get_client(), data)
	if existing:
		checkout.finalize(name, transaction=existing)
		return

	reason = request.error or "No payment found at Helcim"
	try:
		payment_request = autopay.get_payment_request(data.get("reference_docname"))
	except frappe.DoesNotExistError:
		request.db_set({"status": "Failed", "error": reason})
		return

	autopay.refuse(payment_request, request, reason, fallback=autopay.is_chargeable(payment_request))


def _requests(*filters) -> list[str]:
	return frappe.get_all(
		"Integration Request",
		filters=[["integration_request_service", "=", utils.SERVICE], *filters],
		pluck="name",
		order_by="creation asc",
	)


def _attempt(handler, name: str) -> None:
	"""Run one request's reconciliation in isolation, so one bad record cannot stop the rest."""
	try:
		handler(name)
		frappe.db.commit()  # nosemgrep
	except HelcimError:
		# Helcim is unreachable or refusing; the next run retries.
		frappe.db.rollback()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Helcim reconciliation failed",
			reference_doctype="Integration Request",
			reference_name=name,
		)
		frappe.db.commit()  # nosemgrep
