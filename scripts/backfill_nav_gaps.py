"""
Backfill NAV history holes in existing public/nav/{code}.json files.

The daily updater (update_nav_daily.py) only ever APPENDS AMFI's single latest
date. So any day the scheduled run was skipped or failed (e.g. the 19-25 Aug
2026 AMFI endpoint outage) leaves a permanent hole in the series - those market
days are never recovered, which corrupts returns / day-change / rolling calcs.

This healer closes those holes. For each existing nav file it fetches the full
history from mfapi.in (authoritative, complete) and inserts any dates mfapi has
that we lack, from our earliest point onward. Existing values are preserved
(mfapi only fills missing dates), so it is idempotent and safe to run anytime.

Usage:
  python scripts/backfill_nav_gaps.py            # heal all files
  python scripts/backfill_nav_gaps.py --check    # dry-run: report holes, no writes
  python scripts/backfill_nav_gaps.py --code 120594   # single fund

When mfapi.in is down the run stops early instead of waiting on every fund (on
26 Dec 2026 a run hung for the whole 45-minute job limit). A short probe runs
first, and the scan stops after MAX_CONSECUTIVE_FAILURES failed funds in a row.
Either way it prints a warning, writes skipped=true to $GITHUB_OUTPUT so the
workflow commits nothing, and exits 0; the next weekly run tries again.
"""
import os, json, sys, time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from market_date import ist_today, is_usable_nav_date
from nav_corrections import correct_history

HERE = os.path.dirname(os.path.abspath(__file__))
NAV_DIR = os.path.abspath(os.path.join(HERE, "..", "public", "nav"))
MFAPI = "https://api.mfapi.in/mf/"
H = {"User-Agent": "Mozilla/5.0"}
CHECK_ONLY = "--check" in sys.argv
ONE_CODE = None
if "--code" in sys.argv:
    ONE_CODE = sys.argv[sys.argv.index("--code") + 1]

# Outage handling. A fund costs up to ATTEMPTS * TIMEOUT_S plus backoff when mfapi
# does not answer, so a full scan of about 1,000 funds could never finish.
TIMEOUT_S = 20
ATTEMPTS = 3
PROBE_TIMEOUT_S = 15
PROBE_ATTEMPTS = 2
PROBE_FUNDS = 2                 # a probe passes if any of these answers
MAX_CONSECUTIVE_FAILURES = 5


def fetch_history(code, today=None, timeout=TIMEOUT_S, attempts=ATTEMPTS):
    """Full NAV history from mfapi.in as {date_iso: nav}, with retries.

    Dates after `today` (default: the Indian market date) and malformed dates are
    dropped, so healing a hole can never append a future point."""
    today = today or ist_today()
    for attempt in range(attempts):
        if attempt:
            time.sleep(1 * (2 ** (attempt - 1)))
        try:
            req = urllib.request.Request(f"{MFAPI}{code}", headers=H)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if r.status != 200:
                    raise RuntimeError(r.status)
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            out = {}
            for p in data.get("data", []):
                try:
                    dd, mm, yyyy = p["date"].split("-")
                    nav = round(float(p["nav"]), 4)
                except Exception:
                    continue
                iso = f"{yyyy}-{mm}-{dd}"
                # Upper bound: never ingest a date past the Indian market date,
                # and never a malformed one. mfapi mirrors AMFI, which stamps
                # some liquid-fund NAVs with the next business day.
                if nav > 0 and is_usable_nav_date(iso, today):
                    out[iso] = nav
            # Verified unit splits: source history in today's units, like the stored file.
            return correct_history(code, out)
        except Exception:
            continue
    return None


def mfapi_reachable(codes, today=None):
    """True when mfapi.in returns a history for at least one of `codes`."""
    return any(fetch_history(code, today, timeout=PROBE_TIMEOUT_S, attempts=PROBE_ATTEMPTS)
               is not None for code in codes[:PROBE_FUNDS])


def skip_run(reason):
    """Stop without healing: warn, tell the workflow to commit nothing, exit 0."""
    print(f"::warning::mfapi.in {reason}; skipping the NAV heal. The next weekly run retries.")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write("skipped=true\n")
    sys.exit(0)


def main():
    if not os.path.isdir(NAV_DIR):
        print(f"ERROR: {NAV_DIR} not found")
        sys.exit(1)

    today = ist_today()
    files = sorted(f for f in os.listdir(NAV_DIR)
                   if f.endswith(".json") and f != "_manifest.json")
    if ONE_CODE:
        files = [f"{ONE_CODE}.json"]

    if not mfapi_reachable([fn[:-5] for fn in files], today):
        skip_run("is not answering")

    scanned = healed = holes_filled = failed = 0
    in_a_row = 0
    worst = []
    for i, fn in enumerate(files):
        path = os.path.join(NAV_DIR, fn)
        code = fn[:-5]
        try:
            j = json.load(open(path))
        except Exception:
            continue
        d, v = j.get("d") or [], j.get("v") or []
        if not d:
            continue
        scanned += 1
        have = dict(zip(d, v))
        first = d[0]

        hist = fetch_history(code, today)
        if hist is None:
            failed += 1
            in_a_row += 1
            if in_a_row >= MAX_CONSECUTIVE_FAILURES:
                # Files healed so far stay on the runner; the workflow commits
                # nothing, so a half-finished heal is never published.
                skip_run(f"stopped answering ({in_a_row} funds failed in a row "
                         f"after {scanned} scanned)")
            continue
        in_a_row = 0

        # dates mfapi has, at/after our earliest, that we are missing
        # fetch_history already bounds dates; re-checking here keeps the write
        # path itself the place the invariant is enforced.
        missing = sorted(dt for dt in hist
                         if dt >= first and dt not in have
                         and is_usable_nav_date(dt, today))
        if not missing:
            time.sleep(0.15)
            continue

        worst.append((len(missing), code))
        holes_filled += len(missing)
        healed += 1
        if CHECK_ONLY:
            time.sleep(0.15)
            continue

        for dt in missing:
            have[dt] = hist[dt]
        merged = sorted(have.items())          # chronological
        j["d"] = [dt for dt, _ in merged]
        j["v"] = [nav for _, nav in merged]
        j["u"] = j["d"][-1]
        json.dump(j, open(path, "w"), separators=(",", ":"))
        time.sleep(0.3)  # throttle mfapi
        if (i + 1) % 100 == 0:
            print(f"  {i+1}/{len(files)} scanned (healed {healed}, filled {holes_filled})")

    worst.sort(reverse=True)
    verb = "would fill" if CHECK_ONLY else "filled"
    print(f"\nScanned: {scanned} | files with holes: {healed} | "
          f"points {verb}: {holes_filled} | fetch-failed: {failed}")
    print("Worst 10:", worst[:10])
    if CHECK_ONLY and os.environ.get("GITHUB_ACTIONS") == "true" and healed:
        print(f"::warning::{healed} nav files have {holes_filled} missing points. "
              "Run `python scripts/backfill_nav_gaps.py` to heal them.")


if __name__ == "__main__":
    main()
