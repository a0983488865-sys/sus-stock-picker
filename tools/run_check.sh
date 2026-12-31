#!/bin/bash
# 用法：run_check.sh <workflow檔> <daily|intraday> [no-run]
# 觸發 workflow → 等完成 → 失敗重試一次 → 跑網站自我檢查 → 印 RESULT / CHECK 行
R=repos/a0983488865-sys/sus-stock-picker
WF=$1; EXP=$2
last_id() { gh api "$R/actions/workflows/$1/runs?per_page=1" --jq '.workflow_runs[0].id // 0'; }
wait_run() { # $1=workflow $2=觸發前最新 run id（等到出現比它新的 run，避免 GitHub 慢建立時誤讀舊 run）
  sleep 15
  local N=$(last_id $1)
  for i in $(seq 1 24); do [ "$N" != "$2" ] && break; sleep 15; N=$(last_id $1); done
  [ "$N" == "$2" ] && { echo "$N not_created"; return; }
  local S=""
  for i in $(seq 1 30); do S=$(gh api $R/actions/runs/$N --jq '.status+" "+(.conclusion//"")'); [[ $S == completed* ]] && break; sleep 20; done
  echo "$N $S"
}
if [ "$3" != "no-run" ]; then
  P=$(last_id $WF); gh api -X POST $R/actions/workflows/$WF/dispatches -f ref=main
  out=$(wait_run $WF $P); echo "RUN1 $out"
  if [[ $out != *success* ]]; then
    P=$(last_id $WF); gh api -X POST $R/actions/workflows/$WF/dispatches -f ref=main
    out=$(wait_run $WF $P); echo "RUN2 $out"
  fi
  [[ $out == *success* ]] && echo "RESULT success" || echo "RESULT failed run=${out%% *}"
fi
P=$(last_id check.yml); gh api -X POST $R/actions/workflows/check.yml/dispatches -f ref=main -f "inputs[expect]=$EXP"
c=$(wait_run check.yml $P); CN=${c%% *}
J=$(gh api $R/actions/runs/$CN/jobs --jq '.jobs[0].id')
gh api $R/actions/jobs/$J/logs | grep -E "INFO |CHECK_OK|CHECK_FAIL " | grep -v print | sed 's/^[^ ]* //'
