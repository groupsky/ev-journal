"""Read the inputs from InfluxDB (read user, SELECT only)."""

from ev_journal.influx import Influx
from ev_journal.journeys import Charge, Trip

DAY = 86_400_000
HOUR = 3_600_000
GPS_WINDOW = 7 * DAY


def _f(v) -> float | None:
    return None if v is None else float(v)


def trips(db: Influx) -> list[Trip]:
    rows = db.query("SELECT * FROM ioniq_sessions WHERE kind = 'trip'")
    return [
        Trip(
            start=int(r["time"]),
            end=int(r["end_ts"]),
            kwh=_f(r.get("energy_net_kwh")),
            km_homy=_f(r.get("distance_km")),
            estimated=r.get("start_check") == "filled",
            waiting_sec=_f(r.get("waiting_sec")),
            waiting_kwh=_f(r.get("waiting_kwh")),
        )
        for r in rows
        if r.get("end_ts") is not None
    ]


MAX_SLEEP_SEC = 30 * 60


def _charging_ms(r: dict) -> int:
    """The charging time of a charge row, whose start and end span the whole
    stop. 0 when it is not known: mostly a slow charge while the car slept, so
    a stop of over 30 min ends the journey (#118).

    With bounds = connector homy gives the time from plug in to plug out. That
    is not the charging time when the car slept for long: it can stand plugged
    in all day. A fast charge keeps the car awake."""
    if not r.get("duration_is_charge"):
        return 0
    if r.get("bounds") == "connector":
        sleep = _f(r.get("max_gap_sec"))
        if sleep is None or sleep > MAX_SLEEP_SEC:
            return 0
    return round((_f(r.get("duration_sec")) or 0) * 1000)


def charges(db: Influx) -> list[Charge]:
    rows = db.query("SELECT * FROM ioniq_sessions WHERE kind = 'charge'")
    return [
        Charge(
            start=int(r["time"]),
            end=int(r["end_ts"]),
            kwh=_f(r.get("energy_in_kwh")),
            type=r.get("charge_type") or "unknown",
            soc_start=_f(r.get("soc_start")),
            soc_end=_f(r.get("soc_end")),
            charging_ms=_charging_ms(r),
        )
        for r in rows
        if r.get("end_ts") is not None
    ]


def charge_details(db: Influx, charges: list[Charge]) -> None:
    """Fill the type, the peak power and the highest battery temperature (#77).

    The type and the peak come from ioniq_charges, whose rows start at the
    same time; ioniq_sessions has no peak, and its type is often unknown. The
    temperature comes from the car's own frames between start and end. A value
    that is not there stays unknown.
    """
    more: dict[int, list[dict]] = {}
    # Not only power_max_kw: InfluxDB leaves out a point with none of the fields asked for.
    for r in db.query("SELECT * FROM ioniq_charges"):
        more.setdefault(int(r["time"]), []).append(r)
    for c in charges:
        for r in more.get(c.start, []):
            if c.type == "unknown" and r.get("type"):
                c.type = r["type"]
            if r.get("power_max_kw") is not None:
                c.peak_kw = float(r["power_max_kw"])
        rows = db.query(
            "SELECT max(temp_max) AS m FROM ioniq WHERE \"group\" = 'bms/2101'"
            f" AND time >= {c.start}ms AND time <= {c.end}ms"
        )
        c.battery_temp_max_c = _f(rows[0]["m"]) if rows else None


def fixes(db: Influx, start: int, end: int) -> list[tuple[int, float, float]]:
    """Real GPS fixes: provider gps and accuracy 50 m or better. Read in windows."""
    out = []
    for t0 in range(start, end, GPS_WINDOW):
        t1 = min(t0 + GPS_WINDOW, end)
        rows = db.query(
            "SELECT lat, lon FROM ioniq WHERE \"group\" = 'gps' AND provider = 'gps'"
            f" AND acc_m <= 50 AND time >= {t0}ms AND time < {t1}ms"
        )
        out += [(int(r["time"]), r["lat"], r["lon"]) for r in rows if r["lat"] is not None]
    return out


def counters(db: Influx, start: int, end: int) -> list[tuple[int, float | None, float | None]]:
    """Battery lifetime counters: (t, cum_out_kwh, cum_in_kwh). Read in
    windows of an hour, so a long journey stays under the row limit."""
    out = []
    for t0 in range(start, end + 1, HOUR):
        t1 = min(t0 + HOUR, end + 1)
        rows = db.query(
            "SELECT cum_out_kwh, cum_in_kwh FROM ioniq WHERE \"group\" = 'bms/2101'"
            f" AND time >= {t0}ms AND time < {t1}ms"
        )
        out += [(int(r["time"]), _f(r["cum_out_kwh"]), _f(r["cum_in_kwh"])) for r in rows]
    return out


def odometer(db: Influx, start: int, end: int) -> list[tuple[int, float]]:
    """The last odometer reading of each hour."""
    rows = db.query(
        "SELECT last(km) FROM ioniq WHERE \"group\" = 'odometer'"
        f" AND time >= {start}ms AND time < {end}ms GROUP BY time(1h) fill(none)"
    )
    return [(int(r["time"]), float(r["last"])) for r in rows if r["last"] is not None]


def last_odometer(db: Influx) -> tuple[int, float] | None:
    """The car's last odometer reading: (t, km), or None if there is none (#44)."""
    rows = db.query("SELECT last(km) FROM ioniq WHERE \"group\" = 'odometer'")
    if not rows or rows[0]["last"] is None:
        return None
    return int(rows[0]["time"]), float(rows[0]["last"])


def outside_temps(db: Influx, start: int, tz: str) -> list[float]:
    """One mean outside temperature (°C) per local day since start, oldest
    first, from the car's ambient and hvac readings (#45). A day with no
    reading is left out."""
    days: dict[int, list[float]] = {}
    for group, field in (("ambient", "c"), ("hvac", "outdoor_c")):
        rows = db.query(
            f"SELECT mean({field}) FROM ioniq WHERE \"group\" = '{group}'"
            f" AND time >= {start}ms GROUP BY time(1d) fill(none) tz('{tz}')"
        )
        for r in rows:
            if r["mean"] is not None:
                days.setdefault(int(r["time"]), []).append(float(r["mean"]))
    return [sum(v) / len(v) for _t, v in sorted(days.items())]


def home_costs(db: Influx) -> dict[int, float | None]:
    """Cost of each home charge from ioniq_charges, by charge start (ms).

    Its rows start at the same time as the charge rows of ioniq_sessions. The
    cost is None in a row without one (older prices): still a home charge (#89).
    """
    out: dict[int, float | None] = {}
    # Not only cost_eur: InfluxDB leaves out a point with none of the fields asked for.
    for r in db.query("SELECT * FROM ioniq_charges WHERE place = 'home'"):
        t, cost = int(r["time"]), _f(r.get("cost_eur"))
        if cost is not None or t not in out:
            out[t] = cost
    return out


def meter_minutes(db: Influx, start: int, end: int) -> list[tuple[int, float | None, float | None]]:
    """House charger meter per minute: (t, max power W, last total kWh)."""
    rows = db.query(
        "SELECT max(ap) AS w, last(tot_act) AS e FROM xymd1 WHERE \"device.name\" = 'charger'"
        f" AND time >= {start}ms AND time < {end}ms GROUP BY time(1m) fill(none)"
    )
    return [(int(r["time"]), _f(r["w"]), _f(r["e"])) for r in rows]


def last_soc(db: Influx, before: int) -> float | None:
    """The car's last SoC reading in the week before a time."""
    rows = db.query(
        "SELECT last(soc) FROM ioniq WHERE \"group\" = 'bms/2101'"
        f" AND time >= {before - GPS_WINDOW}ms AND time < {before}ms"
    )
    return _f(rows[0]["last"]) if rows else None


def soc_pairs(db: Influx, start: int) -> list[tuple[float, float]]:
    """(BMS %, car screen %) per hour since start: the last soc of bms/2101
    and the last soc_display of bms/2105 in the same hour (#36)."""

    def hourly(group: str, field: str) -> dict[int, float]:
        rows = db.query(
            f"SELECT last({field}) FROM ioniq WHERE \"group\" = '{group}'"
            f" AND time >= {start}ms GROUP BY time(1h) fill(none)"
        )
        return {int(r["time"]): float(r["last"]) for r in rows if r["last"] is not None}

    bms, screen = hourly("bms/2101", "soc"), hourly("bms/2105", "soc_display")
    return [(bms[t], screen[t]) for t in sorted(bms.keys() & screen.keys())]


MOVING_KPH = 3.0  # as homy's ioniq-sessions: above this the car drives


def moved_after(db: Influx, t: int) -> bool:
    """A car frame after t shows driving speed: a trip runs or ran (homy
    writes a trip row only when the trip ends)."""
    rows = db.query(
        f"SELECT speed_kph FROM ioniq WHERE speed_kph > {MOVING_KPH} AND time > {t}ms LIMIT 1"
    )
    return bool(rows)


def plug_frames(db: Influx, start: int) -> list[tuple[int, bool]]:
    """The last car frame since start of each kind that shows the cable:
    (time, cable in). bcm_b00e charge_connector, bms/2101 ac_port or dc_port."""
    out = []
    for group, fields in (("bcm_b00e", ["charge_connector"]), ("bms/2101", ["ac_port", "dc_port"])):
        rows = db.query(
            f"SELECT {', '.join(fields)} FROM ioniq WHERE \"group\" = '{group}'"
            f" AND time > {start}ms ORDER BY time DESC LIMIT 1"
        )
        for r in rows:
            vals = [r.get(f) for f in fields if r.get(f) is not None]
            if vals:
                out.append((int(r["time"]), any(float(v) == 1 for v in vals)))
    return out


def _windowed(db: Influx, q: str, start: int, end: int, step: int = DAY) -> list[dict]:
    """Rows of q (ends with a WHERE) in [start, end), read in windows of step.
    A window that hits the row limit is read again in two halves."""
    out = []
    for t0 in range(start, end, step):
        t1 = min(t0 + step, end)
        try:
            out += db.query(f"{q} AND time >= {t0}ms AND time < {t1}ms")
        except RuntimeError as e:
            if "partial" not in str(e) or t1 - t0 < 2:
                raise
            out += _windowed(db, q, t0, t1, (t1 - t0 + 1) // 2)
    return out


def health_frames(db: Influx, start: int, end: int):
    """Raw frames for the health series in [start, end), read day by day (#49)."""
    from ev_journal.health import CELL_GROUPS, Frames

    # Keep aux_12v in the query so frames with only this reading still count.
    bms = _windowed(
        db,
        "SELECT soc, isolation_kohm, cell_max_v, cell_min_v, hv_a, aux_12v, fan_status,"
        " fan_feedback FROM ioniq WHERE \"group\" = 'bms/2101'",
        start,
        end,
    )
    soh = _windowed(
        db, "SELECT soh, soc_display FROM ioniq WHERE \"group\" = 'bms/2105'", start, end
    )
    spread = _windowed(
        db, "SELECT value FROM ioniq WHERE \"group\" = 'derived/module_temp_spread_c'", start, end
    )
    cells = {
        n: _windowed(db, f"SELECT cells FROM ioniq WHERE \"group\" = 'cells/{n}'", start, end)
        for n in CELL_GROUPS
    }
    return Frames(
        bms=[{k: (v if k == "time" else _f(v)) for k, v in r.items()} for r in bms],
        soh=[(int(r["time"]), _f(r.get("soh"))) for r in soh],
        soc_display=[(int(r["time"]), _f(r.get("soc_display"))) for r in soh],
        cells={n: [(int(r["time"]), r["cells"]) for r in rows] for n, rows in cells.items()},
        module_spread=[(int(r["time"]), _f(r["value"])) for r in spread],
    )


MONTH = 30 * DAY


def moving_minutes(db: Influx, start: int, end: int) -> list[int]:
    """The starts of the minutes with a driving speed."""
    out = []
    for t0 in range(start, end, GPS_WINDOW):
        t1 = min(t0 + GPS_WINDOW, end)
        rows = db.query(
            f"SELECT max(speed_kph) AS v FROM ioniq WHERE speed_kph > {MOVING_KPH}"
            f" AND time >= {t0}ms AND time < {t1}ms GROUP BY time(1m) fill(none)"
        )
        out += [int(r["time"]) for r in rows]
    return out


def tyre_frames(db: Influx, start: int, end: int):
    """The tyre readings of [start, end) for the day rows (#101). The cold
    pressure is homy's: derived/tire_<wheel>_bar_coldstart. The others are read
    from a bit before start, so a drive over midnight does not begin again."""
    from ev_journal.tyredays import LEAD_MS, WHEELS, Frames

    lead = start - LEAD_MS

    fields = ", ".join(f'"{w}.psi", "{w}.c"' for w in WHEELS)
    tpms = _windowed(db, f"SELECT {fields} FROM ioniq WHERE \"group\" = 'tpms'", lead, end)
    cold = {
        w: _windowed(
            db,
            f"SELECT value FROM ioniq WHERE \"group\" = 'derived/tire_{w}_bar_coldstart'",
            start,
            end,
            MONTH,
        )
        for w in WHEELS
    }
    return Frames(
        tpms=[{k: (v if k == "time" else _f(v)) for k, v in r.items()} for r in tpms],
        moving=moving_minutes(db, lead, end),
        cold={w: [(int(r["time"]), _f(r["value"])) for r in rows] for w, rows in cold.items()},
    )


def preheat_minutes(db: Influx, start: int, end: int) -> list[tuple[int, str]]:
    """Minutes with a car frame in state plugged-preheat (#47): (minute, state)."""
    out = []
    for t0 in range(start, end, MONTH):
        t1 = min(t0 + MONTH, end)
        rows = db.query(
            "SELECT count(*) FROM ioniq WHERE state = 'plugged-preheat'"
            f" AND time >= {t0}ms AND time < {t1}ms GROUP BY time(1m) fill(none)"
        )
        out += [(int(r["time"]), "plugged-preheat") for r in rows]
    return out


def outdoor(db: Influx, start: int, end: int) -> list[tuple[int, float]]:
    """The car's outside temperature, mean per 30 min: (t, °C), from the
    hvac and ambient readings (#47)."""
    by: dict[int, list[float]] = {}
    for t0 in range(start, end, MONTH):
        t1 = min(t0 + MONTH, end)
        for group, field in (("hvac", "outdoor_c"), ("ambient", "c")):
            rows = db.query(
                f"SELECT mean({field}) FROM ioniq WHERE \"group\" = '{group}'"
                f" AND time >= {t0}ms AND time < {t1}ms GROUP BY time(30m) fill(none)"
            )
            for r in rows:
                if r["mean"] is not None:
                    by.setdefault(int(r["time"]), []).append(float(r["mean"]))
    return [(t, sum(v) / len(v)) for t, v in sorted(by.items())]


def outside_readings(db: Influx, start: int, end: int) -> list[tuple[int, float | None]]:
    """Every outside temperature reading in [start, end]: (t, °C). Both
    groups read the same sensor (#97)."""
    out = []
    for group, field in (("hvac", "outdoor_c"), ("ambient", "c")):
        q = f"SELECT {field} AS c FROM ioniq WHERE \"group\" = '{group}'"
        rows = _windowed(db, q, start, end + 1)
        out += [(int(r["time"]), _f(r["c"])) for r in rows]
    return out


def drive_frames(db: Influx, start: int, end: int) -> list[dict]:
    """Speed, pack current and voltage of all frames, also of the standing car:
    they show the short stops (#97, #103)."""
    rows = _windowed(
        db,
        "SELECT speed_kph, hv_a, hv_v FROM ioniq WHERE \"group\" = 'bms/2101'",
        start,
        end,
    )
    return [{k: (v if k == "time" else _f(v)) for k, v in r.items()} for r in rows]


def soc_minutes(db: Influx, start: int, end: int) -> list[tuple[int, float]]:
    """The last SoC of each minute: (t, %)."""
    rows = db.query(
        "SELECT last(soc) FROM ioniq WHERE \"group\" = 'bms/2101'"
        f" AND time >= {start}ms AND time < {end}ms GROUP BY time(1m) fill(none)"
    )
    return [(int(r["time"]), float(r["last"])) for r in rows if r["last"] is not None]


def home_charge_rows(db: Influx, start: int) -> list[dict]:
    """The day and night split of the home charges since start (#47)."""
    return db.query(
        "SELECT cost_day_eur, meter_kwh_day, cost_night_eur, meter_kwh_night"
        f" FROM ioniq_charges WHERE place = 'home' AND time >= {start}ms"
    )


def cabin_heat_frames(db: Influx, start: int, end: int) -> tuple[list[dict], list[dict]]:
    """The air temperatures with the car on, and per 10 s the speed, ignition
    and battery power, for the cabin heater estimate (#48)."""
    from ev_journal.cabinheat import STILL_MS

    air = _windowed(
        db,
        "SELECT vent_driver_c, cabin_c, outdoor_c FROM ioniq"
        " WHERE \"group\" = 'hvac' AND state = 'active'",
        start,
        end,
    )
    still = []
    for t0 in range(start, end, DAY):  # at most 8,640 rows a day, under the row limit
        still += db.query(
            "SELECT max(speed_kph) AS speed_kph, min(ignition) AS ignition, mean(hv_kw) AS hv_kw"
            " FROM ioniq WHERE \"group\" = 'bms/2101' AND state = 'active'"
            f" AND time >= {t0}ms AND time < {min(t0 + DAY, end)}ms"
            f" GROUP BY time({STILL_MS}ms) fill(none)"
        )
    return air, still


HEATER_BUCKET = "10m"
HEATER_BUCKET_MS = 10 * 60_000


def heater(db: Influx, start: int, end: int):
    """Per 10 min: (t, max heater_1, max heater_2) of bms/2105 and (t, max
    temp_max) of bms/2101, for the battery heater check (#47)."""
    hs, ms = [], []
    for t0 in range(start, end, MONTH):
        t1 = min(t0 + MONTH, end)
        w = f" AND time >= {t0}ms AND time < {t1}ms GROUP BY time({HEATER_BUCKET}) fill(none)"
        rows = db.query(
            "SELECT max(heater_1) AS h1, max(heater_2) AS h2 FROM ioniq"
            " WHERE \"group\" = 'bms/2105'" + w
        )
        hs += [(int(r["time"]), _f(r["h1"]), _f(r["h2"])) for r in rows]
        rows = db.query("SELECT max(temp_max) AS m FROM ioniq WHERE \"group\" = 'bms/2101'" + w)
        ms += [(int(r["time"]), _f(r["m"])) for r in rows]
    return hs, ms
