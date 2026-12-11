"""Структурированный результат ИИ-анализа задачи Pyrus.

Используется как JSON Schema для OpenAI Structured Outputs
(client.responses.parse(text_format=TaskAnalysisResult)). Модель не должна
получать возможность вернуть незадокументированные поля — все объекты
запрещают дополнительные свойства (Pydantic strict + additionalProperties).
"""

import enum

from pydantic import BaseModel, ConfigDict, Field


class RequestType(str, enum.Enum):
    INCIDENT = "incident"
    SERVICE_REQUEST = "service_request"
    CHANGE = "change"
    CONSULTATION = "consultation"
    APPROVAL = "approval"
    COMPLAINT = "complaint"
    PROBLEM = "problem"
    OTHER = "other"
    UNKNOWN = "unknown"


class Priority(str, enum.Enum):
    CRITICAL = "critical"
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"
    UNKNOWN = "unknown"


class TaskStatus(str, enum.Enum):
    NEW = "new"
    IN_PROGRESS = "in_progress"
    WAITING_REQUESTER = "waiting_requester"
    WAITING_INTERNAL = "waiting_internal"
    WAITING_EXTERNAL = "waiting_external"
    RESOLVED = "resolved"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class RiskFlag(str, enum.Enum):
    PERSONAL_DATA = "personal_data"
    FINANCIAL_DATA = "financial_data"
    LEGAL_DATA = "legal_data"
    SECURITY_INCIDENT = "security_incident"
    DEADLINE_RISK = "deadline_risk"
    CONFLICT = "conflict"
    INSUFFICIENT_ACCESS = "insufficient_access"
    NONE = "none"


class EvidenceSourceType(str, enum.Enum):
    FIELD = "field"
    COMMENT = "comment"


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: EvidenceSourceType
    source_id: str = Field(description="ID поля или ID комментария, на который ссылается вывод")
    field_name: str | None = None
    reason: str
    excerpt: str = Field(description="Точная цитата из предоставленных данных (redacted)")


class DataQuality(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sufficient: bool
    missing: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)


class TaskAnalysisResult(BaseModel):
    """Единственный допустимый формат вывода OpenAI для анализа одной задачи."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    task_id: int
    summary: str
    request_type: RequestType
    service: str | None = None
    category: str | None = None
    priority: Priority
    status: TaskStatus
    problem_statement: str | None = None
    result: str | None = None
    root_cause: str | None = None
    blockers: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    risk_flags: list[RiskFlag] = Field(default_factory=list)
    data_quality: DataQuality
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)
