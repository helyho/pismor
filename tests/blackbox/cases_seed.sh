#!/usr/bin/env bash
# 域0 真实用户基线（LLM）：3 个 app 用户，每人 10 条真实场景记忆。
#
# 定位：这是"环境数据"，不是产品用例。只断言「灌得进、激活得了、不串用户」，
# 不断言每条的维度/主题归属——真实内容本来就允许合理漂移。
#
# 幂等：event_id 固定（seed-<local>-<n>），origin_ref 显式（seed:<邮箱>:<n>）。
# - 默认清库运行：重新入库；
# - --keep-data 重跑：events_seen 幂等返回 200 deduplicated，不会翻倍。
#
# 触发：每条都带 explicit 词（记住/以后/不要/别再）或为用户首条（首查必抽）。

SEED_USERS=(
  "wang.lei.engineer@pismor.com"
  "chen.yu.pm@pismor.com"
  "li.na.researcher@pismor.com"
)

# seed_event <邮箱> <序号> <内容>
seed_event() {
  local user="$1" n="$2" content="$3" eid body
  eid="seed-${user%%@*}-$(printf '%02d' "$n")"
  body=$(jq -n --arg u "$user" --arg e "$eid" --arg c "$content" \
    --arg o "seed:${user}:$(printf '%02d' "$n")" \
    --arg t "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{source:"app", user_ref:$u, event_id:$e, event_type:"text",
      content:$c, ts:$t, origin_ref:$o}')
  http POST /events "$body"
  # 202 新入队；200 是 --keep-data 重跑的幂等命中，两者都算成功
  if [[ "$STATUS" != "202" && "$STATUS" != "200" ]]; then
    case_fail "seed POST 失败 ${user}#${n}: ${STATUS} $(printf '%s' "$BODY" | head -c 200)"
  fi
}

seed_all() {
  need_llm || return 2

  # --- 用户1：支付公司后端工程师 ---
  local u1="${SEED_USERS[0]}"
  seed_event "$u1" 1  "我在一家支付公司做后端工程师"
  seed_event "$u1" 2  "记住，我在 UTC+8 时区"
  seed_event "$u1" 3  "以后写脚本默认都用 Python 3.12"
  seed_event "$u1" 4  "记住，代码一律 4 空格缩进，函数都要类型标注"
  seed_event "$u1" 5  "以后回答尽量简洁，先给结论"
  seed_event "$u1" 6  "别再给我写 Excel 公式了，用 Python 处理表格"
  seed_event "$u1" 7  "不要在回答里用 emoji"
  seed_event "$u1" 8  "记住，我会 Go 和 Rust"
  seed_event "$u1" 9  "记住，我正在把订单服务从 Flask 迁到 FastAPI"
  seed_event "$u1" 10 "记住，上个月我们刚上线了新的对账系统"

  # --- 用户2：B 端产品经理 ---
  local u2="${SEED_USERS[1]}"
  seed_event "$u2" 1  "我是做 B 端产品的产品经理"
  seed_event "$u2" 2  "记住，我在一家做 SaaS 的公司上班"
  seed_event "$u2" 3  "以后都用中文跟我说话"
  seed_event "$u2" 4  "以后输出尽量用表格"
  seed_event "$u2" 5  "记住，跟我说话随意一点就好"
  seed_event "$u2" 6  "别解释太多背景，直接说怎么做"
  seed_event "$u2" 7  "以后先给结论，需要时再展开细节"
  seed_event "$u2" 8  "记住，我有个三岁的女儿"
  seed_event "$u2" 9  "记住，我在写 Q4 的续费增长方案"
  seed_event "$u2" 10 "记住，我本科读的是统计学"

  # --- 用户3：在读研究生（NLP） ---
  local u3="${SEED_USERS[2]}"
  seed_event "$u3" 1  "我是在读研究生，方向是 NLP"
  seed_event "$u3" 2  "记住，我在杭州"
  seed_event "$u3" 3  "以后实验代码都用 Python"
  seed_event "$u3" 4  "记住，模型统一用 PyTorch"
  seed_event "$u3" 5  "以后给结论要标出来源"
  seed_event "$u3" 6  "不要用“显然”“众所周知”这种词"
  seed_event "$u3" 7  "记住，我已经发表过两篇 ACL 论文"
  seed_event "$u3" 8  "记住，我会 SQL 和 R"
  seed_event "$u3" 9  "记住，导师要求我每周汇报一次进度"
  seed_event "$u3" 10 "记住，我有一台 M2 的 MacBook"

  # 等管线把 30 条处理完（entries 含 pending_review，不要求已生效）
  local in_list
  in_list=$(printf "'%s'," "${SEED_USERS[@]}"); in_list="${in_list%,}"
  wait_db "SELECT 1 WHERE (SELECT count(*) FROM entries WHERE user_source='app' AND user_id IN (${in_list})) >= 30" 240 \
    || { case_fail "240s 内真实用户记忆不足 30 条（当前 $(db "SELECT count(*) FROM entries WHERE user_source='app' AND user_id IN (${in_list})")）"; }

  # 敏感主题（identity/region）会停在 pending_review：统一确认，固定前置条件
  local u
  for u in "${SEED_USERS[@]}"; do
    activate_all "$u" app || { case_fail "activate_all ${u} 失败"; }
  done

  # 每用户至少 10 条生效记忆
  local n
  for u in "${SEED_USERS[@]}"; do
    n=$(db "SELECT count(*) FROM entries WHERE user_source='app' AND user_id='${u}' AND status IN ('active','degraded')")
    [[ "${n:-0}" -ge 10 ]] || { case_fail "${u} 生效记忆 ${n:-0} 条，不足 10"; }
  done

  # 装配可用 + 跨用户隔离：u1 的任一条目 id 不得出现在 u2 的包里
  local eid
  eid=$(db "SELECT id FROM entries WHERE user_source='app' AND user_id='${u1}' AND status IN ('active','degraded') ORDER BY rowid DESC LIMIT 1")
  [[ -n "$eid" ]] || { case_fail "取不到 ${u1} 的条目 id"; }
  http GET "/memory/app/${u1}"
  expect_status 200 || return 1
  http GET "/memory/app/${u2}"
  expect_status 200 || return 1
  printf '%s' "$BODY" | jq -e --arg id "$eid" '[.entries[].id] | index($id) == null' >/dev/null \
    || { case_fail "${u1} 的条目出现在 ${u2} 的装配包里（跨用户串数据）"; }

  printf '    seed: 3 用户 × 10 条已生效\n'
  case_pass
}

run_domain_seed() {
  run_case S1 "真实用户基线（3×10 条）" -- seed_all
}
