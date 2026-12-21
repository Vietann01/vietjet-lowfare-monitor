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

# Bỏ khoảng trắng / xuống dòng thừa khi dán secret (rất hay gặp, làm NordVPN báo AUTH_FAILED).
NORDVPN_USER="$(printf '%s' "$NORDVPN_USER" | tr -d '[:space:]')"
NORDVPN_PASS="$(printf '%s' "$NORDVPN_PASS" | tr -d '[:space:]')"
export NORDVPN_USER NORDVPN_PASS
# Chỉ in độ dài và dạng, KHÔNG in nội dung, để kiểm tra đã dán đúng loại tài khoản chưa.
echo "NORDVPN_USER: ${#NORDVPN_USER} ký tự$([[ "$NORDVPN_USER" == *@* ]] && echo ', CÓ dấu @ (đây là email, SAI: phải dùng Service credentials)'); NORDVPN_PASS: ${#NORDVPN_PASS} ký tự"

# Tùy chọn: NORDVPN_TOKEN (Nord Account > NordVPN > Set up manually > Access token).
# Có token thì hỏi thẳng API của NordVPN lấy service credentials + khóa NordLynx (WireGuard):
# vừa kiểm tra được tài khoản, vừa dùng được WireGuard (nhanh, ổn định hơn OpenVPN).
WG_KEY=""
if [[ -n "${NORDVPN_TOKEN:-}" ]]; then
  NORDVPN_TOKEN="$(printf '%s' "$NORDVPN_TOKEN" | tr -d '[:space:]')"
  api=$(curl -s -m 20 -w '\n%{http_code}' -u "token:$NORDVPN_TOKEN" https://api.nordvpn.com/v1/users/services/credentials)
  http="${api##*$'\n'}"; body="${api%$'\n'*}"
  if [[ "$http" == 200 ]]; then
    mapfile -t CR < <(printf '%s' "$body" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("username","")); print(d.get("password","")); print(d.get("nordlynx_private_key",""))')
    for x in "${CR[@]}"; do [[ -n "$x" ]] && echo "::add-mask::$x"; done
    if [[ -n "${CR[0]:-}" ]]; then
      [[ "${CR[0]}" == "$NORDVPN_USER" ]] && u_ok="KHỚP" || u_ok="KHÔNG KHỚP"
      [[ "${CR[1]}" == "$NORDVPN_PASS" ]] && p_ok="KHỚP" || p_ok="KHÔNG KHỚP"
      echo "API NordVPN: tài khoản hợp lệ. So với secret: NORDVPN_USER $u_ok, NORDVPN_PASS $p_ok. Dùng giá trị lấy từ API."
      NORDVPN_USER="${CR[0]}"; NORDVPN_PASS="${CR[1]}"; export NORDVPN_USER NORDVPN_PASS
    fi
    WG_KEY="${CR[2]:-}"
  else
    echo "::warning::API NordVPN trả về HTTP $http với NORDVPN_TOKEN (token sai/hết hạn, hoặc tài khoản không còn gói NordVPN). Dùng NORDVPN_USER/PASS."
    printf '%s' "$body" | head -c 300; echo
  fi
fi
VPN_TYPE="${VPN_TYPE:-}"
[[ -z "$VPN_TYPE" || "$VPN_TYPE" == auto ]] && { [[ -n "$WG_KEY" ]] && VPN_TYPE=wireguard || VPN_TYPE=openvpn; }
if [[ "$VPN_TYPE" == wireguard && -z "$WG_KEY" ]]; then
  echo "::warning::Chưa có khóa NordLynx (cần secret NORDVPN_TOKEN hợp lệ), chuyển về OpenVPN."; VPN_TYPE=openvpn
fi

# Danh sách server NordVPN có sẵn trong gluetun có thể cũ (IP đã đổi -> kết nối treo).
# Tải danh sách mới nhất 1 lần mỗi lượt, mọi container dùng chung (chỉ đọc bản sao riêng).
GLUETUN_DATA="$PWD/.gluetun-data"
rm -rf "$GLUETUN_DATA" && mkdir -p "$GLUETUN_DATA" && chmod 777 "$GLUETUN_DATA"
if timeout 180 docker run --rm -v "$GLUETUN_DATA:/gluetun" qmcgaw/gluetun:v3 update -enduser -providers nordvpn >"$GLUETUN_DATA.log" 2>&1 \
   || timeout 180 docker run --rm -v "$GLUETUN_DATA:/gluetun" qmcgaw/gluetun:v3 update -providers nordvpn >>"$GLUETUN_DATA.log" 2>&1; then
  echo "Đã cập nhật danh sách server NordVPN mới nhất."
else
  echo "::warning::Không cập nhật được danh sách server NordVPN, dùng danh sách có sẵn trong gluetun."
  tail -5 "$GLUETUN_DATA.log" | sed -E 's/\b[0-9]{1,3}(\.[0-9]{1,3}){3}\b/x.x.x.x/g'
  rm -rf "$GLUETUN_DATA"; GLUETUN_DATA=""
fi

BATCH="${BATCH:-4}"   # số nước (= số phiên NordVPN) chạy cùng lúc
RESULTS=results
rm -rf "$RESULTS" && mkdir -p "$RESULTS"

# Chạy tay theo tên nước (MARKETS) thì cho phép cả nước đang tắt, để thử lại kết nối.
mapfile -t ROWS < <(python monitor.py list ${MARKETS:+--all})
if [[ -n "${MARKETS:-}" ]]; then
  FILTERED=()
  for r in "${ROWS[@]}"; do [[ " $MARKETS " == *" ${r%%$'\t'*} "* ]] && FILTERED+=("$r"); done
  ROWS=("${FILTERED[@]}")
fi
echo "Thị trường: ${#ROWS[@]}"

VPN_PROTOCOL="${VPN_PROTOCOL:-tcp}"   # tcp (ổn định hơn trên GitHub) hoặc udp
# NordVPN giới hạn 10 thiết bị; phiên WireGuard cũ còn được tính vài phút sau khi tắt container.
# Đổi server liên tục tạo thêm phiên mới, càng làm vượt giới hạn (benchtest 21/12: CZ chạy riêng nối ngay,
# chạy chồng với lượt khác thì hỏng cả 5 server). Nên: ít server, chờ lâu hơn mỗi server.
VPN_TRY_SECONDS="${VPN_TRY_SECONDS:-90}" # mỗi lần thử 1 server; quá hạn thì đổi server khác
VPN_TRIES="${VPN_TRIES:-2}"              # số server thử tối đa cho mỗi nước
echo "VPN: NordVPN $([[ $VPN_TYPE == wireguard ]] && echo WireGuard/NordLynx || echo OpenVPN/$VPN_PROTOCOL), thử tối đa $VPN_TRIES server x ${VPN_TRY_SECONDS}s mỗi nước"

start_vpn() { # $1=code $2=country $3=port
  # Không dùng --rm: nếu gluetun tự thoát (ví dụ sai mật khẩu) vẫn còn container để đọc log.
  # Mỗi lần start, gluetun chọn ngẫu nhiên 1 server NordVPN trong nước đó.
  docker rm -f "gt_$1" >/dev/null 2>&1 || true
  local vol=()
  if [[ -n "$GLUETUN_DATA" ]]; then
    rm -rf "$GLUETUN_DATA-$1" && cp -r "$GLUETUN_DATA" "$GLUETUN_DATA-$1" && chmod -R 777 "$GLUETUN_DATA-$1"
    vol=(-v "$GLUETUN_DATA-$1:/gluetun")
  fi
  docker run -d --name "gt_$1" "${vol[@]}" \
    --cap-add=NET_ADMIN --device /dev/net/tun \
    -e VPN_SERVICE_PROVIDER=nordvpn -e VPN_TYPE="$VPN_TYPE" -e OPENVPN_PROTOCOL="$VPN_PROTOCOL" \
    -e OPENVPN_USER="$NORDVPN_USER" -e OPENVPN_PASSWORD="$NORDVPN_PASS" -e WIREGUARD_PRIVATE_KEY="$WG_KEY" \
    -e SERVER_COUNTRIES="$2" -e HTTPPROXY=on -e LOG_LEVEL=info -e UPDATER_PERIOD=0 \
    -p "127.0.0.1:$3:8888" qmcgaw/gluetun:v3 >/dev/null
}

# Sẵn sàng = đi được ra Internet qua proxy của gluetun (firewall gluetun chặn mọi thứ khi VPN chưa lên).
proxy_ok() { # $1=port
  curl -s -m 8 -x "http://127.0.0.1:$1" https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -q '^loc='
}

# gluetun cứ thử lại đúng server cũ nếu server đó chết, nên quá hạn thì tạo lại container để đổi server.
wait_vpn() { # $1=code $2=country $3=port
  local try deadline s
  VPN_TRY_USED=$VPN_TRIES
  for try in $(seq 1 "$VPN_TRIES"); do
    (( try > 1 )) && { echo "$1: lần $((try-1)) không lên, đổi server khác"; start_vpn "$1" "$2" "$3"; }
    deadline=$((SECONDS + VPN_TRY_SECONDS))
    while (( SECONDS < deadline )); do
      proxy_ok "$3" && { echo "$1: VPN đã kết nối (lần $try)"; VPN_TRY_USED=$try; return 0; }
      s=$(docker inspect -f '{{.State.Status}}' "gt_$1" 2>/dev/null || echo gone)
      [[ "$s" == exited || "$s" == dead || "$s" == gone ]] && break
      if docker logs --tail 20 "gt_$1" 2>&1 | grep -q "country specified is not valid"; then
        echo "::error::$1: NordVPN không có server ở nước '$2'. Tắt nước này trong markets.yml."
        return 1
      fi
      if docker logs --tail 20 "gt_$1" 2>&1 | grep -q AUTH_FAILED; then
        echo "::error::$1: NordVPN báo AUTH_FAILED: sai NORDVPN_USER/NORDVPN_PASS (phải là Service credentials)."
        return 1
      fi
      sleep 3
    done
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

run_rows() { # $1=nhãn nhóm; chạy các dòng trong mảng LIST theo nhóm BATCH
local i=0
while (( i < ${#LIST[@]} )); do
  t_batch=$SECONDS
  chunk=("${LIST[@]:i:BATCH}")
  port=8801
  declare -A PORTS=() COUNTRY=()
  for r in "${chunk[@]}"; do
    code="${r%%$'\t'*}"; country="${r#*$'\t'}"
    PORTS[$code]=$port; COUNTRY[$code]=$country
    start_vpn "$code" "$country" "$port" || echo "$code: không khởi động được VPN"
    port=$((port + 1))
  done
  pids=()
  for code in "${!PORTS[@]}"; do
    (
      rm -f "$RESULTS/$code.vpnlog"
      t_vpn=$SECONDS
      if wait_vpn "$code" "${COUNTRY[$code]}" "${PORTS[$code]}"; then
        t_chk=$SECONDS
        python monitor.py check --market "$code" --proxy "http://127.0.0.1:${PORTS[$code]}" --out "$RESULTS"
        # Số đo cho benchtest: thời gian nối VPN, số server phải thử, thời gian kiểm tra trang.
        echo "{\"vpn_seconds\": $((t_chk - t_vpn)), \"vpn_tries\": $VPN_TRY_USED, \"check_seconds\": $((SECONDS - t_chk)), \"retried\": ${RETRY_PASS:-false}}" > "$RESULTS/$code.bench"
      else
        echo "{\"vpn_seconds\": $((SECONDS - t_vpn)), \"vpn_tries\": $VPN_TRIES, \"check_seconds\": 0, \"retried\": ${RETRY_PASS:-false}}" > "$RESULTS/$code.bench"
        echo "::warning::$code: gluetun không kết nối được NordVPN sau $VPN_TRIES server."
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
  unset PORTS COUNTRY
  echo "$1 $((i / BATCH + 1)): ${#chunk[@]} nước, $((SECONDS - t_batch)) giây"
  i=$((i + BATCH))
done
}

T_START=$SECONDS
LIST=("${ROWS[@]}")
RETRY_PASS=false
run_rows "Nhóm"

# Thử lại cuối lượt: NordVPN tính cả phiên vừa tắt vào giới hạn thiết bị trong vài phút, nên các nước
# chạy sau hay không nối được. Chờ phiên cũ được giải phóng rồi thử lại riêng các nước lỗi VPN.
RETRY=()
for r in "${ROWS[@]}"; do
  code="${r%%$'\t'*}"
  grep -q '"kind": "vpn"' "$RESULTS/$code.json" 2>/dev/null && RETRY+=("$r")
done
if (( ${#RETRY[@]} > 0 && ${#RETRY[@]} < ${#ROWS[@]} )); then
  echo "Thử lại cuối lượt ${#RETRY[@]} nước lỗi VPN: $(printf '%s ' "${RETRY[@]%%$'\t'*}")(chờ ${RETRY_COOLDOWN:-60}s cho NordVPN giải phóng phiên cũ)"
  sleep "${RETRY_COOLDOWN:-60}"
  LIST=("${RETRY[@]}")
  RETRY_PASS=true
  run_rows "Thử lại nhóm"
elif (( ${#RETRY[@]} > 0 )); then
  echo "Tất cả nước đều lỗi VPN: không thử lại (lỗi chung, không phải do hết chỗ)."
fi

echo "Tổng thời gian kiểm tra các thị trường: $((SECONDS - T_START)) giây"
python monitor.py bench --results "$RESULTS" --seconds "$((SECONDS - T_START))" || true

if [[ -n "${BENCHTEST:-}" ]]; then
  # Benchtest: chạy logic cảnh báo trên BẢN SAO trạng thái, KHÔNG gửi Telegram (chỉ in ra log),
  # không ghi đè state/state.json (bước lưu trạng thái cũng bỏ qua).
  cp state/state.json /tmp/bench-state.json 2>/dev/null || true
  env -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID python monitor.py alert --results "$RESULTS" --state /tmp/bench-state.json
  exit 0
fi

if [[ -n "${ON_DEMAND:-}" ]]; then
  # Chạy từ nút bấm trong Telegram: gửi báo cáo ngay, không đụng trạng thái cảnh báo định kỳ.
  python monitor.py report --results "$RESULTS" --by "${REQUESTED_BY:-}"
  exit 0
fi
python monitor.py alert --results "$RESULTS" --state state/state.json

# Nếu KHÔNG nước nào kết nối được VPN thì cho job báo đỏ (GitHub cũng gửi mail), không im lặng.
total=$(ls "$RESULTS"/*.json 2>/dev/null | wc -l)
vpn_bad=$(grep -l '"kind": "vpn"' "$RESULTS"/*.json 2>/dev/null | wc -l)
echo "Kết nối VPN lỗi: $vpn_bad/$total"
if (( total > 0 && vpn_bad == total )); then
  echo "::error::Tất cả $total thị trường đều không kết nối được NordVPN. Xem nhóm log gluetun ở trên."
  exit 1
fi
