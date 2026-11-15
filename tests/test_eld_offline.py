"""A Vitality/Zero ELD whose own status says OFFLINE while its report is still
fresh, on a truck the movement provider shows driving, is alerted as a
disconnection (kind "eld_offline") once it holds for ELD_OFFLINE_CYCLES polls.
A stale OFFLINE record stays the detector's business."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from data import config
from tests.conftest import run
from utils.eld import gomotive, observer, poller, tracker, vitalityeld
from utils.eld.detector import find_anomalies

NOW = datetime(2026, 11, 9, 12, 0, 0)
VIN = "1FUJHHDR9VLXM4960"
OTHER_VIN = "3AKJHHFG6RSUW2684"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for state in (observer._odometer, observer._flagged, observer._strong,
                  observer._offline):
        state.clear()
    monkeypatch.setattr(config, "ELD_OFFLINE_CYCLES", 2)
    monkeypatch.setattr(config, "NO_DATA_ALERT_CYCLES", 2)
    monkeypatch.setattr(config, "NO_DATA_MIN_SPEED", 25.0)
    yield
    for state in (observer._odometer, observer._flagged, observer._strong,
                  observer._offline):
        state.clear()


def _truck(speed=60.0, vin=VIN):
    return SimpleNamespace(
        unit_number="212619", vin=vin, speed=speed, provider="gomotive",
        latitude=39.75, longitude=-94.17, vehicle_id=77,
        coordinates_label="39.75, -94.17",
    )


def _eld(status="OFFLINE", age=60, vin=VIN, speed=0.0, now=NOW):
    return vitalityeld.VitalityVehicle(
        unit_number="212619", vin=vin,
        last_report_time=now - timedelta(seconds=age),
        latitude=39.70, longitude=-94.10, driver="Driver",
        speed=speed, status=status, odometer=1000.0,
    )


def _observe(truck, eld, now=NOW):
    return observer.observe(
        1, "ACME", [truck], vitality_lookup={"212619": eld},
        threshold_seconds=600, now=now,
    )


def _offline(found):
    return [c for c in found if c.kind == "eld_offline"]


# --- observer -----------------------------------------------------------------

def test_offline_fresh_and_moving_for_n_polls_is_a_candidate():
    assert _offline(_observe(_truck(), _eld())) == []
    found = _offline(_observe(_truck(), _eld(), NOW + timedelta(minutes=5)))
    assert len(found) == 1
    assert found[0].cycles == 2 and found[0].eld_provider == "vitality"


def test_fewer_than_n_polls_is_not_a_candidate():
    assert _offline(_observe(_truck(), _eld())) == []
    # The ELD came back between polls: the count starts over.
    _observe(_truck(), _eld(status="IN_MOTION", speed=60.0), NOW + timedelta(minutes=5))
    assert _offline(_observe(_truck(), _eld(), NOW + timedelta(minutes=10))) == []


def test_slow_truck_is_not_a_candidate():
    for i in range(3):
        assert _offline(_observe(_truck(speed=15.0), _eld(),
                                 NOW + timedelta(minutes=5 * i))) == []


def test_stale_offline_record_is_left_to_the_detector():
    for i in range(3):
        assert _observe(_truck(), _eld(age=1200), NOW + timedelta(minutes=5 * i)) == []
    found = find_anomalies(
        [_truck()], {}, vitality_lookup={"212619": _eld(age=1200)},
        threshold_seconds=600, now=NOW,
    )
    assert len(found) == 1


@pytest.mark.parametrize("status,speed", [("IN_MOTION", 60.0), ("STATIONARY", 0.0)])
def test_online_status_is_not_an_offline_candidate(status, speed):
    for i in range(3):
        found = _observe(_truck(), _eld(status=status, speed=speed),
                         NOW + timedelta(minutes=5 * i))
        assert _offline(found) == []


def test_vin_conflict_is_skipped():
    for i in range(3):
        assert _observe(_truck(), _eld(vin=OTHER_VIN),
                        NOW + timedelta(minutes=5 * i)) == []


def test_fresh_quantum_record_vetoes_the_candidate():
    quantum = SimpleNamespace(vin=VIN, last_report_time=NOW - timedelta(seconds=30))
    for i in range(3):
        found = observer.observe(
            1, "ACME", [_truck()], vitality_lookup={"212619": _eld()},
            quantum_lookup={"212619": quantum}, threshold_seconds=600,
            now=NOW + timedelta(minutes=5 * i),
        )
        assert _offline(found) == []


# --- poller -------------------------------------------------------------------

def _company():
    return SimpleNamespace(
        id=1, name="ACME", alert_chat_id=-100, has_eld=True,
        gomotive_token="gm", samsara_token=None, quantum_token=None,
        evo_configured=False, vitality_configured=True,
        vitality_company_key="vk", zero_configured=False,
    )


def _poll_twice(monkeypatch, bot, *, eld_status="OFFLINE", polls=2):
    async def moving(*args, **kwargs):
        return {"212619": _truck()}

    async def units(*args, **kwargs):
        return {"212619": _eld(status=eld_status, now=datetime.utcnow())}

    monkeypatch.setattr(gomotive, "fetch_moving_vehicles", moving)
    monkeypatch.setattr(vitalityeld, "fetch_units", units)
    for _ in range(polls):
        run(poller.poll_once(bot, _company()))


def test_flag_off_opens_nothing(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", False)
    _poll_twice(monkeypatch, bot, polls=3)
    assert run(db.get_active_events(1)) == []
    assert bot.sent == []


def test_flag_on_opens_one_disconnection_alert(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", True)
    monkeypatch.setattr(config, "NO_DATA_ALERTS", False)
    _poll_twice(monkeypatch, bot, polls=4)
    events = run(db.get_active_events(1))
    assert len(events) == 1 and events[0].is_eld_offline
    assert len(bot.sent) == 1 and "DISCONNECTION" in bot.sent[0][1]


def test_no_offline_event_next_to_a_stale_disconnect(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", True)
    run(db.open_event(company_id=1, unit_number="212619", vin=VIN, driver=None,
                      eld_disconnect_time=None, speed=60.0, location="x"))
    _poll_twice(monkeypatch, bot, polls=3)
    events = run(db.get_active_events(1))
    assert len(events) == 1 and events[0].kind is None
    assert bot.sent == []


# --- tracker ------------------------------------------------------------------

def _event(kind):
    return SimpleNamespace(is_no_data=kind == "no_data",
                           is_eld_offline=kind == "eld_offline",
                           is_eld_no_ecm=kind == "eld_no_ecm")


def _back(kind, rec, now=NOW):
    return tracker._eld_back(_event(kind), [rec], [rec], now)


def test_offline_event_stays_open_while_offline_and_fresh():
    assert not _back("eld_offline", _eld(age=30))


def test_offline_event_stays_open_when_the_record_goes_stale():
    assert not _back("eld_offline", _eld(age=1200))
    assert not _back("eld_offline", _eld(status="IN_MOTION", age=1200))


@pytest.mark.parametrize("status,speed", [("IN_MOTION", 60.0), ("STATIONARY", 0.0)])
def test_offline_event_resolves_when_status_leaves_offline(status, speed):
    assert _back("eld_offline", _eld(status=status, speed=speed, age=30))


def test_offline_event_resolves_on_a_fresh_quantum_record():
    quantum = SimpleNamespace(vin=VIN, last_report_time=NOW - timedelta(seconds=30))
    e = _event("eld_offline")
    assert tracker._eld_back(e, [quantum, _eld()], [_eld()], NOW)


def test_stale_event_not_reconnected_by_a_fresh_offline_record(monkeypatch):
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", True)
    assert not _back(None, _eld(age=30))
    assert _back(None, _eld(status="IN_MOTION", speed=60.0, age=30))
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", False)
    assert _back(None, _eld(age=30))  # unchanged behaviour with the rule off


def test_track_once_keeps_then_resolves_an_offline_event(db, bot, monkeypatch):
    run(db.open_event(company_id=1, unit_number="212619", vin=VIN, driver=None,
                      eld_disconnect_time=None, speed=60.0, location="x",
                      motive_vehicle_id="77", provider="gomotive",
                      eld_provider="vitality", kind="eld_offline"))
    status = {"value": "OFFLINE"}

    async def by_ids(*args, **kwargs):
        return {}

    async def units(*args, **kwargs):
        return {"212619": _eld(status=status["value"], speed=0.0,
                               now=datetime.utcnow())}

    monkeypatch.setattr(gomotive, "fetch_by_ids", by_ids)
    monkeypatch.setattr(vitalityeld, "fetch_units", units)
    run(tracker.track_once(bot, _company()))
    assert len(run(db.get_active_events(1))) == 1
    status["value"] = "IN_MOTION"
    run(tracker.track_once(bot, _company()))
    assert run(db.get_active_events(1)) == []
    assert any("RECONNECTED" in text for _, text in bot.sent)
