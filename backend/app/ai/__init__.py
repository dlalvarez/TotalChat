"""Tenant-scoped AI provider abstractions for TotalChat."""

from app.ai.agent_runtime import BookingAgentInvoker, ConversationTurnResult
from app.ai.booking_sheet import BookingSheet
from app.ai.booking_tools import BookingToolbox
from app.ai.availability_tools import (
    AvailabilityRepository,
    AvailabilityRequest,
    AvailabilityToolResult,
    AvailabilityTools,
    AvailableSlot,
    SQLAlchemyAvailabilityRepository,
)
from app.ai.appointment_tools import (
    AppointmentRepository,
    AppointmentRequest,
    AppointmentResult,
    AppointmentTools,
    SQLAlchemyAppointmentRepository,
)
from app.ai.openai_compatible_provider import OpenAICompatibleProvider
from app.ai.payment_tools import (
    PaymentMethodOption,
    PaymentPreparationRequest,
    PaymentRepository,
    PaymentStatusRequest,
    PaymentToolResult,
    PaymentTools,
    SQLAlchemyPaymentRepository,
)
from app.ai.pricing_tools import (
    PriceQuote,
    PriceRecord,
    PricingOptionsRequest,
    PricingRepository,
    PricingRequest,
    PricingToolResult,
    PricingTools,
    SQLAlchemyPricingRepository,
)
from app.ai.providers import (
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingsProvider,
    LLMMessage,
    LLMProvider,
    LLMResponse,
    create_embeddings_provider,
    create_llm_provider,
)
from app.ai.semantic_documents import SemanticDocument
from app.ai.service_tools import (
    SQLAlchemyServiceRepository,
    ServiceDetail,
    ServiceListRequest,
    ServiceRecord,
    ServiceRepository,
    ServiceSearchRequest,
    ServiceSummary,
    ServiceToolResult,
    ServiceTools,
)

__all__ = [
    "BookingAgentInvoker",
    "BookingSheet",
    "BookingToolbox",
    "ConversationTurnResult",
    "AppointmentRepository",
    "AppointmentRequest",
    "AppointmentResult",
    "AppointmentTools",
    "AvailabilityRepository",
    "AvailabilityRequest",
    "AvailabilityToolResult",
    "AvailabilityTools",
    "AvailableSlot",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "EmbeddingsProvider",
    "LLMMessage",
    "LLMProvider",
    "LLMResponse",
    "OpenAICompatibleProvider",
    "PaymentMethodOption",
    "PaymentPreparationRequest",
    "PaymentRepository",
    "PaymentStatusRequest",
    "PaymentToolResult",
    "PaymentTools",
    "PriceQuote",
    "PriceRecord",
    "PricingOptionsRequest",
    "PricingRepository",
    "PricingRequest",
    "PricingToolResult",
    "PricingTools",
    "SemanticDocument",
    "SQLAlchemyServiceRepository",
    "SQLAlchemyAppointmentRepository",
    "SQLAlchemyAvailabilityRepository",
    "SQLAlchemyPricingRepository",
    "SQLAlchemyPaymentRepository",
    "ServiceDetail",
    "ServiceListRequest",
    "ServiceRecord",
    "ServiceRepository",
    "ServiceSearchRequest",
    "ServiceSummary",
    "ServiceToolResult",
    "ServiceTools",
    "create_embeddings_provider",
    "create_llm_provider",
]
