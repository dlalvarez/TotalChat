"""The booking sheet: the single backend-owned memory of a booking conversation.

Only write tools (``app.ai.booking_tools``) change it, after validating against
PostgreSQL. The language model reads it through :meth:`BookingSheet.render`, a
short natural-language summary with no internal identifiers. It replaces
``InitialBookingContext``, ``BookingConversationState`` and the booking graph.
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError


logger = logging.getLogger(__name__)

SHEET_VERSION = 1
MAX_OFFERED_OPTIONS = 10
MAX_SUMMARY_CHARS = 1_500

Modality = Literal["in_person", "virtual"]

_MODALITY_LABELS = {"in_person": "presencial", "virtual": "virtual"}
BOOKING_STATUS_LABELS = {
    "tentative": "pendiente de confirmación",
    "pending_payment": "pendiente de pago",
    "pending_payment_evidence": "pendiente del comprobante de pago",
    "pending_manual_payment_review": "pago en revisión",
    "confirmed": "confirmada",
    "confirmed_without_payment": "confirmada",
}
_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


class SheetService(BaseModel):
    """A tenant service as offered by one practitioner (``practitioner_services``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    name: str = Field(min_length=1, max_length=200)
    practitioner_id: UUID
    practitioner_name: str | None = Field(default=None, max_length=200)
    organization_id: UUID
    duration_minutes: int = Field(gt=0)
    modalities: tuple[str, ...] = ()


class SheetPayerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    label: str = Field(min_length=1, max_length=300)
    amount: str
    currency: str = Field(min_length=1, max_length=8)


class SheetSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    starts_at: datetime
    ends_at: datetime
    location_id: UUID | None = None
    room_id: UUID | None = None

    def label(self) -> str:
        return format_slot(self.starts_at)


class SheetPatient(BaseModel):
    """Minimal data the user gave to book; stored in the tenant schema only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    full_name: str = Field(min_length=2, max_length=200)
    document_number: str | None = Field(default=None, max_length=40)
    phone: str | None = Field(default=None, max_length=40)


class OfferedOption(BaseModel):
    """What the assistant last showed the user, so "la segunda" can be resolved."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["service", "slot", "payer_plan"]
    label: str = Field(min_length=1, max_length=300)
    slot: SheetSlot | None = None


class BookingSheet(BaseModel):
    """Persistent, JSON-safe booking memory stored in ``conversation_sessions.state``."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    version: int = SHEET_VERSION
    service: SheetService | None = None
    modality: Modality | None = None
    payer_plan: SheetPayerPlan | None = None
    slot: SheetSlot | None = None
    patient: SheetPatient | None = None
    booking_id: UUID | None = None
    booking_status: str | None = Field(default=None, max_length=64)
    offered: list[OfferedOption] = Field(default_factory=list, max_length=MAX_OFFERED_OPTIONS)
    summary: str | None = Field(default=None, max_length=MAX_SUMMARY_CHARS)
    summarized_messages: int = Field(default=0, ge=0)

    # ---- persistence -------------------------------------------------

    @classmethod
    def load(cls, state: dict[str, Any] | None) -> Self:
        """Build a sheet from stored state, migrating or discarding old formats.

        Never raises: an unreadable state starts an empty sheet and is logged
        with a content-free reason.
        """

        if not state:
            return cls()
        if state.get("version") == SHEET_VERSION:
            try:
                return cls.model_validate(state)
            except ValidationError as exc:
                logger.warning(
                    "Booking sheet discarded reason=invalid_current_version errors=%d",
                    exc.error_count(),
                )
                return cls()
        if "stage" in state or "intent" in state:
            # Pre-rewrite InitialBookingContext. Its selected_service lacks the
            # practitioner and organization the new tools need, so the service is
            # re-resolved by name on the next turn instead of being trusted.
            logger.info("Booking sheet migrated reason=legacy_initial_context")
            return cls()
        logger.warning("Booking sheet discarded reason=unknown_format")
        return cls()

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    # ---- transitions -------------------------------------------------

    def choose_service(self, service: SheetService) -> None:
        """Select a service; everything that depended on the old one is cleared."""

        if self.service is not None and self.service.id == service.id:
            return
        self.service = service
        self.modality = (
            service.modalities[0] if len(service.modalities) == 1
            and service.modalities[0] in _MODALITY_LABELS else None
        )
        self.payer_plan = None
        self.slot = None
        self._clear_booking()

    def choose_modality(self, modality: Modality) -> None:
        if self.modality != modality:
            self.modality = modality
            self.slot = None
            self._clear_booking()

    def choose_payer_plan(self, plan: SheetPayerPlan) -> None:
        if self.payer_plan != plan:
            self.payer_plan = plan
            self._clear_booking()

    def choose_slot(self, slot: SheetSlot) -> None:
        if self.slot != slot:
            self.slot = slot
            self._clear_booking()

    def set_patient(self, patient: SheetPatient) -> None:
        if self.patient != patient:
            self.patient = patient
            self._clear_booking()

    def set_offered(self, options: list[OfferedOption]) -> None:
        self.offered = options[:MAX_OFFERED_OPTIONS]

    def record_booking(self, booking_id: UUID, status: str) -> None:
        self.booking_id = booking_id
        self.booking_status = status

    def reset(self) -> None:
        """Start over, keeping only the conversation summary."""

        summary, summarized = self.summary, self.summarized_messages
        for name in type(self).model_fields:
            setattr(self, name, type(self).model_fields[name].get_default(call_default_factory=True))
        self.summary, self.summarized_messages = summary, summarized

    def _clear_booking(self) -> None:
        self.booking_id = None
        self.booking_status = None

    # ---- queries -----------------------------------------------------

    def missing(self) -> list[str]:
        """Fields still required to create a booking, in the natural order to ask."""

        needed: list[str] = []
        if self.service is None:
            needed.append("servicio")
        if self.modality is None:
            needed.append("modalidad")
        if self.payer_plan is None:
            needed.append("forma de pago o plan")
        if self.slot is None:
            needed.append("fecha y hora")
        if self.patient is None:
            needed.append("datos del paciente")
        return needed

    # ---- prompt rendering --------------------------------------------

    def render(self) -> str:
        """Natural-language view for the model. Never contains identifiers."""

        def value(item: str | None) -> str:
            return item if item else "sin elegir"

        lines = ["FICHA DE LA RESERVA (la mantiene el sistema con tus herramientas; no la inventes)"]
        if self.service is not None:
            practitioner = (
                f" con {self.service.practitioner_name}" if self.service.practitioner_name else ""
            )
            lines.append(
                f"- Servicio: {self.service.name}{practitioner} "
                f"({self.service.duration_minutes} min)"
            )
        else:
            lines.append("- Servicio: sin elegir")
        lines.append(f"- Modalidad: {value(_MODALITY_LABELS.get(self.modality or ''))}")
        lines.append(
            "- Plan o forma de pago: "
            + (
                f"{self.payer_plan.label} ({self.payer_plan.amount} {self.payer_plan.currency})"
                if self.payer_plan else "sin elegir"
            )
        )
        lines.append(f"- Fecha y hora: {self.slot.label() if self.slot else 'sin elegir'}")
        lines.append(
            "- Paciente: " + (self.patient.full_name if self.patient else "sin identificar")
        )
        if self.booking_id is not None:
            status = BOOKING_STATUS_LABELS.get(self.booking_status or "", "registrada")
            lines.append(f"- Reserva creada, estado: {status}")
        missing = self.missing()
        if missing and self.booking_id is None:
            lines.append("Falta: " + ", ".join(missing))
        if self.offered:
            lines.append(
                "Opciones mostradas en el último turno, en orden: "
                + "; ".join(f"{index}) {option.label}" for index, option in enumerate(self.offered, 1))
            )
        if self.summary:
            lines.append(f"Resumen de la conversación anterior: {self.summary}")
        return "\n".join(lines)


def format_slot(starts_at: datetime) -> str:
    """Spanish wall-clock label, e.g. ``martes 9 de diciembre, 08:30``."""

    return (
        f"{_WEEKDAYS[starts_at.weekday()]} {starts_at.day} de "
        f"{_MONTHS[starts_at.month - 1]}, {starts_at:%H:%M}"
    )
