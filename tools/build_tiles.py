#!/usr/bin/env python3
"""
Baut aus einem (vorgefilterten) OSM-Straßenextrakt die Tempolimit-Kacheln für HeadSpark.

Aufruf:  build_tiles.py roads.osm.pbf OUT_DIR --region de [--osm-timestamp ...]
Ergebnis:
  OUT_DIR/tiles/<x>_<y>.bin.gz   eine Datei pro Kachel (Format siehe README.md)
  OUT_DIR/index.json             Kachelliste mit Größe/Prüfsumme + Statistik
  OUT_DIR/notes.md               Release-Text mit Abdeckungs-Statistik
Danach werden alle Kacheln wieder dekodiert und geprüft (verify), damit kein kaputtes Release rausgeht.
"""
import argparse, datetime, gzip, hashlib, io, json, math, os, re, sys

import osmium

FORMAT_VERSION = 1
DLAT, DLON = 0.25, 0.375            # Kachelraster in Grad (~28 x 26 km in Deutschland)
SCALE = 100000                      # Koordinaten in 1e-5 Grad (~1 m)
ULAT, ULON = int(DLAT * SCALE), int(DLON * SCALE)
SIMPLIFY_M = 2.0                    # Douglas-Peucker-Toleranz in Metern
MAX_SEG_UNITS = 5000                # längere Segmente werden unterteilt (~5 km)
MAX_TILES = 990                     # GitHub erlaubt 1000 Assets pro Release (index.json kommt dazu)

# Sondercodes für Tempo (Byte); alles >= 5 ist km/h
SPEED_UNKNOWN, SPEED_NONE, SPEED_WALK, SPEED_VARIABLE = 0, 1, 2, 3

# Flags
F_FWD_EST, F_BWD_EST, F_ONEWAY, F_COND, F_VAR_FWD, F_VAR_BWD = 1, 2, 4, 8, 16, 32
# Bits 6-7: Ortslage (wie getInnerOrts in HeadSpark): 0 unbekannt, 1 innerorts, 2 außerorts, 3 Autobahn
ZONE_SHIFT = 6
ZONE_UNKNOWN, ZONE_URBAN, ZONE_RURAL, ZONE_MOTORWAY = 0, 1, 2, 3

CLASSES = ["motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
           "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified",
           "residential", "living_street"]
CLASS_ID = {c: i for i, c in enumerate(CLASSES)}

# Gesetzliche/implizite Werte (Deutschland), siehe wiki.openstreetmap.org/wiki/Key:maxspeed
ZONE_VALUES = {
    "de:urban": 50, "de:rural": 100, "de:motorway": SPEED_NONE, "de:living_street": SPEED_WALK,
    "de:bicycle_road": 30, "de:trunk": 100,
}
ZONE_RE = re.compile(r"^de:zone:?(\d+)$")
NUM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(km/h|kmh|kph|mph)?$")


def parse_speed(v):
    """OSM-Wert -> (code, unsicher) oder None, wenn nicht auswertbar."""
    if not v:
        return None
    v = v.strip().lower()
    if ";" in v:                                   # mehrere Werte: vorsichtig das Minimum, als unsicher markiert
        vals = [parse_speed(p) for p in v.split(";")]
        nums = [c for c, _ in (x for x in vals if x) if c >= 5]
        return (min(nums), True) if nums else None
    if v == "none":
        return SPEED_NONE, False
    if v == "walk":
        return SPEED_WALK, False
    if v in ("signals", "variable"):
        return SPEED_VARIABLE, False
    if v in ZONE_VALUES:
        return ZONE_VALUES[v], False
    m = ZONE_RE.match(v)
    if m:
        return max(5, min(250, int(m.group(1)))), False
    m = NUM_RE.match(v)
    if m:
        n = float(m.group(1))
        if m.group(2) == "mph":
            n *= 1.609344
        n = int(round(n))
        if 5 <= n <= 250:
            return n, False
    return None


def default_speed(cls):
    """Schätzung ohne Tag (als unsicher markiert); nur wo es in DE eindeutig ist."""
    if cls == "motorway":
        return SPEED_NONE
    if cls == "living_street":
        return SPEED_WALK
    if cls == "residential":
        return 50
    return SPEED_UNKNOWN


def speed_for(tags, direction, cls):
    """direction: 'forward' oder 'backward'. Gibt (code, quelle) zurück; quelle: tag|zone|default|none."""
    for key in ("maxspeed:" + direction, "maxspeed"):
        r = parse_speed(tags.get(key))
        if r:
            return r[0], ("default" if r[1] else "tag")
    for key in ("maxspeed:type", "source:maxspeed", "zone:maxspeed", "zone:traffic"):
        r = parse_speed(tags.get(key))
        if r:
            code = r[0]
            if code == 100 and cls in ("motorway", "motorway_link"):
                continue
            return code, "zone"
    d = default_speed(cls)
    return d, ("default" if d != SPEED_UNKNOWN else "none")


def conditional(tags):
    """maxspeed:conditional als Zeilen 'A|F|B<TAB>wert' (A=beide Richtungen)."""
    lines = []
    for key, pre in (("maxspeed:conditional", "A"), ("maxspeed:forward:conditional", "F"),
                     ("maxspeed:backward:conditional", "B")):
        v = tags.get(key)
        if v:
            lines.append(pre + "\t" + v.strip())
    return "\n".join(lines) if lines else None


def variable(tags, direction):
    """Verkehrsbeeinflussungsanlage (dynamische Anzeige) in dieser Richtung?
    Aktuell: maxspeed:variable[:richtung]=yes|<grund> (maxspeed ist dann das Maximum),
    veraltet: maxspeed[:richtung]=signals bzw. maxspeed:variable=signals."""
    v = tags.get("maxspeed:variable:" + direction) or tags.get("maxspeed:variable")
    if v and v.strip().lower() not in ("no", "false"):
        return True
    for key in ("maxspeed:" + direction, "maxspeed"):
        if (tags.get(key) or "").strip().lower() in ("signals", "variable"):
            return True
    return False


def zone_of(tags, cls):
    """Ortslage aus zone:traffic / source:maxspeed / maxspeed:type / maxspeed, sonst aus dem Straßentyp."""
    for key in ("zone:traffic", "source:maxspeed", "maxspeed:type", "maxspeed"):
        v = (tags.get(key) or "").strip().lower()
        if v == "de:motorway":
            return ZONE_MOTORWAY
        if v in ("de:rural", "de:trunk"):
            return ZONE_RURAL
        if v in ("de:urban", "de:living_street", "de:bicycle_road") or ZONE_RE.match(v):
            return ZONE_URBAN
    if cls in ("motorway", "motorway_link"):
        return ZONE_MOTORWAY
    if cls in ("residential", "living_street"):
        return ZONE_URBAN
    return ZONE_UNKNOWN


def drivable(tags):
    for k in ("access", "vehicle", "motor_vehicle", "motorcar"):
        if tags.get(k) == "no":
            return False
    return tags.get("area") != "yes"


def oneway_dir(tags, cls):
    """1 = in Wegrichtung, -1 = gegen Wegrichtung, 0 = beide"""
    o = tags.get("oneway")
    if o in ("yes", "true", "1"):
        return 1
    if o == "-1":
        return -1
    if o in ("no", "false", "0", "reversible", "alternating"):
        return 0
    if cls in ("motorway", "motorway_link") or tags.get("junction") in ("roundabout", "circular"):
        return 1
    return 0


# ---------------------------------------------------------------- Geometrie

def simplify(pts):
    """Douglas-Peucker auf (lat, lon) in 1e-5 Grad, Toleranz SIMPLIFY_M."""
    n = len(pts)
    if n < 3:
        return pts
    coslat = math.cos(math.radians(pts[0][0] / SCALE))
    tol = SIMPLIFY_M / 1.11                       # 1 Einheit lat ~ 1.11 m
    tol2 = tol * tol
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        ay, ax = pts[a][0], pts[a][1] * coslat
        by, bx = pts[b][0], pts[b][1] * coslat
        dy, dx = by - ay, bx - ax
        l2 = dx * dx + dy * dy
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            py, px = pts[i][0], pts[i][1] * coslat
            if l2 == 0:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / l2
                t = 0 if t < 0 else 1 if t > 1 else t
                d2 = (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2
            if d2 > best:
                best, bi = d2, i
        if best > tol2:
            keep[bi] = True
            stack.append((a, bi))
            stack.append((bi, b))
    return [p for p, k in zip(pts, keep) if k]


def densify(pts):
    out = [pts[0]]
    for p in pts[1:]:
        q = out[-1]
        steps = int(max(abs(p[0] - q[0]), abs(p[1] - q[1])) // MAX_SEG_UNITS)
        for s in range(1, steps + 1):
            f = s / (steps + 1)
            out.append((round(q[0] + (p[0] - q[0]) * f), round(q[1] + (p[1] - q[1]) * f)))
        out.append(p)
    return out


def tile_of(p):
    return ((p[1] + 180 * SCALE) // ULON, (p[0] + 90 * SCALE) // ULAT)


def seg_len_m(p, q):
    lat = math.radians((p[0] + q[0]) / 2 / SCALE)
    dy = (q[0] - p[0]) * 1.11195
    dx = (q[1] - p[1]) * 1.11195 * math.cos(lat)
    return math.hypot(dx, dy)


# ---------------------------------------------------------------- Kodierung

def varint(buf, n):
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            return


def zigzag(n):
    return (n << 1) ^ (n >> 63)


class Tile:
    __slots__ = ("x", "y", "body", "count", "strings", "string_idx")

    def __init__(self, x, y):
        self.x, self.y = x, y
        self.body = bytearray()
        self.count = 0
        self.strings, self.string_idx = [], {}

    def add(self, way_id, fwd, bwd, flags, cls, cond, pts):
        b = self.body
        b += bytes((fwd, bwd, flags, cls))
        if flags & F_COND:
            i = self.string_idx.get(cond)
            if i is None:
                i = self.string_idx[cond] = len(self.strings)
                self.strings.append(cond)
            varint(b, i)
        varint(b, way_id)
        varint(b, len(pts))
        oy = self.y * ULAT - 90 * SCALE
        ox = self.x * ULON - 180 * SCALE
        py, px = oy, ox
        for lat, lon in pts:
            varint(b, zigzag(lat - py))
            varint(b, zigzag(lon - px))
            py, px = lat, lon
        self.count += 1

    def encode(self):
        b = bytearray(b"HSSL")
        b.append(FORMAT_VERSION)
        varint(b, self.x)
        varint(b, self.y)
        varint(b, len(self.strings))
        for s in self.strings:
            e = s.encode("utf-8")
            varint(b, len(e))
            b += e
        varint(b, self.count)
        b += self.body
        return bytes(b)


# ---------------------------------------------------------------- Einlesen

class Handler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.tiles = {}
        self.stats = {c: {"tag": 0.0, "zone": 0.0, "default": 0.0, "none": 0.0} for c in CLASSES}
        self.ways = 0
        self.variable_km = 0.0
        self.points_in = self.points_out = 0

    def tile(self, key):
        t = self.tiles.get(key)
        if t is None:
            t = self.tiles[key] = Tile(*key)
        return t

    def way(self, w):
        tags = w.tags
        cls = tags.get("highway")
        if cls not in CLASS_ID or not drivable(tags):
            return
        pts = []
        for n in w.nodes:
            loc = n.location
            if loc.valid():
                p = (round(loc.lat * SCALE), round(loc.lon * SCALE))
                if not pts or pts[-1] != p:
                    pts.append(p)
        if len(pts) < 2:
            return
        self.ways += 1
        self.points_in += len(pts)

        fwd, src_f = speed_for(tags, "forward", cls)
        bwd, src_b = speed_for(tags, "backward", cls)
        var_f, var_b = variable(tags, "forward"), variable(tags, "backward")
        ow = oneway_dir(tags, cls)
        flags = 0
        if ow:
            flags |= F_ONEWAY
            if ow == -1:                       # Geometrie umdrehen, damit "vorwärts" = Fahrtrichtung
                pts.reverse()
                fwd, src_f, var_f = bwd, src_b, var_b
            bwd, src_b, var_b = SPEED_UNKNOWN, "none", False
        flags |= zone_of(tags, cls) << ZONE_SHIFT
        if var_f:
            flags |= F_VAR_FWD
        if var_b:
            flags |= F_VAR_BWD
        if src_f == "default":
            flags |= F_FWD_EST
        if src_b == "default":
            flags |= F_BWD_EST
        cond = conditional(tags)
        if cond:
            flags |= F_COND

        pts = densify(simplify(pts))
        self.points_out += len(pts)
        length = sum(seg_len_m(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
        self.stats[cls][src_f] += length / 1000.0
        if var_f or var_b:
            self.variable_km += length / 1000.0

        # Segmente den Kacheln zuordnen, zusammenhängende Läufe pro Kachel als ein Stück speichern
        per_tile = {}
        tiles = [tile_of(p) for p in pts]
        for i in range(len(pts) - 1):
            a, b = tiles[i], tiles[i + 1]
            keys = {a, b}
            if a[0] != b[0] and a[1] != b[1]:  # diagonal über eine Kachelecke
                keys.add((a[0], b[1]))
                keys.add((b[0], a[1]))
            for k in keys:
                per_tile.setdefault(k, []).append(i)
        cid = CLASS_ID[cls]
        for k, segs in per_tile.items():
            start = prev = segs[0]
            for s in segs[1:] + [None]:
                if s is not None and s == prev + 1:
                    prev = s
                    continue
                self.tile(k).add(w.id, fwd, bwd, flags, cid, cond, pts[start:prev + 2])
                if s is not None:
                    start = prev = s


# ---------------------------------------------------------------- Prüfen (Referenz-Decoder)

def decode(data):
    """Dekodiert eine Kachel komplett; Referenz für den Java-Decoder in der App."""
    pos = 0

    def rv():
        nonlocal pos
        n = shift = 0
        while True:
            c = data[pos]
            pos += 1
            n |= (c & 0x7F) << shift
            if not c & 0x80:
                return n
            shift += 7

    def unzig(n):
        return (n >> 1) ^ -(n & 1)

    assert data[:4] == b"HSSL", "Magic fehlt"
    assert data[4] == FORMAT_VERSION
    pos = 5
    x, y = rv(), rv()
    strings = []
    for _ in range(rv()):
        ln = rv()
        strings.append(data[pos:pos + ln].decode("utf-8"))
        pos += ln
    pieces = []
    oy, ox = y * ULAT - 90 * SCALE, x * ULON - 180 * SCALE
    for _ in range(rv()):
        fwd, bwd, flags, cls = data[pos:pos + 4]
        pos += 4
        cond = strings[rv()] if flags & F_COND else None
        way_id = rv()
        py, px, pts = oy, ox, []
        for _ in range(rv()):
            py += unzig(rv())
            px += unzig(rv())
            pts.append((py, px))
        pieces.append((way_id, fwd, bwd, flags, cls, cond, pts))
    assert pos == len(data), "Restbytes am Ende"
    return x, y, pieces


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("out")
    ap.add_argument("--region", required=True)
    ap.add_argument("--osm-timestamp", default="")
    ap.add_argument("--source", default="")
    a = ap.parse_args()

    h = Handler()
    h.apply_file(a.input, locations=True, idx="flex_mem")
    if len(h.tiles) > MAX_TILES:
        sys.exit(f"Zu viele Kacheln ({len(h.tiles)} > {MAX_TILES}) - Raster vergrößern oder Release aufteilen")
    if not h.tiles:
        sys.exit("Keine Straßen gefunden")

    tdir = os.path.join(a.out, "tiles")
    os.makedirs(tdir, exist_ok=True)
    index_tiles, total = {}, 0
    for (x, y), t in sorted(h.tiles.items()):
        raw = t.encode()
        gz = gzip.compress(raw, compresslevel=9, mtime=0)
        name = f"{x}_{y}.bin.gz"
        with open(os.path.join(tdir, name), "wb") as f:
            f.write(gz)
        index_tiles[f"{x}_{y}"] = {"file": name, "bytes": len(gz),
                                   "sha256": hashlib.sha256(gz).hexdigest()[:16], "pieces": t.count}
        total += len(gz)

    # verify: jede Datei zurücklesen und dekodieren
    pieces = 0
    for key, info in index_tiles.items():
        with open(os.path.join(tdir, info["file"]), "rb") as f:
            x, y, p = decode(gzip.decompress(f.read()))
        assert f"{x}_{y}" == key and len(p) == info["pieces"], key
        pieces += len(p)

    stats = {c: {k: round(v, 1) for k, v in s.items()} for c, s in h.stats.items()}
    tot = {k: round(sum(s[k] for s in h.stats.values()), 1) for k in ("tag", "zone", "default", "none")}
    km = sum(tot.values()) or 1
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index = {
        "format": FORMAT_VERSION, "region": a.region, "created": now,
        "osm_timestamp": a.osm_timestamp, "source": a.source,
        "attribution": "© OpenStreetMap contributors, ODbL 1.0 (openstreetmap.org/copyright)",
        "grid": {"dlat": DLAT, "dlon": DLON, "scale": SCALE},
        "speed_codes": {"0": "unbekannt", "1": "kein Limit", "2": "Schrittgeschwindigkeit",
                        "3": "variabel (Anzeige)", ">=5": "km/h"},
        "classes": CLASSES,
        "tiles": index_tiles,
        "flags": {"1": "vorwärts geschätzt", "2": "rückwärts geschätzt", "4": "Einbahn (nur vorwärts)",
                  "8": "hat maxspeed:conditional", "16": "dynamische Anzeige vorwärts",
                  "32": "dynamische Anzeige rückwärts",
                  "(flags>>6)&3": "Ortslage 0 unbekannt, 1 innerorts, 2 außerorts, 3 Autobahn"},
        "stats_km": {"total": tot, "per_class": stats, "variable": round(h.variable_km, 1)},
    }
    with open(os.path.join(a.out, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))

    pct = lambda k: f"{100 * tot[k] / km:.1f} %"
    sizes = sorted(i["bytes"] for i in index_tiles.values())
    lines = [
        f"Tempolimit-Kacheln **{a.region}**, OSM-Stand {a.osm_timestamp or '?'}",
        "",
        f"- Kacheln: {len(index_tiles)}, zusammen {total / 1e6:.1f} MB "
        f"(Median {sizes[len(sizes) // 2] / 1e3:.0f} KB, größte {sizes[-1] / 1e3:.0f} KB)",
        f"- Straßen: {h.ways} Wege, {km:.0f} km, Stücke {pieces}, Punkte {h.points_in} -> {h.points_out}",
        f"- Tempolimit getaggt: {pct('tag')} · aus Zone (DE:urban o. ä.): {pct('zone')} · "
        f"geschätzt: {pct('default')} · unbekannt: {pct('none')}",
        f"- Mit dynamischer Anzeige (Verkehrsbeeinflussung): {h.variable_km:.0f} km",
        "",
        "| Straßentyp | km | getaggt | Zone | geschätzt | unbekannt |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for c in CLASSES:
        s = h.stats[c]
        ck = sum(s.values())
        if ck:
            lines.append(f"| {c} | {ck:.0f} | " + " | ".join(
                f"{100 * s[k] / ck:.0f} %" for k in ("tag", "zone", "default", "none")) + " |")
    lines += ["", "Daten © OpenStreetMap contributors, ODbL 1.0 – https://www.openstreetmap.org/copyright"]
    with open(os.path.join(a.out, "notes.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
