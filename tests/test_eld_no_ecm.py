"""A Vitality/Zero ELD that is alive and in motion (fresh report, speed matching
the movement provider) but whose odometer is frozen while the truck really
travels has lost its ECM: the driver log shows "On Duty 0 mi". It is alerted as
a disconnection (kind "eld_no_ecm") after ELD_NO_ECM_MINUTES frozen and
ELD_NO_ECM_MIN_MILES of real movement."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from data import config
from tests.conftest import run
from utils.eld import gomotive, observer, poller, store, tracker, vitalityeld

NOW = datetime(2026, 11, 9, 12, 0, 0)
VIN = "1FUJHHDR9VLXM4960"
OTHER_VIN = "3AKJHHFG6RSUW2684"
FROZEN = 651671.0


def _clear():
    for state in (observer._odometer, observer._flagged, observer._strong,
                  observer._offline, observer._ecm, observer._ecm_frozen):
        state.clear()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    _clear()
    monkeypatch.setattr(config, "ELD_NO_ECM_MINUTES", 20)
    monkeypatch.setattr(config, "ELD_NO_ECM_MIN_MILES", 5.0)
    monkeypatch.setattr(config, "NO_DATA_MIN_SPEED", 25.0)
    yield
    _clear()


def _truck(minutes=0, speed=60.0, vin=VIN, gm_odo=None, with_odometer=True):
    """The movement-provider reading ``minutes`` into the drive: the truck covers
    ~0.0145 deg of longitude (~0.75 mi at this latitude) per minute."""
    t = SimpleNamespace(
        unit_number="498465", vin=vin, speed=speed, provider="gomotive",
        latitude=39.75, longitude=-94.17 + 0.0145 * minutes, vehicle_id=77,
    )
    t.coordinates_label = f"{t.latitude}, {t.longitude}"
    if with_odometer:
        t.odometer = gm_odo
    return t


def _eld(age=5, vin=VIN, status="IN_MOTION", speed=60.0, odometer=FROZEN, now=NOW):
    return vitalityeld.VitalityVehicle(
        unit_number="498465", vin=vin,
        last_report_time=now - timedelta(seconds=age),
        latitude=39.70, longitude=-94.10, driver="Driver",
        speed=speed, status=status, odometer=odometer,
    )


def _observe(truck, eld, minutes, **kwargs):
    return observer.observe(
        1, "KINGS", [truck], vitality_lookup={"498465": eld},
        threshold_seconds=600, now=NOW + timedelta(minutes=minutes), **kwargs,
    )


def _no_ecm(found):
    return [c for c in found if c.kind == "eld_no_ecm"]


def _drive(minutes, *, step=5, truck=None, eld=None, gm_start=None, **kwargs):
    """Poll every ``step`` minutes up to ``minutes``; return the last result."""
    found = []
    for m in range(0, minutes + 1, step):
        t = truck(m) if callable(truck) else _truck(
            m, gm_odo=None if gm_start is None else gm_start + 0.75 * m)
        found = _observe(t, eld(m) if callable(eld) else (eld or _eld(now=NOW + timedelta(minutes=m))),
                         m, **kwargs)
    return found


# --- observer -----------------------------------------------------------------

def test_not_enough_minutes_is_not_a_candidate():
    assert _no_ecm(_drive(15)) == []


def test_enough_minutes_and_movement_fires():
    found = _no_ecm(_drive(20))
    assert len(found) == 1
    c = found[0]
    assert c.unit_number == "498465" and c.eld_provider == "vitality"
    assert observer.frozen_odometer(1, "498465") == FROZEN


def test_gomotive_odometer_delta_counts_as_movement():
    # No GPS progress at all (a truck circling its yard on the GPS), but the
    # GoMotive odometer grew 15 mi.
    def truck(m):
        return _truck(0, gm_odo=652000.0 + 0.75 * m)

    assert len(_no_ecm(_drive(20, truck=truck))) == 1


def test_gomotive_odometer_alone_is_enough_without_gps_displacement():
    def truck(m):
        t = _truck(0, gm_odo=652000.0 + 0.75 * m)
        t.latitude = t.longitude = None
        return t

    assert len(_no_ecm(_drive(20, truck=truck))) == 1


def test_no_real_movement_does_not_fire():
    # Frozen for an hour, speed reads 60, but the truck sits on the same spot
    # (GPS jitter only) and the GoMotive odometer barely moves.
    def truck(m):
        t = _truck(0, gm_odo=652000.0 + 0.01 * m)
        t.longitude += 0.0001 * (m % 10)
        return t

    assert _no_ecm(_drive(60, truck=truck)) == []


def test_no_movement_without_odometer_support_does_not_fire():
    # Samsara-like vehicle (no odometer attribute) standing still.
    def truck(m):
        return _truck(0, with_odometer=False)

    assert _no_ecm(_drive(60, truck=truck)) == []


def test_samsara_like_vehicle_uses_gps_displacement():
    def truck(m):
        return _truck(m, with_odometer=False)

    assert len(_no_ecm(_drive(20, truck=truck))) == 1


def test_speed_below_minimum_does_not_fire():
    def truck(m):
        return _truck(m, speed=24.0)

    assert _no_ecm(_drive(40, truck=truck)) == []


@pytest.mark.parametrize("odometer", [0.0, 1.0])
def test_bogus_constant_odometer_does_not_fire(odometer):
    def eld(m):
        return _eld(odometer=odometer, now=NOW + timedelta(minutes=m))

    assert _no_ecm(_drive(40, eld=eld, truck=lambda m: _truck(m))) == []


def test_missing_odometer_does_not_fire():
    def eld(m):
        return _eld(odometer=None, now=NOW + timedelta(minutes=m))

    assert _no_ecm(_drive(40, eld=eld, truck=lambda m: _truck(m))) == []


def test_vin_conflict_is_skipped():
    def eld(m):
        return _eld(vin=OTHER_VIN, now=NOW + timedelta(minutes=m))

    assert _no_ecm(_drive(40, eld=eld, truck=lambda m: _truck(m))) == []


def test_odometer_change_resets_the_window():
    # Frozen 15 min, then the odometer ticks: the 20-minute clock starts over.
    for m in range(0, 16, 5):
        _observe(_truck(m), _eld(now=NOW + timedelta(minutes=m)), m)
    _observe(_truck(20), _eld(odometer=FROZEN + 12, now=NOW + timedelta(minutes=20)), 20)
    for m in (25, 30, 35):
        found = _observe(_truck(m), _eld(odometer=FROZEN + 12,
                                         now=NOW + timedelta(minutes=m)), m)
        assert _no_ecm(found) == []
    found = _observe(_truck(40), _eld(odometer=FROZEN + 12,
                                      now=NOW + timedelta(minutes=40)), 40)
    assert len(_no_ecm(found)) == 1


def test_a_gap_longer_than_the_odometer_gap_resets_the_window():
    for m in (0, 5, 10):
        _observe(_truck(m), _eld(now=NOW + timedelta(minutes=m)), m)
    # Not seen moving for 20 min, then back: history starts over.
    assert _no_ecm(_observe(_truck(30), _eld(now=NOW + timedelta(minutes=30)), 30)) == []
    assert _no_ecm(_observe(_truck(35), _eld(now=NOW + timedelta(minutes=35)), 35)) == []


def test_stale_record_is_left_to_the_detector():
    def eld(m):
        return _eld(age=1200, now=NOW + timedelta(minutes=m))

    assert _no_ecm(_drive(40, eld=eld, truck=lambda m: _truck(m))) == []


@pytest.mark.parametrize("status,speed", [("STATIONARY", 0.0), ("OFFLINE", 0.0),
                                          ("STATIONARY", 30.0)])
def test_stationary_or_offline_record_is_not_an_ecm_candidate(status, speed):
    def eld(m):
        return _eld(status=status, speed=speed, now=NOW + timedelta(minutes=m))

    assert _no_ecm(_drive(40, eld=eld, truck=lambda m: _truck(m))) == []


def test_in_motion_by_speed_alone_counts():
    def eld(m):
        return _eld(status="UNKNOWN", speed=55.0, now=NOW + timedelta(minutes=m))

    assert len(_no_ecm(_drive(20, eld=eld, truck=lambda m: _truck(m)))) == 1


def test_fresh_quantum_record_vetoes_the_candidate():
    found = []
    for m in range(0, 41, 5):
        q = SimpleNamespace(vin=VIN, last_report_time=NOW + timedelta(minutes=m, seconds=-30))
        found = _observe(_truck(m), _eld(now=NOW + timedelta(minutes=m)), m,
                         quantum_lookup={"498465": q})
    assert _no_ecm(found) == []


def test_candidate_is_reported_every_poll_while_it_holds():
    _drive(20)
    found = _no_ecm(_observe(_truck(25), _eld(now=NOW + timedelta(minutes=25)), 25))
    assert len(found) == 1 and found[0].cycles >= 2


# --- poller -------------------------------------------------------------------

def _company():
    return SimpleNamespace(
        id=1, name="KINGS ROAD", alert_chat_id=-100, has_eld=True,
        gomotive_token="gm", samsara_token=None, quantum_token=None,
        evo_configured=False, vitality_configured=True,
        vitality_company_key="vk", zero_configured=False,
    )


def _poll(monkeypatch, bot, *, polls=2, eld_status="IN_MOTION"):
    # With no minimum window / distance one poll is enough for the observer.
    monkeypatch.setattr(config, "ELD_NO_ECM_MINUTES", 0)
    monkeypatch.setattr(config, "ELD_NO_ECM_MIN_MILES", 0.0)

    async def moving(*args, **kwargs):
        return {"498465": _truck()}

    async def units(*args, **kwargs):
        return {"498465": _eld(status=eld_status, now=datetime.utcnow())}

    monkeypatch.setattr(gomotive, "fetch_moving_vehicles", moving)
    monkeypatch.setattr(vitalityeld, "fetch_units", units)
    for _ in range(polls):
        run(poller.poll_once(bot, _company()))


def test_flag_off_opens_nothing(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", False)
    _poll(monkeypatch, bot, polls=3)
    assert run(db.get_active_events(1)) == []
    assert bot.sent == []


def test_flag_on_opens_one_disconnection_alert(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", True)
    monkeypatch.setattr(config, "NO_DATA_ALERTS", False)
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", False)
    _poll(monkeypatch, bot, polls=4)
    events = run(db.get_active_events(1))
    assert len(events) == 1 and events[0].is_eld_no_ecm
    assert events[0].kind == "eld_no_ecm"
    assert len(bot.sent) == 1 and "DISCONNECTION" in bot.sent[0][1]


def test_other_switches_do_not_enable_it(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", False)
    monkeypatch.setattr(config, "NO_DATA_ALERTS", True)
    monkeypatch.setattr(config, "ELD_OFFLINE_ALERTS", True)
    _poll(monkeypatch, bot, polls=3)
    assert run(db.get_active_events(1)) == []


def test_no_ecm_event_next_to_a_stale_disconnect(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", True)
    run(db.open_event(company_id=1, unit_number="498465", vin=VIN, driver=None,
                      eld_disconnect_time=None, speed=60.0, location="x"))
    _poll(monkeypatch, bot, polls=3)
    events = run(db.get_active_events(1))
    assert len(events) == 1 and events[0].kind is None
    assert bot.sent == []


@pytest.mark.parametrize("kind", ["no_data", "eld_offline"])
def test_open_observer_event_is_refreshed_not_duplicated(db, bot, monkeypatch, kind):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", True)
    run(db.open_event(company_id=1, unit_number="498465", vin=VIN, driver=None,
                      eld_disconnect_time=None, speed=10.0, location="x",
                      kind=kind))
    _poll(monkeypatch, bot, polls=3)
    events = run(db.get_active_events(1))
    assert len(events) == 1 and events[0].kind == kind
    assert bot.sent == []


def test_second_poll_does_not_alert_again(db, bot, monkeypatch):
    monkeypatch.setattr(config, "ELD_NO_ECM_ALERTS", True)
    _poll(monkeypatch, bot, polls=1)
    assert len(bot.sent) == 1
    run(poller.poll_once(bot, _company()))
    assert len(bot.sent) == 1
    assert len(run(db.get_active_events(1))) == 1


# --- store --------------------------------------------------------------------

def test_store_property():
    assert store.AnomalyEvent.is_eld_no_ecm.fget(SimpleNamespace(kind="eld_no_ecm"))
    assert not store.AnomalyEvent.is_eld_no_ecm.fget(SimpleNamespace(kind="no_data"))
    assert not store.AnomalyEvent.is_eld_no_ecm.fget(SimpleNamespace(kind=None))


# --- tracker ------------------------------------------------------------------

def _event(kind="eld_no_ecm"):
    return SimpleNamespace(company_id=1, unit_number="498465",
                           is_no_data=kind == "no_data",
                           is_eld_offline=kind == "eld_offline",
                           is_eld_no_ecm=kind == "eld_no_ecm")


def _back(rec, now=NOW):
    return tracker._eld_back(_event(), [rec], [rec], now)


def test_ecm_event_stays_open_while_the_odometer_is_frozen():
    observer.remember_frozen_odometer(1, "498465", FROZEN)
    assert not _back(_eld())
    assert not _back(_eld(status="STATIONARY", speed=0.0))


def test_ecm_event_resolves_when_the_odometer_changes():
    observer.remember_frozen_odometer(1, "498465", FROZEN)
    assert _back(_eld(odometer=FROZEN + 3.0))
    assert observer.frozen_odometer(1, "498465") is None


def test_ecm_event_not_resolved_by_a_stale_or_offline_record():
    observer.remember_frozen_odometer(1, "498465", FROZEN)
    assert not _back(_eld(age=1200, odometer=FROZEN + 9.0))
    assert not _back(_eld(status="OFFLINE", speed=0.0, odometer=FROZEN + 9.0))
    assert observer.frozen_odometer(1, "498465") == FROZEN


def test_ecm_event_not_resolved_by_a_fresh_quantum_record():
    observer.remember_frozen_odometer(1, "498465", FROZEN)
    quantum = SimpleNamespace(vin=VIN, last_report_time=NOW - timedelta(seconds=30))
    assert not tracker._eld_back(_event(), [quantum, _eld()], [_eld()], NOW)


def test_ecm_event_after_a_restart_takes_the_first_odometer_as_baseline():
    assert not _back(_eld())  # baseline learned, nothing to compare yet
    assert observer.frozen_odometer(1, "498465") == FROZEN
    assert not _back(_eld())
    assert _back(_eld(odometer=FROZEN + 1.0))


def test_track_once_keeps_then_resolves_an_ecm_event(db, bot, monkeypatch):
    run(db.open_event(company_id=1, unit_number="498465", vin=VIN, driver=None,
                      eld_disconnect_time=None, speed=60.0, location="x",
                      motive_vehicle_id="77", provider="gomotive",
                      eld_provider="vitality", kind="eld_no_ecm"))
    observer.remember_frozen_odometer(1, "498465", FROZEN)
    odometer = {"value": FROZEN}

    async def by_ids(*args, **kwargs):
        return {}

    async def units(*args, **kwargs):
        return {"498465": _eld(odometer=odometer["value"], now=datetime.utcnow())}

    monkeypatch.setattr(gomotive, "fetch_by_ids", by_ids)
    monkeypatch.setattr(vitalityeld, "fetch_units", units)
    run(tracker.track_once(bot, _company()))
    assert len(run(db.get_active_events(1))) == 1
    odometer["value"] = FROZEN + 4.0
    run(tracker.track_once(bot, _company()))
    assert run(db.get_active_events(1)) == []
    assert any("RECONNECTED" in text for _, text in bot.sent)


# --- GoMotive parser ----------------------------------------------------------

def _record(loc):
    return {"vehicle": {"id": 77, "number": "498465", "vin": VIN,
                        "current_location": {"lat": 39.7, "lon": -94.1,
                                             "speed": 61.0, **loc}}}


def test_parser_reads_odometer_and_engine_hours():
    v = gomotive._parse_vehicle(_record({"odometer": 652180.4, "engine_hours": 9120.5}),
                                "v1")
    assert v.odometer == 652180.4 and v.engine_hours == 9120.5


def test_parser_falls_back_to_true_odometer_and_tolerates_junk():
    v = gomotive._parse_vehicle(_record({"odometer": None, "true_odometer": "652001.5",
                                         "engine_hours": "n/a"}), "v1")
    assert v.odometer == 652001.5 and v.engine_hours is None


def test_parser_without_the_fields_gives_none():
    v = gomotive._parse_vehicle(_record({}), "v1")
    assert v.odometer is None and v.engine_hours is None


def test_v3_vehicle_inherits_the_v1_odometer(monkeypatch):
    v1 = gomotive._parse_vehicle(_record({"odometer": 652180.0, "engine_hours": 9.0}), "v1")
    rec3 = _record({"kph": 100.0})
    rec3["vehicle"]["current_location"].pop("speed")
    v3 = gomotive._parse_vehicle(rec3, "v3")
    assert v3.odometer is None

    async def fetch_version(version, token, base_url):
        return {"498465": v1} if version == "v1" else {"498465": v3}

    monkeypatch.setattr(gomotive, "_fetch_version", fetch_version)
    out = run(gomotive.fetch_moving_vehicles("t", "http://x"))
    assert out["498465"].source == "v3" and out["498465"].odometer == 652180.0
    assert out["498465"].engine_hours == 9.0
