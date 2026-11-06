"use client";

import { useState, type FormEvent } from "react";
import { errorText, noteAuthor, type AgentNote } from "@/lib/agent";
import { Notice, button, card, input } from "./ui";

const MAX_NOTE = 300;

/** What the agent keeps for this account. Works while the agent is off, so a note can always be read and deleted. */
export function AgentMemory({ initial }: { initial: AgentNote[] }) {
  const [notes, setNotes] = useState(initial);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function send(path: string, init: RequestInit): Promise<AgentNote> {
    const res = await fetch(`/api/agent/${path}`, init);
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error(errorText(body, `The server answered ${res.status}.`));
    return body as AgentNote;
  }

  async function add(event: FormEvent) {
    event.preventDefault();
    if (!text.trim() || busy) return;
    setBusy(true);
    setProblem(null);
    try {
      const note = await send("memory", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      // The same text again returns the note already kept.
      setNotes((rows) => (rows.some((row) => row.id === note.id) ? rows : [...rows, note]));
      setText("");
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The note was not saved.");
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: string) {
    setBusy(true);
    setProblem(null);
    try {
      await send(`memory/${id}`, { method: "DELETE" });
      setNotes((rows) => rows.filter((row) => row.id !== id));
    } catch (error) {
      setProblem(error instanceof Error ? error.message : "The note was not deleted.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="agent-memory" className={`${card} p-5`} data-testid="agent-memory">
      <h2 id="agent-memory" className="font-display text-lg font-semibold">
        Memory
      </h2>
      <p className="mt-1 text-sm text-muted">
        The agent reads these in every conversation on this account, such as your brand and style. They go to the AI
        service with each message, so do not keep private details here. A note never gives the agent permission.
      </p>
      {notes.length === 0 ? (
        <p className="mt-3 text-sm text-muted">No notes yet.</p>
      ) : (
        <ul className="mt-3 divide-y divide-line">
          {notes.map((note) => (
            <li key={note.id} className="flex items-start justify-between gap-3 py-2 text-sm" data-testid="agent-note">
              <span className="min-w-0 break-words">
                {note.text}
                <span className="ml-2 text-muted">{noteAuthor(note)}</span>
              </span>
              <button
                type="button"
                disabled={busy}
                className={`${button.secondary} disabled:opacity-50`}
                aria-label={`Delete note: ${note.text}`}
                onClick={() => void remove(note.id)}
              >
                Delete
              </button>
            </li>
          ))}
        </ul>
      )}
      {problem ? (
        <div className="mt-3" data-testid="agent-memory-problem">
          <Notice tone="warn">{problem}</Notice>
        </div>
      ) : null}
      <form onSubmit={add} className="mt-3 flex items-center gap-2">
        <label htmlFor="agent-note-text" className="sr-only">
          New note
        </label>
        <input
          id="agent-note-text"
          maxLength={MAX_NOTE}
          value={text}
          disabled={busy}
          onChange={(event) => setText(event.target.value)}
          placeholder="Keep videos under 30 seconds"
          className={input}
        />
        <button type="submit" disabled={busy || !text.trim()} className={`${button.primary} disabled:opacity-50`}>
          Add
        </button>
      </form>
    </section>
  );
}
