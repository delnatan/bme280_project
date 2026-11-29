import os
from pathlib import Path

# Base directory
BASE_DIR = Path(__file__).parent

# Database (override with BME280_DB_PATH, e.g. for local testing)
DATABASE_PATH = Path(os.environ.get("BME280_DB_PATH", BASE_DIR / "data" / "sensor_data.db"))

# Timezone the original logger used for its naive datetime.now() timestamps.
# Used once, by the schema migration that converts those rows to UTC.
LEGACY_LOCAL_TZ = "America/Los_Angeles"

# Sensor settings
I2C_ADDRESS = 0x77
I2C_BUS = 1
READING_INTERVAL_MINUTES = 5

# Web server
WEB_HOST = "0.0.0.0"
WEB_PORT = 8000

# History queries: ranges up to RAW_HISTORY_MAX_HOURS return raw readings,
# longer ones are served from the hourly rollup table.
RAW_HISTORY_MAX_HOURS = 48
MAX_HISTORY_HOURS = 5 * 365 * 24  # matches raw-data retention
# Long ranges are averaged into buckets so a response never exceeds this many rows.
DEFAULT_MAX_POINTS = 1000

# Logging
LOG_DIR = BASE_DIR / "logs"
LOG_LEVEL = "INFO"

# Data retention for raw readings (hourly rollups are kept indefinitely).
# Raw data is ~5 MB/year, so keep it effectively forever.
CLEANUP_DAYS = 5 * 365
