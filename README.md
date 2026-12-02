# HeadSpark – Tempolimit-Kacheln

Offline-Tempolimits für [HeadSpark/AudioSpark](https://audiospark.de), aufbereitet aus OpenStreetMap.
Eine GitHub Action baut jeden Sonntag aus dem Geofabrik-Extrakt neue Kacheln und veröffentlicht sie als Release.
Die App lädt nur die Kacheln rund um die aktuelle Position und arbeitet danach komplett offline.

Daten © OpenStreetMap contributors, lizenziert unter der [ODbL 1.0](https://www.openstreetmap.org/copyright).

## Ablauf

1. `germany-latest.osm.pbf` von Geofabrik laden, MD5 prüfen
2. `osmium tags-filter` auf befahrbare Straßen (motorway … living_street, ohne service)
3. `tools/build_tiles.py`: Tempolimit je Richtung, dynamische Anzeigen, Ortslage, Geometrie vereinfachen (2 m),
   in Kacheln schreiben, danach alle Kacheln zur Kontrolle wieder dekodieren
4. Release `de-JJJJMMTT-HHMM` (nie „latest“), dann `de/current.json` im Repo auf das neue Release zeigen lassen
5. Nur die zwei neuesten Releases bleiben stehen

Manuell starten: Actions → „Tempolimit-Kacheln bauen“ → Run workflow.

## Für die App

- Zeiger: `https://raw.githubusercontent.com/<owner>/<repo>/main/de/current.json` → `base_url` + `index.json`
- `index.json` → `tiles["x_y"]` mit `file`, `bytes`, `sha256` (erste 16 Hex-Zeichen); nur geänderte Kacheln neu laden
- Kachel zur Position: `x = floor((lon + 180) / 0.375)`, `y = floor((lat + 90) / 0.25)` (≈ 26 × 28 km)

## Kachelformat (Version 1)

Datei `x_y.bin.gz` = gzip. Darin, Ganzzahlen als **varint** (7 Bit, LSB zuerst), Koordinaten **zigzag**-kodiert:

```
"HSSL"  u8 version=1  varint x  varint y
varint stringCount   { varint len, utf8 }            // Texte für maxspeed:conditional
varint pieceCount    { piece }

piece:
  u8 fwd  u8 bwd  u8 flags  u8 roadClass
  [varint stringIndex]          nur wenn flags & 8
  varint osmWayId
  varint pointCount
  { zigzag dLat, zigzag dLon }  in 1e-5 Grad; erster Punkt relativ zur Kachelecke
                                (lat0 = y*25000 - 9000000, lon0 = x*37500 - 18000000), danach relativ zum Vorgänger
```

- **Tempo (u8):** 0 unbekannt · 1 kein Limit · 2 Schrittgeschwindigkeit · 3 nur dynamische Anzeige, kein Maximum bekannt · ≥5 km/h
- **fwd/bwd:** in Richtung der Punktfolge / dagegen. Einbahnstraßen sind so gedreht, dass `fwd` die Fahrtrichtung ist.
- **flags:** 1 fwd geschätzt · 2 bwd geschätzt · 4 Einbahn · 8 hat conditional · 16 dynamische Anzeige vorwärts ·
  32 dynamische Anzeige rückwärts · Bits 6–7 Ortslage (0 unbekannt, 1 innerorts, 2 außerorts, 3 Autobahn)
- **Dynamische Anzeige:** `maxspeed:variable[:richtung]` ≠ no oder veraltet `maxspeed=signals`.
  Ist zusätzlich ein Tempo gesetzt, ist das der Höchstwert, den die Anzeigen absenken können.
- **conditional:** Zeilen `A|F|B<TAB>Wert` (A = beide Richtungen), z. B. `A	30 @ (22:00-06:00)`
- **roadClass:** Index in `index.json → classes` (0 motorway … 12 living_street)
- **Geschätzt** (ohne Tag): motorway = kein Limit, residential = 50, living_street = Schritt; alles andere bleibt unbekannt.
- Wege, die über Kachelgrenzen laufen, stehen in jeder berührten Kachel (gleiche `osmWayId`).

`tools/build_tiles.py` enthält mit `decode()` einen Referenz-Decoder.
