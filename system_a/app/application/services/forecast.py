"""
Statistical models for home use and solar, and the choice between them.

Every model predicts a day from the days before it.  Each home's own last two
weeks decide which one is used: every day is predicted as if it had not
happened yet, and the model with the smallest error wins.  Plain Python: a home
has 56 days of 24 values.
"""
from datetime import date, datetime, timedelta
from statistics import median
from typing import Callable, Dict, List, Optional, Tuple

History = Dict[date, List[Optional[float]]]         # kW for each hour, None without readings
Curve = List[float]
Model = Callable[[History, date], Optional[Curve]]

TEST_DAYS = 14
MIN_TESTS = 7                # days predicted before a model may replace the average
BETTER_BY = .97              # it has to be at least 3 % better, so that the choice does not flip
WEEKDAYS_FROM = 14           # days of history before weekdays are told apart
SPARE = 1.2                  # until there are enough nights to learn it from
NIGHT = (*range(0, 6), *range(18, 24))


def by_day(points: List[Tuple[datetime, float]]) -> History:
    days: History = {}
    for t, value in points:
        days.setdefault(t.date(), [None] * 24)[t.hour] = max(0.0, value)
    return days


def _values(history: History, hour: int, days=None) -> List[float]:
    return [v for d in (days or history) if (v := history[d][hour]) is not None]


def _filled(curve: List[Optional[float]]) -> Optional[Curve]:
    return None if all(v is None for v in curve) else [v or 0.0 for v in curve]


def average(history: History, day: date) -> Optional[Curve]:
    """The middle value of each hour; after two weeks, more and more of the same weekday."""
    own_days = [d for d in history if d.weekday() == day.weekday()] if len(history) >= WEEKDAYS_FROM else []
    curve: List[Optional[float]] = []
    for h in range(24):
        every = _values(history, h)
        if not every:
            curve.append(None)
            continue
        own = _values(history, h, own_days) if own_days else []
        middle = median(every)
        curve.append((median(own) * len(own) + middle * 2) / (len(own) + 2) if own else middle)
    return _filled(curve)


def _smoothed(half_life: float, same_weekday: float) -> Model:
    def model(history: History, day: date) -> Optional[Curve]:
        weight = {d: .5 ** ((day - d).days / half_life) * (same_weekday if d.weekday() == day.weekday() else 1)
                  for d in history}
        curve: List[Optional[float]] = []
        for h in range(24):
            seen = [(weight[d], v) for d in history if (v := history[d][h]) is not None]
            total = sum(w for w, _ in seen)
            curve.append(sum(w * v for w, v in seen) / total if total else None)
        return _filled(curve)
    return model


def _level(history: History, day: date, model: Model) -> Optional[float]:
    """The day's total against what the model said for it."""
    before = {d: v for d, v in history.items() if d < day}
    curve = model(before, day) if before else None
    real = history.get(day)
    if not curve or not real:
        return None
    hours = [h for h in range(24) if real[h] is not None]
    said = sum(curve[h] for h in hours)
    return sum(real[h] for h in hours) / said if len(hours) >= 12 and said > .1 else None


def regression(history: History, day: date) -> Optional[Curve]:
    """
    The average, moved up or down by how far the day before was off.  How much
    of that carries over to the next day is fitted (least squares) on this home.
    """
    base = average(history, day)
    if base is None:
        return None
    off = {d: r - 1 for d in sorted(history)[-TEST_DAYS - 1:] if (r := _level(history, d, average)) is not None}
    pairs = [(off[d], off[d + timedelta(days=1)]) for d in off if d + timedelta(days=1) in off]
    squares = sum(x * x for x, _ in pairs)
    last = off.get(day - timedelta(days=1))
    if len(pairs) < 5 or squares < 1e-6 or last is None:
        return base
    carried = min(1.0, max(0.0, sum(x * y for x, y in pairs) / squares))
    return [v * min(1.6, max(.5, 1 + carried * last)) for v in base]


LOAD_MODELS: Dict[str, Model] = {"average": average, "recent": _smoothed(7, 3), "regression": regression}


def _solar_average(history: History, day: date) -> Optional[Curve]:
    return _filled([median(v) if (v := _values(history, h)) else None for h in range(24)])


def _solar_regression(history: History, day: date) -> Optional[Curve]:
    """Sunny and cloudy days come in rows: part of yesterday carries over."""
    base, last = _solar_average(history, day), history.get(day - timedelta(days=1))
    if base is None or last is None or sum(base) < .1:
        return base
    days = sorted(history)
    level = {d: sum(v or 0 for v in history[d]) / sum(base) - 1 for d in days}
    pairs = [(level[d], level[d + timedelta(days=1)]) for d in days if d + timedelta(days=1) in level]
    squares = sum(x * x for x, _ in pairs)
    if len(pairs) < 5 or squares < 1e-6:
        return base
    carried = min(1.0, max(0.0, sum(x * y for x, y in pairs) / squares))
    return [v * max(.3, 1 + carried * level[day - timedelta(days=1)]) for v in base]


SOLAR_MODELS: Dict[str, Model] = {
    "average": _solar_average, "recent": _smoothed(3, 1), "regression": _solar_regression}


def choose(models: Dict[str, Model], history: History, keep: int) -> Tuple[str, Dict[str, int], List[Tuple[Curve, List]]]:
    """
    The model with the smallest error on the last days: its name, the error of
    each in %, and its (predicted, real) days.  ``keep`` is how many days before
    a day a model gets to see.
    """
    tests: Dict[str, List[Tuple[Curve, List]]] = {name: [] for name in models}
    for day in sorted(history)[-TEST_DAYS:]:
        before = {d: v for d, v in history.items() if day - timedelta(days=keep) <= d < day}
        if len(before) < 3:
            continue
        said = {name: model(before, day) for name, model in models.items()}
        if all(said.values()):
            for name, curve in said.items():
                tests[name].append((curve, history[day]))
    if len(tests["average"]) < MIN_TESTS:
        return "average", {}, tests["average"]

    def error(days: List[Tuple[Curve, List]]) -> float:
        pairs = [(a, b) for curve, real in days for a, b in zip(curve, real) if b is not None]
        return sum(abs(a - b) for a, b in pairs) / max(.01, sum(b for _, b in pairs))

    errors = {name: error(days) for name, days in tests.items()}
    best = min(errors, key=errors.get)
    if errors[best] > errors["average"] * BETTER_BY:
        best = "average"
    return best, {name: round(100 * e) for name, e in errors.items()}, tests[best]


def spare_for(tests: List[Tuple[Curve, List]]) -> float:
    """How much more than predicted 9 of 10 nights need: the margin of the battery for an outage."""
    ratios = sorted(
        sum(v for _, v in night) / said for curve, real in tests
        if len(night := [(curve[h], real[h]) for h in NIGHT if real[h] is not None]) >= 8
        and (said := sum(c for c, _ in night)) > .1)
    if len(ratios) < 10:
        return SPARE
    return round(min(1.6, max(1.1, ratios[min(len(ratios) - 1, int(.9 * len(ratios)))])), 2)


def corrected_by_today(expected: Curve, real: Dict[int, float]) -> float:
    """
    What to multiply the rest of today's solar with, from the hours that passed.
    A few weak morning hours say little; a third of the day's energy says it all.
    """
    said, made = sum(expected[h] for h in real), sum(real.values())
    if said < .5:
        return 1.0
    certain = min(1.0, said / (sum(expected) / 3))
    return 1 + certain * (min(1.4, max(.3, made / said)) - 1)
