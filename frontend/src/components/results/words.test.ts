import { describe, expect, it } from "vitest";
import { clock, compares, headline, reason, trend } from "./words";

const figures = (own: number, pv = 10, load = 10) => ({ own, pv, load, bought: 1, low: 20, demand: 1 });
const day = (how: string, own?: number, extra = {}) => ({
  day: "2026-12-30", how, events: [], plan: {}, latest: null,
  result: own === undefined ? null : { complete: true, expected: figures(50), actual: figures(own), with_plan: 61, ...extra },
}) as any;

describe("daily results in words", () => {
  it("waits for the first result", () => expect(trend([day("suggested")])).toBe("The first result comes tomorrow morning"));
  it("compares only with enough days of both kinds", () => {
    expect(compares([day("automatic", 60), day("suggested", 40)])).toBe(false);
    expect(trend([60, 62, 64].map((x) => day("automatic", x)).concat([40, 42, 44].map((x) => day("suggested", x)))))
      .toBe("With the plan the home ran 62% on its own energy, on days without it 42%");
  });
  it("tells better, less and the same", () => {
    expect(headline(day("approved", 51))).toContain("1 point better than expected");
    expect(headline(day("approved", 40))).toContain("10 points less than expected");
    expect(headline(day("approved", 50))).toContain("as expected");
  });
  it("names what differed, and what a suggestion would have reached", () => {
    const text = reason(day("suggested", 40, { actual: figures(40, 6, 12) }));
    expect(text).toContain("the sun gave 4.0 kWh less and the home used 2.0 kWh more");
    expect(text).toContain("about 61%");
    expect(reason(day("automatic", 40))).not.toContain("61%");
  });
  it("does not judge a day with missing readings", () =>
    expect(headline(day("automatic", 40, { complete: false }))).toContain("too many readings are missing"));
  it("writes hours of the planning day", () => expect([clock(6), clock(24.5), clock(30)]).toEqual(["06:00", "00:30", "06:00"]));
});
