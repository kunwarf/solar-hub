"""Who may see and change the billing of a site."""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from system_a.app.api.dependencies import get_current_user, get_unit_of_work
from system_a.app.api.v1 import billing, billing_daily
from system_a.app.domain.entities.organization import Organization
from system_a.app.domain.entities.user import UserRole

SITE = str(uuid4())
ENERGY = {"energy_consumed_kwh": 1, "energy_generated_kwh": 0, "energy_exported_kwh": 0}
CONFIG = {"site_id": SITE, "anchor_day": 15,
          "tou_config": {"timezone": "Asia/Karachi", "peak_windows": [{"start_hour": 17, "end_hour": 22}]},
          "prices": {"price_offpeak_import": 1, "price_peak_import": 1, "price_offpeak_settlement": 1,
                     "price_peak_settlement": 1, "fixed_charge_per_billing_month": 1}}
PERIOD = "period_start=2026-12-01&period_end=2026-12-02"
SEE = [("GET", path, None) for path in (
    f"/billing/config/{SITE}", f"/billing/running?site_id={SITE}",
    f"/billing/daily?site_id={SITE}&from_date=2026-12-01&to_date=2026-12-02",
    f"/billing/months?site_id={SITE}", f"/billing/months/{uuid4()}", f"/billing/cycles?site_id={SITE}",
    f"/billing/cycles/{uuid4()}", f"/billing/summary?site_id={SITE}", f"/billing/trend?site_id={SITE}",
    f"/billing/yearly/{SITE}/2026", f"/billing/capacity/status?site_id={SITE}", f"/billing/simulations?site_id={SITE}",
    f"/billing/simulations/{uuid4()}", f"/billing/summary/{SITE}/2026")]
SEE.append(("POST", f"/billing/compare?site_id={SITE}", ENERGY | {"tariff_ids": [str(uuid4()), str(uuid4())]}))
CHANGE = [("POST", f"/billing/recalculate?site_id={SITE}&{PERIOD}", None), ("POST", "/billing/config", CONFIG),
          ("POST", "/billing/simulate", ENERGY | {
              "site_id": SITE, "period_start": "2026-12-01", "period_end": "2026-12-02"}),
          ("POST", "/billing/cycle/close", {"cycle_id": str(uuid4())})]


def _status(call, member_role=None, role=UserRole.ADMIN):
    """The answer to a user; without member_role the user is not in the organization of the site."""
    user = MagicMock(id=uuid4(), role=role)
    org = Organization(name="Home", slug="home", owner_id=uuid4())
    if member_role:
        org.add_member(user.id, member_role, invited_by=org.owner_id)
        org.get_member(user.id).accept()
    uow = AsyncMock()
    uow.organizations.get_by_id.return_value = org
    record = MagicMock(site_id=SITE)
    repo = AsyncMock()
    for name in ("get_billing_month_by_id", "get_billing_cycle_by_id", "get_simulation"):
        getattr(repo, name).return_value = record
    app = FastAPI()
    app.include_router(billing.router)
    app.include_router(billing_daily.router)
    app.dependency_overrides |= {
        get_current_user: lambda: user, get_unit_of_work: lambda: uow,
        billing.get_billing_service: lambda: repo, billing_daily.get_net_metering_repo: lambda: repo,
        billing_daily.get_site_repo: lambda: uow.sites}
    method, path, body = call
    return TestClient(app, raise_server_exceptions=False).request(method, path, json=body).status_code


@pytest.mark.parametrize("call", SEE + CHANGE, ids=lambda c: c[0] + c[1].split("?")[0][:24])
def test_other_organizations_are_refused(call):
    assert _status(call) == 403


@pytest.mark.parametrize("call", CHANGE, ids=lambda c: c[1].split("?")[0])
def test_viewers_do_not_change_billing(call):
    assert _status(call, UserRole.VIEWER) == 403
    assert _status(call, UserRole.MANAGER) != 403


@pytest.mark.parametrize("call", SEE, ids=lambda c: c[1].split("?")[0][:24])
def test_viewers_still_see_billing(call):
    assert _status(call, UserRole.VIEWER) != 403


def test_every_billing_route_of_a_site_is_listed_here():
    general = {"/billing/tariffs", "/billing/tariffs/discos", "/billing/tariffs/{tariff_id}"}
    routes = {(m, r.path) for x in (billing.router, billing_daily.router) for r in x.routes for m in r.methods}
    assert len([r for r in routes if r[1] not in general]) == len(SEE + CHANGE)
