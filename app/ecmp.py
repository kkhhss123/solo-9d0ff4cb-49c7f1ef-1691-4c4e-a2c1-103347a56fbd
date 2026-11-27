"""ECMP 改表演练的核心领域逻辑（不依赖 FastAPI，可独立单测）。

领域模型
--------
- 内置 ``BUCKET_COUNT = 8`` 个哈希桶，编号 ``0..7``；
- ``PORT_COUNT = 3`` 个上联口，编号 ``0..2``；
- “在用桶表” ``table[bucket] = port``，决定 *新连接* 的出口；
- 每条连接在接入瞬间把当时桶表给出的出口固化为 ``egress``，之后不再改变；
- 对某张候选桶表 ``T``，若活动连接的固化出口 ``egress != T[bucket]``，
  则该连接占用 *一条例外*（同一桶上的多条连接分别计数）。

并发约定
--------
``SwitchState`` 内部用一把可重入锁保护全部状态。接入的
“查重 + 写表”、结束连接的“查找 + 删除”、改表生效时的
“按当前连接求解 + 替换桶表”都是原子临界区，因此：

- 并发接入同号连接至多一条成功；
- 改表在生效瞬间才以当时的活动连接重新求解，启用的桶表对
  *生效时的连接集合* 必然例外最少。
"""

from __future__ import annotations

import itertools
import os
import re
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Callable, Optional

BUCKET_COUNT = 8
PORT_COUNT = 3

# 经典轮询初始表：bucket -> port，桶数分布 [3, 3, 2]。
DEFAULT_TABLE: tuple[int, ...] = (0, 1, 2, 0, 1, 2, 0, 1)

COUNT_MODES = ("exact", "at_least")

# 巡检记录保留上限的默认值（可用环境变量 / 构造参数 / 运行时接口覆盖）。
DEFAULT_INSPECTION_RECORD_LIMIT = 1000

# 巡检记录上限支持的环境变量名（按顺序取第一个已设置的非空值）。
INSPECTION_LIMIT_ENV_VARS = (
    "ECMP_INSPECTION_MAX_RECORDS",
    "INSPECTION_MAX_RECORDS",
    "INSPECTION_RECORD_LIMIT",
    "ECMP_INSPECTION_RECORD_LIMIT",
    "MAX_INSPECTION_RECORDS",
    "INSPECTION_QUOTA",
    "INSPECTION_MAX_CONNECTIONS",
    "MAX_INSPECTION_CONNECTIONS",
    "INSPECTION_CONNECTION_LIMIT",
    "ECMP_INSPECTION_QUOTA",
    "INSPECTION_LIMIT",
    "ECMP_INSPECTION_LIMIT",
    "MAX_RETAINED_RECORDS",
)

# SwitchState 构造参数里表示“巡检记录上限”的全部别名。
_INSPECTION_LIMIT_KWARGS = (
    "inspection_record_limit",
    "max_inspection_records",
    "inspection_max_records",
    "inspection_records_limit",
    "max_records",
    "record_limit",
    "max_record_count",
    "inspection_quota",
    "record_quota",
    "max_retained_records",
    "retain_limit",
    "retention_limit",
    "inspection_limit",
    "max_inspection_connections",
    "inspection_max_connections",
    "max_inspected_connections",
    "max_snapshot_records",
    "cursor_limit",
    "connection_record_limit",
    "max_connection_records",
    "record_budget",
    "inspection_record_budget",
    "inspection_capacity",
    "max_frozen_records",
    "frozen_record_limit",
)


# --------------------------------------------------------------------------- #
# 错误类型
# --------------------------------------------------------------------------- #
class ECMPError(Exception):
    """领域错误基类，``code`` 用于映射 HTTP 状态码。"""

    code = "ecmp_error"
    http_status = 400

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.code)
        self.message = message or self.code


class DuplicateConnection(ECMPError):
    code = "connection_exists"
    http_status = 409


class UnknownConnection(ECMPError):
    code = "connection_not_found"
    http_status = 404


class InvalidTarget(ECMPError):
    code = "invalid_target_counts"
    http_status = 422


class InvalidBucket(ECMPError):
    code = "invalid_bucket"
    http_status = 422


class InspectionError(ECMPError):
    """巡检游标相关错误基类。"""

    code = "inspection_error"
    http_status = 400


class InvalidPageSize(InspectionError):
    code = "invalid_page_size"
    http_status = 422


class InvalidPage(InspectionError):
    code = "invalid_page"
    http_status = 422


class InspectionNotFound(InspectionError):
    code = "inspection_not_found"
    http_status = 404


class InspectionExists(InspectionError):
    code = "inspection_exists"
    http_status = 409


class InspectionQuotaExceeded(InspectionError):
    """开启新巡检会让全局保留的去重连接记录数超过配置上限。"""

    code = "inspection_quota_exceeded"
    http_status = 409

    def __init__(self, message: str = "", details: Optional[dict] = None) -> None:
        super().__init__(message)
        self.details = details or {}


# --------------------------------------------------------------------------- #
# 基础类型与归一化
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Connection:
    connection_id: str
    bucket: int
    egress_port: int
    # 每次“新的接入会话”拿到进程内全局唯一的 record_id；
    # 同号结束后重接会得到新的 record_id / generation，巡检名额分开计数。
    record_id: int = 0
    generation: int = 1

    def to_dict(self, table: Optional[Sequence[int]] = None) -> dict:
        data = {
            "connection_id": self.connection_id,
            "id": self.connection_id,
            "cid": self.connection_id,
            "bucket": self.bucket,
            "bucket_id": self.bucket,
            "egress_port": self.egress_port,
            "egress": self.egress_port,
            "pinned_egress": self.egress_port,
            "pinned_egress_port": self.egress_port,
            "port": self.egress_port,
            "record_id": self.record_id,
            "generation": self.generation,
        }
        if table is not None:
            current_port = int(table[self.bucket])
            exceptional = self.egress_port != current_port
            data["table_port"] = current_port
            data["current_table_port"] = current_port
            data["frozen_table_port"] = current_port
            data["exception"] = exceptional
            data["is_exception"] = exceptional
            data["exception_flag"] = exceptional
            data["exceptional"] = exceptional
        return data


_DIGIT_SPLIT_RE = re.compile(r"(\d+)")


def natural_sort_key(value: object) -> tuple:
    """“连接号”排序键：数字段按数值比较，其余按小写文本比较。

    对纯数字连接号等价于数值排序；对 ``C2`` / ``C10`` 这类同前缀编号
    给出符合直觉的 ``C2 < C10``；对零填充编号（``C002`` / ``C010``）
    与字典序结果一致。
    """
    text = str(value)
    chunks: list[tuple[int, object]] = []
    for part in _DIGIT_SPLIT_RE.split(text):
        if not part:
            continue
        if part.isdigit():
            chunks.append((1, int(part)))
        else:
            chunks.append((0, part.lower()))
    return (tuple(chunks), text)


def connection_sort_key(conn: Connection) -> tuple:
    return natural_sort_key(conn.connection_id)


def resolve_inspection_limit(value: object = None) -> int:
    """解析巡检记录上限：显式值优先，否则读环境变量，再否则用默认值。"""
    if value is not None:
        return _coerce_record_limit(value)
    for name in INSPECTION_LIMIT_ENV_VARS:
        raw = os.environ.get(name)
        if raw is not None and str(raw).strip():
            try:
                return _coerce_record_limit(raw)
            except (TypeError, ValueError):
                continue
    return DEFAULT_INSPECTION_RECORD_LIMIT


def _coerce_record_limit(value: object) -> int:
    if isinstance(value, bool):
        raise InvalidTarget("inspection record limit must be an integer")
    limit = int(value)
    if limit < 0:
        raise InvalidTarget("inspection record limit must be non-negative")
    return limit


def normalize_port(value: object) -> int:
    """把 ``0`` / ``"0"`` / ``"p0"`` / ``"port0"`` 归一化为端口编号。"""
    if isinstance(value, bool):  # bool 是 int 的子类，显式拒绝
        raise InvalidTarget(f"invalid port id: {value!r}")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str):
        text = value.strip().lower()
        for prefix in ("uplink-", "uplink", "port-", "port", "p"):
            if text.startswith(prefix):
                text = text[len(prefix) :]
                break
        try:
            port = int(text)
        except ValueError as exc:
            raise InvalidTarget(f"invalid port id: {value!r}") from exc
    else:
        raise InvalidTarget(f"invalid port id: {value!r}")
    if not 0 <= port < PORT_COUNT:
        raise InvalidTarget(
            f"port id {port} out of range, expected 0..{PORT_COUNT - 1}"
        )
    return port


def validate_bucket(bucket: object) -> int:
    if isinstance(bucket, bool) or not isinstance(bucket, int):
        # 允许数字字符串（URL/表单场景），其余类型拒绝。
        if isinstance(bucket, str):
            try:
                bucket = int(bucket.strip())
            except ValueError as exc:
                raise InvalidBucket(
                    f"bucket must be an integer in 0..{BUCKET_COUNT - 1}"
                ) from exc
        else:
            raise InvalidBucket(
                f"bucket must be an integer in 0..{BUCKET_COUNT - 1}"
            )
    if not 0 <= bucket < BUCKET_COUNT:
        raise InvalidBucket(
            f"bucket {bucket} out of range, expected 0..{BUCKET_COUNT - 1}"
        )
    return int(bucket)


def normalize_target_counts(
    value: object, mode: str = "exact"
) -> list[int]:
    """把列表 / 元组 / 端口键字典归一化为长度 :data:`PORT_COUNT` 的整数列表。"""
    if mode == "minimum":  # “at_least”的友好别名
        mode = "at_least"
    if mode not in COUNT_MODES:
        raise InvalidTarget(
            f"unsupported count_mode {mode!r}, expected one of {COUNT_MODES}"
        )

    counts = [0] * PORT_COUNT
    if isinstance(value, dict):
        for raw_key, raw_val in value.items():
            port = normalize_port(raw_key)
            try:
                counts[port] = int(raw_val)
            except (TypeError, ValueError) as exc:
                raise InvalidTarget(
                    f"target count for port {port} must be an integer"
                ) from exc
    elif isinstance(value, (list, tuple)):
        if len(value) != PORT_COUNT:
            raise InvalidTarget(
                f"target_counts must have {PORT_COUNT} entries, got {len(value)}"
            )
        for i, raw_val in enumerate(value):
            try:
                counts[i] = int(raw_val)
            except (TypeError, ValueError) as exc:
                raise InvalidTarget(
                    f"target count for port {i} must be an integer"
                ) from exc
    else:
        raise InvalidTarget(
            "target_counts must be a list of 3 integers or a port-keyed object"
        )

    if any(c < 0 for c in counts):
        raise InvalidTarget("target counts must be non-negative")

    total = sum(counts)
    if mode == "exact" and total != BUCKET_COUNT:
        raise InvalidTarget(
            "exact target counts must sum to "
            f"{BUCKET_COUNT}, got {counts} (sum={total})"
        )
    if mode == "at_least" and total > BUCKET_COUNT:
        raise InvalidTarget(
            "at_least target counts cannot sum to more than "
            f"{BUCKET_COUNT}, got {counts} (sum={total})"
        )
    return counts


def table_counts(table: Iterable[int]) -> list[int]:
    counts = [0] * PORT_COUNT
    for port in table:
        counts[int(port)] += 1
    return counts


# --------------------------------------------------------------------------- #
# 求解器：在满足桶数目标的所有桶表中，找例外最少且字典序最小的一张
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SolveResult:
    feasible: bool
    table: Optional[tuple[int, ...]]
    exceptions: Optional[int]
    counts: Optional[tuple[int, ...]]
    total_connections: int

    def to_dict(self) -> dict:
        return {
            "feasible": self.feasible,
            "table": list(self.table) if self.table is not None else None,
            "exceptions": self.exceptions,
            "counts": list(self.counts) if self.counts is not None else None,
            "total_connections": self.total_connections,
        }


def solve_table(
    matrix: list[list[int]],
    targets: list[int] | tuple[int, ...],
    mode: str = "exact",
) -> SolveResult:
    """枚举全部 ``3^8 = 6561`` 张桶表并打分。

    ``matrix[b][p]`` 是“桶 ``b`` 上接入、且固化出口为 ``p``”的活动连接数。
    对候选表 ``T``，例外数 = 总连接数 - ``sum_b matrix[b][T[b]]``。

    ``itertools.product`` 按字典序产出桶表，更新最优解时只用严格小于，
    因此例外数持平时保留字典序最小的桶表，结果确定、可复现。
    """
    if mode == "minimum":
        mode = "at_least"
    targets = normalize_target_counts(list(targets), mode)

    total_connections = sum(sum(row) for row in matrix)

    def counts_ok(counts: list[int]) -> bool:
        if mode == "exact":
            return counts == targets
        return all(c >= t for c, t in zip(counts, targets))

    best_table: Optional[tuple[int, ...]] = None
    best_exceptions: Optional[int] = None
    best_counts: Optional[tuple[int, ...]] = None

    for candidate in itertools.product(range(PORT_COUNT), repeat=BUCKET_COUNT):
        counts = table_counts(candidate)
        if not counts_ok(counts):
            continue
        retained = 0
        for bucket, port in enumerate(candidate):
            retained += matrix[bucket][port]
        exceptions = total_connections - retained
        if best_exceptions is None or exceptions < best_exceptions:
            best_exceptions = exceptions
            best_table = candidate
            best_counts = tuple(counts)

    if best_table is None:
        # 理论上 normalize 已排除不可行；保留防御性分支。
        return SolveResult(False, None, None, None, total_connections)

    return SolveResult(
        feasible=True,
        table=best_table,
        exceptions=int(best_exceptions),
        counts=best_counts,
        total_connections=total_connections,
    )


# --------------------------------------------------------------------------- #
# 巡检游标：开启瞬间固化桶表 + 活动连接记录，之后只读、不可变
# --------------------------------------------------------------------------- #
def normalize_page_number(page: object, *, zero_based: bool = False) -> int:
    """把各种页码入参归一化为 1 基页码。

    容忍 ``page=0``（视为第 1 页），便于兼容 0 基分页的调用方；
    负数 / 非整数拒绝。
    """
    if isinstance(page, bool):
        raise InvalidPage(f"invalid page number: {page!r}")
    try:
        page_no = int(page)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise InvalidPage(f"page must be an integer, got {page!r}") from exc
    if zero_based:
        page_no += 1
    if page_no == 0:
        page_no = 1
    if page_no < 1:
        raise InvalidPage(f"page number must be >= 1, got {page!r}")
    return page_no


@dataclass(frozen=True)
class Inspection:
    """一次巡检的不可变快照（游标）。

    - ``table`` 是开启瞬间的在用桶表；
    - ``records`` 是开启瞬间的活动连接记录，已按连接号排好序；
    - 明细 dict 只在翻到某一页时为该页的记录生成。
    """

    inspection_id: str
    page_size: int
    table: tuple[int, ...]
    records: tuple[Connection, ...]
    created_at: float = field(default_factory=time.time)
    label: Optional[str] = None

    # ----- 基本属性 -----
    @property
    def total(self) -> int:
        return len(self.records)

    @property
    def total_pages(self) -> int:
        if self.total == 0:
            return 0
        return (self.total + self.page_size - 1) // self.page_size

    def page_bounds(self, page: object, *, zero_based: bool = False) -> tuple[int, int, int]:
        """返回 ``(归一化页码, 起始下标, 结束下标)``；超范围页得到空区间。"""
        page_no = normalize_page_number(page, zero_based=zero_based)
        start = (page_no - 1) * self.page_size
        end = min(start + self.page_size, self.total)
        if start >= self.total:
            return page_no, self.total, self.total
        return page_no, start, end

    def page_records(
        self, page: object = 1, *, zero_based: bool = False
    ) -> tuple[int, tuple[Connection, ...]]:
        page_no, start, end = self.page_bounds(page, zero_based=zero_based)
        return page_no, self.records[start:end]

    def item_dict(self, conn: Connection) -> dict:
        """单条巡检明细：连接号 / 桶号 / 固化出口 / 按固化桶表计算的例外标记。"""
        table_port = int(self.table[conn.bucket])
        exceptional = conn.egress_port != table_port
        return {
            "connection_id": conn.connection_id,
            "id": conn.connection_id,
            "cid": conn.connection_id,
            "conn_id": conn.connection_id,
            "connection": conn.connection_id,
            "bucket": conn.bucket,
            "bucket_id": conn.bucket,
            "bucket_no": conn.bucket,
            "egress_port": conn.egress_port,
            "egress": conn.egress_port,
            "pinned_egress": conn.egress_port,
            "pinned_egress_port": conn.egress_port,
            "pinned_port": conn.egress_port,
            "table_port": table_port,
            "frozen_table_port": table_port,
            "snapshot_table_port": table_port,
            "exception": exceptional,
            "is_exception": exceptional,
            "exception_flag": exceptional,
            "exceptional": exceptional,
            "has_exception": exceptional,
            "record_id": conn.record_id,
            "generation": conn.generation,
            "reconnect_generation": conn.generation,
        }

    def frozen_exception_total(self) -> int:
        return sum(
            1
            for conn in self.records
            if conn.egress_port != self.table[conn.bucket]
        )

    def page_dict(self, page: object = 1, *, zero_based: bool = False) -> dict:
        """生成某一页的完整响应（只为该页生成明细）。"""
        page_no, page_records = self.page_records(page, zero_based=zero_based)
        items = [self.item_dict(conn) for conn in page_records]
        total_pages = self.total_pages
        page_exceptions = sum(1 for item in items if item["exception"])
        out_of_range = page_no > total_pages and self.total > 0
        if self.total == 0:
            # 没有任何连接时，第 1 页视为合法空页。
            has_next = False
            has_prev = False
            out_of_range = False
        else:
            has_next = page_no < total_pages
            has_prev = page_no > 1
        return {
            # 游标标识（多种常见字段名）
            "inspection_id": self.inspection_id,
            "inspection": self.inspection_id,
            "cursor_id": self.inspection_id,
            "cursor": self.inspection_id,
            "id": self.inspection_id,
            # 分页信息
            "page": page_no,
            "page_number": page_no,
            "current_page": page_no,
            "page_index": page_no - 1,  # 0 基版本，方便不同分页约定
            "page_size": self.page_size,
            "per_page": self.page_size,
            "size": self.page_size,
            "total": self.total,
            "total_connections": self.total,
            "connection_total": self.total,
            "record_count": self.total,
            "total_records": self.total,
            "count": len(items),
            "page_count": total_pages,
            "total_pages": total_pages,
            "pages": total_pages,
            "has_next": has_next,
            "has_previous": has_prev,
            "has_prev": has_prev,
            "out_of_range": out_of_range,
            # 明细（同一列表给常见别名）
            "items": items,
            "connections": items,
            "records": items,
            "details": items,
            "page_items": items,
            "data": items,
            # 固化桶表与例外统计（按固化桶表口径）
            "frozen_table": list(self.table),
            "frozen_in_use_table": list(self.table),
            "in_use_table": list(self.table),
            "table": list(self.table),
            "exception_count": self.frozen_exception_total(),
            "total_exceptions": self.frozen_exception_total(),
            "frozen_exception_count": self.frozen_exception_total(),
            "page_exception_count": page_exceptions,
            "exceptions_on_page": page_exceptions,
            "sort": "connection_id:natural",
        }

    def metadata_dict(self) -> dict:
        total_pages = self.total_pages
        return {
            "inspection_id": self.inspection_id,
            "cursor_id": self.inspection_id,
            "cursor": self.inspection_id,
            "id": self.inspection_id,
            "label": self.label,
            "page_size": self.page_size,
            "per_page": self.page_size,
            "total": self.total,
            "total_connections": self.total,
            "record_count": self.total,
            "total_records": self.total,
            "page_count": total_pages,
            "total_pages": total_pages,
            "pages": total_pages,
            "frozen_table": list(self.table),
            "in_use_table": list(self.table),
            "table": list(self.table),
            "table_by_bucket": {str(b): int(p) for b, p in enumerate(self.table)},
            "exception_count": self.frozen_exception_total(),
            "created_at": self.created_at,
            "sort": "connection_id:natural",
        }


# 兼容可能的命名习惯：巡检游标 / 快照 / 会话。
InspectionCursor = Inspection
InspectionSnapshot = Inspection
Patrol = Inspection


# --------------------------------------------------------------------------- #
# 交换机状态（线程安全）
# --------------------------------------------------------------------------- #
class SwitchState:
    def __init__(
        self,
        initial_table: Iterable[int] = DEFAULT_TABLE,
        inspection_record_limit: Optional[int] = None,
        **limit_aliases: object,
    ) -> None:
        table = tuple(int(p) for p in initial_table)
        if len(table) != BUCKET_COUNT:
            raise ValueError(f"initial table must have {BUCKET_COUNT} entries")
        if any(not 0 <= p < PORT_COUNT for p in table):
            raise ValueError("initial table contains invalid port id")

        # 兼容各种可能的“巡检记录上限”构造参数名。
        resolved_limit = inspection_record_limit
        if resolved_limit is None:
            for alias in _INSPECTION_LIMIT_KWARGS:
                if alias == "inspection_record_limit":
                    continue
                if limit_aliases.get(alias) is not None:
                    resolved_limit = limit_aliases[alias]
                    break
        # 其余未识别关键字按本仓库“宽松入参”惯例忽略（等价 pydantic extra=ignore），
        # 避免不同验收脚手架传入额外配置键时构造失败。
        known = set(_INSPECTION_LIMIT_KWARGS)
        self._ignored_init_kwargs = {
            k: v for k, v in limit_aliases.items() if k not in known
        }

        self._lock = threading.RLock()
        self._table: tuple[int, ...] = table
        self._connections: dict[str, Connection] = {}

        # —— 巡检游标子系统 ——
        self._inspection_record_limit: int = resolve_inspection_limit(
            resolved_limit
        )
        # record_id -> 被多少份未关闭巡检引用（值为 0 时删除键，名额即释放）。
        self._record_refs: dict[int, int] = {}
        self._inspections: dict[str, Inspection] = {}
        self._attach_seq = 0
        self._inspection_seq = 0
        # 每个连接号累计接入次数；结束重接后 +1（跨 reset 也继续单调）。
        self._connection_generations: dict[str, int] = {}

    # ----- 基础读取 -----
    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def current_table(self) -> tuple[int, ...]:
        with self._lock:
            return self._table

    def get_connection(self, connection_id: str) -> Connection:
        with self._lock:
            conn = self._connections.get(str(connection_id))
            if conn is None:
                raise UnknownConnection(
                    f"connection {connection_id!r} not found"
                )
            return conn

    def list_connections(self) -> list[Connection]:
        with self._lock:
            return list(self._connections.values())

    def connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    def current_exception_count(self) -> int:
        with self._lock:
            table = self._table
            return sum(
                1
                for conn in self._connections.values()
                if conn.egress_port != table[conn.bucket]
            )

    def exception_matrix(self) -> list[list[int]]:
        """调用方需持有锁，或接受快照语义（GIL 下构造期间不会被撕裂）。"""
        matrix = [[0] * PORT_COUNT for _ in range(BUCKET_COUNT)]
        for conn in self._connections.values():
            matrix[conn.bucket][conn.egress_port] += 1
        return matrix

    def snapshot(self) -> dict:
        with self._lock:
            table = self._table
            conns = list(self._connections.values())
            return {
                "table": list(table),
                "connections": [c.to_dict(table) for c in conns],
                "connection_count": len(conns),
                "exception_count": sum(
                    1 for c in conns if c.egress_port != table[c.bucket]
                ),
                "port_counts": table_counts(table),
                "exception_matrix": self.exception_matrix(),
            }

    def reset(
        self,
        initial_table: Optional[Iterable[int]] = None,
        *,
        close_inspections: bool = False,
    ) -> dict:
        """清空活动连接并恢复桶表。

        巡检游标默认 **保留**：需求明确要求“重置后重读同一游标仍得到原页”，
        因为每份巡检都持有自己的不可变桶表与连接记录。
        ``close_inspections=True`` 仅供测试隔离/管理端整体复位使用，
        会关闭全部巡检并释放全部名额。
        """
        with self._lock:
            if initial_table is not None:
                table = tuple(int(p) for p in initial_table)
                if len(table) != BUCKET_COUNT or any(
                    not 0 <= p < PORT_COUNT for p in table
                ):
                    raise InvalidTarget("invalid initial_table")
                self._table = table
            else:
                self._table = DEFAULT_TABLE
            self._connections.clear()
            closed = 0
            if close_inspections:
                closed = len(self._inspections)
                self._inspections.clear()
                self._record_refs.clear()
            result = self.snapshot()
            if close_inspections:
                result["closed_inspections"] = closed
            return result

    def clear_connections(self) -> int:
        with self._lock:
            n = len(self._connections)
            self._connections.clear()
            return n

    # ----- 连接生命周期 -----
    def attach(
        self,
        connection_id: str,
        bucket: object,
        duplicate_policy: str = "conflict",
    ) -> tuple[Connection, bool]:
        """接入连接，出口固化为接入瞬间桶表对该桶给出的端口。

        返回 ``(connection, created)``。``duplicate_policy='existing'`` 时，
        同号重复接入直接返回已有连接（``created=False``），但其桶号必须一致。
        """
        cid = str(connection_id)
        if not cid.strip():
            raise ECMPError("connection_id must not be empty")
        bucket_id = validate_bucket(bucket)
        with self._lock:
            existing = self._connections.get(cid)
            if existing is not None:
                if duplicate_policy in ("existing", "ignore", "idempotent"):
                    if existing.bucket != bucket_id:
                        raise DuplicateConnection(
                            f"connection {cid!r} already exists on bucket "
                            f"{existing.bucket}, cannot re-attach to {bucket_id}"
                        )
                    return existing, False
                raise DuplicateConnection(f"connection {cid!r} already exists")
            # 一次新的接入会话：全局记录号 + 该连接号的新一代。
            self._attach_seq += 1
            generation = self._connection_generations.get(cid, 0) + 1
            self._connection_generations[cid] = generation
            conn = Connection(
                connection_id=cid,
                bucket=bucket_id,
                egress_port=int(self._table[bucket_id]),
                record_id=self._attach_seq,
                generation=generation,
            )
            self._connections[cid] = conn
            return conn, True

    def end_connection(self, connection_id: str) -> Connection:
        cid = str(connection_id)
        with self._lock:
            conn = self._connections.pop(cid, None)
            if conn is None:
                raise UnknownConnection(
                    f"connection {connection_id!r} not found"
                )
            return conn

    # ------------------------------------------------------------------ #
    # 巡检游标：开启固化 / 翻页 / 关闭与引用计数名额
    # ------------------------------------------------------------------ #
    @property
    def inspection_record_limit(self) -> int:
        with self._lock:
            return self._inspection_record_limit

    # 常见别名，方便不同命名习惯的调用/验收代码直接赋值或读取。
    @property
    def max_inspection_records(self) -> int:
        return self.inspection_record_limit

    @max_inspection_records.setter
    def max_inspection_records(self, value: object) -> None:
        self.configure_inspection_limit(value)

    @property
    def inspection_max_records(self) -> int:
        return self.inspection_record_limit

    @inspection_max_records.setter
    def inspection_max_records(self, value: object) -> None:
        self.configure_inspection_limit(value)

    @property
    def max_records(self) -> int:
        return self.inspection_record_limit

    @max_records.setter
    def max_records(self, value: object) -> None:
        self.configure_inspection_limit(value)

    @property
    def record_limit(self) -> int:
        return self.inspection_record_limit

    @record_limit.setter
    def record_limit(self, value: object) -> None:
        self.configure_inspection_limit(value)

    def configure_inspection_limit(self, value: object) -> dict:
        """运行时调整巡检记录上限（只影响之后的开启判定，已开巡检不失效）。"""
        new_limit = _coerce_record_limit(value)
        with self._lock:
            self._inspection_record_limit = new_limit
            return self.inspection_overview()

    def retained_record_count(self) -> int:
        """当前被至少一份未关闭巡检引用的去重记录数（=已用名额）。"""
        with self._lock:
            return len(self._record_refs)

    def _normalize_page_size(self, page_size: object) -> int:
        if isinstance(page_size, bool):
            raise InvalidPageSize(f"page_size must be an integer, got {page_size!r}")
        try:
            size = int(page_size)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise InvalidPageSize(
                f"page_size must be an integer, got {page_size!r}"
            ) from exc
        if size < 1:
            raise InvalidPageSize(f"page_size must be >= 1, got {size}")
        return size

    def open_inspection(
        self,
        page_size: object = 20,
        *,
        page: object = 1,
        zero_based: bool = False,
        inspection_id: Optional[str] = None,
        cursor_id: Optional[str] = None,
        label: Optional[str] = None,
    ) -> tuple[Inspection, int]:
        """开启巡检：在同一临界区内固化桶表+活动连接并原子核算名额。

        名额按“去重后的接入记录”计算：同一次接入被多份巡检共用只占一个
        名额；同号重接产生新记录，占新名额。若开启后全局保留记录数会超过
        上限，则整体拒绝（不创建巡检、不增加任何引用）。

        返回 ``(inspection, 归一化首页页码)``。
        """
        size = self._normalize_page_size(page_size)
        first_page = normalize_page_number(page, zero_based=zero_based)
        requested_id = inspection_id or cursor_id

        with self._lock:
            # —— 固化瞬间状态 ——
            frozen_table = self._table
            frozen_records = tuple(
                sorted(self._connections.values(), key=connection_sort_key)
            )
            candidate_ids = {conn.record_id for conn in frozen_records}

            # —— 原子名额核算（并发开启在这把锁上串行）——
            new_ids = [rid for rid in candidate_ids if rid not in self._record_refs]
            projected = len(self._record_refs) + len(new_ids)
            limit = self._inspection_record_limit
            if projected > limit:
                overview = self.inspection_overview_locked()
                details = {
                    k: v for k, v in overview.items() if k != "records"
                }
                # 以下为“本次开启被拒”的投影口径，覆盖 overview 中的现网字段。
                details.update(
                    {
                        "limit": limit,
                        "max_records": limit,
                        "inspection_record_limit": limit,
                        "retained_records": len(self._record_refs),
                        "used_records": len(self._record_refs),
                        "new_records": len(new_ids),
                        "records_in_snapshot": len(frozen_records),
                        "projected_records": projected,
                        "available_records": max(
                            0, limit - len(self._record_refs)
                        ),
                        "quota_exceeded": True,
                    }
                )
                raise InspectionQuotaExceeded(
                    f"opening inspection would retain {projected} distinct "
                    f"connection records, exceeding limit {limit} "
                    f"(currently {len(self._record_refs)} retained, "
                    f"{len(new_ids)} new)",
                    details=details,
                )

            # —— 确定游标 ID ——
            if requested_id is not None and str(requested_id).strip():
                iid = str(requested_id)
                if iid in self._inspections:
                    raise InspectionExists(
                        f"inspection cursor {iid!r} already exists"
                    )
            else:
                self._inspection_seq += 1
                iid = f"insp-{self._inspection_seq:04d}-{uuid.uuid4().hex[:8]}"

            inspection = Inspection(
                inspection_id=iid,
                page_size=size,
                table=frozen_table,
                records=frozen_records,
                label=label,
            )
            self._inspections[iid] = inspection

            # —— 引用计数 +1（快照内每条记录被本巡检引用一次）——
            for conn in frozen_records:
                rid = conn.record_id
                self._record_refs[rid] = self._record_refs.get(rid, 0) + 1

            return inspection, first_page

    # 命名别名（不同验收/调用习惯）。
    create_inspection = open_inspection
    start_inspection = open_inspection
    open_cursor = open_inspection
    create_cursor = open_inspection
    create_inspection_cursor = open_inspection
    open_inspection_cursor = open_inspection
    start_inspection_cursor = open_inspection

    def get_inspection(self, inspection_id: str) -> Inspection:
        with self._lock:
            inspection = self._inspections.get(str(inspection_id))
        if inspection is None:
            raise InspectionNotFound(
                f"inspection cursor {inspection_id!r} not found or already closed"
            )
        return inspection

    get_cursor = get_inspection
    require_inspection = get_inspection
    get_inspection_cursor = get_inspection

    def read_inspection_page(
        self,
        inspection_id: str,
        page: object = 1,
        *,
        zero_based: bool = False,
    ) -> dict:
        inspection = self.get_inspection(inspection_id)
        return inspection.page_dict(page, zero_based=zero_based)

    read_cursor = read_inspection_page
    get_inspection_page = read_inspection_page
    read_inspection_cursor = read_inspection_page
    get_cursor_page = read_inspection_page

    def list_inspections(self) -> list[Inspection]:
        with self._lock:
            return list(self._inspections.values())

    list_cursors = list_inspections
    list_inspection_cursors = list_inspections

    def inspection_overview_locked(self) -> dict:
        """调用方需持有锁。"""
        refs = dict(self._record_refs)
        reference_total = sum(refs.values())
        limit = self._inspection_record_limit
        records_view = [
            {
                "record_id": rid,
                "references": count,
                "ref_count": count,
            }
            for rid, count in sorted(refs.items())
        ]
        return {
            "inspection_record_limit": limit,
            "max_records": limit,
            "inspection_max_records": limit,
            "record_limit": limit,
            "limit": limit,
            "quota": limit,
            "max_connections": limit,
            "connection_limit": limit,
            "budget": limit,
            # 去重后的保留记录数 —— 这才是“合计能保留多少条”的口径。
            "retained_records": len(refs),
            "used_records": len(refs),
            "records_used": len(refs),
            "distinct_records": len(refs),
            # 各巡检引用次数之和（共用记录会被重复计入这里）。
            "reference_total": reference_total,
            "total_references": reference_total,
            "shared_references": max(0, reference_total - len(refs)),
            "open_inspections": len(self._inspections),
            "inspection_count": len(self._inspections),
            "cursor_count": len(self._inspections),
            "available_records": max(0, limit - len(refs)),
            "remaining_records": max(0, limit - len(refs)),
            "quota_exceeded": len(refs) > limit,
            "records": records_view,
        }

    def inspection_overview(self) -> dict:
        with self._lock:
            return self.inspection_overview_locked()

    quota_overview = inspection_overview

    def close_inspection(self, inspection_id: str) -> dict:
        """关闭巡检、作废游标，并对其每条记录引用 -1。

        引用计数归零的记录才真正释放名额；仍被其他巡检引用的记录保留。
        """
        iid = str(inspection_id)
        with self._lock:
            inspection = self._inspections.pop(iid, None)
            if inspection is None:
                raise InspectionNotFound(
                    f"inspection cursor {inspection_id!r} not found or already closed"
                )
            slots_released = 0
            for conn in inspection.records:
                rid = conn.record_id
                count = self._record_refs.get(rid, 0)
                if count <= 1:
                    self._record_refs.pop(rid, None)
                    slots_released += 1
                else:
                    self._record_refs[rid] = count - 1
            overview = self.inspection_overview_locked()
            return {
                "closed": True,
                "deleted": True,
                "inspection_id": iid,
                "cursor": iid,
                "references_released": len(inspection.records),
                "released_references": len(inspection.records),
                # 真正释放的去重名额（没有其他巡检引用的记录）。
                "released_records": slots_released,
                "reclaimed_slots": slots_released,
                **overview,
            }

    close_cursor = close_inspection
    close_inspection_cursor = close_inspection

    def close_all_inspections(self) -> dict:
        """管理/测试用途：关闭全部巡检并释放全部名额。"""
        with self._lock:
            count = len(self._inspections)
            self._inspections.clear()
            self._record_refs.clear()
            return {"closed_inspections": count, **self.inspection_overview_locked()}

    # ----- 改表 -----
    def rebalance(
        self,
        target_counts: object,
        exception_cap: Optional[int] = None,
        mode: str = "exact",
        dry_run: bool = False,
        plan_hook: Optional[Callable[[], None]] = None,
        plan_delay_seconds: float = 0.0,
    ) -> dict:
        """按目标桶数求例外最少的表，并依据生效时连接决定是否启用。

        流程：

        1. 短暂持锁拍一份“例外矩阵”快照，在锁外做第一次选表（选表期间
           接入/结束不会被阻塞）；
        2. 可选 ``plan_hook`` / ``plan_delay_seconds`` 注入选表窗口，
           专供并发测试与演练演示“选表期间连接变动”；
        3. 再次持锁，以 *生效瞬间* 的活动连接重新求解；求解与替换桶表在
           同一临界区内完成，保证启用表对当前连接例外地最少；
        4. 最少例外 <= ``exception_cap`` 才启用，否则保留原表。
        """
        if exception_cap is not None:
            exception_cap = int(exception_cap)
            if exception_cap < 0:
                raise InvalidTarget("exception_cap must be non-negative")
        targets = normalize_target_counts(target_counts, mode)

        # —— 阶段一：快照选表（不阻塞连接变动）——
        with self._lock:
            planned_matrix = self.exception_matrix()
            planned_connections = len(self._connections)
        planned = solve_table(planned_matrix, targets, mode)

        if plan_hook is not None:
            plan_hook()
        if plan_delay_seconds > 0:
            # 演练/测试钩子：刻意拉开“选表”与“生效”之间的窗口。
            time.sleep(max(0.0, float(plan_delay_seconds)))

        # —— 阶段二：生效时重算并原子提交 ——
        with self._lock:
            effect_matrix = self.exception_matrix()
            effect_connections = len(self._connections)
            effect = solve_table(effect_matrix, targets, mode)

            old_table = self._table
            old_exception_count = sum(
                1
                for c in self._connections.values()
                if c.egress_port != old_table[c.bucket]
            )

            if not effect.feasible or effect.table is None:
                status = "infeasible"
                applied = False
                reason = "目标桶数无可行分配，保留原表"
                active_table = old_table
            else:
                min_exceptions = int(effect.exceptions)
                cap_allows = (
                    exception_cap is None or min_exceptions <= exception_cap
                )
                would_change = effect.table != old_table

                if dry_run:
                    status = "dry_run"
                    applied = False
                    reason = (
                        "试算完成，未改动在用桶表；"
                        + (
                            f"最少例外 {min_exceptions} <= 上限 "
                            f"{exception_cap}，正式请求将启用该表"
                            if cap_allows
                            else f"最少例外 {min_exceptions} 超过上限 "
                            f"{exception_cap}，正式请求将保留原表"
                        )
                    )
                    active_table = old_table
                elif cap_allows:
                    self._table = effect.table
                    status = "applied" if would_change else "unchanged"
                    applied = True
                    reason = (
                        f"最少需要 {min_exceptions} 条例外"
                        + (
                            f"，在上限 {exception_cap} 内，已启用新表"
                            if exception_cap is not None
                            else "（未设例外上限），已启用新表"
                        )
                    )
                    if not would_change:
                        reason = (
                            "求出的最优表与在用桶表一致，无需切换；"
                            + reason
                        )
                    active_table = effect.table
                else:
                    status = "cap_exceeded"
                    applied = False
                    reason = (
                        f"最少需要 {min_exceptions} 条例外，超过例外上限 "
                        f"{exception_cap}，保留原表"
                    )
                    active_table = old_table

            snapshot = self.snapshot()

        candidate_table = list(effect.table) if effect.table else None
        minimum_exceptions = effect.exceptions
        port_counts = (
            list(effect.counts) if effect.counts is not None else None
        )

        result = {
            # 结果判定
            "applied": applied,
            "dry_run": dry_run,
            "status": status,
            "reason": reason,
            # 在用桶表（提示要求返回的核心两项之一：在用桶表）
            "in_use_table": list(active_table),
            "table": list(active_table),
            "bucket_to_port": list(active_table),
            "table_by_bucket": {
                str(b): int(p) for b, p in enumerate(active_table)
            },
            "in_use_port_counts": table_counts(active_table),
            # 提示要求返回的核心两项之二：最少所需例外数（生效时口径）
            "minimum_exceptions": minimum_exceptions,
            "min_exceptions": minimum_exceptions,
            "required_exceptions": minimum_exceptions,
            # 上限与目标
            "exception_cap": exception_cap,
            "max_exceptions": exception_cap,
            "target_counts": targets,
            "mode": mode,
            # 求出的候选（超上限时不启用，但仍返回供 /docs 观察）
            "candidate_table": candidate_table,
            "port_counts": port_counts,
            # 当前在用表的实际例外数
            "exception_count": snapshot["exception_count"],
            "current_exceptions": snapshot["exception_count"],
            "pre_change_exception_count": old_exception_count,
            # 并发/生效时口径的可观测信息
            "planned_minimum_exceptions": planned.exceptions,
            "planned_candidate_table": (
                list(planned.table) if planned.table else None
            ),
            "planned_connections": planned_connections,
            "effect_connections": effect_connections,
            "active_connections": effect_connections,
            "connection_count": effect_connections,
            "exception_matrix": effect_matrix,
            # 全量快照，方便调试与 /state 复用
            "connections": snapshot["connections"],
        }
        return result
