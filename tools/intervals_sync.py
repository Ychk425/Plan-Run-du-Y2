#!/usr/bin/env python3
"""Envoie les séances vélo du plan (index.html) vers le calendrier intervals.icu.

intervals.icu, relié à Zwift, transmet ensuite tout seul les séances des jours à venir :
elles apparaissent dans Zwift (Entraînements › Personnalisés › Intervals.icu, et sur l'accueil le jour J).

- Lit SEANCES_BY_WEEK dans index.html et garde les séances vélo structurées (champ « wov »)
  des 14 prochains jours, encore « à faire ».
- Chaque séance porte un identifiant externe « y2-<date>-<id> ». À chaque passage, le script
  supprime les séances « y2- » à venir qui ont changé ou disparu du plan, puis (ré)écrit les autres.
  Il ne touche à rien d'autre dans le calendrier, ni au passé.

Usage :
  python tools/intervals_sync.py --fingerprint   # empreinte des séances à synchroniser
  python tools/intervals_sync.py --dry-run       # affiche ce qui serait envoyé, sans connexion
  python tools/intervals_sync.py                 # synchronise (INTERVALS_API_KEY)
"""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
HORIZON = 14
API = "https://intervals.icu/api/v1/athlete/0"


def today():
    return dt.datetime.now(ZoneInfo("Europe/Paris")).date()


def load_plan():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    i = html.index("const SEANCES_BY_WEEK=") + len("const SEANCES_BY_WEEK=")
    data, _ = json.JSONDecoder().raw_decode(html[i:])
    return data


def ascii_(t):
    t = str(t).replace("×", "x").replace("—", "-").replace("–", "-")
    t = unicodedata.normalize("NFD", t)
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^\x20-\x7E]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def wanted(plan, ref=None):
    ref = ref or today()
    lim = ref + dt.timedelta(days=HORIZON)
    out = []
    for sessions in plan.values():
        for se in sessions:
            if not se.get("wov") or not se.get("date"):
                continue
            d = dt.date.fromisoformat(se["date"])
            statut = (se.get("realise") or {}).get("statut") or "a_faire"
            if ref <= d <= lim and statut == "a_faire":
                out.append(se)
    return sorted(out, key=lambda s: (s["date"], s.get("id", 0)))


def dur(sec):
    m, s = divmod(int(sec), 60)
    return f"{m}m" if not s else (f"{m}m{s}s" if m else f"{s}s")


def step_line(st):
    lo, hi = st["pw"]
    line = f"- {ascii_(st['n'])} {dur(st['s'])} {lo}-{hi}%"
    if st.get("cad"):
        line += f" {st['cad'][0]}-{st['cad'][1]}rpm"
    return line


def workout_text(se):
    """Séance au format texte d'intervals.icu (une ligne par étape, « Nx » pour une répétition)."""
    blocks = []
    for st in se["wov"]:
        if st["k"] == "rep":
            blocks.append("\n".join([f"{st['x']}x"] + [step_line(c) for c in st["s"]]))
        else:
            blocks.append(step_line(st))
    return "\n\n".join(blocks)


def ext_id(se):
    return f"y2-{se['date']}-{se.get('id', 0)}"


def key(se):
    raw = json.dumps([se["date"], se["titre"], se["wov"]], ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:10]


def event(se):
    obj = ascii_(re.sub(r"<[^>]+>", "", se.get("objectif") or ""))[:300]
    desc = (obj + "\n\n" if obj else "") + workout_text(se) + f"\n\n[y2:{key(se)}]"
    return {
        "category": "WORKOUT",
        "type": "VirtualRide",
        "start_date_local": f"{se['date']}T00:00:00",
        "name": ("Y2 " + ascii_(se["titre"]))[:60],
        "description": desc,
        "external_id": ext_id(se),
    }


def fingerprint(ws):
    return hashlib.sha1("|".join(f"{ext_id(s)}:{key(s)}" for s in ws).encode()).hexdigest()[:16]


def summary(lines):
    print("\n".join(lines))
    p = os.getenv("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def call(method, path, apikey, body=None):
    req = urllib.request.Request(API + path, method=method)
    tok = base64.b64encode(f"API_KEY:{apikey}".encode()).decode()
    req.add_header("Authorization", f"Basic {tok}")
    req.add_header("User-Agent", "Plan-Run-du-Y2-sync/1.0 (+https://github.com/Ychk425/Plan-Run-du-Y2)")
    req.add_header("Accept", "application/json")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as r:
            txt = r.read().decode() or "null"
            return json.loads(txt)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise SystemExit(f"intervals.icu a répondu {e.code} sur {method} {path} : {detail}")


def main():
    ws = wanted(load_plan())
    if "--fingerprint" in sys.argv:
        print(fingerprint(ws))
        return 0
    if "--dry-run" in sys.argv:
        for se in ws:
            ev = event(se)
            print(se["date"], ev["name"], "|", ev["external_id"])
            print(workout_text(se), "\n")
        return 0

    apikey = os.getenv("INTERVALS_API_KEY")
    if not apikey:
        summary(["## Synchro intervals.icu", "Secret INTERVALS_API_KEY absent : synchro ignorée."])
        return 0

    ref = today()
    lim = ref + dt.timedelta(days=HORIZON + 30)
    existing = call("GET", f"/events?oldest={ref.isoformat()}&newest={lim.isoformat()}&category=WORKOUT", apikey) or []
    mine = {e.get("external_id"): e for e in existing if str(e.get("external_id") or "").startswith("y2-")}
    want = {ext_id(s): s for s in ws}

    kept, stale, todo = [], [], []
    for xid, e in mine.items():
        se = want.get(xid)
        if se and f"[y2:{key(se)}]" in (e.get("description") or ""):
            kept.append(xid)
        else:
            stale.append(xid)
    todo = [s for x, s in want.items() if x not in kept]

    if stale:
        call("PUT", "/events/bulk-delete", apikey, [{"external_id": x} for x in stale])
    created = []
    if todo:
        res = call("POST", "/events/bulk?upsert=true", apikey, [event(s) for s in todo]) or []
        created = [f"{e.get('start_date_local', '')[:10]} · {e.get('name')}" for e in res]

    after = call("GET", f"/events?oldest={ref.isoformat()}&newest={lim.isoformat()}&category=WORKOUT", apikey) or []
    def dure(e):
        t = e.get("moving_time") or (e.get("workout_doc") or {}).get("duration")
        return f" ({round(t / 60)} min, séance lue par intervals.icu)" if t else " (structure non lue !)"
    cal = sorted(f"{e.get('start_date_local', '')[:10]} · {e.get('name')}{dure(e)}" for e in after
                 if str(e.get("external_id") or "").startswith("y2-"))
    from collections import Counter
    dup = [x for x, c in Counter(e.get("external_id") for e in after if str(e.get("external_id") or "").startswith("y2-")).items() if c > 1]

    lines = ["## Synchro intervals.icu (→ Zwift)", f"- Séances à jour : {len(kept)}", f"- Envoyées : {len(created)}"]
    lines += [f"  - {c}" for c in created]
    lines += [f"- Retirées (modifiées ou supprimées du plan) : {len(stale)}"] + [f"  - {x}" for x in stale]
    lines += [f"- Calendrier intervals.icu : {len(cal)} séance(s) Y2 à venir"] + [f"  - {c}" for c in cal]
    lines += [f"- Doublons : {len(dup)}"] + [f"  - {x}" for x in dup]
    summary(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
