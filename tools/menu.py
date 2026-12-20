#!/usr/bin/env python3
"""Build menu.json: healthy breakfast, lunch and dinner for every day this week, with kcal, cost and a shopping list.

Runs every day after tools/scrape.py.
- On the first run of an ISO week it picks 21 different recipes from recipes.json: seven breakfasts and, for lunch
  and dinner, the weekly pattern in recipes.json (fish 3 times, chicken 4, pork/beef/lamb 5, eggs or beans 2).
  Weekday meals are kept quick, the same main ingredient is not repeated within the week where possible, and last
  week's recipes are avoided. Offers do not influence the choice. The picks are kept for the rest of the week.
- Every run it re-matches ingredients against data.json, scales portions for two people, estimates kcal, protein
  and cost, and builds a shopping list grouped by store (an ingredient on sale nearby is bought there).
- Regular prices come from Willys' online shop when that lookup works (cached in prices.json for a week),
  otherwise from the estimates in recipes.json.
"""
import json, os, random, re, statistics, sys, time, urllib.parse, urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
WD = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
MEALS = ("breakfast", "lunch", "dinner")
ML = {"breakfast": "早", "lunch": "午", "dinner": "晚"}
MEMBER = re.compile(r"(willys plus|plus-pris|medlem|ica-kort|stammis|klubbpris|lidl plus|mer för medlemmar)", re.I)
NUM = r"(\d[\d\s]*(?:[.,]\d+)?)"


def log(*a):
    print(*a, file=sys.stderr)


def now_se():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Stockholm"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=1)))


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def num(s):
    try:
        return float(str(s).replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except Exception:
        return None


# ---------------------------------------------------------------- prices of offers
def size_kg(text):
    """'500 g', 'ca 600-700 g', '4x125 g', '1,5 l', '33 cl', '2,5 dl' -> kg (litres count as kg)."""
    t = str(text or "").lower().replace(",", ".")
    conv = {"g": .001, "kg": 1, "ml": .001, "cl": .01, "dl": .1, "l": 1}
    m = re.search(r"(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*(kg|g|ml|cl|dl|l)\b", t)
    if m:
        return int(m.group(1)) * float(m.group(2)) * conv[m.group(3)]
    m = re.search(r"(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?\s*(kg|g|ml|cl|dl|l)\b", t)
    if m:
        lo = float(m.group(1)); hi = float(m.group(2) or m.group(1))
        return (lo + hi) / 2 * conv[m.group(3)]
    return None


def pieces(text):
    m = re.search(r"(\d+)\s*(-p\b|-pack|st\b|-st\b|p\b)", str(text or "").lower())
    return int(m.group(1)) if m else None


def offer_price(pr):
    """Price label -> (value, unit): unit is 'each', 'kg', 'hg' or 'l'."""
    p = str(pr or "")
    m = re.search(r"(\d+)\s*för\s*" + NUM, p, re.I)
    if m:
        v = num(m.group(2))
        return (v / int(m.group(1)), "each") if v else (None, None)
    m = re.search(NUM + r"\s*/\s*(kg|hg|l|st|frp|förp)\b", p, re.I)
    if m:
        v = num(m.group(1)); u = m.group(2).lower()
        return v, ("each" if u in ("st", "frp", "förp") else u)
    return None, None


def unit_price(o, unit):
    """kr per kg (unit 'g') or per piece (unit 'st') for one offer, or None if it can't be worked out."""
    cp = o.get("cp") or ""
    if unit == "g":
        m = re.search(NUM + r"(?:\s*-\s*" + NUM + r")?\s*/\s*(kg|l|hg)\b", cp, re.I)
        if m:
            a = num(m.group(1)); b = num(m.group(2)) if m.group(2) else a
            if a:
                return (a + b) / 2 * (10 if m.group(3).lower() == "hg" else 1)
        v, u = offer_price(o.get("pr"))
        if v and u in ("kg", "l"):
            return v
        if v and u == "hg":
            return v * 10
        if v and u == "each":
            kg = size_kg(o.get("v")) or size_kg(o.get("s"))
            return v / kg if kg else None
        return None
    m = re.search(NUM + r"\s*/\s*st\b", cp, re.I)
    if m and num(m.group(1)):
        return num(m.group(1))
    v, u = offer_price(o.get("pr"))
    if not v or u != "each":
        return None
    if re.search(r"/\s*st\b", o.get("pr") or "", re.I) or re.search(r"\d\s*för", o.get("pr") or "", re.I):
        return v
    n = pieces(o.get("v")) or pieces(o.get("s"))
    return v / n if n else None


# ---------------------------------------------------------------- regular prices from Willys
def willys_kr_kg(p):
    cpu = str(p.get("comparePriceUnit") or "").lower()
    if p.get("comparePrice") and cpu in ("kg", "l"):
        v = num(re.sub(r"[^\d,.\s]", "", str(p["comparePrice"])))
        if v:
            return v
    pv = p.get("priceValue")
    if not isinstance(pv, (int, float)):
        pv = num(re.sub(r"[^\d,.\s]", "", str(p.get("price") or "")))
    if not pv:
        return None
    if "kg" in str(p.get("priceUnit") or "").lower():
        return pv
    kg = size_kg(p.get("displayVolume"))
    return pv / kg if kg else None


METHOD = "standard-option-v2"  # bump to force a refresh when the price rule changes


def refresh_refs(ingredients, path="prices.json", max_age_days=6):
    cache = load(path, {})
    try:
        age = now_se() - datetime.fromisoformat(cache.get("at"))
        wanted = sorted(i for i, ing in ingredients.items() if ing["u"] == "g" and ing.get("wq"))
        if (age < timedelta(days=max_age_days) and cache.get("items") and cache.get("method") == METHOD
                and set(wanted) <= set(cache.get("tried") or [])):
            return cache
    except Exception:
        pass
    items, errors, tried = {}, 0, 0
    for iid, ing in ingredients.items():
        if ing["u"] != "g" or not ing.get("wq"):
            continue
        tried += 1
        url = "https://www.willys.se/search?" + urllib.parse.urlencode({"q": ing["wq"], "size": 30})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                res = json.load(r).get("results") or []
        except Exception as e:
            errors += 1
            log("  willys lookup failed:", ing["wq"], e)
            if errors >= 3 and errors == tried:
                break  # no network to Willys here; keep the old cache
            continue
        vals = []
        for p in res:
            name = str(p.get("name") or "").lower()
            if not re.search(ing["m"], name) or (ing.get("x") and re.search(ing["x"], name)):
                continue
            v = willys_kr_kg(p)
            if v:
                vals.append(v)
        if len(vals) >= 2:
            # the standard option people usually buy, not organic or premium: the lower quartile
            vals.sort()
            pick = vals[0] if len(vals) < 4 else vals[len(vals) // 4]
            if 0.5 * ing["ref"] <= pick <= 2 * ing["ref"]:
                items[iid] = {"kr_kg": round(pick, 1), "n": len(vals), "median": round(statistics.median(vals), 1)}
            else:
                log(f"  {iid}: Willys price {pick:.0f} kr/kg looks off next to {ing['ref']}; using the estimate")
        time.sleep(0.7)
    if not items:
        return cache if cache.get("items") else {"at": None, "items": {}}
    tried_ids = sorted(i for i, ing in ingredients.items() if ing["u"] == "g" and ing.get("wq"))
    out = {"at": now_se().isoformat(timespec="minutes"), "source": "willys.se", "method": METHOD, "tried": tried_ids, "items": items}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    log(f"  regular prices from Willys for {len(items)} ingredients")
    return out


# ---------------------------------------------------------------- matching offers to ingredients
def match_offers(ingredients, data):
    out = {iid: [] for iid in ingredients}
    for s in data.get("stores", []):
        for o in s.get("items", []):
            t = str(o.get("t") or "").lower()
            for iid, ing in ingredients.items():
                if o.get("g") not in ing["g"] or not re.search(ing["m"], t):
                    continue
                if ing.get("x") and re.search(ing["x"], t):
                    continue
                out[iid].append({
                    "sid": s["id"], "store": s["name"], "chain": s.get("chain", ""), "km": s.get("km"),
                    "t": o.get("t"), "br": o.get("br", ""), "v": o.get("v") or "", "pr": o.get("pr"),
                    "cp": o.get("cp", ""), "up": unit_price(o, ing["u"]),
                    "member": bool(o.get("member")) or bool(MEMBER.search(f"{o.get('cond', '')} {o.get('disc', '')}")),
                    "cond": o.get("cond", ""), "to": o.get("to"),
                })
    return out


def usable(deals, ref):
    return [d for d in deals if d["up"] and 0.25 * ref <= d["up"] <= 3 * ref]


def best_deal(deals, ref, only_store=None):
    c = [d for d in usable(deals, ref) if d["up"] < ref * 0.98 and (only_store is None or d["sid"] == only_store)]
    return min(c, key=lambda d: d["up"] * (1 + 0.04 * (d["km"] or 5))) if c else None


# ---------------------------------------------------------------- amounts
def round_qty(iid, ing, q):
    if ing["u"] == "st":
        if iid in ("avokado", "citron", "dill"):
            return max(0.5, round(q * 2) / 2)
        return max(1, round(q))
    step = 5 if q < 30 else 10 if q < 200 else 25
    return max(step, round(q / step) * step)


def frac(x):
    whole, half = int(x), (x - int(x)) >= 0.5
    if whole == 0:
        return "½" if half else "0"
    return f"{whole}½" if half else str(whole)


def disp_qty(iid, ing, q):
    if ing["u"] == "st":
        return f"{frac(q)} {ing.get('uw', '个')}"
    if ing.get("vol"):  # milk and cream: shown as volume
        return f"{q / 1000:.1f}".rstrip("0").rstrip(".") + " 升" if q >= 1000 else f"{q:g} ml"
    s = f"{q / 1000:.2f}".rstrip("0").rstrip(".") + " kg" if q >= 1000 else f"{q:g} g"
    if ing.get("pc"):
        s += f"（约 {frac(max(0.5, round(q / ing['pc'] * 2) / 2))} {ing.get('uw', '个')}）"
    elif ing.get("tbsp"):
        s += f"（约 {frac(round(q / ing['tbsp'] * 2) / 2)} 汤匙）"
    elif iid == "vitlok":
        s += f"（约 {max(1, round(q / 5))} 瓣）"
    return s


def amount_factor(ing, q):
    return q / 1000 if ing["u"] == "g" else q  # price multiplier: kg or pieces


def nutr(ing, q):
    f = q if ing["u"] == "st" else q / 100
    return ing["kcal"] * f, ing["p"] * f


# ---------------------------------------------------------------- plan
def iso_week(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


RECENT_W = (3, 1.5, 0.75)  # penalty for a recipe used 1, 2 or 3 weeks ago


def choose(lib, week, recent):
    """Pick the week's 21 recipes. Deterministic for a given week; offers play no part.

    recent: lists of recipe ids from the previous weeks, most recent first."""
    rng = random.Random(week)
    R = lib["recipes"]
    byid = {r["id"]: r for r in R}
    pattern, limits = lib["pattern"], lib["limits"]
    plan = [{} for _ in range(7)]
    used, bmains, mains, tags = set(), Counter(), Counter(), Counter()
    recent = [set(x) for x in (recent or [])][:len(RECENT_W)]

    def seen(rid):
        return sum(w for w, ids in zip(RECENT_W, recent) if rid in ids)

    for day in range(7):
        lim = limits["weekday" if day < 5 else "weekend"]["breakfast"]
        prev = byid.get(plan[day - 1].get("breakfast")) if day else None

        def cost(r):
            c = rng.random()
            if r["time"] > lim:
                c += 10
            c += seen(r["id"]) + 1.0 * bmains[r["main"]]
            if prev and prev["main"] == r["main"]:
                c += 3
            if prev and prev["tag"] == r["tag"]:
                c += 1
            if day >= 5 and r["time"] > 15:
                c -= 0.7  # weekends have time for the slower breakfasts
            return c

        cands = [r for r in R if "breakfast" in r["meals"] and r["id"] not in used]
        r = min(cands, key=cost)
        plan[day]["breakfast"] = r["id"]
        used.add(r["id"]); bmains[r["main"]] += 1

    for day in range(7):
        for meal in ("lunch", "dinner"):
            typ = pattern[meal][day]
            lim = limits["weekday" if day < 5 else "weekend"][meal]
            same_day = [byid[plan[day][m]] for m in MEALS if m in plan[day]]

            def cost(r):
                c = rng.random()
                if r["type"] != typ:
                    c += 20
                if r["time"] > lim:
                    c += 10
                c += seen(r["id"]) + 1.5 * mains[r["main"]] + 0.6 * tags[r["tag"]]
                if any(o["main"] == r["main"] for o in same_day):
                    c += 6
                if meal == "dinner" and day >= 5 and r["time"] >= 45:
                    c -= 0.7  # weekend dinners: room for dumplings, stews and polo
                return c

            cands = [r for r in R if meal in r["meals"] and r["id"] not in used]
            r = min(cands, key=cost)
            plan[day][meal] = r["id"]
            used.add(r["id"]); mains[r["main"]] += 1; tags[r["tag"]] += 1
    return plan


def plan_of(menu):
    """The plan stored in an earlier menu.json, or None if it has another shape."""
    try:
        plan = [{m["meal"]: m["id"] for m in d["meals"]} for d in menu["days"]]
        return plan if len(plan) == 7 and all(set(p) == set(MEALS) for p in plan) else None
    except Exception:
        return None


def ids_of(menu):
    ids = []
    for d in menu.get("days", []):
        if d.get("id"):
            ids.append(d["id"])
        for m in d.get("meals", []):
            ids.append(m.get("id"))
    return sorted(set(filter(None, ids)))


# ---------------------------------------------------------------- main
def main():
    lib = load("recipes.json", None)
    data = load("data.json", {"stores": []})
    prev = load("menu.json", {})
    if not lib:
        sys.exit("recipes.json missing")
    I, R = lib["ingredients"], {r["id"]: r for r in lib["recipes"]}
    now = now_se()
    today = now.date()
    monday = today - timedelta(days=today.weekday())
    week = iso_week(today)

    cache = refresh_refs(I)
    refs = {iid: (cache.get("items", {}).get(iid, {}).get("kr_kg") or ing["ref"]) for iid, ing in I.items()}
    ref_src = {iid: ("willys" if iid in cache.get("items", {}) else "estimate") for iid in I}
    deals = match_offers(I, data)

    # people and portion targets per meal
    people = lib["people"]
    day_total = sum(p["kcal_day"] for p in people)
    share = [p["kcal_day"] / day_total for p in people]
    target = {m: day_total * lib["meals"][m]["share"] for m in MEALS}

    # the week's recipes: kept for the whole ISO week
    plan = plan_of(prev) if prev.get("week") == week else None
    if prev.get("week") == week:
        recent = prev.get("recent") or []
    else:  # a new week: last week's recipes become the most recent history
        recent = ([ids_of(prev)] if prev.get("days") else []) + (prev.get("recent") or [])
    recent = recent[:len(RECENT_W)]
    if not plan or not all(rid in R for p in plan for rid in p.values()):
        plan = choose(lib, week, recent)
        log("new plan for", week, plan)
        generated = now.isoformat(timespec="minutes")
    else:
        generated = prev.get("generated_at")

    # scaled amounts for every meal
    slots = []
    for day in range(7):
        for meal in MEALS:
            r = R[plan[day][meal]]
            base = sum(nutr(I[i], q)[0] for i, q in r["ing"])
            k = min(1.3, max(0.8, target[meal] / base))
            slots.append((day, meal, r, [(i, round_qty(i, I[i], q * k)) for i, q in r["ing"]]))

    # shopping list: total amounts, then where to buy each
    total = {}
    for day, meal, r, lines in slots:
        for iid, q in lines:
            a = total.setdefault(iid, {"qty": 0, "uses": []})
            a["qty"] += q
            a["uses"].append((day, MEALS.index(meal)))
    stores = {s["id"]: s for s in data.get("stores", [])}
    with_items = [s for s in stores.values() if s.get("items")]
    base_store = min(with_items, key=lambda s: s.get("km") or 99)["id"] if with_items else None
    buy = {iid: best_deal(deals[iid], refs[iid]) for iid in total}
    # a far store that saves little is not worth the trip: buy those items at the nearest store instead
    for _ in range(2):
        per_store = {}
        for iid, d in buy.items():
            if d and not I[iid].get("pantry"):
                per_store.setdefault(d["sid"], 0)
                per_store[d["sid"]] += amount_factor(I[iid], total[iid]["qty"]) * (refs[iid] - d["up"])
        for sid, saving in per_store.items():
            km = (stores.get(sid) or {}).get("km") or 99
            if sid != base_store and saving < max(15, 10 * km):  # e.g. a store 4 km away must save 40 kr
                for iid, d in list(buy.items()):
                    if d and d["sid"] == sid:
                        buy[iid] = best_deal(deals[iid], refs[iid], only_store=base_store)

    def price_of(iid):
        d = buy.get(iid)
        return (d["up"], d) if d else (refs[iid], None)

    # days and meals
    days_out = [{"date": (monday + timedelta(days=d)).isoformat(), "wd": WD[d], "meals": []} for d in range(7)]
    for day, meal, r, lines in slots:
        ing_out, kcal, prot, cost, cost_ref, sale = [], 0, 0, 0, 0, 0
        for iid, q in lines:
            ing = I[iid]
            kc, pr = nutr(ing, q)
            up, d = price_of(iid)
            c, cr = amount_factor(ing, q) * up, amount_factor(ing, q) * refs[iid]
            kcal += kc; prot += pr; cost += c; cost_ref += cr; sale += 1 if d else 0
            shown = sorted(deals[iid], key=lambda x: (x is not d, x["up"] is None or x["up"] >= refs[iid] * 0.98, x["km"] or 99))[:3]
            ing_out.append({
                "id": iid, "zh": ing["zh"], "sv": ing["sv"], "qty": q, "disp": disp_qty(iid, ing, q),
                "kcal": round(kc), "cost": round(c, 1), "cost_ref": round(cr, 1), "pantry": bool(ing.get("pantry")),
                "ref": refs[iid], "ref_unit": "kg" if ing["u"] == "g" else ing.get("uw", "个"), "ref_src": ref_src[iid],
                "buy": d and {k: d[k] for k in ("sid", "store", "t")},
                "deals": shown,
            })
        days_out[day]["meals"].append({
            "meal": meal, "meal_zh": lib["meals"][meal]["zh"], "id": r["id"],
            "zh": r["zh"], "type": r["type"], "type_zh": lib["types"][r["type"]], "tag": r["tag"],
            "time": r["time"], "why": r["why"], "pantry": r.get("pantry", []), "steps": r["steps"],
            "kcal": round(kcal), "protein": round(prot),
            "portions": [{"label": p["label"], "kcal": round(kcal * s), "protein": round(prot * s)} for p, s in zip(people, share)],
            "cost": round(cost), "cost_ref": round(cost_ref), "on_sale": sale, "ing": ing_out,
        })
    for d in days_out:
        d["portions"] = [{"label": p["label"], "kcal": sum(m["portions"][i]["kcal"] for m in d["meals"]),
                          "protein": sum(m["portions"][i]["protein"] for m in d["meals"])} for i, p in enumerate(people)]
        d["cost"] = sum(m["cost"] for m in d["meals"])

    # shopping list grouped by store
    groups, regular, pantry = {}, [], []
    for iid, a in sorted(total.items(), key=lambda kv: (I[kv[0]].get("pantry", False), I[kv[0]]["zh"])):
        ing = I[iid]
        up, d = price_of(iid)
        f = amount_factor(ing, a["qty"])
        uses = sorted(set(a["uses"]))
        row = {"id": iid, "zh": ing["zh"], "sv": ing["sv"], "qty": a["qty"], "disp": disp_qty(iid, ing, a["qty"]).split("（")[0],
               "uses": [WD[d_] + ML[MEALS[m]] for d_, m in uses], "first": WD[uses[0][0]],
               "cost": round(f * up), "cost_ref": round(f * refs[iid]),
               "ref": refs[iid], "ref_unit": "kg" if ing["u"] == "g" else ing.get("uw", "个"), "ref_src": ref_src[iid],
               "deal": d}
        if ing.get("pantry"):
            pantry.append(row)
        elif d:
            groups.setdefault(d["sid"], []).append(row)
        else:
            regular.append(row)
    store_groups = []
    for sid, rows in groups.items():
        s = stores.get(sid, {})
        store_groups.append({"sid": sid, "name": s.get("name", sid), "chain": s.get("chain", ""), "km": s.get("km"),
                             "address": s.get("address", ""), "items": rows,
                             "cost": sum(r["cost"] for r in rows), "saving": sum(r["cost_ref"] - r["cost"] for r in rows)})
    store_groups.sort(key=lambda g: g["km"] or 99)
    groceries = sum(g["cost"] for g in store_groups) + sum(r["cost"] for r in regular)
    groceries_ref = sum(r["cost_ref"] for g in store_groups for r in g["items"]) + sum(r["cost_ref"] for r in regular)
    pantry_cost = sum(r["cost"] for r in pantry)
    base = stores.get(base_store, {})

    out = {
        "week": week, "monday": monday.isoformat(), "generated_at": generated, "recent": recent,
        "updated_at": now.isoformat(timespec="minutes"), "deals_updated_at": data.get("updated_at"),
        "meals": {m: {"zh": lib["meals"][m]["zh"], "share": lib["meals"][m]["share"]} for m in MEALS},
        "people": [{"label": p["label"], "kcal_day": p["kcal_day"],
                    "meals": {m: round(p["kcal_day"] * lib["meals"][m]["share"]) for m in MEALS}} for p in people],
        "days": days_out,
        "shopping": {
            "stores": store_groups, "regular": regular, "pantry": pantry,
            "regular_store": {"sid": base_store, "name": base.get("name", ""), "km": base.get("km")},
            "total": round(groceries), "total_ref": round(groceries_ref), "saving": round(groceries_ref - groceries),
            "pantry_cost": round(pantry_cost), "meals": len(slots),
            "per_person_day": round((groceries + pantry_cost) / (len(people) * 7)),
            "per_person_meal": round((groceries + pantry_cost) / (len(people) * len(slots))),
        },
        "prices": {"willys": sum(1 for v in ref_src.values() if v == "willys"), "at": cache.get("at")},
    }
    with open("menu.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    for d in days_out:
        log(f"{d['wd']}: " + " | ".join(f"{m['meal_zh']} {m['zh']} ({m['kcal']} kcal, {m['cost']} kr)" for m in d["meals"]))
    log(f"shopping: {out['shopping']['total']} kr (regular {out['shopping']['total_ref']} kr), "
        f"{len(store_groups)} stores with deals, {len(regular)} items at regular price, "
        f"{out['shopping']['per_person_day']} kr per person per day")


if __name__ == "__main__":
    main()
