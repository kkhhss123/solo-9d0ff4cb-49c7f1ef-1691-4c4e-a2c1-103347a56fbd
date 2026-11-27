#!/usr/bin/env bash
# ECMP 巡检游标 —— 重接前后比对 / 超额拒绝 / 关闭回收 的 curl 走查。
#
# 用法（先 docker compose up --build，或本地起 uvicorn）：
#   bash scripts/inspection_demo.sh
#   BASE_URL=http://127.0.0.1:8011 bash scripts/inspection_demo.sh
#
# 每一步的请求体都可以直接填到 http://localhost:8000/docs 的 Swagger 表单里
# （inspections 分组）。带断言的完整自测可用：python3 scripts/inspection_check.py
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
CURL="curl -s"

say() { printf '\n== %s ==\n' "$1"; }
post() { curl -s -X POST "$BASE_URL$1" -H 'Content-Type: application/json' -d "$2"; }
show() {
  if command -v jq >/dev/null 2>&1; then jq "$@"; else cat; fi
}

say "0. 健康检查 / 干净重置（连同巡检一起关闭）"
curl -s "$BASE_URL/health" | show
post "/reset?close_inspections=true" '{}' | show '{reset,connection_count}'

say "1. 接入 5 条连接（自然连接号顺序：C1 C2 C3 C10 C20）"
post /connections '{"connection_id":"C1","bucket":1}'  | show '{cid:.connection_id,bucket,egress:.egress_port}'
post /connections '{"connection_id":"C2","bucket":4}'  | show '{cid:.connection_id,bucket,egress:.egress_port}'
post /connections '{"connection_id":"C10","bucket":0}' | show '{cid:.connection_id,bucket,egress:.egress_port}'
post /connections '{"connection_id":"C20","bucket":6}' | show '{cid:.connection_id,bucket,egress:.egress_port}'
post /connections '{"connection_id":"C3","bucket":2}'  | show '{cid:.connection_id,bucket,egress:.egress_port}'

say "2. 开启巡检 before：page_size=2，固化此刻桶表与活动连接，返回第 1 页"
BEFORE=$(post /inspections '{"page_size":2,"label":"reconnect-before"}')
echo "$BEFORE" | show '{cursor,page,page_size,total,total_pages,frozen_table,items:[.items[]|{connection_id,bucket,egress_port,exception}]}'
BID=$(echo "$BEFORE" | jq -r '.inspection_id' 2>/dev/null || true)
echo "巡检游标: $BID"

say "3. 翻第 2 页（GET /inspections/{id}?page=2，或 /pages/2）"
curl -s "$BASE_URL/inspections/$BID?page=2" \
  | show '{page,items:[.items[]|{connection_id,bucket,egress_port,exception}]}'

say "4. 现网变动：新增 C30、结束 C20、C1 同号换桶重接、改表"
post /connections '{"connection_id":"C30","bucket":7}' | show '{cid:.connection_id,egress:.egress_port}'
curl -s -X DELETE "$BASE_URL/connections/C20" | show '{ended:.connection_id}'
curl -s -X DELETE "$BASE_URL/connections/C1"  | show '{ended:.connection_id}'
post /connections '{"connection_id":"C1","bucket":5}' | show '{cid:.connection_id,bucket,egress:.egress_port,generation}'
post /rebalance '{"target_counts":[4,2,2],"exception_cap":100}' \
  | show '{status,in_use_table}'

say "5. 重接后重读读旧游标第 1/2 页 —— 仍然是第 2 步的原页（含旧 C1 bucket=1）"
curl -s "$BASE_URL/inspections/$BID?page=1" \
  | show '{page,frozen_table,items:[.items[]|{connection_id,bucket,egress_port,exception,generation}]}'
curl -s "$BASE_URL/inspections/$BID/pages/2" \
  | show '{page,items:[.items[]|{connection_id,bucket,egress_port,exception}]}'

say "6. reset 后旧游标依旧可读（reset 默认不关闭巡检）"
post /reset '{}' | show '{reset,inspections_preserved}'
curl -s "$BASE_URL/inspections/$BID?page=1" | show '{cursor,total,first_id:.items[0].connection_id}'

say "7. 配额：把全局去重记录上限调成 3，造 3 条连接并开巡检 A / A2（共用只算一条）"
post "/reset?close_inspections=true" '{}' >/dev/null
curl -s -X PUT "$BASE_URL/inspections/config" -H 'Content-Type: application/json' \
  -d '{"max_records":3}' | show '{limit,retained_records}'
for cid in q1 q2 q3; do
  post /connections "{\"connection_id\":\"$cid\",\"bucket\":0}" >/dev/null
done
A=$(post /inspections '{"page_size":10}'); AID=$(echo "$A" | jq -r '.inspection_id' 2>/dev/null || true)
A2=$(post /inspections '{"page_size":2}'); A2ID=$(echo "$A2" | jq -r '.inspection_id' 2>/dev/null || true)
echo "A=$AID A2=$A2ID"
curl -s "$BASE_URL/inspections/quota" | show '{limit,retained_records,reference_total,open_inspections}'

say "8. 第 4 条新记录 q4 后再开巡检 —— 409 inspection_quota_exceeded"
post /connections '{"connection_id":"q4","bucket":1}' >/dev/null
post /inspections '{"page_size":10}' | show '{error,code,max_records,retained_records,new_records,projected_records}'

say "9. 关闭 A：记录仍被 A2 引用，released_records=0；再关 A2 才回收 3 个名额"
curl -s -X DELETE "$BASE_URL/inspections/$AID"  | show '{closed,released_records,retained_records}'
curl -s -X DELETE "$BASE_URL/inspections/$A2ID" | show '{closed,released_records,retained_records}'

say "10. 关闭后游标失效（404）；名额回收后结束 q4 即可再开巡检"
curl -s "$BASE_URL/inspections/$AID" | show '{error,code}'
curl -s -X DELETE "$BASE_URL/connections/q4" >/dev/null
post /inspections '{"page_size":10}' | show '{status:"opened",cursor:.inspection_id,total}'

say "完成。打开 $BASE_URL/docs 的 inspections 分组可在 Swagger UI 重复以上操作。"
