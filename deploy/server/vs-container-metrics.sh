#!/usr/bin/env bash
# Write container health for node-exporter's textfile collector (run every minute by vs-container-metrics.timer).
# Replaces cAdvisor, which cannot read container names from Docker 29's API.
set -euo pipefail

DIR="${VS_TEXTFILE_DIR:-/var/lib/node_exporter/textfile}"
OUT="$DIR/vs_containers.prom"
SERVICES=(api worker worker-fast web postgres redis)
MONITORING=(prometheus alertmanager node-exporter blackbox-exporter)

parse_bytes() {
  awk -v raw="${1:-0B}" '
    BEGIN {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", raw)
      if (match(raw, /^[0-9]+(\.[0-9]+)?/)) {
        num = substr(raw, RSTART, RLENGTH) + 0
        unit = substr(raw, RSTART + RLENGTH)
      } else {
        print 0
        exit
      }
      mult = 1
      if (unit == "KiB") mult = 1024
      else if (unit == "MiB") mult = 1024 * 1024
      else if (unit == "GiB") mult = 1024 * 1024 * 1024
      else if (unit == "TiB") mult = 1024 * 1024 * 1024 * 1024
      else if (unit == "kB" || unit == "KB") mult = 1000
      else if (unit == "MB") mult = 1000 * 1000
      else if (unit == "GB") mult = 1000 * 1000 * 1000
      else if (unit == "TB") mult = 1000 * 1000 * 1000 * 1000
      printf "%.0f\n", num * mult
    }
  '
}

STATS_RAW="$(docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}' 2>/dev/null || true)"

mkdir -p "$DIR"
{
  echo "# HELP vs_container_running 1 if the Video Studio container is running, else 0."
  echo "# TYPE vs_container_running gauge"
  echo "# HELP vs_container_restart_count Docker restart count of the container."
  echo "# TYPE vs_container_restart_count counter"
  echo "# HELP vs_container_healthy 1 if the container healthcheck reports healthy (or has none), else 0."
  echo "# TYPE vs_container_healthy gauge"
  echo "# HELP vs_container_memory_usage_bytes Current memory usage of the container in bytes."
  echo "# TYPE vs_container_memory_usage_bytes gauge"
  echo "# HELP vs_container_memory_limit_bytes Configured memory limit of the container in bytes."
  echo "# TYPE vs_container_memory_limit_bytes gauge"
  targets=()
  for svc in "${SERVICES[@]}"; do targets+=("$svc=video-studio-$svc-1"); done
  for svc in "${MONITORING[@]}"; do targets+=("monitoring-$svc=video-studio-monitoring-$svc-1"); done
  for target in "${targets[@]}"; do
    svc="${target%%=*}" name="${target#*=}"
    if state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.HostConfig.Memory}}' "$name" 2>/dev/null)"; then
      read -r running restarts health mem_limit_cfg <<<"$state"
    else
      running=false restarts=0 health=missing mem_limit_cfg=0
    fi
    mem_usage_bytes=0
    mem_limit_bytes="${mem_limit_cfg:-0}"
    if [[ $running == true ]] && [[ -n $STATS_RAW ]]; then
      mem_line="$(printf '%s\n' "$STATS_RAW" | awk -F '\t' -v target="$name" '$1 == target { print $2; exit }')"
      if [[ -n $mem_line ]]; then
        usage_raw="${mem_line%% / *}"
        limit_raw="${mem_line#* / }"
        mem_usage_bytes="$(parse_bytes "$usage_raw")"
        if [[ -z $mem_limit_bytes || $mem_limit_bytes == 0 ]]; then
          mem_limit_bytes="$(parse_bytes "$limit_raw")"
        fi
      fi
    fi
    echo "vs_container_running{service=\"$svc\"} $([[ $running == true ]] && echo 1 || echo 0)"
    echo "vs_container_restart_count{service=\"$svc\"} $restarts"
    echo "vs_container_healthy{service=\"$svc\"} $([[ $health == healthy || $health == none ]] && echo 1 || echo 0)"
    echo "vs_container_memory_usage_bytes{service=\"$svc\"} $mem_usage_bytes"
    echo "vs_container_memory_limit_bytes{service=\"$svc\"} ${mem_limit_bytes:-0}"
  done
} > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
if [[ "${VS_SKIP_REBOOT_METRIC:-0}" != "1" ]]; then
  /opt/video-studio/vs-reboot-metric.sh
fi
