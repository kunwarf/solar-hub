/** "Just for today", and letting the system send the plans itself. */
import { useState } from "react";
import { BatteryCharging, Check, Pause, PlaneTakeoff, PlugZap, type LucideIcon } from "lucide-react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { GoalState, TodayId } from "@/api/services/device-commands.service";
import { Button } from "./primitives";

const MUTED = "text-zinc-600 dark:text-zinc-300";
const BOX = "rounded-xl border border-zinc-200 dark:border-zinc-700 p-4 text-[13.5px]";

export const TODAY: Record<TodayId, string> = {
  full: "Charge to 100% now",
  nogrid: "No grid charging today",
  away: "We are away",
  pause: "Pause automation",
  safe: "Not today",
};
const CHOICES: [TodayId, LucideIcon][] = [
  ["full", BatteryCharging],
  ["nogrid", PlugZap],
  ["away", PlaneTakeoff],
  ["pause", Pause],
];

export function JustForToday({
  today,
  looking,
  automatic,
  busy,
  onChoose,
  onEnd,
}: {
  today: TodayId | null;
  /** The choice whose plan is open, not sent yet */
  looking?: TodayId;
  automatic: boolean;
  busy: boolean;
  onChoose: (today: TodayId) => void;
  onEnd: () => void;
}) {
  return (
    <div>
      <h3 className="text-[14px] font-semibold">Just for today</h3>
      <p className={`text-[13px] ${MUTED}`}>
        {automatic ? "Sent within 2 minutes. " : "You see the plan first. "}
        These end by themselves at 06:00. Then your goal takes over again.
      </p>
      <div className="mt-2 grid grid-cols-1 min-[420px]:grid-cols-2 lg:grid-cols-4 gap-2">
        {CHOICES.filter(([id]) => id !== "pause" || automatic).map(([id, Icon]) => (
          <button
            key={id}
            type="button"
            aria-pressed={today === id || looking === id}
            disabled={busy || today === id}
            onClick={() => onChoose(id)}
            className={`flex min-h-[44px] items-center gap-2 rounded-lg border px-3 py-2 text-left text-[13.5px] font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 ${
              today === id || looking === id
                ? "border-blue-600 bg-blue-50 dark:bg-blue-950/40"
                : "border-zinc-200 dark:border-zinc-700 hover:border-zinc-400 disabled:opacity-60"
            }`}
          >
            <Icon className="h-4 w-4 shrink-0 text-blue-600 dark:text-blue-400" aria-hidden /> {TODAY[id]}
          </button>
        ))}
      </div>
      {today && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-3 rounded-xl bg-blue-50 dark:bg-blue-950/40 px-4 py-3 text-[13.5px]" role="status">
          <p>
            <span className="font-semibold">{TODAY[today]}</span> counts until 06:00.
            {today === "pause" && " The inverter keeps the settings it already has."}
          </p>
          <Button variant="outline" onClick={onEnd} disabled={busy}>Back to my goal now</Button>
        </div>
      )}
    </div>
  );
}

/** The way from suggestions to automatic: what is done, and what is still needed. */
export function AutomaticPlanning({
  state,
  readOnly,
  busy,
  onChange,
}: {
  state: GoalState;
  readOnly?: boolean;
  busy: boolean;
  onChange: (automatic: boolean) => void;
}) {
  const [asking, setAsking] = useState(false);
  const { automatic, can_automate: ready, can_send: tested, day, suggestion_days: days } = state;
  if (automatic) {
    return (
      <div className={`${BOX} flex flex-wrap items-center justify-between gap-3`}>
        <p className="min-w-0">
          <span className="font-semibold">Automatic is on.</span>{" "}
          {tested
            ? "The system sends each plan itself, and checks that it was saved."
            : "Nothing is sent at the moment, because this type of inverter is not released for it."}
        </p>
        {!readOnly && (
          <Button variant="outline" onClick={() => onChange(false)} pending={busy}>Go back to suggestions</Button>
        )}
      </div>
    );
  }
  const steps: [boolean, string][] = [
    [day !== null, "You choose a goal"],
    [(day ?? 0) > days, `${days} days of suggestions${day !== null && day <= days ? `, today is day ${day}` : ""}`],
    [tested, "Supervised test on this type of inverter"],
  ];
  return (
    <div className={BOX}>
      <h3 className="text-[14px] font-semibold">Automatic planning</h3>
      <ol className="mt-2 grid gap-1.5">
        {steps.map(([done, text], i) => (
          <li key={text} className="flex items-start gap-2">
            <span
              className={`mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[12px] font-semibold ${
                done ? "bg-emerald-600 text-white" : "bg-zinc-200 dark:bg-zinc-700"
              }`}
              aria-hidden
            >
              {done ? <Check className="h-3 w-3" /> : i + 1}
            </span>
            <span>{text}<span className="sr-only">{done ? ", done" : ", not done yet"}</span></span>
          </li>
        ))}
      </ol>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
        <p className={`min-w-0 text-[13px] ${MUTED}`}>
          {ready ? "Everything is ready. It starts only if you say so." : "Then you can let it run by itself. Until then nothing is sent without your approval."}
        </p>
        {ready && !readOnly && <Button onClick={() => setAsking(true)} pending={busy}>Let it run automatically</Button>}
      </div>
      {asking && (
        <AlertDialog open onOpenChange={(open) => !open && setAsking(false)}>
          <AlertDialogContent className="max-w-md">
            <AlertDialogHeader>
              <AlertDialogTitle>Let it run automatically?</AlertDialogTitle>
              <AlertDialogDescription>
                The system changes the settings of {state.shared ? `all ${state.shared.inverters.length} inverters on this battery` : "this inverter"} by itself, without asking you each day.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <ul className="list-disc pl-5 text-sm flex flex-col gap-1.5">
              <li>Usually 2 updates a day, and never more than 6 for the same setting.</li>
              <li>It never lets battery charging or export go above your sanctioned load.</li>
              <li>What you or someone at the inverter set by hand stays as it is.</li>
              <li>Every change is in the history and in the daily results.</li>
              <li>You can pause it or switch it off at any time.</li>
            </ul>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <Button onClick={() => { setAsking(false); onChange(true); }}>Yes, run automatically</Button>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      )}
    </div>
  );
}
