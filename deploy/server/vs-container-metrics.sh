#!/usr/bin/env bash
# Write container health for node-exporter's textfile collector (run every minute by vs-container-metrics.timer).
# Replaces cAdvisor, which cannot read container names from Docker 29's API.
set -euo pipefail

DIR=/var/lib/node_exporter/textfile
OUT="$DIR/vs_containers.prom"
SERVICES=(api worker worker-fast web postgres redis)
MONITORING=(prometheus alertmanager node-exporter blackbox-exporter)

mkdir -p "$DIR"
{
  echo "# HELP vs_container_running 1 if the Video Studio container is running, else 0."
  echo "# TYPE vs_container_running gauge"
  echo "# HELP vs_container_restart_count Docker restart count of the container."
  echo "# TYPE vs_container_restart_count counter"
  echo "# HELP vs_container_healthy 1 if the container healthcheck reports healthy (or has none), else 0."
  echo "# TYPE vs_container_healthy gauge"
  targets=()
  for svc in "${SERVICES[@]}"; do targets+=("$svc=video-studio-$svc-1"); done
  for svc in "${MONITORING[@]}"; do targets+=("monitoring-$svc=video-studio-monitoring-$svc-1"); done
  for target in "${targets[@]}"; do
    svc="${target%%=*}" name="${target#*=}"
    if state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null)"; then
      read -r running restarts health <<<"$state"
    else
      running=false restarts=0 health=missing
    fi
    echo "vs_container_running{service=\"$svc\"} $([[ $running == true ]] && echo 1 || echo 0)"
    echo "vs_container_restart_count{service=\"$svc\"} $restarts"
    echo "vs_container_healthy{service=\"$svc\"} $([[ $health == healthy || $health == none ]] && echo 1 || echo 0)"
  done
} > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
/opt/video-studio/vs-reboot-metric.sh
