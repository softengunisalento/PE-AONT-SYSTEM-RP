#!/usr/bin/env bash
# Start the PE-AONT LIGHT system. PE-AONT parameters can be overridden via env:
#   PEAONT_E=3 PEAONT_K=4 PEAONT_F=2 ./scripts/start.sh
# Set TIMER_ENABLED=false to disable the background TimerTask (recommended for
# benchmarking against the /benchmark/* synchronous endpoints).
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose up -d --build
echo
echo "PE-AONT LIGHT is up:"
echo "  nodo01  http://localhost:8081/nodo01/"
echo "  nodo02  http://localhost:8082/nodo02/"
echo "  nodo03  http://localhost:8083/nodo03/"
echo "  nodo04  http://localhost:8084/nodo04/"
echo "  register http://localhost:8085/register/registro/"
echo
echo "Active config: PEAONT_E=${PEAONT_E:-2} PEAONT_K=${PEAONT_K:-4} PEAONT_F=${PEAONT_F:-2} PEAONT_L=${PEAONT_L:-7}"
