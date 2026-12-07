#!/usr/bin/env python3
"""Refuse de publier une extraction tronquée : plus de 20 % d'emplacements en moins que la version
en ligne, au total OSM ou pour l'une des sources officielles du pilote."""
import json
import sys
import urllib.request

new = json.load(open(sys.argv[1]))
try:
    with urllib.request.urlopen(sys.argv[2], timeout=30) as r:
        old = json.load(r)
except Exception as e:  # première publication, ou site injoignable
    print(f"pas de version en ligne lisible ({e}) : publication autorisée, {new['count']} emplacements")
    sys.exit(0)

failures = []
ratio = new["count"] / max(old["count"], 1)
print(f"OSM — en ligne : {old['count']} · nouvelle : {new['count']} · ratio {ratio:.3f}")
if ratio < 0.8:
    failures.append("OSM")

for sid, meta in (old.get("sources") or {}).items():
    now = (new.get("sources") or {}).get(sid, {}).get("count", 0)
    r = now / max(meta["count"], 1)
    print(f"{sid} — en ligne : {meta['count']} · nouvelle : {now} · ratio {r:.3f}")
    if r < 0.8:
        failures.append(sid)

if failures:
    sys.exit(f"chute de plus de 20 % ({', '.join(failures)}) : publication annulée")
