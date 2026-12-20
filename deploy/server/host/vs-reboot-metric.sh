#!/usr/bin/env bash
# Exposes pending reboots (kernel/libc updates) to node-exporter; called by vs-container-metrics.sh every minute.
set -euo pipefail
f=/var/lib/node_exporter/textfile/vs_reboot.prom
v=0; [[ -f /var/run/reboot-required ]] && v=1
printf '# HELP vs_reboot_required 1 if the host needs a reboot to finish updates.\n# TYPE vs_reboot_required gauge\nvs_reboot_required %s\n' "$v" > "$f.tmp" && mv "$f.tmp" "$f"
