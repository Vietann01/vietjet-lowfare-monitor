#!/usr/bin/env bash
# Chạy một lượt kiểm tra cho mọi thị trường đang bật.
# Mỗi nước: 1 container gluetun (NordVPN) mở HTTP proxy, Playwright đi qua proxy đó.
# Chạy theo nhóm BATCH nước một lúc để runner 2 nhân không quá tải.
#
# Cần biến môi trường (đặt trong GitHub Secrets, KHÔNG ghi vào code):
#   NORDVPN_USER, NORDVPN_PASS  : NordVPN "service credentials" (Nord Account > Manual setup)
#   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
# Tùy chọn: MARKETS="VN KR JP" để chỉ chạy vài nước; BATCH=6.
set -uo pipefail
cd "$(dirname "$0")"

missing=()
for v in NORDVPN_USER NORDVPN_PASS TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID; do
  [[ -z "${!v:-}" ]] && missing+=("$v")
done
if (( ${#missing[@]} )); then
  echo "::error::THIẾU SECRET: ${missing[*]}. Vào Settings > Secrets and variables > Actions để thêm (đúng tên, viết hoa)."
  exit 1
fi

BATCH="${BATCH:-6}"
RESULTS=results
rm -rf "$RESULTS" && mkdir -p "$RESULTS"

mapfile -t ROWS < <(python monitor.py list)
if [[ -n "${MARKETS:-}" ]]; then
  FILTERED=()
  for r in "${ROWS[@]}"; do [[ " $MARKETS " == *" ${r%%$'\t'*} "* ]] && FILTERED+=("$r"); done
  ROWS=("${FILTERED[@]}")
fi
echo "Thị trường: ${#ROWS[@]}"

start_vpn() { # $1=code $2=country $3=port
  docker run -d --rm --name "gt_$1" \
    --cap-add=NET_ADMIN --device /dev/net/tun \
    -e VPN_SERVICE_PROVIDER=nordvpn -e VPN_TYPE=openvpn \
    -e OPENVPN_USER="$NORDVPN_USER" -e OPENVPN_PASSWORD="$NORDVPN_PASS" \
    -e SERVER_COUNTRIES="$2" -e HTTPPROXY=on -e LOG_LEVEL=error \
    -p "127.0.0.1:$3:8888" qmcgaw/gluetun:v3 >/dev/null
}

wait_vpn() { # $1=code ; chờ tối đa 90 giây tới khi container healthy
  for _ in $(seq 1 45); do
    s=$(docker inspect -f '{{.State.Health.Status}}' "gt_$1" 2>/dev/null || echo gone)
    [[ "$s" == healthy ]] && return 0
    [[ "$s" == gone ]] && return 1
    sleep 2
  done
  return 1
}

i=0
while (( i < ${#ROWS[@]} )); do
  chunk=("${ROWS[@]:i:BATCH}")
  port=8801
  declare -A PORTS=()
  for r in "${chunk[@]}"; do
    code="${r%%$'\t'*}"; country="${r#*$'\t'}"
    PORTS[$code]=$port
    start_vpn "$code" "$country" "$port" || echo "$code: không khởi động được VPN"
    port=$((port + 1))
  done
  pids=()
  for code in "${!PORTS[@]}"; do
    (
      if wait_vpn "$code"; then
        python monitor.py check --market "$code" --proxy "http://127.0.0.1:${PORTS[$code]}" --out "$RESULTS"
      else
        echo "$code: gluetun không sẵn sàng. Log gluetun (lỗi gần nhất):"
        docker logs --tail 5 "gt_$code" 2>&1 | grep -iE "error|auth|fail" | sed -E 's/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/x.x.x.x/g' || true
        # Không có VPN: vẫn ghi kết quả "lỗi VPN" để bước alert đếm.
        python - "$code" "$RESULTS" <<'PY'
import json, sys, datetime as dt
code, out = sys.argv[1], sys.argv[2]
json.dump({"market": code, "name": code, "url": "", "issues": [{"kind": "vpn", "severity": "low",
           "detail": "Không kết nối được NordVPN."}], "cards": [],
           "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")},
          open(f"{out}/{code}.json", "w"))
print(f"{code}: vpn")
PY
      fi
    ) &
    pids+=($!)
  done
  for p in "${pids[@]}"; do wait "$p"; done
  for code in "${!PORTS[@]}"; do docker stop "gt_$code" >/dev/null 2>&1 || true; done
  unset PORTS
  i=$((i + BATCH))
done

python monitor.py alert --results "$RESULTS" --state state/state.json
