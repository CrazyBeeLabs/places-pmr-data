#!/usr/bin/env python3
"""Pilote Paris (75) · Hauts-de-Seine (92) · Yvelines (78) : sources officielles → tuiles « sources ».

Lancé après build_tiles.py. Ajoute :
  out/sources/<x>_<y>.json    {"spots": [...]}   — même découpage que les tuiles OSM
  manifest.json               + "sources" (métadonnées par jeu) + "sourceTiles" (comptes par tuile)

Règles :
  - Une donnée de ville ou d'exploitant n'est jamais transformée en disponibilité temps réel :
    aucun compteur « places libres » (tous véhicules) n'est lu.
  - Puteaux ne publie que des adresses : elles sont géocodées (Base Adresse Nationale) et
    marquées « position à vérifier » (champ geocoded).
  - L'ancienne base nationale hors voirie (BNLS) n'est plus maintenue : elle n'est gardée
    qu'en dehors de Paris, où Paris Data publie la version tenue à jour des mêmes parkings.
  - Une source injoignable fait échouer l'extraction : la version en ligne reste publiée.

Usage : build_sources.py <dossier_sortie> [--tile 0.5] [--only id1,id2]
"""
import argparse
import csv
import html
import io
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

UA = "places-pmr-data/1.0 (+https://crazybeelabs.github.io/places-pmr-data/)"

PARIS = "https://opendata.paris.fr/api/explore/v2.1/catalog/datasets/"
GPSO = "https://data.seineouest.fr/api/explore/v2.1/catalog/datasets/"
HDS = "https://opendata.hauts-de-seine.fr/api/explore/v2.1/catalog/datasets/"
SAEMES = "https://opendata.saemes.fr/api/explore/v2.1/catalog/datasets/"
DATAGOUV = "https://www.data.gouv.fr/api/1/datasets/"
BAN = "https://data.geopf.fr/geocodage/search"
PUTEAUX_PAGE = ("https://www.puteaux.fr/decouvrir-puteaux/stationner-a-puteaux/"
                "emplacements-reserves-aux-personnes-a-mobilite-reduite/")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.read()
        except Exception as e:  # réseau ou 5xx : on réessaie, puis on échoue franchement
            if i == tries - 1:
                raise RuntimeError(f"{url} : {e}") from e
            time.sleep(10 * (i + 1))


def get_json(url):
    return json.loads(get(url))


def ods_records(base, dataset, where=None):
    q = {"limit": -1}
    if where:
        q["where"] = where
    return get_json(f"{base}{dataset}/exports/json?{urllib.parse.urlencode(q)}")


def ods_modified(base, dataset):
    """Date de dernière mise à jour des données (métadonnées Opendatasoft), AAAA-MM-JJ."""
    m = get_json(f"{base}{dataset}")
    d = m.get("metas", {}).get("default", {})
    raw = d.get("data_processed") or d.get("modified") or ""
    return raw[:10] or None


# ---------------------------------------------------------------------------
# Projections : Lambert conique conforme sur GRS80 (Lambert-93, CC49).
# RGF93 et WGS84 coïncident au mètre près : pas de changement de datum.

def lcc_inverse(x, y, lat0, lon0, lat1, lat2, x0, y0):
    a, f = 6378137.0, 1 / 298.257222101
    e = math.sqrt(f * (2 - f))
    r = math.radians

    def m(phi):
        return math.cos(phi) / math.sqrt(1 - (e * math.sin(phi)) ** 2)

    def t(phi):
        s = e * math.sin(phi)
        return math.tan(math.pi / 4 - phi / 2) / ((1 - s) / (1 + s)) ** (e / 2)

    p0, p1, p2 = r(lat0), r(lat1), r(lat2)
    n = (math.log(m(p1)) - math.log(m(p2))) / (math.log(t(p1)) - math.log(t(p2)))
    F = m(p1) / (n * t(p1) ** n)
    rho0 = a * F * t(p0) ** n
    dx, dy = x - x0, rho0 - (y - y0)
    rho = math.copysign(math.hypot(dx, dy), n)
    tt = (rho / (a * F)) ** (1 / n)
    theta = math.atan2(dx, dy)
    phi = math.pi / 2 - 2 * math.atan(tt)
    for _ in range(10):
        s = e * math.sin(phi)
        phi = math.pi / 2 - 2 * math.atan(tt * ((1 - s) / (1 + s)) ** (e / 2))
    return math.degrees(phi), math.degrees(theta / n) + lon0


def lambert93(x, y):
    return lcc_inverse(x, y, 46.5, 3.0, 44.0, 49.0, 700000.0, 6600000.0)


def cc49(x, y):
    return lcc_inverse(x, y, 49.0, 3.0, 48.25, 49.75, 1700000.0, 8200000.0)


# ---------------------------------------------------------------------------
# Aides

def clean(s):
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s or None


def title_fr(s):
    """« RUE DES FUSILLES » → « Rue des Fusilles » (articles en minuscules)."""
    s = clean(s)
    if not s:
        return None
    small = {"de", "du", "des", "la", "le", "les", "l", "d", "et", "à", "au", "aux", "sur", "en"}
    words = re.split(r"(\s+|-|')", s.lower())
    out = []
    for i, w in enumerate(words):
        out.append(w if (w in small and i > 0) else w[:1].upper() + w[1:])
    return re.sub(r"'\s+", "'", "".join(out))


def num(v):
    if v is None:
        return None
    try:
        x = float(str(v).replace(",", "."))
        return x if math.isfinite(x) else None
    except ValueError:
        return None


def pos_int(v):
    x = num(v)
    return int(x) if x is not None and x > 0 else None


def point(rec, key="geo_point_2d"):
    g = rec.get(key) or {}
    lat, lon = num(g.get("lat")), num(g.get("lon"))
    if lat is None or lon is None or not (41 < lat < 52 and -6 < lon < 10):
        return None
    return lat, lon


def valid_date(s):
    s = (s or "")[:10]
    return s if re.match(r"^(19[89]\d|20\d\d)-\d\d-\d\d$", s) else None


def spot(src, ext_id, lat, lon, kind, **fields):
    d = {"id": f"{src}:{ext_id}", "src": src, "kind": kind, "lat": round(lat, 7), "lon": round(lon, 7)}
    for k, v in fields.items():
        if v is not None and v != "":
            d[k] = round(v, 7) if k in ("entLat", "entLon") else (round(v, 2) if k in ("width", "length") else v)
    return d


# ---------------------------------------------------------------------------
# Voirie

def paris_voirie():
    recs = ods_records(PARIS, "stationnement-voie-publique-emplacements", 'regpri="GIG/GIC"')
    out = []
    for r in recs:
        p = point(r)
        n = pos_int(r.get("plarel")) or pos_int(r.get("placal"))
        if not p or not n:
            continue
        street = " ".join(x for x in [str(r["numvoie"]) if r.get("numvoie") else None,
                                      title_fr(r.get("typevoie")), title_fr(r.get("nomvoie"))] if x)
        arr = r.get("arrond")
        city = f"Paris {arr}e" if arr and int(arr) > 1 else ("Paris 1er" if arr else "Paris")
        notes = []
        if "Elargie" in (r.get("regpar") or ""):
            notes.append("Place élargie")
        if r.get("locsta") and r["locsta"] not in ("Chaussée", "Autre"):
            notes.append(f"Emplacement : {r['locsta'].lower()}")
        survey = valid_date(r.get("datereleve"))
        ext = r.get("id") or r.get("id_old") or f"{p[0]:.6f},{p[1]:.6f}"
        out.append(spot("paris-voirie", ext, *p, "space",
                        address=f"{street}, {city}" if street else city,
                        structure="streetSide", pmr=n,
                        width=num(r.get("lar")), length=num(r.get("lon")),
                        cmi="freeByLawOnStreet",
                        date=survey or valid_date(r.get("mtlast_edit_date_field")),
                        dateKind="survey" if survey else "lastEdit",
                        note=" · ".join(notes) or None))
    return out


def gpso_voirie():
    ds = "places-de-stationnement-pmr"
    recs, date = ods_records(GPSO, ds), ods_modified(GPSO, ds)
    out = []
    for r in recs:
        p = point(r)
        if not p:
            continue
        street = " ".join(x for x in [clean(r.get("num_loc")), clean(r.get("rep_loc")),
                                      title_fr(r.get("localisation"))] if x)
        notes = [title_fr(r.get("comp_loc"))]
        if r.get("type_pmr") and r["type_pmr"] != "Standard":
            notes.append(f"Place {r['type_pmr'].lower()}")
        if r.get("domaine") == "Privé":
            notes.append("Domaine privé")
        surface = (r.get("aerien") or "").lower() != "non"
        out.append(spot("gpso-voirie", r.get("id_pmr") or f"{p[0]},{p[1]}", *p, "space",
                        address=", ".join(x for x in [street, title_fr(r.get("commune"))] if x),
                        structure="streetSide" if surface and r.get("domaine") != "Privé" else ("surface" if surface else "underground"),
                        pmr=1, cmi="freeByLawOnStreet" if surface and r.get("domaine") != "Privé" else None,
                        date=valid_date(f"{r['annee_crea']}-01-01") if r.get("annee_crea") else date,
                        dateKind="dataset",
                        note=" · ".join(x for x in notes if x) or None))
    return out


def suresnes():
    ds = "fr-219200730-stationnement-pmr"
    recs, date = ods_records(HDS, ds), ods_modified(HDS, ds)
    out = []
    for i, r in enumerate(recs):
        p = point(r)
        if not p:
            continue
        out.append(spot("suresnes", f"{p[0]:.6f},{p[1]:.6f}", *p, "space",
                        address=", ".join(x for x in [title_fr(r.get("adresse")), "Suresnes"] if x),
                        structure="streetSide", pmr=1, cmi="freeByLawOnStreet",
                        date=date, dateKind="dataset",
                        note=f"Quartier {title_fr(r['quartier'])}" if r.get("quartier") else None))
    return out


def clichy():
    ds = "fr-219200243-gic"
    recs, date = ods_records(HDS, ds), ods_modified(HDS, ds)
    out = []
    for r in recs:
        p = point(r)
        if not p:
            continue
        out.append(spot("clichy", r.get("id") or f"{p[0]:.6f},{p[1]:.6f}", *p, "space",
                        address=", ".join(x for x in [clean(r.get("adresse")), "Clichy"] if x),
                        structure="streetSide", pmr=1, cmi="freeByLawOnStreet",
                        date=date, dateKind="dataset"))
    return out


def saint_germain():
    import shapefile  # pyshp

    meta = get_json(DATAGOUV + "emplacements-pmr/")
    res = next(r for r in meta["resources"] if (r.get("format") or "").lower() in ("zip", "shp"))
    date = valid_date(res.get("last_modified")) or valid_date(meta.get("last_modified"))
    z = zipfile.ZipFile(io.BytesIO(get(res["url"])))
    names = z.namelist()
    base = next(n[:-4] for n in names if n.lower().endswith(".shp"))
    prj = z.read(base + ".prj").decode("latin-1") if base + ".prj" in names else ""
    if "CC49" not in prj and "49.75" not in prj:
        raise RuntimeError(f"Saint-Germain : projection inattendue ({prj[:80]})")
    reader = shapefile.Reader(shp=io.BytesIO(z.read(base + ".shp")),
                              dbf=io.BytesIO(z.read(base + ".dbf")),
                              shx=io.BytesIO(z.read(base + ".shx")), encoding="utf-8")
    fields = [f[0] for f in reader.fields[1:]]
    out = []
    for sr in reader.iterShapeRecords():
        if not sr.shape.points:
            continue
        x, y = sr.shape.points[0]
        lat, lon = cc49(x, y)
        r = dict(zip(fields, sr.record))
        dims_ok = lambda v: v if v and 1.5 < v < 12 else None
        notes = [clean(r.get("type_stat")), clean(r.get("commentair"))]
        if (r.get("marquage") or "").lower().startswith("non"):
            notes.append("Marquage au sol absent")
        if (r.get("panneau") or "").lower().startswith("non"):
            notes.append("Panneau absent")
        out.append(spot("saint-germain", clean(r.get("identifian")) or f"{lat:.6f},{lon:.6f}", lat, lon, "space",
                        address="Saint-Germain-en-Laye", structure="streetSide", pmr=1,
                        width=dims_ok(num(r.get("dim_b_larg"))), length=dims_ok(num(r.get("dim_a_long"))),
                        cmi="freeByLawOnStreet", date=date, dateKind="dataset",
                        note=" · ".join(x for x in notes if x) or None))
    return out


PUTEAUX_LINE = re.compile(r"^(?P<addr>.+?)\s+-\s+(?P<n>\d+)\s+places?$", re.I)


def puteaux_addresses(page_html):
    text = re.sub(r"<script.*?</script>|<style.*?</style>", "", page_html, flags=re.S)
    lines = [l.strip() for l in html.unescape(re.sub(r"<[^>]+>", "\n", text)).split("\n") if l.strip()]
    return [(m["addr"], int(m["n"])) for l in lines if (m := PUTEAUX_LINE.match(l))]


def geocode_queries(addr):
    """Requêtes BAN à essayer, de la plus précise à la plus large.
    « face au 57 rue Pasteur » → « 57 rue Pasteur » ; « 12/14 rue Voltaire » → « 12 rue Voltaire » ;
    « Contre allée Charles de Gaulle / rue Lavoisier » → « Charles de Gaulle », puis « rue Lavoisier »."""
    q = re.sub(r"^(face (au|à la)|parking extérieur|parking de l'|parking d[eu]s?|contre allée|centre \w+)\s*", "",
               addr, flags=re.I)
    q = re.sub(r"(\d+)\s*(bis|ter)?\s*/\s*\d+", r"\1", q)
    parts = [x.strip() for x in re.split(r"\s+(?:face à(?: la)?|/)\s+", q) if x.strip()]
    return parts or [addr]


def puteaux():
    page = get(PUTEAUX_PAGE).decode("utf-8", "replace")
    items = puteaux_addresses(page)
    if len(items) < 40:
        raise RuntimeError(f"Puteaux : {len(items)} adresses lues, page probablement modifiée")
    m = re.search(r'article:modified_time"\s+content="([^"]+)"', page)
    date = valid_date(m.group(1)) if m else None
    out = []
    for addr, n in items:
        f = None
        for q in geocode_queries(addr):
            r = get_json(f"{BAN}?{urllib.parse.urlencode({'q': q, 'citycode': '92062', 'limit': 1})}")
            feats = r.get("features") or []
            time.sleep(0.1)  # BAN : 50 requêtes/s max, on reste très en dessous
            if feats and feats[0]["properties"].get("score", 0) >= 0.5:
                f = feats[0]
                break
        if f is None:
            log(f"  Puteaux : non géocodé « {addr} »")
            continue
        lon, lat = f["geometry"]["coordinates"]
        precision = f["properties"].get("type")  # housenumber | street | locality
        out.append(spot("puteaux", re.sub(r"\W+", "-", addr.lower()).strip("-"), lat, lon, "space",
                        address=f"{addr}, Puteaux", structure="streetSide", pmr=n,
                        cmi="freeByLawOnStreet", date=date, dateKind="dataset" if date else None,
                        geocoded="housenumber" if precision == "housenumber" else "street"))
    return out


# ---------------------------------------------------------------------------
# Parkings

def tarif_pmr(raw, free):
    raw = (raw or "").lower()
    if raw == "gratuit" or free:
        return "freeDeclared"
    if raw == "tarif_special":
        return "specialRate"
    if raw == "normal_payant":
        return "paid"
    return None


def euros(label, v):
    v = num(v)
    return f"{label} : {v:.2f} €".replace(".", ",") if v is not None else None


def paris_parkings():
    recs = ods_records(PARIS, "stationnement-en-ouvrage")
    out = []
    for r in recs:
        pmr = pos_int(r.get("nb_pmr"))
        p = (num(r.get("ylat")), num(r.get("xlong")))
        if not pmr or None in p:
            continue
        ent = None
        xs, ys = str(r.get("point_x_entrees") or "").split(";")[0], str(r.get("point_y_entrees") or "").split(";")[0]
        if num(xs) and num(ys):
            ent = lambert93(num(xs), num(ys))
            if math.hypot((ent[0] - p[0]) * 111000, (ent[1] - p[1]) * 73000) > 400:
                ent = None  # entrée incohérente : on garde le centre
        free = r.get("gratuit") in (1, "1", True)
        tariff = [x for x in [euros("1 h", r.get("tarif_1h")), euros("24 h", r.get("tarif_24h"))] if x]
        if r.get("abpmr_1m_e"):
            tariff.append(euros("Abonnement PMR 1 mois", r["abpmr_1m_e"]))
        info = r.get("info") or []
        info = info if isinstance(info, list) else [info]
        out.append(spot("paris-parkings", r["id"], *p, "parking",
                        entLat=ent[0] if ent else None, entLon=ent[1] if ent else None,
                        name=title_fr(r.get("nom")), address=clean(r.get("adresse")),
                        operator=clean(r.get("deleg")), url=clean(r.get("url")),
                        structure="multistorey" if r.get("type_ouvrage") == "ouvrage" else
                                  ("surface" if r.get("type_ouvrage") == "enclos_en_surface" else None),
                        pmr=pmr, total=pos_int(r.get("nb_places")),
                        fee="free" if free else "paid",
                        cmi=tarif_pmr(r.get("tarif_pmr"), free),
                        tariff=" · ".join(tariff) or None,
                        maxHeightCm=pos_int(r.get("hauteur_max")) if (pos_int(r.get("hauteur_max")) or 0) > 100 else None,
                        elevator=True if r.get("asc_surf") == "OUI" else None,
                        hours=clean(r.get("horaire_na")),
                        unavailable=any(re.search(r"travaux|fermé", str(i), re.I) for i in info) or None,
                        note=clean(r.get("type_usagers")) and f"Usagers : {clean(r['type_usagers'])}",
                        date=valid_date(r.get("mis_a_jour")), dateKind="lastEdit"))
    return out


def gpso_parkings():
    ds = "parkings"
    recs, date = ods_records(GPSO, ds), ods_modified(GPSO, ds)
    out = []
    for r in recs:
        pmr = pos_int(r.get("nb_pl_pmr"))
        p = point(r)
        if not pmr or not p:
            continue
        free = str(r.get("gratuit")).upper() in ("VRAI", "TRUE", "OUI", "1")
        h = pos_int(r.get("haut_max"))
        out.append(spot("gpso-parkings", r["id_parking"], *p, "parking",
                        name=clean(r.get("nom_parking")), address=title_fr(r.get("adresse")),
                        operator=clean(r.get("gestionnaire")), url=clean(r.get("lien_url")),
                        structure="multistorey" if r.get("type_parking") == "ouvrage" else
                                  ("surface" if r.get("type_parking") else None),
                        pmr=pmr, total=pos_int(r.get("nb_pl_total")) or pos_int(r.get("nb_pl_vl")),
                        fee="free" if free else "paid", cmi="freeDeclared" if free else None,
                        maxHeightCm=h if h and h > 100 else None,
                        hours=clean(r.get("horaire_visit")),
                        unavailable=bool(re.search(r"fermé|travaux", r.get("remarque_travaux") or "", re.I)) or None,
                        note=clean(r.get("remarque_travaux")),
                        date=date, dateKind="dataset"))
    return out


def saemes():
    acc = ods_records(SAEMES, "accessibilite-et-personnes-a-mobilite-reduite")
    ref = {r["code_parking"]: r for r in ods_records(SAEMES, "referentiel-parkings-saemes")}
    date = ods_modified(SAEMES, "accessibilite-et-personnes-a-mobilite-reduite")
    out = []
    for a in acc:
        pmr = pos_int(a.get("nbre_places_pmr"))
        r = ref.get(a.get("code_parking"), {})
        p = point(a, "geo") or point(r, "geo")
        if not pmr or not p:
            continue
        h = num(r.get("hauteur_maximum"))
        lifts = pos_int(r.get("nombre_d_ascenseurs"))
        level = clean(a.get("localisation_places_pmr"))
        addr = clean(r.get("adresse_principale_d_acces_vehicules"))
        city = " ".join(x for x in [clean(r.get("code_postal") or a.get("code_postal")), clean(r.get("ville"))] if x)
        out.append(spot("saemes", a["code_parking"], *p, "parking",
                        name=clean(a.get("nom_parking")),
                        address=", ".join(x for x in [addr, city] if x) or None,
                        operator="Saemes", url=clean(r.get("lien_web_parking")),
                        structure="multistorey", pmr=pmr, total=pos_int(r.get("nombre_de_places")),
                        fee="paid",
                        maxHeightCm=int(round(h * 100)) if h and 1 < h < 5 else None,
                        elevator=(lifts > 0) if lifts is not None else None,
                        level=level if level and re.match(r"^-?\d+$", level) else None,
                        hours=clean(r.get("horaires_d_acces_au_public_pour_les_usagers_non_abonnes")),
                        wheelchair=True if (a.get("norme_pmr") or "").lower() == "oui" else None,
                        date=date, dateKind="dataset"))
    return out


def bnls_outside_paris():
    meta = get_json(DATAGOUV + "5ea1add4a5a7dac3af82310a/")
    res = next(r for r in meta["resources"] if (r.get("format") or "").lower() == "csv")
    date = valid_date(res.get("last_modified"))
    text = get(res["url"]).decode("utf-8-sig", "replace")
    out = []
    for r in csv.DictReader(io.StringIO(text), delimiter=";"):
        r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
        if (r.get("insee") or "").startswith("75"):
            continue  # remplacé par Paris Data
        pmr = pos_int(r.get("nb_pmr"))
        lat, lon = num(r.get("ylat")), num(r.get("xlong"))
        if not pmr or lat is None or lon is None or not (-90 < lat < 90 and -180 < lon < 180) or (lat == 0 and lon == 0):
            continue
        free = r.get("gratuit") in ("1", "true", "oui")
        tariff = [x for x in [euros("1 h", r.get("tarif_1h")), euros("24 h", r.get("tarif_24h"))] if x]
        h = pos_int(r.get("hauteur_max"))
        out.append(spot("bnls", r["id"], lat, lon, "parking",
                        name=clean(r.get("nom")), address=clean(r.get("adresse")), url=clean(r.get("url")),
                        structure="multistorey" if r.get("type_ouvrage") == "ouvrage" else
                                  ("surface" if r.get("type_ouvrage") == "enclos_en_surface" else None),
                        pmr=pmr, total=pos_int(r.get("nb_places")),
                        fee="free" if free else ("paid" if r.get("gratuit") in ("0", "false", "non") else None),
                        cmi=tarif_pmr(r.get("tarif_pmr"), free),
                        tariff=" · ".join(tariff) or None,
                        maxHeightCm=h if h and h > 100 else None,
                        date=date, dateKind="dataset" if date else None))
    return out


# ---------------------------------------------------------------------------

SOURCES = [
    # id, fonction, nom affiché, éditeur, nature, licence, page du jeu
    ("paris-voirie", paris_voirie, "Paris Data — stationnement sur voie publique", "Ville de Paris", "city",
     "ODbL", "https://opendata.paris.fr/explore/dataset/stationnement-voie-publique-emplacements/"),
    ("gpso-voirie", gpso_voirie, "Grand Paris Seine Ouest — places PMR", "Grand Paris Seine Ouest", "city",
     "Licence Ouverte", "https://www.data.gouv.fr/datasets/places-de-stationnement-pmr"),
    ("suresnes", suresnes, "Suresnes — emplacements PMR", "Ville de Suresnes", "city",
     "Licence Ouverte", "https://www.data.gouv.fr/datasets/emplacements-de-stationnement-reserves-aux-personnes-a-mobilite-reduite-pmr"),
    ("clichy", clichy, "Clichy — places GIG-GIC", "Ville de Clichy", "city",
     "Licence Ouverte", "https://opendata.hauts-de-seine.fr/explore/dataset/fr-219200243-gic/"),
    ("saint-germain", saint_germain, "Saint-Germain-en-Laye — emplacements PMR", "Ville de Saint-Germain-en-Laye", "city",
     "Licence Ouverte 2.0", "https://www.data.gouv.fr/datasets/emplacements-pmr"),
    ("puteaux", puteaux, "Puteaux — liste municipale (adresses géocodées)", "Ville de Puteaux", "cityList",
     "Liste publiée par la ville", PUTEAUX_PAGE),
    ("paris-parkings", paris_parkings, "Paris Data — parkings concédés", "Ville de Paris", "city",
     "ODbL", "https://opendata.paris.fr/explore/dataset/stationnement-en-ouvrage/"),
    ("gpso-parkings", gpso_parkings, "Grand Paris Seine Ouest — parkings", "Grand Paris Seine Ouest", "city",
     "Licence Ouverte", "https://www.data.gouv.fr/datasets/parkings"),
    ("saemes", saemes, "Saemes — accessibilité et référentiel", "Saemes", "operator",
     "Licence Ouverte", "https://www.data.gouv.fr/datasets/accessibilite-et-personnes-a-mobilite-reduite-1"),
    ("bnls", bnls_outside_paris, "Base nationale des lieux de stationnement (plus maintenue)", "transport.data.gouv.fr", "legacy",
     "ODbL", "https://transport.data.gouv.fr/datasets/base-nationale-des-lieux-de-stationnement"),
]


def build(out, tile, only=None):
    spots, meta = [], {}
    for sid, fn, name, publisher, nature, lic, url in SOURCES:
        if only and sid not in only:
            continue
        log(f"== {sid}")
        got = fn()
        if not got:
            raise RuntimeError(f"{sid} : aucun emplacement lu")
        dates = sorted(s["date"] for s in got if s.get("date"))
        meta[sid] = {"name": name, "publisher": publisher, "nature": nature, "license": lic, "url": url,
                     "count": len(got), "places": sum(s.get("pmr") or 0 for s in got),
                     "date": dates[-1] if dates else None}
        log(f"   {len(got)} emplacements, {meta[sid]['places']} places PMR")
        spots += got

    ids = set()
    tiles = {}
    for s in spots:
        # Identifiant répété dans le jeu source (ex. deux places sous le même code) : on suffixe.
        base, n = s["id"], 2
        while s["id"] in ids:
            s["id"], n = f"{base}~{n}", n + 1
        ids.add(s["id"])
        key = f"{math.floor(s['lon'] / tile)}_{math.floor(s['lat'] / tile)}"
        tiles.setdefault(key, []).append(s)

    d = os.path.join(out, "sources")
    if os.path.isdir(d):
        shutil.rmtree(d)
    os.makedirs(d)
    for key, lst in tiles.items():
        lst.sort(key=lambda s: s["id"])
        with open(os.path.join(d, f"{key}.json"), "w") as f:
            json.dump({"spots": lst}, f, ensure_ascii=False, separators=(",", ":"))

    mpath = os.path.join(out, "manifest.json")
    manifest = json.load(open(mpath)) if os.path.exists(mpath) else {}
    manifest["sources"] = meta
    manifest["sourceTiles"] = {k: len(v) for k, v in sorted(tiles.items())}
    manifest["sourcesGeneratedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(mpath, "w") as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(",", ":"))
    log(f"terminé : {len(spots)} emplacements officiels, {len(tiles)} tuiles")
    return manifest


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tile", type=float, default=0.5)
    ap.add_argument("--only")
    a = ap.parse_args()
    try:
        build(a.out, a.tile, set(a.only.split(",")) if a.only else None)
    except Exception as e:
        sys.exit(f"échec des sources officielles : {e}")
