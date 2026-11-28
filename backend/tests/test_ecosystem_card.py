"""The public capability card in the DericBI ecosystem contract.

Reachable without a login, fixed text only, relative paths only.
"""

import re

import pytest


@pytest.mark.asyncio
async def test_the_card_is_public_and_follows_the_contract(client):
    r = await client.get("/api/ecosystem/card")
    assert r.status_code == 200
    card = r.json()
    assert card["contract"] == "dericbi.ecosystem/1"
    assert card["id"] == "pharmacy-erp" and card["name"]
    assert isinstance(card["offers"], list)
    assert all(isinstance(x, str) for x in card["offers"])
    # The same path the desktop shell trusts, and a plain relative path.
    assert card["health"] == "/health"
    assert re.fullmatch(r"/[A-Za-z0-9_./-]*", card["health"]) and "//" not in card["health"]
    # Nothing about the licence or secrets is published.
    assert "licence" not in str(card).lower() and "key" not in set(card)


@pytest.mark.asyncio
async def test_the_health_path_it_names_really_answers(client):
    card = (await client.get("/api/ecosystem/card")).json()
    assert (await client.get(card["health"])).status_code == 200
