"""Background loop: poll both APIs, detect anomalies, alert, and track state."""

import asyncio
import logging

from aiogram import Bot

from data import config
from . import evoeld, gomotive, observer, quantumeld, samsara, store, vitalityeld
from .detector import find_anomalies, vins_conflict
from .quantumeld import quantum_key
from .formatting import format_alert

logger = logging.getLogger(__name__)


async def _send_alert(
    bot: Bot, company: store.Company, event: store.AnomalyEvent
) -> None:
    if not company.alert_chat_id:
        logger.warning("Company %s has no alert chat; cannot send alert for %s",
                       company.name, event.unit_number)
        return
    try:
        await bot.send_message(
            company.alert_chat_id, format_alert(event, company_name=company.name)
        )
    except Exception:
        logger.exception("Failed to send alert for vehicle %s", event.unit_number)


async def _handle_no_data(
    bot: Bot, company: store.Company, item: observer.NoDataAnomaly
) -> None:
    """Open (or refresh) the "ELD not recording movement" / "ELD offline" /
    "ELD not receiving ECM data" event (``item.kind``) for a unit the observer has
    held in that state long enough. One event per unit, like the stale-ELD
    anomalies, and never alongside one of them: an open event of any observer
    kind is refreshed, whichever kind it is."""
    mv, rec = item.movement, item.eld
    location = mv.coordinates_label
    existing = await store.get_active_event(company.id, item.unit_number)
    if existing:
        if not (existing.is_no_data or existing.is_eld_offline
                or existing.is_eld_no_ecm):
            return  # a disconnected-ELD anomaly is already open for this unit
        if existing.stopped_at is None:
            await store.touch_event(existing.id, speed=mv.speed, location=location,
                                    lat=mv.latitude, lon=mv.longitude)
            return
        # Paused (the unit had stopped) but moving without ELD data again: close
        # the paused span at its stop time and open a new one.
        await store.resolve_event(existing.id, at=existing.stopped_at)
        logger.info("Poll[%s]: %s rolling again, ELD still not recording — "
                    "closed paused span, new event.", company.name, item.unit_number)
    event = await store.open_event(
        company_id=company.id,
        unit_number=item.unit_number,
        vin=rec.vin,
        driver=rec.driver,
        eld_disconnect_time=None,
        speed=mv.speed,
        location=location,
        motive_vehicle_id=str(mv.vehicle_id) if mv.vehicle_id is not None else None,
        lat=mv.latitude,
        lon=mv.longitude,
        provider=mv.provider,
        eld_provider=item.eld_provider,
        kind=item.kind,
    )
    what = {"eld_offline": "OFFLINE while moving",
            "eld_no_ecm": "not receiving ECM data (odometer frozen)"}.get(
        item.kind, "not recording movement")
    logger.warning("Poll[%s]: %s ELD (%s) %s for %d polls — alerting.",
                   company.name, item.unit_number, item.eld_provider,
                   what, item.cycles)
    await _send_alert(bot, company, event)


async def poll_once(bot: Bot, company: store.Company) -> None:
    if not company.has_eld:
        logger.warning("Company %s has no ELD-side credentials (Quantum, EVO, "
                       "Vitality or Zero); skipping poll cycle.", company.name)
        return

    if not company.gomotive_token and not company.samsara_token:
        logger.warning("Company %s has no movement-provider token (GoMotive or "
                       "Samsara); skipping poll cycle.", company.name)
        return

    quantum_base_url = config.QUANTUM_BASE_URL

    # 1. Ask the company's movement provider(s) which vehicles are moving right
    #    now. A company may run GoMotive, Samsara, or both (mixed fleet) — each
    #    vehicle object carries .provider so the tracker re-queries the right
    #    API later. (Base URLs are constants in config; only tokens are
    #    per-company.)
    #
    #    ``moving`` is a LIST, not a unit-keyed dict, because two providers can
    #    report DIFFERENT trucks under the same unit number (a real case in the
    #    707 mixed fleet). _add keeps GoMotive's truck when both feeds report the
    #    SAME truck under a unit number (dual-device, matching/again-missing VIN),
    #    but keeps BOTH when their VINs clearly differ so detection can compare
    #    each against Quantum and flag only the right one.
    moving: list = []
    seen: dict = {}  # unit_number -> list of vehicles already kept for it

    def _add(v) -> None:
        kept = seen.setdefault(v.unit_number, [])
        # Drop a same-unit vehicle only when it's NOT a clear VIN conflict with
        # one we already kept (i.e. same truck, or VIN unknown on either side) —
        # preserving "GoMotive wins duplicates" for dual-device trucks.
        if any(not vins_conflict(e.vin, v.vin) for e in kept):
            return
        kept.append(v)
        moving.append(v)

    if company.gomotive_token:
        for v in (await gomotive.fetch_moving_vehicles(
            company.gomotive_token,
            config.GOMOTIVE_BASE_URL,
            threshold_mph=config.MOVING_SPEED_THRESHOLD,
            # Required: GoMotive keeps a powered-off gateway frozen at its last
            # speed, so without this a truck whose device died days ago is a
            # permanent false anomaly (e.g. unit 1264, powered off 6 days).
            freshness_seconds=config.GOMOTIVE_GPS_FRESHNESS,
        )).values():
            _add(v)
    if company.samsara_token:
        samsara_moving = await samsara.fetch_moving_vehicles(
            company.samsara_token,
            config.SAMSARA_BASE_URL,
            threshold_mph=config.MOVING_SPEED_THRESHOLD,
            # Required: Samsara's snapshot keeps dead gateways frozen at their
            # last speed, so without this every one of them is a false anomaly.
            freshness_seconds=config.SAMSARA_GPS_FRESHNESS,
        )
        # The stats feed carries no VIN, so look the moving units' VINs up
        # separately and stamp them on — detection compares VIN against Quantum
        # (and GoMotive) to tell two trucks that share a unit number apart.
        vins = await samsara.fetch_vins(
            [v.vehicle_id for v in samsara_moving.values() if v.vehicle_id],
            company.samsara_token,
            config.SAMSARA_BASE_URL,
        )
        for v in samsara_moving.values():
            if v.vehicle_id and v.vehicle_id in vins:
                v.vin = vins[v.vehicle_id]
        for v in samsara_moving.values():
            _add(v)
    if not moving:
        logger.info("Poll[%s]: no moving vehicles on the movement provider(s).",
                    company.name)
        return

    # Units an admin muted with /ignoreunit — a known false anomaly, typically a
    # truck whose Motive device was physically moved into another truck: the old
    # number keeps "moving" while that truck's own ELD is legitimately offline.
    # Dropped before detection, so no event opens and no alert goes out.
    ignored = await store.ignored_unit_keys(company.id)
    if ignored:
        skipped = sorted({v.unit_number for v in moving
                          if store.ignore_key(v.unit_number) in ignored})
        if skipped:
            moving = [v for v in moving
                      if store.ignore_key(v.unit_number) not in ignored]
            logger.info("Poll[%s]: %d moving unit(s) on the ignore list "
                        "(skipped): %s", company.name, len(skipped), skipped)
        if not moving:
            logger.info("Poll[%s]: every moving vehicle is on the ignore list.",
                        company.name)
            return

    # 2. Look those vehicles up on the ELD side by unit number to read their
    #    last report time (a stale report => ELD disconnected/offline). Dedupe
    #    the unit numbers — two trucks can share one, but each system holds a
    #    single record per number. A company may run any mix of Quantum, EVO
    #    and Vitality; detection flags a unit only when every system that knows
    #    it is stale.
    unit_numbers = list({v.unit_number for v in moving})
    quantum_lookup = (
        await quantumeld.fetch_vehicles(
            unit_numbers, company.quantum_token, quantum_base_url
        )
        if company.quantum_token else {}
    )
    evo_lookup: dict = {}
    if company.evo_configured:
        try:
            # One call returns the whole EVO fleet; match the moving units by
            # the same normalized key used for Quantum lookups.
            snapshot = await evoeld.fetch_units(
                company.evo_api_key, company.evo_provider_token,
                company.evo_usdot, config.EVO_BASE_URL,
            )
            evo_lookup = {u: snapshot.get(quantum_key(u)) for u in unit_numbers}
        except Exception:
            # Degrade to Quantum-only for this cycle rather than aborting the
            # company's poll; for an EVO-only company this yields "not in ELD"
            # for every unit (no false anomalies, loudly logged).
            logger.exception(
                "Poll[%s]: EVO fetch failed — units treated as not in EVO "
                "this cycle.", company.name,
            )

    vitality_lookup: dict = {}
    if company.vitality_configured:
        try:
            # Whole fleet in one paginated call, like EVO.
            snapshot = await vitalityeld.fetch_units(
                company.vitality_company_key, config.VITALITY_PROVIDER_KEY,
                config.VITALITY_BASE_URL,
            )
            vitality_lookup = {
                u: vitalityeld.lookup(snapshot, u) for u in unit_numbers
            }
        except Exception:
            # Same stance as EVO: degrade this cycle, no false anomalies.
            logger.exception(
                "Poll[%s]: Vitality fetch failed — units treated as not in "
                "Vitality this cycle.", company.name,
            )

    zero_lookup: dict = {}
    if company.zero_configured:
        try:
            # Zero ELD is on the same DriveHOS API as Vitality.
            snapshot = await vitalityeld.fetch_units(
                company.zero_company_key, config.ZERO_PROVIDER_KEY,
                config.ZERO_BASE_URL, brand="Zero",
            )
            zero_lookup = {
                u: vitalityeld.lookup(snapshot, u) for u in unit_numbers
            }
        except Exception:
            logger.exception(
                "Poll[%s]: Zero fetch failed — units treated as not in Zero "
                "this cycle.", company.name,
            )

    anomalies = find_anomalies(
        moving, quantum_lookup, evo_lookup=evo_lookup,
        vitality_lookup=vitality_lookup, zero_lookup=zero_lookup,
        threshold_seconds=config.ELD_STALE_THRESHOLD,
        location_tolerance_miles=config.ELD_LOCATION_MATCH_MI,
    )
    # Log units whose Vitality/Zero record is fresh yet disagrees with the
    # movement provider — an ELD that pings its position but records no engine
    # data. The strong case (ELD stationary, truck clearly driving, held for
    # several polls) also comes back as an alert candidate.
    no_data: list = []
    try:
        no_data = observer.observe(
            company.id, company.name, moving,
            vitality_lookup=vitality_lookup, zero_lookup=zero_lookup,
            quantum_lookup=quantum_lookup, evo_lookup=evo_lookup,
            threshold_seconds=config.ELD_STALE_THRESHOLD,
        )
    except Exception:
        logger.exception("Poll[%s]: ELD mismatch observer failed.", company.name)
    # Units a provider reports moving but no ELD system has a record for.
    # Normally these are units outside our Quantum/EVO/Vitality/Zero accounts and
    # are safely ignored; log them so a real fleet vehicle that ever lands here
    # (i.e. a disconnection we'd otherwise miss) is visible.
    not_in_eld = [
        u for u in unit_numbers
        if quantum_lookup.get(u) is None and evo_lookup.get(u) is None
        and vitality_lookup.get(u) is None and zero_lookup.get(u) is None
    ]
    found_in_eld = len(unit_numbers) - len(not_in_eld)
    logger.info(
        "Poll[%s]: %d moving, %d found on the ELD side, %d anomalies",
        company.name, len(moving), found_in_eld, len(anomalies),
    )
    if not_in_eld:
        logger.info("Poll[%s]: %d moving units in no ELD system (skipped): %s",
                    company.name, len(not_in_eld), not_in_eld)

    for anomaly in anomalies:
        q, gm = anomaly.eld, anomaly.movement
        # The provider's current coordinates = where the truck actually is right now.
        location = gm.coordinates_label
        existing = await store.get_active_event(company.id, anomaly.unit_number)
        if existing and existing.stopped_at is None:
            # Ongoing moving event — update readings, do NOT re-alert (de-dup).
            await store.touch_event(existing.id, speed=gm.speed, location=location,
                                    lat=gm.latitude, lon=gm.longitude)
            continue
        if existing:
            # The unit had stopped (anomaly paused) but is moving again: close
            # that span at the stop time and open a fresh anomaly below — a new
            # moving span is a new anomaly.
            await store.resolve_event(existing.id, at=existing.stopped_at)
            logger.info("Poll[%s]: %s rolling again — closed paused span, new anomaly.",
                        company.name, anomaly.unit_number)
        disconnect_time = (
            q.last_report_time.isoformat() if q.last_report_time else None
        )
        event = await store.open_event(
            company_id=company.id,
            unit_number=anomaly.unit_number,
            vin=q.vin,
            driver=q.driver,
            eld_disconnect_time=disconnect_time,
            speed=gm.speed,
            location=location,
            motive_vehicle_id=str(gm.vehicle_id) if gm.vehicle_id is not None else None,
            lat=gm.latitude,
            lon=gm.longitude,
            provider=gm.provider,
            eld_provider=anomaly.eld_provider,
        )
        await _send_alert(bot, company, event)

    # The observer cases have their own switches: "ELD stationary while
    # driving" (NO_DATA_ALERTS), "ELD status OFFLINE while its report is fresh"
    # (ELD_OFFLINE_ALERTS) and "ELD alive but odometer frozen while the truck
    # travels" (ELD_NO_ECM_ALERTS).
    enabled = {"no_data": config.NO_DATA_ALERTS,
               "eld_offline": config.ELD_OFFLINE_ALERTS,
               "eld_no_ecm": config.ELD_NO_ECM_ALERTS}
    for item in no_data:
        if not enabled.get(item.kind):
            continue
        try:
            await _handle_no_data(bot, company, item)
        except Exception:
            logger.exception("Poll[%s]: %s event failed for %s.",
                             company.name, item.kind, item.unit_number)

    # NOTE: the reconnect all-clear is NOT done here — the 2-min tracker owns it
    # (and pauses an event when the truck stops). This loop opens events: a brand
    # new anomaly, or a fresh one when a previously-stopped (paused) unit rolls
    # again — it closes the paused span at its stop time, then opens the new one.
    # A new moving span = a new anomaly.


# Re-log a still-failing identical error only once every N cycles, so a
# persistent condition (e.g. Quantum token not yet authorized) doesn't spam
# the log every poll while staying visible enough not to be forgotten.
_REPEAT_REMINDER_EVERY = 12  # at 5-min polls, ~once per hour


async def run_poller(bot: Bot) -> None:
    await store.init_db()
    logger.info("ELD anomaly poller started (interval=%ds).", config.POLL_INTERVAL)
    # Repeat-error suppression is kept per company so one fleet's persistent API
    # failure doesn't mask or reset another's.
    last_error: dict[int, str] = {}
    repeat_count: dict[int, int] = {}
    while True:
        for company in await store.active_companies():
            try:
                await poll_once(bot, company)
                if company.id in last_error:
                    logger.info(
                        "ELD poll[%s] recovered after %d failed cycle(s).",
                        company.name, repeat_count.get(company.id, 0) + 1,
                    )
                    last_error.pop(company.id, None)
                    repeat_count.pop(company.id, None)
            except Exception as err:
                signature = f"{type(err).__name__}: {err}"
                if signature != last_error.get(company.id):
                    # New or changed error — log once with full traceback.
                    logger.exception("Error during ELD poll cycle for %s",
                                     company.name)
                    last_error[company.id], repeat_count[company.id] = signature, 0
                else:
                    # Same error as last cycle — suppress, occasional reminder.
                    repeat_count[company.id] += 1
                    if repeat_count[company.id] % _REPEAT_REMINDER_EVERY == 0:
                        logger.warning(
                            "ELD poll[%s] still failing (%d consecutive cycles): %s",
                            company.name, repeat_count[company.id] + 1, signature,
                        )
        await asyncio.sleep(config.POLL_INTERVAL)
