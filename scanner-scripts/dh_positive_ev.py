#!/usr/bin/env python3
"""DarkHorse +EV finder (PC port) with the INVERSE PASS.

Rules (identical to Chet's daily scan):
  - EV >= 5% as displayed,
  - BAND RULE: price -500..+500 INCLUSIVE only — outside the band a
    play is never logged (the band applies to the inverse price too),
  - event not started, NJ-placeable book, deduped,
  - RETIRED 2026-11-30 (model audit item 6): game-total UNDERs are
    NOT logged as regular plays (73 plays, 21-50, -$2,487.95 on the
    Nov 30 sheet snapshot). Prop UNDERs stay. The inverse pass is
    DECOUPLED: a retired UNDER still gets its reverse (Over) priced
    and logged, because the inverse game-total OVER book is working
    and the audit says to leave it alone — retiring the regular side
    must not silently kill the inverse side with it.
  - INVERSE PASS: for each logged regular play, price the REVERSE side
    of the same market at the same line via DarkHorse Browse Odds and
    record the best reverse price; reverse rows are marked INVERSE,
    with Fair/EV left BLANK — never invented.

OUTPUT: a CSV the user can import into the "Positive EV Tracker"
Google Sheet: data/positive-ev-<date>.csv with the sheet's columns
(Date, Event, Play, Book, Price, Fair Odds, EV %, Status) — regular
rows first, then INVERSE rows whose Notes read
"INVERSE of <play> (<book> <price>). Paper track only."
This script does NOT write to Google Sheets (no credentials on the
PC, by design). Paper track only — never places a bet.
State: data/positive-ev-state.json (dedupe). Banked list too.

MARKOUT AUDIT (P2, Risk Takers Ep 181 E1+E7): every newly logged play
(regular AND inverse) is also written to data/markouts-positive-ev.jsonl
as a `flag` event, then re-read ~60s later for a `markout60` event, and
closed (`close` event) by a later run once its event is no longer listed
in the finder. Markout = later implied % - flag implied % (percentage
points). Positive = the book's price SHORTENED after the flag — the edge
was real. Negative = adverse selection: the price lengthened, the flagged
price was a trap / the book was the stale side. Same sign convention as
the Kalshi scanner (its markout_cents are the same percentage-point
units). Open flags live in data/positive-ev-markout-state.json. The
weekly markout_review.py aggregates both logs; a source/market whose
average markout goes negative is a throttle/kill candidate. E7: when a
markout is negative, the review asks FIRST "what did the smarter player
know about game state?" — only after that "was I court-sided?".
The audit never breaks the scan: every markout step is best-effort and
swallows its own errors.
"""
import argparse
import csv
import json
import sys

from config import DATA_DIR
from dh_common import (FINDER_URLS, extract_rows, open_session,
                       parse_pair_row, signed_in)
from dh_pairs import legs_from_candidate
from odds_common import (bank, book_placeable, implied_pct, now_stamp,
                         parse_american, today_str)
from state import load_state, save_state

SCAN = "positive-ev"
MARKOUT_STATE = "positive-ev-markout"
MARKOUT_LOG = DATA_DIR / "markouts-positive-ev.jsonl"
MIN_EV = 5.0
BAND_LO, BAND_HI = -500, 500
COLUMNS = ["Date", "Event", "Play", "Book", "Price", "Fair Odds",
           "EV %", "Status", "Notes"]


def in_band(price):
    try:
        return BAND_LO <= int(price) <= BAND_HI
    except (TypeError, ValueError):
        return False


def is_game_total_under(play):
    """True for a game-total UNDER play (audit 2026-11-30 item 6).

    Classification reproduces the audit's grouping exactly, verified
    against the Nov 30 sheet snapshot: the play text contains "Total"
    and "Under", excluding tennis ("Match Games"). That grouping is 74
    rows / 73 settled, 21-50-2, -$2,487.95; all game totals 171 rows /
    170 settled, -$1,343.89 (audit -$1,343.91, 2c rounding). It
    includes full-game totals ("Total Under 43.5", "Alt Total Under
    132.5"), period totals ("1st Half Total Under 22.5") and corners
    ("Alt Total Corners Under 3.5") — all of which the audit counted
    as game totals. Prop UNDERs ("J. Slye Under 1.5 FGs Made") carry
    no "Total" and are NOT retired. The live scan's play text is the
    raw bet-cell side, so this is substring-based, not anchored.
    """
    p = play or ""
    return "Total" in p and "Under" in p and "Match Games" not in p


def parse_ev_rows(page):
    rows, _raw = extract_rows(page)
    plays = []
    for cells in rows:
        cand = parse_pair_row(cells)
        if not cand:
            continue
        legs = legs_from_candidate(cand)
        if not legs:
            continue
        leg = legs[0]
        ev = max(cand["pcts"]) if cand["pcts"] else None
        plays.append({"event": cells[0] if cells else "",
                      "play": leg["side"], "book": leg["book"],
                      "price": leg["price"], "ev_pct": ev})
    return plays


def best_reverse_price(page, play):
    """Browse Odds reverse-side price for the same line.
    Best-effort calibration: searches the Browse Odds table text for
    the event and returns the opposite side's best displayed price,
    or None when not offered — None means 'reverse not offered',
    never a guessed price."""
    rows, _raw = extract_rows(page)
    for cells in rows:
        joined = " | ".join(cells)
        if play["event"] and play["event"].split(" ")[0] in joined:
            cand = parse_pair_row(cells)
            if cand and len(cand["prices"]) >= 2:
                return str(cand["prices"][1])
    return None


# ------------------------------------------------------------------ markouts
# P2 markout audit (Risk Takers Ep 181, E1+E7). Pure helpers — unit-tested
# in test_markout_positive_ev.py; the browser re-reads live in main().


def markout_pts(prob_flag, prob_later):
    """Markout in percentage points: later implied % minus flag implied %.
    Positive = the book's price shortened after the flag (edge was real,
    market moved in the flagger's favour). Negative = adverse selection
    (price lengthened; the flagged price was a trap / the book was the
    stale side). None when either price is unknown."""
    if prob_flag is None or prob_later is None:
        return None
    return round(prob_later - prob_flag, 1)


def ev_flag_id(kind, event, play):
    return f"{kind}|{event}|{play}"


def append_markout_event(event):
    """Best-effort append to the markout log; never raises."""
    try:
        with open(MARKOUT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError as e:
        print(f"markout log write failed: {e}", file=sys.stderr)


def build_flag_record(kind, play, price, parent_id=None, ev_pct=None):
    """Open-flag record for the markout state file. `play` needs
    event/play/book; `price` is American odds (int or str)."""
    prob = implied_pct(parse_american(price))
    stamp = now_stamp()
    return {
        "flag_id": ev_flag_id(kind, play["event"], play["play"]),
        "source": kind,
        "flag_time": stamp,
        "event": play["event"], "play": play["play"],
        "book": play.get("book") or "",
        "price": price, "prob_flag": prob,
        "ev_pct": ev_pct,
        "parent_id": parent_id,
        "last_price": price, "last_prob": prob,
        "last_seen": stamp, "m60_done": False,
    }


def apply_markout60(mo_state, now_by_key, stamp):
    """Fill +60s markouts from a re-read. `now_by_key`: {flag_id: price}
    (None when the play vanished from the re-read). Appends markout60
    events, marks m60_done, refreshes last_seen. Returns the events.
    Mutates mo_state entries in place."""
    entries = mo_state.get("entries", {})
    events = []
    for fid, price in now_by_key.items():
        rec = entries.get(fid)
        if rec is None:
            continue
        rec["m60_done"] = True
        prob = implied_pct(parse_american(price)) if price is not None else None
        if price is None:
            ev = {"event": "markout60", "flag_id": fid,
                  "source": rec["source"], "time": stamp,
                  "price_60s": None, "prob_60s": None,
                  "markout_60s_pts": None,
                  "note": "play no longer listed at +60s (edge gone)"}
        else:
            mk = markout_pts(rec.get("prob_flag"), prob)
            rec["last_price"] = price
            rec["last_prob"] = prob
            rec["last_seen"] = stamp
            ev = {"event": "markout60", "flag_id": fid,
                  "source": rec["source"], "time": stamp,
                  "price_60s": price, "prob_60s": prob,
                  "markout_60s_pts": mk}
        events.append(ev)
        append_markout_event(ev)
    return events


def close_missing_flags(mo_state, todays, today):
    """Close open flags first logged before `today` whose (event, play)
    is no longer in today's finder rows. `todays`: {(event, play): price}
    from today's finder read. A flag still listed gets its last_seen /
    last price refreshed instead. An inverse flag closes with its parent.
    A flag's close price is its last observed pre-start price (the finder
    only lists unstarted events, so last_seen is always pre-start); the
    close event records last_seen so staleness is visible. Returns the
    close events. Mutates mo_state entries in place."""
    entries = mo_state.setdefault("entries", {})
    closed_events = []
    closed_ids = set()

    def do_close(rec, note=None):
        mk = markout_pts(rec.get("prob_flag"), rec.get("last_prob"))
        ev = {"event": "close", "flag_id": rec["flag_id"],
              "source": rec["source"], "time": now_stamp(),
              "price_close": rec.get("last_price"),
              "prob_close": rec.get("last_prob"),
              "markout_close_pts": mk,
              "last_seen": rec.get("last_seen")}
        if note:
            ev["note"] = note
        closed_events.append(ev)
        closed_ids.add(rec["flag_id"])

    for fid in list(entries):
        rec = entries[fid]
        if rec.get("source") != "positive-ev":
            continue
        if (rec.get("flag_time") or "")[:10] >= today:
            continue
        key = (rec.get("event"), rec.get("play"))
        if key in todays:
            price = todays[key]
            rec["last_price"] = price
            rec["last_prob"] = implied_pct(parse_american(price))
            rec["last_seen"] = now_stamp()
            continue
        do_close(rec)
    for fid in list(entries):
        rec = entries[fid]
        if rec.get("source") != "positive-ev-inverse":
            continue
        if (rec.get("flag_time") or "")[:10] >= today:
            continue
        if rec.get("parent_id") in closed_ids \
                or rec.get("parent_id") not in entries:
            do_close(rec, note="closed with parent regular flag")
    for fid in closed_ids:
        entries.pop(fid, None)
    return closed_events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump", action="store_true")
    args = ap.parse_args()
    state = load_state(SCAN)
    pw, ctx = open_session()
    try:
        page = ctx.new_page()
        # Gate on the SESSION via the middles finder — the page
        # dh_common.signed_in was calibrated on. The /positive-ev
        # page never satisfies the gate in this profile (its SPA
        # stays a shell through the gate's full 45s poll), so gating
        # on it skipped every run Nov 5-10 while middles/arbitrage/
        # low-holds passed minutes apart in the same profile. After
        # the session gate, navigate to the +EV finder and judge it
        # by table rows; no rows = loud failure with a body dump,
        # never a silent skip. (Fix drafted Nov 10, 2026.)
        if not signed_in(page, FINDER_URLS["middles"]):
            print("DarkHorse check unavailable (signed out) — "
                  "positive-ev skipped, no prices invented.")
            return 0
        page.goto(FINDER_URLS["positive_ev"], timeout=60000,
                  wait_until="domcontentloaded")
        try:
            page.wait_for_function(
                "document.querySelectorAll('table tr').length > 5",
                timeout=60000)
        except Exception:  # noqa: BLE001 - judged by the count below
            pass
        if page.locator("table tr").count() == 0:
            dump_path = DATA_DIR / f"dump-positive-ev-{today_str()}.txt"
            with open(dump_path, "w", encoding="utf-8") as fh:
                fh.write(page.locator("body").inner_text(timeout=20000))
            print("positive-ev: session OK but the +EV finder rendered "
                  f"no table rows — body dumped to {dump_path}. "
                  "No prices invented.", file=sys.stderr)
            return 2
        plays = parse_ev_rows(page)
        # P2 markout audit: close flags from earlier days whose events are
        # no longer listed in the finder (their close price is the last
        # pre-start price seen). Never breaks the scan.
        mo_state = load_state(MARKOUT_STATE)
        try:
            todays = {}
            for _p in plays:
                _price = parse_american(_p.get("price"))
                if _price is not None:
                    todays[(_p.get("event"), _p.get("play"))] = _price
            _closed = close_missing_flags(mo_state, todays, today_str())
            for _ev in _closed:
                append_markout_event(_ev)
            if _closed:
                print(f"markouts: {len(_closed)} flag(s) closed "
                      f"(event no longer listed)", flush=True)
        except Exception as e:  # noqa: BLE001 - audit never breaks the scan
            print(f"markout close pass failed: {e}", file=sys.stderr)
        save_state(MARKOUT_STATE, mo_state)
        kept = []
        retired_under = []  # game-total UNDERs: retired from regular
        # logging (audit item 6) but still run through the inverse pass
        # below, so their inverse OVERs keep being priced/logged.
        for play in plays:
            if play["ev_pct"] is None or play["ev_pct"] < MIN_EV:
                continue
            if not in_band(play["price"]) or not book_placeable(play["book"]):
                continue
            key = f"{play['event']} | {play['play']}"
            if key in state["entries"]:
                continue
            if key in state.get("retired_game_total_unders", {}):
                continue
            if is_game_total_under(play["play"]):
                state.setdefault("retired_game_total_unders", {})[key] = {
                    **play, "first_logged": now_stamp(),
                    "retired_reason": ("game-total UNDER retired "
                                       "2026-11-30 (audit item 6); "
                                       "inverse still tracked")}
                retired_under.append(play)
                continue
            state["entries"][key] = {**play, "first_logged": now_stamp()}
            kept.append(play)
        # P2 markout audit: flag the newly logged regular plays, then
        # re-read the finder ~60s later for the markout.
        new_regular_ids = []
        try:
            for play in kept:
                rec = build_flag_record("positive-ev", play, play["price"],
                                        ev_pct=play.get("ev_pct"))
                mo_state["entries"][rec["flag_id"]] = rec
                append_markout_event({"event": "flag", **rec})
                new_regular_ids.append(rec["flag_id"])
            save_state(MARKOUT_STATE, mo_state)
        except Exception as e:  # noqa: BLE001 - audit never breaks the scan
            print(f"markout flag failed: {e}", file=sys.stderr)
        if new_regular_ids:
            try:
                page.wait_for_timeout(60000)
                page.goto(FINDER_URLS["positive_ev"], timeout=60000,
                          wait_until="domcontentloaded")
                try:
                    page.wait_for_function(
                        "document.querySelectorAll('table tr').length > 5",
                        timeout=60000)
                except Exception:
                    pass
                now_by_key = {}
                if page.locator("table tr").count() > 0:
                    for _p in parse_ev_rows(page):
                        _fid = ev_flag_id("positive-ev", _p.get("event"),
                                          _p.get("play"))
                        if _fid in mo_state.get("entries", {}):
                            now_by_key[_fid] = _p.get("price")
                for _fid in new_regular_ids:
                    now_by_key.setdefault(_fid, None)
                apply_markout60(mo_state, now_by_key, now_stamp())
                save_state(MARKOUT_STATE, mo_state)
            except Exception as e:  # noqa: BLE001
                print(f"markout +60s re-read failed: {e}", file=sys.stderr)
        # Inverse pass on Browse Odds.
        page.goto(FINDER_URLS["browse_odds"], timeout=60000,
                  wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        out_rows = []
        inverse_pending = []  # (parent play, inverse flag_id) for +60s
        # Inverse pass runs over regular plays AND retired game-total
        # UNDERs (decoupled, audit item 6): a retired UNDER gets no
        # regular CSV row, but its reverse Over is still priced/logged.
        for play, is_retired in ([(p, False) for p in kept]
                                 + [(p, True) for p in retired_under]):
            if not is_retired:
                out_rows.append([today_str(), play["event"], play["play"],
                                 play["book"], play["price"], "",
                                 play["ev_pct"], "PENDING", ""])
            rev = best_reverse_price(page, play)
            if rev is None:
                print(f"INVERSE: {play['play']} — reverse not offered")
                continue
            note = (f"INVERSE of {play['play']} ({play['book']} "
                    f"{play['price']}). Paper track only.")
            if not in_band(rev):
                print(f"INVERSE: {play['play']} — reverse {rev} outside "
                      f"band — shown, not logged")
                continue
            out_rows.append([today_str(), play["event"],
                             f"REVERSE of {play['play']}", "", rev, "",
                             "", "PENDING", note])
            # P2 markout audit: flag the inverse row too.
            try:
                parent_id = ev_flag_id("positive-ev", play["event"],
                                       play["play"])
                irec = build_flag_record(
                    "positive-ev-inverse",
                    {"event": play["event"],
                     "play": f"REVERSE of {play['play']}"},
                    rev, parent_id=parent_id)
                mo_state["entries"][irec["flag_id"]] = irec
                append_markout_event({"event": "flag", **irec})
                inverse_pending.append((play, irec["flag_id"]))
            except Exception as e:  # noqa: BLE001
                print(f"markout inverse flag failed: {e}", file=sys.stderr)
        if inverse_pending:
            # P2 markout audit: re-read Browse Odds ~60s later for the
            # inverse markouts.
            try:
                page.wait_for_timeout(60000)
                page.goto(FINDER_URLS["browse_odds"], timeout=60000,
                          wait_until="domcontentloaded")
                page.wait_for_timeout(4000)
                now_by_key = {}
                for _play, _fid in inverse_pending:
                    now_by_key[_fid] = best_reverse_price(page, _play)
                apply_markout60(mo_state, now_by_key, now_stamp())
            except Exception as e:  # noqa: BLE001
                print(f"markout inverse +60s failed: {e}", file=sys.stderr)
        save_state(MARKOUT_STATE, mo_state)
        save_state(SCAN, state)
        csv_path = DATA_DIR / f"positive-ev-{today_str()}.csv"
        if out_rows:
            with open(csv_path, "w", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(COLUMNS)
                writer.writerows(out_rows)
        bank(SCAN, [f"## {now_stamp()} — +EV: {len(kept)} new plays "
                    f"logged ({len(retired_under)} game-total UNDERs "
                    f"retired from regular logging, audit item 6 — "
                    f"inverse still tracked); CSV rows: {len(out_rows)} "
                    f"-> {csv_path}",
                    f"markouts: {len(new_regular_ids)} regular + "
                    f"{len(inverse_pending)} inverse flags logged; "
                    f"+60s filled (see data/markouts-positive-ev.jsonl)"])
        print(f"positive-ev: {len(kept)} new plays "
              f"({len(retired_under)} game-total UNDERs retired, "
              f"inverse still tracked); "
              f"{len(out_rows)} CSV rows (regular + inverse) in "
              f"{csv_path}. Import into the Positive EV Tracker sheet.")
        return 0
    finally:
        ctx.close()
        pw.stop()


if __name__ == "__main__":
    sys.exit(main())
