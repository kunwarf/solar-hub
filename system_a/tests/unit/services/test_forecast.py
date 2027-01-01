"""The statistical models, and how one is chosen for a home."""
import random
from datetime import datetime, timedelta

import pytest

from system_a.app.application.services import forecast as f

START = datetime(2026, 11, 2)       # a Monday


def history(days, use):
    return f.by_day([(START + timedelta(days=d, hours=h), use(d, h)) for d in range(days) for h in range(24)])


def test_a_model_is_never_worse_than_the_average():
    random.seed(1)
    days = history(40, lambda d, h: 1 + (d % 7 >= 5) + random.uniform(-.3, .3))
    name, errors, _ = f.choose(f.LOAD_MODELS, days, 56)
    assert errors[name] <= errors["average"] < 25
    assert f.choose(f.LOAD_MODELS, history(40, lambda d, h: 1), 56)[0] == "average"      # a tie changes nothing


def test_a_home_whose_use_changes_gets_the_model_that_follows():
    """A heater since three weeks: the average of eight weeks is far too low."""
    days = history(50, lambda d, h: 1 if d < 38 else 2.5)
    name, errors, _ = f.choose(f.LOAD_MODELS, days, 56)
    assert name != "average" and errors[name] < errors["average"] * .7


def test_sunny_and_cloudy_days_that_come_in_rows_are_followed():
    random.seed(3)
    level, levels = 0.0, []
    for _ in range(28):
        level = .9 * level + random.uniform(-.25, .25)
        levels.append(max(.15, 1 + level))
    days = history(28, lambda d, h: 3 * levels[d] if 8 <= h < 16 else 0)
    name, errors, _ = f.choose(f.SOLAR_MODELS, days, 14)
    assert name in ("recent", "regression") and errors[name] < errors["average"]


def test_too_little_history_keeps_the_average_and_the_usual_margin():
    name, errors, tests = f.choose(f.LOAD_MODELS, history(6, lambda d, h: 1), 56)
    assert (name, errors, f.spare_for(tests)) == ("average", {}, f.SPARE)


def test_no_model_sees_the_day_it_predicts():
    days = history(20, lambda d, h: 1)
    days[max(days)] = [100.0] * 24
    _, _, tests = f.choose({"average": f.average}, days, 56)
    assert tests[-1][0] == pytest.approx([1.0] * 24)


def test_the_margin_follows_how_uneven_the_nights_are():
    steady = f.choose(f.LOAD_MODELS, history(30, lambda d, h: 1), 56)[2]
    uneven = f.choose(f.LOAD_MODELS, history(30, lambda d, h: 1.4 if d % 4 == 0 else 1), 56)[2]
    assert f.spare_for(steady) == 1.1 < 1.3 < f.spare_for(uneven) <= 1.6


def test_missing_hours_and_a_day_without_readings_do_no_harm():
    days = history(30, lambda d, h: 1)
    days[max(days)] = [None] * 24
    del days[sorted(days)[-5]]
    for models in (f.LOAD_MODELS, f.SOLAR_MODELS):
        for model in models.values():
            assert model(days, max(days) + timedelta(days=1)) == pytest.approx([1.0] * 24)


@pytest.mark.parametrize("real, factor", [
    ({}, 1),                                                # nothing to go by
    ({h: 1.5 for h in range(6, 12)}, .5),                   # half of what was expected, until noon
    ({h: 30 for h in range(6, 12)}, 1.4),                   # never more than 40 % up
    ({6: .1, 7: .1}, None),                                 # weak early hours count only a little
])
def test_the_rest_of_the_day_follows_the_panels(real, factor):
    curve = [3 if 8 <= h < 18 else .3 if h in (6, 7) else 0 for h in range(24)]
    curve = [3.0 if 6 <= h < 18 else 0.0 for h in range(24)] if factor else curve
    got = f.corrected_by_today(curve, real)
    assert got == pytest.approx(factor) if factor else .9 < got <= 1
