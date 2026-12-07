"""Tools the conversational agent uses to read the catalog and fill the sheet.

Read tools query the tenant catalog. Write tools validate against it and are the
only code that changes the :class:`BookingSheet`. Every tool returns plain facts
(a ``resultado`` code plus data) and never instructions on how to phrase a reply.
No identifier ever leaves this module towards the model.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
from typing import Any
import unicodedata
from uuid import UUID

from app.ai.availability_tools import AvailabilityRequest, AvailabilityTools
from app.ai.booking_sheet import (
    BOOKING_STATUS_LABELS,
    BookingSheet,
    OfferedOption,
    SheetPatient,
    SheetPayerPlan,
    SheetService,
    SheetSlot,
)
from app.ai.pricing_tools import PriceQuote, PricingOptionsRequest, PricingTools
from app.ai.providers import LLMToolDefinition
from app.ai.service_tools import ServiceListRequest, ServiceSummary, ServiceTools


logger = logging.getLogger(__name__)

MAX_SLOT_RANGE_DAYS = 14
MAX_LISTED = 10
_MODALITY_BY_WORD = {
    "presencial": "in_person", "in_person": "in_person", "consultorio": "in_person",
    "virtual": "virtual", "telemedicina": "virtual", "videollamada": "virtual",
}
_MODALITY_LABELS = {"in_person": "presencial", "virtual": "virtual"}
_LOCKED_AFTER_BOOKING = frozenset({
    "elegir_servicio", "elegir_modalidad", "elegir_plan", "elegir_horario", "identificar_paciente",
})


# ---- booking creation port ------------------------------------------------


@dataclass(frozen=True, slots=True)
class BookingDraft:
    """Everything needed to create a tentative booking, taken from the sheet."""

    practitioner_service_id: UUID
    payer_plan_id: UUID
    modality: str
    starts_at: datetime
    location_id: UUID | None
    room_id: UUID | None
    patient: SheetPatient


@dataclass(frozen=True, slots=True)
class BookingOutcome:
    booking_id: UUID
    status: str
    total_amount: str
    currency: str


class SlotTakenError(Exception):
    """The chosen slot was taken between offering and confirming it."""


BookingCreator = Callable[[BookingDraft], BookingOutcome]


# ---- tool catalog ---------------------------------------------------------


def _tool(name: str, description: str, properties: dict[str, Any] | None = None,
          required: tuple[str, ...] = ()) -> LLMToolDefinition:
    return LLMToolDefinition(
        name=name,
        description=description,
        parameters={
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    )


TOOL_DEFINITIONS: tuple[LLMToolDefinition, ...] = (
    _tool(
        "buscar_servicios",
        "Lista los servicios reales disponibles, con profesional, duración y modalidades. "
        "Sin consulta devuelve el catálogo.",
        {"consulta": {"type": "string", "maxLength": 200}},
    ),
    _tool(
        "elegir_servicio",
        "Registra el servicio que el usuario decidió. Úsala solo cuando el usuario haya "
        "elegido; si duda, pregúntale primero.",
        {"nombre": {"type": "string", "maxLength": 300}},
        ("nombre",),
    ),
    _tool(
        "elegir_modalidad",
        "Registra si la cita es presencial o virtual.",
        {"modalidad": {"type": "string", "enum": ["presencial", "virtual"]}},
        ("modalidad",),
    ),
    _tool(
        "consultar_precios",
        "Lista los planes o formas de pago y el precio del servicio elegido.",
    ),
    _tool(
        "elegir_plan",
        "Registra el plan o forma de pago que el usuario eligió.",
        {"nombre": {"type": "string", "maxLength": 300}},
        ("nombre",),
    ),
    _tool(
        "consultar_horarios",
        "Busca horarios libres del servicio elegido entre dos fechas (formato AAAA-MM-DD, "
        f"máximo {MAX_SLOT_RANGE_DAYS} días).",
        {
            "desde": {"type": "string", "format": "date"},
            "hasta": {"type": "string", "format": "date"},
        },
        ("desde",),
    ),
    _tool(
        "elegir_horario",
        "Registra el horario que el usuario eligió, por su número en la última lista de "
        "horarios mostrada.",
        {"opcion": {"type": "integer", "minimum": 1, "maximum": MAX_LISTED}},
        ("opcion",),
    ),
    _tool(
        "identificar_paciente",
        "Registra los datos de la persona que asistirá a la cita.",
        {
            "nombre_completo": {"type": "string", "maxLength": 200},
            "documento": {"type": "string", "maxLength": 40},
            "telefono": {"type": "string", "maxLength": 40},
        },
        ("nombre_completo",),
    ),
    _tool(
        "confirmar_reserva",
        "Crea la reserva con los datos de la ficha. Úsala solo después de que el usuario "
        "aceptó explícitamente el resumen final.",
        {"usuario_acepto_resumen": {"type": "boolean"}},
        ("usuario_acepto_resumen",),
    ),
    _tool(
        "reiniciar_reserva",
        "Borra la ficha para empezar una reserva nueva.",
    ),
)


class BookingToolbox:
    """Executes the agent's tools for one turn over one booking sheet."""

    def __init__(
        self,
        sheet: BookingSheet,
        *,
        services: ServiceTools,
        pricing: PricingTools,
        availability: AvailabilityTools,
        create_booking: BookingCreator | None,
        today: Callable[[], date],
    ) -> None:
        self.sheet = sheet
        self._services = services
        self._pricing = pricing
        self._availability = availability
        self._create_booking = create_booking
        self._today = today
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "buscar_servicios": self._buscar_servicios,
            "elegir_servicio": self._elegir_servicio,
            "elegir_modalidad": self._elegir_modalidad,
            "consultar_precios": self._consultar_precios,
            "elegir_plan": self._elegir_plan,
            "consultar_horarios": self._consultar_horarios,
            "elegir_horario": self._elegir_horario,
            "identificar_paciente": self._identificar_paciente,
            "confirmar_reserva": self._confirmar_reserva,
            "reiniciar_reserva": self._reiniciar_reserva,
        }

    @property
    def definitions(self) -> tuple[LLMToolDefinition, ...]:
        return TOOL_DEFINITIONS

    def execute(self, name: str, raw_arguments: str | None) -> Mapping[str, Any]:
        handler = self._handlers.get(name)
        if handler is None:
            logger.warning("Booking tool rejected reason=unknown_tool")
            return {"resultado": "herramienta_desconocida"}
        try:
            arguments = json.loads(raw_arguments or "{}")
        except (TypeError, json.JSONDecodeError):
            arguments = None
        if not isinstance(arguments, dict):
            logger.warning("Booking tool rejected reason=invalid_arguments tool=%s", name)
            return {"resultado": "argumentos_invalidos"}
        if self.sheet.booking_id is not None and name in _LOCKED_AFTER_BOOKING:
            # A created booking is real occupancy in the DB. Changing the sheet now
            # would let a second confirmation create a duplicate booking.
            result: dict[str, Any] = {
                "resultado": "reserva_ya_creada",
                "estado": BOOKING_STATUS_LABELS.get(self.sheet.booking_status or "", "registrada"),
            }
        else:
            result = handler(arguments)
        logger.info("Booking tool executed tool=%s resultado=%s", name, result.get("resultado"))
        return result

    # ---- services ------------------------------------------------------

    def _active_services(self) -> tuple[ServiceSummary, ...]:
        return self._services.list_active_services(ServiceListRequest(limit=100)).services

    def _buscar_servicios(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _text(args.get("consulta"))
        services = self._active_services()
        if query:
            matched = [s for s in services if _contains(s, query)]
            services = tuple(matched) or _similar(query, services)
        listed = services[:MAX_LISTED]
        self.sheet.set_offered([OfferedOption(kind="service", label=_service_label(s)) for s in listed])
        return {
            "resultado": "ok" if listed else "sin_resultados",
            "servicios": [_public_service(s) for s in listed],
        }

    def _elegir_servicio(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _text(args.get("nombre"))
        if not query:
            return {"resultado": "argumentos_invalidos"}
        services = self._active_services()
        normalized = _normalize(query)
        exact = [
            s for s in services
            if normalized in {_normalize(s.name), _normalize(_service_label(s))}
        ]
        candidates = exact or [s for s in services if _contains(s, query)]
        if len(candidates) == 1:
            chosen = candidates[0]
            self.sheet.choose_service(SheetService(
                id=chosen.service_id,
                name=chosen.name,
                practitioner_id=chosen.practitioner_id,
                practitioner_name=chosen.practitioner_name,
                organization_id=self._organization_id(chosen),
                duration_minutes=chosen.duration_minutes,
                modalities=tuple(m for m in chosen.modalities if m in _MODALITY_LABELS),
            ))
            self.sheet.set_offered([])
            return {"resultado": "registrado", "servicio": _public_service(chosen)}
        options = candidates or list(_similar(query, services))
        self.sheet.set_offered(
            [OfferedOption(kind="service", label=_service_label(s)) for s in options[:MAX_LISTED]]
        )
        return {
            "resultado": "ambiguo" if candidates else "no_coincide",
            "opciones": [_public_service(s) for s in options[:MAX_LISTED]],
        }

    def _organization_id(self, summary: ServiceSummary) -> UUID:
        detail = self._services.get_service_detail(summary.service_id)
        if detail is None:
            raise LookupError("service vanished between listing and selection")
        return detail.organization_id

    # ---- modality ------------------------------------------------------

    def _elegir_modalidad(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.sheet.service is None:
            return {"resultado": "falta_servicio"}
        modality = _MODALITY_BY_WORD.get(_normalize(_text(args.get("modalidad"))))
        if modality is None:
            return {"resultado": "argumentos_invalidos"}
        allowed = self.sheet.service.modalities
        if allowed and modality not in allowed:
            return {
                "resultado": "modalidad_no_ofrecida",
                "modalidades_disponibles": [_MODALITY_LABELS[m] for m in allowed],
            }
        self.sheet.choose_modality(modality)  # type: ignore[arg-type]
        return {"resultado": "registrado", "modalidad": _MODALITY_LABELS[modality]}

    # ---- pricing -------------------------------------------------------

    def _quotes(self) -> tuple[PriceQuote, ...]:
        assert self.sheet.service is not None
        return self._pricing.get_pricing_options(
            PricingOptionsRequest(self.sheet.service.id, as_of=self._today())
        ).prices

    def _consultar_precios(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.sheet.service is None:
            return {"resultado": "falta_servicio"}
        quotes = self._quotes()[:MAX_LISTED]
        self.sheet.set_offered([OfferedOption(kind="payer_plan", label=_plan_label(q)) for q in quotes])
        return {
            "resultado": "ok" if quotes else "sin_precios_configurados",
            "planes": [
                {"plan": _plan_label(q), "precio": _amount(q.amount), "moneda": q.currency}
                for q in quotes
            ],
        }

    def _elegir_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.sheet.service is None:
            return {"resultado": "falta_servicio"}
        query = _normalize(_text(args.get("nombre")))
        if not query:
            return {"resultado": "argumentos_invalidos"}
        quotes = self._quotes()
        exact = [q for q in quotes if query in {
            _normalize(_plan_label(q)), _normalize(q.payer_plan_name), _normalize(q.payer_name),
        }]
        candidates = exact or [q for q in quotes if query in _normalize(_plan_label(q))]
        if len(candidates) != 1:
            options = candidates or list(quotes)
            self.sheet.set_offered(
                [OfferedOption(kind="payer_plan", label=_plan_label(q)) for q in options[:MAX_LISTED]]
            )
            return {
                "resultado": "ambiguo" if candidates else "no_coincide",
                "opciones": [_plan_label(q) for q in options[:MAX_LISTED]],
            }
        quote = candidates[0]
        self.sheet.choose_payer_plan(SheetPayerPlan(
            id=quote.payer_plan_id,
            label=_plan_label(quote),
            amount=_amount(quote.amount),
            currency=quote.currency,
        ))
        self.sheet.set_offered([])
        return {
            "resultado": "registrado",
            "plan": _plan_label(quote),
            "precio": _amount(quote.amount),
            "moneda": quote.currency,
        }

    # ---- availability --------------------------------------------------

    def _consultar_horarios(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.sheet.service is None:
            return {"resultado": "falta_servicio"}
        if self.sheet.modality is None:
            return {"resultado": "falta_modalidad"}
        start = _date(args.get("desde"))
        end = _date(args.get("hasta")) or start
        today = self._today()
        if start is None or end is None or end < start:
            return {"resultado": "argumentos_invalidos"}
        if start < today:
            return {"resultado": "fecha_pasada", "hoy": today.isoformat()}
        if (end - start).days >= MAX_SLOT_RANGE_DAYS:
            end = start + timedelta(days=MAX_SLOT_RANGE_DAYS - 1)
        slots = self._slots(start, end)
        offered = [
            OfferedOption(
                kind="slot",
                label=SheetSlot(starts_at=s.starts_at, ends_at=s.ends_at).label(),
                slot=SheetSlot(
                    starts_at=s.starts_at, ends_at=s.ends_at,
                    location_id=s.location_id, room_id=s.room_id,
                ),
            )
            for s in slots[:MAX_LISTED]
        ]
        self.sheet.set_offered(offered)
        return {
            "resultado": "ok" if offered else "sin_disponibilidad",
            "desde": start.isoformat(),
            "hasta": end.isoformat(),
            "horarios": [{"opcion": i, "horario": o.label} for i, o in enumerate(offered, 1)],
        }

    def _slots(self, start: date, end: date):
        service = self.sheet.service
        assert service is not None and self.sheet.modality is not None
        return self._availability.get_available_slots(AvailabilityRequest(
            practitioner_service_id=service.id,
            practitioner_id=service.practitioner_id,
            organization_id=service.organization_id,
            modality=self.sheet.modality,
            starts_on=start,
            ends_on=end,
            slot_limit=MAX_LISTED,
        )).slots

    def _elegir_horario(self, args: dict[str, Any]) -> dict[str, Any]:
        option = args.get("opcion")
        offered_slots = [o for o in self.sheet.offered if o.kind == "slot" and o.slot is not None]
        if not offered_slots:
            return {"resultado": "sin_horarios_mostrados"}
        if not isinstance(option, int) or isinstance(option, bool) or not 1 <= option <= len(offered_slots):
            return {"resultado": "opcion_invalida", "opciones_validas": len(offered_slots)}
        chosen = offered_slots[option - 1].slot
        assert chosen is not None
        day = chosen.starts_at.date()
        still_free = any(
            s.starts_at == chosen.starts_at and s.location_id == chosen.location_id
            for s in self._slots(day, day)
        )
        if not still_free:
            return {"resultado": "horario_ya_no_disponible", "horario": chosen.label()}
        self.sheet.choose_slot(chosen)
        self.sheet.set_offered([])
        return {"resultado": "registrado", "horario": chosen.label()}

    # ---- patient -------------------------------------------------------

    def _identificar_paciente(self, args: dict[str, Any]) -> dict[str, Any]:
        name = " ".join(_text(args.get("nombre_completo")).split())
        if len(name) < 2 or len(name.split()) < 2:
            return {"resultado": "falta_nombre_completo"}
        try:
            patient = SheetPatient(
                full_name=name,
                document_number=_text(args.get("documento")) or None,
                phone=_text(args.get("telefono")) or None,
            )
        except ValueError:
            return {"resultado": "argumentos_invalidos"}
        self.sheet.set_patient(patient)
        return {"resultado": "registrado", "paciente": patient.full_name}

    # ---- booking -------------------------------------------------------

    def _confirmar_reserva(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.sheet.booking_id is not None:
            return {
                "resultado": "ya_creada",
                "estado": BOOKING_STATUS_LABELS.get(self.sheet.booking_status or "", "registrada"),
            }
        missing = self.sheet.missing()
        if missing:
            return {"resultado": "faltan_datos", "faltan": missing}
        if args.get("usuario_acepto_resumen") is not True:
            return {"resultado": "requiere_aceptacion_del_usuario", "resumen": self._summary()}
        if self._create_booking is None:
            return {"resultado": "reservas_no_habilitadas"}
        sheet = self.sheet
        assert sheet.service and sheet.payer_plan and sheet.slot and sheet.patient and sheet.modality
        draft = BookingDraft(
            practitioner_service_id=sheet.service.id,
            payer_plan_id=sheet.payer_plan.id,
            modality=sheet.modality,
            starts_at=sheet.slot.starts_at,
            location_id=sheet.slot.location_id,
            room_id=sheet.slot.room_id,
            patient=sheet.patient,
        )
        try:
            outcome = self._create_booking(draft)
        except SlotTakenError:
            label = sheet.slot.label()
            sheet.slot = None
            return {"resultado": "horario_ya_no_disponible", "horario": label}
        sheet.record_booking(outcome.booking_id, outcome.status)
        return {
            "resultado": "reserva_creada",
            "estado": BOOKING_STATUS_LABELS.get(outcome.status, "registrada"),
            "total": outcome.total_amount,
            "moneda": outcome.currency,
            "resumen": self._summary(),
        }

    def _summary(self) -> dict[str, Any]:
        sheet = self.sheet
        return {
            "servicio": sheet.service.name if sheet.service else None,
            "profesional": sheet.service.practitioner_name if sheet.service else None,
            "modalidad": _MODALITY_LABELS.get(sheet.modality or ""),
            "plan": sheet.payer_plan.label if sheet.payer_plan else None,
            "precio": sheet.payer_plan.amount if sheet.payer_plan else None,
            "moneda": sheet.payer_plan.currency if sheet.payer_plan else None,
            "horario": sheet.slot.label() if sheet.slot else None,
            "paciente": sheet.patient.full_name if sheet.patient else None,
        }

    def _reiniciar_reserva(self, args: dict[str, Any]) -> dict[str, Any]:
        self.sheet.reset()
        return {"resultado": "reiniciada"}


# ---- helpers ----------------------------------------------------------------


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        "".join(c for c in decomposed if not unicodedata.combining(c)).split()
    )


def _service_label(service: ServiceSummary) -> str:
    return f"{service.name} con {service.practitioner_name}" if service.practitioner_name else service.name


def _public_service(service: ServiceSummary) -> dict[str, Any]:
    return {
        "nombre": service.name,
        "profesional": service.practitioner_name,
        "duracion_minutos": service.duration_minutes,
        "modalidades": [_MODALITY_LABELS[m] for m in service.modalities if m in _MODALITY_LABELS],
        "descripcion": service.description,
    }


def _contains(service: ServiceSummary, query: str) -> bool:
    needle = _normalize(query)
    haystack = _normalize(" ".join(
        part for part in (service.name, service.description, service.practitioner_name) if part
    ))
    return bool(needle) and needle in haystack


def _similar(query: str, services: tuple[ServiceSummary, ...]) -> tuple[ServiceSummary, ...]:
    """Services sharing a word stem with the query (pediatría ~ pediátrica)."""

    stems = {token[:5] for token in _normalize(query).split() if len(token) >= 5}
    if not stems:
        return ()
    return tuple(
        s for s in services
        if any(token[:5] in stems for token in _normalize(_service_label(s)).split())
    )


def _plan_label(quote: PriceQuote) -> str:
    parts: list[str] = []
    for part in (quote.payer_type_name, quote.payer_name, quote.payer_plan_name):
        if part and _normalize(part) not in {_normalize(p) for p in parts}:
            parts.append(part)
    return " · ".join(parts)


def _amount(value: object) -> str:
    text = str(value)
    return text[:-3] if text.endswith(".00") else text


def _date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def make_booking_creator(session: Any, tenant_context: Any, *, channel: str) -> BookingCreator:
    """Production creator: a tentative booking through the domain BookingService."""

    from app.services.booking import BookingService
    from app.services.errors import SlotNotAvailable

    def create(draft: BookingDraft) -> BookingOutcome:
        try:
            booking = BookingService(session, tenant_context).create_tentative_booking(
                practitioner_service_id=draft.practitioner_service_id,
                payer_plan_id=draft.payer_plan_id,
                starts_at=draft.starts_at,
                modality=draft.modality,
                patient_data={
                    "full_name": draft.patient.full_name,
                    "document_number": draft.patient.document_number,
                    "phone": draft.patient.phone,
                    "created_from_channel": channel,
                },
                location_id=draft.location_id,
                room_id=draft.room_id,
                created_channel=channel,
            )
        except SlotNotAvailable as exc:
            raise SlotTakenError() from exc
        return BookingOutcome(
            booking_id=booking.id,
            status=booking.status,
            total_amount=_amount(booking.total_amount),
            currency=booking.currency_snapshot,
        )

    return create
