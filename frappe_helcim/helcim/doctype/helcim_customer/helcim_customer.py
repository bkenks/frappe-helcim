# Copyright (c) 2026, Brian Kenkel and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from frappe_helcim import customers, utils


class HelcimCustomer(Document):
	"""Links a Frappe party to a customer in Helcim's vault, with a copy of the cards Helcim stores for them."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from frappe_helcim.helcim.doctype.helcim_customer_card.helcim_customer_card import HelcimCustomerCard

		autopay_consent_at: DF.Datetime | None
		autopay_consent_ip: DF.Data | None
		autopay_enabled: DF.Check
		cards: DF.Table[HelcimCustomerCard]
		contact_name: DF.Data | None
		customer_code: DF.Data
		email: DF.Data | None
		helcim_customer_id: DF.Data | None
		party: DF.DynamicLink | None
		party_type: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.validate_unique_party()
		if not self.helcim_customer_id:
			self.link_to_helcim()

	def validate_unique_party(self):
		if not (self.party_type and self.party):
			return
		duplicate = frappe.db.exists(
			"Helcim Customer", {"party_type": self.party_type, "party": self.party, "name": ("!=", self.name)}
		)
		if duplicate:
			frappe.throw(
				_("{0} {1} is already linked to Helcim Customer {2}.").format(
					self.party_type, self.party, duplicate
				)
			)

	def link_to_helcim(self):
		"""Created by hand from the desk: look the code up so the customer's id and cards are known."""
		found = utils.get_client().get_customer_by_code(self.customer_code)
		if not found:
			frappe.throw(_("Helcim has no customer with code {0}.").format(self.customer_code))
		self.helcim_customer_id = str(found["id"])
		self.contact_name = self.contact_name or found.get("contactName") or found.get("businessName")

	# Frappe only checks read permission before running a whitelisted document method, and these change
	# the customer's cards at Helcim, so each one checks write permission itself.

	@frappe.whitelist()
	def sync_cards(self):
		self.check_permission("write")
		customers.sync_cards(self)

	@frappe.whitelist()
	def set_default_card(self, card: str):
		self.check_permission("write")
		row = self.get_card_row(card)
		utils.get_client().set_default_card(self.helcim_customer_id, row.helcim_card_id)
		for other in self.cards:
			other.is_default = 1 if other is row else 0
		self.save()

	@frappe.whitelist()
	def remove_card(self, card: str):
		self.check_permission("write")
		row = self.get_card_row(card)
		utils.get_client().delete_card(self.helcim_customer_id, row.helcim_card_id)
		customers.sync_cards(self)

	def get_card_row(self, card: str):
		row = next((row for row in self.cards if row.helcim_card_id == str(card)), None)
		if not row:
			frappe.throw(_("This customer has no card {0}.").format(card))
		return row
