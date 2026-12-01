"""Carriers that moved to Vitality Plus (or Vitality Pro) keep their company key
but need the Plus (Pro) provider key; the old provider key answers 403 (or an
empty fleet)."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from data import config
from tests.conftest import run
from utils.eld import vitalityeld
from utils.eld.vitalityeld import DriveHOSAuthError
from utils.internal_api import vitality as facts

OLD, PLUS, PRO = "old-provider", "plus-provider", "pro-provider"
UNITS = [{"number": "055", "vehicle_id": "v1", "timestamp": "2026-10-23T10:00:00Z"}]


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PLUS_PROVIDER_KEY", PLUS)
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", "")
    vitalityeld._provider_used.clear()
    vitalityeld._active_cache.clear()
    yield
    vitalityeld._provider_used.clear()
    vitalityeld._active_cache.clear()


def _fetch(old_answer, brand="Vitality"):
    """old_answer: 'forbidden' | 'empty' — how the old provider key is treated."""
    calls = []

    async def status(request):
        key = request.headers["X-API-Provider-Key"]
        calls.append(key)
        if key == PLUS:
            return web.json_response({"description": "success", "data": UNITS})
        if old_answer == "forbidden":
            return web.json_response(
                {"status_code": 403, "description": "Unauthorized", "data": None},
                status=403,
            )
        return web.json_response({"description": "success", "data": None})

    async def go():
        app = web.Application()
        app.router.add_get("/v2/latest-vehicle-status", status)
        server = TestServer(app)
        await server.start_server()
        try:
            units = await vitalityeld.fetch_units(
                "company-key", OLD, str(server.make_url("")), brand=brand
            )
            return units, calls
        finally:
            await server.close()
    return run(go())


def test_plus_key_used_when_old_key_is_forbidden():
    units, calls = _fetch("forbidden")
    assert vitalityeld.lookup(units, "055") is not None
    assert calls == [OLD, PLUS]


def test_plus_key_used_when_old_key_sees_an_empty_fleet():
    units, _ = _fetch("empty")
    assert vitalityeld.lookup(units, "055") is not None


def test_working_key_is_remembered():
    _fetch("forbidden")
    _, calls = _fetch("forbidden")
    assert calls == [PLUS]  # no wasted request with the old key


def test_zero_never_falls_back():
    with pytest.raises(DriveHOSAuthError):
        _fetch("forbidden", brand="Zero")


def test_both_keys_forbidden_still_raises(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PLUS_PROVIDER_KEY", "other-plus")
    with pytest.raises(DriveHOSAuthError):
        _fetch("forbidden")


# ── Vitality Pro ─────────────────────────────────────────────────────────────

def _fetch_keys(answers, brand="Vitality"):
    """answers: {provider key: 'ok' | 'forbidden' | 'empty'}; others forbidden."""
    calls = []

    async def status(request):
        key = request.headers["X-API-Provider-Key"]
        calls.append(key)
        answer = answers.get(key, "forbidden")
        if answer == "ok":
            return web.json_response({"description": "success", "data": UNITS})
        if answer == "forbidden":
            return web.json_response(
                {"status_code": 403, "description": "Unauthorized", "data": None},
                status=403,
            )
        return web.json_response({"description": "success", "data": None})

    async def go():
        app = web.Application()
        app.router.add_get("/v2/latest-vehicle-status", status)
        server = TestServer(app)
        await server.start_server()
        try:
            units = await vitalityeld.fetch_units(
                "company-key", OLD, str(server.make_url("")), brand=brand
            )
            return units, calls
        finally:
            await server.close()
    return run(go())


@pytest.mark.parametrize("old, plus", [("forbidden", "forbidden"),
                                       ("empty", "forbidden"),
                                       ("forbidden", "empty")])
def test_pro_key_tried_after_old_and_plus_fail(monkeypatch, old, plus):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    units, calls = _fetch_keys({OLD: old, PLUS: plus, PRO: "ok"})
    assert vitalityeld.lookup(units, "055") is not None
    assert calls == [OLD, PLUS, PRO]
    assert vitalityeld._provider_used["company-key"] == PRO


def test_remembered_pro_key_is_tried_first(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    answers = {OLD: "forbidden", PLUS: "forbidden", PRO: "ok"}
    _fetch_keys(answers)
    units, calls = _fetch_keys(answers)
    assert vitalityeld.lookup(units, "055") is not None
    assert calls == [PRO]


def test_pro_unset_keeps_old_behaviour():
    units, calls = _fetch_keys({OLD: "forbidden", PLUS: "ok", PRO: "ok"})
    assert vitalityeld.lookup(units, "055") is not None
    assert calls == [OLD, PLUS]
    with pytest.raises(DriveHOSAuthError):
        _fetch_keys({OLD: "forbidden", PLUS: "forbidden", PRO: "ok"})


def test_all_three_keys_forbidden_still_raises(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    with pytest.raises(DriveHOSAuthError):
        _fetch_keys({})


def test_zero_never_tries_pro(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    with pytest.raises(DriveHOSAuthError):
        _fetch_keys({PRO: "ok"}, brand="Zero")


def test_provider_key_order(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    keys = vitalityeld.vitality_provider_keys
    assert keys(OLD, "ck") == [OLD, PLUS, PRO]
    assert keys(OLD, "ck", brand="Zero") == [OLD]
    vitalityeld._provider_used["ck"] = PRO
    assert keys(OLD, "ck") == [PRO, OLD, PLUS]
    assert keys(OLD, "ck", known=PLUS) == [PLUS, OLD, PRO]
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PLUS)  # duplicate
    assert keys(OLD, "other") == [OLD, PLUS]


def test_provider_name_and_keys_for_pro(monkeypatch):
    monkeypatch.setattr(config, "VITALITY_PRO_PROVIDER_KEY", PRO)
    feed = facts.Feed(None, "Vitality", "ck-pro", OLD, "http://drivehos.invalid")
    assert feed.provider_name() == "vitality"
    assert feed.provider_name(PLUS) == "vitality_plus"
    assert feed.provider_name(PRO) == "vitality_pro"
    vitalityeld._provider_used["ck-pro"] = PRO
    assert feed.provider_name() == "vitality_pro"
    assert feed.provider_keys() == [PRO, OLD, PLUS]
    zero = facts.Feed(None, "Zero", "ck-pro", OLD, "http://drivehos.invalid")
    assert zero.provider_name(PRO) == "zero"
