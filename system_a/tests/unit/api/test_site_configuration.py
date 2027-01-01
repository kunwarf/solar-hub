"""Reading, saving and creating a site with system details."""
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from system_a.app.api.schemas.site_schemas import SiteConfigurationSchema, SiteCreate, SiteUpdate
from system_a.app.api.v1 import sites as api
from system_a.app.domain.entities.site import DiscoProvider, Site, SiteConfiguration
from system_a.app.domain.value_objects.address import Address

SENT = {"system_capacity_kw": 10, "panel_count": 18, "panel_wattage": 555, "inverter_capacity_kw": 8,
        "disco_provider": "LESCO", "tariff_category": "residential"}


@pytest.fixture(autouse=True)
def allowed(monkeypatch):
    monkeypatch.setattr(api, "get_org_and_check_access", AsyncMock())


def _site(**config):
    values = dict(system_capacity_kw=Decimal(10), panel_count=18, panel_wattage=Decimal(555),
                  inverter_capacity_kw=Decimal(8)) | config
    return Site(organization_id=uuid4(), name="Home", configuration=SiteConfiguration(**values),
                address=Address(street_address="Street 1", city="Lahore", province="Punjab"))


async def _update(site, **changes):
    uow = AsyncMock()
    uow.sites.get_by_id.return_value = site
    uow.sites.update.side_effect = lambda s: s
    return await api.update_site(site.id, SiteUpdate(**changes), MagicMock(), uow)


@pytest.mark.parametrize("disco,code", [
    *[(d, d.value.lower()) for d in DiscoProvider if d is not DiscoProvider.KE],
    (DiscoProvider.KE, "kelectric"), (None, None)])
def test_every_electricity_company_is_read_and_saved(disco, code):
    shown = api.site_to_response(_site(disco_provider=disco, consumer_reference="04 1234")).configuration
    assert (shown.disco_provider, shown.reference_number) == (code, "04 1234")
    assert api.map_disco_provider(SiteConfigurationSchema(**SENT | {"disco_provider": code}).disco_provider) == disco


@pytest.mark.asyncio
async def test_saving_keeps_what_was_not_sent():
    site = _site(sanctioned_load_kw=Decimal(18), inverter_count=3, consumer_reference="04 1234")
    response = await _update(site, configuration=SENT, description="North roof")
    saved = SiteConfiguration.from_dict(site.configuration.to_dict())
    assert (saved.sanctioned_load_kw, saved.inverter_count, saved.consumer_reference) == (18, 3, "04 1234")
    assert (saved.disco_provider, saved.tariff_category) == (DiscoProvider.LESCO, "residential")
    assert response.description == site.notes == "North roof"


@pytest.mark.asyncio
async def test_the_sanctioned_load_is_saved_and_shown():
    site = _site(sanctioned_load_kw=Decimal(18))
    response = await _update(site, configuration=SENT | {"sanctioned_load_kw": 12.5})
    assert response.configuration.sanctioned_load_kw == 12.5
    assert SiteConfiguration.from_dict(site.configuration.to_dict()).sanctioned_load_kw == Decimal("12.5")
    with pytest.raises(ValueError):
        SiteConfigurationSchema(**SENT | {"sanctioned_load_kw": 0})


@pytest.mark.asyncio
async def test_first_details_of_a_site():
    site = _site()
    site.configuration = None
    await _update(site, configuration=SENT | {"reference_number": "77"})
    assert (site.configuration.inverter_count, site.configuration.consumer_reference) == (1, "77")


@pytest.mark.asyncio
async def test_a_site_can_be_created():
    uow = AsyncMock()
    uow.organizations.get_by_id.return_value = MagicMock(settings=MagicMock(max_sites=5))
    uow.sites.count_by_organization_id.return_value = 0
    uow.sites.add.side_effect = lambda s: s
    response = await api.create_site(SiteCreate(
        organization_id=uuid4(), name="Farm", description="Tube well", configuration=SENT,
        address={"street": "Canal Road", "city": "Multan"}, geo_location={"latitude": 30.2, "longitude": 71.5},
    ), MagicMock(), uow)
    assert (response.description, response.address.street, response.geo_location.latitude) == ("Tube well", "Canal Road", 30.2)
    assert response.configuration.disco_provider == "lesco"


@pytest.mark.asyncio
async def test_the_minimum_billed_demand_is_saved_kept_and_cleared():
    site = _site()
    stored = lambda: SiteConfiguration.from_dict(site.configuration.to_dict()).minimum_demand_pct
    assert stored() is None
    for sent, kept in (({"minimum_demand_pct": 0}, 0), ({"minimum_demand_pct": 40}, 40), ({}, 40),
                       ({"minimum_demand_pct": None}, None)):
        response = await _update(site, configuration=SENT | sent)
        assert (stored(), response.configuration.minimum_demand_pct) == (kept, kept)
