"""Charging saved cards for ERPNext Payment Requests.

Frappe owns the schedule: whenever a Payment Request is submitted for a party that opted into autopay, their
default saved card is charged through Helcim's Payment API instead of emailing them a payment link. If the
charge is refused, the usual payment link is sent.
"""

import uuid

import frappe
from frappe import _
from frappe.utils import flt

from frappe_helcim import checkout, customers, utils
from frappe_helcim.core import verify
from frappe_helcim.core.client import HelcimError, HelcimUnknownOutcome, normalize_error
from frappe_helcim.core.verify import TransactionMismatch

OPEN_CHARGE = ("Queued", "Authorized", "Completed")


def on_payment_request_submission(payment_request) -> bool:
	"""Gateway hook, called by ERPNext inside the Payment Request's `before_submit`.

	Returning False tells ERPNext not to create a payment link. The card is charged in a background job after
	the submit commits, never inside the submit transaction.
	"""
	try:
		customer = get_autopay_customer(payment_request)
	except Exception:
		frappe.log_error(title="Helcim autopay check failed")
		return True

	if not customer:
		return True

	payment_request.flags.mute_email = True
	frappe.enqueue(
		"frappe_helcim.autopay.charge_payment_request",
		queue="short",
		enqueue_after_commit=True,
		payment_request=payment_request.name,
	)
	return False


def get_autopay_customer(payment_request):
	"""The Helcim Customer to charge for this Payment Request, or None to use the normal payment link."""
	settings = utils.get_settings()
	if not settings.enable_autopay:
		return None
	if (
		payment_request.get("payment_request_type") != "Inward"
		or payment_request.currency not in settings.supported_currencies
	):
		return None
	# A customer paying from the portal is sent straight to the checkout page.
	if payment_request.flags.portal_payment:
		return None
	if not (payment_request.get("party_type") and payment_request.get("party")):
		return None

	name = frappe.db.get_value(
		"Helcim Customer",
		{"party_type": payment_request.party_type, "party": payment_request.party, "autopay_enabled": 1},
	)
	if not name:
		return None

	customer = frappe.get_doc("Helcim Customer", name)
	return customer if customers.get_default_card(customer) else None


def charge_payment_request(payment_request: str, card: str | None = None, fallback: bool = True) -> dict:
	"""Charge a saved card for a submitted Payment Request.

	`card` is a Helcim card id; the default card is used without it. With `fallback`, a refused charge sends
	the customer the normal payment link. Commits.
	"""
	# Locked until the charge's Integration Request is committed, so two callers cannot both start one.
	pr = get_payment_request(payment_request, for_update=True)
	if not is_chargeable(pr):
		return {"status": "Skipped", "error": _("This Payment Request is not awaiting a Helcim payment.")}
	if has_open_charge(pr.name):
		return {"status": "Skipped", "error": _("A charge for this Payment Request is already in progress.")}

	customer_name = customers.find_customer(pr.party_type, pr.party)
	customer = frappe.get_doc("Helcim Customer", customer_name) if customer_name else None
	card_row = None
	if customer:
		card_row = customers.get_card(customer, card) if card else customers.get_default_card(customer)
	if not card_row:
		return refuse(pr, None, _("The customer has no saved card to charge."), fallback)

	details = frappe._dict(
		amount=flt(pr.grand_total, pr.precision("grand_total")),
		currency=pr.currency,
		reference_doctype="Payment Request",
		reference_docname=pr.name,
		order_id=pr.name,
		description=pr.subject,
		payer_email=pr.email_to,
		payer_name=pr.get("party_name"),
		helcim_customer=customer.name,
		helcim_card_id=card_row.helcim_card_id,
		idempotency_key=str(uuid.uuid4()),
	)

	client = utils.get_client()
	try:
		existing = checkout.find_existing_payment(client, details)
		payload = None if existing else build_purchase_payload(client, details, card_row.card_token)
	except HelcimError as exc:
		# Nothing has been charged yet.
		return refuse(pr, None, str(exc), fallback)

	request = checkout.create_request(details, description=utils.AUTOPAY)
	# The request must exist before money moves, so an interrupted charge can be reconciled.
	frappe.db.commit()  # nosemgrep

	if existing:
		return checkout.finalize(request.name, transaction=existing)

	try:
		transaction = client.purchase(payload, details.idempotency_key)
	except HelcimUnknownOutcome as exc:
		# The charge may have gone through. Reconciliation looks it up; charging again could double-bill.
		request.db_set("error", str(exc))
		frappe.db.commit()  # nosemgrep
		return {"status": "Queued", "error": str(exc)}
	except HelcimError as exc:
		return resolve_refusal(pr, request, details, client, str(exc), fallback)

	try:
		verify.match_transaction(transaction, details.amount, details.currency, details.order_id)
	except TransactionMismatch as exc:
		if verify.is_approved(transaction):
			# Helcim approved something other than what was asked for. Leave it for a person to look at.
			utils.set_data(request, needs_review=1)
			request.db_set({"error": str(exc), "output": frappe.as_json(transaction)})
			frappe.log_error(title="Helcim autopay charge needs review", message=f"{request.name}: {exc}")
			frappe.db.commit()  # nosemgrep
			return {"status": "Queued", "error": str(exc)}
		reason = normalize_error(transaction) or str(exc)
		return resolve_refusal(pr, request, details, client, reason, fallback)

	return checkout.finalize(request.name, transaction=transaction)


def build_purchase_payload(client, details, card_token: str) -> dict:
	payload = {
		"ipAddress": get_ip_address(),
		"currency": details.currency,
		"amount": details.amount,
		"customerCode": details.helcim_customer,
		"cardData": {"cardToken": card_token},
	}
	payload.update(checkout.invoice_fields(client, details, details.amount, key="invoice"))
	return payload


def get_ip_address() -> str | None:
	"""Helcim requires an IP address on every charge; background jobs have none of their own."""
	return utils.get_settings().server_ip_address or getattr(frappe.local, "request_ip", None)


def resolve_refusal(pr, request, details, client, reason: str, fallback: bool) -> dict:
	"""Helcim refused the charge. Make sure no payment exists before calling it failed."""
	try:
		existing = checkout.find_existing_payment(client, details)
	except HelcimError:
		request.db_set("error", reason)
		frappe.db.commit()  # nosemgrep
		return {"status": "Queued", "error": reason}

	if existing:
		return checkout.finalize(request.name, transaction=existing)
	return refuse(pr, request, reason, fallback)


def refuse(pr, request, reason: str, fallback: bool) -> dict:
	if request:
		request.db_set({"status": "Failed", "error": reason})
		frappe.db.commit()  # nosemgrep
	if fallback:
		send_payment_link(pr)
	return {"status": "Failed", "error": reason}


def send_payment_link(pr) -> None:
	"""Fall back to the normal flow: create the checkout link and email it."""
	try:
		pr.db_set("payment_url", pr.get_payment_url())
		if not pr.mute_email:
			pr.send_email()
			pr.make_communication_entry()
		frappe.db.commit()  # nosemgrep
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Helcim payment link could not be sent",
			reference_doctype="Payment Request",
			reference_name=pr.name,
		)
		frappe.db.commit()  # nosemgrep


def get_payment_request(name: str, for_update: bool = False):
	return frappe.get_doc("Payment Request", name, for_update=for_update)


def is_chargeable(pr) -> bool:
	return (
		pr.docstatus == 1
		and pr.payment_request_type == "Inward"
		and pr.status == "Requested"
		and pr.payment_gateway == utils.GATEWAY
	)


def has_open_charge(payment_request: str) -> bool:
	return bool(
		frappe.db.exists(
			"Integration Request",
			{
				"integration_request_service": utils.SERVICE,
				"request_description": utils.AUTOPAY,
				"reference_doctype": "Payment Request",
				"reference_docname": payment_request,
				"status": ("in", OPEN_CHARGE),
			},
		)
	)


# Sales Invoice trigger


def on_sales_invoice_submit(doc, method=None) -> None:
	"""Request payment for invoices of autopay customers, which then charges their card."""
	try:
		if should_request_payment(doc):
			frappe.enqueue(
				"frappe_helcim.autopay.create_payment_request",
				queue="short",
				enqueue_after_commit=True,
				sales_invoice=doc.name,
			)
	except Exception:
		# Invoicing must never be blocked by the payment integration.
		frappe.log_error(
			title="Helcim autopay could not be queued", reference_doctype=doc.doctype, reference_name=doc.name
		)


def should_request_payment(invoice) -> bool:
	settings = utils.get_settings()
	if not (settings.enable_autopay and settings.autopay_invoices):
		return False
	if settings.autopay_invoices == "Subscription Invoices" and not invoice.get("subscription"):
		return False
	if invoice.get("is_return") or flt(invoice.outstanding_amount) <= 0:
		return False
	if invoice.currency not in settings.supported_currencies:
		return False
	return bool(
		frappe.db.exists(
			"Helcim Customer", {"party_type": "Customer", "party": invoice.customer, "autopay_enabled": 1}
		)
	)


def create_payment_request(sales_invoice: str) -> None:
	"""Submit a Payment Request for the invoice. Its submission reaches `on_payment_request_submission`."""
	from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

	invoice = frappe.get_doc("Sales Invoice", sales_invoice)
	if invoice.docstatus != 1 or flt(invoice.outstanding_amount) <= 0:
		return

	account_filters = {"payment_gateway": utils.GATEWAY, "company": invoice.company}
	gateway_account = frappe.db.get_value(
		"Payment Gateway Account", {**account_filters, "currency": invoice.currency}
	) or frappe.db.get_value("Payment Gateway Account", account_filters)
	if not gateway_account:
		frappe.log_error(
			title="Helcim autopay skipped: no Payment Gateway Account",
			message=f"No Helcim Payment Gateway Account for {invoice.company} in {invoice.currency}.",
			reference_doctype="Sales Invoice",
			reference_name=invoice.name,
		)
		return

	make_payment_request(
		dt="Sales Invoice",
		dn=invoice.name,
		payment_gateway_account=gateway_account,
		recipient_id=invoice.get("contact_email"),
		submit_doc=True,
	)


# Desk actions on Payment Request


@frappe.whitelist()
def get_saved_cards(payment_request: str) -> list[dict]:
	"""Saved cards that can be charged for a Payment Request. Card tokens are not returned."""
	pr = get_payment_request(payment_request)
	pr.check_permission("read")
	if not is_chargeable(pr) or not utils.is_configured():
		return []

	customer_name = customers.find_customer(pr.party_type, pr.party)
	if not customer_name:
		return []

	customer = frappe.get_doc("Helcim Customer", customer_name)
	return [
		{"card": row.helcim_card_id, "label": customers.card_label(row), "is_default": row.is_default}
		for row in customer.cards
		if row.card_token
	]


@frappe.whitelist(methods=["POST"])
def charge_saved_card(payment_request: str, card: str | None = None) -> dict:
	"""Charge a saved card for a Payment Request now, without falling back to a payment link."""
	pr = get_payment_request(payment_request)
	pr.check_permission("write")
	return charge_payment_request(pr.name, card=card, fallback=False)
