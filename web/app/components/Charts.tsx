// Dependency-free SVG charts. Colours come from CSS variables so they follow the theme.

type Day = { date: string; created: number; succeeded?: number; failed?: number };

function shortDate(iso: string): string {
  const d = new Date(`${iso}T00:00:00`);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function niceMax(n: number): number {
  if (n <= 4) return 4;
  const pow = 10 ** Math.floor(Math.log10(n));
  const steps = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
  for (const s of steps) if (s * pow >= n) return s * pow;
  return 10 * pow;
}

// Two widths so axis text stays ~11px: the SVG scales with its container, and a 720-wide viewBox on a phone
// shrinks labels to about 5px.
export function DailyBars({ days }: { days: Day[] }) {
  return (
    <>
      <BarsSvg days={days} W={360} H={240} className="sm:hidden" />
      <BarsSvg days={days} W={720} H={220} className="max-sm:hidden" />
    </>
  );
}

function BarsSvg({ days, W, H, className }: { days: Day[]; W: number; H: number; className: string }) {
  const pad = { l: 32, r: 8, t: 12, b: 28 };
  const max = niceMax(Math.max(0, ...days.map((d) => d.created)));
  const n = Math.max(1, days.length);
  const slot = (W - pad.l - pad.r) / n;
  const bw = Math.max(2, Math.min(18, slot * 0.62));
  const y = (v: number) => pad.t + (H - pad.t - pad.b) * (1 - v / max);
  const ticks = [0, max / 2, max];
  const total = days.reduce((a, d) => a + d.created, 0);
  const labelIdx = new Set([0, Math.floor((n - 1) / 2), n - 1]);

  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      className={`h-auto w-full ${className}`}
      role="img"
      aria-label={`Videos created per day over ${days.length} days, ${total} in total`}
    >
      {ticks.map((t) => (
        <g key={t}>
          <line x1={pad.l} x2={W - pad.r} y1={y(t)} y2={y(t)} stroke="var(--vs-line)" strokeDasharray={t === 0 ? undefined : "3 4"} />
          <text x={pad.l - 8} y={y(t) + 4} textAnchor="end" fontSize="11" fill="var(--vs-faint)" className="tabular">
            {Number.isInteger(t) ? t : t.toFixed(1)}
          </text>
        </g>
      ))}
      {days.map((d, i) => {
        const x = pad.l + slot * i + (slot - bw) / 2;
        const ok = d.succeeded ?? 0;
        const bad = d.failed ?? 0;
        const other = Math.max(0, d.created - ok - bad);
        let top = y(0);
        const segs = [
          { v: ok, fill: "var(--vs-ink)" },
          { v: other, fill: "var(--vs-line-strong)" },
          { v: bad, fill: "var(--vs-danger)" },
        ];
        return (
          <g key={d.date}>
            <title>{`${shortDate(d.date)}: ${d.created} created, ${ok} ready, ${bad} failed`}</title>
            <rect x={pad.l + slot * i} y={pad.t} width={slot} height={H - pad.t - pad.b} fill="transparent" />
            {segs.map((s, k) => {
              if (s.v <= 0) return null;
              const h = y(0) - y(s.v);
              top -= h;
              return <rect key={k} x={x} y={top} width={bw} height={Math.max(1.5, h)} rx={Math.min(3, bw / 3)} fill={s.fill} />;
            })}
            {labelIdx.has(i) ? (
              <text
                x={x + bw / 2}
                y={H - 8}
                fontSize="11"
                fill="var(--vs-faint)"
                textAnchor={i === 0 ? "start" : i === n - 1 ? "end" : "middle"}
              >
                {shortDate(d.date)}
              </text>
            ) : null}
          </g>
        );
      })}
    </svg>
  );
}

export function RateRing({ value, label }: { value: number | null; label: string }) {
  const r = 52;
  const c = 2 * Math.PI * r;
  const pct = value === null ? 0 : Math.max(0, Math.min(1, value));
  return (
    <svg viewBox="0 0 132 132" className="size-36" role="img" aria-label={`${label}: ${value === null ? "no data" : `${Math.round(pct * 100)}%`}`}>
      <circle cx="66" cy="66" r={r} fill="none" stroke="var(--vs-sunken)" strokeWidth="12" />
      {value !== null ? (
        <circle
          cx="66"
          cy="66"
          r={r}
          fill="none"
          stroke="var(--vs-success)"
          strokeWidth="12"
          strokeLinecap="round"
          strokeDasharray={`${c * pct} ${c}`}
          transform="rotate(-90 66 66)"
        />
      ) : null}
      <text x="66" y="66" textAnchor="middle" fontSize="26" fontWeight="600" fill="var(--vs-ink)" className="tabular">
        {value === null ? "—" : `${Math.round(pct * 100)}%`}
      </text>
      <text x="66" y="86" textAnchor="middle" fontSize="11" fill="var(--vs-muted)">
        ready
      </text>
    </svg>
  );
}

export function TemplateBars({ rows }: { rows: { name: string; jobs: number; succeeded: number }[] }) {
  const max = Math.max(1, ...rows.map((r) => r.jobs));
  return (
    <ul className="space-y-3" aria-label="Videos by template">
      {rows.map((r) => (
        <li key={r.name}>
          <div className="flex items-baseline justify-between gap-3 text-sm">
            <span className="font-medium capitalize">{r.name}</span>
            <span className="tabular text-muted">
              {r.jobs} · {r.jobs ? Math.round((r.succeeded / r.jobs) * 100) : 0}% ready
            </span>
          </div>
          <div className="mt-1.5 flex h-2.5 overflow-hidden rounded-full bg-sunken" aria-hidden>
            <div className="h-full bg-ink" style={{ width: `${(r.succeeded / max) * 100}%` }} />
            <div className="h-full bg-danger/70" style={{ width: `${((r.jobs - r.succeeded) / max) * 100}%` }} />
          </div>
        </li>
      ))}
    </ul>
  );
}
