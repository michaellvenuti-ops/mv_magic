#!/usr/bin/env python3
"""Wide middle builds mined from the PC arbitrage pair states.

Michael's ask (2026-11-11): "build a wide middle out of every
arbitration alert" + "have pc do the scan as well". This scan reads
the pairs already banked by dh_arbitrage.py and dh_kalshi_poly_arb.py
(data/arbitrage-state.json, data/kalshi-poly-arb-state.json), groups
their legs by game + market, and assembles WIDE BUILDS: an Over leg at
a low line paired with an Under leg at a higher line (totals / props),
or the two spread legs whose both-win margin window is widest.

Qualifying bar (Michael's, set 2026-11-10/11; 2-number shapes added
2026-11-20):
  - both-win window of 3 to 5 numbers,
  - or a 2-number both-win window: NHL totals/spreads (Over X.5 /
    Under X+1.5; favorite -1.5 / dog +3.5) and totals in every league
    (NBA/NCAAB/NCAAF/NFL),
  - or a win+push-only pair (empty window, one or two push numbers):
    NHL Shape A (Over X / Under X+1, both whole numbers) generalized
    to totals in every league, plus the half-point/whole-number form
    (Over X.5 / Under X+1, push at X+1); NHL spreads on a genuine
    whole-number push pair (favorite -2 / dog +3). Props keep the
    3-5 bar (the grader cannot settle an empty-window prop),
  - balanced stakes scaled to ~$200 total (equal leg payouts),
  - worst miss at most $10 on the ~$200 balanced stakes (audit
    2026-11-30, item 10 miss cap; was ~$20.50, ~10% of $200).
    Re-grade: 1,098 builds, +$1,183.48 -> n=584, +$2,670.63
    (in-sample/optimistic; survives ex-freeroll and ex-GS/POR).
    No width bar is adopted (basketball w>=3 + football w>=5 fails
    ex-cluster) and NFL/NHL builds are NOT dropped.
  - both legs at standard books with American odds (exchange legs in
    cents are skipped in v1), no BroThrow / Fliff legs,
  - whole-number legs allowed since 2026-11-14 (Michael's tap): the
    push number is NOT a both-win number — window_ints() excludes it
    from the window — and it is labeled win+push in the build line
    ("push at N"); the grader already settles a pushed leg (stake
    back, other leg at its price),
  - game not started yet.

State: data/wide-builds-state.json. Banked: data/wide-builds-<date>.md
with an "N NEW wide builds" header + "NEW BUILD:" lines (the delivery
watcher's signal). Board: wide-builds-board-pc.html via
build_pc_boards.py. Read-only; never places a bet.
"""
import ast
import math
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
from config import DATA_DIR
from state import load_state, save_state

ET = ZoneInfo("America/New_York")
SCAN = "wide-builds"
SOURCES = ["arbitrage", "kalshi-poly-arb"]
TOTAL_STAKE = 200.0
# Audit 2026-11-30 (item 10): worst-miss cap. Only builds whose worst
# miss (min of miss_pl high/low on the ~$200 balanced stakes) is
# >= -$10 are taken. Was 20.50 (~10% of $200). Re-grade: 1,098
# builds, +$1,183.48 -> n=584, +$2,670.63 (in-sample/optimistic).
MAX_MISS = 10.00  # worst miss >= -$10
EXCLUDED_BOOKS = {"BroThrow", "Fliff"}

TOTAL_RE = re.compile(r"(?:Alt )?Total (Over|Under) (\d+(?:\.\d+)?)\s*$")
SPREAD_RE = re.compile(r"(?:Alt )?Spread (.+?) ([+-]\d+(?:\.\d+)?)\s*$")
PROP_OU_RE = re.compile(r"(.+?) (Over|Under) (\d+(?:\.\d+)?)\s*$")
PROP_ALT_RE = re.compile(r"(.+?) (\d+)\+\s*$")
PRICE_RE = re.compile(r"^[+-]?\d+$")
TODAY_TIME_RE = re.compile(r"(Today|Tomorrow) (\d+):(\d+) (AM|PM)")
DATED_TIME_RE = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(\d+)"
    r" (\d+):(\d+) (AM|PM)")
MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def dec(price):
    return 1.0 + (price / 100.0 if price > 0 else 100.0 / abs(price))


def parse_start(event_text, now):
    """Kickoff from the identity's date text; None when unparseable."""
    m = TODAY_TIME_RE.search(event_text)
    if m:
        base = now.date() + (timedelta(days=1) if m.group(1) == "Tomorrow"
                             else timedelta())
        hh = int(m.group(2)) % 12 + (12 if m.group(4) == "PM" else 0)
        return datetime(base.year, base.month, base.day, hh,
                        int(m.group(3)), tzinfo=ET)
    m = DATED_TIME_RE.search(event_text)
    if m:
        hh = int(m.group(3)) % 12 + (12 if m.group(5) == "PM" else 0)
        return datetime(now.year, MONTHS[m.group(1)], int(m.group(2)),
                        hh, int(m.group(4)), tzinfo=ET)
    return None


def period_of(seg):
    """Game period a market segment covers. Full-game is the default;
    quarter/half markets must never pool with full-game legs (WB-120,
    2026-11-14: a 3rd-quarter IND -1.5 leg paired with a full-game
    MIA +6 leg and shipped as a full-game spread middle — the old
    code only recognised 1st Half, so every other period collapsed
    into the full-game pool)."""
    if "1st Half" in seg or " 1H" in seg or seg.startswith("1H"):
        return "1H"
    if "2nd Half" in seg or " 2H" in seg or seg.startswith("2H"):
        return "2H"
    if "1st Quarter" in seg or " 1Q" in seg or seg.startswith("1Q"):
        return "1Q"
    if "2nd Quarter" in seg or " 2Q" in seg or seg.startswith("2Q"):
        return "2Q"
    if "3rd Quarter" in seg or " 3Q" in seg or seg.startswith("3Q"):
        return "3Q"
    if "4th Quarter" in seg or " 4Q" in seg or seg.startswith("4Q"):
        return "4Q"
    return "full"


def parse_leg(segment):
    """One market segment -> leg dict or None."""
    seg = segment.strip()
    period = period_of(seg)
    m = TOTAL_RE.search(seg)
    if m:
        return {"kind": "total", "side": m.group(1),
                "line": float(m.group(2)), "period": period}
    m = SPREAD_RE.search(seg)
    if m:
        return {"kind": "spread", "side": m.group(1).strip(),
                "line": float(m.group(2)), "period": period}
    m = PROP_ALT_RE.search(seg)
    if m and "Spread" not in seg and "Total" not in seg:
        grp = re.sub(r"^Alt ", "", m.group(1).strip())
        return {"kind": "prop", "side": "Over",
                "line": int(m.group(2)) - 0.5, "group": grp,
                "period": period}
    m = PROP_OU_RE.search(seg)
    if m and "Spread" not in seg and "Total" not in seg:
        grp = re.sub(r"^Alt ", "", m.group(1).strip())
        return {"kind": "prop", "side": m.group(2),
                "line": float(m.group(3)), "group": grp, "period": period}
    return None


MD_LINE_RE = re.compile(
    r"^(?:NEW|CHANGED) MIDDLE:\s*(?:CLEAN\s+)?(.+?)\s*::\s*(\{.+\})\s*$")
LEG_DICT_RE = re.compile(r"\{[^{}]*\}")
MIDDLES_SLUGS = ["game-middles", "prop-middles", "key-number-middles",
                 "basketball-key-middles", "sog-middles",
                 "team-total-middles", "nhl-totals-middles"]
# nhl-totals-middles has no producing script yet (2026-11-20):
# collect_legs skips the missing file, so the slug is safe to list
# now and starts feeding builds the day the script lands.


def parse_banked_legs(text):
    """Banked middles lines carry legs in one of two dict shapes:
    prop-middles banks {'leg1': {...}, 'leg2': {...}} (one dict);
    game/key/basketball-key bank {leg1} / {leg2} (two bare dicts).
    Returns {'leg1': ..., 'leg2': ...} or None. The old code only
    accepted the first shape, so the second silently literal_eval'd
    to a BinOp and EVERY game/key/basketball line was dropped — the
    middles-mining path banked nothing at all (found 2026-11-14 while
    fixing the integer-legs rule; only the arbitrage states fed the
    scan). SOG/team-total bank formatted strings, not dicts, so
    their lines stay unparsed here."""
    try:
        legs = ast.literal_eval(text)
        if isinstance(legs, dict) and legs.get("leg1") \
                and legs.get("leg2"):
            return legs
    except (ValueError, SyntaxError):
        pass
    try:
        parts = LEG_DICT_RE.findall(text)
        if len(parts) == 2:
            d1 = ast.literal_eval(parts[0])
            d2 = ast.literal_eval(parts[1])
            if isinstance(d1, dict) and isinstance(d2, dict):
                return {"leg1": d1, "leg2": d2}
    except (ValueError, SyntaxError):
        pass
    return None


def entries_to_groups(items):
    """items: (key, entry, src) triples -> grouped leg pools."""
    groups = {}
    for key, entry, src in items:
        if True:
            ident = key.split(" | ")[0]
            # Strip banked-line labels that precede the identity text
            # (SMALLER BETS tag, CLEAN tag, key-number "KEY n ...:"
            # label, basketball-key "LEAGUE MARKET ~pct%:" label, and
            # the trailing " window [...]" on basketball-key lines).
            ident = re.sub(r"^SMALLER BETS ", "", ident)
            ident = re.sub(r"^CLEAN ", "", ident)
            ident = re.sub(r"^KEY \d+ (?:WIN\+PUSH: |: )", "", ident)
            ident = re.sub(
                r"^[A-Z]+ (?:TOTAL|SPREAD) (?:~[\d.]+%|SPANKY baseline): ",
                "", ident)
            ident = re.sub(r"\s+window \[[^\]]*\]$", "", ident)
            segs = ident.split(" / ")
            if len(segs) < 2:
                continue
            event = segs[0]
            if any(s == "table" or s.startswith("table ")
                    for s in segs):
                # Banked middles lines carry the date twice:
                # "<head> / <date> / table / seg1 / seg2 / table ...".
                # The old segs[1:]-minus-table kept [date, seg1, seg2]
                # (3 elements), so EVERY .md line was dropped at the
                # len(markets) != 2 gate below (found 2026-11-22:
                # 0 of 123 Nov 22 + 0 of 394 Nov 21 lines survived).
                # Take the two segments right after the table marker
                # (which also appears as "table bar_chart"); if fewer
                # than two follow it, fall back to the old extraction
                # so no previously-kept shape is lost.
                ti = next(i for i, s in enumerate(segs)
                          if s == "table" or s.startswith("table "))
                markets = [s for s in segs[ti + 1:ti + 3]
                           if s != "table"]
                if len(markets) != 2:
                    markets = [s for s in segs[1:] if s != "table"]
            else:
                markets = [s for s in segs[1:] if s != "table"]
            if len(markets) != 2:
                continue
            for idx, seg in enumerate(markets):
                leg_meta = parse_leg(seg)
                leg = entry.get(f"leg{idx + 1}") or {}
                book = str(leg.get("book", "")).strip()
                price_s = str(leg.get("price", "")).strip()
                if not leg_meta or book in EXCLUDED_BOOKS:
                    continue
                if not PRICE_RE.match(price_s):
                    continue
                price = int(price_s)
                if abs(price) < 100:
                    continue
                # Whole-number legs allowed since 2026-11-14
                # (Michael's tap): the push number is excluded from
                # the strict both-win window by window_ints() and
                # labeled win+push in the build line.
                rec = {**leg_meta, "book": book, "price": price,
                       "event": event, "src": src}
                if leg_meta["kind"] == "total":
                    gk = ("total", event, leg_meta["period"])
                elif leg_meta["kind"] == "spread":
                    gk = ("spread", event, leg_meta["period"])
                else:
                    gk = ("prop", event, leg_meta["group"],
                          leg_meta["period"])
                pool = groups.setdefault(gk, {})
                pk = (rec["side"], rec["line"], book)
                if pk not in pool or src == "arbitrage":
                    pool[pk] = rec
    return groups


def collect_legs(now):
    """Leg pools from (a) the arbitrage pair states and (b) the
    middles scans' banked dated files (today + yesterday). The
    middles STATE files carry no identity text (dh_middles populates
    no game/player fields), so their dated .md lines — which carry
    the full identity + legs — are the minable source."""
    today = now.strftime("%Y-%m-%d")
    items = []
    for src in SOURCES:
        state = load_state(src)
        for key, entry in (state.get("entries") or {}).items():
            if isinstance(entry, dict) and \
                    entry.get("last_seen") == today:
                items.append((key, entry, src))
    for slug in MIDDLES_SLUGS:
        for day in (today, (now - timedelta(days=1)).strftime("%Y-%m-%d")):
            path = Path(DATA_DIR) / f"{slug}-{day}.md"
            if not path.exists():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Only the NEWEST run section per file: the middles files
            # append a section per run, and mining every section from
            # a whole day yields 100+ mechanical builds. The newest
            # section is the batch the delivery stream just showed —
            # the same set the delivery-side build rule works from.
            # wide_builds runs on the same 30-min cadence, so each
            # run gets mined once; state dedupe prevents re-banking.
            sections = re.split(r"^## ", text, flags=re.M)
            newest = sections[-1] if sections else ""
            for line in newest.splitlines():
                m = MD_LINE_RE.match(line.strip())
                if not m:
                    continue
                legs = parse_banked_legs(m.group(2))
                if legs:
                    items.append((m.group(1), legs, slug))
    return entries_to_groups(items)


def balanced(leg_a, leg_b):
    """Balanced ~$200 stakes; returns dict or None when the miss is
    too expensive / the land is not profitable. The miss bar is the
    audit 2026-11-30 item-10 cap: worst miss (min of miss_a/miss_b)
    must be >= -$10 (MAX_MISS)."""
    d1, d2 = dec(leg_a["price"]), dec(leg_b["price"])
    payout = TOTAL_STAKE / (1.0 / d1 + 1.0 / d2)
    s1 = round(payout / d1)
    s2 = round(TOTAL_STAKE - s1)
    if s1 <= 0 or s2 <= 0:
        return None
    pay1, pay2 = s1 * d1, s2 * d2
    land = pay1 + pay2 - TOTAL_STAKE
    miss_a = pay1 - TOTAL_STAKE  # leg A wins alone
    miss_b = pay2 - TOTAL_STAKE  # leg B wins alone
    if land <= 0 or -min(miss_a, miss_b) > MAX_MISS:
        return None
    return {"stakes": (s1, s2), "land": round(land, 2),
            "miss_a": round(miss_a, 2), "miss_b": round(miss_b, 2)}


def window_ints(lo_line, hi_line):
    lo = math.floor(lo_line) + 1
    hi = math.ceil(hi_line) - 1
    return list(range(lo, hi + 1)) if hi >= lo else []


def push_numbers(a_line, b_line):
    """Whole-number leg lines in the pair: landing exactly on one
    pushes that leg (stake back) while the other leg settles — a
    win+push outcome, never a both-win number. window_ints() already
    excludes these from the window; this labels them for the build
    line, the board, and the grader."""
    return sorted({int(l) for l in (a_line, b_line)
                   if float(l).is_integer()})


def qualifies_total(window, push):
    """Totals bar (2026-11-20, all leagues): the 3-5 number window,
    or a 2-number window (NHL Shape B: Over X.5 / Under X+1.5), or a
    win+push-only pair (empty window with >=1 push number — NHL
    Shape A: Over X / Under X+1 whole numbers, or a half-point Over
    with a whole-number Under one up, e.g. Over 147.5 / Under 148).
    The balanced miss bar applies to every shape."""
    if 3 <= len(window) <= 5:
        return True
    if len(window) == 2:
        return True
    if not window and push:
        return True
    return False


def qualifies_spread(window, push, is_nhl):
    """Spread bar: 3-5 numbers everywhere; NHL also qualifies at a
    2-number window (favorite -1.5 / dog +3.5) and on a genuine
    whole-number win+push pair (favorite -2 / dog +3, push at 2 and
    3). NOTE favorite -1.5 / dog +1.5 does NOT qualify: neither leg
    can push (both half-point lines) and no margin wins both ways —
    every margin is a single-leg win, i.e. a miss."""
    if 3 <= len(window) <= 5:
        return True
    if is_nhl:
        if len(window) == 2:
            return True
        if not window and push:
            return True
    return False


def pick_best(cands):
    """cands: (window, push, math_out, leg_a, leg_b). Prefer the widest
    qualifying window, then the most win+push numbers, then the
    cheapest worst-side miss."""
    if not cands:
        return None
    return max(cands, key=lambda c: (len(c[0]), len(c[1]),
                                     min(c[2]["miss_a"], c[2]["miss_b"]),
                                     c[2]["land"]))


def assemble(groups, now):
    builds = []
    for gk, pool in groups.items():
        legs = list(pool.values())
        kind = gk[0]
        event = gk[1]
        start = parse_start(event, now)
        if start is not None and start <= now:
            continue
        if kind in ("total", "prop"):
            overs = [l for l in legs if l["side"] == "Over"]
            unders = [l for l in legs if l["side"] == "Under"]
            cands = []
            for a in overs:
                for b in unders:
                    # Guard (2026-11-22): skip inverted totals — an
                    # Under line below the Over line leaves a dead
                    # zone (totals between them lose BOTH stakes, or
                    # a single push-loss) that balanced()'s quoted
                    # miss never mentions. Equality is the degenerate
                    # both-push case, already handled by push_profits.
                    if b["line"] < a["line"]:
                        continue
                    window = window_ints(a["line"], b["line"])
                    push = push_numbers(a["line"], b["line"])
                    if kind == "total":
                        if not qualifies_total(window, push):
                            continue
                    elif not (3 <= len(window) <= 5):
                        # Props keep the 3-5 bar: the grader settles
                        # only Total/Spread markets, so an
                        # empty-window prop could never be graded.
                        continue
                    math_out = balanced(a, b)
                    if math_out:
                        cands.append((window, push, math_out, a, b))
            best = pick_best(cands)
            if not best:
                continue
            window, push, math_out, a, b = best
            market = "Total" if kind == "total" else gk[2]
            builds.append(make_build(
                event, market, None,
                {"side": f"Over {a['line']:g}", "book": a["book"],
                 "price": a["price"]},
                {"side": f"Under {b['line']:g}", "book": b["book"],
                 "price": b["price"]},
                window, push, math_out, a, b, start,
                miss_low=math_out["miss_b"], miss_high=math_out["miss_a"]))
        else:  # spread
            favs = [l for l in legs if l["line"] < 0]
            dogs = [l for l in legs if l["line"] > 0]
            is_nhl = event.startswith("NHL")
            cands = []
            for fav in favs:
                for dog in dogs:
                    if fav["side"] == dog["side"]:
                        continue
                    window = window_ints(abs(fav["line"]), dog["line"])
                    push = push_numbers(abs(fav["line"]), dog["line"])
                    if not qualifies_spread(window, push, is_nhl):
                        continue
                    math_out = balanced(fav, dog)
                    if math_out:
                        cands.append((window, push, math_out, fav, dog))
            best = pick_best(cands)
            if not best:
                continue
            window, push, math_out, fav, dog = best
            builds.append(make_build(
                event, "Spread", fav["side"],
                {"side": f"{fav['side']} {fav['line']:+g}",
                 "book": fav["book"], "price": fav["price"]},
                {"side": f"{dog['side']} +{dog['line']:g}",
                 "book": dog["book"], "price": dog["price"]},
                window, push, math_out, fav, dog, start,
                miss_low=math_out["miss_b"], miss_high=math_out["miss_a"]))
    return builds


def make_build(event, market, margin_team, leg1, leg2, window, push,
               math_out, src_a, src_b, start, miss_low, miss_high):
    s1, s2 = math_out["stakes"]
    leg1 = {**leg1, "stake": float(s1)}
    leg2 = {**leg2, "stake": float(s2)}
    league = event.split(" ")[0] if event else ""
    srcs = sorted({src_a["src"], src_b["src"]})
    return {
        "game": event, "league": league,
        "game_date": (start.strftime("%Y-%m-%d") if start else
                      datetime.now(ET).strftime("%Y-%m-%d")),
        "tipoff_et": (start.strftime("%I:%M %p").lstrip("0") if start
                      else ""),
        "market": market, "margin_team": margin_team,
        "leg1": leg1, "leg2": leg2,
        "total_staked": TOTAL_STAKE, "window": window, "push": push,
        "miss_pl": {"low": miss_low, "high": miss_high},
        "land_profit": math_out["land"],
        "source_scan": (" + ".join(srcs)),
    }


DATE_TAIL_RE = re.compile(
    r"\s+(?:Today|Tomorrow)\s+\d+:\d+\s*[AP]M.*$|"
    r"\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d+"
    r"\s+\d+:\d+\s*[AP]M.*$")


def norm_event(event):
    """Event text without its date tail — the same game appears as
    'Today 8:15 PM' in one file and 'Nov-11 8:15 PM' in another."""
    return DATE_TAIL_RE.sub("", event).strip()


def build_key(b):
    return (f"{b['game']}|{b['market']}|{b['leg1']['side']}"
            f"|{b['leg2']['side']}")


def push_profits(b):
    """Profit when the final lands on each push number: the pushing
    leg's stake comes back, the other leg settles at its price.
    Returns {push_number: profit}; 0.00 when both legs push (the
    degenerate Over 6 / Under 6 case). Only quoted for empty-window
    builds — there both legs can never win together, so the
    balanced() 'land' figure can never occur and must not be quoted
    as the win."""
    legs = (b["leg1"], b["leg2"])
    lines = []
    for leg in legs:
        m = re.search(r"(-?\d+(?:\.\d+)?)\s*$", leg["side"])
        lines.append(abs(float(m.group(1))) if m else None)
    out = {}
    for p in (b.get("push") or []):
        pushers = [i for i, ln in enumerate(lines) if ln == float(p)]
        if len(pushers) == 2:
            out[p] = 0.0
        elif len(pushers) == 1:
            # Pushed leg's stake comes back (a wash); the profit is
            # just the winning leg's profit at its price.
            other = legs[1 - pushers[0]]
            out[p] = round(other["stake"] * (dec(other["price"]) - 1), 2)
        else:
            out[p] = None
    return out


def build_line(b):
    # Empty window = win+push-only build: name the push numbers
    # ("win+push at 6 and 7" / "win+push at 6") instead of leaving
    # "both win" with nothing after it.
    if b["window"]:
        win_txt = ("both win " +
                   ", ".join(str(w) for w in b["window"]))
        if b.get("push"):
            win_txt += (" — push at " +
                        ", ".join(str(p) for p in b["push"]))
    elif b.get("push"):
        nums = [str(p) for p in b["push"]]
        if len(nums) == 1:
            win_txt = "win+push at " + nums[0]
        elif len(nums) == 2:
            win_txt = "win+push at " + nums[0] + " and " + nums[1]
        else:
            win_txt = ("win+push at " + ", ".join(nums[:-1]) +
                       " and " + nums[-1])
    else:
        win_txt = "both win —"
    if not b["window"] and b.get("push"):
        # Win+push-only build: 'land' can never happen (both legs
        # cannot win together), so quote the push settlements.
        pls = push_profits(b)
        push_money = " / ".join(
            ("+$" if pls[p] >= 0 else "-$") + f"{abs(pls[p]):,.2f}"
            for p in b["push"] if pls.get(p) is not None)
        money_txt = f"push {push_money}"
    else:
        money_txt = f"land +${b['land_profit']:,.2f}"
    return (f"{b['game']} — {b['market']} — "
            f"{b['leg1']['side']} {b['leg1']['book']} "
            f"{b['leg1']['price']:+d} (${b['leg1']['stake']:,.0f}) / "
            f"{b['leg2']['side']} {b['leg2']['book']} "
            f"{b['leg2']['price']:+d} (${b['leg2']['stake']:,.0f}) — "
            f"{win_txt} — {money_txt}, "
            f"miss {b['miss_pl']['low']:+,.2f} / "
            f"{b['miss_pl']['high']:+,.2f} on ~$200 balanced")


def main():
    now = datetime.now(ET)
    today = now.strftime("%Y-%m-%d")
    groups = collect_legs(now)
    builds = assemble(groups, now)
    state = load_state(SCAN)
    entries = state.setdefault("entries", {})
    seen_windows = {(norm_event(v.get("game", "")), v.get("market"),
                     tuple(v.get("window") or []),
                     tuple(v.get("push") or []))
                    for v in entries.values() if isinstance(v, dict)}
    new_builds = []
    for b in builds:
        wkey = (norm_event(b["game"]), b["market"], tuple(b["window"]),
                tuple(b.get("push") or []))
        if wkey in seen_windows:
            continue  # same game+market+window via another line combo
        seen_windows.add(wkey)
        k = build_key(b)
        if k in entries:
            entries[k]["last_seen"] = today
        else:
            b["first_reported"] = now.isoformat(timespec="seconds")
            b["last_seen"] = today
            entries[k] = b
            new_builds.append(b)
    save_state(SCAN, state)

    stamp = now.isoformat(timespec="seconds")
    lines = [f"## {stamp} — wide-builds: "
             f"{len(new_builds)} NEW wide builds"]
    for b in new_builds:
        lines.append("NEW BUILD: " + build_line(b))
    lines.append("(end of new builds — full list below)")
    for k, b in entries.items():
        if isinstance(b, dict) and b.get("last_seen") == today:
            lines.append(build_line(b))
    out_path = Path(DATA_DIR) / f"{SCAN}-{today}.md"
    with open(out_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"wide_builds: {len(builds)} qualifying builds, "
          f"{len(new_builds)} NEW (banked {out_path.name})")
    for b in new_builds:
        print("NEW BUILD: " + build_line(b))


if __name__ == "__main__":
    main()
