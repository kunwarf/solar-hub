/** What a plan is based on: the highest demand of the bill, and the usual home use. */
import { useState } from "react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { BillDemand, GoalPlan } from "@/api/services/device-commands.service";
import { Button } from "./primitives";

const MUTED = "text-zinc-600 dark:text-zinc-300";
const LINK = "text-[13px] font-medium underline underline-offset-2 min-h-[32px]";
const kw = (n: number) => `${n.toFixed(1)} kW`;
const day = (iso: string) =>
  new Date(iso.length === 10 ? `${iso}T00:00:00` : iso).toLocaleDateString(undefined, { day: "numeric", month: "short" });

function Bar({ name, value, max, mark, muted }: { name: string; value: number; max: number; mark: number | null; muted?: boolean }) {
  return (
    <div>
      <div className="flex justify-between gap-3 text-[13.5px]">
        <span>{name}</span>
        <span className="font-semibold tabular-nums whitespace-nowrap">{kw(value)}</span>
      </div>
      <div className="relative mt-1 h-2.5 rounded-r bg-zinc-100 dark:bg-zinc-800" aria-hidden>
        <div
          className={`h-full rounded-r ${muted ? "bg-zinc-400 dark:bg-zinc-500" : "bg-blue-600 dark:bg-blue-500"}`}
          style={{ width: `${(value / max) * 100}%` }}
        />
        {mark !== null && (
          <div className="absolute -top-1 -bottom-1 w-0.5 bg-zinc-900 dark:bg-zinc-100" style={{ left: `${(mark / max) * 100}%` }} />
        )}
      </div>
    </div>
  );
}

export function HighestDemand({
  demand,
  readOnly,
  onCorrect,
}: {
  demand: GoalPlan["demand"];
  readOnly?: boolean;
  onCorrect: (cycleStart: string, kw: number | null) => Promise<void>;
}) {
  const [editing, setEditing] = useState<BillDemand | null>(null);
  const max = Math.max(demand.kw ?? 0, demand.today_kw, demand.full_speed_kw ?? 0, 0.5) * 1.05;
  // Readings only go back 7 days when measuring starts, so the first bill may be incomplete.
  const partly = !demand.corrected && demand.measured_from && day(demand.measured_from) !== day(demand.cycle_start);
  return (
    <div>
      <h4 className="text-[14px] font-semibold">Highest demand on this bill</h4>
      <p className={`mt-0.5 text-[13px] ${MUTED}`}>
        The most power taken from the grid over any 30 minutes since {day(demand.cycle_start)}. Bills call it MDI, and part
        of the bill depends on it.
      </p>
      <div className="mt-3 flex flex-col gap-3 max-w-xl">
        {demand.kw !== null && (
          <Bar name={demand.corrected ? "Highest so far, from your bill" : "Highest so far, measured by us"} value={demand.kw} max={max} mark={demand.kw} />
        )}
        <Bar name="Today with this plan" value={demand.today_kw} max={max} mark={demand.kw} />
        {demand.full_speed_kw !== null && (
          <Bar name="If charging ran at full speed" value={demand.full_speed_kw} max={max} mark={demand.kw} muted />
        )}
      </div>
      <p className="mt-3 text-[13.5px]">
        {demand.kw === null && "Nothing measured yet for this bill. "}
        {demand.text}
      </p>
      <p className={`mt-1 text-[13px] ${MUTED}`}>
        {demand.kw !== null && "The upright mark is the highest so far. "}
        {partly && `Measured since ${day(demand.measured_from!)}, so an earlier peak on this bill is not included. `}
        {demand.corrected && demand.measured_kw !== null && `We measured ${kw(demand.measured_kw)}. `}
        {demand.limit_kw !== null && `Sanctioned load: ${kw(demand.limit_kw)}.`}
      </p>
      {!readOnly && (
        <div className="mt-1 flex flex-wrap gap-x-4">
          <button type="button" className={LINK} onClick={() => setEditing(demand)}>Correct from my bill</button>
        </div>
      )}
      {demand.earlier.length > 0 && (
        <details className="mt-2 text-[13px]">
          <summary className={`cursor-pointer ${MUTED}`}>Earlier bills</summary>
          <ul className="mt-1 max-w-xl divide-y divide-zinc-100 dark:divide-zinc-800">
            {demand.earlier.map((b) => (
              <li key={b.cycle_start} className="py-1.5 flex flex-wrap items-center justify-between gap-x-3">
                <span>From {day(b.cycle_start)}, {b.corrected ? "from your bill" : "measured by us"}</span>
                <span className="flex items-center gap-3">
                  <span className="font-semibold tabular-nums">{b.kw !== null && kw(b.kw)}</span>
                  {!readOnly && (
                    <button type="button" className={LINK} aria-label={`Correct the bill from ${day(b.cycle_start)}`} onClick={() => setEditing(b)}>
                      Correct
                    </button>
                  )}
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
      {editing && (
        <CorrectDialog bill={editing} limit={demand.limit_kw} onClose={() => setEditing(null)} onCorrect={onCorrect} />
      )}
    </div>
  );
}

function CorrectDialog({
  bill,
  limit,
  onClose,
  onCorrect,
}: {
  bill: BillDemand;
  limit: number | null;
  onClose: () => void;
  onCorrect: (cycleStart: string, kw: number | null) => Promise<void>;
}) {
  const [text, setText] = useState(bill.kw?.toFixed(1) ?? "");
  const [state, setState] = useState<"idle" | "saving" | "failed">("idle");
  const value = Number(text);
  const valid = text.trim() !== "" && value >= 0.1 && (limit === null || value <= limit);
  const save = async (next: number | null) => {
    setState("saving");
    try {
      await onCorrect(bill.cycle_start, next);
      onClose();
    } catch {
      setState("failed");
    }
  };
  return (
    <AlertDialog open onOpenChange={(open) => !open && onClose()}>
      <AlertDialogContent className="max-w-md">
        <AlertDialogHeader>
          <AlertDialogTitle>Correct from my bill</AlertDialogTitle>
          <AlertDialogDescription>
            Enter the highest demand (MDI) printed on the bill that starts on {day(bill.cycle_start)}. We keep our own
            measurement, so you can go back to it.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <label className="text-sm font-medium">
          Highest demand on the bill, kW
          <input
            type="number"
            inputMode="decimal"
            step="0.1"
            min="0.1"
            max={limit ?? undefined}
            value={text}
            onChange={(e) => setText(e.target.value)}
            className="mt-1 block w-full rounded-lg border border-input bg-background px-3 py-2 text-base tabular-nums"
          />
        </label>
        <p className="text-[13px] text-muted-foreground">
          {limit === null ? "At least 0.1 kW." : `Between 0.1 and ${limit} kW, your sanctioned load.`}
        </p>
        {state === "failed" && <p role="alert" className="text-[13px] text-rose-700 dark:text-rose-400">This was not saved. Try again.</p>}
        <AlertDialogFooter>
          {bill.corrected && (
            <Button variant="ghost" disabled={state === "saving"} onClick={() => void save(null)}>Use the measured value</Button>
          )}
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <Button disabled={!valid} pending={state === "saving"} onClick={() => void save(value)}>Use this number</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

const hour = (h: number) => `${String(h).padStart(2, "0")}:00`;

export function UsualDay({ usual }: { usual: GoalPlan["usual"] }) {
  const [over, setOver] = useState<number | null>(null);
  const max = Math.max(...usual.load_kw, 0.1);
  const peak = usual.load_kw.indexOf(Math.max(...usual.load_kw));
  const shown = over ?? peak;
  return (
    <div>
      <h4 className="text-[14px] font-semibold">Usual home use on a {usual.weekday}</h4>
      <p className={`mt-0.5 text-[13px] ${MUTED}`}>
        {usual.by_weekday
          ? "Learned from this home, separately for each weekday."
          : "The same for every day for now. After 14 days it is learned separately for each weekday."}
      </p>
      <p className="mt-2 text-[13.5px] tabular-nums">
        {over === null && "Most at "}{hour(shown)}: <span className="font-semibold">{usual.load_kw[shown].toFixed(2)} kW</span>
      </p>
      <div className="mt-1 flex h-20 max-w-xl items-end gap-0.5 border-b border-zinc-300 dark:border-zinc-700" aria-hidden onMouseLeave={() => setOver(null)}>
        {usual.load_kw.map((v, h) => (
          <div key={h} className="flex h-full flex-1 items-end" onMouseEnter={() => setOver(h)} onClick={() => setOver(h)}>
            <div
              className={`w-full rounded-t ${h === shown ? "bg-blue-600 dark:bg-blue-400" : "bg-blue-300 dark:bg-blue-800"}`}
              style={{ height: `${Math.max(2, (v / max) * 100)}%` }}
            />
          </div>
        ))}
      </div>
      <div className={`flex max-w-xl justify-between text-[12px] tabular-nums ${MUTED}`} aria-hidden>
        {[0, 6, 12, 18, 24].map((h) => <span key={h}>{hour(h)}</span>)}
      </div>
      <details className="mt-1 text-[13px]">
        <summary className={`cursor-pointer ${MUTED}`}>Show as a table</summary>
        <table className="mt-1 tabular-nums">
          <thead><tr className="text-left"><th className="pr-6 font-medium">Hour</th><th className="font-medium">Home use, kW</th></tr></thead>
          <tbody>
            {usual.load_kw.map((v, h) => <tr key={h}><td className="pr-6">{hour(h)}</td><td>{v.toFixed(2)}</td></tr>)}
          </tbody>
        </table>
      </details>
    </div>
  );
}
