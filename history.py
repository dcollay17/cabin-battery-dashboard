"""Saves one averaged row of readings per minute in history.db (SQLite)."""

import sqlite3
import threading
import time

from inverter_wifi import AC_INPUT_VOLTS

COLUMNS = ("bms_soc", "bms_volts", "bms_amps", "bms_watts", "bms_ah",
           "cell_spread", "batt_temp",
           "inv_soc", "solar_watts", "load_watts", "gen_watts", "gen_volts")
KEEP_DAYS = 800
MAX_GAP = 300  # seconds; a longer silence counts as "not recorded", not as steady power


def bms_values(data):
    cells = data.get("cells") or []
    spread = (max(cells) - min(cells)) * 1000 if cells else None
    return {"bms_soc": data["soc"], "bms_volts": data["voltage"], "bms_amps": data["current"],
            "bms_watts": data["power"], "bms_ah": data["remaining_ah"],
            "cell_spread": spread, "batt_temp": data.get("temp_1")}


def inverter_values(data):
    values = {"inv_soc": data["soc"]}
    if data.get("source") == "wifi":
        fields = {field["title"]: field["value"] for field in data["fields"]}
        volts = fields["Generator voltage"]
        # The direction of this reading is not documented, and a generator only supplies power.
        watts = abs(fields["Generator power"]) if volts >= AC_INPUT_VOLTS else 0
        values.update(solar_watts=fields["Solar power"], load_watts=fields["Load power"],
                      gen_watts=watts, gen_volts=volts)
    return values


class History:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.pending = {}  # minute: {column: [total, count]}
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        columns = ", ".join(f"{name} REAL" for name in COLUMNS)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, {columns})")
        existing = {row[1] for row in self.db.execute("PRAGMA table_info(samples)")}
        for name in COLUMNS:  # a history.db from before this column was recorded
            if name not in existing:
                self.db.execute(f"ALTER TABLE samples ADD COLUMN {name} REAL")
        self.db.execute("DELETE FROM samples WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))
        self.db.commit()

    def add(self, values, now=None):
        """Add a reading. Finished minutes are written; the current one keeps averaging."""
        minute = int((now or time.time()) // 60) * 60
        with self.lock:
            row = self.pending.setdefault(minute, {})
            for name, value in values.items():
                if value is not None:
                    total = row.setdefault(name, [0, 0])
                    total[0] += value
                    total[1] += 1
            for done in [key for key in self.pending if key < minute]:
                self._write(done, self.pending.pop(done))
            self.db.commit()

    def _write(self, minute, row):
        names = [name for name in COLUMNS if name in row]
        if names:
            self.db.execute(
                f"INSERT OR REPLACE INTO samples (ts, {', '.join(names)}) VALUES (?{', ?' * len(names)})",
                (minute, *(row[name][0] / row[name][1] for name in names)))

    def _query(self, sql, values=()):
        with self.lock:
            return self.db.execute(sql, values).fetchall()

    def series(self, hours, now=None):
        """About 300 averaged points covering the last hours."""
        bucket = max(60, int(hours * 3600 / 288 // 60) * 60)
        names = ("bms_soc", "inv_soc", "solar_watts", "load_watts", "bms_watts", "gen_watts", "bms_volts", "cell_spread", "batt_temp")
        averages = ", ".join(f"ROUND(AVG({name}), 1)" for name in names)
        rows = self._query(
            f"SELECT ts / ? * ? AS t, {averages} FROM samples WHERE ts >= ? GROUP BY t ORDER BY t",
            (bucket, bucket, int((now or time.time()) - hours * 3600)))
        return {"bucket": bucket, "columns": ["t", *names], "rows": rows}

    def daily(self, days):
        """kWh per local day. Each row counts for the time since the row before it.

        The generator values are None for days from before they were recorded.
        """
        rows = self._query("""
            WITH steps AS (
              SELECT ts, solar_watts, load_watts, gen_watts, gen_volts, ts - LAG(ts) OVER (ORDER BY ts) AS gap
              FROM samples WHERE load_watts IS NOT NULL AND ts >= ?),
            timed AS (
              SELECT *, CASE WHEN gap IS NULL OR gap > ? THEN 60 ELSE gap END AS seconds FROM steps)
            SELECT date(ts, 'unixepoch', 'localtime') AS day,
                   ROUND(SUM(MAX(solar_watts, 0) * seconds) / 3600000.0, 3),
                   ROUND(SUM(MAX(load_watts, 0) * seconds) / 3600000.0, 3),
                   ROUND(SUM(seconds) / 3600.0, 1),
                   ROUND(SUM(gen_watts * seconds) / 3600000.0, 3),
                   ROUND(SUM(CASE WHEN gen_volts >= ? THEN seconds WHEN gen_volts IS NOT NULL THEN 0 END) / 3600.0, 2)
            FROM timed GROUP BY day ORDER BY day DESC LIMIT ?""",
                           (int(time.time()) - (days + 1) * 86400, MAX_GAP, AC_INPUT_VOLTS, days))
        return [dict(zip(("day", "solar_kwh", "load_kwh", "hours", "gen_kwh", "gen_hours"), row)) for row in reversed(rows)]

    def recent_amps(self, minutes=15):
        return self._query("SELECT AVG(bms_amps) FROM samples WHERE ts >= ?",
                           (int(time.time()) - minutes * 60,))[0][0]

    def csv(self):
        yield "time," + ",".join(COLUMNS) + "\n"
        rows = self._query(f"SELECT datetime(ts, 'unixepoch', 'localtime'), {', '.join(COLUMNS)} "
                           "FROM samples ORDER BY ts")
        for row in rows:
            yield ",".join("" if v is None else str(round(v, 3)) if isinstance(v, float) else str(v) for v in row) + "\n"
