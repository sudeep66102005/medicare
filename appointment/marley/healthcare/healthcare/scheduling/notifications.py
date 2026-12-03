"""SMS confirmation and scheduled reminder helpers for Patient Appointments.

Derived from Marley Health (GPL-3.0). See license.txt and NOTICE.md.
"""

import json

import frappe
from frappe import _
from frappe.core.doctype.sms_settings.sms_settings import send_sms


def render_and_send_sms(appointment_doc, template: str) -> None:
	"""Renders a Jinja SMS template for the appointment's patient mobile and dispatches it."""
	mobile = frappe.db.get_value("Patient", appointment_doc.patient, "mobile")
	if not mobile:
		return

	context = {"doc": appointment_doc, "alert": appointment_doc, "comments": None}
	if appointment_doc.get("_comments"):
		context["comments"] = json.loads(appointment_doc.get("_comments"))

	rendered_body = frappe.render_template(template, context)
	try:
		send_sms([mobile], rendered_body)
	except Exception:
		frappe.msgprint(_("SMS not sent, please check SMS Settings"), alert=True)


def dispatch_booking_confirmation(appointment_doc) -> None:
	"""Sends an appointment confirmation SMS if enabled in Healthcare Settings."""
	if not frappe.db.get_single_value("Healthcare Settings", "send_appointment_confirmation"):
		return

	template = frappe.db.get_single_value("Healthcare Settings", "appointment_confirmation_msg")
	try:
		render_and_send_sms(appointment_doc, template)
	except Exception:
		frappe.log_error(frappe.get_traceback(), _("Appointment Confirmation Message Not Sent"))
		frappe.msgprint(_("Appointment Confirmation Message Not Sent"), indicator="orange")
