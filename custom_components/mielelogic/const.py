"""Constants for the MieleLogic integration."""

from datetime import timedelta

DOMAIN = "mielelogic"

CONF_SCOPE = "scope"
CONF_LAUNDRY = "laundry"
CONF_LAUNDRY_NAME = "laundry_name"

CONF_SCAN_MINUTES = "scan_minutes"
CONF_NOTIFY_MIN_MINUTES = "notify_min_minutes"
CONF_NOTIFY_HORIZON_HOURS = "notify_horizon_hours"
CONF_NEXT_MIN_MINUTES = "next_available_min_minutes"
CONF_LOCAL_PAGE = "local_page"

DEFAULT_SCAN_MINUTES = 5
DEFAULT_NOTIFY_MIN_MINUTES = 72  # 1.2 hours
DEFAULT_NOTIFY_HORIZON_HOURS = 48
DEFAULT_NEXT_MIN_MINUTES = 70

SCOPES = {"DA": "Danmark", "NO": "Norge"}

# Poll every minute only while one of your machines is close to done, and slowly
# at night.
FAST_INTERVAL = timedelta(minutes=1)
FAST_BELOW_MINUTES = 15
NIGHT_INTERVAL = timedelta(minutes=15)
NIGHT_HOURS = range(6)
# The laundry's own status page is read about every 5 minutes while the laundry
# is open. While you wash the next look comes after half the time left, within
# these limits. Leave it alone when it fails.
LOCAL_PAGE_HOURS = range(7, 21)
LOCAL_PAGE_MIN_INTERVAL = timedelta(minutes=2)
LOCAL_PAGE_MAX_INTERVAL = timedelta(minutes=5)
LOCAL_PAGE_BACKOFF = timedelta(minutes=10)
# You wash after a payment of yours this recent,
# until the wash is seen to be over. It gets a few minutes to show up first.
LOCAL_PAGE_PAYMENT_AGE = timedelta(minutes=90)
LOCAL_PAGE_START_SLACK = timedelta(minutes=15)
PAYMENT_REFRESH = timedelta(minutes=4, seconds=30)
# Timetable and reservations change rarely; fetch them at most this often.
PLANNING_REFRESH = timedelta(minutes=4, seconds=30)
# How far back to read your payments when looking for your runs.
PAYMENT_LOOKBACK = timedelta(hours=3)
# Back off this long after MieleLogic says we are asking too often.
RATE_LIMIT_BACKOFF = timedelta(minutes=15)
MAX_ERROR_BACKOFF = timedelta(minutes=30)
# Machine states / timetable older than this (or 2.5 polls, if longer) are not
# shown: MieleLogic often answers without real data while its servers struggle,
# and an old "Ledig" is worse than no answer.
STALE_AFTER = timedelta(minutes=15)

EVENT_FREE_WINDOW = f"{DOMAIN}_free_window"
# One event per machine and whole minute left, from this many minutes on, so an
# automation can pick its minute with plain event_data.
EVENT_LAUNDRY_SOON = f"{DOMAIN}_laundry_soon"
SOON_MINUTES = 30
# A finish time that moves this much later is a new wash on the same machine.
NEW_RUN_JUMP = 10
EVENT_LAUNDRY_FINISHED = f"{DOMAIN}_laundry_finished"
EVENT_WATCHDOG_FOUND = f"{DOMAIN}_watchdog_found"
EVENT_WATCHDOG_EXPIRED = f"{DOMAIN}_watchdog_expired"

# Watchdog: look for a free time within this horizon, checking often.
WATCHDOG_HORIZON = timedelta(hours=48)
WATCHDOG_MAX_DURATION = timedelta(hours=48)
WATCHDOG_INTERVAL = timedelta(minutes=2)
WATCHDOG_NIGHT_INTERVAL = timedelta(minutes=10)

SERVICE_BOOK = "book"
SERVICE_CANCEL = "cancel"
SERVICE_REFRESH = "refresh"
