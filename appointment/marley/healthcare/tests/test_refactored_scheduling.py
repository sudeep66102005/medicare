"""Behavior parity tests for refactored Marley scheduling modules with mocked Frappe."""

import datetime
import sys
import types
import unittest
from unittest.mock import MagicMock


def _install_frappe_stubs():
	if "frappe" in sys.modules:
		return

	frappe = types.ModuleType("frappe")
	frappe._ = lambda s: s
	frappe.bold = lambda s: f"**{s}**"
	frappe.ValidationError = type("ValidationError", (Exception,), {})
	frappe.MandatoryError = type("MandatoryError", (frappe.ValidationError,), {})
	frappe.DuplicateEntryError = type("DuplicateEntryError", (frappe.ValidationError,), {})
	frappe.PermissionError = type("PermissionError", (Exception,), {})

	def throw(msg, exc=None, title=None):
		raise (exc or frappe.ValidationError)(msg)

	frappe.throw = throw
	frappe.msgprint = MagicMock()
	frappe.whitelist = lambda *a, **kw: (lambda fn: fn) if not a or not callable(a[0]) else a[0]
	frappe.scrub = lambda s: s.lower().replace(" ", "_")
	frappe.db = MagicMock()
	frappe.qb = MagicMock()
	frappe.get_installed_apps = MagicMock(return_value=[])
	frappe.get_cached_value = MagicMock(return_value=None)
	frappe.get_doc = MagicMock()
	frappe.get_all = MagicMock(return_value=[])

	model = types.ModuleType("frappe.model")
	document = types.ModuleType("frappe.model.document")

	class Document:
		def __init__(self, data=None, **kwargs):
			for k, v in {**(data or {}), **kwargs}.items():
				setattr(self, k, v)

		def get(self, key, default=None):
			return getattr(self, key, default)

		def db_set(self, key, val=None):
			if isinstance(key, dict):
				for k, v in key.items():
					setattr(self, k, v)
			else:
				setattr(self, key, val)

		def notify_update(self):
			pass

	document.Document = Document
	mapper = types.ModuleType("frappe.model.mapper")
	mapper.get_mapped_doc = MagicMock()

	utils = types.ModuleType("frappe.utils")
	utils.flt = lambda v: float(v or 0)
	utils.getdate = lambda v=None: (
		v
		if isinstance(v, datetime.date) and not isinstance(v, datetime.datetime)
		else (v.date() if isinstance(v, datetime.datetime) else (datetime.date.fromisoformat(str(v)) if v else datetime.date.today()))
	)
	utils.get_time = lambda v: (
		v if isinstance(v, datetime.time) else datetime.time.fromisoformat(str(v))
	)
	utils.get_datetime = lambda v: (
		v if isinstance(v, datetime.datetime) else datetime.datetime.fromisoformat(str(v))
	)
	utils.add_days = lambda d, n: utils.getdate(d) + datetime.timedelta(days=n)
	utils.add_to_date = lambda dt, minutes=0, **kw: dt + datetime.timedelta(minutes=minutes)
	utils.time_diff = lambda t1, t2: (
		datetime.datetime.combine(datetime.date(2000, 1, 1), utils.get_time(t1))
		- datetime.datetime.combine(datetime.date(2000, 1, 1), utils.get_time(t2))
	)
	utils.format_date = lambda d: str(d)
	utils.get_link_to_form = lambda dt, dn: f"{dt}:{dn}"

	core = types.ModuleType("frappe.core")
	core_dt = types.ModuleType("frappe.core.doctype")
	sms = types.ModuleType("frappe.core.doctype.sms_settings")
	sms_mod = types.ModuleType("frappe.core.doctype.sms_settings.sms_settings")
	sms_mod.send_sms = MagicMock()

	erpnext = types.ModuleType("erpnext")
	erp_setup = types.ModuleType("erpnext.setup")
	erp_dt = types.ModuleType("erpnext.setup.doctype")
	erp_emp = types.ModuleType("erpnext.setup.doctype.employee")
	erp_emp_mod = types.ModuleType("erpnext.setup.doctype.employee.employee")
	erp_emp_mod.is_holiday = MagicMock(return_value=False)
	erp_emp_mod.get_holiday_list_for_employee = MagicMock(return_value=None)

	# Stub unrelated sub-imports used by patient_appointment.py
	portal_mod = types.ModuleType("healthcare.healthcare.api.patient_portal")
	portal_mod.update_payment_record = MagicMock()
	ins_mod = types.ModuleType("healthcare.healthcare.doctype.patient_insurance_coverage.patient_insurance_coverage")
	ins_mod.make_insurance_coverage = MagicMock(return_value=None)
	hs_mod = types.ModuleType("healthcare.healthcare.doctype.healthcare_settings.healthcare_settings")
	hs_mod.get_income_account = MagicMock(return_value="Income")
	hs_mod.get_receivable_account = MagicMock(return_value="Debtors")
	hc_utils = types.ModuleType("healthcare.healthcare.utils")
	hc_utils.get_appointment_billing_item_and_rate = MagicMock(return_value={})

	sys.modules.update(
		{
			"frappe": frappe,
			"frappe.model": model,
			"frappe.model.document": document,
			"frappe.model.mapper": mapper,
			"frappe.utils": utils,
			"frappe.core": core,
			"frappe.core.doctype": core_dt,
			"frappe.core.doctype.sms_settings": sms,
			"frappe.core.doctype.sms_settings.sms_settings": sms_mod,
			"erpnext": erpnext,
			"erpnext.setup": erp_setup,
			"erpnext.setup.doctype": erp_dt,
			"erpnext.setup.doctype.employee": erp_emp,
			"erpnext.setup.doctype.employee.employee": erp_emp_mod,
			"healthcare.healthcare.api.patient_portal": portal_mod,
			"healthcare.healthcare.doctype.patient_insurance_coverage.patient_insurance_coverage": ins_mod,
			"healthcare.healthcare.doctype.healthcare_settings.healthcare_settings": hs_mod,
			"healthcare.healthcare.utils": hc_utils,
		}
	)


_install_frappe_stubs()

import frappe  # noqa: E402
from healthcare.healthcare.doctype.fee_validity.fee_validity import FeeValidity  # noqa: E402
from healthcare.healthcare.doctype.patient_appointment.patient_appointment import (  # noqa: E402
	PatientAppointment,
)
from healthcare.healthcare.doctype.practitioner_schedule.practitioner_schedule import (  # noqa: E402
	PractitionerSchedule,
)


class TestRefactoredMarleyControllers(unittest.TestCase):
	def test_practitioner_schedule_capacity_validation(self):
		# Uncapped (None) is valid
		sched = PractitionerSchedule(
			schedule_name="OPD",
			time_slots=[{"from_time": "09:00:00", "to_time": "12:00:00", "duration": 30, "maximum_appointments": None, "idx": 1}],
		)
		sched.autoname()
		self.assertEqual(sched.name, "OPD")
		sched.validate()

		# 6 slots fit in 3h @ 30m
		sched.time_slots[0]["maximum_appointments"] = 6
		sched.validate()

		# 99 slots exceed capacity -> throws ValidationError
		sched.time_slots[0]["maximum_appointments"] = 99
		with self.assertRaises(frappe.ValidationError):
			sched.validate()

	def test_fee_validity_status_transitions(self):
		today = datetime.date.today()
		fv = FeeValidity(valid_till=today + datetime.timedelta(days=5), visited=0, max_visits=2)
		fv.validate()
		self.assertEqual(fv.status, "Active")

		fv.visited = 2
		fv.validate()
		self.assertEqual(fv.status, "Completed")

		fv.valid_till = today - datetime.timedelta(days=1)
		fv.validate()
		self.assertEqual(fv.status, "Expired")

	def test_patient_appointment_status_title_and_overlap_math(self):
		today = datetime.date.today()
		appt = PatientAppointment(
			name="APT-1",
			patient="P-1",
			patient_name="Ayesha",
			practitioner="Dr. Rao",
			practitioner_name="Dr. Rao",
			appointment_date=today,
			appointment_time="10:00:00",
			duration=15,
			appointment_for="Practitioner",
			status=None,
		)
		appt.set_status()
		self.assertEqual(appt.status, "Open")
		appt.set_title()
		self.assertEqual(appt.title, "Ayesha with Dr. Rao")
		appt.set_appointment_datetime()
		self.assertEqual(appt.appointment_datetime, f"{today} 10:00:00")
		self.assertEqual(appt.appointment_end_datetime, f"{today} 10:15:00")

		# Future date -> Scheduled
		appt.status = None
		appt.appointment_date = today + datetime.timedelta(days=2)
		appt.set_status()
		self.assertEqual(appt.status, "Scheduled")

		# Past date -> No Show
		appt.status = None
		appt.appointment_date = today - datetime.timedelta(days=2)
		appt.set_status()
		self.assertEqual(appt.status, "No Show")

		# Overlap math: touching edge (10:15) does not overlap [10:00, 10:15)
		start = appt.get_appointment_start("10:00:00")
		end = start + datetime.timedelta(minutes=15)
		adjacent = types.SimpleNamespace(appointment_time="10:15:00", duration=15)
		overlapping = types.SimpleNamespace(appointment_time="10:10:00", duration=15)
		self.assertFalse(appt.is_overlapping(adjacent, start, end))
		self.assertTrue(appt.is_overlapping(overlapping, start, end))


if __name__ == "__main__":
	unittest.main()
