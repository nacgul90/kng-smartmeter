"""Constants for the KNG Smart Meter integration."""

DOMAIN = "kng_smartmeter"
BASE_URL = "https://services.kaerntennetz.at/meinPortal/"
TIMEZONE = "Europe/Vienna"
# Days fetched on the first run (afterwards only missing days are fetched).
INITIAL_DAYS = 14
UPDATE_HOURS = 6
