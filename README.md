# BME280 climate dashboard

Logs temperature, humidity and pressure from a BME280 sensor every 5 minutes
into SQLite on a Raspberry Pi Zero W, and serves a dashboard at
`http://<pi>.local:8000`.

## Layout

- `services/app.py`: FastAPI app. It runs the sensor loop and serves the API
  and dashboard.
- `src/database.py`: SQLite storage, including the hourly rollups used for long
  ranges.
- `src/sensor.py`: the BME280 reader. It talks to the sensor over I2C at bus 1,
  address 0x77.
- `static/dashboard.html`: the dashboard, a single page that uses the vendored
  Chart.js.
- `config.py`: settings for the interval, retention and history limits.

## API

| Endpoint | Purpose |
|---|---|
| `/api/current` | Latest reading |
| `/api/history?hours=N` or `?start=…&end=…` | Readings for a range. Ranges of 48 h or less return raw rows; longer ranges are averaged and include min/max. Optional `max_points`. |
| `/api/export.csv?hours=N` or `?start=…&end=…` | Raw readings as CSV, timestamps in UTC |
| `/api/stats?hours=N` | Min, max and average for each measurement |
| `/api/health` | Status of the sensor loop and freshness of the data. Returns 503 when degraded. |

All timestamps are UTC.

## Setting up a Pi

The Pi needs Raspberry Pi OS bookworm.

```sh
git clone <repo-url> ~/bme280_project
cd ~/bme280_project
./install.sh
```

`install.sh` installs the apt packages (see `requirements.txt` for versions),
enables I2C, installs the systemd service for the current user and directory,
and waits until the health check passes. It is safe to re-run.

## Deploying changes

Commit and push, then run this from your computer:

```sh
./deploy.sh            # pull on the Pi, restart, health-check
./deploy.sh --force    # restart even if nothing changed
```

The target defaults to `delnatan@stiltpi.local:~/bme280_project`. You can
override it with `BME280_HOST`, `BME280_DIR` and `BME280_BRANCH`.

## Operating the service

```sh
sudo systemctl status bme280-web.service
sudo systemctl restart bme280-web.service
sudo journalctl -u bme280-web.service -f
```

The database is at `data/sensor_data.db` on the Pi and is not tracked in git.
To back it up while the service is running:

```sh
python3 -c "import sqlite3; sqlite3.connect('data/sensor_data.db').backup(sqlite3.connect('backup.db'))"
```

## Local development

```sh
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
BME280_DB_PATH=/tmp/test.db .venv/bin/python -m uvicorn services.app:app --port 8765
```

Without the sensor hardware, the sensor loop logs errors and retries. The
history views and the API still work against whatever database you point
`BME280_DB_PATH` at.
