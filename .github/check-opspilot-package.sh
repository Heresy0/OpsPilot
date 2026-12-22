#!/usr/bin/env bash
# 缺包、公开、匿名可读或上游状态不明均阻断，禁止让发布作业创建包。
set -euo pipefail
package=$(gh api users/Heresy0/packages/container/opspilot-control --jq '[.name,.visibility] | @tsv')
[[ "$package" == $'opspilot-control\tprivate' ]] || { echo '缺少已核验的私有包' >&2; exit 1; }
status=$(curl -q -sS --max-time 15 -o /dev/null -w '%{http_code}' \
  'https://ghcr.io/token?service=ghcr.io&scope=repository:heresy0/opspilot-control:pull')
case "$status" in
  401|403) echo 'GHCR 私有包已确认，匿名拉取授权被拒绝' ;;
  *) echo "匿名拉取核验未通过（HTTP $status）" >&2; exit 1 ;;
esac
