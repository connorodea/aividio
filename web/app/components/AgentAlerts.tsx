"use client";

import { useState } from "react";
import { errorText, type AgentAlert } from "@/lib/agent";
import { Notice, button } from "./ui";

/** Why the server stopped a schedule. Each stays until the owner marks it read, because nobody watches these runs. */
export function AgentAlerts({ initial }: { initial: AgentAlert[] }) {
  const [alerts, setAlerts] = useState(initial);
  const [error, setError] = useState<string | null>(null);

  async function markRead(id: string) {
    setError(null);
    try {
      const res = await fetch(`/api/agent/alerts/${id}/read`, { method: "POST", body: "{}" });
      if (!res.ok) throw new Error(errorText(await res.json().catch(() => null), "Could not mark it read."));
      setAlerts((rows) => rows.filter((row) => row.id !== id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not mark it read.");
    }
  }

  if (alerts.length === 0 && !error) return null;
  return (
    <div className="space-y-2" data-testid="agent-alerts">
      {alerts.map((alert) => (
        <Notice key={alert.id} tone="info" title={`Schedule “${alert.schedule_name}” stopped`} icon="info">
          <span>{alert.reason}. </span>
          <button type="button" className={button.secondary} onClick={() => markRead(alert.id)}>
            Mark read
          </button>
        </Notice>
      ))}
      {error ? <Notice title="Could not update this alert">{error}</Notice> : null}
    </div>
  );
}
