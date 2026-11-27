#!/usr/bin/env python3
"""巡检游标自测（仅标准库）：对运行中的服务验证三件点名事项。

覆盖：
1. 同号重接前后是两条独立记录，旧游标重读仍是原页（变动/改表/reset 不变）；
2. 新巡检会超额时被拒绝（HTTP 409），并发开启的配额核算见 pytest 用例；
3. 关闭巡检后只回收“没有其他巡检引用”的名额，名额可再次使用。

用法：
    docker compose up --build            # 或本地 uvicorn app.main:app --port 8000
    python3 scripts/inspection_check.py
    BASE_URL=http://127.0.0.1:8011 python3 scripts/inspection_check.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE_URL", "http://127.0.0.1:8000"
).rstrip("/")
RESULTS: list[tuple[str, bool]] = []


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def check(name: str, cond: bool, extra: str = "") -> None:
    RESULTS.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra else ""))


def main() -> int:
    # 干净起点：关闭残留巡检、清空连接，并把可能被调小的上限恢复宽松。
    status, _ = call("POST", "/reset?close_inspections=true", {})
    if status != 200:
        print(f"服务不可用？POST /reset -> {status}，BASE={BASE}")
        return 2
    call("PUT", "/inspections/config", {"max_records": 100})

    # ------------------------------------------------------------------
    # A. 重接前后的巡检结果比对 + 游标固化
    # ------------------------------------------------------------------
    for cid, bucket in [("C1", 1), ("C2", 4), ("C10", 0), ("C20", 6), ("C3", 2)]:
        status, _ = call(
            "POST", "/connections", {"connection_id": cid, "bucket": bucket}
        )
        assert status == 201, status

    _, before = call("POST", "/inspections", {"page_size": 2, "label": "reconnect-before"})
    bid = before["inspection_id"]
    page1_before = before["items"]
    _, page2_resp = call("GET", f"/inspections/{bid}?page=2")
    page2_before = page2_resp["items"]
    print(
        "\n重接前第 1 页:",
        json.dumps(
            [
                {
                    "connection_id": i["connection_id"],
                    "bucket": i["bucket"],
                    "egress_port": i["egress_port"],
                    "exception": i["exception"],
                }
                for i in page1_before
            ],
            ensure_ascii=False,
        ),
    )

    # 现网喧嚣：新增、结束、同号换桶重接、改表。
    call("POST", "/connections", {"connection_id": "C30", "bucket": 7})
    call("DELETE", "/connections/C20")
    call("DELETE", "/connections/C1")
    status, reattached = call(
        "POST", "/connections", {"connection_id": "C1", "bucket": 5}
    )
    check(
        "同号重接成功，出口按当前桶表固化为 2",
        status == 201 and reattached["egress_port"] == 2,
        f"egress={reattached.get('egress_port')}",
    )
    call(
        "POST",
        "/rebalance",
        {"target_counts": [4, 2, 2], "exception_cap": 100},
    )

    _, old_page1 = call("GET", f"/inspections/{bid}?page=1")
    _, old_page2 = call("GET", f"/inspections/{bid}/pages/2")
    check("连接增减/重接/改表后，旧游标第 1 页逐字段不变",
          old_page1["items"] == page1_before)
    check("旧游标第 2 页同样不变", old_page2["items"] == page2_before)

    call("POST", "/reset", {})  # 默认保留巡检
    _, after_reset = call("GET", f"/inspections/{bid}?page=1")
    check("reset 后重读同一游标仍是原页",
          after_reset["items"] == page1_before)

    # 干净地取一对“重接前/后”的 C1 明细做直接比对。
    call("POST", "/reset?close_inspections=true", {})
    call("POST", "/connections", {"connection_id": "C1", "bucket": 1})
    _, pre = call("POST", "/inspections", {"page_size": 10})
    pre_id = pre["inspection_id"]
    call("DELETE", "/connections/C1")
    call("POST", "/connections", {"connection_id": "C1", "bucket": 5})
    _, post = call("POST", "/inspections", {"page_size": 10})
    old_c1 = call("GET", f"/inspections/{pre_id}")[1]["items"][0]
    new_c1 = post["items"][0]
    print(
        "重接前 C1:",
        json.dumps(
            {k: old_c1[k] for k in
             ("connection_id", "bucket", "egress_port", "record_id", "generation")},
            ensure_ascii=False,
        ),
    )
    print(
        "重接后 C1:",
        json.dumps(
            {k: new_c1[k] for k in
             ("connection_id", "bucket", "egress_port", "record_id", "generation")},
            ensure_ascii=False,
        ),
    )
    check("重接前 C1 为 bucket=1/egress=1 的旧记录",
          old_c1["bucket"] == 1 and old_c1["egress_port"] == 1)
    check("重接后 C1 为新一代且 bucket=5/egress=2",
          new_c1["generation"] == old_c1["generation"] + 1
          and new_c1["bucket"] == 5 and new_c1["egress_port"] == 2)
    check("重接前后 record_id 不同 -> 配额分开计数",
          old_c1["record_id"] != new_c1["record_id"])

    # ------------------------------------------------------------------
    # B. 超额拒绝 + 共用只算一条
    # ------------------------------------------------------------------
    call("POST", "/reset?close_inspections=true", {})
    status, quota = call("PUT", "/inspections/config", {"max_records": 3})
    check("配置巡检记录上限 = 3", status == 200 and quota["limit"] == 3)

    for cid in ("q1", "q2", "q3"):
        call("POST", "/connections", {"connection_id": cid, "bucket": 0})
    status, insp_a = call("POST", "/inspections", {"page_size": 10})
    aid = insp_a["inspection_id"]
    check("3 条活动连接时开启巡检 A -> 201", status == 201)

    status, insp_a2 = call("POST", "/inspections", {"page_size": 2})
    check("同一活动集再开 A2：记录共用 -> 201", status == 201)
    overview = call("GET", "/inspections/quota")[1]
    check(
        "去重占用仍为 3，引用合计为 6",
        overview["retained_records"] == 3
        and overview["reference_total"] == 6,
        f"retained={overview['retained_records']} "
        f"refs={overview['reference_total']}",
    )

    call("POST", "/connections", {"connection_id": "q4", "bucket": 1})
    status, err = call("POST", "/inspections", {"page_size": 10})
    check(
        "第 4 条去重新记录会超额 -> 409 inspection_quota_exceeded",
        status == 409
        and err.get("code") == "inspection_quota_exceeded"
        and err.get("projected_records") == 4
        and err.get("max_records") == 3,
        json.dumps(
            {k: err.get(k) for k in
             ("max_records", "retained_records", "new_records", "projected_records")},
            ensure_ascii=False,
        ),
    )

    # ------------------------------------------------------------------
    # C. 关闭后的引用计数回收
    # ------------------------------------------------------------------
    closed_a = call("DELETE", f"/inspections/{aid}")[1]
    check(
        "关闭 A：3 条记录仍被 A2 引用 -> 只释放 0 个名额",
        closed_a["released_records"] == 0
        and closed_a["retained_records"] == 3,
        f"released={closed_a['released_records']} "
        f"retained={closed_a['retained_records']}",
    )
    a2id = insp_a2["inspection_id"]
    closed_a2 = call("DELETE", f"/inspections/{a2id}")[1]
    check(
        "关闭 A2：无其他巡检引用 -> 回收全部 3 个名额",
        closed_a2["released_records"] == 3
        and closed_a2["retained_records"] == 0,
    )

    status, _ = call("POST", "/inspections", {"page_size": 10})
    check("活动集仍有 4 条时开启巡检依旧 409", status == 409)
    call("DELETE", "/connections/q4")
    status, reopened = call("POST", "/inspections", {"page_size": 10})
    check("结束 q4 后回收的名额可用，新巡检 -> 201",
          status == 201 and reopened["total"] == 3)
    new_id = reopened["inspection_id"]

    status, _ = call("GET", f"/inspections/{aid}")
    check("已关闭游标重读 -> 404", status == 404)
    call("DELETE", f"/inspections/{new_id}")

    with urllib.request.urlopen(BASE + "/docs", timeout=10) as resp:
        check("/docs 可访问", resp.status == 200)

    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n共 {len(RESULTS)} 项，通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("FAILED:", failed)
        return 1
    print("ALL INSPECTION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
