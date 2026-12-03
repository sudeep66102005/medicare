# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# Modified in standalone refactoring under GNU GPL v3.0 — see license.txt and NOTICE.md.

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import time_diff


class PractitionerSchedule(Document):
	"""Weekly practitioner schedule composed of day/time slot rules."""

	def autoname(self):
		self.name = self.schedule_name

	def validate(self):
		self._validate_slot_capacities()

	def _validate_slot_capacities(self) -> None:
		if not self.time_slots:
			return

		for slot_row in self.time_slots:
			start_t = slot_row.get("from_time")
			end_t = slot_row.get("to_time")
			slot_mins = slot_row.get("duration")
			if not (start_t and end_t and slot_mins):
				continue

			span_minutes = abs(time_diff(start_t, end_t).total_seconds()) / 60
			max_capacity = int(span_minutes / slot_mins)
			requested_cap = slot_row.get("maximum_appointments") or 0
			if requested_cap > max_capacity:
				frappe.throw(
					_("Maximum appointments cannot be more than {0} in row #{1}").format(
						max_capacity, slot_row.get("idx")
					)
				)
