"""Hourly Garmin sync for Body Lab.

Reads tokens.enc, signs in to Garmin with the saved token (no password),
pulls recent sleep, HRV, resting HR, body battery, training readiness,
VO2max, weigh-ins and cardio activities, merges them into data.enc and
re-saves tokens.enc (Garmin rotates the token now and then).

Needs the environment variable SYNC_PASSPHRASE.
Run locally to test:  SYNC_PASSPHRASE='...' python sync.py
"""
import datetime as dt
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

from crypto_box import decrypt, encrypt

HERE = pathlib.Path(__file__).resolve().parent
TOKENS, DATA = HERE / "tokens.enc", HERE / "data.enc"
KEEP_DAYS = 120        # history kept in data.enc
RECENT_DAYS = 3        # always refreshed (sleep and HRV land the next morning)
BACKFILL_PER_RUN = 10  # older missing days fetched per run, up to KEEP_DAYS
PAUSE = 0.4            # seconds between Garmin calls, to stay polite
STRENGTH = {"strength_training", "indoor_strength", "hiit"}  # logged in Hevy/Lyfta instead
LB = 2.20462
LYFTA_URL = "https://my.lyfta.app/api/v1/workouts"
LYFTA_DEFAULT_UNIT = os.environ.get("LYFTA_UNIT", "lb")  # used when Lyfta doesn't say
LYFTA_SKIP_SET_TYPES = set()  # set_type_id values to leave out (e.g. warm-ups), once confirmed


def dig(obj, *path):
    for p in path:
        if isinstance(obj, list):
            obj = obj[0] if obj else None
        if not isinstance(obj, dict):
            return None
        obj = obj.get(p)
    return obj


def call(fn, *args):
    """One Garmin call; a missing day or odd response is skipped, not fatal."""
    from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
    time.sleep(PAUSE)
    try:
        return fn(*args)
    except (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError):
        raise
    except Exception as e:  # noqa: BLE001
        print(f"  skipped {getattr(fn, '__name__', fn)}{args}: {type(e).__name__}", file=sys.stderr)
        return None


def day_metrics(g, d: str) -> dict:
    row = {}
    sleep = call(g.get_sleep_data, d)
    v = dig(sleep, "dailySleepDTO", "sleepScores", "overall", "value")
    if v is not None:
        row["sleepScore"] = round(v)
    hrv = call(g.get_hrv_data, d)
    v = dig(hrv, "hrvSummary", "lastNightAvg") or dig(sleep, "avgOvernightHrv")
    if v:
        row["hrv"] = round(v)
    summary = call(g.get_user_summary, d)
    v = dig(summary, "restingHeartRate")
    if v:
        row["restingHr"] = v
    v = dig(summary, "totalKilocalories")
    if v and d != dt.date.today().isoformat():  # only full days
        row["kcalOut"] = round(v)
    v = dig(summary, "bodyBatteryAtWakeTime")
    if v is None:
        v = dig(summary, "bodyBatteryHighestValue")
    if v is not None:
        row["bodyBattery"] = v
    tr = call(g.get_morning_training_readiness, d) if hasattr(g, "get_morning_training_readiness") else call(g.get_training_readiness, d)
    v = dig(tr, "score")
    if v is not None:
        row["trainingReadiness"] = v
    mm = call(g.get_max_metrics, d)
    v = dig(mm, "generic", "vo2MaxPreciseValue") or dig(mm, "generic", "vo2MaxValue")
    if v:
        row["vo2max"] = round(float(v), 1)
    return row


def weigh_ins(g, start: str, end: str) -> dict:
    out = {}
    bc = call(g.get_body_composition, start, end) or {}
    for w in bc.get("dateWeightList") or []:
        d = w.get("calendarDate")
        if not d or not w.get("weight"):
            continue
        rec = {"weightKg": round(w["weight"] / 1000, 2)}  # Garmin sends grams
        if w.get("bodyFat"):
            rec["bodyFatPct"] = round(w["bodyFat"], 1)
        # body composition from a smart scale that feeds Garmin Connect (Index scale, or a Renpho relay app)
        scan = {}
        for src, key, grams in (("muscleMass", "muscleKg", True), ("boneMass", "boneKg", True), ("visceralFat", "visceral", False),
                                ("metabolicAge", "metaAge", False), ("bmi", "bmi", False)):
            v = w.get(src)
            if isinstance(v, (int, float)) and v > 0:
                scan[key] = round(v / 1000, 2) if grams else round(v, 1)
        if isinstance(w.get("bodyWater"), (int, float)) and w["bodyWater"] > 0:
            scan["waterKg"] = round(rec["weightKg"] * w["bodyWater"] / 100, 2)
        if scan and rec.get("bodyFatPct"):
            rec["scan"] = scan
        out[d] = rec  # list is oldest first, so the last weigh-in of a day wins
    return out


def activities(g, start: str, end: str) -> list:
    out = []
    for a in call(g.get_activities_by_date, start, end) or []:
        key = (dig(a, "activityType", "typeKey") or "other").lower()
        if key in STRENGTH:
            continue
        kind = "run" if "run" in key else "walk" if ("walk" in key or "hik" in key) else "ride" if ("cycl" in key or "bik" in key) else "cardio"
        item = {
            "id": f"garmin-{a.get('activityId')}",
            "date": str(a.get("startTimeLocal", ""))[:10],
            "type": kind,
            "name": a.get("activityName") or key.replace("_", " ").title(),
            "durationMin": round((a.get("duration") or 0) / 60),
            "source": "Garmin",
        }
        if a.get("distance"):
            item["distanceKm"] = round(a["distance"] / 1000, 2)
        if a.get("averageHR"):
            item["avgHr"] = round(a["averageHR"])
        if a.get("calories"):
            item["calories"] = round(a["calories"])  # Garmin's estimate for the whole activity, kcal
        out.append(item)
    return out


def hms_minutes(text):
    try:
        parts = [float(x) for x in str(text).split(":")]
    except ValueError:
        return None
    while len(parts) < 3:
        parts.insert(0, 0)
    return round(parts[0] * 60 + parts[1] + parts[2] / 60)


def lyfta_workouts(key: str, start: str, end: str) -> list:
    """Workouts from Lyfta's API (needs LYFTA_API_KEY), as Body Lab strength sessions."""
    out, page = [], 1
    while page <= 20:
        q = urllib.parse.urlencode({"limit": 100, "page": page, "from": start, "to": end})
        req = urllib.request.Request(f"{LYFTA_URL}?{q}", headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "body-lab-sync"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        for w in body.get("workouts") or []:
            unit = (w.get("weight_unit") or LYFTA_DEFAULT_UNIT).lower()
            sets = []
            for ex in w.get("exercises") or []:
                name = ex.get("excercise_name") or ex.get("exercise_name") or ex.get("name") or "Exercise"
                for st in ex.get("sets") or []:
                    if st.get("is_completed") is False or str(st.get("set_type_id")) in LYFTA_SKIP_SET_TYPES:
                        continue
                    try:
                        wt = float(st.get("weight") or 0)
                        reps = int(float(st.get("reps") or 0))
                    except ValueError:
                        continue
                    sets.append({"exercise": name, "reps": reps, "weightKg": round(wt / LB if unit == "lb" else wt, 2)})
            date = str(w.get("workout_perform_date") or "")[:10]
            if date and sets:
                out.append({"id": f"lyfta-{w.get('id')}", "date": date, "type": "strength", "name": w.get("title") or "Workout",
                            "durationMin": hms_minutes(w.get("workout_duration")), "source": "Lyfta", "sets": sets})
        if page >= int(body.get("total_pages") or 1):
            break
        page += 1
        time.sleep(1.1)  # Lyfta allows 60 requests a minute
    return out


def main():
    passphrase = os.environ.get("SYNC_PASSPHRASE")
    if not passphrase:
        sys.exit("SYNC_PASSPHRASE is not set (add it under Settings, Secrets and variables, Actions).")
    if not TOKENS.exists():
        sys.exit("tokens.enc is missing: run setup_login.py on your computer and upload it.")
    from garminconnect import Garmin, GarminConnectAuthenticationError

    tokens = decrypt(TOKENS.read_text(), passphrase)["tokens"]
    g = Garmin()
    try:
        g.login(tokens)
    except GarminConnectAuthenticationError as e:
        sys.exit(f"Garmin sign-in failed ({e}). Run setup_login.py again and upload the new tokens.enc.")

    old = decrypt(DATA.read_text(), passphrase) if DATA.exists() else {"daily": [], "activities": []}
    daily = {r["date"]: r for r in old.get("daily", []) if r.get("date")}
    today = dt.date.today()
    window = [(today - dt.timedelta(days=i)).isoformat() for i in range(KEEP_DAYS)]
    todo = window[:RECENT_DAYS] + [d for d in window[RECENT_DAYS:] if d not in daily][:BACKFILL_PER_RUN]

    print(f"Fetching {len(todo)} days")
    for d in todo:
        row = day_metrics(g, d)
        if row:
            daily.setdefault(d, {"date": d}).update(row)
        else:
            daily.setdefault(d, {"date": d})  # mark as tried so backfill moves on

    for d, rec in weigh_ins(g, window[-1], window[0]).items():
        daily.setdefault(d, {"date": d}).update(rec)

    acts = {a["id"]: a for a in old.get("activities", []) if a.get("id")}
    for a in activities(g, window[13], window[0]):
        acts[a["id"]] = a

    lyfta_key = os.environ.get("LYFTA_API_KEY", "").strip()
    if lyfta_key:
        have_lyfta = any(a.get("source") == "Lyfta" for a in acts.values())
        start = window[13] if have_lyfta else window[-1]
        try:
            fresh = lyfta_workouts(lyfta_key, start, window[0])
            acts = {k: a for k, a in acts.items() if not (a.get("source") == "Lyfta" and a["date"] >= start)}
            for a in fresh:
                acts[a["id"]] = a
            print(f"Lyfta: {len(fresh)} workouts since {start}.")
        except Exception as e:  # noqa: BLE001  Lyfta trouble must not stop the Garmin sync
            print(f"Lyfta skipped this run: {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr)

    cutoff = window[-1]
    out = {
        "source": "garmin",
        "daily": sorted((r for d, r in daily.items() if d >= cutoff), key=lambda r: r["date"]),
        "activities": sorted((a for a in acts.values() if a["date"] >= cutoff), key=lambda a: a["date"], reverse=True),
    }
    # Only rewrite files that changed, so the repository stays small.
    if {k: old.get(k) for k in out} != out:
        out["syncedAt"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        DATA.write_text(encrypt(out, passphrase))
        have = sum(1 for r in out["daily"] if len(r) > 1)
        print(f"New data: {have} days and {len(out['activities'])} activities saved.")
    else:
        print("No new data since the last run.")
    new_tokens = g.client.dumps()
    if new_tokens != tokens:
        TOKENS.write_text(encrypt({"tokens": new_tokens}, passphrase))
        print("Garmin sign-in token refreshed.")


if __name__ == "__main__":
    main()
