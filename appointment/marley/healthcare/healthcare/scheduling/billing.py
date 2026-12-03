"""Appointment invoicing and sales-invoice lifecycle helpers.

Derived from Marley Health (GPL-3.0). See license.txt and NOTICE.md.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate

from healthcare.healthcare.doctype.healthcare_settings.healthcare_settings import (
	get_income_account,
	get_receivable_account,
)
from healthcare.healthcare.utils import get_appointment_billing_item_and_rate


def build_appointment_invoice_item(appointment_doc, item):
	"""Populates a Sales Invoice Item row from the appointment's billing item and rate."""
	billing = get_appointment_billing_item_and_rate(appointment_doc)
	charge = appointment_doc.paid_amount or billing.get("practitioner_charge")

	item.item_code = billing.get("service_item")
	item.description = _("Consulting Charges: {0}").format(appointment_doc.practitioner)
	item.income_account = get_income_account(appointment_doc.practitioner, appointment_doc.company)
	item.cost_center = frappe.get_cached_value("Company", appointment_doc.company, "cost_center")
	item.rate = charge
	item.amount = charge
	item.qty = 1
	item.reference_dt = "Patient Appointment"
	item.reference_dn = appointment_doc.name
	return item


def issue_appointment_sales_invoice(
	appointment_doc, discount_percentage: float = 0, discount_amount: float = 0
) -> None:
	"""Creates, submits, and links a Sales Invoice for an appointment."""
	invoice = frappe.new_doc("Sales Invoice")
	invoice.patient = appointment_doc.patient
	invoice.customer = frappe.get_value("Patient", appointment_doc.patient, "customer")
	invoice.appointment = appointment_doc.name
	invoice.due_date = getdate()
	invoice.company = appointment_doc.company
	invoice.debit_to = get_receivable_account(appointment_doc.company)

	item_row = invoice.append("items", {})
	build_appointment_invoice_item(appointment_doc, item_row)

	net_paid = flt(appointment_doc.paid_amount)
	if flt(discount_percentage):
		invoice.additional_discount_percentage = flt(discount_percentage)
		net_paid = flt(appointment_doc.paid_amount) - (
			flt(appointment_doc.paid_amount) * (flt(discount_percentage) / 100)
		)
	if flt(discount_amount):
		invoice.discount_amount = flt(discount_amount)
		net_paid = flt(appointment_doc.paid_amount) - flt(discount_amount)

	if appointment_doc.mode_of_payment and appointment_doc.paid_amount:
		invoice.is_pos = 1
		payment_row = invoice.append("payments", {})
		payment_row.mode_of_payment = appointment_doc.mode_of_payment
		payment_row.amount = net_paid

	invoice.set_missing_values(for_validate=True)
	invoice.flags.ignore_mandatory = True
	invoice.save(ignore_permissions=True)
	invoice.submit()

	frappe.msgprint(_("Sales Invoice {0} created").format(invoice.name), alert=True)
	frappe.db.set_value(
		"Patient Appointment",
		appointment_doc.name,
		{
			"invoiced": 1,
			"ref_sales_invoice": invoice.name,
			"paid_amount": net_paid,
		},
	)
	appointment_doc.notify_update()


def find_linked_sales_invoice(appointment_doc):
	"""Returns the linked Sales Invoice document for `appointment_doc`, or False."""
	invoice_name = frappe.db.get_value(
		"Sales Invoice Item",
		{"reference_dt": "Patient Appointment", "reference_dn": appointment_doc.name},
		"parent",
	)
	if not invoice_name:
		return False
	return frappe.get_doc("Sales Invoice", invoice_name)


def try_cancel_sales_invoice(sales_invoice) -> bool:
	"""Cancels a single-item Sales Invoice when automated appointment invoicing is active."""
	if not frappe.db.get_single_value("Healthcare Settings", "show_payment_popup"):
		return False
	if len(sales_invoice.items) != 1:
		return False
	if sales_invoice.docstatus.is_submitted():
		sales_invoice.cancel()
	return True
