/**
 * The owner picks what the inverter should work towards and sees today's plan
 * for it.  Nothing is sent before the plan is approved.
 *
 * The settings a plan needs are read only once a goal is opened.
 */
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { BatteryCharging, Check, PlugZap, ShieldAlert, ShieldCheck, Sun, Upload, ZapOff, type LucideIcon } from "lucide-react";
import { deviceCommandsService } from "@/api";
import type { GoalId, GoalPlan, TodayId } from "@/api/services/device-commands.service";
import type { UseDeviceSettingsV2Return } from "@/hooks/useDeviceSettingsV2";
import type { DeviceProfile } from "./profiles/types";
import { Button, UnreadNotice } from "./primitives";
import { AutomaticPlanning, JustForToday, TODAY } from "./Automation";
import { ReviewDialog } from "./ReviewDialog";
import { HighestDemand, UsualDay } from "./PlanBackground";
import { describeFailure } from "./describeFailure";
import { findField, formatValue } from "./settingValue";

const GOALS: Record<GoalId, { name: string; text: string; icon: LucideIcon }> = {
  self: { name: "Maximise self-sufficiency", text: "Run on solar and battery as much as possible.", icon: Sun },
  sell: { name: "Sell as much as allowed", text: "Export up to your limit first. The battery takes the rest.", icon: Upload },
  care: { name: "Make the battery last", text: "Charge gently, so the battery stays healthy for longer.", icon: BatteryCharging },
};

const LEVEL = {
  good: { word: "Protected", icon: ShieldCheck, tone: "text-emerald-700 dark:text-emerald-400" },
  warn: { word: "Partly protected", icon: ShieldAlert, tone: "text-amber-700 dark:text-amber-400" },
  bad: { word: "Not enough for the outage", icon: ShieldAlert, tone: "text-rose-700 dark:text-rose-400" },
};

const ROW_ICON: Record<string, LucideIcon> = {
  outage: ZapOff,
  grid_charge: PlugZap,
  grid: PlugZap,
  sell: Upload,
  solar: Sun,
  battery: BatteryCharging,
};

const MUTED = "text-zinc-600 dark:text-zinc-300";
const settings = (n: number) => `${n} setting${n === 1 ? "" : "s"}`;

export function GoalPanel({
  deviceId,
  profile,
  hook,
  readOnly,
  onSaved,
}: {
  deviceId: string;
  profile: DeviceProfile;
  hook: UseDeviceSettingsV2Return;
  readOnly?: boolean;
  onSaved: () => void;
}) {
  const state = useQuery({
    queryKey: ["inverter-goal", deviceId],
    queryFn: () => deviceCommandsService.getGoal(deviceId),
    retry: false,
  });
  const [open, setOpen] = useState<{ goal: GoalId; peak: boolean; today?: TodayId } | null>(null);
  const [approving, setApproving] = useState(false);
  const [sending, setSending] = useState(false);

  const keys = state.data?.setting_keys ?? [];
  const tried = keys.length > 0 && keys.every((k) => hook.triedKeys.has(k));
  const reading = keys.some((k) => hook.inFlightKeys.has(k)) || (!!open && !tried);
  const current = Object.fromEntries(
    keys.filter((k) => hook.settings[k] !== undefined).map((k) => [k, hook.settings[k]]),
  );
  const complete = tried && Object.keys(current).length > 0;

  useEffect(() => {
    if (open) void hook.fetch(keys);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const plan = useQuery({
    queryKey: ["inverter-goal-plan", deviceId, open, current],
    queryFn: () => deviceCommandsService.previewGoal(deviceId, open!.goal, open!.peak, current, open!.today),
    enabled: !!open && complete && !reading && !sending,
    retry: false,
    refetchOnWindowFocus: false,
  });

  // Not an inverter this is made for, or an older server: show the rest as usual.
  if (!state.data) return null;
  const { goal: active, goals, can_send: canSend, day, suggestion_days: days, peak_hours: peakHours = [18, 22] } = state.data;
  const choose = (goal: GoalId, peak = goal === active && state.data.save_for_peak) => setOpen({ goal, peak });
  const automatic = !!state.data.automatic;
  const today = state.data.today ?? null;
  const lookAt = (id: TodayId) => active && setOpen({ goal: active, peak: state.data.save_for_peak, today: id });

  const p = open ? plan.data : undefined;
  const { toSend, held } = sendable(p?.changes ?? [], hook.lockedKeys);

  const approve = async (shown: GoalPlan) => {
    setApproving(false);
    setSending(true);
    const previous = Object.fromEntries(Object.keys(toSend).map((k) => [k, hook.settings[k]]));
    try {
      await hook.update(toSend, () => deviceCommandsService.approveGoal(deviceId, shown, toSend, previous));
      if (shown.today) setOpen(null);
      toast.success("The plan is on the inverter", { description: `${settings(Object.keys(toSend).length)} saved and checked.` });
    } catch (e) {
      toast.error("Not everything was saved", {
        description: <span className="whitespace-pre-line">{describeFailure(e, profile)}</span>,
        duration: 15_000,
      });
    } finally {
      setSending(false);
      void state.refetch();
      onSaved();
    }
  };

  const makeMine = async ({ goal, peak }: { goal: GoalId; peak: boolean }) => {
    setSending(true);
    try {
      await deviceCommandsService.chooseGoal(deviceId, goal, peak);
      await state.refetch();
      toast.success("This is your goal now", { description: "Nothing was sent to the inverter." });
    } catch {
      toast.error("Your goal could not be saved. Try again.");
    } finally {
      setSending(false);
    }
  };

  const change = async (what: () => Promise<void>, title: string, description: string) => {
    setSending(true);
    try {
      await what();
      await state.refetch();
      toast.success(title, { description });
    } catch (e) {
      toast.error(planError(e, "This was not saved. Try again."));
    } finally {
      setSending(false);
    }
  };
  const soon = "The inverter gets the change within about 2 minutes.";
  const setToday = (id: TodayId | null) => {
    setOpen(null);
    void change(
      () => deviceCommandsService.setToday(deviceId, id),
      id ? `${TODAY[id]}, until 06:00` : "Back to your goal",
      id === "pause" ? "Nothing is sent until then." : soon,
    );
  };

  const release = async (group: string) => {
    try {
      await deviceCommandsService.releaseToGoal(deviceId, group);
      await plan.refetch();
    } catch {
      toast.error("Could not return this to automatic. Try again.");
    }
  };

  const correct = async (cycleStart: string, kw: number | null) => {
    await deviceCommandsService.correctHighestDemand(deviceId, cycleStart, kw);
    await plan.refetch();
  };

  return (
    <section
      aria-label="Your goal"
      className="rounded-2xl bg-white dark:bg-zinc-900 border border-zinc-200 dark:border-zinc-800 shadow-sm p-5 flex flex-col gap-4"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h2 className="text-[16px] font-semibold">Your goal</h2>
        {active && !automatic && day !== null && day <= days && (
          <span className={`text-[13px] ${MUTED}`}>Suggestions only, day {day} of {days}</span>
        )}
      </div>
      <p className={`-mt-3 text-[13.5px] ${MUTED}`}>
        Pick one to see today's plan. Every goal keeps the home ready for an outage first.
        {automatic ? " Automatic is on, so the plan of your goal is sent by itself." : " Nothing is sent until you approve it."}{" "}
        <Link to={`/results?device=${deviceId}`} className="font-medium text-blue-700 dark:text-blue-400 underline underline-offset-2">
          See the daily results
        </Link>
      </p>

      <div className="grid gap-2 md:grid-cols-3">
        {goals.map((id) => {
          const { name, text, icon: Icon } = GOALS[id];
          const selected = open ? open.goal === id : active === id;
          return (
            <button
              key={id}
              type="button"
              aria-pressed={selected}
              disabled={sending}
              onClick={() => choose(id)}
              className={`text-left rounded-xl border p-3.5 min-h-[44px] flex gap-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 disabled:opacity-60 ${
                selected
                  ? "border-blue-600 bg-blue-50 dark:bg-blue-950/40"
                  : "border-zinc-200 dark:border-zinc-700 hover:border-zinc-400"
              }`}
            >
              <Icon className="w-5 h-5 shrink-0 mt-0.5 text-blue-600 dark:text-blue-400" aria-hidden />
              <span>
                <span className="block text-[14px] font-semibold">{name}</span>
                <span className={`block text-[13px] ${MUTED}`}>{text}</span>
                {active === id && (
                  <span className="mt-1 inline-flex items-center gap-1 text-[12.5px] font-medium text-emerald-700 dark:text-emerald-400">
                    <Check className="w-3.5 h-3.5" aria-hidden /> Your goal now
                  </span>
                )}
              </span>
            </button>
          );
        })}
      </div>

      {active && canSend && !readOnly && (
        <JustForToday
          today={today}
          looking={open?.today}
          automatic={automatic}
          busy={sending}
          onChoose={(id) => (automatic ? setToday(id) : lookAt(id))}
          onEnd={() => setToday(null)}
        />
      )}

      {open?.goal === "self" && !open.today && profile.id !== "voltronic" && peakHours && (
        <label className="flex items-start gap-2.5 text-[13.5px]">
          <input
            type="checkbox"
            className="mt-0.5 h-4 w-4 accent-blue-600"
            checked={open.peak}
            disabled={sending}
            onChange={(e) => choose("self", e.target.checked)}
          />
          <span>
            <span className="font-medium">Save spare battery for peak hours</span>
            <span className={`block text-[13px] ${MUTED}`}>
              {peakHours[0]}:00 to {peakHours[1]}:00, when power costs most. The grid never charges the battery just to save money.
            </span>
          </span>
        </label>
      )}

      {open && (sending || plan.isFetching || reading) && !p ? (
        <UnreadNotice loading onRetry={() => undefined} />
      ) : open && !complete ? (
        <UnreadNotice loading={false} onRetry={() => void hook.fetch(keys)} />
      ) : open && plan.isError ? (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 text-[13.5px]">
          <p>{planError(plan.error)}</p>
          <Button variant="outline" onClick={() => void plan.refetch()}>Try again</Button>
        </div>
      ) : (
        open && p && (
          <PlanView
            plan={p}
            profile={profile}
            saved={hook.settings}
            locked={hook.lockedKeys}
            readOnly={readOnly}
            onRelease={release}
            onCorrect={correct}
          >
            {readOnly ? null : !canSend ? (
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-zinc-100 dark:bg-zinc-800 px-4 py-3 text-[13.5px]">
                <p>
                  This plan is a suggestion only. Sending it opens after a supervised test on an inverter of this type.
                </p>
                {(active !== open.goal || state.data.save_for_peak !== open.peak) && (
                  <Button onClick={() => void makeMine(open)} pending={sending}>Make this my goal</Button>
                )}
              </div>
            ) : Object.keys(toSend).length === 0 ? (
              <p className="rounded-xl bg-zinc-100 dark:bg-zinc-800 px-4 py-3 text-[13.5px]">
                {held.length ? "The rest of this plan cannot be sent yet." : open.today ? "The inverter already does this. Nothing needs to be sent." : "The inverter already holds this plan. Nothing needs to be sent."}
              </p>
            ) : (
              <div className="flex flex-wrap items-center gap-3">
                <Button onClick={() => setApproving(true)} pending={sending}>
                  {open.today ? "Use this for today" : "Approve today's plan"}
                </Button>
                {open.today ? (
                  <Button variant="ghost" onClick={() => choose(open.goal)} disabled={sending}>
                    Undo, and look at today's plan again
                  </Button>
                ) : active && !automatic ? (
                  <Button variant="ghost" onClick={() => lookAt("safe")} disabled={sending}>Not today</Button>
                ) : (
                  <Button variant="ghost" onClick={() => setOpen(null)} disabled={sending}>Close</Button>
                )}
              </div>
            )}
          </PlanView>
        )
      )}

      {active && <AutomaticPlanning
        state={state.data}
        readOnly={readOnly}
        busy={sending}
        onChange={(on) => void change(
          () => deviceCommandsService.setAutomatic(deviceId, on),
          on ? "Automatic is on" : "Back to suggestions",
          on ? "The plan for today is sent within about 2 minutes." : "Nothing is sent without your approval.",
        )}
      />}

      {approving && p && (
        <ReviewDialog
          profile={profile}
          changes={toSend}
          saved={hook.settings}
          intro={p.today ? `Just for today: ${TODAY[p.today]}. It ends by itself at 06:00.` : `Goal: ${p.goal_name}.`}
          onCancel={() => setApproving(false)}
          onConfirm={() => void approve(p)}
        />
      )}
    </section>
  );
}

/**
 * Settings that belong together are sent together or not at all: grid charging
 * without its times would charge around the clock.
 */
export function sendable(changes: GoalPlan["changes"], locked: Set<string>) {
  const isHeld = (c: GoalPlan["changes"][number]) => Object.keys(c.settings).some((k) => locked.has(k));
  return {
    toSend: Object.assign({}, ...changes.filter((c) => !isHeld(c)).map((c) => c.settings)) as Record<string, any>,
    held: changes.filter(isHeld).map((c) => c.group),
  };
}

function planError(e: unknown, otherwise = "The plan could not be made."): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" ? detail : otherwise;
}

function PlanView({
  plan,
  profile,
  saved,
  locked,
  readOnly,
  onRelease,
  onCorrect,
  children,
}: {
  plan: GoalPlan;
  profile: DeviceProfile;
  saved: Record<string, any>;
  locked: Set<string>;
  readOnly?: boolean;
  onRelease: (group: string) => void;
  onCorrect: (cycleStart: string, kw: number | null) => Promise<void>;
  children: React.ReactNode;
}) {
  const level = LEVEL[plan.level];
  const { facts } = plan;
  const label = (key: string) => findField(profile, key)?.field.label ?? key;
  const compare: [string, string, string][] = [
    ["Self-sufficiency", `${facts.self_sufficiency}%`, `${facts.without.self_sufficiency}%`],
    ["Bought from the grid", `${facts.bought_kwh} kWh`, `${facts.without.bought_kwh} kWh`],
    ["Solar that goes unused", `${facts.unused_kwh} kWh`, `${facts.without.unused_kwh} kWh`],
  ];
  return (
    <div className="flex flex-col gap-5 border-t border-zinc-200 dark:border-zinc-800 pt-4">
      <div>
        <p className={`flex items-center gap-1.5 text-[13.5px] font-semibold ${level.tone}`}>
          <level.icon className="w-4 h-4" aria-hidden /> {level.word}
        </p>
        {plan.today && <p className="mt-1 text-[13.5px] font-medium">Just for today: {TODAY[plan.today]}</p>}
        <h3 className="mt-1 text-[18px] font-semibold leading-snug">{plan.headline}</h3>
        <p className={`mt-1 text-[13.5px] ${MUTED}`}>
          Battery {Math.round(plan.battery_soc)}%.
          {!plan.headline.includes("fails now") &&
            ` If the grid fails now, the home runs ${plan.now_lasts.startsWith("until") ? "" : "for "}${plan.now_lasts}.`}
        </p>
      </div>

      {plan.fixed.map((f) => (
        <div
          key={f.group}
          className="rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 px-4 py-3 text-[13.5px] flex flex-wrap items-center justify-between gap-3"
        >
          <p className="min-w-0">
            <span className="font-semibold">
              {f.by === "device" ? "Changed on the inverter: " : "Set by a person: "}
            </span>
            {f.keys.slice(0, 3).map(label).join(", ")}
            {f.keys.length > 3 && ` and ${f.keys.length - 3} more`}. The plan works around it.
          </p>
          {!readOnly && (
            <Button variant="outline" onClick={() => onRelease(f.group)}>Return to automatic</Button>
          )}
        </div>
      ))}

      <div>
        <h4 className="text-[14px] font-semibold">Until tomorrow 06:00</h4>
        <ol className="mt-2 flex flex-col">
          {plan.timeline.map((row) => {
            const Icon = ROW_ICON[row.kind] ?? Sun;
            return (
              <li key={row.start} className="flex gap-3 py-2 text-[13.5px]">
                <span className={`w-[92px] shrink-0 tabular-nums ${MUTED}`}>{row.start} – {row.end}</span>
                <Icon className="w-4 h-4 shrink-0 mt-0.5 text-zinc-500 dark:text-zinc-400" aria-hidden />
                <span className="min-w-0">
                  <span className="block font-medium">{row.title}</span>
                  <span className={`block text-[13px] ${MUTED}`}>{row.text}</span>
                </span>
              </li>
            );
          })}
        </ol>
      </div>

      <div>
      <h4 className="text-[14px] font-semibold">Expected until 10:00 tomorrow</h4>
      <dl className="mt-2 grid grid-cols-1 sm:grid-cols-3 gap-3">
        {compare.map(([name, now, without]) => (
          <div key={name}>
            <dt className={`text-[13px] ${MUTED}`}>{name}</dt>
            <dd className="text-[17px] font-semibold tabular-nums">{now}</dd>
            <dd className={`text-[12.5px] ${MUTED}`}>{without} without a plan</dd>
          </div>
        ))}
      </dl>
      </div>

      {plan.changes.length > 0 && (
        <div>
          <h4 className="text-[14px] font-semibold">What this changes on the inverter</h4>
          <ul className="mt-2 flex flex-col gap-2">
            {plan.changes.map((c) => {
              const keys = Object.keys(c.settings);
              return (
                <li key={c.group} className="text-[13.5px]">
                  <p>{c.text}</p>
                  {keys.some((k) => locked.has(k)) && (
                    <p className="text-[13px] text-amber-700 dark:text-amber-400">
                      Not sent yet. It needs a setting that is first tested on a real inverter.
                    </p>
                  )}
                  <details className="mt-0.5">
                    <summary className={`cursor-pointer text-[13px] ${MUTED}`}>
                      {settings(keys.length)}, set by {c.by === "site" ? "your sanctioned load" : `“${plan.goal_name}”`}
                    </summary>
                    <ul className="mt-1 divide-y divide-zinc-100 dark:divide-zinc-800">
                      {keys.map((k) => {
                        const field = findField(profile, k)?.field;
                        return (
                          <li key={k} className="py-1.5 flex flex-wrap justify-between gap-x-3 text-[13px]">
                            <span>{label(k)}</span>
                            <span className="tabular-nums">
                              {formatValue(field, saved[k])} → <strong>{formatValue(field, c.settings[k])}</strong>
                            </span>
                          </li>
                        );
                      })}
                    </ul>
                  </details>
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {plan.notes.length > 0 && (
        <ul className={`list-disc pl-5 text-[13px] flex flex-col gap-1 ${MUTED}`}>
          {plan.notes.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}

      <HighestDemand demand={plan.demand} readOnly={readOnly} onCorrect={onCorrect} />
      <UsualDay usual={plan.usual} />

      <details className="text-[13.5px]">
        <summary className="cursor-pointer font-medium">Why this plan</summary>
        <ul className={`mt-2 list-disc pl-5 flex flex-col gap-1 ${MUTED}`}>
          {plan.why.map((w) => <li key={w}>{w}</li>)}
        </ul>
      </details>

      {children}
    </div>
  );
}
