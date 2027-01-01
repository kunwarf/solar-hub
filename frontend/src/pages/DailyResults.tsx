/** What the system planned each day, what really happened, and what it learned about the home. */
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { AppLayout } from "@/components/layout/AppLayout";
import { AppHeader } from "@/components/layout/AppHeader";
import { devicesService, deviceCommandsService } from "@/api";
import { DeviceType } from "@/api/types";
import type { GoalDay, Learned } from "@/api/services/device-commands.service";
import { BatteryChart, ErrorChart, UseChart } from "@/components/results/charts";
import {
  HOW, MODEL, WEEKDAYS, clock, compares, dateOf, dayName, fromGrid, headline, kwh, reason, spans, total, trend,
} from "@/components/results/words";

const CARD = "min-w-0 rounded-2xl border border-border bg-card p-4 sm:p-5";
const H2 = "text-lg sm:text-xl font-semibold leading-snug [text-wrap:balance]";
const NOTE = "mt-1 text-[13.5px] text-muted-foreground";
const PAIR = "mt-4 grid gap-6 lg:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)]";

export default function DailyResults() {
  const [params, setParams] = useSearchParams();
  const inverters = useQuery({
    queryKey: ["inverters-for-results"],
    queryFn: async () => (await devicesService.listDevices({ device_type: DeviceType.INVERTER }, { page: 1, page_size: 100 })).items,
  });
  const list = inverters.data ?? [];
  const id = params.get("device") ?? list[0]?.id;
  const days = useQuery({
    queryKey: ["goal-days", id],
    queryFn: () => deviceCommandsService.getGoalDays(id!),
    enabled: !!id,
    refetchInterval: 120_000,
  });
  const goal = useQuery({
    queryKey: ["inverter-goal", id],
    queryFn: () => deviceCommandsService.getGoal(id!),
    enabled: !!id,
    retry: false,
  });
  const shared = goal.data?.shared;
  const learned = useQuery({
    queryKey: ["goal-learned", id],
    queryFn: () => deviceCommandsService.getLearned(id!),
    enabled: !!id,
  });

  return (
    <AppLayout>
      <AppHeader title="Daily results" subtitle="What was planned, what happened, and what was learned. A day runs from 06:00 to 06:00." />
      <div className="mx-auto flex w-full max-w-6xl min-w-0 flex-col gap-4 p-3 sm:p-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          {list.length > 1 ? (
            <label className="flex min-w-0 max-w-full items-center gap-2 text-sm font-medium">
              Inverter
              <select
                value={id}
                onChange={(e) => setParams({ device: e.target.value }, { replace: true })}
                className="min-h-[44px] min-w-0 flex-1 rounded-lg border border-input bg-background px-3 text-base"
              >
                {list.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
              </select>
            </label>
          ) : <span />}
          {id && (
            <Link to={`/devices/${id}/settings`} className="inline-flex min-h-[44px] items-center text-sm font-medium text-primary underline underline-offset-2">
              Goal and settings
            </Link>
          )}
        </div>
        {shared && (
          <p className="text-sm">
            <span className="font-semibold">{shared.inverters.length} inverters share this battery</span>, so these are the
            results of all of them together: {shared.inverters.map((i) => i.name).join(", ")}.
          </p>
        )}
        {inverters.isSuccess && !id ? (
          <p className={CARD}>There is no inverter yet. Add one under Devices.</p>
        ) : days.isError || inverters.isError ? (
          <div role="alert" className={CARD}>
            <p>The daily results could not be loaded.</p>
            <button type="button" className="mt-2 min-h-[44px] font-medium underline" onClick={() => void (inverters.isError ? inverters : days).refetch()}>Try again</button>
          </div>
        ) : !days.data ? (
          <p className={CARD} role="status">Loading the daily results…</p>
        ) : days.data.length === 0 ? (
          <div className={CARD}>
            <h2 className={H2}>There is no plan yet</h2>
            <p className={NOTE}>
              The first plan is made as soon as the inverter is online and its battery size is known. The first comparison
              follows the next morning.
            </p>
          </div>
        ) : (
          <Results key={id} days={days.data} />
        )}
        {learned.data && <WhatWasLearned key={`l-${id}`} learned={learned.data} />}
        {learned.isError && <p className={CARD} role="alert">What was learned about this home could not be loaded.</p>}
        {days.data && days.data.length > 0 && <Accuracy days={days.data} learned={learned.data} />}
        {days.data?.[0]?.latest && <Today day={days.data[0]} />}
      </div>
    </AppLayout>
  );
}

/* ---- the days ---- */

function Results({ days }: { days: GoalDay[] }) {
  const [day, setDay] = useState(() => (days.find((d) => d.result?.complete) ?? days[0]).day);
  const shown = days.find((d) => d.day === day) ?? days[0];
  const strip = useRef<HTMLDivElement>(null);
  useEffect(() => {
    strip.current?.scrollTo({ left: strip.current.scrollWidth });
  }, []);
  return (
    <>
      <section className={CARD} aria-label="All days">
        <h2 className={H2}>{trend(days)}</h2>
        <p className={NOTE}>Share of the home's energy that did not come from the grid. Select a day to see what happened.{compares(days) && " Sun and home use differ from day to day, so give this comparison a few weeks."}</p>
        <div ref={strip} role="group" aria-label="Days" className="mt-3 flex gap-1.5 overflow-x-auto p-1">
          {[...days].reverse().map((d) => {
            const own = d.result?.complete ? d.result.actual?.own : undefined;
            const at = dateOf(d.day);
            return (
              <button
                key={d.day}
                type="button"
                aria-pressed={d.day === shown.day}
                aria-label={`${dayName(d.day)}, ${own === undefined ? "no result yet" : `${own} percent`}`}
                onClick={() => setDay(d.day)}
                className={`flex w-[62px] shrink-0 flex-col items-center gap-1 rounded-lg border px-1 py-2 text-[12.5px] leading-tight focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary ${
                  d.day === shown.day ? "border-primary bg-primary/10" : "border-border hover:border-primary/50"
                }`}
              >
                <span className="relative h-14 w-5 overflow-hidden rounded bg-muted" aria-hidden>
                  <span className="absolute inset-x-0 bottom-0 bg-blue-600 dark:bg-blue-500" style={{ height: `${own ?? 0}%` }} />
                </span>
                <b className="text-[14px] tabular-nums">{own === undefined ? (d.result ? "–" : "Now") : `${own}%`}</b>
                <span>{at.toLocaleDateString("en-GB", { weekday: "short", day: "numeric" })}</span>
              </button>
            );
          })}
        </div>
      </section>
      <OneDay day={shown} />
    </>
  );
}

function OneDay({ day }: { day: GoalDay }) {
  const { result: r, plan } = day;
  const { expected: e, actual: a } = r ?? {};
  const more = (n: number | undefined | null, unit: string) => (n === undefined || n === null ? "–" : `${n}${unit}`);
  const rows: [string, string, string][] = [
    ["Own energy", more(e?.own, "%"), more(a?.own, "%")],
    ["Solar made", kwh(e?.pv ?? total(plan.pv)), a ? kwh(a.pv) : "–"],
    ["Home used", kwh(e?.load ?? total(plan.load)), a ? kwh(a.load) : "–"],
    ["Bought from grid", kwh(e?.bought ?? total(plan.grid)), a ? kwh(a.bought) : "–"],
    ["Lowest battery", more(e?.low ?? Math.round(Math.min(...plan.soc.filter((x): x is number => x !== null))), "%"), more(a?.low, "%")],
    ["Highest demand", more(e?.demand, " kW"), more(a?.demand, " kW")],
    ["Power cut", spans(plan.outages), r ? spans(r.cuts) : "–"],
  ];
  return (
    <section className={CARD} aria-label="The selected day" aria-live="polite">
      <span className={`inline-block rounded-full px-2.5 py-0.5 text-[13px] font-medium ${day.how === "suggested" ? "bg-muted" : "bg-primary/10 text-primary"}`}>
        {HOW[day.how]}
      </span>
      <h2 className={`${H2} mt-2`}>{headline(day)}</h2>
      <p className="mt-1 max-w-prose text-[14.5px]">{reason(day)}</p>
      <div className={PAIR}>
        <div className="min-w-0">
          <h3 className="font-semibold">Battery level through the day</h3>
          <Legend items={[
            ["border-t-2 border-dashed border-foreground", "What the plan expected"],
            ...(r ? [["border-t-[3px] border-emerald-600 dark:border-emerald-500", "What happened"] as [string, string]] : []),
            ...(r?.cuts.length ? [["h-3 bg-zinc-400/40", "Power cut"] as [string, string]] : []),
          ]} />
          <BatteryChart expected={plan.soc} real={r?.soc ?? []} cuts={r?.cuts ?? []} />
        </div>
        <table className="w-full self-start text-[14.5px]">
          <thead>
            <tr className="border-b border-border text-[13px] text-muted-foreground">
              <th className="py-2 text-left font-medium"><span className="sr-only">Figure</span></th>
              <th className="py-2 pl-2 text-right font-medium">Expected</th>
              <th className="py-2 pl-2 text-right font-medium">Happened</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([name, expected, happened]) => (
              <tr key={name} className="border-b border-border last:border-0">
                <th scope="row" className="py-2 text-left font-normal">{name}</th>
                <td className="py-2 pl-2 text-right tabular-nums">{expected}</td>
                <td className="py-2 pl-2 text-right font-semibold tabular-nums">{happened}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <h3 className="mt-5 font-semibold">What the system did</h3>
      <ol className="mt-1 divide-y divide-border">
        {day.events.map((event, i) => (
          <li key={i} className="flex gap-3 py-2 text-[14.5px]">
            <time dateTime={event.at} className="w-12 shrink-0 font-semibold tabular-nums">
              {new Date(event.at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}
            </time>
            <span className={`min-w-0 break-words ${event.kind === "problem" ? "text-amber-700 dark:text-amber-400" : ""}`}>{event.text}</span>
          </li>
        ))}
      </ol>
    </section>
  );
}

function Legend({ items }: { items: [string, string][] }) {
  return (
    <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-[13px] text-muted-foreground">
      {items.map(([mark, text]) => (
        <span key={text} className="inline-flex items-center gap-1.5"><i className={`inline-block w-4 ${mark}`} aria-hidden />{text}</span>
      ))}
    </div>
  );
}

/* ---- what was learned ---- */

function Facts({ rows }: { rows: [string, string][] }) {
  return (
    <dl className="self-start text-[14.5px]">
      {rows.map(([name, value]) => (
        <div key={name} className="flex justify-between gap-4 border-b border-border py-2 last:border-0">
          <dt>{name}</dt>
          <dd className="text-right font-semibold tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function WhatWasLearned({ learned }: { learned: Learned }) {
  const [day, setDay] = useState((new Date().getDay() + 6) % 7);
  const use = learned.load_kw[day];
  const name = WEEKDAYS[day];
  const cuts = learned.cuts[day];
  return (
    <section className={CARD} aria-label="What was learned">
      <h2 className={H2}>
        {learned.used ? `What it has learned about this home in ${learned.days} days` : "It is still learning this home"}
      </h2>
      <p className={NOTE}>
        {!learned.used
          ? `It has seen ${learned.days} of the 3 days it needs. Until then it plans with a typical home.`
          : learned.by_weekday
            ? "Learned only from this home's own readings, separately for each weekday."
            : `The same for every weekday for now. After 14 days each weekday is learned on its own.`}
      </p>
      <div role="group" aria-label="Weekday" className="mt-3 grid grid-cols-7 gap-1 sm:flex sm:gap-1.5">
        {WEEKDAYS.map((w, i) => (
          <button
            key={w}
            type="button"
            aria-pressed={i === day}
            aria-label={w}
            onClick={() => setDay(i)}
            className={`min-h-[44px] rounded-lg border text-[13.5px] sm:px-4 focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary ${
              i === day ? "border-primary bg-primary/10 font-semibold" : "border-border hover:border-primary/50"
            }`}
          >
            {w.slice(0, 3)}
          </button>
        ))}
      </div>
      <div className={PAIR}>
        <div className="min-w-0">
          <h3 className="font-semibold">A usual {name}: {kwh(total(use))}</h3>
          <Legend items={[
            ["h-3 bg-blue-600 dark:bg-blue-500", learned.used ? "Learned" : "Used now"],
            ["border-t-2 border-dashed border-foreground", "Assumed on day 1"],
          ]} />
          <UseChart learned={use} assumed={learned.assumed_kw} />
        </div>
        <Facts rows={[
          ["Days seen", `${learned.days}, of them ${learned.weekdays[day]} ${name}${learned.weekdays[day] === 1 ? "" : "s"}`],
          ["Heaviest hour", clock(use.indexOf(Math.max(...use)))],
          ["Sun, normal day", kwh(learned.pv_kwh)],
          ["Sun, poor day", kwh(learned.pv_low_kwh)],
          ["Battery kept above the need", `${Math.round((learned.spare - 1) * 100)}%`],
          ["Power cuts", cuts.length
            ? cuts.map((c) => `${clock(c.start)}–${clock(c.end)} on ${c.seen} of ${c.of}`).join(", ")
            : `None seen on ${name}s`],
        ]} />
      </div>
    </section>
  );
}

/* ---- how good the predictions are ---- */

function Accuracy({ days, learned }: { days: GoalDay[]; learned?: Learned }) {
  const done = days.filter((d) => d.result?.complete && d.result.off).reverse();
  const bars = (key: "load" | "pv") =>
    done.map((d) => ({ name: dateOf(d.day).toLocaleDateString("en-GB", { day: "numeric", month: "short" }), off: d.result!.off![key] }));
  const mean = (list: { off: number | null }[]) => {
    const known = list.flatMap((x) => (x.off === null ? [] : [x.off]));
    return known.length ? Math.round(known.reduce((a, b) => a + b, 0) / known.length) : null;
  };
  const now = mean(bars("load").slice(-7));
  const first = done.length >= 10 ? mean(bars("load").slice(0, 3)) : null;
  return (
    <section className={CARD} aria-label="How good the predictions are">
      <h2 className={H2}>
        {now === null
          ? "How good the predictions are"
          : `The home-use prediction is ${now}% off${first !== null && first > now ? ` now, down from ${first}% in the first 3 days` : ""}`}
      </h2>
      <p className={NOTE}>
        {done.length
          ? "Each morning's prediction is checked against the real day. Shorter bars are better. The sun is harder to predict, because no weather forecast is used."
          : "Each morning's prediction is checked against the real day. The first check is tomorrow after 06:30."}
      </p>
      {done.length > 0 && (
        <div className="mt-4 grid gap-6 md:grid-cols-2">
          <div className="min-w-0"><h3 className="font-semibold">Home use, how far off</h3>
            <ErrorChart label="How far the home-use prediction of each day was off, in percent." days={bars("load")} tone="fill-blue-600 dark:fill-blue-500" /></div>
          <div className="min-w-0"><h3 className="font-semibold">Sun, how far off</h3>
            <ErrorChart label="How far the solar prediction of each day was off, in percent." days={bars("pv")} tone="fill-amber-600 dark:fill-amber-500" /></div>
        </div>
      )}
      {learned && (
        <div className="mt-4">
          <h3 className="font-semibold">Which model predicts this home</h3>
          <p className={NOTE}>Each model predicts the last 14 days as if they had not happened yet. The one that is least off is used.</p>
          <div className="mt-2 grid gap-x-8 gap-y-3 md:grid-cols-2">
            {(["load", "pv"] as const).map((key) => (
              <div key={key} className="min-w-0">
                <h4 className="text-[14px] font-medium">{key === "load" ? "Home use" : "Sun"}</h4>
                {learned.errors[key] && Object.keys(learned.errors[key]!).length ? (
                  <ul className="mt-1 divide-y divide-border text-[14px]">
                    {Object.entries(learned.errors[key]!).map(([model, off]) => (
                      <li key={model} className={`flex justify-between gap-3 py-1.5 ${model === learned.models[key] ? "font-semibold" : "text-muted-foreground"}`}>
                        <span>{MODEL[model] ?? model}{model === learned.models[key] && ", used now"}</span>
                        <span className="whitespace-nowrap tabular-nums">{off}% off</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-1 text-[14px] text-muted-foreground">{MODEL[learned.models[key]]}. The models are compared after 10 days of readings.</p>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}

/* ---- today ---- */

function Today({ day }: { day: GoalDay }) {
  const plan = day.latest!;
  const grid = fromGrid(plan);
  return (
    <section className={CARD} aria-label="Today's plan">
      <h2 className={H2}>How it plans to reach the goal today</h2>
      <p className={NOTE}>{plan.headline}. Planned at {new Date(plan.planned_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}.</p>
      <div className="mt-4 grid gap-6 md:grid-cols-2">
        <div className="min-w-0">
          <h3 className="font-semibold">Steps until 06:00</h3>
          <ol className="mt-1 divide-y divide-border">
            {plan.timeline.map((step) => (
              <li key={step.start} className="flex gap-3 py-2 text-[14.5px]">
                <span className="w-12 shrink-0 font-semibold tabular-nums">{step.start}</span>
                <span className="min-w-0"><span className="block font-medium">{step.title}</span>
                  <span className="text-muted-foreground">{step.text}</span></span>
              </li>
            ))}
          </ol>
        </div>
        <div className="min-w-0">
          <h3 className="font-semibold">What still comes from the grid, and why</h3>
          <p className="mt-2 text-3xl font-semibold tabular-nums">{kwh(grid.bought)}</p>
          <p className="mt-1 text-[14.5px]">{grid.why}</p>
          <details className="mt-3 text-[14px]">
            <summary className="min-h-[32px] cursor-pointer font-medium">Why this plan</summary>
            <ul className="mt-1 flex list-disc flex-col gap-1 pl-5 text-muted-foreground">
              {[...plan.why, ...plan.notes].map((w) => <li key={w}>{w}</li>)}
            </ul>
          </details>
        </div>
      </div>
    </section>
  );
}
