# Attribution & Modification Notice (GPL-3.0)

This directory contains a refactored derivative of **Marley Health** (`healthcare`):

- **Original Project**: [Marley Health](https://github.com/earthians/marley)
- **Original Authors**: earthians Health Informatics Pvt. Ltd. & Frappe Technologies Pvt. Ltd.
- **License**: GNU General Public License v3.0 (GPL-3.0) — see [license.txt](./license.txt).

Per GPL-3.0 §5, the core appointment scheduling, availability, billing, and fee-validity
modules (`healthcare/healthcare/doctype/patient_appointment/`, `practitioner_schedule/`,
`fee_validity/`, `practitioner_availability/`, and `healthcare/healthcare/scheduling/`) have
been modularized and refactored while preserving all Frappe DocType schemas, hooks, and
`@frappe.whitelist()` API contracts.
