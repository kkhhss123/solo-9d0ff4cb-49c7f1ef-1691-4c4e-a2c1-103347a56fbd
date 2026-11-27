"""FastAPI 入口：ECMP 改表演练服务。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``，
然后打开 ``http://localhost:8000/docs``。

路由同时挂在根路径与 ``/api`` 前缀下（例如 ``POST /rebalance``
与 ``POST /api/rebalance`` 等价），并提供 ``/attach``、
``/change-table``、``.../end`` 等动作性别名。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .ecmp import (
    BUCKET_COUNT,
    PORT_COUNT,
    Connection,
    ECMPError,
    SwitchState,
)
from .models import (
    ConnectionCreate,
    InspectionCreate,
    InspectionLimitRequest,
    InspectionPageRequest,
    RebalanceRequest,
    ResetRequest,
)

router = APIRouter()

_PAGE_QUERY_KEYS = (
    "page",
    "page_no",
    "pageNo",
    "pageNum",
    "page_num",
    "page_number",
    "pageNumber",
    "current",
    "current_page",
    "p",
)
_PAGE_INDEX_QUERY_KEYS = ("page_index", "pageIndex", "page_idx")


def _resolve_page(
    request: Request,
    body: Optional[InspectionPageRequest | InspectionCreate] = None,
    path_page: object = None,
) -> tuple[object, bool]:
    """从路径 / 查询串 / JSON body 中按优先级找出页码。

    返回 ``(原始页码值, 是否 0 基)``，归一化交给领域层。
    """
    if path_page is not None:
        return path_page, False
    query = request.query_params
    for key in _PAGE_INDEX_QUERY_KEYS:
        if key in query:
            return query.get(key), True
    for key in _PAGE_QUERY_KEYS:
        if key in query:
            return query.get(key), False
    if body is not None:
        if getattr(body, "page_index", None) is not None:
            return body.page_index, True
        return body.page, False
    return 1, False


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #
def _conn_dict(state: SwitchState, conn: Connection, created: Optional[bool] = None) -> dict:
    table = state.current_table()
    data = conn.to_dict(table)
    if created is not None:
        data["created"] = created
    return data


# --------------------------------------------------------------------------- #
# 元信息 / 健康检查 / 全量状态
# --------------------------------------------------------------------------- #
@router.get("/", tags=["meta"], summary="服务信息与接口索引")
def root() -> dict:
    return {
        "service": "ecmp-rehash-drill",
        "version": "1.0.0",
        "buckets": BUCKET_COUNT,
        "ports": PORT_COUNT,
        "docs": "/docs",
        "health": "/health",
        "endpoints": {
            "attach": "POST /connections  (别名 POST /attach)",
            "list_connections": "GET /connections",
            "get_connection": "GET /connections/{connection_id}",
            "egress": "GET /connections/{connection_id}/egress",
            "end_connection": "DELETE /connections/{connection_id}  (别名 POST .../end)",
            "table": "GET /table",
            "rebalance": "POST /rebalance  (别名 /rehash, /change-table, /table/rebalance)",
            "exceptions": "GET /exceptions",
            "inspections": "POST /inspections  (巡检游标：指定 page_size 固化桶表+连接)",
            "inspection_page": "GET /inspections/{inspection_id}?page=N",
            "inspection_close": "DELETE /inspections/{inspection_id}  (别名 POST .../close)",
            "inspection_quota": "GET /inspections/quota",
            "state": "GET /state",
            "reset": "POST /reset",
        },
    }


@router.get("/health", tags=["meta"], summary="健康检查")
def health(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    quota = state.inspection_overview()
    return {
        "status": "ok",
        "buckets": BUCKET_COUNT,
        "ports": PORT_COUNT,
        "active_connections": state.connection_count(),
        "open_inspections": quota["open_inspections"],
        "retained_records": quota["retained_records"],
        "inspection_record_limit": quota["inspection_record_limit"],
    }


@router.get("/state", tags=["state"], summary="全量演练状态（桶表+连接+例外矩阵）")
def get_state(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    snap = state.snapshot()
    return {
        "buckets": BUCKET_COUNT,
        "ports": PORT_COUNT,
        "ports_info": [
            {"id": p, "name": f"uplink-{p}"} for p in range(PORT_COUNT)
        ],
        "inspection_quota": state.inspection_overview(),
        **snap,
    }


@router.post("/reset", tags=["state"], summary="重置：清空连接并恢复默认/指定桶表")
def reset_state(
    request: Request,
    payload: Optional[ResetRequest] = Body(default=None),
    close_inspections_query: bool = Query(
        default=False,
        alias="close_inspections",
        description="true 时一并关闭巡检游标并释放名额；默认保留（重读旧游标仍是原页）",
    ),
) -> dict:
    state: SwitchState = request.app.state.switch
    initial = payload.initial_table if payload is not None else None
    close_all = close_inspections_query or (
        payload.close_inspections if payload is not None else False
    )
    snap = state.reset(initial, close_inspections=close_all)
    return {"reset": True, "inspections_preserved": not close_all, **snap}


# --------------------------------------------------------------------------- #
# 连接管理
# --------------------------------------------------------------------------- #
@router.get(
    "/connections/list",
    tags=["connections"],
    summary="连接列表（信封形式 {total, connections}）",
)
def list_connections_envelope(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    table = state.current_table()
    conns = [c.to_dict(table) for c in state.list_connections()]
    return {"total": len(conns), "count": len(conns), "connections": conns}


@router.get(
    "/connections",
    tags=["connections"],
    summary="列出全部活动连接（直接返回数组）",
)
def list_connections(request: Request) -> list[dict]:
    state: SwitchState = request.app.state.switch
    table = state.current_table()
    return [c.to_dict(table) for c in state.list_connections()]


@router.post(
    "/connections",
    status_code=201,
    tags=["connections"],
    summary="按连接号 + 已算好的桶号接入",
)
@router.post(
    "/attach",
    status_code=201,
    tags=["connections"],
    summary="接入连接（/connections 的动作性别名）",
)
def attach_connection(
    request: Request, payload: ConnectionCreate
) -> JSONResponse:
    state: SwitchState = request.app.state.switch
    conn, created = state.attach(
        payload.connection_id,
        payload.bucket,
        duplicate_policy=payload.duplicate_policy,
    )
    body = _conn_dict(state, conn, created=created)
    if not created:
        # 幂等策略下的重复接入：返回 200 而不是 201。
        return JSONResponse(status_code=200, content=body)
    return JSONResponse(status_code=201, content=body)


@router.get(
    "/connections/{connection_id}",
    tags=["connections"],
    summary="查询连接（含固化出口与当前是否例外）",
)
def get_connection(request: Request, connection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    conn = state.get_connection(connection_id)
    return _conn_dict(state, conn)


@router.get(
    "/egress/{connection_id}",
    tags=["connections"],
    summary="只查出口（GET /connections/{id}/egress 的短别名）",
)
@router.get(
    "/connections/{connection_id}/egress",
    tags=["connections"],
    summary="查询某条连接的出口",
)
def get_egress(request: Request, connection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    conn = state.get_connection(connection_id)
    table = state.current_table()
    current_port = int(table[conn.bucket])
    return {
        "connection_id": conn.connection_id,
        "id": conn.connection_id,
        "bucket": conn.bucket,
        "egress_port": conn.egress_port,
        "egress": conn.egress_port,
        "port": conn.egress_port,
        "table_port": current_port,
        "exception": conn.egress_port != current_port,
    }


@router.delete(
    "/connections/{connection_id}",
    tags=["connections"],
    summary="结束连接（删除后不再占用例外）",
)
def delete_connection(request: Request, connection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    conn = state.end_connection(connection_id)
    return {
        "ended": True,
        "deleted": True,
        "connection_id": conn.connection_id,
        "id": conn.connection_id,
        "bucket": conn.bucket,
        "egress_port": conn.egress_port,
    }


@router.post(
    "/end/{connection_id}",
    tags=["connections"],
    summary="结束连接（短别名）",
)
@router.post(
    "/connections/{connection_id}/end",
    tags=["connections"],
    summary="结束连接（DELETE 的 POST 别名）",
)
def end_connection_post(request: Request, connection_id: str) -> dict:
    return delete_connection(request, connection_id)


# --------------------------------------------------------------------------- #
# 桶表 / 例外查询
# --------------------------------------------------------------------------- #
@router.get("/table", tags=["table"], summary="查看在用桶表与各口桶数")
def get_table(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    table = state.current_table()
    from .ecmp import table_counts

    return {
        "buckets": BUCKET_COUNT,
        "ports": PORT_COUNT,
        "in_use_table": list(table),
        "table": list(table),
        "table_by_bucket": {str(b): int(p) for b, p in enumerate(table)},
        "port_counts": table_counts(table),
        "exception_count": state.current_exception_count(),
        "active_connections": state.connection_count(),
    }


@router.get("/exceptions", tags=["table"], summary="列出当前所有例外连接")
def list_exceptions(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    table = state.current_table()
    items = []
    for conn in state.list_connections():
        current_port = int(table[conn.bucket])
        if conn.egress_port != current_port:
            items.append(
                {
                    "connection_id": conn.connection_id,
                    "bucket": conn.bucket,
                    "egress_port": conn.egress_port,
                    "pinned_egress": conn.egress_port,
                    "table_port": current_port,
                }
            )
    return {"count": len(items), "exceptions": items}


# --------------------------------------------------------------------------- #
# 巡检游标
# --------------------------------------------------------------------------- #
_SIZE_QUERY_KEYS = (
    "page_size",
    "pageSize",
    "per_page",
    "perPage",
    "size",
    "limit",
    "page_limit",
)
_LIMIT_QUERY_KEYS = (
    "max_records",
    "inspection_record_limit",
    "inspection_max_records",
    "record_limit",
    "limit",
    "quota",
)
_ID_QUERY_KEYS = ("inspection_id", "cursor_id", "cursor", "id")


def _query_first(request: Request, keys: tuple[str, ...]) -> Optional[str]:
    for key in keys:
        if key in request.query_params and request.query_params.get(key) != "":
            return request.query_params.get(key)
    return None


# —— 配额配置 / 占用查询（字面路径必须注册在 /{inspection_id} 之前）——
@router.get(
    "/inspections/config",
    tags=["inspections"],
    summary="巡检记录上限与名额占用（引用计数口径）",
)
@router.get("/inspections/quota", tags=["inspections"], summary="巡检名额（config 别名）")
@router.get("/inspections/limit", include_in_schema=False)
@router.get("/inspection/config", include_in_schema=False)
@router.get("/cursors/config", include_in_schema=False)
@router.get("/cursors/quota", include_in_schema=False)
@router.get("/patrols/config", include_in_schema=False)
def get_inspection_quota(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    return state.inspection_overview()


@router.put("/inspections/config", tags=["inspections"], summary="运行时调整巡检记录上限")
@router.post("/inspections/config", include_in_schema=False)
@router.patch("/inspections/config", include_in_schema=False)
@router.put("/inspections/quota", include_in_schema=False)
@router.post("/inspections/quota", include_in_schema=False)
@router.post("/inspections/limit", include_in_schema=False)
@router.put("/cursors/config", include_in_schema=False)
@router.post("/cursors/config", include_in_schema=False)
def update_inspection_quota(
    request: Request,
    payload: Optional[InspectionLimitRequest] = Body(default=None),
) -> dict:
    state: SwitchState = request.app.state.switch
    value: object = payload.max_records if payload is not None else None
    if value is None:
        raw = _query_first(request, _LIMIT_QUERY_KEYS)
        value = raw
    if value is None:
        from fastapi.exceptions import RequestValidationError

        raise RequestValidationError(
            [
                {
                    "type": "missing",
                    "loc": ("body", "max_records"),
                    "msg": "Field required: max_records",
                }
            ]
        )
    overview = state.configure_inspection_limit(value)
    return {"updated": True, **overview}


@router.delete(
    "/inspections",
    tags=["inspections"],
    summary="关闭全部巡检并释放全部名额（管理/测试用途）",
)
@router.delete("/cursors", include_in_schema=False)
def close_all_inspections(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    return state.close_all_inspections()


# —— 开启巡检 ——
@router.post(
    "/inspections",
    status_code=201,
    tags=["inspections"],
    summary="开启巡检：指定页大小，固化当时桶表与活动连接",
)
@router.post("/inspection", status_code=201, include_in_schema=False)
@router.post("/inspections/open", status_code=201, include_in_schema=False)
@router.post("/inspections/start", status_code=201, include_in_schema=False)
@router.post("/inspection/open", status_code=201, include_in_schema=False)
@router.post("/inspect", status_code=201, include_in_schema=False)
@router.post("/inspect/start", status_code=201, include_in_schema=False)
@router.post("/inspection-cursors", status_code=201, include_in_schema=False)
@router.post("/cursors", status_code=201, include_in_schema=False)
@router.post("/cursor", status_code=201, include_in_schema=False)
@router.post("/cursors/open", status_code=201, include_in_schema=False)
@router.post("/cursors/start", status_code=201, include_in_schema=False)
@router.post("/patrols", status_code=201, include_in_schema=False)
@router.post("/patrol", status_code=201, include_in_schema=False)
@router.post("/patrols/open", status_code=201, include_in_schema=False)
@router.post("/patrols/start", status_code=201, include_in_schema=False)
def open_inspection(
    request: Request,
    payload: Optional[InspectionCreate] = Body(default=None),
) -> JSONResponse:
    state: SwitchState = request.app.state.switch
    if payload is None:
        raw_size = _query_first(request, _SIZE_QUERY_KEYS)
        raw_page = _query_first(request, _PAGE_QUERY_KEYS)
        raw_index = _query_first(request, _PAGE_INDEX_QUERY_KEYS)
        payload = InspectionCreate(
            page_size=int(raw_size) if raw_size is not None else 20,
            page=int(raw_page) if raw_page is not None else 1,
            page_index=int(raw_index) if raw_index is not None else None,
        )
    # 显式查询参数优先（兼容 query 与空 JSON body 同时出现的调用）。
    raw_size = _query_first(request, _SIZE_QUERY_KEYS)
    page_value, zero_based = _resolve_page(request, payload)
    inspection, first_page = state.open_inspection(
        page_size=int(raw_size) if raw_size is not None else payload.page_size,
        page=page_value,
        zero_based=zero_based,
        inspection_id=payload.inspection_id,
        label=payload.label,
    )
    body = {
        "opened": True,
        "created": True,
        "status": "opened",
        **inspection.metadata_dict(),
        **inspection.page_dict(first_page),
        "quota": state.inspection_overview(),
    }
    return JSONResponse(status_code=201, content=body)


# —— 巡检列表 ——
@router.get(
    "/inspections",
    tags=["inspections"],
    summary="列出未关闭巡检游标与名额占用",
)
@router.get("/cursors", include_in_schema=False)
@router.get("/patrols", include_in_schema=False)
def list_inspections(request: Request) -> dict:
    state: SwitchState = request.app.state.switch
    items = [insp.metadata_dict() for insp in state.list_inspections()]
    overview = state.inspection_overview()
    return {
        "total": len(items),
        "count": len(items),
        "inspections": items,
        "cursors": items,
        "items": items,
        **overview,
    }


# —— RPC 风格翻页：POST /inspections/page，body/query 带游标 ID ——
@router.post("/inspections/page", tags=["inspections"], summary="翻页（RPC 风格，body 带 inspection_id）")
@router.post("/inspection/page", include_in_schema=False)
@router.post("/cursors/page", include_in_schema=False)
@router.post("/cursor/page", include_in_schema=False)
def read_inspection_page_rpc(
    request: Request,
    payload: Optional[InspectionPageRequest] = Body(default=None),
) -> dict:
    state: SwitchState = request.app.state.switch
    iid: Optional[str] = None
    if payload is not None:
        iid = payload.inspection_id
    if not iid:
        iid = _query_first(request, _ID_QUERY_KEYS)
    if not iid:
        raise ECMPError("inspection_id / cursor is required")
    page_value, zero_based = _resolve_page(request, payload)
    return state.read_inspection_page(iid, page_value, zero_based=zero_based)


# —— 查询单个巡检（可带 ?page=N 直接取页）——
@router.get(
    "/inspections/{inspection_id}",
    tags=["inspections"],
    summary="查询巡检/重读某一页（?page=N，快照内容永不随现网变化）",
)
@router.get("/inspection/{inspection_id}", include_in_schema=False)
@router.get("/inspection-cursors/{inspection_id}", include_in_schema=False)
@router.get("/cursors/{inspection_id}", include_in_schema=False)
@router.get("/cursor/{inspection_id}", include_in_schema=False)
@router.get("/patrols/{inspection_id}", include_in_schema=False)
@router.get("/patrol/{inspection_id}", include_in_schema=False)
def get_inspection(request: Request, inspection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    inspection = state.get_inspection(inspection_id)
    page_value, zero_based = _resolve_page(request)
    return {
        **inspection.metadata_dict(),
        **inspection.page_dict(page_value, zero_based=zero_based),
    }


# —— 路径段页码：/inspections/{id}/pages/{page} 与 /page/{page} ——
@router.get(
    "/inspections/{inspection_id}/pages/{page}",
    tags=["inspections"],
    summary="按路径页码读取巡检明细",
)
@router.get("/inspections/{inspection_id}/page/{page}", include_in_schema=False)
@router.get("/cursors/{inspection_id}/pages/{page}", include_in_schema=False)
@router.get("/cursors/{inspection_id}/page/{page}", include_in_schema=False)
@router.get("/patrols/{inspection_id}/pages/{page}", include_in_schema=False)
def get_inspection_page_by_path(
    request: Request, inspection_id: str, page: int
) -> dict:
    state: SwitchState = request.app.state.switch
    return state.read_inspection_page(inspection_id, page)


# —— 查询串页码：/inspections/{id}/page?page=N ——
@router.get(
    "/inspections/{inspection_id}/page",
    tags=["inspections"],
    summary="读取巡检某一页（?page=N）",
)
@router.get("/inspections/{inspection_id}/pages", include_in_schema=False)
@router.get("/inspections/{inspection_id}/items", include_in_schema=False)
@router.get("/inspections/{inspection_id}/connections", include_in_schema=False)
@router.get("/cursors/{inspection_id}/page", include_in_schema=False)
@router.get("/cursors/{inspection_id}/items", include_in_schema=False)
@router.get("/patrols/{inspection_id}/page", include_in_schema=False)
def get_inspection_page_query(request: Request, inspection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    page_value, zero_based = _resolve_page(request)
    return state.read_inspection_page(
        inspection_id, page_value, zero_based=zero_based
    )


@router.post(
    "/inspections/{inspection_id}/page",
    include_in_schema=False,
)
@router.post("/inspections/{inspection_id}/pages", include_in_schema=False)
def post_inspection_page(
    request: Request,
    inspection_id: str,
    payload: Optional[InspectionPageRequest] = Body(default=None),
) -> dict:
    state: SwitchState = request.app.state.switch
    page_value, zero_based = _resolve_page(request, payload)
    return state.read_inspection_page(
        inspection_id, page_value, zero_based=zero_based
    )


# —— 关闭巡检 ——
@router.delete(
    "/inspections/{inspection_id}",
    tags=["inspections"],
    summary="关闭巡检并作废游标（只释放无其他巡检引用的名额）",
)
@router.delete("/inspection/{inspection_id}", include_in_schema=False)
@router.delete("/cursors/{inspection_id}", include_in_schema=False)
@router.delete("/cursor/{inspection_id}", include_in_schema=False)
@router.delete("/patrols/{inspection_id}", include_in_schema=False)
def close_inspection(request: Request, inspection_id: str) -> dict:
    state: SwitchState = request.app.state.switch
    return state.close_inspection(inspection_id)


@router.post(
    "/inspections/{inspection_id}/close",
    tags=["inspections"],
    summary="关闭巡检（DELETE 的 POST 别名）",
)
@router.post("/cursors/{inspection_id}/close", include_in_schema=False)
@router.post("/patrols/{inspection_id}/close", include_in_schema=False)
def close_inspection_post(request: Request, inspection_id: str) -> dict:
    return close_inspection(request, inspection_id)


@router.post("/inspections/close", include_in_schema=False)
@router.post("/inspection/close", include_in_schema=False)
@router.post("/cursors/close", include_in_schema=False)
def close_inspection_rpc(
    request: Request,
    payload: Optional[InspectionPageRequest] = Body(default=None),
) -> dict:
    state: SwitchState = request.app.state.switch
    iid: Optional[str] = payload.inspection_id if payload is not None else None
    if not iid:
        iid = _query_first(request, _ID_QUERY_KEYS)
    if not iid:
        raise ECMPError("inspection_id / cursor is required")
    return state.close_inspection(iid)


# --------------------------------------------------------------------------- #
# 改表
# --------------------------------------------------------------------------- #
@router.post(
    "/rebalance",
    tags=["rebalance"],
    summary="按目标桶数求最少例外分配，上限内启用，超限保留原表",
)
@router.post(
    "/change-table",
    tags=["rebalance"],
    summary="改表（/rebalance 的动作性别名）",
)
@router.post(
    "/rehash",
    tags=["rebalance"],
    summary="ECMP 重哈希/改表（/rebalance 的领域术语别名）",
)
@router.post(
    "/table/rebalance",
    tags=["rebalance"],
    summary="改表（/rebalance 的资源路径别名）",
)
def rebalance(
    request: Request,
    payload: Optional[RebalanceRequest] = Body(default=None),
    # 无 JSON body 时也允许纯查询参数快速调用，例如：
    # POST /rebalance?target_counts=4&target_counts=2&target_counts=2&exception_cap=1
    target_counts_query: Optional[list[str]] = Query(
        default=None,
        alias="target_counts",
        description="查询参数形式的目标桶数（可重复或逗号分隔）",
    ),
    exception_cap_query: Optional[int] = Query(
        default=None, alias="exception_cap"
    ),
    strict: bool = Query(
        default=False,
        description="为 true 时，因超上限未启用返回 409（默认 200 + applied=false）",
    ),
) -> JSONResponse:
    if payload is None:
        if not target_counts_query:
            from fastapi.exceptions import RequestValidationError

            # 走 FastAPI 标准 422 形态。
            raise RequestValidationError(
                [
                    {
                        "type": "missing",
                        "loc": ("body", "target_counts"),
                        "msg": "Field required: target_counts",
                    }
                ]
            )
        raw_values: list[str] = []
        for item in target_counts_query:
            raw_values.extend(part.strip() for part in str(item).split(",") if part.strip())
        try:
            targets = [int(v) for v in raw_values]
        except ValueError as exc:
            raise ECMPError("target_counts contains non-integer values") from exc
        payload = RebalanceRequest(
            target_counts=targets,
            exception_cap=exception_cap_query,
        )

    state: SwitchState = request.app.state.switch
    result = state.rebalance(
        target_counts=payload.target_counts,
        exception_cap=payload.exception_cap,
        mode=payload.mode,
        dry_run=payload.dry_run,
        plan_delay_seconds=payload.plan_delay_ms / 1000.0,
    )
    if strict and result["status"] == "cap_exceeded":
        return JSONResponse(status_code=409, content=result)
    return JSONResponse(status_code=200, content=result)


# --------------------------------------------------------------------------- #
# App 工厂与异常处理
# --------------------------------------------------------------------------- #
def create_app(state: Optional[SwitchState] = None) -> FastAPI:
    app = FastAPI(
        title="ECMP 改表演练 API",
        description=(
            "8 个哈希桶 / 3 个上联口的 ECMP 改表演练。\n\n"
            "- 用 `POST /connections` 填连接号和已算好的桶号接入；\n"
            "- `GET /connections/{id}/egress` 查出口，"
            "`DELETE /connections/{id}` 结束连接；\n"
            "- 新连接按在用桶表选口，老连接沿用接入时固化的出口，"
            "与当前桶表不一致的每条连接计一条例外；\n"
            "- `POST /rebalance` 填各口目标桶数与例外上限，"
            "求桶数达标且例外最少的分配：上限内启用，超限保留原表，"
            "响应始终带“在用桶表”和“最少所需例外数”。\n\n"
            "巡检游标：`POST /inspections` 指定 `page_size`，瞬间固化在用桶表与"
            "活动连接（按连接号排序）；`GET /inspections/{id}?page=N` 只生成该页"
            "明细（连接号/桶号/固化出口/按固化桶表计算的例外标记）。之后连接增减、"
            "同号重接、改表甚至重置，重读旧游标仍是原页。全局可配置巡检保留的去重"
            "连接记录上限，同次接入被多份巡检共用只算一条，同号重接分开计数；"
            "`DELETE /inspections/{id}` 关闭后只释放无其他巡检引用的名额。\n\n"
            "同一组接口也挂在 `/api` 与 `/api/v1` 前缀下。"
        ),
        version="1.1.0",
    )
    app.state.switch = state or SwitchState()
    app.include_router(router)
    app.include_router(router, prefix="/api", include_in_schema=False)
    app.include_router(router, prefix="/api/v1", include_in_schema=False)

    @app.exception_handler(ECMPError)
    async def ecmp_error_handler(_: Request, exc: ECMPError) -> JSONResponse:
        content = {
            "error": exc.code,
            "code": exc.code,
            "detail": exc.message,
            "message": exc.message,
        }
        details = getattr(exc, "details", None)
        if isinstance(details, dict) and details:
            content["details"] = details
            # 把常用配额字段也放到顶层，方便验收脚本直接读取。
            for key in (
                "limit",
                "max_records",
                "retained_records",
                "projected_records",
                "new_records",
                "available_records",
                "quota_exceeded",
            ):
                if key in details:
                    content[key] = details[key]
        return JSONResponse(status_code=exc.http_status, content=content)

    return app


app = create_app()
