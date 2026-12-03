"""Slot availability calculation, holiday/leave checks, and unavailability conflict detection.

Derived from Marley Health (GPL-3.0). See license.txt and NOTICE.md.
"""

import datetime

import frappe
from frappe import _
from frappe.utils import get_link_to_form, getdate

from erpnext.setup.doctype.employee.employee import is_holiday


def ensure_employee_available(target_date: datetime.date, practitioner_doc) -> None:
	"""Verifies the practitioner's linked employee is not on holiday or approved leave."""
	employee_id = practitioner_doc.get_employee()
	if not employee_id:
		return

	if is_holiday(employee_id, target_date):
		frappe.throw(_(f"{target_date} is a holiday"), title=_("Not Available"))

	if "hrms" not in frappe.get_installed_apps():
		return

	leave_rows = frappe.db.sql(
		"""select half_day from `tabLeave Application`
		where employee = %s and %s between from_date and to_date
		and docstatus = 1""",
		(employee_id, target_date),
		as_dict=True,
	)
	if not leave_rows:
		return

	if leave_rows[0].half_day:
		frappe.throw(
			_("{0} is on a Half day Leave on {1}").format(practitioner_doc.name, target_date),
			title=_("Not Available"),
		)
	frappe.throw(
		_("{0} is on Leave on {1}").format(practitioner_doc.name, target_date),
		title=_("Not Available"),
	)


def validate_schedule_assignment(schedule_entry, practitioner_name: str) -> None:
	"""Ensures a practitioner schedule entry has both a schedule and a service unit."""
	if not schedule_entry.schedule:
		frappe.throw(
			_("Practitioner {0} does not have a Practitioner Schedule assigned.").format(
				get_link_to_form("Healthcare Practitioner", practitioner_name)
			),
			title=_("Practitioner Schedule Not Found"),
		)

	if not schedule_entry.service_unit:
		frappe.throw(
			_(
				"Practitioner {0} does not have a Service Unit set against the Practitioner Schedule {1}."
			).format(
				get_link_to_form("Healthcare Practitioner", practitioner_name),
				frappe.bold(schedule_entry.schedule),
			),
			title=_("Service Unit Not Found"),
		)


def fetch_unavailability_blocks(
	target_date,
	practitioner: str | None = None,
	department: str | None = None,
	service_unit: str | None = None,
) -> list[dict]:
	"""Returns submitted Unavailable blocks matching any of the provided scopes on `target_date`."""
	scopes = (practitioner, department, service_unit)
	normalized_date = getdate(target_date)

	return frappe.get_all(
		"Practitioner Availability",
		fields=[
			"name",
			"start_date as appointment_date",
			"start_time as appointment_time",
			"duration",
			"type",
		],
		filters={
			"type": "Unavailable",
			"docstatus": 1,
			"start_date": ("<=", normalized_date),
			"end_date": (">=", normalized_date),
			"scope": ["in", scopes],
		},
		order_by="start_time",
	)


def collect_schedule_slots(practitioner_doc, target_date: datetime.date) -> list[dict]:
	"""Collects available slots from a practitioner's assigned Practitioner Schedules."""
	slot_groups: list[dict] = []
	weekday_name = target_date.strftime("%A")
	practitioner_name = practitioner_doc.name

	for entry in practitioner_doc.practitioner_schedules:
		validate_schedule_assignment(entry, practitioner_name)
		schedule_doc = frappe.get_doc("Practitioner Schedule", entry.schedule)
		if not schedule_doc or schedule_doc.disabled:
			continue

		matching_slots = [slot for slot in schedule_doc.time_slots if slot.day == weekday_name]
		if not matching_slots:
			continue

		allow_overlap = 0
		unit_capacity = 0
		query_filters: dict = {
			"practitioner": practitioner_name,
			"service_unit": entry.service_unit,
			"appointment_date": target_date,
			"status": ["not in", ["Cancelled"]],
		}

		if entry.service_unit:
			allow_overlap, unit_capacity = frappe.get_value(
				"Healthcare Service Unit",
				entry.service_unit,
				["overlap_appointments", "service_unit_capacity"],
			)
			if not allow_overlap:
				query_filters.pop("practitioner")
		else:
			query_filters.pop("service_unit")

		bookings = frappe.get_all(
			"Patient Appointment",
			filters=query_filters,
			fields=["name", "appointment_time", "duration", "status", "appointment_date"],
		)
		bookings.extend(
			fetch_unavailability_blocks(
				target_date, practitioner_name, practitioner_doc.department, entry.service_unit
			)
		)

		slot_groups.append(
			{
				"slot_name": entry.schedule,
				"service_unit": entry.service_unit,
				"avail_slot": matching_slots,
				"appointments": bookings,
				"allow_overlap": allow_overlap,
				"service_unit_capacity": unit_capacity,
				"tele_conf": schedule_doc.allow_video_conferencing,
			}
		)

	return slot_groups


def expand_availability_block_slots(
	availability_name: str,
	appointment_type: str | None,
	target_date: datetime.date,
	practitioner_doc,
) -> dict | None:
	"""Expands a single Practitioner Availability document into discrete appointment slots."""
	slot_duration = frappe.db.get_value("Appointment Type", appointment_type, "default_duration")
	block = frappe.get_doc("Practitioner Availability", availability_name)

	allow_overlap = 0
	unit_capacity = 0
	if block.service_unit:
		allow_overlap, unit_capacity = frappe.db.get_value(
			"Healthcare Service Unit",
			block.service_unit,
			["overlap_appointments", "service_unit_capacity"],
		)

	weekday_key = target_date.strftime("%A").lower()
	if block.repeat == "Weekly" and not getattr(block, weekday_key, 0):
		return {}
	if block.repeat == "Monthly" and getdate(target_date).day != block.start_date.day:
		return {}
	if block.repeat == "Never" and not (block.start_date <= getdate(target_date) <= block.end_date):
		return {}

	start_t = (datetime.datetime.combine(target_date, datetime.time()) + block.start_time).time()
	end_t = (datetime.datetime.combine(target_date, datetime.time()) + block.end_time).time()

	cursor = datetime.datetime.combine(target_date, start_t)
	end_dt = datetime.datetime.combine(target_date, end_t)
	generated_slots: list[dict] = []

	while cursor + datetime.timedelta(minutes=slot_duration) <= end_dt:
		slot_end = cursor + datetime.timedelta(minutes=slot_duration)
		generated_slots.append(
			{
				"from_time": cursor.time().strftime("%H:%M:%S"),
				"to_time": slot_end.time().strftime("%H:%M:%S"),
			}
		)
		cursor = slot_end

	if not generated_slots:
		return None

	bookings = frappe.get_all(
		"Patient Appointment",
		filters={
			"practitioner": practitioner_doc.name,
			"appointment_date": target_date,
			"status": ["not in", ["Cancelled"]],
		},
		fields=["name", "appointment_time", "duration", "status", "appointment_date"],
	)
	bookings.extend(
		fetch_unavailability_blocks(target_date, practitioner_doc.name, practitioner_doc.department)
	)

	return {
		"slot_name": "Practitioner Availability",
		"display": block.display,
		"service_unit": block.service_unit or None,
		"avail_slot": generated_slots,
		"appointments": bookings,
		"allow_overlap": allow_overlap or 0,
		"service_unit_capacity": unit_capacity or 0,
		"tele_conf": 0,
	}


def collect_availability_block_slots(
	practitioner_doc, target_date: datetime.date, appointment_type: str | None
) -> list[dict]:
	"""Collects expanded slots from all active Practitioner Availability records on `target_date`."""
	block_names = frappe.db.get_all(
		"Practitioner Availability",
		filters={
			"type": "Available",
			"scope": practitioner_doc.name,
			"status": "Active",
			"start_date": ["<=", target_date],
			"end_date": [">=", target_date],
			"docstatus": 1,
		},
		pluck="name",
	)
	if not block_names:
		return []

	groups: list[dict] = []
	for name in block_names:
		expanded = expand_availability_block_slots(name, appointment_type, target_date, practitioner_doc)
		if expanded:
			groups.append(expanded)
	return groups
