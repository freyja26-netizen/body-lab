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
import logging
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
BACKFILL_PER_RUN = 10  # older unfinished days fetched per run, up to KEEP_DAYS
MAX_TRIES = 5          # after this many failed tries an older day is left as it is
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


logging.getLogger("garminconnect").setLevel(logging.CRITICAL)  # run logs are public; its messages can include the profile name

STATS = {"ok": 0, "failed": 0, "errors": []}


def err_code(e) -> str:
    """A short fixed code. Garmin's full error text can contain the profile name, and logs and status.json are public."""
    name = type(e).__name__
    status = getattr(getattr(e, "response", None), "status_code", None)
    if "Authentication" in name or status in (401, 403):
        return "auth"
    if "TooManyRequests" in name or status == 429:
        return "rate-limit"
    if isinstance(status, int):
        return f"http-{status}"
    return "network" if "Connection" in name or "Timeout" in name else "unexpected-reply"


def call(fn, *args):
    """One Garmin call; a missing day or odd response is skipped, not fatal, but counted."""
    from garminconnect import GarminConnectAuthenticationError, GarminConnectNotFoundError, GarminConnectTooManyRequestsError
    time.sleep(PAUSE)
    try:
        res = fn(*args)
        STATS["ok"] += 1
        return res
    except (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError):
        raise
    except GarminConnectNotFoundError:
        STATS["ok"] += 1  # Garmin answered: there is nothing for that day
        return None
    except Exception as e:  # noqa: BLE001
        STATS["failed"] += 1
        msg = err_code(e)
        if msg not in STATS["errors"]:
            STATS["errors"].append(msg)
        print(f"  skipped {getattr(fn, '__name__', fn)}{args}: {msg}", file=sys.stderr)
        return None


def write_status(result: str, note: str = "") -> None:
    """status.json is NOT encrypted: it holds only times and counts, so the page can say when Garmin was last checked."""
    import subprocess
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    path = HERE / "status.json"
    try:
        last_ok = json.loads(path.read_text()).get("lastOkAt")
    except (OSError, ValueError, AttributeError):
        last_ok = None
    if result in ("new-data", "no-new-data"):
        last_ok = now
    st = {"checkedAt": now, "lastOkAt": last_ok, "result": result,
          "garminCallsOk": STATS["ok"], "garminCallsFailed": STATS["failed"], "codes": note}
    path.write_text(json.dumps(st, indent=1))
    # stage it here so the workflow's existing commit step picks it up (no workflow edit needed)
    subprocess.run(["git", "add", "status.json"], check=False)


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
    v = dig(summary, "totalSteps")
    if v is not None:
        row["steps"] = int(v)  # 0 is a real zero; a missing value stays missing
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


def watch_lifts(found: list) -> dict:
    """Per day, the calories and minutes of strength sessions recorded on the watch.
    The exercises come from Hevy/Lyfta, so these are kept apart and never shown as a second workout."""
    out = {}
    for a in found:
        key = (dig(a, "activityType", "typeKey") or "").lower()
        d = str(a.get("startTimeLocal", ""))[:10]
        if key in STRENGTH and d and a.get("calories"):
            r = out.setdefault(d, {"liftKcal": 0, "liftMin": 0})
            r["liftKcal"] += round(a["calories"])
            r["liftMin"] += round((a.get("duration") or 0) / 60)
    return out


def activities(found: list) -> list:
    out = []
    for a in found:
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
    from garminconnect import Garmin, GarminConnectAuthenticationError, GarminConnectTooManyRequestsError

    tokens = decrypt(TOKENS.read_text(), passphrase)["tokens"]
    g = Garmin()
    try:
        g.login(tokens)
    except GarminConnectAuthenticationError as e:
        write_status("signin-failed", err_code(e))
        sys.exit(f"Garmin sign-in failed ({err_code(e)}). Run setup_login.py again and upload the new tokens.enc.")

    old = decrypt(DATA.read_text(), passphrase) if DATA.exists() else {"daily": [], "activities": []}
    # copies: editing the old rows in place would hide the change from the "changed" check below
    daily = {r["date"]: dict(r) for r in old.get("daily", []) if r.get("date")}
    today = dt.date.today()
    window = [(today - dt.timedelta(days=i)).isoformat() for i in range(KEEP_DAYS)]
    # "done" is set once every request for an older day was answered; "tries" counts the runs that failed for it
    older = [d for d in window[RECENT_DAYS:] if not daily.get(d, {}).get("done") and daily.get(d, {}).get("tries", 0) < MAX_TRIES]
    older.sort(key=lambda d: daily.get(d, {}).get("tries", 0))  # untried days first, newest first within each group
    todo = window[:RECENT_DAYS] + older[:BACKFILL_PER_RUN]

    print(f"Fetching {len(todo)} days")
    all_acts = bool(old.get("activitiesComplete"))  # the first run fetches the whole history, later runs the last 14 days
    acts = {a["id"]: a for a in old.get("activities", []) if a.get("id")}
    limited, missed = False, []
    try:
        for d in todo:
            failed_before = STATS["failed"]
            got = day_metrics(g, d)
            rec = daily.setdefault(d, {"date": d})
            rec.update(got)
            if d in window[:RECENT_DAYS]:
                continue  # still filling in; fetched again next run
            if STATS["failed"] == failed_before:
                rec["done"] = 1
                rec.pop("tries", None)
            else:
                missed.append(rec)
        if STATS["ok"]:  # a full outage is not held against any day
            for rec in missed:
                rec["tries"] = rec.get("tries", 0) + 1

        for d, rec in weigh_ins(g, window[-1], window[0]).items():
            daily.setdefault(d, {"date": d}).update(rec)

        start = window[13] if all_acts else window[-1]
        found = call(g.get_activities_by_date, start, window[0])
        if found is not None:  # None means the request failed, which is different from "no activities"
            for a in activities(found):
                acts[a["id"]] = a
            lifts = watch_lifts(found)
            for d, rec in daily.items():
                if d >= start:
                    rec.pop("liftKcal", None)
                    rec.pop("liftMin", None)
            for d, rec in lifts.items():
                daily.setdefault(d, {"date": d}).update(rec)
            all_acts = True
    except GarminConnectTooManyRequestsError:
        limited = True
    except GarminConnectAuthenticationError as e:
        write_status("signin-failed", err_code(e))
        sys.exit("Garmin stopped accepting the sign-in. Run setup_login.py again and upload the new tokens.enc.")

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
        "activitiesComplete": all_acts,
        "daily": sorted((r for d, r in daily.items() if d >= cutoff), key=lambda r: r["date"]),
        "activities": sorted((a for a in acts.values() if a["date"] >= cutoff), key=lambda a: a["date"], reverse=True),
    }
    # Only rewrite files that changed, so the repository stays small.
    changed = {k: old.get(k) for k in out} != out
    if changed:
        out["syncedAt"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        DATA.write_text(encrypt(out, passphrase))
        have = sum(1 for r in out["daily"] if set(r) - {"date", "done", "tries"})
        print(f"New data: {have} days and {len(out['activities'])} activities saved.")
    else:
        print("No new data since the last run.")
    newest = max((r["date"] for r in out["daily"] if r.get("sleepScore") is not None or r.get("restingHr") is not None), default="none")
    print(f"Garmin calls: {STATS['ok']} answered, {STATS['failed']} failed. Newest day with watch data: {newest}.")
    if STATS["failed"] and not STATS["ok"]:
        write_status("garmin-error", "; ".join(STATS["errors"]))
        sys.exit("Every Garmin request failed this run: " + "; ".join(STATS["errors"]))
    if limited:
        print("Garmin asked us to slow down, so this run stopped early. What it got is saved; the next run continues.")
        write_status("rate-limited", "rate-limit")
    else:
        write_status("new-data" if changed else "no-new-data", "; ".join(STATS["errors"]))
    new_tokens = g.client.dumps()
    if new_tokens != tokens:
        TOKENS.write_text(encrypt({"tokens": new_tokens}, passphrase))
        print("Garmin sign-in token refreshed.")


if __name__ == "__main__":
    main()
