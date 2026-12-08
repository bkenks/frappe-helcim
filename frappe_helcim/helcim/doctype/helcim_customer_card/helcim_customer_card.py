# Copyright (c) 2026, Brian Kenkel and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class HelcimCustomerCard(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		card_expiry: DF.Data | None
		card_f6l4: DF.Data | None
		card_holder_name: DF.Data | None
		card_token: DF.Data | None
		helcim_card_id: DF.Data | None
		is_default: DF.Check
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	pass
