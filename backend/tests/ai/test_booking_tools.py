from datetime import date, time
from decimal import Decimal
import json
import re
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.ai.availability_tools import AvailabilityTools
from app.ai.booking_sheet import BookingSheet
from app.ai.booking_tools import (
    TOOL_DEFINITIONS,
    BookingOutcome,
    BookingToolbox,
    SlotTakenError,
    make_booking_creator,
)
from app.ai.pricing_tools import PricingTools
from app.ai.service_tools import ServiceTools
from app.models.public import Tenant
from app.models.tenant import (
    AvailabilityException,
    AvailabilityRule,
    Booking,
    Location,
    Organization,
    OrganizationPractitioner,
    Patient,
    Payer,
    PayerPlan,
    PayerType,
    Practitioner,
    PractitionerService,
    PractitionerServicePrice,
    Room,
    ServiceModality,
)
from app.tenancy.context import TenantContext

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
TODAY = date(2026, 7, 10)
MONDAY = date(2026, 7, 13)  # the fixture rule (weekday=1) produces slots on this date

TABLES = [
    Organization.__table__, Location.__table__, Room.__table__, Practitioner.__table__,
    OrganizationPractitioner.__table__, PractitionerService.__table__, ServiceModality.__table__,
    PayerType.__table__, Payer.__table__, PayerPlan.__table__, PractitionerServicePrice.__table__,
    Patient.__table__, AvailabilityRule.__table__, AvailabilityException.__table__, Booking.__table__,
]


@pytest.fixture
def catalog():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("ATTACH DATABASE ':memory:' AS public")
    Tenant.__table__.create(engine)
    for table in TABLES:
        table.create(engine)
    session = Session(engine)
    org = Organization(name="Clínica Infantil", organization_type="clinic", status="active")
    ana = Practitioner(full_name="Dra. Ana Ruiz", status="active")
    luis = Practitioner(full_name="Dr. Luis Mora", status="active")
    location = Location(organization=org, name="Sede Norte", status="active")
    room = Room(location=location, name="101", status="active")
    pediatria = PractitionerService(
        organization=org, practitioner=ana, name="Consulta pediátrica",
        description="Valoración general del niño", duration_minutes=30, status="active",
    )
    general_ana = PractitionerService(
        organization=org, practitioner=ana, name="Medicina general", duration_minutes=20, status="active",
    )
    general_luis = PractitionerService(
        organization=org, practitioner=luis, name="Medicina general", duration_minutes=20, status="active",
    )
    particular_type = PayerType(code="particular", name="Particular", status="active")
    particular = Payer(payer_type=particular_type, name="Particular", status="active")
    tarifa = PayerPlan(payer=particular, name="Tarifa particular", status="active")
    eps_type = PayerType(code="eps", name="EPS", status="active")
    sanitas = Payer(payer_type=eps_type, name="Sanitas", status="active")
    sanitas_plan = PayerPlan(payer=sanitas, name="Plan Evolución", status="active")
    session.add_all([org, ana, luis, location, room, pediatria, general_ana, general_luis,
                     particular_type, particular, tarifa, eps_type, sanitas, sanitas_plan])
    session.flush()
    session.add_all([
        OrganizationPractitioner(organization_id=org.id, practitioner_id=ana.id, status="active"),
        OrganizationPractitioner(organization_id=org.id, practitioner_id=luis.id, status="active"),
        ServiceModality(practitioner_service_id=pediatria.id, modality="in_person",
                        location_id=location.id, room_id=room.id, status="active"),
        PractitionerServicePrice(practitioner_service=pediatria, payer_plan=tarifa,
                                 price=Decimal("80000.00"), currency="COP",
                                 valid_from=date(2026, 1, 1), status="active"),
        PractitionerServicePrice(practitioner_service=pediatria, payer_plan=sanitas_plan,
                                 price=Decimal("15000.00"), currency="COP",
                                 valid_from=date(2026, 1, 1), status="active"),
        AvailabilityRule(
            organization_id=org.id, practitioner_id=ana.id, practitioner_service_id=pediatria.id,
            location_id=location.id, room_id=room.id, modality="in_person", weekday=1,
            start_time=time(9), end_time=time(10), valid_from=date(2026, 7, 1), status="active",
        ),
    ])
    tenant_row = Tenant(name="Clínica Infantil", slug="infantil", schema_name="tenant_infantil", status="active")
    session.add(tenant_row)
    session.commit()
    tenant = TenantContext(tenant_id=tenant_row.id, slug="infantil", schema_name="tenant_infantil")
    yield session, tenant
    session.close()
    engine.dispose()


def toolbox(catalog, sheet=None, creator="real"):
    session, tenant = catalog
    if creator == "real":
        creator = make_booking_creator(session, tenant, channel="telegram")
    return BookingToolbox(
        sheet or BookingSheet(),
        services=ServiceTools(tenant_id=tenant.tenant_id, session=session),
        pricing=PricingTools(tenant_id=tenant.tenant_id, session=session),
        availability=AvailabilityTools(tenant_id=tenant.tenant_id, session=session),
        create_booking=creator,
        today=lambda: TODAY,
    )


def call(box, name, **arguments):
    result = dict(box.execute(name, json.dumps(arguments)))
    assert UUID_RE.search(json.dumps(result, ensure_ascii=False)) is None, result
    return result


def test_definitions_are_closed_objects_with_unique_names():
    names = [tool.name for tool in TOOL_DEFINITIONS]
    assert len(names) == len(set(names)) == 10
    for tool in TOOL_DEFINITIONS:
        assert tool.parameters["additionalProperties"] is False


def test_full_booking_flow_writes_sheet_and_creates_tentative_booking(catalog):
    box = toolbox(catalog)

    assert call(box, "elegir_servicio", nombre="consulta pediatrica")["resultado"] == "registrado"
    assert box.sheet.modality == "in_person"  # only one modality offered

    prices = call(box, "consultar_precios")
    assert {p["plan"] for p in prices["planes"]} == {
        "Particular · Tarifa particular", "EPS · Sanitas · Plan Evolución",
    }
    assert call(box, "elegir_plan", nombre="sanitas")["precio"] == "15000"

    slots = call(box, "consultar_horarios", desde=MONDAY.isoformat())
    assert [s["horario"] for s in slots["horarios"]] == [
        "lunes 13 de julio, 09:00", "lunes 13 de julio, 09:30",
    ]
    assert call(box, "elegir_horario", opcion=2)["horario"] == "lunes 13 de julio, 09:30"

    assert call(box, "identificar_paciente", nombre_completo="Laura  Gómez", documento="1020")["paciente"] == "Laura Gómez"

    pending = call(box, "confirmar_reserva", usuario_acepto_resumen=False)
    assert pending["resultado"] == "requiere_aceptacion_del_usuario"
    assert pending["resumen"]["horario"] == "lunes 13 de julio, 09:30"

    created = call(box, "confirmar_reserva", usuario_acepto_resumen=True)
    assert created["resultado"] == "reserva_creada"
    assert created["estado"] == "pendiente de confirmación"
    assert created["total"] == "15000"
    assert box.sheet.booking_id is not None

    session, _ = catalog
    booking = session.scalar(select(Booking))
    assert booking.id == box.sheet.booking_id
    assert booking.created_channel == "telegram"
    assert session.get(Patient, booking.patient_id).full_name == "Laura Gómez"

    assert call(box, "confirmar_reserva", usuario_acepto_resumen=True)["resultado"] == "ya_creada"
    assert session.scalar(select(Booking.id).where(Booking.id != booking.id)) is None


def test_same_service_name_from_two_practitioners_is_ambiguous(catalog):
    box = toolbox(catalog)
    result = call(box, "elegir_servicio", nombre="Medicina general")
    assert result["resultado"] == "ambiguo"
    assert {o["profesional"] for o in result["opciones"]} == {"Dra. Ana Ruiz", "Dr. Luis Mora"}
    assert {o.label for o in box.sheet.offered} == {
        "Medicina general con Dra. Ana Ruiz", "Medicina general con Dr. Luis Mora",
    }
    chosen = call(box, "elegir_servicio", nombre="Medicina general con Dr. Luis Mora")
    assert chosen["resultado"] == "registrado"
    assert box.sheet.service.practitioner_name == "Dr. Luis Mora"


def test_unknown_service_suggests_related_by_stem(catalog):
    box = toolbox(catalog)
    result = call(box, "elegir_servicio", nombre="pediatría")
    assert result["resultado"] == "no_coincide"
    assert [o["nombre"] for o in result["opciones"]] == ["Consulta pediátrica"]
    assert box.sheet.service is None


def test_search_lists_catalog_and_records_offered_options(catalog):
    box = toolbox(catalog)
    result = call(box, "buscar_servicios")
    assert len(result["servicios"]) == 3
    assert len(box.sheet.offered) == 3
    assert call(box, "buscar_servicios", consulta="valoración")["servicios"][0]["nombre"] == "Consulta pediátrica"


def test_order_is_enforced_by_tools_not_prompt(catalog):
    box = toolbox(catalog)
    assert call(box, "consultar_precios")["resultado"] == "falta_servicio"
    assert call(box, "consultar_horarios", desde=MONDAY.isoformat())["resultado"] == "falta_servicio"
    assert call(box, "elegir_horario", opcion=1)["resultado"] == "sin_horarios_mostrados"
    missing = call(box, "confirmar_reserva", usuario_acepto_resumen=True)
    assert missing["resultado"] == "faltan_datos"
    assert missing["faltan"][0] == "servicio"


def test_modality_not_offered_is_rejected(catalog):
    box = toolbox(catalog)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    result = call(box, "elegir_modalidad", modalidad="virtual")
    assert result == {"resultado": "modalidad_no_ofrecida", "modalidades_disponibles": ["presencial"]}


def test_past_dates_and_bad_options_are_rejected(catalog):
    box = toolbox(catalog)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    assert call(box, "consultar_horarios", desde="2026-07-01")["resultado"] == "fecha_pasada"
    assert call(box, "consultar_horarios", desde="mañana")["resultado"] == "argumentos_invalidos"
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    assert call(box, "elegir_horario", opcion=7)["resultado"] == "opcion_invalida"


def test_slot_taken_between_offer_and_choice_is_reported(catalog):
    box = toolbox(catalog)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    other = toolbox(catalog)
    call(other, "elegir_servicio", nombre="Consulta pediátrica")
    call(other, "elegir_plan", nombre="Tarifa particular")
    call(other, "consultar_horarios", desde=MONDAY.isoformat())
    call(other, "elegir_horario", opcion=1)
    call(other, "identificar_paciente", nombre_completo="Otro Paciente")
    assert call(other, "confirmar_reserva", usuario_acepto_resumen=True)["resultado"] == "reserva_creada"

    assert call(box, "elegir_horario", opcion=1)["resultado"] == "horario_ya_no_disponible"
    assert box.sheet.slot is None


def test_slot_taken_at_confirmation_clears_slot(catalog):
    def taken(draft):
        raise SlotTakenError()

    box = toolbox(catalog, creator=taken)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    call(box, "elegir_plan", nombre="Tarifa particular")
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    call(box, "elegir_horario", opcion=1)
    call(box, "identificar_paciente", nombre_completo="Laura Gómez")
    result = call(box, "confirmar_reserva", usuario_acepto_resumen=True)
    assert result["resultado"] == "horario_ya_no_disponible"
    assert box.sheet.slot is None and box.sheet.booking_id is None


def test_patient_requires_full_name(catalog):
    box = toolbox(catalog)
    assert call(box, "identificar_paciente", nombre_completo="Laura")["resultado"] == "falta_nombre_completo"


def test_booking_disabled_without_creator(catalog):
    box = toolbox(catalog, creator=None)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    call(box, "elegir_plan", nombre="Tarifa particular")
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    call(box, "elegir_horario", opcion=1)
    call(box, "identificar_paciente", nombre_completo="Laura Gómez")
    assert call(box, "confirmar_reserva", usuario_acepto_resumen=True)["resultado"] == "reservas_no_habilitadas"


def test_invalid_calls_are_rejected_without_raising(catalog, caplog):
    box = toolbox(catalog)
    assert box.execute("borrar_tenant", "{}") == {"resultado": "herramienta_desconocida"}
    assert box.execute("elegir_servicio", "no es json") == {"resultado": "argumentos_invalidos"}
    assert box.execute("elegir_servicio", "[1, 2]") == {"resultado": "argumentos_invalidos"}
    assert "no es json" not in caplog.text


def test_reset_clears_sheet(catalog):
    box = toolbox(catalog)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    assert call(box, "reiniciar_reserva") == {"resultado": "reiniciada"}
    assert box.sheet.service is None


def test_creator_contract_is_used_with_sheet_values(catalog):
    captured = []

    def fake(draft):
        captured.append(draft)
        return BookingOutcome(booking_id=uuid.uuid4(), status="tentative", total_amount="80000", currency="COP")

    box = toolbox(catalog, creator=fake)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    call(box, "elegir_plan", nombre="Tarifa particular")
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    call(box, "elegir_horario", opcion=1)
    call(box, "identificar_paciente", nombre_completo="Laura Gómez", telefono="3000000000")
    call(box, "confirmar_reserva", usuario_acepto_resumen=True)
    assert captured[0].modality == "in_person"
    assert captured[0].patient.phone == "3000000000"
    assert captured[0].starts_at.hour == 9


def test_choices_are_locked_once_a_booking_exists(catalog):
    box = toolbox(catalog)
    call(box, "elegir_servicio", nombre="Consulta pediátrica")
    call(box, "elegir_plan", nombre="Tarifa particular")
    call(box, "consultar_horarios", desde=MONDAY.isoformat())
    call(box, "elegir_horario", opcion=1)
    call(box, "identificar_paciente", nombre_completo="Laura Gómez")
    call(box, "confirmar_reserva", usuario_acepto_resumen=True)

    call(box, "consultar_horarios", desde=MONDAY.isoformat())  # reading is still allowed
    for name, args in [
        ("elegir_horario", {"opcion": 1}),
        ("elegir_servicio", {"nombre": "Medicina general con Dr. Luis Mora"}),
        ("identificar_paciente", {"nombre_completo": "Otra Persona"}),
    ]:
        assert call(box, name, **args)["resultado"] == "reserva_ya_creada"
    assert box.sheet.booking_id is not None
    session, _ = catalog
    assert session.query(Booking).count() == 1

    assert call(box, "reiniciar_reserva")["resultado"] == "reiniciada"
    assert call(box, "elegir_servicio", nombre="Consulta pediátrica")["resultado"] == "registrado"
