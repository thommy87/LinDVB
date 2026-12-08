# SPDX-License-Identifier: GPL-2.0-or-later
"""Optional long-term log of the reception (one line per channel and minute).

Switched on in the channel analysis (Signal ▸ "Log reception"). While it is on,
every tuned DVB channel adds a line a minute to a CSV file per day under
``~/.local/share/lindvb/reception/``: minimum, mean and maximum of the signal
quality and C/N, the worst bit error rate, new uncorrectable blocks and lock
losses. That is enough to show a weak LNB, rain fade or a cable fault over days.
Nothing is written while the setting is off.
"""

import csv
import time
from pathlib import Path

from .config import DATA_DIR

LOG_DIR = DATA_DIR / "reception"
FIELDS = ["time", "channel", "mux", "quality_min", "quality_avg", "quality_max",
          "cnr_min", "cnr_avg", "cnr_max", "ber_max", "unc", "lock_lost"]
KEEP_DAYS = 31


class ReceptionLog:
    def __init__(self, directory=LOG_DIR, clock=time.time):
        self.dir = Path(directory)
        self.clock = clock
        self._acc = {}                 # channel key -> accumulator

    def feed(self, channel, quality, cnr_db=None, ber=None, unc=None, lock=True):
        """One measurement (about every second) of a tuned channel."""
        now = self.clock()
        minute = int(now // 60)
        a = self._acc.get(channel.key)
        prev = None
        if a is not None and a["minute"] != minute:
            self._write(a)
            # the next minute goes on from this one: blocks and a lost lock between
            # the last reading of a minute and the first of the next one count too
            prev = a if minute - a["minute"] == 1 else None
            a = None
        if a is None:
            a = self._acc[channel.key] = {
                "minute": minute, "name": channel.name, "mux": channel.mux_key, "q": [],
                "cnr": [], "ber": 0.0,
                "unc0": prev["unc"] if prev and prev["unc"] is not None else unc, "unc": unc,
                "lost": 0, "lock": prev["lock"] if prev else lock}
        a["q"].append(quality)
        if cnr_db is not None:
            a["cnr"].append(cnr_db)
        if ber is not None:
            a["ber"] = max(a["ber"], ber)
        if unc is not None:
            if a["unc0"] is None:
                a["unc0"] = unc
            a["unc"] = unc
        if a["lock"] and not lock:
            a["lost"] += 1
        a["lock"] = lock

    def flush(self):
        for a in list(self._acc.values()):
            self._write(a)
        self._acc.clear()

    def _write(self, a):
        if not a["q"]:
            return
        t = a["minute"] * 60
        path = self.dir / time.strftime("%Y-%m-%d.csv", time.localtime(t))
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with path.open("a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(FIELDS)
                q, c = a["q"], a["cnr"]
                unc = 0
                if a["unc"] is not None and a["unc0"] is not None:
                    unc = max(0, a["unc"] - a["unc0"])
                w.writerow([int(t), a["name"], a["mux"], f"{min(q):.3f}",
                            f"{sum(q) / len(q):.3f}", f"{max(q):.3f}",
                            f"{min(c):.2f}" if c else "", f"{sum(c) / len(c):.2f}" if c else "",
                            f"{max(c):.2f}" if c else "", f"{a['ber']:.3g}", unc, a["lost"]])
        except OSError:
            pass
        self._prune()

    def _prune(self):
        cutoff = self.clock() - KEEP_DAYS * 86400
        for p in self.dir.glob("*.csv"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass

    def read(self, days=7, channel_name=None, mux=None):
        """Rows of the last *days* days (dicts with numbers), oldest first;
        only those of one channel or one transponder (*mux*) when given."""
        since = self.clock() - days * 86400
        rows = []
        for p in sorted(self.dir.glob("*.csv")):
            try:
                with p.open(encoding="utf-8") as f:
                    for r in csv.DictReader(f):
                        try:
                            t = int(r["time"])
                        except (KeyError, ValueError):
                            continue
                        if t < since or (channel_name and r.get("channel") != channel_name) or \
                                (mux and r.get("mux") != mux):
                            continue
                        row = {"time": t, "channel": r.get("channel", ""), "mux": r.get("mux", "")}
                        for k in FIELDS[3:]:
                            try:
                                row[k] = float(r[k]) if r.get(k) not in (None, "") else None
                            except ValueError:
                                row[k] = None
                        rows.append(row)
            except OSError:
                continue
        return rows


# -- reading the log back (the reception log window) --------------------------------

POOR_QUALITY = 0.30          # lindvb.signalq.POOR_FROM: below it the picture suffers


def is_errored(row):
    """True for a minute with picture errors, a lost lock or a very weak signal."""
    return bool((row.get("unc") or 0) > 0 or (row.get("lock_lost") or 0) > 0 or
                (row.get("quality_min") is not None and row["quality_min"] < POOR_QUALITY))


def summary(rows):
    """Key figures of *rows* (from :meth:`ReceptionLog.read`)."""
    n = len(rows)
    if not n:
        return {"minutes": 0}
    err = [r for r in rows if is_errored(r)]
    cnr = [r["cnr_avg"] for r in rows if r.get("cnr_avg") is not None]
    cnr_min = [r["cnr_min"] for r in rows if r.get("cnr_min") is not None]
    q = [r["quality_avg"] for r in rows if r.get("quality_avg") is not None]
    ber = [r["ber_max"] for r in rows if r.get("ber_max") is not None]
    worst = min(rows, key=lambda r: (r.get("quality_min") if r.get("quality_min") is not None
                                     else 2.0))
    return {
        "minutes": n,
        "first": rows[0]["time"], "last": rows[-1]["time"],
        "errored_minutes": len(err),
        "availability": 100.0 * (n - len(err)) / n,
        "unc": int(sum(r.get("unc") or 0 for r in rows)),
        "lock_lost": int(sum(r.get("lock_lost") or 0 for r in rows)),
        "cnr_avg": sum(cnr) / len(cnr) if cnr else None,
        "cnr_min": min(cnr_min) if cnr_min else None,
        "quality_avg": sum(q) / len(q) if q else None,
        "ber_max": max(ber) if ber else None,
        "worst_time": worst["time"], "worst_quality": worst.get("quality_min"),
        "channels": len({r.get("channel") for r in rows}),
    }


def incidents(rows, gap=120):
    """Periods with errored minutes: [{start, end, minutes, unc, lock_lost, quality_min,
    cnr_min, channels}], newest first. Errored minutes of the same channel or
    transponder less than *gap* seconds apart form one period."""
    out = []
    open_ = {}
    for r in sorted(rows, key=lambda r: r["time"]):
        if not is_errored(r):
            continue
        key = r.get("mux") or r.get("channel")
        cur = open_.get(key)
        if cur is not None and r["time"] - cur["end"] <= gap:
            cur["end"] = r["time"]
            cur["minutes"] += 1
        else:
            cur = {"start": r["time"], "end": r["time"], "minutes": 1, "unc": 0, "lock_lost": 0,
                   "quality_min": None, "cnr_min": None, "channels": set(), "mux": key}
            open_[key] = cur
            out.append(cur)
        cur["unc"] += int(r.get("unc") or 0)
        cur["lock_lost"] += int(r.get("lock_lost") or 0)
        cur["channels"].add(r.get("channel", ""))
        for k, rk in (("quality_min", "quality_min"), ("cnr_min", "cnr_min")):
            v = r.get(rk)
            if v is not None and (cur[k] is None or v < cur[k]):
                cur[k] = v
    for i in out:
        i["channels"] = sorted(c for c in i["channels"] if c)
    return sorted(out, key=lambda i: i["start"], reverse=True)


def aggregate(rows, bucket=3600):
    """Rows grouped into *bucket* seconds: [{time, minutes, errored, unc, lock_lost,
    quality_min/avg/max, cnr_min/avg/max, ber_max}], oldest first."""
    groups = {}
    for r in rows:
        groups.setdefault(int(r["time"]) // bucket * bucket, []).append(r)
    out = []
    for t in sorted(groups):
        g = groups[t]
        item = {"time": t, "minutes": len(g), "errored": sum(1 for r in g if is_errored(r)),
                "unc": int(sum(r.get("unc") or 0 for r in g)),
                "lock_lost": int(sum(r.get("lock_lost") or 0 for r in g))}
        for key in ("quality", "cnr"):
            mins = [r[key + "_min"] for r in g if r.get(key + "_min") is not None]
            avgs = [r[key + "_avg"] for r in g if r.get(key + "_avg") is not None]
            maxs = [r[key + "_max"] for r in g if r.get(key + "_max") is not None]
            item[key + "_min"] = min(mins) if mins else None
            item[key + "_avg"] = sum(avgs) / len(avgs) if avgs else None
            item[key + "_max"] = max(maxs) if maxs else None
        bers = [r["ber_max"] for r in g if r.get("ber_max") is not None]
        item["ber_max"] = max(bers) if bers else None
        out.append(item)
    return out


def logged_channels(rows):
    """[(channel name, mux, minutes)] in *rows*, most logged first."""
    count = {}
    for r in rows:
        k = (r.get("channel", ""), r.get("mux", ""))
        count[k] = count.get(k, 0) + 1
    return sorted(((c, m, n) for (c, m), n in count.items()), key=lambda x: (-x[2], x[0]))


def to_csv(rows):
    """*rows* as CSV text in the log's own columns (time as unix time and local time)."""
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["local_time"] + FIELDS)
    for r in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(r["time"]))] +
                   [r.get(k, "") if r.get(k) is not None else "" for k in FIELDS])
    return buf.getvalue()
