import { findPatient } from './patients.mjs';
import { findDoctor, listDoctorsBySpecialty } from './doctors.mjs';
import { listPatientAppointments } from './appointments.mjs';

const dateFormat = new Intl.DateTimeFormat('en-IN', {
  day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC',
});

function visitDate(appointment) {
  return dateFormat.format(new Date(appointment.date + 'T00:00:00Z'));
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

const input = document.querySelector('#patient-id');
const result = document.querySelector('#result');

function showPatient() {
  const id = input.value.trim().toUpperCase();
  const patient = findPatient(id);
  if (!patient) {
    result.textContent = 'No demo patient found. Try P001 or P002.';
    return;
  }
  result.replaceChildren(element('strong', patient.name + ' · ' + patient.id));
  const visits = listPatientAppointments(patient.id);
  if (!visits.length) result.append(element('p', 'No appointments on record.'));
  for (const visit of visits) {
    const doctor = findDoctor(visit.doctorId);
    result.append(element('p', visitDate(visit) + ' · ' + (doctor?.name ?? 'Doctor to be assigned')));
  }
}

document.querySelector('#lookup-form').addEventListener('submit', (event) => {
  event.preventDefault();
  showPatient();
});

for (const button of document.querySelectorAll('[data-id]')) {
  button.addEventListener('click', () => {
    input.value = button.dataset.id;
    showPatient();
  });
}

const filters = document.querySelectorAll('[data-specialty]');
const directory = document.querySelector('#doctor-list');

function showSpecialty(specialty) {
  for (const filter of filters) {
    filter.setAttribute('aria-pressed', String(filter.dataset.specialty === specialty));
  }
  directory.replaceChildren();
  for (const doctor of listDoctorsBySpecialty(specialty)) {
    const row = element('div', '', 'doctor');
    const icon = element('span', '✚', 'icon lilac');
    icon.setAttribute('aria-hidden', 'true');
    const details = document.createElement('div');
    details.append(element('strong', doctor.name), element('small', doctor.specialty));
    row.append(icon, details);
    directory.append(row);
  }
}

for (const filter of filters) {
  filter.addEventListener('click', () => showSpecialty(filter.dataset.specialty));
}
showSpecialty(filters[0].dataset.specialty);

const [example] = listPatientAppointments('P001');
if (example) {
  const doctor = findDoctor(example.doctorId);
  const preview = {
    doctor: doctor?.name, specialty: doctor?.specialty,
    patient: findPatient(example.patientId)?.name, date: visitDate(example),
  };
  for (const field of document.querySelectorAll('[data-demo]')) {
    field.textContent = preview[field.dataset.demo] ?? '';
  }
}
