# Copyright (c) 2015, ESS LLP and contributors
# Modified in refactoring under GNU GPL v3.0 — see license.txt and NOTICE.md.

import datetime
import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, get_link_to_form, getdate

from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee

VISIT_DOCTYPES = ("Patient Appointment", "Patient Encounter")


class FeeValidity(Document):
	"""Tracks free follow-up visit eligibility for a patient and practitioner."""

	def validate(self):
		self.update_status()

	def update_status(self):
		if getdate(self.valid_till) < getdate():
			self.status = "Expired"
		elif self.visited == self.max_visits:
			self.status = "Completed"
		else:
			self.status = "Active"


def validate_visit_doctype(reference_dt: str) -> None:
	if reference_dt not in VISIT_DOCTYPES:
		frappe.throw(_("{0} is not a visit").format(frappe.bold(reference_dt)))


def validate_read_access(doctype: str, name: str | None = None) -> None:
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw(
			_("Not permitted to read {0} {1}").format(doctype, name or ""),
			frappe.PermissionError,
		)


def validate_visit_access(visit: Document) -> None:
	validate_read_access("Patient", visit.patient)
	if not visit.get("__islocal"):
		validate_read_access(visit.doctype, visit.name)


def get_visit_date(visit: Document) -> datetime.date:
	raw = visit.encounter_date if visit.doctype == "Patient Encounter" else visit.appointment_date
	return getdate(raw)


def get_visit_department(visit: Document) -> str | None:
	if visit.doctype == "Patient Encounter":
		return visit.medical_department
	return visit.department


def is_visit_cancelled(visit: Document) -> bool:
	if visit.doctype == "Patient Encounter":
		return visit.docstatus == 2
	return visit.status == "Cancelled"


def covers_visit_date(fee_validity, visit_date: datetime.date) -> bool:
	return visit_date >= fee_validity.start_date or visit_date >= getdate(fee_validity.creation)


def is_inpatient_visit(visit: Document) -> bool:
	if visit.get("inpatient_record"):
		return True
	inpatient_record = frappe.db.get_value("Patient", visit.patient, "inpatient_record")
	if not inpatient_record:
		return False
	return frappe.db.get_value("Inpatient Record", inpatient_record, "status") == "Admitted"


def is_free_follow_up_enabled(practitioner: str | None, doctype: str = "Patient Appointment") -> bool:
	if not practitioner:
		return False

	if doctype == "Patient Encounter" and not frappe.db.get_single_value(
		"Healthcare Settings", "apply_free_follow_ups_on_encounters"
	):
		return False

	pract_enabled = frappe.get_cached_value(
		"Healthcare Practitioner", practitioner, "enable_free_follow_ups"
	)
	settings_enabled = frappe.db.get_single_value("Healthcare Settings", "enable_free_follow_ups")
	return bool(pract_enabled or settings_enabled)


def lock_patient(patient: str) -> None:
	"""Acquires a row lock on the patient to serialize concurrent validity updates."""
	frappe.db.get_value("Patient", patient, "name", for_update=True)


def get_practitioner_holiday_list(practitioner: str, on_date: datetime.date) -> str | None:
	if "hrms" not in frappe.get_installed_apps():
		return None

	employee_id = frappe.get_cached_doc("Healthcare Practitioner", practitioner).get_employee()
	if not employee_id:
		return None

	if frappe.db.get_single_value("Healthcare Settings", "use_company_holiday_list"):
		company = frappe.get_cached_value("Employee", employee_id, "company")
		return frappe.get_cached_value("Company", company, "default_holiday_list")

	return get_holiday_list_for_employee(employee_id, raise_exception=False, as_on=on_date)


def count_holidays(holiday_list: str, after_date: datetime.date, till_date: datetime.date) -> int:
	return frappe.db.count(
		"Holiday",
		{"parent": holiday_list, "holiday_date": ["between", [add_days(after_date, 1), till_date]]},
	)


def calculate_valid_till(
	start_date: datetime.date, valid_days: int | None, practitioner: str
) -> datetime.date:
	"""Computes the expiry date, extending past practitioner holidays when configured."""
	days = int(valid_days or 1)
	expiry = add_days(start_date, days)
	if not frappe.db.get_single_value("Healthcare Settings", "exclude_holidays_from_validity"):
		return expiry

	holiday_list = get_practitioner_holiday_list(practitioner, start_date)
	while holiday_list:
		holidays = count_holidays(holiday_list, start_date, expiry)
		extended = add_days(start_date, days + holidays)
		if extended == expiry:
			break
		expiry = extended

	return expiry


def patient_has_validity(visit: Document) -> bool:
	visit_date = get_visit_date(visit)
	row = frappe.db.get_value(
		"Fee Validity",
		{
			"practitioner": visit.practitioner,
			"patient": visit.patient,
			"status": "Active",
			"valid_till": [">=", visit_date],
		},
		["name", "start_date", "creation"],
		as_dict=True,
		for_update=True,
	)
	return bool(row and covers_visit_date(row, visit_date))


def create_fee_validity(visit: Document):
	if patient_has_validity(visit):
		return None

	settings = frappe.get_single("Healthcare Settings")
	valid_days, max_visits = settings.valid_days, settings.max_visits
	if frappe.get_cached_value(
		"Healthcare Practitioner", visit.practitioner, "enable_free_follow_ups"
	):
		valid_days, max_visits = frappe.get_cached_value(
			"Healthcare Practitioner", visit.practitioner, ["valid_days", "max_visits"]
		)

	visit_date = get_visit_date(visit)
	validity_doc = frappe.new_doc("Fee Validity")
	validity_doc.practitioner = visit.practitioner
	validity_doc.patient = visit.patient
	validity_doc.medical_department = get_visit_department(visit)
	validity_doc.reference_dt = visit.doctype
	validity_doc.reference_dn = visit.name
	validity_doc.sales_invoice_ref = frappe.db.get_value(
		"Sales Invoice Item", {"reference_dt": visit.doctype, "reference_dn": visit.name}, "parent"
	)
	validity_doc.max_visits = max_visits or 1
	validity_doc.visited = 0
	validity_doc.start_date = visit_date
	validity_doc.valid_till = calculate_valid_till(visit_date, valid_days, visit.practitioner)
	validity_doc.save(ignore_permissions=True)
	return validity_doc


@frappe.whitelist()
def check_fee_validity(
	visit: str | Document,
	date: str | datetime.date | None = None,
	practitioner: str | None = None,
) -> Document | None:
	if isinstance(visit, str):
		visit_data = json.loads(visit)
		validate_visit_doctype(visit_data.get("doctype"))
		visit = frappe.get_doc(visit_data)

	validate_visit_access(visit)
	validity = find_fee_validity(visit, date, practitioner)
	if validity:
		validate_read_access("Fee Validity", validity.name)
	return validity


def find_fee_validity(visit, date=None, practitioner=None, for_update: bool = False):
	if isinstance(visit, str):
		visit = frappe.get_doc(json.loads(visit))

	target_practitioner = practitioner if practitioner else visit.practitioner
	if not target_practitioner or is_inpatient_visit(visit):
		return None

	if not is_free_follow_up_enabled(target_practitioner, visit.doctype):
		return None

	target_date = getdate(date) if date else get_visit_date(visit)
	filters = {
		"practitioner": target_practitioner,
		"patient": visit.patient,
		"valid_till": (">=", target_date),
	}
	if not is_visit_cancelled(visit):
		filters["status"] = "Active"
	else:
		filters["reference_dt"] = visit.doctype
		filters["reference_dn"] = visit.name

	row = frappe.db.get_value(
		"Fee Validity", filters, ["name", "start_date", "creation"], as_dict=True, for_update=for_update
	)
	if row and covers_visit_date(row, target_date):
		return frappe.get_doc("Fee Validity", row.name, for_update=for_update)

	if visit.get("__islocal"):
		return None

	fallback = query_fee_validity(
		visit.get("name"), target_date, ignore_status=True, reference_dt=visit.doctype
	)
	if fallback:
		return frappe.get_doc("Fee Validity", fallback[0].get("name"))
	return None


def manage_fee_validity(visit: Document):
	if is_inpatient_visit(visit) or not is_free_follow_up_enabled(visit.practitioner, visit.doctype):
		return None

	lock_patient(visit.patient)
	pract_enabled = frappe.db.get_value(
		"Healthcare Practitioner", visit.practitioner, "enable_free_follow_ups"
	)
	visit_date = get_visit_date(visit)

	opened_validity = frappe.db.exists(
		"Fee Validity", {"reference_dt": visit.doctype, "reference_dn": visit.name}
	)
	if opened_validity and visit.get("invoiced"):
		existing_start = frappe.db.get_value("Fee Validity", opened_validity, "start_date")
		if visit_date != existing_start:
			valid_days = (
				frappe.db.get_value("Healthcare Practitioner", visit.practitioner, "valid_days")
				if pract_enabled
				else frappe.db.get_single_value("Healthcare Settings", "valid_days")
			)
			frappe.db.set_value(
				"Fee Validity",
				opened_validity,
				{
					"start_date": visit_date,
					"valid_till": calculate_valid_till(visit_date, valid_days, visit.practitioner),
				},
			)

	validity = find_fee_validity(visit, for_update=True)
	if validity:
		ref_exists = frappe.db.exists(
			"Fee Validity Reference", {"reference_dt": visit.doctype, "reference_dn": visit.name}
		)
		if is_visit_cancelled(visit) and validity.visited > 0:
			validity.visited -= 1
			frappe.db.delete(
				"Fee Validity Reference", {"reference_dt": visit.doctype, "reference_dn": visit.name}
			)
		elif validity.status != "Active":
			return None
		elif visit.name != validity.reference_dn and not ref_exists:
			validity.visited += 1
			validity.append(
				"reference_visits", {"reference_dt": visit.doctype, "reference_dn": visit.name}
			)
			if visit_date < validity.start_date:
				validity.start_date = visit_date

		if not validity.sales_invoice_ref:
			validity.sales_invoice_ref = frappe.db.get_value(
				"Sales Invoice Item",
				{"reference_dt": visit.doctype, "reference_dn": visit.name},
				"parent",
			)

		validity.save(ignore_permissions=True)
		return validity

	prior_parent = frappe.db.get_value(
		"Fee Validity Reference", {"reference_dt": visit.doctype, "reference_dn": visit.name}, "parent"
	)
	if prior_parent:
		prior_doc = frappe.get_doc("Fee Validity", prior_parent, for_update=True)
		frappe.db.delete(
			"Fee Validity Reference", {"reference_dt": visit.doctype, "reference_dn": visit.name}
		)
		if prior_doc.visited > 0:
			prior_doc.visited -= 1
			prior_doc.save(ignore_permissions=True)

	return create_fee_validity(visit)


def cancel_fee_validity(visit: Document):
	lock_patient(visit.patient)
	opened_name = frappe.db.get_value(
		"Fee Validity", {"reference_dt": visit.doctype, "reference_dn": visit.name}, for_update=True
	)
	if opened_name:
		validate_free_visits_not_taken(opened_name)
		frappe.db.set_value("Fee Validity", opened_name, "status", "Cancelled")
		return None

	return manage_fee_validity(visit)


def set_sales_invoice_reference(reference_dt: str, reference_dn: str, sales_invoice=None) -> None:
	validity_name = frappe.db.get_value(
		"Fee Validity", {"reference_dt": reference_dt, "reference_dn": reference_dn}
	)
	if validity_name:
		frappe.db.set_value("Fee Validity", validity_name, "sales_invoice_ref", sales_invoice)


def validate_fee_validity_cancellation(visit: Document) -> None:
	validity_name = frappe.db.get_value(
		"Fee Validity", {"reference_dt": visit.doctype, "reference_dn": visit.name}
	)
	if validity_name:
		validate_free_visits_not_taken(validity_name)


def validate_free_visits_not_taken(fee_validity_name: str) -> None:
	consumed_visits = frappe.get_all(
		"Fee Validity Reference", {"parent": fee_validity_name}, ["reference_dt", "reference_dn"]
	)
	if not consumed_visits:
		return

	frappe.throw(
		_("Cannot cancel, {0} taken against Fee Validity {1}. Cancel {2} first.").format(
			frappe.bold(_("free visits")),
			get_link_to_form("Fee Validity", fee_validity_name),
			", ".join(get_link_to_form(v.reference_dt, v.reference_dn) for v in consumed_visits),
		),
		title=_("Free Visits Taken"),
	)


@frappe.whitelist()
def get_fee_validity(
	reference_dn: str | None,
	date: str | datetime.date,
	ignore_status: bool = False,
	reference_dt: str = "Patient Appointment",
) -> list[dict] | None:
	validate_visit_doctype(reference_dt)
	validate_read_access(reference_dt, reference_dn)
	return query_fee_validity(reference_dn, date, ignore_status, reference_dt)


def query_fee_validity(
	reference_dn: str | None,
	date,
	ignore_status: bool = False,
	reference_dt: str = "Patient Appointment",
):
	if not reference_dn:
		return None

	if reference_dt not in VISIT_DOCTYPES:
		frappe.throw(_(f"Invalid reference doctype {reference_dt}"))

	visit_info = frappe.db.get_value(
		reference_dt, reference_dn, ["patient", "practitioner"], as_dict=True
	)
	if not visit_info:
		return None

	fv = frappe.qb.DocType("Fee Validity")
	fv_ref = frappe.qb.DocType("Fee Validity Reference")

	stmt = (
		frappe.qb.from_(fv)
		.inner_join(fv_ref)
		.on(fv.name == fv_ref.parent)
		.select(fv.name, fv.valid_till)
		.where(fv.valid_till >= date)
		.where(fv.patient == visit_info.patient)
		.where(fv.practitioner == visit_info.practitioner)
		.where(fv_ref.reference_dt == reference_dt)
		.where(fv_ref.reference_dn == reference_dn)
	)
	if not ignore_status:
		stmt = stmt.where(fv.status == "Active")

	rows = stmt.run(as_dict=True)
	return rows if rows else None


def update_validity_status() -> None:
	active_rows = frappe.db.get_all(
		"Fee Validity", {"status": ["not in", ["Expired", "Cancelled"]]}
	)
	for row in active_rows:
		doc = frappe.get_doc("Fee Validity", row.name)
		doc.update_status()
		doc.save()
