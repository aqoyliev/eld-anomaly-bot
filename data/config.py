from environs import Env

# Use the environs library
env = Env()
env.read_env()

# Read the following from the .env file
BOT_TOKEN = env.str("BOT_TOKEN")  # Bot token
ADMINS = env.list("ADMINS")  # List of admins (full access)
# Read-only viewers: may DM the bot for /status and /history only (no admin
# commands). Telegram numeric user ids, same format as ADMINS. Optional.
VIEWERS = env.list("VIEWERS", [])
IP = env.str("ip", "")  # Hosting IP address (unused; long-polling bot)

# --- ELD anomaly detection ---------------------------------------------------

# LEGACY / SEED-ONLY: QUANTUM_TOKEN, GOMOTIVE_TOKEN and ALERT_CHAT_ID are no
# longer read by the live poll/track loops — those run per-company from the
# `companies` DB table (see utils/eld/store.py, managed via the in-bot admin
# commands /addcompany, /bindhere, etc.). On first start against a DB with no
# companies, init_db() seeds a single "default" company from these values so the
# original single-company production setup keeps working untouched. New companies
# are added with the admin commands instead. The two *_BASE_URL constants are
# the GoMotive and Quantum ELD base URLs — both constant for all companies (the
# per-company Quantum base-URL override was removed; all companies use the same
# Quantum endpoint).

# Quantum ELD vehicle-location API
QUANTUM_BASE_URL = env.str(
    "QUANTUM_BASE_URL", "https://api.quantumeld.com/logger/external"
)
QUANTUM_TOKEN = env.str("QUANTUM_TOKEN", "")  # seed-only (see note above)

# GoMotive (Motive) fleet API — ground-truth movement / speed
GOMOTIVE_BASE_URL = env.str("GOMOTIVE_BASE_URL", "https://api.gomotive.com")
GOMOTIVE_TOKEN = env.str("GOMOTIVE_TOKEN", "")  # seed-only (see note above)

# Samsara fleet API — alternative movement source for companies whose trucks
# carry Samsara devices instead of GoMotive. A company may have either token
# (or both); whichever is set is polled for movement.
SAMSARA_BASE_URL = env.str("SAMSARA_BASE_URL", "https://api.samsara.com")
SAMSARA_TOKEN = env.str("SAMSARA_TOKEN", "")  # seed-only (see note above)

# EVO ELD tracking API — second ELD-side provider (same role as Quantum: report
# freshness = disconnection signal). Per-company credentials (api key, provider
# token, USDOT) live in the companies table; only the base URL is global.
# NOTE: EVO ELD and TT ELD (fiveeld.com) run the SAME platform software on
# SEPARATE tenants — a key issued on one tenant is unknown to the other. The
# MZ CARGO account (USDOT 3775005) lives on the fiveeld tenant, so the base is
# read.fiveeld.com, not read.evoeld.com. The path IS /api/v2 (the earlier
# "/api works, v2 doesn't" note was a misdiagnosis: we were hitting the wrong
# tenant, so it failed on provider-token before ever validating the api-key).
# x-api-key and provider-token are DISTINCT values — see evo-eld-api-reference.
# Verified live 2026-07-23: read.fiveeld.com/api/v2 returns the fleet snapshot.
EVO_BASE_URL = env.str("EVO_BASE_URL", "https://read.fiveeld.com/api/v2")

# Vitality ELD (DriveHOS Global Integration API v2) — third ELD-side provider,
# same role as Quantum/EVO. The provider key identifies this bot and is shared by
# every company; each carrier's own key lives in companies.vitality_company_key
# (set with /seteld or the /addcompany wizard).
VITALITY_BASE_URL = env.str("VITALITY_BASE_URL", "https://api.drivehos.app")
VITALITY_PROVIDER_KEY = env.str("VITALITY_PROVIDER_KEY", "")
# Vitality Plus: the same API and company keys under a second provider key, for
# carriers that moved over. Optional; see vitalityeld.fetch_units.
VITALITY_PLUS_PROVIDER_KEY = env.str("VITALITY_PLUS_PROVIDER_KEY", "")
# Vitality Pro: a third provider key on the same API, tried after Plus.
# Optional; see vitalityeld.vitality_provider_keys.
VITALITY_PRO_PROVIDER_KEY = env.str("VITALITY_PRO_PROVIDER_KEY", "")

# Zero ELD — fourth ELD-side provider. It runs on the same DriveHOS platform and
# API as Vitality (same client, utils/eld/vitalityeld.py); it's a separate
# provider only so alerts say "Zero ELD" and the carrier key has its own slot
# (companies.zero_company_key, /seteld <company> zero). Base URL and provider
# key default to Vitality's; override only if DriveHOS issues Zero its own.
ZERO_BASE_URL = env.str("ZERO_BASE_URL", "") or VITALITY_BASE_URL
ZERO_PROVIDER_KEY = env.str("ZERO_PROVIDER_KEY", "") or VITALITY_PROVIDER_KEY

# Chat/channel that receives the anomaly alerts (e.g. -1001234567890).
# Falls back to the first admin if not set. Seed-only (see note above).
ALERT_CHAT_ID = env.str("ALERT_CHAT_ID", ADMINS[0] if ADMINS else "")

# How often to poll both APIs, in seconds (default 5 minutes).
POLL_INTERVAL = env.int("POLL_INTERVAL", 300)

# A Quantum report older than this many seconds means the ELD is treated as
# disconnected / offline (default 10 minutes).
ELD_STALE_THRESHOLD = env.int("ELD_STALE_THRESHOLD", 600)

# A stale ELD record whose last position is within this many miles of where the
# movement provider sees the truck now is not a disconnection (the ELD is still
# on the truck, just reporting late). 0 turns the location check off. The HOS
# team's rule of thumb: a truck is disconnected once it is 2-5 miles past the
# ELD's last point, so the middle of that range.
ELD_LOCATION_MATCH_MI = env.float("ELD_LOCATION_MATCH_MI", 3.0)

# Speed (mph) above which a vehicle is considered "moving" by the movement
# providers (GoMotive/Samsara). Anything at or below it is ignored by anomaly
# detection — set high enough to skip GPS jitter and yard/dock maneuvering.
MOVING_SPEED_THRESHOLD = env.float("MOVING_SPEED_THRESHOLD", 10.0)

# "ELD not recording" alerts: a Vitality/Zero ELD whose status feed is fresh
# but says the truck is stationary (speed 0) while the movement provider shows
# it driving. Such an ELD pings its position yet logs no driving (seen
# 2026-10-14/15), which the report-freshness check cannot see. Alert only once
# this has held for NO_DATA_ALERT_CYCLES consecutive polls at or above
# NO_DATA_MIN_SPEED mph on the movement provider. NO_DATA_ALERTS=0 turns it off
# (the ELD-MISMATCH log lines stay).
NO_DATA_ALERTS = env.bool("NO_DATA_ALERTS", False)
NO_DATA_ALERT_CYCLES = env.int("NO_DATA_ALERT_CYCLES", 2)
NO_DATA_MIN_SPEED = env.float("NO_DATA_MIN_SPEED", 20.0)

# "ELD offline" alerts: a Vitality/Zero ELD whose own status feed says OFFLINE
# while its report is still fresh (a stale one is the normal disconnection
# check's business) and the movement provider shows the truck driving at
# NO_DATA_MIN_SPEED mph or more. The ELD itself says it is offline, so it is
# alerted as a disconnection once this has held for ELD_OFFLINE_CYCLES
# consecutive polls (2 = ~10 min at POLL_INTERVAL=300). Independent of
# NO_DATA_ALERTS. Off by default: in the logs of 2026-11-07..14 the state
# showed ~3.7 times per company per day, nearly always as the 5-10 min
# window right before the report goes stale (so mostly an earlier copy of the
# normal alert, plus short OFFLINE blips the stale check deliberately skips).
ELD_OFFLINE_ALERTS = env.bool("ELD_OFFLINE_ALERTS", False)
ELD_OFFLINE_CYCLES = env.int("ELD_OFFLINE_CYCLES", 2)

# "ELD not receiving ECM data" alerts: a Vitality/Zero ELD that is alive (fresh
# report, IN_MOTION / speed above 0, speed matching the movement provider) but
# whose odometer has not changed for ELD_NO_ECM_MINUTES while the movement
# provider shows the truck at NO_DATA_MIN_SPEED mph or more and it really
# travelled at least ELD_NO_ECM_MIN_MILES in that time (GoMotive odometer delta,
# or GPS displacement). The ELD has lost the engine bus, so the driver log
# records no driving ("On Duty 0 mi"); every other rule stays silent because the
# record is fresh and not STATIONARY/OFFLINE. Independent of the other switches;
# alerted as a disconnection. Off by default.
ELD_NO_ECM_ALERTS = env.bool("ELD_NO_ECM_ALERTS", False)
ELD_NO_ECM_MINUTES = env.int("ELD_NO_ECM_MINUTES", 20)
ELD_NO_ECM_MIN_MILES = env.float("ELD_NO_ECM_MIN_MILES", 5.0)

# Samsara's stats snapshot returns the LAST KNOWN GPS reading even if the
# gateway has been offline for months — a dead unit can sit frozen at 60 mph
# forever. A reading older than this many seconds is not treated as current
# movement (default 15 min; a live Samsara gateway reports sub-minute).
SAMSARA_GPS_FRESHNESS = env.int("SAMSARA_GPS_FRESHNESS", 900)

# GoMotive's vehicle_locations endpoint has the SAME pitfall: it returns each
# vehicle's last-known reading (current_location.located_at) even after the
# gateway is powered off, so a truck whose device died days ago keeps reporting
# its final speed and looks like it's still moving. A reading older than this
# many seconds is not treated as current movement (default 15 min; a live
# Motive gateway reports every few minutes). Real case: unit 1264's gateway was
# powered off 6 days yet GoMotive still showed it at speed -> false anomaly.
GOMOTIVE_GPS_FRESHNESS = env.int("GOMOTIVE_GPS_FRESHNESS", 900)

# --- Tracking of already-flagged (disconnected) units ------------------------
# How often the tracker re-checks disconnected units, in seconds (default 2 min).
# It re-queries GoMotive by vehicle id (cheap) plus Quantum for reconnection.
TRACK_INTERVAL = env.int("TRACK_INTERVAL", 120)
# Re-notify the group about a still-MOVING disconnected unit this often (default
# 10 min). Stopped units get no reminder — their anomaly is closed on stop.
REMINDER_INTERVAL = env.int("REMINDER_INTERVAL", 600)
# A flagged unit is treated as stopped/pulled over when BOTH hold between two
# tracker checks: it moved less than STOP_DISPLACEMENT_MI miles AND its current
# speed is at/below STOP_SPEED_MPH. The 2-min gap filters out red lights.
STOP_DISPLACEMENT_MI = env.float("STOP_DISPLACEMENT_MI", 0.05)
STOP_SPEED_MPH = env.float("STOP_SPEED_MPH", 1.0)

# Persistence for flagged vehicles and event history.
# If DATABASE_URL is set (Railway provides this for a Postgres plugin), the bot
# uses PostgreSQL via asyncpg; otherwise it falls back to a local SQLite file at
# DB_PATH. Accepts postgres:// or postgresql:// DSNs.
DATABASE_URL = env.str("DATABASE_URL", "")
DB_PATH = env.str("DB_PATH", "db.sqlite3")

# --- Internal HTTP API (utils/internal_api) ----------------------------------
# A small JSON API that serves other bots (the driver-alerts bot, nexus-fleet)
# the Vitality / Zero facts this bot already polls, so they need no DriveHOS
# keys of their own. See docs/internal-api.md.
# Empty INTERNAL_API_KEY = the web server does not start at all (and every
# /api/internal route answers 404). Callers send the key in X-Api-Key.
INTERNAL_API_KEY = env.str("INTERNAL_API_KEY", "")
# Railway injects PORT; INTERNAL_API_PORT is the local fallback.
PORT = env.int("PORT", env.int("INTERNAL_API_PORT", 8080))
# Empty = every interface (IPv4 and IPv6, which Railway's private network needs).
INTERNAL_API_HOST = env.str("INTERNAL_API_HOST", "")
# Extra names a caller may use for a company: "jrd=7,acme=Acme Freight" maps
# the caller's slug to this bot's company id or exact company name. Without an
# alias a slug still matches a company whose name equals it ignoring case and
# punctuation ("jrd" -> "JRD").
INTERNAL_API_COMPANY_ALIASES = env.str("INTERNAL_API_COMPANY_ALIASES", "")
# How long a request waits for DriveHOS when the poller's data is too old (s).
# The fetch keeps running after a timeout, so the next request gets it.
INTERNAL_API_UPSTREAM_TIMEOUT = env.float("INTERNAL_API_UPSTREAM_TIMEOUT", 6.0)
