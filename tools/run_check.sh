#!/bin/bash
# 用法：run_check.sh <workflow檔> <daily|intraday> [no-run]
# 觸發 workflow → 等完成 → 失敗重試一次 → 跑網站自我檢查 → 印 RESULT / CHECK 行
R=repos/a0983488865-sys/sus-stock-picker
WF=$1; EXP=$2
wait_run() { # $1=workflow
  sleep 25
  local N=$(gh api "$R/actions/workflows/$1/runs?per_page=1" --jq '.workflow_runs[0].id')
  local S=""
  for i in $(seq 1 30); do S=$(gh api $R/actions/runs/$N --jq '.status+" "+(.conclusion//"")'); [[ $S == completed* ]] && break; sleep 20; done
  echo "$N $S"
}
if [ "$3" != "no-run" ]; then
  gh api -X POST $R/actions/workflows/$WF/dispatches -f ref=main
  out=$(wait_run $WF); echo "RUN1 $out"
  if [[ $out != *success* ]]; then
    gh api -X POST $R/actions/workflows/$WF/dispatches -f ref=main
    out=$(wait_run $WF); echo "RUN2 $out"
  fi
  [[ $out == *success* ]] && echo "RESULT success" || echo "RESULT failed run=${out%% *}"
fi
gh api -X POST $R/actions/workflows/check.yml/dispatches -f ref=main -f "inputs[expect]=$EXP"
c=$(wait_run check.yml); CN=${c%% *}
J=$(gh api $R/actions/runs/$CN/jobs --jq '.jobs[0].id')
gh api $R/actions/jobs/$J/logs | grep -E "INFO |CHECK_OK|CHECK_FAIL " | grep -v print | sed 's/^[^ ]* //'
