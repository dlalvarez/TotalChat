from datetime import datetime, timedelta
import json
import re
import uuid

from app.ai.booking_sheet import (
    BookingSheet,
    OfferedOption,
    SheetPatient,
    SheetPayerPlan,
    SheetService,
    SheetSlot,
    format_slot,
)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def service(name="Consulta pediátrica", modalities=("in_person",)):
    return SheetService(
        id=uuid.uuid4(),
        name=name,
        practitioner_id=uuid.uuid4(),
        practitioner_name="Dra. Ana Ruiz",
        organization_id=uuid.uuid4(),
        duration_minutes=30,
        modalities=modalities,
    )


def slot(day=9, hour=8):
    starts = datetime(2026, 12, day, hour, 30)
    return SheetSlot(starts_at=starts, ends_at=starts + timedelta(minutes=30))


def plan():
    return SheetPayerPlan(id=uuid.uuid4(), label="Particular", amount="80000", currency="COP")


def full_sheet():
    sheet = BookingSheet()
    sheet.choose_service(service())
    sheet.choose_payer_plan(plan())
    sheet.choose_slot(slot())
    sheet.set_patient(SheetPatient(full_name="Laura Gómez", document_number="123"))
    return sheet


def test_empty_state_loads_empty_sheet():
    assert BookingSheet.load({}) == BookingSheet()
    assert BookingSheet.load(None) == BookingSheet()


def test_round_trip_through_json_state():
    sheet = full_sheet()
    sheet.record_booking(uuid.uuid4(), "tentative")
    stored = json.loads(json.dumps(sheet.dump()))
    assert BookingSheet.load(stored) == sheet


def test_legacy_initial_context_starts_a_fresh_sheet(caplog):
    caplog.set_level("INFO", logger="app.ai.booking_sheet")
    legacy = {
        "intent": "booking_request",
        "stage": "service_identified",
        "selected_service": {"id": str(uuid.uuid4()), "name": "Consulta pediátrica"},
    }
    assert BookingSheet.load(legacy) == BookingSheet()
    assert "reason=legacy_initial_context" in caplog.text


def test_corrupt_current_state_is_discarded_and_logged(caplog):
    assert BookingSheet.load({"version": 1, "modality": "telepathy"}) == BookingSheet()
    assert "reason=invalid_current_version" in caplog.text
    assert "telepathy" not in caplog.text


def test_single_modality_service_sets_modality_automatically():
    sheet = BookingSheet()
    sheet.choose_service(service(modalities=("virtual",)))
    assert sheet.modality == "virtual"
    sheet.choose_service(service(name="Control", modalities=("in_person", "virtual")))
    assert sheet.modality is None


def test_changing_service_clears_dependent_choices_and_booking():
    sheet = full_sheet()
    sheet.record_booking(uuid.uuid4(), "tentative")
    sheet.choose_service(service(name="Medicina general"))
    assert sheet.payer_plan is None
    assert sheet.slot is None
    assert sheet.booking_id is None
    assert sheet.patient is not None


def test_choosing_the_same_service_keeps_choices():
    sheet = full_sheet()
    same = sheet.service
    sheet.choose_service(same)
    assert sheet.slot is not None and sheet.payer_plan is not None


def test_changing_slot_invalidates_created_booking():
    sheet = full_sheet()
    sheet.record_booking(uuid.uuid4(), "tentative")
    sheet.choose_slot(slot(day=10))
    assert sheet.booking_id is None


def test_missing_lists_fields_in_asking_order():
    assert BookingSheet().missing() == [
        "servicio", "modalidad", "forma de pago o plan", "fecha y hora", "datos del paciente",
    ]
    assert full_sheet().missing() == []


def test_render_is_natural_language_without_identifiers():
    sheet = full_sheet()
    sheet.set_offered([
        OfferedOption(kind="slot", label="miércoles 9 de diciembre, 08:30", slot=slot()),
        OfferedOption(kind="slot", label="miércoles 9 de diciembre, 09:00", slot=slot(hour=9)),
    ])
    sheet.record_booking(uuid.uuid4(), "tentative")
    text = sheet.render()
    assert UUID_RE.search(text) is None
    assert "Consulta pediátrica con Dra. Ana Ruiz (30 min)" in text
    assert "presencial" in text
    assert "Particular (80000 COP)" in text
    assert "miércoles 9 de diciembre, 08:30" in text
    assert "1) miércoles 9 de diciembre, 08:30; 2) miércoles 9 de diciembre, 09:00" in text
    assert "Reserva creada, estado: pendiente de confirmación" in text
    for internal in ("service_resolution", "next_expected_action", "stage=", "intent="):
        assert internal not in text


def test_render_of_empty_sheet_lists_everything_missing():
    text = BookingSheet().render()
    assert "Servicio: sin elegir" in text
    assert "Falta: servicio, modalidad" in text


def test_offered_options_are_capped():
    sheet = BookingSheet()
    sheet.set_offered([OfferedOption(kind="service", label=f"S{i}") for i in range(15)])
    assert len(sheet.offered) == 10


def test_reset_keeps_only_summary():
    sheet = full_sheet()
    sheet.summary = "La usuaria pidió pediatría para su hija."
    sheet.reset()
    assert sheet.service is None and sheet.patient is None
    assert sheet.summary == "La usuaria pidió pediatría para su hija."


def test_format_slot_uses_spanish_names():
    assert format_slot(datetime(2026, 12, 9, 8, 30)) == "miércoles 9 de diciembre, 08:30"
