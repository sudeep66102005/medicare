# Copyright (c) 2015, ESS LLP and contributors
# Modified in refactoring under GNU GPL v3.0 — see license.txt and NOTICE.md.

import datetime
import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.utils import (
	add_to_date,
	flt,
	format_date,
	get_datetime,
	get_link_to_form,
	get_time,
	getdate,
)

from healthcare.healthcare.api.patient_portal import update_payment_record
from healthcare.healthcare.doctype.fee_validity.fee_validity import (
	cancel_fee_validity,
	find_fee_validity,
	manage_fee_validity,
	query_fee_validity,
	validate_fee_validity_cancellation,
	validate_visit_access,
)
from healthcare.healthcare.doctype.patient_insurance_coverage.patient_insurance_coverage import (
	make_insurance_coverage as generate_insurance_coverage,
)
from healthcare.healthcare.scheduling.billing import (
	build_appointment_invoice_item,
	find_linked_sales_invoice,
	issue_appointment_sales_invoice,
	try_cancel_sales_invoice,
)
from healthcare.healthcare.scheduling.notifications import (
	dispatch_booking_confirmation,
	render_and_send_sms,
)
from healthcare.healthcare.scheduling.slots import (
	collect_availability_block_slots,
	collect_schedule_slots,
	ensure_employee_available,
	expand_availability_block_slots,
	fetch_unavailability_blocks,
	validate_schedule_assignment,
)
from healthcare.healthcare.utils import get_appointment_billing_item_and_rate


class MaximumCapacityError(frappe.ValidationError):
	pass


class OverlapError(frappe.ValidationError):
	pass


class PatientAppointment(Document):
	"""Outpatient/inpatient appointment document with overlap, availability, and queue rules."""

	def validate(self):
		self.validate_overlaps()
		self.validate_based_on_appointments_for()
		self.validate_service_unit()
		self.set_appointment_datetime()
		self.validate_practitioner_unavailability()
		self.validate_customer_created()
		self.set_status()
		self.set_title()
		self.update_event()
		self.set_position_in_queue()

	def on_update(self):
		if (
			not frappe.db.get_single_value("Healthcare Settings", "show_payment_popup")
			or not self.practitioner
		):
			update_fee_validity(self)

		previous = self.get_doc_before_save()
		if previous and previous.insurance_policy != self.insurance_policy:
			self.make_insurance_coverage()

	def on_payment_authorized(self, payment_status):
		if payment_status in ("Authorized", "Completed"):
			update_payment_record("Patient Appointment", self.name)

	def after_insert(self):
		self.update_prescription_details()
		self.set_payment_details()
		send_confirmation_msg(self)
		self.insert_calendar_event()

		if self.insurance_policy and self.appointment_type and not find_fee_validity(self):
			if frappe.db.get_single_value("Healthcare Settings", "show_payment_popup"):
				frappe.msgprint(
					_(
						"Insurance Coverage not created!<br>Not supported as <b>Automate Appointment Invoicing</b> enabled"
					),
					alert=True,
					indicator="warning",
				)
			else:
				self.make_insurance_coverage()

		if self.service_request:
			frappe.db.set_value(
				"Service Request", self.service_request, "status", "completed-Request Status"
			)

	def make_insurance_coverage(self):
		billing = get_appointment_billing_item_and_rate(self)
		coverage = generate_insurance_coverage(
			patient=self.patient,
			policy=self.insurance_policy,
			company=self.company,
			template_dt="Appointment Type",
			template_dn=self.appointment_type,
			item_code=billing.get("service_item"),
			qty=1,
			rate=billing.get("practitioner_charge"),
		)
		if coverage and coverage.get("coverage"):
			self.db_set(
				{
					"insurance_coverage": coverage.get("coverage"),
					"coverage_status": coverage.get("coverage_status"),
				}
			)

	def set_title(self):
		patient_label = self.patient_name or self.patient
		if self.practitioner:
			practitioner_label = self.practitioner_name or self.practitioner
			self.title = _("{0} with {1}").format(patient_label, practitioner_label)
		else:
			target_value = self.get(frappe.scrub(self.appointment_for))
			self.title = _("{0} at {1}").format(patient_label, target_value)

	def set_status(self):
		today = getdate()
		appt_date = getdate(self.appointment_date)

		if self.status in ("Checked In", "Checked Out", "Closed", "Cancelled", "No Show"):
			return

		if appt_date == today:
			if self.status not in ("Open", "Confirmed"):
				self.status = "Open"
		elif appt_date > today:
			if self.status not in ("Scheduled", "Confirmed"):
				self.status = "Scheduled"
		else:
			self.status = "No Show"

	def validate_overlaps(self):
		if self.appointment_based_on_check_in:
			if frappe.db.exists(
				{
					"doctype": "Patient Appointment",
					"patient": self.patient,
					"appointment_date": self.appointment_date,
					"appointment_time": self.appointment_time,
					"appointment_for": self.appointment_for,
					"appointment_based_on_check_in": True,
					"name": ["!=", self.name],
				}
			):
				frappe.throw(
					_("Patient already has an appointment booked for the same day!"), OverlapError
				)
			return

		if not self.practitioner:
			return

		conflicts = self.get_overlapping_appointments()
		if not conflicts:
			return

		if self.service_unit:
			allow_overlap, capacity = frappe.get_cached_value(
				"Healthcare Service Unit",
				self.service_unit,
				["overlap_appointments", "service_unit_capacity"],
			)
			if allow_overlap:
				unit_conflicts = [
					appt
					for appt in conflicts
					if appt["service_unit"] == self.service_unit and appt["patient"] != self.patient
				]
				if len(unit_conflicts) >= (capacity or 1):
					frappe.throw(
						_("Not allowed, {} cannot exceed maximum capacity {}").format(
							frappe.bold(self.service_unit), frappe.bold(capacity or 1)
						),
						MaximumCapacityError,
					)
				conflicts = [appt for appt in conflicts if appt not in unit_conflicts]

		if conflicts:
			conflict_names = ", ".join(appt["name"] for appt in conflicts)
			frappe.throw(
				_("Not allowed, cannot overlap appointment {}").format(frappe.bold(conflict_names)),
				OverlapError,
			)

	def get_overlapping_appointments(self):
		if self.appointment_time is None:
			return []
		start = self.get_appointment_start(self.appointment_time)
		end = start + datetime.timedelta(minutes=flt(self.duration))
		return [
			appt
			for appt in self.get_same_day_appointments()
			if self.is_overlapping(appt, start, end)
		]

	def get_same_day_appointments(self):
		appt_table = frappe.qb.DocType("Patient Appointment")
		actor_filter = (appt_table.practitioner == self.practitioner) | (
			appt_table.patient == self.patient
		)
		if self.service_unit and not frappe.get_cached_value(
			"Healthcare Service Unit", self.service_unit, "overlap_appointments"
		):
			actor_filter |= appt_table.service_unit == self.service_unit

		return (
			frappe.qb.from_(appt_table)
			.select(
				appt_table.name,
				appt_table.practitioner,
				appt_table.patient,
				appt_table.appointment_time,
				appt_table.duration,
				appt_table.service_unit,
			)
			.where(
				(appt_table.appointment_date == self.appointment_date)
				& (appt_table.name != (self.name or ""))
				& appt_table.status.notin(["Closed", "Cancelled"])
				& appt_table.appointment_time.isnotnull()
				& actor_filter
			)
		).run(as_dict=True)

	def is_overlapping(self, appointment, start, end):
		other_start = self.get_appointment_start(appointment.appointment_time)
		other_end = other_start + datetime.timedelta(minutes=flt(appointment.duration))
		return other_start == start or (other_start < end and other_end > start)

	def get_appointment_start(self, appointment_time):
		return datetime.datetime.combine(
			getdate(self.appointment_date), get_time(appointment_time)
		)

	def validate_based_on_appointments_for(self):
		if not self.appointment_for:
			return

		target_field = frappe.scrub(self.appointment_for)
		if not self.get(target_field):
			frappe.throw(
				_("Please enter {}").format(frappe.bold(self.appointment_for)),
				frappe.MandatoryError,
			)

		if self.appointment_for == "Practitioner":
			return

		existing_name = frappe.db.exists(
			"Patient Appointment",
			{
				"patient": self.patient,
				"status": ["!=", "Cancelled"],
				target_field: self.get(target_field),
				"appointment_date": self.appointment_date,
				"name": ["!=", self.name],
			},
		)
		if existing_name:
			frappe.throw(
				_("Patient already has an appointment {} booked for {} on {}").format(
					get_link_to_form("Patient Appointment", existing_name),
					frappe.bold(self.get(target_field)),
					frappe.bold(format_date(self.appointment_date)),
				),
				frappe.DuplicateEntryError,
			)

		if not self.appointment_based_on_check_in:
			self.appointment_based_on_check_in = True

	def validate_service_unit(self):
		if not (self.inpatient_record and self.service_unit):
			return

		from healthcare.healthcare.doctype.inpatient_medication_entry.inpatient_medication_entry import (
			get_current_healthcare_service_unit,
		)

		requires_occupancy = frappe.db.get_value(
			"Healthcare Service Unit", self.service_unit, "inpatient_occupancy"
		)
		admitted_unit = get_current_healthcare_service_unit(self.inpatient_record)
		if requires_occupancy and admitted_unit != self.service_unit:
			msg = (
				_("Patient {0} is not admitted in the service unit {1}").format(
					frappe.bold(self.patient), frappe.bold(self.service_unit)
				)
				+ "<br>"
				+ _(
					"Appointment for service units with Inpatient Occupancy can only be created against the unit where patient is admitted."
				)
			)
			frappe.throw(msg, title=_("Invalid Healthcare Service Unit"))

	def validate_practitioner_unavailability(self):
		scopes = [self.practitioner, self.department, self.service_unit]
		if self.appointment_datetime:
			start_dt = get_datetime(self.appointment_datetime)
		else:
			if not (self.appointment_date and self.appointment_time):
				frappe.throw(_("Appointment Date and Time are required."))
			start_dt = get_datetime(f"{self.appointment_date} {self.appointment_time}")

		end_dt = (
			get_datetime(self.appointment_end_datetime)
			if self.appointment_end_datetime
			else add_to_date(start_dt, minutes=int(self.duration) or 0)
		)
		if end_dt <= start_dt:
			frappe.throw(_("Appointment end must be after start."))

		blocks = frappe.get_all(
			"Practitioner Availability",
			fields=["name", "start_date", "end_date", "start_time", "end_time"],
			filters={"type": "Unavailable", "docstatus": ("!=", 2), "scope": ["in", scopes]},
			order_by="start_date asc, start_time asc",
		)

		conflicting_blocks = []
		for row in blocks:
			overlap_start = max(getdate(start_dt), getdate(row.start_date))
			overlap_end = min(getdate(end_dt), getdate(row.end_date))
			if overlap_start <= overlap_end:
				if get_time(start_dt) < get_time(row.end_time) and get_time(row.start_time) < get_time(end_dt):
					conflicting_blocks.append(row["name"])

		if conflicting_blocks:
			labels = ", ".join(frappe.bold(name) for name in conflicting_blocks)
			frappe.throw(
				_(f"This Appointment conflicts with Practitioner Availability of type 'Unavailable': {labels}.")
			)

	def set_appointment_datetime(self):
		self.appointment_datetime = f"{self.appointment_date} {self.appointment_time or '00:00:00'}"
		end_dt = datetime.datetime.combine(
			getdate(self.appointment_date), get_time(self.appointment_time or "00:00:00")
		) + datetime.timedelta(minutes=flt(self.duration or 0))
		self.appointment_end_datetime = end_dt.strftime("%Y-%m-%d %H:%M:%S")

	def set_payment_details(self):
		if not frappe.db.get_single_value("Healthcare Settings", "show_payment_popup"):
			return
		billing = get_appointment_billing_item_and_rate(self)
		self.db_set("billing_item", billing.get("service_item"))
		if not self.paid_amount:
			self.db_set("paid_amount", billing.get("practitioner_charge"))

	def validate_customer_created(self):
		if not frappe.db.get_single_value("Healthcare Settings", "show_payment_popup"):
			return
		if not frappe.db.get_value("Patient", self.patient, "customer"):
			msg = _("Please set a Customer linked to the Patient")
			msg += f" <b><a href='/app/Form/Patient/{self.patient}'>{self.patient}</a></b>"
			frappe.throw(msg, title=_("Customer Not Found"))

	def update_prescription_details(self):
		if not self.procedure_prescription:
			return
		frappe.db.set_value(
			"Procedure Prescription", self.procedure_prescription, "appointment_booked", 1
		)
		if self.procedure_template:
			notes = frappe.db.get_value(
				"Procedure Prescription", self.procedure_prescription, "comments"
			)
			if notes:
				frappe.db.set_value("Patient Appointment", self.name, "notes", notes)

	def insert_calendar_event(self):
		if not self.practitioner:
			return

		starts_on = datetime.datetime.combine(
			getdate(self.appointment_date), get_time(self.appointment_time or "00:00")
		)
		ends_on = starts_on + datetime.timedelta(minutes=flt(self.duration))
		google_cal = frappe.db.get_value(
			"Healthcare Practitioner", self.practitioner, "google_calendar"
		) or frappe.db.get_single_value("Healthcare Settings", "default_google_calendar")

		color = (
			frappe.db.get_value("Appointment Type", self.appointment_type, "color")
			if self.appointment_type
			else ""
		)

		use_conferencing = 1 if (self.add_video_conferencing and google_cal) else 0
		event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": f"{self.title} - {self.company}",
				"event_type": "Private",
				"color": color,
				"send_reminder": 1,
				"starts_on": starts_on,
				"ends_on": ends_on,
				"status": "Open",
				"all_day": 0,
				"sync_with_google_calendar": use_conferencing,
				"add_video_conferencing": use_conferencing,
				"google_calendar": google_cal,
				"description": f"{self.title} - {self.company}",
				"pulled_from_google_calendar": 0,
				"event_participants": [
					{"reference_doctype": "Healthcare Practitioner", "reference_docname": self.practitioner},
					{"reference_doctype": "Patient", "reference_docname": self.patient},
				],
			}
		)
		event.insert(ignore_permissions=True)
		event.reload()

		if self.add_video_conferencing and not event.google_meet_link:
			frappe.msgprint(
				_("Could not add conferencing to this Appointment, please contact System Manager"),
				indicator="error",
				alert=True,
			)

		self.db_set({"event": event.name, "google_meet_link": event.google_meet_link})
		self.notify_update()

	@frappe.whitelist()
	def get_therapy_types(self) -> list[str] | None:
		if not self.therapy_plan:
			return None
		plan = frappe.get_doc("Therapy Plan", self.therapy_plan)
		return [entry.therapy_type for entry in plan.therapy_plan_details]

	def update_event(self):
		if not self.event:
			return
		event_doc = frappe.get_doc("Event", self.event)
		starts_on = datetime.datetime.combine(
			getdate(self.appointment_date), get_time(self.appointment_time or "00:00")
		)
		ends_on = starts_on + datetime.timedelta(minutes=flt(self.duration))
		if (
			starts_on != event_doc.starts_on
			or self.add_video_conferencing != event_doc.add_video_conferencing
		):
			event_doc.starts_on = starts_on
			event_doc.ends_on = ends_on
			event_doc.add_video_conferencing = self.add_video_conferencing
			event_doc.save(ignore_permissions=True)
			event_doc.reload()
			self.google_meet_link = event_doc.google_meet_link

	def set_position_in_queue(self):
		from frappe.query_builder.functions import Max

		if self.status != "Checked In" or self.position_in_queue:
			return

		appt_table = frappe.qb.DocType("Patient Appointment")
		query = (
			frappe.qb.from_(appt_table)
			.select(Max(appt_table.position_in_queue).as_("max_position"))
			.where((appt_table.status == "Checked In") & (appt_table.name != self.name))
		)

		if self.appointment_for == "Practitioner":
			query = query.where(
				(appt_table.practitioner == self.practitioner)
				& (appt_table.appointment_time == self.appointment_time)
				& (appt_table.service_unit == self.service_unit)
			)
		else:
			query = query.where(appt_table.appointment_date == self.appointment_date)
			if self.service_unit:
				query = query.where(appt_table.service_unit == self.service_unit)
			if self.department:
				query = query.where(appt_table.department == self.department)

		rows = query.run(as_dict=True)
		current_max = rows[0]["max_position"] if rows and rows[0].get("max_position") else 0
		self.position_in_queue = current_max + 1


@frappe.whitelist()
def check_payment_reqd(patient: str, practitioner: str | None = None) -> dict | bool:
	show_payment_popup = frappe.db.get_single_value("Healthcare Settings", "show_payment_popup")
	settings_follow_ups = frappe.db.get_single_value("Healthcare Settings", "enable_free_follow_ups")
	free_follow_ups = True
	filters = {"patient": patient, "status": "Active"}

	if practitioner:
		filters["practitioner"] = practitioner
		pract_follow_ups = frappe.db.get_value(
			"Healthcare Practitioner", practitioner, "enable_free_follow_ups"
		)
		if not pract_follow_ups and not settings_follow_ups:
			free_follow_ups = False
	else:
		free_follow_ups = settings_follow_ups

	if not show_payment_popup:
		return False

	if free_follow_ups:
		validity = frappe.db.exists("Fee Validity", filters)
		if validity:
			return {"fee_validity": validity}
	return True


@frappe.whitelist()
def invoice_appointment(
	appointment_name: str, discount_percentage: float = 0, discount_amount: float = 0
) -> None:
	appointment_doc = frappe.get_doc("Patient Appointment", appointment_name)
	settings = frappe.get_single("Healthcare Settings")

	fee_validity = None
	if settings.enable_free_follow_ups:
		fee_validity = find_fee_validity(appointment_doc)
		if fee_validity and fee_validity.status != "Active":
			fee_validity = None
		elif not fee_validity and query_fee_validity(
			appointment_doc.name, appointment_doc.appointment_date
		):
			return

	if settings.show_payment_popup and not appointment_doc.invoiced and not fee_validity:
		create_sales_invoice(appointment_doc, discount_percentage, discount_amount)
	update_fee_validity(appointment_doc)


def create_sales_invoice(appointment_doc, discount_percentage=0, discount_amount=0):
	issue_appointment_sales_invoice(appointment_doc, discount_percentage, discount_amount)


def get_appointment_doc(appointment: str | dict | PatientAppointment) -> PatientAppointment:
	if isinstance(appointment, str):
		appointment = json.loads(appointment)
	if isinstance(appointment, dict):
		if appointment.get("doctype") != "Patient Appointment":
			frappe.throw(_("Expected a Patient Appointment"))
		appointment = frappe.get_doc(appointment)
	return appointment


@frappe.whitelist()
def update_fee_validity(appointment: str | dict | PatientAppointment) -> None:
	appointment_doc = get_appointment_doc(appointment)
	validity = manage_fee_validity(appointment_doc)
	if validity:
		frappe.msgprint(
			_("{0} has fee validity till {1}").format(
				frappe.bold(appointment_doc.patient_name), format_date(validity.valid_till)
			),
			alert=True,
		)


def check_is_new_patient(patient: str, name: str | None = None) -> bool:
	filters: dict = {"patient": patient, "status": ("!=", "Cancelled")}
	if name:
		filters["name"] = ("!=", name)
	return not frappe.db.exists("Patient Appointment", filters)


def get_appointment_item(appointment_doc, item):
	return build_appointment_invoice_item(appointment_doc, item)


def cancel_appointment(appointment_id: str) -> None:
	appointment = frappe.get_doc("Patient Appointment", appointment_id)
	if not appointment.practitioner:
		return

	if appointment.insurance_coverage:
		coverage = frappe.get_doc("Patient Insurance Coverage", appointment.insurance_coverage)
		coverage.cancel()

	if appointment.service_request:
		frappe.db.set_value(
			"Service Request", appointment.service_request, "status", "active-Request Status"
		)

	if appointment.invoiced:
		sales_invoice = check_sales_invoice_exists(appointment)
		if sales_invoice and cancel_sales_invoice(sales_invoice):
			msg = _("Appointment {0} and Sales Invoice {1} cancelled").format(
				appointment.name, sales_invoice.name
			)
		else:
			msg = _("Appointment Cancelled. Please review and cancel the invoice {0}").format(
				sales_invoice.name
			)
		cancel_fee_validity(appointment)
	else:
		validity = cancel_fee_validity(appointment)
		msg = _("Appointment Cancelled.")
		if validity:
			msg += _("Fee Validity {0} updated.").format(validity.name)

	if appointment.event:
		event_doc = frappe.get_doc("Event", appointment.event)
		event_doc.status = "Cancelled"
		event_doc.save(ignore_permissions=True)

	frappe.msgprint(msg)


def cancel_sales_invoice(sales_invoice) -> bool:
	return try_cancel_sales_invoice(sales_invoice)


def check_sales_invoice_exists(appointment):
	return find_linked_sales_invoice(appointment)


@frappe.whitelist()
def get_availability_data(
	date: str, practitioner: str, appointment: str | dict | PatientAppointment
) -> dict:
	appointment_doc = get_appointment_doc(appointment)
	validate_visit_access(appointment_doc)

	target_date = getdate(date)
	weekday_name = target_date.strftime("%A")
	practitioner_doc = frappe.get_doc("Healthcare Practitioner", practitioner)

	check_employee_wise_availability(target_date, practitioner_doc)

	block_slots = []
	if frappe.db.exists(
		"Practitioner Availability",
		{
			"type": "Available",
			"scope": practitioner_doc.name,
			"status": "Active",
			"start_date": ["<=", target_date],
			"end_date": [">=", target_date],
			"docstatus": 1,
		},
	):
		block_slots = get_availability_slots(
			practitioner_doc, target_date, appointment_doc.appointment_type
		)

	slot_details = []
	if practitioner_doc.practitioner_schedules:
		slot_details = get_available_slots(practitioner_doc, target_date)
	elif not block_slots:
		frappe.throw(
			_(
				"{0} does not have a Healthcare Practitioner Schedule / Availability. Add it in Healthcare Practitioner master / Practitioner Availability"
			).format(practitioner),
			title=_("Practitioner Schedule Not Found"),
		)

	if block_slots:
		slot_details += block_slots
	if not slot_details:
		frappe.throw(
			_("Healthcare Practitioner not available on {0}").format(weekday_name),
			title=_("Not Available"),
		)

	fee_validity = "Disabled"
	settings_follow_ups = frappe.db.get_single_value("Healthcare Settings", "enable_free_follow_ups")
	pract_follow_ups = frappe.db.get_value(
		"Healthcare Practitioner", practitioner, "enable_free_follow_ups"
	)

	if practitioner and (pract_follow_ups or settings_follow_ups):
		fee_validity = find_fee_validity(appointment_doc, target_date, practitioner)
		if not fee_validity and not appointment_doc.get("__islocal"):
			validity_rows = query_fee_validity(
				appointment_doc.get("name"), target_date, ignore_status=True
			)
			if validity_rows:
				fee_validity = validity_rows[0]

	if appointment_doc.invoiced:
		fee_validity = "Disabled"

	return {"slot_details": slot_details, "fee_validity": fee_validity}


def check_employee_wise_availability(date, practitioner_doc):
	ensure_employee_available(date, practitioner_doc)


def get_available_slots(practitioner_doc, date):
	return collect_schedule_slots(practitioner_doc, date)


def get_availability_slots(practitioner_doc, date, appointment_type):
	return collect_availability_block_slots(practitioner_doc, date, appointment_type)


def build_availability_data(availability, appointment_type, date, practitioner_doc):
	return expand_availability_block_slots(availability, appointment_type, date, practitioner_doc)


def get_practitioner_unavailability(date, practitioner=None, department=None, service_unit=None):
	return fetch_unavailability_blocks(date, practitioner, department, service_unit)


def validate_practitioner_schedules(schedule_entry, practitioner):
	validate_schedule_assignment(schedule_entry, practitioner)


@frappe.whitelist()
def check_in_appointment(
	appointment_id: str, practitioner: str | None = None, service_unit: str | None = None
) -> PatientAppointment:
	appointment = frappe.get_doc("Patient Appointment", appointment_id)
	if appointment.status in ("Cancelled", "Closed", "Checked Out"):
		frappe.throw(
			_("Cannot check in a {0} appointment").format(frappe.bold(appointment.status)),
			title=_("Not Allowed"),
		)

	appointment.status = "Checked In"
	if practitioner:
		appointment.practitioner = practitioner
	if service_unit:
		appointment.service_unit = service_unit

	appointment.save()
	return appointment


@frappe.whitelist()
def update_status(appointment_id: str, status: str) -> None:
	frappe.has_permission("Patient Appointment", "write", appointment_id, throw=True)
	if status == "Cancelled":
		validate_fee_validity_cancellation(frappe.get_doc("Patient Appointment", appointment_id))

	frappe.db.set_value("Patient Appointment", appointment_id, "status", status)
	booked_flag = status != "Cancelled"
	if status == "Cancelled":
		cancel_appointment(appointment_id)

	prescription_id = frappe.db.get_value(
		"Patient Appointment", appointment_id, "procedure_prescription"
	)
	if prescription_id:
		frappe.db.set_value(
			"Procedure Prescription", prescription_id, "appointment_booked", booked_flag
		)


def send_confirmation_msg(doc):
	dispatch_booking_confirmation(doc)


@frappe.whitelist()
def make_encounter(source_name: str, target_doc: Document | None = None) -> Document:
	return get_mapped_doc(
		"Patient Appointment",
		source_name,
		{
			"Patient Appointment": {
				"doctype": "Patient Encounter",
				"field_no_map": ["naming_series"],
				"field_map": [
					["appointment", "name"],
					["patient", "patient"],
					["practitioner", "practitioner"],
					["medical_department", "department"],
					["patient_sex", "patient_sex"],
					["invoiced", "invoiced"],
					["company", "company"],
					["appointment_type", "appointment_type"],
					["insurance_policy", "insurance_policy"],
					["insurance_coverage", "insurance_coverage"],
				],
			}
		},
		target_doc,
	)


def send_appointment_reminder():
	if not frappe.db.get_single_value("Healthcare Settings", "send_appointment_reminder"):
		return

	remind_before = datetime.datetime.strptime(
		frappe.db.get_single_value("Healthcare Settings", "remind_before"), "%H:%M:%S"
	)
	now = datetime.datetime.now()
	cutoff = now + datetime.timedelta(
		hours=remind_before.hour, minutes=remind_before.minute, seconds=remind_before.second
	)

	pending = frappe.db.get_all(
		"Patient Appointment",
		{
			"appointment_datetime": ["between", (now, cutoff)],
			"reminded": 0,
			"status": ["!=", "Cancelled"],
		},
	)
	template = frappe.db.get_single_value("Healthcare Settings", "appointment_reminder_msg")
	for row in pending:
		doc = frappe.get_doc("Patient Appointment", row.name)
		send_message(doc, template)
		frappe.db.set_value("Patient Appointment", doc.name, "reminded", 1)


def send_message(doc, message):
	render_and_send_sms(doc, message)


@frappe.whitelist()
def get_events(start: str, end: str, filters: str | None = None) -> list[dict]:
	from frappe.desk.calendar import get_event_conditions
	from frappe.desk.reportview import build_match_conditions

	conditions = get_event_conditions("Patient Appointment", filters)
	match_conditions = build_match_conditions("Patient Appointment")
	if match_conditions:
		conditions += " and " + match_conditions

	query = """
		select
			`tabPatient Appointment`.name,
			`tabPatient Appointment`.patient,
			`tabPatient Appointment`.practitioner,
			`tabPatient Appointment`.status,
			`tabPatient Appointment`.duration,
			timestamp(
				`tabPatient Appointment`.appointment_date,
				`tabPatient Appointment`.appointment_time
			) as 'start',
			`tabAppointment Type`.color
		from
			`tabPatient Appointment`
		left join
			`tabAppointment Type`
		on
			`tabPatient Appointment`.appointment_type = `tabAppointment Type`.name
		where
			(`tabPatient Appointment`.appointment_date between %(start)s and %(end)s)
			and `tabPatient Appointment`.status != 'Cancelled'
			and `tabPatient Appointment`.docstatus < 2
	"""
	query += conditions

	events = frappe.db.sql(
		query,
		{"start": start, "end": end},
		as_dict=True,
		update={"allDay": 0},
	)
	for item in events:
		item.end = item.start + datetime.timedelta(minutes=item.duration)
	return events


@frappe.whitelist()
def get_procedure_prescribed(patient: str) -> list[tuple]:
	frappe.has_permission("Patient", "read", patient, throw=True)
	return frappe.db.sql(
		"""
			SELECT
				pp.name, pp.procedure, pp.parent, ct.practitioner,
				ct.encounter_date, pp.practitioner, pp.date, pp.department
			FROM
				`tabPatient Encounter` ct, `tabProcedure Prescription` pp
			WHERE
				ct.patient=%(patient)s and pp.parent=ct.name and pp.appointment_booked=0
			ORDER BY
				ct.creation desc
		""",
		{"patient": patient},
	)


@frappe.whitelist()
def get_prescribed_therapies(patient: str) -> list[tuple]:
	frappe.has_permission("Patient", "read", patient, throw=True)
	return frappe.db.sql(
		"""
			SELECT
				t.therapy_type, t.name, t.parent, e.practitioner,
				e.encounter_date, e.therapy_plan, e.medical_department
			FROM
				`tabPatient Encounter` e, `tabTherapy Plan Detail` t
			WHERE
				e.patient=%(patient)s and t.parent=e.name
			ORDER BY
				e.creation desc
		""",
		{"patient": patient},
	)


def update_appointment_status():
	rows = frappe.get_all(
		"Patient Appointment", {"status": ("not in", ["Closed", "Cancelled", "Confirmed"])}
	)
	for row in rows:
		doc = frappe.get_doc("Patient Appointment", row.name)
		doc.set_status()
		doc.save()
