/** What the daily results say, from the numbers of a day. */
import type { GoalDay } from "@/api/services/device-commands.service";

export const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export const clock = (h: number) => {
  const minutes = Math.round(h * 60) % 1440;
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
};
export const kwh = (n: number) => `${n.toFixed(1)} kWh`;
export const total = (values: (number | null)[]) => values.reduce<number>((a, b) => a + Math.max(0, b ?? 0), 0);
export const spans = (cuts: [number, number][]) => (cuts.length ? cuts.map(([a, b]) => `${clock(a)}–${clock(b)}`).join(", ") : "None");

export const dateOf = (day: string) => new Date(`${day}T12:00:00`);
export const dayName = (day: string) =>
  dateOf(day).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "short" });

export const HOW: Record<GoalDay["how"], string> = {
  automatic: "Automatic: the system sent the plan",
  approved: "You approved the plan",
  safe: "“Not today”: the safe setting was used",
  suggested: "Suggestion only: the plan was not sent",
};

/** Days with and without the plan are never the same days. */
export const compares = (days: GoalDay[]) => trend(days).startsWith("With the plan");

const compared = (day: GoalDay) => (day.result?.complete && day.result.actual ? day.result : null);
const mean = (values: number[]) => Math.round(values.reduce((a, b) => a + b, 0) / values.length);

/** One line about all days: the share of the home's energy that was its own. */
export function trend(days: GoalDay[]): string {
  const done = days.filter(compared);
  if (!done.length) return "The first result comes tomorrow morning";
  const own = (list: GoalDay[]) => mean(list.map((d) => d.result!.actual!.own));
  const sent = done.filter((d) => d.how !== "suggested");
  const not = done.filter((d) => d.how === "suggested");
  if (sent.length >= 3 && not.length >= 3) {
    return `With the plan the home ran ${own(sent)}% on its own energy, on days without it ${own(not)}%`;
  }
  return `The home ran ${own(done)}% on its own energy${done.length > 1 ? `, over ${done.length} days` : " that day"}`;
}

export function headline(day: GoalDay): string {
  const r = compared(day);
  if (!day.result) return `${dayName(day.day)}: this day is not over yet`;
  if (!r) return `${dayName(day.day)}: too many readings are missing to compare`;
  const points = r.actual!.own - r.expected!.own;
  return `${dayName(day.day)}: ${r.actual!.own}% from your own energy, ${
    points ? `${Math.abs(points)} point${Math.abs(points) > 1 ? "s" : ""} ${points > 0 ? "better" : "less"} than expected` : "as expected"}`;
}

export function reason(day: GoalDay): string {
  if (!day.result) return "The plan is below. What really happened is added tomorrow, after 06:30.";
  const r = compared(day);
  if (!r) return "The inverter or its data logger was offline for part of the day.";
  const sun = r.actual!.pv - r.expected!.pv;
  const use = r.actual!.load - r.expected!.load;
  const parts = ([
    [sun, `the sun gave ${kwh(Math.abs(sun))} ${sun > 0 ? "more" : "less"}`],
    [use, `the home used ${kwh(Math.abs(use))} ${use > 0 ? "more" : "less"}`],
  ] as [number, string][])
    .filter(([n]) => Math.abs(n) >= 1)
    .sort((a, b) => Math.abs(b[0]) - Math.abs(a[0]))
    .map(([, text]) => text);
  const why = parts.length
    ? `Compared with the prediction, ${parts.join(" and ")}.`
    : "Sun and home use were both within 1 kWh of the prediction.";
  if (day.how !== "suggested" || r.with_plan === null || r.with_plan === undefined) return why;
  return `${why} The inverter kept its own settings. With the plan, this same day would have reached about ${r.with_plan}%.`;
}

/** What still comes from the grid on the day of this plan, and why. */
export function fromGrid(plan: GoalDay["plan"]): { bought: number; why: string } {
  const bought = total(plan.grid);
  // The level that counts now, and those still to come
  const keep = Math.max(0, ...plan.steps.filter((_, i) => (plan.steps[i + 1]?.[0] ?? 99) > plan.start).map(([, level]) => level));
  const charging = plan.timeline.some((t) => t.kind === "grid_charge");
  if (bought < 0.3) return { bought, why: "The sun and the battery are expected to carry the home." };
  return {
    bought,
    why: [
      keep && `${keep}% of the battery is kept for a power cut, so the grid takes over once that level is reached.`,
      charging && "The grid also helps to charge the battery, because the sun alone may not be enough to stay protected.",
      "Protection comes before the goal.",
    ].filter(Boolean).join(" "),
  };
}

export const MODEL: Record<string, string> = {
  average: "Average of the past weeks",
  recent: "Recent days count more",
  regression: "Average, corrected by yesterday",
};
