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

VPN_PROTOCOL="${VPN_PROTOCOL:-udp}"   # udp (nhanh) hoặc tcp (dễ đi qua tường lửa hơn)
VPN_WAIT="${VPN_WAIT:-150}"           # số giây tối đa chờ VPN lên
echo "VPN: NordVPN OpenVPN/$VPN_PROTOCOL, chờ tối đa ${VPN_WAIT}s mỗi nước"

start_vpn() { # $1=code $2=country $3=port
  # Không dùng --rm: nếu gluetun tự thoát (ví dụ sai mật khẩu) vẫn còn container để đọc log.
  docker rm -f "gt_$1" >/dev/null 2>&1 || true
  docker run -d --name "gt_$1" \
    --cap-add=NET_ADMIN --device /dev/net/tun \
    -e VPN_SERVICE_PROVIDER=nordvpn -e VPN_TYPE=openvpn -e OPENVPN_PROTOCOL="$VPN_PROTOCOL" \
    -e OPENVPN_USER="$NORDVPN_USER" -e OPENVPN_PASSWORD="$NORDVPN_PASS" \
    -e SERVER_COUNTRIES="$2" -e HTTPPROXY=on -e LOG_LEVEL=info -e UPDATER_PERIOD=0 \
    -p "127.0.0.1:$3:8888" qmcgaw/gluetun:v3 >/dev/null
}

wait_vpn() { # $1=code ; chờ tới khi container healthy
  local deadline=$((SECONDS + VPN_WAIT))
  while (( SECONDS < deadline )); do
    s=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}/{{.State.Status}}' "gt_$1" 2>/dev/null || echo "gone/gone")
    [[ "$s" == healthy/* ]] && return 0
    [[ "$s" == */exited || "$s" == */dead || "$s" == gone/* ]] && return 1
    sleep 3
  done
  return 1
}

# In log gluetun nhưng che IP và thông tin đăng nhập (repo public).
show_vpn_log() { # $1=code
  echo "::group::$1 – log gluetun (40 dòng cuối, đã che IP/tài khoản)"
  docker inspect -f 'Trạng thái container: {{.State.Status}}, exit code {{.State.ExitCode}}' "gt_$1" 2>&1 || echo "Container gt_$1 không còn."
  docker logs --tail 40 "gt_$1" 2>&1 | python3 -c '
import os, re, sys
secrets = [s for s in (os.environ.get("NORDVPN_USER"), os.environ.get("NORDVPN_PASS")) if s]
for line in sys.stdin:
    for s in secrets:
        line = line.replace(s, "***")
    line = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "x.x.x.x", line)
    line = re.sub(r"\b[0-9a-fA-F]{1,4}(:[0-9a-fA-F]{0,4}){3,7}\b", "x:x::x", line)
    sys.stdout.write(line)
'
  echo "::endgroup::"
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
        echo "::warning::$code: gluetun không kết nối được NordVPN trong ${VPN_WAIT}s."
        show_vpn_log "$code" > "$RESULTS/$code.vpnlog"   # in sau, để log các nước không chen lẫn nhau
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
  for code in "${!PORTS[@]}"; do [[ -f "$RESULTS/$code.vpnlog" ]] && cat "$RESULTS/$code.vpnlog"; done
  for code in "${!PORTS[@]}"; do docker rm -f "gt_$code" >/dev/null 2>&1 || true; done
  unset PORTS
  i=$((i + BATCH))
done

python monitor.py alert --results "$RESULTS" --state state/state.json

# Nếu KHÔNG nước nào kết nối được VPN thì cho job báo đỏ (GitHub cũng gửi mail), không im lặng.
total=$(ls "$RESULTS"/*.json 2>/dev/null | wc -l)
vpn_bad=$(grep -l '"kind": "vpn"' "$RESULTS"/*.json 2>/dev/null | wc -l)
echo "Kết nối VPN lỗi: $vpn_bad/$total"
if (( total > 0 && vpn_bad == total )); then
  echo "::error::Tất cả $total thị trường đều không kết nối được NordVPN. Xem nhóm log gluetun ở trên."
  exit 1
fi
