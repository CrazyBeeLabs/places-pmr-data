#!/usr/bin/env python3
"""Extraction nationale des places PMR depuis un fichier OSM .pbf → tuiles statiques.

Mêmes critères que l'ancienne requête Overpass de l'app :
  - parking_space=disabled
  - amenity=parking_space | parking  avec capacity:disabled = 1..9… ou yes

Sortie (format compatible avec la réponse JSON d'Overpass, lue telle quelle par l'app) :
  out/manifest.json            version, taille de tuile, nombre d'éléments par tuile
  out/tiles/<x>_<y>.json       {"elements": [...]}  — x = floor(lon / T), y = floor(lat / T)

Usage : build_tiles.py <dossier_sortie> <extrait.osm.pbf>... [--tile 0.5]
"""
import argparse
import json
import math
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

import osmium

KEEP_TAGS = {
    "amenity", "parking", "parking_space", "capacity", "capacity:disabled",
    "fee", "fee:disabled", "disabled:fee", "name", "addr:street", "addr:housenumber",
    "addr:city", "operator", "website", "contact:website", "charge", "opening_hours",
    "maxstay", "maxstay:disabled", "width", "length", "maxheight", "wheelchair", "level",
    "image", "check_date", "survey:date", "survey_date", "disused", "access",
    "construction", "disused:amenity", "covered",
}
CAP_RE = re.compile(r"^([1-9]|yes)")


def matches(tags) -> bool:
    if tags.get("parking_space") == "disabled":
        return True
    if tags.get("amenity") in ("parking", "parking_space"):
        return bool(CAP_RE.match(tags.get("capacity:disabled", "")))
    return False


def iso(ts) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def kept_tags(tags) -> dict:
    return {t.k: t.v for t in tags if t.k in KEEP_TAGS}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def extract(pbf: str) -> list:
    log(f"== {os.path.basename(pbf)}")
    # Passe 1 : objets correspondants (filtre C++ sur les clés, puis test Python).
    log("passe 1 : objets PMR")
    nodes, ways, rels = [], {}, {}
    fp = (osmium.FileProcessor(pbf)
          .with_filter(osmium.filter.KeyFilter("parking_space", "capacity:disabled")))
    for o in fp:
        if not matches(o.tags):
            continue
        base = {"id": o.id, "timestamp": iso(o.timestamp), "tags": kept_tags(o.tags)}
        if o.is_node():
            if o.location.valid():
                nodes.append({"type": "node", **base,
                              "lat": round(o.location.lat, 7), "lon": round(o.location.lon, 7)})
        elif o.is_way():
            ways[o.id] = {**base, "refs": [n.ref for n in o.nodes]}
        elif o.is_relation():
            rels[o.id] = {**base, "ways": [m.ref for m in o.members if m.type == "w"]}
    log(f"  {len(nodes)} nœuds, {len(ways)} voies, {len(rels)} relations")

    # Passe 2 : voies membres des relations (parkings multipolygones).
    member_ways = {w for r in rels.values() for w in r["ways"]} - set(ways)
    member_refs = {}
    if member_ways:
        log(f"passe 2 : {len(member_ways)} voies membres")
        idf = osmium.IdTracker()
        for w in member_ways:
            idf.add_way(w)
        for o in osmium.FileProcessor(pbf, osmium.osm.WAY).with_filter(idf.id_filter()):
            member_refs[o.id] = [n.ref for n in o.nodes]

    # Passe 3 : positions des nœuds nécessaires.
    need = {r for w in ways.values() for r in w["refs"]} | {r for refs in member_refs.values() for r in refs}
    log(f"passe 3 : {len(need)} positions de nœuds")
    loc = {}
    if need:
        idn = osmium.IdTracker()
        for n in need:
            idn.add_node(n)
        for o in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(idn.id_filter()):
            if o.location.valid():
                loc[o.id] = (o.location.lat, o.location.lon)

    def center(refs):
        pts = [loc[r] for r in refs if r in loc]
        if not pts:
            return None
        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        # Centre de l'emprise, comme « out center » d'Overpass.
        return {"lat": round((min(lats) + max(lats)) / 2, 7), "lon": round((min(lons) + max(lons)) / 2, 7)}

    elements = list(nodes)
    for wid, w in ways.items():
        c = center(w["refs"])
        if c:
            elements.append({"type": "way", "id": wid, "timestamp": w["timestamp"], "tags": w["tags"], "center": c})
    for rid, r in rels.items():
        refs = [n for wid in r["ways"] for n in (ways[wid]["refs"] if wid in ways else member_refs.get(wid, []))]
        c = center(refs)
        if c:
            elements.append({"type": "relation", "id": rid, "timestamp": r["timestamp"], "tags": r["tags"], "center": c})
    return elements


def build(pbfs: list, out: str, tile: float):
    elements, seen = [], set()
    for pbf in pbfs:
        for e in extract(pbf):
            if (e["type"], e["id"]) in seen:  # objets à cheval sur deux extraits
                continue
            seen.add((e["type"], e["id"]))
            elements.append(e)

    # Découpage en tuiles.
    tiles = {}
    for e in elements:
        lat = e["lat"] if "lat" in e else e["center"]["lat"]
        lon = e["lon"] if "lon" in e else e["center"]["lon"]
        key = f"{math.floor(lon / tile)}_{math.floor(lat / tile)}"
        tiles.setdefault(key, []).append(e)

    tiles_dir = os.path.join(out, "tiles")
    if os.path.isdir(tiles_dir):
        shutil.rmtree(tiles_dir)
    os.makedirs(tiles_dir)
    for key, els in tiles.items():
        els.sort(key=lambda e: (e["type"], e["id"]))
        with open(os.path.join(tiles_dir, f"{key}.json"), "w") as f:
            json.dump({"elements": els}, f, ensure_ascii=False, separators=(",", ":"))

    # Le plus ancien des extraits : la donnée la moins fraîche publiée.
    stamps = [osmium.io.Reader(p, osmium.osm.osm_entity_bits.NOTHING).header().get("osmosis_replication_timestamp") or "" for p in pbfs]
    src_ts = min((t for t in stamps if t), default="")
    now = datetime.now(timezone.utc)
    manifest = {
        "version": now.strftime("%Y%m%d%H%M"),
        "generatedAt": iso(now),
        "osmTimestamp": src_ts,
        "tileSize": tile,
        "count": len(elements),
        "tiles": {k: len(v) for k, v in sorted(tiles.items())},
        "license": "ODbL 1.0 — © contributeurs OpenStreetMap",
    }
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(",", ":"))
    log(f"terminé : {len(elements)} emplacements, {len(tiles)} tuiles")
    return manifest


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("pbf", nargs="+")
    ap.add_argument("--tile", type=float, default=0.5)
    a = ap.parse_args()
    m = build(a.pbf, a.out, a.tile)
    if m["count"] == 0:
        sys.exit("aucun emplacement extrait : publication annulée")
