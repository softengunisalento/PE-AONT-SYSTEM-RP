#!/usr/bin/env bash
# pi-healthcheck.sh — end-to-end health check del cluster Pi PE-AONT.
#
# Verifica in cascata:
#   1. Rete locale del Mac (interfaccia, gateway)
#   2. Raggiungibilità + qualità rete (loss + jitter) sui 5 IP
#   3. SSH key-based + info per Pi (SSID, IP wlan0, temp, uptime)
#   4. Servizi PE-AONT (HTTP 200 su /data/lista sui 4 nodi, TCP register)
#   5. Container peaont-mongo running su ogni Pi
#   6. Round-trip end-to-end: POST /data/benchmark/process + GET reconstruction
#
# Output: status colorato + riepilogo PASS/WARN/FAIL.
# Exit 0 se tutto OK (eventuali WARN ok), exit 1 se almeno un FAIL.
#
# Usage:
#   ./deploy/pi-healthcheck.sh

set -uo pipefail   # NO set -e: vogliamo continuare anche se qualcosa fallisce

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/_lib.sh"

PASS=0; WARN_C=0; FAIL=0
mark_ok()   { ok   "$@"; PASS=$((PASS+1)); }
mark_warn() { warn "$@"; WARN_C=$((WARN_C+1)); }
mark_fail() { err  "$@"; FAIL=$((FAIL+1)); }

# Cleanup temp dir
TMPD=$(mktemp -d); trap 'rm -rf "$TMPD"' EXIT

echo "============================================================"
echo " PE-AONT Pi cluster health check  —  $(date '+%Y-%m-%d %H:%M:%S')"
echo "============================================================"

# ──────────────────────────────────────────────────────────────
log "[1/6] Rete locale del Mac"
# ──────────────────────────────────────────────────────────────
wifi=$(networksetup -getairportnetwork en0 2>/dev/null | sed 's/Current Wi-Fi Network: //')
mac_ip4=$(ifconfig en0 2>/dev/null | awk '/inet / {print $2; exit}')
gw=$(netstat -nr -f inet | awk '$1=="default" {print $2; exit}')
echo "  WiFi:   ${wifi:-(non su WiFi / cablato)}"
echo "  IP:     ${mac_ip4:-?}"
echo "  GW:     ${gw:-?}"
if ping -c 1 -W 2 "${gw:-192.168.1.1}" >/dev/null 2>&1; then
    mark_ok "gateway raggiungibile"
else
    mark_warn "gateway ${gw:-?} NON raggiungibile (rete del Mac instabile?)"
fi

# ──────────────────────────────────────────────────────────────
log "[2/6] Raggiungibilità + qualità rete (10 ping x Pi, parallelo)"
# ──────────────────────────────────────────────────────────────
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    ( ping -c 10 -W 1 "$ip" >"$TMPD/ping_$role" 2>&1 ) &
done
wait
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    loss=$(grep -oE "[0-9.]+% packet loss" "$TMPD/ping_$role")
    rtt=$(grep round-trip "$TMPD/ping_$role" | sed 's|.*= ||')
    loss_int=${loss%%.*}
    loss_int=${loss_int:-100}
    if [[ -z "$rtt" ]] || (( loss_int >= 100 )); then
        mark_fail "$(printf '%-9s %-15s OFFLINE (no reply)' "$role" "$ip")"
        continue
    fi
    sigma_field=$(echo "$rtt" | awk -F/ '{print $4}')
    sigma_int=${sigma_field%%.*}
    sigma_int=${sigma_int:-999}
    line=$(printf '%-9s %-15s loss=%-7s rtt=%s' "$role" "$ip" "$loss" "$rtt")
    if (( loss_int > 0 )) || (( sigma_int > 30 )); then
        mark_fail "$line  ← jitter/loss inaccettabile"
    elif (( sigma_int > 5 )); then
        mark_warn "$line  ← jitter alto, misure full saranno rumorose"
    else
        mark_ok "$line"
    fi
done

# ──────────────────────────────────────────────────────────────
log "[3/6] SSH key-based + info Pi (parallelo)"
# ──────────────────────────────────────────────────────────────
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    (
        out=$(ssh "${SSH_OPTS_ARR[@]}" "${SSH_USER}@${ip}" '
            ssid=$(iwgetid -r 2>/dev/null)
            ips=$(ip -4 -o addr show wlan0 2>/dev/null | awk "{print \$4}" | paste -sd " " -)
            temp=$(awk "{printf \"%.1fC\", \$1/1000}" /sys/class/thermal/thermal_zone0/temp 2>/dev/null)
            up=$(awk "{print int(\$1/60)\"m\"}" /proc/uptime)
            printf "ssid=%-22s ips=%-25s temp=%-7s up=%s\n" "$ssid" "$ips" "$temp" "$up"
        ' 2>&1 | tr -d "\n")
        if [[ "$out" == ssid=* ]]; then
            printf "  ✓ %-9s %-15s %s\n" "$role" "$ip" "$out" > "$TMPD/ssh_$role"
            echo PASS > "$TMPD/ssh_status_$role"
        else
            printf "  ✗ %-9s %-15s SSH FAIL: %s\n" "$role" "$ip" "${out:0:70}" > "$TMPD/ssh_$role"
            echo FAIL > "$TMPD/ssh_status_$role"
        fi
    ) &
done
wait
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}
    cat "$TMPD/ssh_$role"
    [[ "$(cat $TMPD/ssh_status_$role)" == PASS ]] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))
done

# ──────────────────────────────────────────────────────────────
log "[4/6] Servizi PE-AONT (HTTP nodi + TCP register)"
# ──────────────────────────────────────────────────────────────
for entry in "${NODE_ROLES[@]}"; do
    role=${entry%%:*}; ip=${entry##*:}
    code=$(curl -s -m 5 -o /dev/null -w "%{http_code}" "http://${ip}:${NODE_PORT}/${role}/data/lista" 2>/dev/null || echo "0")
    if [[ "$code" == "200" ]]; then
        mark_ok "$(printf '%-9s %-15s HTTP %s (/data/lista)' "$role" "$ip" "$code")"
    else
        mark_fail "$(printf '%-9s %-15s HTTP %s (atteso 200)' "$role" "$ip" "$code")"
    fi
done
if (echo > /dev/tcp/"${REGISTER_IP}"/"${REGISTER_PORT}") 2>/dev/null; then
    mark_ok "$(printf '%-9s %-15s TCP %s aperto' "register" "$REGISTER_IP" "$REGISTER_PORT")"
else
    mark_fail "$(printf '%-9s %-15s TCP %s CHIUSO' "register" "$REGISTER_IP" "$REGISTER_PORT")"
fi

# ──────────────────────────────────────────────────────────────
log "[5/6] Container peaont-mongo running su ogni Pi"
# ──────────────────────────────────────────────────────────────
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    state=$(ssh "${SSH_OPTS_ARR[@]}" "${SSH_USER}@${ip}" \
        "echo raspberry | sudo -S docker inspect -f '{{.State.Status}}' ${MONGO_CONTAINER:-peaont-mongo} 2>/dev/null" 2>/dev/null \
        | tail -1)
    if [[ "$state" == "running" ]]; then
        mark_ok "$(printf '%-9s peaont-mongo: running' "$role")"
    elif [[ -z "$state" ]]; then
        mark_warn "$(printf '%-9s peaont-mongo: ASSENTE (lancia pi-deploy.sh)' "$role")"
    else
        mark_warn "$(printf '%-9s peaont-mongo: %s' "$role" "$state")"
    fi
done

# ──────────────────────────────────────────────────────────────
log "[6/6] Round-trip end-to-end (POST processing + GET reconstruction)"
# ──────────────────────────────────────────────────────────────
obj="health_$(date +%s)_$$"
# 256-byte body: abbastanza grande per qualunque config valida (k fino a 8 → l=15
# minimo 16 byte/frag), evita gli edge case di split su payload mini.
body="healthcheck-$(printf 'A%.0s' $(seq 1 256))-end"
post=$(curl -s -m 30 -X POST "http://${NODE01_IP}:${NODE_PORT}/nodo01/data/benchmark/process" \
    -H 'Content-Type: application/json' \
    -d "{\"id\":\"01\",\"object\":\"${obj}\",\"body\":\"${body}\"}" 2>&1)
if echo "$post" | grep -q '"success":true'; then
    ms=$(echo "$post" | grep -oE '"processingTimeMs":[0-9.]+' | cut -d: -f2 | head -1)
    mark_ok "POST processing OK (server processingTimeMs=${ms:-?})"
    got=$(curl -s -m 30 "http://${NODE01_IP}:${NODE_PORT}/nodo01/data/object?object=${obj}" 2>&1 | tr -d '\0')
    if echo "$got" | grep -q "$body"; then
        mark_ok "GET reconstruction: body PASS (round-trip integro)"
    else
        mark_fail "GET reconstruction: body MISMATCH (${got:0:120})"
    fi
else
    mark_fail "POST processing FALLITO: ${post:0:220}"
fi

# ──────────────────────────────────────────────────────────────
echo
echo "============================================================"
echo " SUMMARY"
echo "============================================================"
printf "  ✓ PASS : %d\n" "$PASS"
printf "  ! WARN : %d\n" "$WARN_C"
printf "  ✗ FAIL : %d\n" "$FAIL"
echo
if (( FAIL == 0 )); then
    if (( WARN_C == 0 )); then
        ok "✅ CLUSTER PRONTO — tutto verde. Puoi lanciare smoke/sweep."
        echo
        echo "Suggerito:"
        echo "  nohup ./deploy/sweep.sh --e 2,3,4,5,6,7 --k 4,6,8 --f 2 \\"
        echo "    --mode full,core,breakdown,full-encryption,full-encryption-full,aes-baseline \\"
        echo "    --sizes 1kb,5kb,10kb,50kb,100kb,500kb,1mb,5mb,10mb \\"
        echo "    --format json,files --iterations 30 --warmup 5 --delay-ms 300 \\"
        echo "    --ssh-sample-secs 3 < /dev/null > /tmp/sweep_final.log 2>&1 &"
        exit 0
    else
        warn "⚠  CLUSTER USABILE ma con $WARN_C warning. Vedi sopra prima di lanciare sweep lunghi."
        exit 0
    fi
else
    err "❌ $FAIL problemi rilevati. NON lanciare lo sweep finché non sono risolti."
    echo
    echo "Hint:"
    echo "  - se loss=100% su un Pi: è offline o su rete sbagliata"
    echo "  - se SSH FAIL: chiave persa o IP cambiato (controlla 'arp -a | grep d8:3a:dd')"
    echo "  - se HTTP != 200 ma SSH ok: servizi giù → ./deploy/pi-deploy.sh --e 2 --k 4 --f 2 --no-build --validate"
    echo "  - se round-trip MISMATCH: peer fuori sync → pi-tear.sh --wipe poi pi-deploy.sh"
    exit 1
fi
