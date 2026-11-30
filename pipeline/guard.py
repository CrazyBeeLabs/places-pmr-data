#!/usr/bin/env python3
"""Refuse de publier si l'extraction perd plus de 20 % des emplacements par rapport à la version en ligne."""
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

ratio = new["count"] / max(old["count"], 1)
print(f"en ligne : {old['count']} · nouvelle : {new['count']} · ratio {ratio:.3f}")
if ratio < 0.8:
    sys.exit("chute de plus de 20 % : publication annulée")
