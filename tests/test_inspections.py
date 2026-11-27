"""巡检游标测试：快照固化、同号重接、配额拒绝、引用计数回收与并发开启。

分三层：
1. 纯领域 ``SwitchState``：确定性验证全部核心语义；
2. FastAPI TestClient：HTTP 状态码 / 别名 / 错误体；
3. 真实 uvicorn 子进程：并发开启巡检的配额不变量。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.ecmp import (
    InspectionNotFound,
    InspectionQuotaExceeded,
    InvalidPage,
    InvalidPageSize,
    SwitchState,
)
from app.main import create_app


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def attach_many(state: SwitchState, specs):
    for cid, bucket in specs:
        state.attach(cid, bucket)


def ids_on_page(state: SwitchState, iid: str, page: int):
    body = state.read_inspection_page(iid, page)
    return [item["connection_id"] for item in body["items"]], body


# --------------------------------------------------------------------------- #
# 1) 快照、排序与分页
# --------------------------------------------------------------------------- #
def test_open_freezes_sorted_connections_and_paginates_only_page():
    state = SwitchState(inspection_record_limit=100)
    # 故意用非零填充编号，验证“连接号排序”是自然/数值序而非诡异字典序。
    attach_many(
        state,
        [("C10", 0), ("C2", 1), ("C1", 2), ("C20", 3), ("C3", 4)],
    )
    insp, _ = state.open_inspection(page_size=2)

    page1, body1 = ids_on_page(state, insp.inspection_id, 1)
    page2, body2 = ids_on_page(state, insp.inspection_id, 2)
    page3, body3 = ids_on_page(state, insp.inspection_id, 3)
    assert page1 == ["C1", "C2"]
    assert page2 == ["C3", "C10"]
    assert page3 == ["C20"]
    assert body1["total"] == 5
    assert body1["total_pages"] == 3
    assert body1["has_next"] is True and body1["has_previous"] is False
    assert body3["has_next"] is False and body3["has_previous"] is True

    # 超出范围的页：200 语义下空明细，而不是抛异常。
    _, beyond = ids_on_page(state, insp.inspection_id, 9)
    assert beyond["items"] == [] and beyond["out_of_range"] is True

    # 明细四要素齐全。
    item = body1["items"][0]
    for key in ("connection_id", "bucket", "egress_port", "exception"):
        assert key in item
    assert item["pinned_egress"] == item["egress_port"]
    assert item["frozen_table_port"] == item["table_port"]


def test_invalid_page_size_and_page_rejected():
    state = SwitchState(inspection_record_limit=10)
    with pytest.raises(InvalidPageSize):
        state.open_inspection(page_size=0)
    insp, _ = state.open_inspection(page_size=2)
    with pytest.raises(InvalidPage):
        state.read_inspection_page(insp.inspection_id, -1)
    with pytest.raises(InvalidPage):
        state.read_inspection_page(insp.inspection_id, "abc")
    # 0 容忍为第 1 页（兼容 0 基调用方）。
    body = state.read_inspection_page(insp.inspection_id, 0)
    assert body["page"] == 1


def test_frozen_exception_flag_uses_frozen_table_not_current():
    # 全 port0 初始表：所有连接固化出口 0，相对固化表不例外。
    state = SwitchState(initial_table=[0] * 8, inspection_record_limit=10)
    for b in range(4):
        state.attach(f"c{b}", b)
    insp, _ = state.open_inspection(page_size=10)
    frozen_page = state.read_inspection_page(insp.inspection_id, 1)
    assert all(item["exception"] is False for item in frozen_page["items"])

    # 改成全 port1：现网全部例外，但旧巡检按固化的全 0 表算仍全部不例外。
    state.rebalance([0, 8, 0], exception_cap=100)
    live_exceptions = state.current_exception_count()
    assert live_exceptions == 4
    reread = state.read_inspection_page(insp.inspection_id, 1)
    assert all(item["exception"] is False for item in reread["items"])
    assert reread["frozen_table"] == [0] * 8
    assert reread["table"] == [0] * 8  # 响应中的 table 指固化表而非现网表


# --------------------------------------------------------------------------- #
# 2) 变动 / 同号重接 / 改表 / 重置后游标不变
# --------------------------------------------------------------------------- #
def test_cursor_page_is_immutable_under_lifecycle_changes():
    state = SwitchState(inspection_record_limit=100)
    attach_many(state, [("C1", 1), ("C2", 4), ("C3", 0)])
    insp, _ = state.open_inspection(page_size=2)
    iid = insp.inspection_id
    before = state.read_inspection_page(iid, 1)

    # 新增 / 结束连接
    state.attach("C4", 2)
    state.end_connection("C2")
    # 同号重接（换到另一个桶，出口可能不同）
    state.end_connection("C1")
    state.attach("C1", 6)
    # 改表 + 重置
    state.rebalance([4, 2, 2], exception_cap=None)
    state.reset()

    after = state.read_inspection_page(iid, 1)
    assert after["items"] == before["items"]
    assert [i["connection_id"] for i in after["items"]] == ["C1", "C2"]
    old_c1 = after["items"][0]
    assert old_c1["bucket"] == 1  # 重接前的桶号
    assert old_c1["generation"] == 1

    # 关闭后游标失效。
    state.close_inspection(iid)
    with pytest.raises(InspectionNotFound):
        state.read_inspection_page(iid, 1)


def test_same_id_reconnect_counts_as_separate_record():
    """需求点名自测：同号重接前后分开计数，且两份巡检各取各的页。"""
    state = SwitchState(inspection_record_limit=10)
    state.attach("C1", 1)  # 默认表 table[1]=1 -> egress 1
    before, _ = state.open_inspection(page_size=10)

    state.end_connection("C1")
    state.attach("C1", 5)  # table[5]=2 -> egress 2
    after, _ = state.open_inspection(page_size=10)

    old_item = state.read_inspection_page(before.inspection_id, 1)["items"][0]
    new_item = state.read_inspection_page(after.inspection_id, 1)["items"][0]

    assert old_item["record_id"] != new_item["record_id"]
    assert old_item["generation"] == 1 and new_item["generation"] == 2
    assert old_item["bucket"] == 1 and old_item["egress_port"] == 1
    assert new_item["bucket"] == 5 and new_item["egress_port"] == 2

    # 两份巡检同时开着：同号重接前后是两条去重记录。
    overview = state.inspection_overview()
    assert overview["retained_records"] == 2
    # 每份巡检各引用一条，引用次数合计也是 2（无共用）。
    assert overview["reference_total"] == 2


# --------------------------------------------------------------------------- #
# 3) 配额：超额拒绝、共用只算一条、关闭后引用计数回收
# --------------------------------------------------------------------------- #
def test_new_inspection_over_limit_is_rejected_atomically():
    state = SwitchState(inspection_record_limit=5)
    for i in range(5):
        state.attach(f"c{i}", i % 8)
    ok, _ = state.open_inspection(page_size=2)
    assert state.retained_record_count() == 5

    # 第 6 条活动记录会让新巡检需要 6 个去重名额 -> 拒绝。
    state.attach("extra", 0)
    with pytest.raises(InspectionQuotaExceeded) as exc_info:
        state.open_inspection(page_size=10)
    err = exc_info.value
    assert err.details["limit"] == 5
    assert err.details["projected_records"] == 6
    assert err.details["new_records"] == 1

    # 拒绝必须是原子的：没有留下巡检或额外引用。
    assert state.retained_record_count() == 5
    assert len(state.list_inspections()) == 1
    # 已开巡检仍可照常翻页。
    assert state.read_inspection_page(ok.inspection_id, 2)["page"] == 2


def test_shared_records_count_once_across_inspections():
    state = SwitchState(inspection_record_limit=3)
    for cid in ("a", "b", "c"):
        state.attach(cid, 0)
    first, _ = state.open_inspection(page_size=2)
    second, _ = state.open_inspection(page_size=1)
    third, _ = state.open_inspection(page_size=3)

    overview = state.inspection_overview()
    assert overview["retained_records"] == 3  # 去重后只占 3 个名额
    assert overview["reference_total"] == 9  # 三次快照各引用 3 条
    assert overview["open_inspections"] == 3

    # 三份共用同一批记录时，关掉前两份都不释放名额。
    assert state.close_inspection(first.inspection_id)["released_records"] == 0
    assert state.close_inspection(second.inspection_id)["released_records"] == 0
    assert state.retained_record_count() == 3
    last_close = state.close_inspection(third.inspection_id)
    assert last_close["released_records"] == 3
    assert state.retained_record_count() == 0


def test_close_reclaims_only_slots_without_other_references():
    """需求点名自测：只释放没有其他巡检引用的记录名额。"""
    state = SwitchState(inspection_record_limit=10)
    state.attach("r1", 0)
    state.attach("r2", 1)
    a, _ = state.open_inspection(page_size=10)  # A={r1,r2}

    # r2 结束（A 仍固化保留它），再接入 r3/r4。
    state.end_connection("r2")
    state.attach("r3", 2)
    state.attach("r4", 3)
    b, _ = state.open_inspection(page_size=10)  # B={r1,r3,r4}

    # 去重保留 {r1,r2,r3,r4} 共 4 条。
    assert state.retained_record_count() == 4

    # 关 A：只有 r2 不被 B 引用 -> 仅回收 1 个名额；r1 仍被 B 引用。
    result_a = state.close_inspection(a.inspection_id)
    assert result_a["released_records"] == 1
    assert result_a["references_released"] == 2
    assert state.retained_record_count() == 3

    # A 的游标作废，B 仍可翻页。
    with pytest.raises(InspectionNotFound):
        state.read_inspection_page(a.inspection_id, 1)
    assert state.read_inspection_page(b.inspection_id, 1)["total"] == 3

    # 关 B：r1/r3/r4 全部释放。
    result_b = state.close_inspection(b.inspection_id)
    assert result_b["released_records"] == 3
    assert state.retained_record_count() == 0


def test_reclaimed_quota_allows_new_inspection_after_close():
    """关闭回收后，名额可再次用于新巡检。"""
    state = SwitchState(inspection_record_limit=2)
    state.attach("a", 0)
    state.attach("b", 1)
    first, _ = state.open_inspection(page_size=10)
    # 同集合第二份：共用，不超额。
    state.open_inspection(page_size=10)
    state.attach("c", 2)
    with pytest.raises(InspectionQuotaExceeded):
        state.open_inspection(page_size=10)

    # 关闭第一份：它的两条记录仍被第二份引用 -> 不释放。
    state.close_inspection(first.inspection_id)
    assert state.retained_record_count() == 2

    # 关掉剩余巡检后名额全部回收；结束 c 使活动集 <=2，新巡检可开。
    for insp in state.list_inspections():
        state.close_inspection(insp.inspection_id)
    assert state.retained_record_count() == 0
    state.end_connection("c")
    third, _ = state.open_inspection(page_size=10)
    assert third.total == 2


# --------------------------------------------------------------------------- #
# 4) 并发开启
# --------------------------------------------------------------------------- #
def test_concurrent_opens_share_records_and_close_cleanly():
    state = SwitchState(inspection_record_limit=3)
    for cid in ("a", "b", "c"):
        state.attach(cid, 0)

    n_workers = 32
    barrier = threading.Barrier(n_workers)
    ids: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(_):
        barrier.wait()
        try:
            insp, _ = state.open_inspection(page_size=2)
            with lock:
                ids.append(insp.inspection_id)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        list(pool.map(worker, range(n_workers)))

    assert errors == []
    assert len(ids) == n_workers
    assert len(set(ids)) == n_workers
    overview = state.inspection_overview()
    assert overview["retained_records"] == 3
    assert overview["reference_total"] == 3 * n_workers

    close_barrier = threading.Barrier(n_workers)

    def closer(iid):
        close_barrier.wait()
        state.close_inspection(iid)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        list(pool.map(closer, ids))
    assert state.retained_record_count() == 0
    assert state.list_inspections() == []


def test_concurrent_open_and_churn_never_breaks_quota_invariant():
    import time

    limit = 20
    state = SwitchState(inspection_record_limit=limit)
    for i in range(8):
        state.attach(f"base-{i}", i)

    stop = threading.Event()
    unexpected: list[Exception] = []

    def churn_worker(worker_id: int, iterations: int):
        for i in range(iterations):
            cid = f"w{worker_id}-{i}"
            iid = None
            try:
                state.attach(cid, i % 8)
                try:
                    insp, _ = state.open_inspection(page_size=3)
                    iid = insp.inspection_id
                except InspectionQuotaExceeded:
                    iid = None  # 预期内的超额拒绝
                if iid is not None:
                    state.read_inspection_page(iid, 1)
                    # 一半巡检留到最后由 close_all 回收，一半立即关闭，
                    # 让“共用引用 / 即时释放”两种路径都被并发压到。
                    if i % 2 == 0:
                        state.close_inspection(iid)
                state.end_connection(cid)
                time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                unexpected.append(exc)

    def sampler():
        while not stop.is_set():
            assert state.retained_record_count() <= limit
            with state.lock:
                assert all(v > 0 for v in state._record_refs.values())
            time.sleep(0.002)

    n_workers = 8
    threads = [
        threading.Thread(target=churn_worker, args=(w, 25))
        for w in range(n_workers)
    ]
    sampler_thread = threading.Thread(target=sampler)
    sampler_thread.start()
    for t in threads:
        t.start()
    # 喧嚣改表与巡检并发（次数克制，避免全枚举求解主导测试时长）。
    for _ in range(12):
        state.rebalance([4, 2, 2], exception_cap=10_000)
        time.sleep(0.002)
    for t in threads:
        t.join(timeout=10)
    stop.set()
    sampler_thread.join(timeout=10)

    assert unexpected == []
    # 关闭所有仍开着的巡检后，名额必须全部回收，无悬挂引用。
    state.close_all_inspections()
    assert state.retained_record_count() == 0


# --------------------------------------------------------------------------- #
# 5) HTTP /docs 接口
# --------------------------------------------------------------------------- #
@pytest.fixture()
def client():
    app = create_app(SwitchState(inspection_record_limit=3))
    with TestClient(app) as c:
        yield c


def test_docs_include_inspection_endpoints(client: TestClient):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/inspections" in schema["paths"]
    assert "/inspections/{inspection_id}" in schema["paths"]


def test_http_open_page_aliases_and_close(client: TestClient):
    for cid, bucket in [("C1", 1), ("C2", 4), ("C3", 0)]:
        r = client.post("/connections", json={"connection_id": cid, "bucket": bucket})
        assert r.status_code == 201

    r = client.post("/inspections", json={"page_size": 2})
    assert r.status_code == 201, r.text
    body = r.json()
    iid = body["inspection_id"]
    assert body["page"] == 1 and len(body["items"]) == 2
    assert [i["connection_id"] for i in body["items"]] == ["C1", "C2"]

    # ?page=2 重读
    r = client.get(f"/inspections/{iid}?page=2")
    assert r.status_code == 200
    assert [i["connection_id"] for i in r.json()["items"]] == ["C3"]

    # 路径段页码 + 别名前缀
    assert client.get(f"/inspections/{iid}/pages/1").status_code == 200
    r_alias = client.get(f"/cursors/{iid}/page?page=1")
    assert r_alias.status_code == 200
    assert r_alias.json()["cursor"] == iid

    # RPC 翻页
    r = client.post("/inspections/page", json={"inspection_id": iid, "page": 2})
    assert r.status_code == 200 and len(r.json()["items"]) == 1

    # 列表 / 配额
    r = client.get("/inspections")
    assert r.status_code == 200 and r.json()["total"] == 1
    quota = client.get("/inspections/quota").json()
    assert quota["retained_records"] == 3 and quota["limit"] == 3

    # 关闭 -> 404；POST close 别名对已关闭游标同样 404。
    assert client.delete(f"/inspections/{iid}").status_code == 200
    assert client.get(f"/inspections/{iid}").status_code == 404
    assert client.post(f"/inspections/{iid}/close").status_code == 404


def test_http_quota_exceeded_returns_409_and_reclaims(client: TestClient):
    for cid in ("a", "b", "c"):
        client.post("/connections", json={"connection_id": cid, "bucket": 0})
    r = client.post("/inspections", json={"page_size": 10})
    assert r.status_code == 201
    iid = r.json()["inspection_id"]

    client.post("/connections", json={"connection_id": "d", "bucket": 1})
    r = client.post("/inspections", json={"page_size": 10})
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "inspection_quota_exceeded"
    assert body["max_records"] == 3
    assert body["projected_records"] == 4
    assert body["quota_exceeded"] is True

    # 关闭唯一巡检 -> 3 个名额回收；活动集 4 条仍超额，先结束 d。
    closed = client.delete(f"/inspections/{iid}").json()
    assert closed["released_records"] == 3
    client.delete("/connections/d")
    r = client.post("/inspections", json={"page_size": 10})
    assert r.status_code == 201


def test_http_reconnect_before_after_comparison(client: TestClient):
    r = client.post("/connections", json={"connection_id": "C1", "bucket": 1})
    assert r.json()["egress_port"] == 1
    before = client.post("/inspections", json={"page_size": 10}).json()
    bid = before["inspection_id"]

    client.delete("/connections/C1")
    r = client.post("/connections", json={"connection_id": "C1", "bucket": 5})
    assert r.json()["egress_port"] == 2
    after = client.post("/inspections", json={"page_size": 10}).json()

    old = client.get(f"/inspections/{bid}").json()["items"][0]
    new = after["items"][0]
    assert old["generation"] == 1 and old["bucket"] == 1
    assert new["generation"] == 2 and new["bucket"] == 5

    # 改表 + reset 后旧游标原页不变。
    client.post("/rebalance", json={"target_counts": [4, 2, 2]})
    client.post("/reset", json={})
    stale = client.get(f"/inspections/{bid}").json()["items"][0]
    assert stale == old

    # 运行时调额接口可用。
    r = client.put("/inspections/config", json={"max_records": 99})
    assert r.status_code == 200 and r.json()["limit"] == 99
    r = client.post("/inspections/config?max_records=7", json={})
    assert r.status_code == 200 and r.json()["limit"] == 7


def test_http_open_via_query_params_and_alias_paths(client: TestClient):
    client.post("/connections", json={"connection_id": "q1", "bucket": 0})
    r = client.post("/cursors?page_size=1")
    assert r.status_code == 201, r.text
    assert len(r.json()["items"]) == 1
    # 其他开启别名也应可达。
    assert client.post("/patrols", json={"per_page": 1}).status_code == 201
    assert client.post("/inspection/open?size=1").status_code == 201


def test_constructor_accepts_limit_aliases_and_unknown_kwargs():
    for kw in (
        "max_records",
        "max_inspection_records",
        "inspection_quota",
        "record_limit",
        "max_connection_records",
    ):
        state = SwitchState(**{kw: 7})
        assert state.inspection_record_limit == 7, kw
    # 额外未知配置键不应导致构造失败（宽松入参）。
    state = SwitchState(inspection_record_limit=4, unrelated_option=True)
    assert state.inspection_record_limit == 4


def test_env_limit_aliases(monkeypatch):
    from app.ecmp import resolve_inspection_limit

    monkeypatch.delenv("ECMP_INSPECTION_MAX_RECORDS", raising=False)
    monkeypatch.setenv("INSPECTION_QUOTA", "6")
    assert resolve_inspection_limit(None) == 6
    # 显式值优先于环境变量。
    assert resolve_inspection_limit(2) == 2


def test_http_items_alias_and_config_aliases(client: TestClient):
    client.post("/connections", json={"connection_id": "z1", "bucket": 0})
    iid = client.post("/inspections", json={"page_size": 1}).json()["inspection_id"]
    r = client.get(f"/inspections/{iid}/items?page=1")
    assert r.status_code == 200 and len(r.json()["items"]) == 1
    r = client.get(f"/cursors/{iid}/items")
    assert r.status_code == 200
    # 配额的常见别名字段都在。
    q = client.get("/inspections/quota").json()
    assert q["max_connections"] == 3 and q["quota"] == 3


# --------------------------------------------------------------------------- #
# 6) 真实 uvicorn HTTP 并发开启
# --------------------------------------------------------------------------- #
@pytest.fixture()
def http(live_server):
    with __import__("httpx").Client(base_url=live_server, timeout=20.0) as c:
        yield c


def test_http_concurrent_opens_account_against_limit(http):
    # 测试隔离：关闭可能残留的巡检，再把上限调到 5。
    http.post("/reset?close_inspections=true", json={})
    r = http.put("/inspections/config", json={"max_records": 5})
    assert r.status_code == 200, r.text

    for i in range(5):
        assert http.post(
            "/connections", json={"connection_id": f"h{i}", "bucket": i}
        ).status_code == 201

    n_workers = 24
    barrier = threading.Barrier(n_workers)
    statuses: list[int] = []
    lock = threading.Lock()

    def open_one(_):
        barrier.wait()
        resp = http.post("/inspections", json={"page_size": 2})
        with lock:
            statuses.append(resp.status_code)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        list(pool.map(open_one, range(n_workers)))

    # 快照集合完全相同（5 条），首份占满 5 个名额，其余全部共用 -> 都应成功，
    # 任何并发交错下都不得出现 5xx 或超额。
    assert all(s == 201 for s in statuses), statuses
    quota = http.get("/inspections/quota").json()
    assert quota["retained_records"] == 5
    assert quota["open_inspections"] == n_workers

    # 并发关闭后名额归零。栅栏方数必须与线程池上限一致，否则末尾任务无法入栏。
    ids = [i["inspection_id"] for i in http.get("/inspections").json()["inspections"]]
    n_close = len(ids)
    close_barrier = threading.Barrier(n_close)

    def close_one(iid):
        close_barrier.wait()
        return http.delete(f"/inspections/{iid}").status_code

    with ThreadPoolExecutor(max_workers=n_close) as pool:
        close_statuses = list(pool.map(close_one, ids))
    assert all(s == 200 for s in close_statuses)
    assert http.get("/inspections/quota").json()["retained_records"] == 0

    # 还原一个宽松上限，避免影响同模块后续用例。
    http.put("/inspections/config", json={"max_records": 1000})
    http.post("/reset?close_inspections=true", json={})
