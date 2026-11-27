"""请求 / 响应模型。

为了方便不同调用习惯，关键字段都配置了常见别名（例如
``connection_id`` / ``conn_id`` / ``id``，
``exception_cap`` / ``max_exceptions`` / ``limit``），
Swagger UI 的示例值也已预填，可直接 “Try it out”。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.aliases import AliasChoices


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {"connection_id": "conn-1001", "bucket": 3}
        },
    )

    connection_id: str = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices(
            "connection_id",
            "conn_id",
            "connectionId",
            "connection",
            "conn",
            "id",
            "cid",
        ),
        description="连接号（全局唯一）。数字也会按字符串处理。",
    )

    @field_validator("connection_id", mode="before")
    @classmethod
    def _coerce_connection_id(cls, value: Any) -> Any:
        # Pydantic v2 默认不把 int 强转成 str，这里显式兼容数字连接号。
        if isinstance(value, int):
            return str(value)
        return value

    bucket: int = Field(
        ...,
        ge=0,
        le=7,
        validation_alias=AliasChoices(
            "bucket", "bucket_id", "bucket_no", "hash_bucket", "bucketId"
        ),
        description="接入前已经算好的哈希桶号，取值 0..7。",
    )
    duplicate_policy: Literal["conflict", "existing"] = Field(
        default="conflict",
        validation_alias=AliasChoices(
            "duplicate_policy", "on_duplicate", "duplicate"
        ),
        description=(
            "同号连接处理：conflict（默认）返回 409；"
            "existing 幂等返回已存在连接（桶号必须一致）。"
        ),
    )


class RebalanceRequest(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {
                "target_counts": [4, 2, 2],
                "exception_cap": 2,
                "mode": "exact",
                "dry_run": False,
            }
        },
    )

    target_counts: list[int] = Field(
        ...,
        validation_alias=AliasChoices(
            "target_counts",
            "target_bucket_counts",
            "target_buckets",
            "bucket_counts",
            "target_count",
            "targets",
            "target",
            "counts",
        ),
        description=(
            "各上联口的目标桶数，长度 3，按端口 0/1/2 排列。"
            "exact 模式下三项之和必须为 8；也支持 "
            '{"0":4,"1":2,"2":2} 这样的端口键对象。'
        ),
    )

    @field_validator("target_counts", mode="before")
    @classmethod
    def _coerce_target_counts(cls, value: Any) -> Any:
        # 允许 {"0":4,"p1":2,...} 字典与 "4,2,2" 字符串等宽松形式。
        try:
            if isinstance(value, dict):
                out = [0] * 3
                for key, raw in value.items():
                    text = str(key).strip().lower()
                    for prefix in ("uplink-", "uplink", "port-", "port", "p"):
                        if text.startswith(prefix):
                            text = text[len(prefix) :]
                            break
                    out[int(text)] = int(raw)
                return out
            if isinstance(value, str):
                return [int(x) for x in value.split(",") if x.strip()]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"cannot parse target_counts: {exc}") from exc
        return value
    exception_cap: Optional[int] = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices(
            "exception_cap",
            "max_exceptions",
            "exception_limit",
            "max_exception",
            "exception_threshold",
            "max_exception_count",
            "cap",
            "limit",
            "threshold",
        ),
        description="例外上限；最少例外不超过它才启用新表，否则保留原表。",
    )
    mode: Literal["exact", "at_least", "minimum"] = Field(
        default="exact",
        validation_alias=AliasChoices("mode", "count_mode", "target_mode"),
        description=(
            "exact=每口桶数必须恰好等于目标（默认，总和须为 8）；"
            "at_least=每口至少达到目标（总和可小于 8，余量自由分配）。"
        ),
    )
    dry_run: bool = Field(
        default=False,
        validation_alias=AliasChoices("dry_run", "preview", "plan_only"),
        description="为 true 时只试算并返回候选表，不改动在用桶表。",
    )
    plan_delay_ms: float = Field(
        default=0.0,
        ge=0,
        le=10000,
        validation_alias=AliasChoices("plan_delay_ms", "delay_ms"),
        description=(
            "演练/测试钩子：快照选表后、生效重算前注入的毫秒延迟，"
            "用于演示选表窗口内连接接入/结束。正常使用保持 0。"
        ),
    )


class ResetRequest(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {"initial_table": [0, 1, 2, 0, 1, 2, 0, 1]}
        },
    )
    initial_table: Optional[list[int]] = Field(
        default=None,
        validation_alias=AliasChoices("initial_table", "table"),
        description="可选：重置后使用的初始桶表（8 个 0..2）。",
    )
    close_inspections: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "close_inspections", "reset_inspections", "clear_cursors"
        ),
        description=(
            "默认 false：重置后已开巡检游标仍可重读原页（需求保证）。"
            "true 时额外关闭全部巡检并释放名额（主要供测试隔离）。"
        ),
    )


class InspectionCreate(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {"page_size": 2, "page": 1, "label": "值班巡检"}
        },
    )

    page_size: int = Field(
        default=20,
        ge=1,
        validation_alias=AliasChoices(
            "page_size",
            "pageSize",
            "per_page",
            "perPage",
            "size",
            "limit",
            "page_limit",
        ),
        description="每页明细条数；开启后固定，翻页一直沿用。",
    )
    page: int = Field(
        default=1,
        validation_alias=AliasChoices(
            "page", "page_no", "pageNo", "page_number", "pageNumber", "p"
        ),
        description="开启时一并返回的页码，1 基，默认第 1 页。",
    )
    page_index: Optional[int] = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices("page_index", "pageIndex", "page_idx"),
        description="0 基页码（与 page 二选一，主要兼容 0 基分页习惯）。",
    )
    inspection_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "inspection_id", "cursor_id", "cursor", "id", "name"
        ),
        description="一般省略，由服务端生成游标 ID；如需自定义可传入（冲突返回 409）。",
    )
    label: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("label", "note", "name_tag"),
        description="可选备注，仅用于 /docs 走查展示。",
    )


class InspectionPageRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    page: int = Field(
        default=1,
        validation_alias=AliasChoices(
            "page", "page_no", "pageNo", "page_number", "pageNumber", "p"
        ),
        description="要读取的页码，1 基。",
    )
    page_index: Optional[int] = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices("page_index", "pageIndex", "page_idx"),
        description="0 基页码。",
    )
    inspection_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("inspection_id", "cursor_id", "cursor", "id"),
        description="RPC 风格 POST /inspections/page 时在 body 里给游标 ID。",
    )


class InspectionLimitRequest(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={"example": {"max_records": 100}},
    )

    max_records: Optional[int] = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices(
            "max_records",
            "inspection_record_limit",
            "inspection_max_records",
            "record_limit",
            "limit",
            "quota",
            "inspection_quota",
            "max_retained_records",
        ),
        description="全部巡检合计可保留的去重连接记录上限；同次接入被多巡检共用只算一条。",
    )
