/** The charts of the daily results. They take the width they get, also on a phone. */
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";

const clock = (h: number) => `${String(h % 24).padStart(2, "0")}:00`;
const LEFT = 50;

/** A frame that measures itself, with a value line that follows the finger or the mouse. */
function Frame({
  label,
  height,
  points,
  read,
  children,
}: {
  label: string;
  height: number;
  points: number;
  read: (i: number) => string;
  children: (width: number) => ReactNode;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [at, setAt] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = box.current!;
    const watch = new ResizeObserver(() => setWidth(el.clientWidth));
    watch.observe(el);
    setWidth(el.clientWidth);
    return () => watch.disconnect();
  }, []);
  const point = (e: React.PointerEvent) => {
    const r = box.current!.getBoundingClientRect();
    const i = Math.floor(((e.clientX - r.left - LEFT) / (r.width - LEFT)) * points);
    setAt(Math.min(points - 1, Math.max(0, i)));
  };
  return (
    <div ref={box} className="relative w-full min-w-0" onPointerMove={point} onPointerDown={point} onPointerLeave={() => setAt(null)}>
      <p className="min-h-[20px] text-[13px] tabular-nums text-muted-foreground" aria-hidden>
        {at === null ? "" : read(at)}
      </p>
      {width > 0 && (
        <svg width={width} height={height} role="img" aria-label={label} className="block text-[12px] fill-zinc-600 dark:fill-zinc-300 touch-pan-y">
          {at !== null && (
            <rect x={LEFT + (at / points) * (width - LEFT)} y={6} width={(width - LEFT) / points} height={height - 26} className="fill-zinc-500/15" />
          )}
          {children(width)}
        </svg>
      )}
    </div>
  );
}

function Grid({ values, y, width, unit }: { values: number[]; y: (v: number) => number; width: number; unit: string }) {
  return (
    <>
      {values.map((v) => (
        <g key={v}>
          <line x1={LEFT} x2={width} y1={y(v)} y2={y(v)} className="stroke-zinc-200 dark:stroke-zinc-700" />
          <text x={LEFT - 6} y={y(v) + 4} textAnchor="end">{v}{unit}</text>
        </g>
      ))}
    </>
  );
}

type Values = (number | null | undefined)[];

/** Battery level from 06:00 to 06:00: what the plan expected, and what happened. */
export function BatteryChart({ expected, real, cuts }: { expected: Values; real: Values; cuts: [number, number][] }) {
  const show = (v: number | null | undefined) => (v === null || v === undefined ? "no reading" : `${Math.round(v)}%`);
  return (
    <Frame
      label="Battery level expected by the plan and measured, hour by hour. The table has the main figures."
      height={220}
      points={24}
      read={(i) => `${clock(i + 6)}: expected ${show(expected[i])}, happened ${show(real[i])}`}
    >
      {(width) => {
        const x = (i: number) => LEFT + (i / 24) * (width - LEFT);
        const y = (v: number) => 10 + (1 - v / 100) * 180;
        const path = (values: Values) => {
          let pen = "M";
          return values.map((v, i) => {
            if (v === null || v === undefined) { pen = "M"; return ""; }
            const step = `${pen}${x(i + 0.5).toFixed(1)} ${y(v).toFixed(1)}`;
            pen = "L";
            return step;
          }).join("");
        };
        return (
          <>
            {cuts.map(([a, b]) => (
              <rect key={a} x={x(a - 6)} y={10} width={Math.max(2, x(b - 6) - x(a - 6))} height={180} className="fill-zinc-400/40" />
            ))}
            <Grid values={[0, 50, 100]} y={y} width={width} unit="%" />
            <path d={path(real)} fill="none" strokeWidth={3} className="stroke-emerald-600 dark:stroke-emerald-500" />
            <path d={path(expected)} fill="none" strokeWidth={2} strokeDasharray="5 4" className="stroke-zinc-900 dark:stroke-zinc-100" />
            {[0, 6, 12, 18, 24].map((i) => (
              <text key={i} x={x(i)} y={212} textAnchor={i === 0 ? "start" : i === 24 ? "end" : "middle"}>{clock(i + 6)}</text>
            ))}
          </>
        );
      }}
    </Frame>
  );
}

/** Home use for each hour, from midnight: learned, and assumed on the first day. */
export function UseChart({ learned, assumed }: { learned: number[]; assumed: number[] }) {
  const max = Math.max(...learned, ...assumed, 0.5) * 1.1;
  const step = max > 4 ? 2 : max > 1.6 ? 1 : 0.5;
  return (
    <Frame
      label="Learned home use for each hour of the chosen weekday, with the first assumption as a dashed line."
      height={190}
      points={24}
      read={(h) => `${clock(h)} to ${clock(h + 1)}: learned ${learned[h].toFixed(2)} kW, day 1 ${assumed[h].toFixed(2)} kW`}
    >
      {(width) => {
        const bar = (width - LEFT) / 24;
        const y = (v: number) => 10 + (1 - v / max) * 152;
        return (
          <>
            <Grid values={[0, 1, 2, 3].map((n) => n * step).filter((v) => v < max)} y={y} width={width} unit=" kW" />
            {learned.map((v, h) => (
              <rect key={h} x={LEFT + h * bar + 1} y={y(v)} width={Math.max(1, bar - 2)} height={162 - y(v)} rx={2} className="fill-blue-600 dark:fill-blue-500" />
            ))}
            <path
              d={assumed.map((v, h) => `${h ? "L" : "M"}${LEFT + h * bar} ${y(v)}h${bar}`).join("")}
              fill="none" strokeWidth={2} strokeDasharray="5 4" className="stroke-zinc-900 dark:stroke-zinc-100"
            />
            {[0, 6, 12, 18].map((h) => <text key={h} x={LEFT + h * bar} y={182}>{clock(h)}</text>)}
          </>
        );
      }}
    </Frame>
  );
}

/** How far each day's prediction was off, oldest first. */
export function ErrorChart({ label, days, tone }: { label: string; days: { name: string; off: number | null }[]; tone: string }) {
  const max = Math.max(10, ...days.map((d) => d.off ?? 0)) * 1.1;
  const step = max > 90 ? 50 : max > 45 ? 25 : 10;
  return (
    <Frame
      label={label}
      height={160}
      points={days.length}
      read={(i) => `${days[i].name}: ${days[i].off === null ? "not compared" : `${days[i].off}% off`}`}
    >
      {(width) => {
        const slot = (width - LEFT) / days.length;
        const bar = Math.min(slot - 2, 44);
        const y = (v: number) => 10 + (1 - v / max) * 122;
        return (
          <>
            <Grid values={[0, 1, 2, 3].map((n) => n * step).filter((v) => v < max)} y={y} width={width} unit="%" />
            {days.map((d, i) => d.off !== null && (
              <rect key={d.name} x={LEFT + (i + 0.5) * slot - bar / 2} y={y(d.off)} width={Math.max(1, bar)} height={132 - y(d.off)} rx={2} className={tone} />
            ))}
            <text x={LEFT} y={152}>{days[0].name}</text>
            {days.length > 1 && <text x={width} y={152} textAnchor="end">{days[days.length - 1].name}</text>}
          </>
        );
      }}
    </Frame>
  );
}
