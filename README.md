# places-pmr-data

Extraction hebdomadaire des places PMR de France depuis OpenStreetMap, publiée en fichiers statiques sur GitHub Pages et lue par l'app Places PMR.

- **Source** : extraits Geofabrik `france-latest` (métropole) + Guadeloupe, Martinique, Guyane, Réunion, Mayotte.
- **Critères** : `parking_space=disabled`, ou `amenity=parking|parking_space` avec `capacity:disabled` = 1…9 ou `yes`.
- **Sortie** : `manifest.json` + `tiles/<x>_<y>.json` (tuiles de 0,5°, format JSON d'Overpass avec `center` pour les voies et relations).
- **Planning** : chaque lundi 04:17 UTC (`.github/workflows/extract.yml`), plus lancement manuel.
- **Garde-fou** : pas de publication si le nombre d'emplacements chute de plus de 20 % (`pipeline/guard.py`).

Lancer en local :

```bash
python3 -m venv venv && ./venv/bin/pip install -r pipeline/requirements.txt
./venv/bin/python pipeline/build_tiles.py out ile-de-france-latest.osm.pbf
```

Licence des données : ODbL 1.0, © contributeurs OpenStreetMap.
