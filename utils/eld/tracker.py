"""Fine-grained tracker for already-flagged (disconnected) units.

Runs on a faster cadence than the 5-min sweep (default every 2 min). An anomaly
counts only moving-while-disconnected time, so for each active anomaly it:
  1. checks the ELD side (Quantum, EVO, Vitality and/or Zero, whichever the
     company has) — if
     any VIN-plausible record reports fresh again, the device reconnected,
     so the anomaly is resolved (all-clear);
  2. re-queries the unit's movement provider (GoMotive or Samsara, whichever
     flagged it) by vehicle id (cheap, just the flagged units) and, by
     comparing the position to the previous check, decides whether the truck has
     stopped/pulled over — if so it announces the stop once and PAUSES the event
     (marks ``stopped_at``), because a stop ends the moving anomaly. The event is
     left open, not resolved, so a reconnect-while-parked still raises the
     all-clear; the poller reopens a fresh anomaly if the unit rolls again;
  3. while STILL MOVING and disconnected, re-notifies the group every
     REMINDER_INTERVAL with an "Ignore" button that mutes further reminders.

The reconnect all-clear lives here (not in the 5-min poller). A paused (stopped)
unit is otherwise idle here — only its reconnect is watched.
"""

import asyncio
import logging
from datetime import datetime

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from data import config
from . import evoeld, gomotive, observer, quantumeld, samsara, store, vitalityeld
from .detector import haversine_mi, vins_conflict
from .formatting import format_reconnected, format_reminder, format_stopped
from .quantumeld import quantum_key

logger = logging.getLogger(__name__)


def _reading_is_fresh(vehicle, provider: str) -> bool:
    """Whether a re-queried vehicle's reading is recent enough to still count as
    live movement. Dispatches to the provider's own freshness check/threshold so
    a powered-off gateway frozen at speed isn't treated as a moving truck."""
    if provider == "samsara":
        return samsara._is_fresh(vehicle, config.SAMSARA_GPS_FRESHNESS)
    return gomotive._is_fresh(vehicle, config.GOMOTIVE_GPS_FRESHNESS)


def _shows_movement(rec) -> bool:
    """A DriveHOS record that reports the truck moving (status feed)."""
    speed = getattr(rec, "speed", None)
    return getattr(rec, "status", None) == "IN_MOTION" or (
        speed is not None and speed > 0
    )


def _eld_back(e, eld_records, drivehos, now: datetime) -> bool:
    """Whether the ELD side shows the event is over. ``eld_records`` are the
    VIN-plausible records of every ELD system, ``drivehos`` the Vitality/Zero
    ones among them."""
    dh_ids = {id(rec) for rec in drivehos}

    def fresh(rec) -> bool:
        return not quantumeld.is_disconnected(
            rec, threshold_seconds=config.ELD_STALE_THRESHOLD, now=now
        )

    if e.is_no_data:
        # An "ELD not recording" event is over when a fresh DriveHOS record
        # shows movement again. A fresh report alone proves nothing: the ELD was
        # reporting all along. Quantum/EVO records have no speed.
        return any(_shows_movement(rec) and fresh(rec) for rec in drivehos)
    if e.is_eld_no_ecm:
        # An "ELD not receiving ECM data" event is over when a fresh DriveHOS
        # record's odometer differs from the frozen value the alert was raised at
        # (the ECM is feeding it again). A record that goes OFFLINE / stale
        # meanwhile does not resolve it: other rules own those states. After a
        # restart the frozen value is unknown, so the first fresh odometer seen
        # becomes the baseline.
        for rec in drivehos:
            odo = getattr(rec, "odometer", None)
            if odo is None or not fresh(rec) or getattr(rec, "status", None) == "OFFLINE":
                continue
            base = observer.frozen_odometer(e.company_id, e.unit_number)
            if base is None:
                observer.remember_frozen_odometer(e.company_id, e.unit_number, odo)
            elif odo != base:
                observer.forget_frozen_odometer(e.company_id, e.unit_number)
                return True
        return False
    if e.is_eld_offline:
        # An "ELD offline" event had a fresh report all along, so freshness alone
        # proves nothing: it is over once a fresh DriveHOS record no longer says
        # OFFLINE, or a fresh Quantum/EVO record shows the truck's ELD there. A
        # record that went stale meanwhile keeps it open (the stale check would
        # flag the same unit; the poller refreshes this event instead).
        return any(
            fresh(rec) and (id(rec) not in dh_ids
                            or getattr(rec, "status", None) != "OFFLINE")
            for rec in eld_records
        )
    # Stale-ELD event: any fresh record means the ELD reconnected. With the
    # OFFLINE rule on, a fresh DriveHOS record that still says OFFLINE is not a
    # reconnect (the ELD itself says it is offline; resolving here would only
    # flap into a new "ELD offline" alert a poll later).
    return any(
        fresh(rec) and not (
            config.ELD_OFFLINE_ALERTS and id(rec) in dh_ids
            and getattr(rec, "status", None) == "OFFLINE"
        )
        for rec in eld_records
    )


def ignore_keyboard(event_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup().add(
        InlineKeyboardButton(
            "🔕 Mute reminders", callback_data=f"eld_ignore:{event_id}"
        )
    )


async def _notify(
    bot: Bot, company: store.Company, text: str, reply_markup=None
) -> None:
    if not company.alert_chat_id:
        logger.warning("Company %s has no alert chat; cannot send tracker "
                       "notification.", company.name)
        return
    try:
        await bot.send_message(
            company.alert_chat_id, text, reply_markup=reply_markup
        )
    except Exception:
        logger.exception("Failed to send tracker notification")


async def track_once(bot: Bot, company: store.Company) -> None:
    events = await store.get_active_events(company.id)
    if not events:
        return

    # /ignoreunit entries: a muted unit's event is left untouched — no reminders,
    # no all-clear. The command closes open events when it runs; this guard
    # covers an event that was already open when the mute landed.
    ignored = await store.ignored_unit_keys(company.id)
    if ignored:
        events = [e for e in events
                  if store.ignore_key(e.unit_number) not in ignored]
        if not events:
            return

    quantum_base_url = config.QUANTUM_BASE_URL

    # Targeted movement re-query for just the flagged units + Quantum freshness.
    # Each event carries the provider that flagged it (NULL = gomotive on
    # legacy rows), so the ids are split and re-queried per provider.
    gm_ids = [e.motive_vehicle_id for e in events
              if e.motive_vehicle_id and (e.provider or "gomotive") == "gomotive"]
    ss_ids = [e.motive_vehicle_id for e in events
              if e.motive_vehicle_id and e.provider == "samsara"]
    gm_map = (
        await gomotive.fetch_by_ids(
            gm_ids, company.gomotive_token, config.GOMOTIVE_BASE_URL
        )
        if gm_ids else {}
    )
    ss_map = (
        await samsara.fetch_by_ids(
            ss_ids, company.samsara_token, config.SAMSARA_BASE_URL
        )
        if ss_ids else {}
    )
    quantum_map = (
        await quantumeld.fetch_vehicles(
            [e.unit_number for e in events], company.quantum_token, quantum_base_url
        )
        if company.quantum_token else {}
    )
    evo_map: dict = {}
    if company.evo_configured:
        try:
            evo_map = await evoeld.fetch_units(
                company.evo_api_key, company.evo_provider_token,
                company.evo_usdot, config.EVO_BASE_URL,
            )
        except Exception:
            # No EVO data this cycle: affected events simply stay open (no
            # false resolve), same stance as a failed Quantum lookup.
            logger.exception("Tracker[%s]: EVO fetch failed — skipping EVO "
                             "reconnect checks this cycle.", company.name)
    vitality_map: dict = {}
    if company.vitality_configured:
        try:
            vitality_map = await vitalityeld.fetch_units(
                company.vitality_company_key, config.VITALITY_PROVIDER_KEY,
                config.VITALITY_BASE_URL,
            )
        except Exception:
            # Same stance as EVO: affected events stay open (no false resolve).
            logger.exception("Tracker[%s]: Vitality fetch failed — skipping "
                             "Vitality reconnect checks this cycle.", company.name)
    zero_map: dict = {}
    if company.zero_configured:
        try:
            zero_map = await vitalityeld.fetch_units(
                company.zero_company_key, config.ZERO_PROVIDER_KEY,
                config.ZERO_BASE_URL, brand="Zero",
            )
        except Exception:
            logger.exception("Tracker[%s]: Zero fetch failed — skipping Zero "
                             "reconnect checks this cycle.", company.name)
    now = datetime.utcnow()

    for e in events:
        # 1) Reconnected? A fresh report in ANY ELD system that plausibly holds
        #    this truck (VIN-guarded: a same-number different-truck record in
        #    the other system must not resolve — or keep open — this event)
        #    means the ELD is back online.
        eld_records = []
        q = quantum_map.get(e.unit_number)
        if q is not None and not vins_conflict(e.vin, q.vin):
            eld_records.append(q)
        ev = evo_map.get(quantum_key(e.unit_number))
        if ev is not None and not vins_conflict(e.vin, ev.vin):
            eld_records.append(ev)
        vt = vitalityeld.lookup(vitality_map, e.unit_number)
        if vt is not None and not vins_conflict(e.vin, vt.vin):
            eld_records.append(vt)
        zr = vitalityeld.lookup(zero_map, e.unit_number)
        if zr is not None and not vins_conflict(e.vin, zr.vin):
            eld_records.append(zr)
        drivehos = [rec for rec in (vt, zr)
                    if rec is not None and not vins_conflict(e.vin, rec.vin)]
        if _eld_back(e, eld_records, drivehos, now):
            await store.resolve_event(e.id)
            # All-clear goes out even if reminders were muted.
            await _notify(bot, company, format_reconnected(e, company_name=company.name))
            logger.info("Tracker[%s]: %s ELD %s — resolved.", company.name,
                        e.unit_number,
                        "recording movement again" if e.is_no_data
                        else "ECM data back" if e.is_eld_no_ecm
                        else "back online" if e.is_eld_offline else "reconnected")
            continue

        # A paused (stopped) unit's anomaly is over for now: no stop re-detection,
        # no readings, no reminders. It stays open only so the reconnect check
        # above still raises the all-clear; the poller reopens a fresh anomaly if
        # it rolls again while still disconnected.
        if e.stopped_at:
            continue

        vmap = ss_map if e.provider == "samsara" else gm_map
        gm = vmap.get(e.motive_vehicle_id) if e.motive_vehicle_id else None

        # 1b) Device went dark? The movement APIs return the last-known reading
        #     even after the gateway is powered off, frozen at its final speed
        #     and position. If that final speed was highway speed the stop check
        #     below never trips (speed stays high while position is frozen), so
        #     the event would re-alert forever. Treat a stale reading as a stop:
        #     the truck is no longer CONFIRMABLY moving, which ends the anomaly.
        if gm is not None and not _reading_is_fresh(gm, e.provider):
            await store.touch_event(
                e.id, speed=gm.speed, location=gm.coordinates_label,
                lat=gm.latitude, lon=gm.longitude,
            )
            await _notify(
                bot, company,
                format_stopped(e, gm.coordinates_label, company_name=company.name),
            )
            await store.mark_stopped(e.id)
            logger.info("Tracker[%s]: %s reading went stale (device dark) — "
                        "anomaly paused.", company.name, e.unit_number)
            continue

        # 2) Stopped? An anomaly counts moving-while-disconnected time only, so a
        #    stop ENDS it: announce the stop once and PAUSE the event (freeze its
        #    duration at the stop). It is NOT resolved — that keeps the reconnect
        #    all-clear alive — and the poller reopens a fresh anomaly on re-roll.
        if (
            gm is not None
            and gm.latitude is not None
            and gm.longitude is not None
            and e.last_lat is not None
            and e.last_lon is not None
        ):
            moved_mi = haversine_mi(e.last_lat, e.last_lon, gm.latitude, gm.longitude)
            # Motive reports speed: null for a parked vehicle, so null counts as
            # stopped (the displacement check guards against a null-but-moving read).
            slow = gm.speed is None or gm.speed <= config.STOP_SPEED_MPH
            if moved_mi < config.STOP_DISPLACEMENT_MI and slow:
                # Record the final reading so the STOPPED coords/speed are current.
                await store.touch_event(
                    e.id, speed=gm.speed, location=gm.coordinates_label,
                    lat=gm.latitude, lon=gm.longitude,
                )
                await _notify(
                    bot, company,
                    format_stopped(e, gm.coordinates_label, company_name=company.name),
                )
                await store.mark_stopped(e.id)
                logger.info("Tracker[%s]: %s STOPPED — anomaly paused (moved %.3f mi).",
                            company.name, e.unit_number, moved_mi)
                continue

        # 3) Still moving + disconnected: record the latest reading for next
        #    cycle's stop comparison.
        if gm is not None:
            await store.touch_event(
                e.id, speed=gm.speed, location=gm.coordinates_label,
                lat=gm.latitude, lon=gm.longitude,
            )

        # 4) Periodic reminder while STILL MOVING and disconnected (a stopped unit
        #    has already been closed above), unless muted via the Ignore button.
        if not e.reminders_muted and e.last_alert_at:
            since = (now - datetime.fromisoformat(e.last_alert_at)).total_seconds()
            if since >= config.REMINDER_INTERVAL:
                latest = await store.get_active_event(company.id, e.unit_number) or e
                await _notify(
                    bot, company,
                    format_reminder(latest, company_name=company.name),
                    reply_markup=ignore_keyboard(e.id),
                )
                await store.mark_alerted(e.id)


async def run_tracker(bot: Bot) -> None:
    logger.info("ELD tracker started (interval=%ds).", config.TRACK_INTERVAL)
    while True:
        for company in await store.active_companies():
            try:
                await track_once(bot, company)
            except Exception:
                logger.exception("Error during ELD tracker cycle for %s",
                                 company.name)
        await asyncio.sleep(config.TRACK_INTERVAL)
