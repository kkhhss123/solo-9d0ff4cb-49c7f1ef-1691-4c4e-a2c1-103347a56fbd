"""巡检游标子系统的兼容导入入口。

核心实现位于 :mod:`app.ecmp`（与 ``SwitchState`` 的锁和名额核算放在一起，
保证“固化 + 名额校验 + 引用登记”是同一个原子临界区）。本模块只做再导出，
方便按领域模块名导入::

    from app.inspections import InspectionCursor, InspectionQuotaExceeded
"""

from __future__ import annotations

from .ecmp import (
    DEFAULT_INSPECTION_RECORD_LIMIT,
    Inspection,
    InspectionCursor,
    InspectionError,
    InspectionExists,
    InspectionNotFound,
    InspectionQuotaExceeded,
    InspectionSnapshot,
    InvalidPage,
    InvalidPageSize,
    Patrol,
    SwitchState,
    connection_sort_key,
    natural_sort_key,
    normalize_page_number,
    resolve_inspection_limit,
)

# 常见命名：巡检管理器本质就是带锁、带引用计数的 SwitchState。
InspectionManager = SwitchState
CursorManager = SwitchState

__all__ = [
    "DEFAULT_INSPECTION_RECORD_LIMIT",
    "Inspection",
    "InspectionCursor",
    "InspectionError",
    "InspectionExists",
    "InspectionManager",
    "CursorManager",
    "InspectionNotFound",
    "InspectionQuotaExceeded",
    "InspectionSnapshot",
    "InvalidPage",
    "InvalidPageSize",
    "Patrol",
    "SwitchState",
    "connection_sort_key",
    "natural_sort_key",
    "normalize_page_number",
    "resolve_inspection_limit",
]
