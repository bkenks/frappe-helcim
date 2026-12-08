"""Helcim customers and the cards stored on them.

A Helcim Customer document links a Frappe party (or, without one, an email address) to a customer in Helcim's
vault. Helcim holds the cards; the rows kept here are a copy, refreshed by `sync_cards`.
"""

import frappe
from frappe.utils import validate_email_address

from frappe_helcim import utils
from frappe_helcim.core.client import HelcimError


def get_party(data) -> tuple[str | None, str | None]:
	"""The party behind a payment's reference document, if it has one."""
	doctype, name = data.get("reference_doctype"), data.get("reference_docname")
	if not (doctype and name):
		return None, None

	meta = frappe.get_meta(doctype)
	if meta.has_field("party_type") and meta.has_field("party"):
		party_type, party = frappe.db.get_value(doctype, name, ["party_type", "party"]) or (None, None)
		if party_type and party:
			return party_type, party

	if meta.has_field("customer"):
		customer = frappe.db.get_value(doctype, name, "customer")
		if customer:
			return "Customer", customer

	return None, None


def get_email(data) -> str | None:
	return validate_email_address(data.get("payer_email") or "") or None


def can_identify(data) -> bool:
	"""A card can only be saved for a payer who can be recognised next time."""
	return bool(get_party(data)[1] or get_email(data))


def find_customer(
	party_type: str | None = None, party: str | None = None, email: str | None = None
) -> str | None:
	"""Name of the Helcim Customer for a party, or for an email address that has no party."""
	if party_type and party:
		return frappe.db.get_value("Helcim Customer", {"party_type": party_type, "party": party})
	if email:
		return frappe.db.get_value("Helcim Customer", {"email": email, "party": ("is", "not set")})
	return None


def find_customer_for(data):
	party_type, party = get_party(data)
	name = find_customer(party_type, party, None if party else get_email(data))
	return frappe.get_doc("Helcim Customer", name) if name else None


def get_or_create_customer(data, client=None):
	"""Return the payer's Helcim Customer, creating it in Helcim on first use."""
	existing = find_customer_for(data)
	if existing:
		return existing

	party_type, party = get_party(data)
	contact_name = data.get("payer_name") or party or get_email(data)
	created = (client or utils.get_client()).create_customer({"contactName": str(contact_name)[:140]})

	customer = frappe.get_doc(
		{
			"doctype": "Helcim Customer",
			"customer_code": created["customerCode"],
			"helcim_customer_id": str(created["id"]),
			"party_type": party_type,
			"party": party,
			"contact_name": contact_name,
			"email": get_email(data),
		}
	)
	customer.insert(ignore_permissions=True)
	return customer


def sync_cards(customer, client=None, default_token: str | None = None):
	"""Replace the customer's card rows with what Helcim holds, and save.

	Helcim's card list does not say which card is the default, so that is tracked here: `default_token` if
	given, else the previous default, else the only card.
	"""
	cards = (client or utils.get_client()).get_customer_cards(customer.helcim_customer_id)

	default_token = default_token or next((row.card_token for row in customer.cards if row.is_default), None)
	customer.set("cards", [])
	for card in cards:
		customer.append(
			"cards",
			{
				"helcim_card_id": str(card.get("id") or ""),
				"card_token": card.get("cardToken"),
				"card_f6l4": str(card.get("cardF6L4") or ""),
				"card_expiry": str(card.get("cardExpiry") or ""),
				"card_holder_name": card.get("cardHolderName"),
				"is_default": 0,
			},
		)

	default = next((row for row in customer.cards if default_token and row.card_token == default_token), None)
	if not default and len(customer.cards) == 1:
		default = customer.cards[0]
	if default:
		default.is_default = 1

	customer.save(ignore_permissions=True)
	return customer


def enable_autopay(
	customer_name: str, card_token: str | None, consent_at=None, consent_ip: str | None = None
):
	"""Record the customer's consent to automatic charges and make the card they just used the default."""
	customer = frappe.get_doc("Helcim Customer", customer_name)
	customer.autopay_enabled = 1
	customer.autopay_consent_at = consent_at
	customer.autopay_consent_ip = consent_ip
	try:
		sync_cards(customer, default_token=card_token)
	except HelcimError:
		# Keep the consent; the cards can be synced from the form later.
		customer.save(ignore_permissions=True)
		frappe.log_error(title="Helcim cards could not be synced")
	return customer


def get_default_card(customer):
	return next((row for row in customer.cards if row.is_default and row.card_token), None)


def get_card(customer, helcim_card_id: str | int):
	return next(
		(row for row in customer.cards if row.helcim_card_id == str(helcim_card_id) and row.card_token), None
	)


def card_label(row) -> str:
	number = row.card_f6l4 or ""
	label = f"•••• {number[-4:]}" if number else row.helcim_card_id
	if row.card_expiry and len(row.card_expiry) == 4:
		label += f" ({row.card_expiry[:2]}/{row.card_expiry[2:]})"
	return label
