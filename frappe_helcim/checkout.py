"""Hosted checkout through HelcimPay.js.

Each payment is tracked by an Integration Request whose name doubles as the checkout link token:

- Queued: created, not paid yet
- Authorized: Helcim has taken the payment, the reference document has not been updated yet
- Completed: the reference document has been told (`on_payment_authorized`)
- Failed: a saved-card charge was refused
"""

import json
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, flt, now_datetime

from frappe_helcim import customers, utils
from frappe_helcim.core import verify
from frappe_helcim.core.client import HelcimError, HelcimUnknownOutcome
from frappe_helcim.core.verify import TransactionMismatch

SECRET_TTL = 60 * 60  # Helcim's checkout and secret tokens are valid for 60 minutes
SETTLED = ("Authorized", "Completed")


def create_request(details: dict, description: str = utils.CHECKOUT):
	"""Insert the Integration Request that tracks one payment. Does not commit."""
	return frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_request_service": utils.SERVICE,
			"request_description": description,
			"status": "Queued",
			"reference_doctype": details.get("reference_doctype"),
			"reference_docname": details.get("reference_docname"),
			"data": frappe.as_json(details),
		}
	).insert(ignore_permissions=True)


def get_checkout_request(token: str | None, for_update: bool = False):
	filters = {
		"name": token,
		"integration_request_service": utils.SERVICE,
		"request_description": utils.CHECKOUT,
	}
	if not token or not isinstance(token, str) or not frappe.db.exists("Integration Request", filters):
		frappe.throw(_("This payment link is not valid."), frappe.DoesNotExistError)

	request = frappe.get_doc("Integration Request", token, for_update=for_update)
	if request.status == "Cancelled":
		frappe.throw(_("This payment link has expired."))
	return request


def get_reference_doc(data):
	if data.get("reference_doctype") and data.get("reference_docname"):
		return frappe.get_doc(data.reference_doctype, data.reference_docname)
	return None


def is_settled(request, data) -> bool:
	"""Whether this payment has already been taken, through this request or another one."""
	if request.status in SETTLED:
		return True

	reference = get_reference_doc(data)
	if reference:
		if reference.docstatus == 2:
			frappe.throw(_("This payment request has been cancelled."))
		if reference.get("status") == "Paid":
			return True

	return bool(
		frappe.db.exists(
			"Integration Request",
			{
				"integration_request_service": utils.SERVICE,
				"reference_doctype": data.get("reference_doctype"),
				"reference_docname": data.get("reference_docname"),
				"status": ("in", SETTLED),
				"name": ("!=", request.name),
			},
		)
	)


def find_existing_payment(client, data) -> dict | None:
	"""Ask Helcim for an approved purchase on this invoice number that is not recorded here yet."""
	number = utils.invoice_number(data)
	transactions = client.list_card_transactions(invoice_number=number)

	candidate_ids = [verify.transaction_id(t) for t in transactions if isinstance(t, dict)]
	candidate_ids = [candidate_id for candidate_id in candidate_ids if candidate_id]
	recorded = set()
	if candidate_ids:
		recorded = set(
			frappe.get_all(
				"Integration Request",
				filters={"integration_request_service": utils.SERVICE, "request_id": ("in", candidate_ids)},
				pluck="request_id",
			)
		)

	return verify.find_approved_purchase(
		transactions, data.get("amount"), data.get("currency"), number, exclude_ids=recorded
	)


def can_save_card(data) -> bool:
	return bool(utils.get_settings().allow_card_saving and customers.can_identify(data))


def success_url(data, redirect_to: str | None = None) -> str:
	"""The payments app's success page, which shows the reference document's own success message."""
	params = {"doctype": data.get("reference_doctype"), "docname": data.get("reference_docname")}
	redirect_to = redirect_to or data.get("redirect_to")
	if redirect_to:
		params["redirect_to"] = redirect_to
	if data.get("redirect_message"):
		params["redirect_message"] = data.get("redirect_message")
	return "/payment-success?" + urlencode(params)


# Guest checkout: buyers pay from an emailed link without a site account.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=30, seconds=60 * 60)
def start_checkout(token: str, save_card: int = 0):
	"""Open a HelcimPay.js session for a payment link and return its checkout token."""
	request = get_checkout_request(token, for_update=True)
	data = utils.get_data(request)

	if is_settled(request, data):
		return {"status": "Completed", "redirect_to": success_url(data)}

	client = utils.get_client()
	try:
		# The customer may have paid already and closed the tab before the browser reported back.
		existing = find_existing_payment(client, data)
		if existing:
			return finalize(request.name, transaction=existing)

		save_card = bool(cint(save_card)) and can_save_card(data)
		is_payer = frappe.session.user != "Guest" and frappe.session.user == data.get("payer_email")
		customer = None
		if save_card:
			customer = customers.get_or_create_customer(data, client)
		elif is_payer:
			customer = customers.find_customer_for(data)

		payload = build_checkout_payload(
			client, data, customer, show_saved_cards=is_payer, set_default=save_card
		)
		try:
			response = client.initialize_checkout(payload)
		except HelcimUnknownOutcome:
			raise
		except HelcimError:
			# Helcim refuses an existing invoice that belongs to a different customer. Paying matters
			# more than saving the card, so fall back to a guest checkout.
			if not (customer and "invoiceNumber" in payload):
				raise
			customer, save_card = None, False
			response = client.initialize_checkout(build_checkout_payload(client, data))
	except HelcimError:
		frappe.log_error(title="Helcim checkout could not be started")
		frappe.db.commit()  # nosemgrep -- keep the error log; the throw below rolls back
		frappe.throw(_("The payment could not be started. Please try again in a few minutes."))

	checkout_token = response["checkoutToken"]
	frappe.cache.set_value(_secret_key(checkout_token), response["secretToken"], expires_in_sec=SECRET_TTL)

	changes = {
		"checkout_token": checkout_token,
		"save_card": cint(save_card),
		"helcim_customer": customer.name if customer else None,
	}
	if save_card:
		changes.update(consent_at=str(now_datetime()), consent_ip=getattr(frappe.local, "request_ip", None))
	utils.set_data(request, **changes)

	return {"status": "Ready", "checkout_token": checkout_token}


def build_checkout_payload(
	client, data, customer=None, show_saved_cards: bool = False, set_default: bool = False
) -> dict:
	amount = flt(data.get("amount"), 2)
	payload = {
		"paymentType": "purchase",
		"amount": amount,
		"currency": data.get("currency"),
		"confirmationScreen": False,
	}
	payload.update(invoice_fields(client, data, amount, key="invoiceRequest"))

	if customer:
		# With a customer code, Helcim stores the card used on that customer.
		payload["customerCode"] = customer.name
		payload["setAsDefaultPaymentMethod"] = 1 if set_default else 0
		# Anyone holding the link can open this page, so saved cards are offered only to the signed-in payer.
		payload["hideExistingPaymentDetails"] = 0 if show_saved_cards else 1

	return payload


def invoice_fields(client, data, amount: float, key: str) -> dict:
	"""Link the payment to Helcim's invoice for this number, or have Helcim create it.

	`key` is the name of the "new invoice" object: `invoiceRequest` for HelcimPay.js, `invoice` for the
	Payment API. Helcim requires a new invoice's line items to add up to the payment amount.
	"""
	number = utils.invoice_number(data)
	if client.get_invoices(number):
		return {"invoiceNumber": number}

	description = data.get("description") or data.get("title") or number
	return {
		key: {
			"invoiceNumber": number,
			"lineItems": [
				{"description": str(description)[:140], "quantity": 1, "price": amount, "total": amount}
			],
		}
	}


# Guest checkout: buyers pay from an emailed link without a site account.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=30, seconds=60 * 60)
def confirm_payment(token: str, event_message: str | dict):
	"""Called by the checkout page with the HelcimPay.js SUCCESS message.

	Nothing in the message is trusted beyond the transaction id: the transaction is fetched again from
	Helcim and must be an approved purchase for this request's exact amount, currency and invoice number.
	"""
	request = get_checkout_request(token)
	data = utils.get_data(request)

	try:
		response_data, response_hash = verify.parse_event_message(event_message)
	except ValueError:
		frappe.throw(_("The payment response could not be read."))

	secret = (
		frappe.cache.get_value(_secret_key(data.get("checkout_token")))
		if data.get("checkout_token")
		else None
	)
	if secret and not verify.verify_response_hash(response_data, response_hash, secret):
		frappe.throw(_("The payment response could not be verified."))

	transaction_id = verify.transaction_id(response_data)
	if not transaction_id.isdigit():
		frappe.throw(_("The payment response could not be read."))

	try:
		return finalize(request.name, transaction_id=transaction_id)
	except TransactionMismatch as exc:
		frappe.db.rollback()
		frappe.log_error(title="Helcim payment did not match the request", message=f"{request.name}: {exc}")
		frappe.db.commit()  # nosemgrep -- keep the error log; the throw below rolls back
		frappe.throw(
			_("This payment could not be matched to your request. Please contact us before paying again.")
		)
	except HelcimError:
		# Helcim took the payment but could not be reached to confirm it. Reconciliation settles it.
		frappe.db.rollback()
		frappe.log_error(title="Helcim payment could not be confirmed yet")
		return {
			"status": "Pending",
			"message": _("Your payment was received and is being confirmed. You do not need to pay again."),
		}


def finalize(request_name: str, transaction_id: str | None = None, transaction: dict | None = None) -> dict:
	"""Record an approved Helcim transaction against a request and settle it.

	The single path by which a payment is accepted: checkout, saved-card charges and reconciliation all end
	here. Pass `transaction` only when it came straight from the Helcim API; otherwise pass `transaction_id`
	and it is fetched. Raises `TransactionMismatch` or `HelcimError`. Commits.
	"""
	request = frappe.get_doc("Integration Request", request_name, for_update=True)
	data = utils.get_data(request)

	if request.status not in SETTLED:
		if transaction is None:
			transaction = utils.get_client().get_card_transaction(transaction_id)

		verify.match_transaction(
			transaction, data.get("amount"), data.get("currency"), utils.invoice_number(data)
		)

		recorded_id = verify.transaction_id(transaction)
		if not recorded_id:
			raise TransactionMismatch("Transaction has no id")
		if frappe.db.exists(
			"Integration Request",
			{
				"integration_request_service": utils.SERVICE,
				"request_id": recorded_id,
				"name": ("!=", request.name),
			},
		):
			raise TransactionMismatch(f"Transaction {recorded_id} is already recorded on another request")

		request.db_set(
			{"status": "Authorized", "request_id": recorded_id, "output": frappe.as_json(transaction)}
		)
		# From here Helcim holds the customer's money, so the record must survive whatever happens next.
		frappe.db.commit()  # nosemgrep

	return settle(request_name)


def settle(request_name: str) -> dict:
	"""Tell the reference document about an Authorized payment. Safe to call repeatedly. Commits."""
	request = frappe.get_doc("Integration Request", request_name, for_update=True)
	data = utils.get_data(request)

	if request.status == "Authorized":
		try:
			redirect_to = notify_reference(data)
			request.db_set("status", "Completed")
			if redirect_to:
				data = utils.set_data(request, redirect_to=redirect_to)
			frappe.db.commit()  # nosemgrep
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="Helcim payment could not be applied",
				reference_doctype="Integration Request",
				reference_name=request_name,
			)
			frappe.db.commit()  # nosemgrep
			return {
				"status": "Authorized",
				"message": _(
					"Your payment was received and is being processed. You do not need to pay again."
				),
			}

		save_card_after_payment(request, data)

	if request.status not in SETTLED:
		return {"status": request.status}

	return {"status": "Completed", "redirect_to": success_url(data)}


def notify_reference(data):
	"""Run the gateway callback. ERPNext's Payment Request books the Payment Entry here."""
	reference = get_reference_doc(data)
	if reference:
		return reference.run_method("on_payment_authorized", "Completed")
	return None


def save_card_after_payment(request, data) -> None:
	"""If the customer opted in at checkout, record their consent and the card they paid with."""
	if not (data.get("save_card") and data.get("helcim_customer")):
		return

	try:
		transaction = json.loads(request.output or "{}")
		customers.enable_autopay(
			data.helcim_customer,
			card_token=transaction.get("cardToken"),
			consent_at=data.get("consent_at"),
			consent_ip=data.get("consent_ip"),
		)
		frappe.db.commit()  # nosemgrep
	except Exception:
		# The payment itself is settled; a card that failed to save must not undo that.
		frappe.db.rollback()
		frappe.log_error(title="Helcim card could not be saved after payment")
		frappe.db.commit()  # nosemgrep


def _secret_key(checkout_token: str) -> str:
	return f"helcim_checkout_secret:{checkout_token}"
