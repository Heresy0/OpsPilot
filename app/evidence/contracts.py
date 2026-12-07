from datetime import datetime, timezone
from typing import Any, Literal, Annotated
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Window(Contract):
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def ordered(self):
        if self.end <= self.start or (self.end - self.start).total_seconds() > 86400:
            raise ValueError("window must be ordered and at most 24 hours")
        return self


class IncidentScope(Window):
    tenant_id: str
    user_id: str
    service: str
    environment: Literal["staging", "production"]
    service_version: str
    allowed_dependencies: tuple[str, ...] = ()


class Ticket(Contract):
    incident_id: str
    title: str = Field(max_length=160)
    symptoms: str = Field(max_length=2000)
    purpose: Literal['diagnosis', 'status_check'] = 'diagnosis'
    scope: IncidentScope


Metric = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[a-z][a-z0-9_]*$')]
Category = Literal["dependency", "configuration", "resource"]


class MetricsArgs(Window):
    metrics: list[Metric] = Field(min_length=1, max_length=7,
        description="每次优先查询 1 到 3 个相关指标，避免样本被截断。排查连接等待时，先将 pool_wait 与 pool_usage、db_cpu 对照，再判断原因。")
    granularity: Literal["1m", "5m"] = "1m"

    @field_validator("metrics")
    @classmethod
    def canonical(cls, value):
        return sorted(set(value))


class LogsArgs(Window):
    category: Category
    level: Literal["INFO", "WARN", "ERROR"] | None = Field(default=None,
        description="精确匹配日志级别。通常省略，指定 ERROR 会排除 WARN 事件记录和 INFO 健康对照。指定级别后查空只说明该类别中没有匹配此级别的记录。")
    error_code: str | None = Field(default=None, max_length=64, pattern=r"^[A-Z0-9_]+$")


class ChangesArgs(Window):
    category: Literal["deployment", "configuration", "scaling"] | None = None


class RunbooksArgs(Contract):
    query: str = Field(min_length=1, max_length=200)
    category: Category | None = None


class IncidentsArgs(Contract):
    symptoms: str = Field(min_length=1, max_length=200)
    error_code: str | None = Field(default=None, max_length=64, pattern=r"^[A-Z0-9_]+$")
    version: str | None = Field(default=None, max_length=40)


class OwnerArgs(Contract):
    alias: str = Field(min_length=1, max_length=80)


class ToolError(Contract):
    code: str
    retryable: bool = False


class ReferenceOption(Contract):
    reference_id: str = Field(pattern=r"^REF_[0-9a-f]{24}$")
    field_path: str = Field(max_length=120)


class Evidence(Contract):
    evidence_id: str
    kind: Literal["observation", "runbook", "past_incident"]
    provider: str
    service: str
    environment: str
    observed_from: datetime
    observed_to: datetime
    retrieved_at: datetime
    payload: dict[str, Any]
    excerpt: str
    locator: str
    data_version: str
    hash: str
    allowed_field_paths: list[str] = Field(default_factory=list, max_length=40)
    reference_options: list[ReferenceOption] = Field(default_factory=list, max_length=40)


class ToolResult(Contract):
    status: Literal["ok", "empty", "error"]
    evidence: list[Evidence] = Field(default_factory=list)
    truncated: bool = False
    error: ToolError | None = None
    sample_order: Literal["source_order", "latest_first"] = "source_order"


class EvidenceRef(Contract):
    evidence_id: str
    field_path: str = Field(max_length=120, description="相对于本条证据 payload 的点分隔字段路径。须从 allowed_field_paths 中选择完全匹配的条目，例如 value、message、team 或 config_summary.pool_max。省略 payload. 前缀和证据 ID。")
    value: Any
    unit: str
    observed_at: datetime
    data_version: str
    quote: str = Field(min_length=1, max_length=1000)


class Finding(Contract):
    statement: str = Field(min_length=1, max_length=500)
    refs: list[EvidenceRef] = Field(min_length=1, max_length=8)


class InvestigationOutput(Contract):
    findings: list[Finding] = Field(default_factory=list, max_length=12)
    tentative_hypotheses: list[str] = Field(default_factory=list, max_length=5)
    missing_information: list[str] = Field(default_factory=list, max_length=8)
    escalation_team: str | None = Field(default=None, max_length=80)


class ReferenceSelection(Contract):
    reference_id: str = Field(pattern=r"^REF_[0-9a-f]{24}$", description="从已观测证据的 reference_options 中选择完全匹配的 reference_id。所有来源字段由服务端填充。")


class SelectedFinding(Contract):
    statement: str = Field(min_length=1, max_length=500)
    refs: list[ReferenceSelection] = Field(min_length=1, max_length=8)


class OwnerReferenceSelection(ReferenceSelection):
    """限制模型只能使用负责人专用引用，普通事实引用不能用于选择负责人。"""


class EscalationSelection(Contract):
    escalation_ref: OwnerReferenceSelection | None = Field(default=None,
        description="从本轮 get_service_owner 观测的 reference_options 中选择 team 字段的引用。团队名称由服务端填充，请勿直接写入。未观测到负责人，或无需升级处理时，填 null。")


class InvestigationSelection(EscalationSelection):
    """约束模型的引用选择，最终公开输出会展开全部引用字段。"""
    findings: list[SelectedFinding] = Field(default_factory=list, max_length=12)
    tentative_hypotheses: list[str] = Field(default_factory=list, max_length=5)
    missing_information: list[str] = Field(default_factory=list, max_length=8)


TOOL_ARGS = {
    "get_service_metrics": MetricsArgs, "get_service_logs": LogsArgs,
    "get_recent_changes": ChangesArgs, "search_runbooks": RunbooksArgs,
    "search_incidents": IncidentsArgs, "get_service_owner": OwnerArgs,
}
INVESTIGATION_TOOLS = frozenset({"get_service_metrics", "get_service_logs", "get_recent_changes", "get_service_owner"})
KNOWLEDGE_TOOLS = frozenset({"search_runbooks", "search_incidents"})
SINGLE_TOOLS = INVESTIGATION_TOOLS | KNOWLEDGE_TOOLS
