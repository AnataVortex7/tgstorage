"""Extra MongoDB operators for tgdb: $expr / $type / $mod / geo / $text queries and positional update paths."""
import datetime, math, re

from bson import ObjectId
from bson.decimal128 import Decimal128

import tgdb

GEO_OPS = ("$near", "$nearSphere", "$geoWithin")
_TYPES = {"double": 1, "string": 2, "object": 3, "array": 4, "binData": 5, "objectId": 7, "bool": 8, "date": 9,
          "null": 10, "int": 16, "long": 18, "decimal": 19}


def type_of(v):
    if v is None:
        return "null"
    for kind, name in ((bool, "bool"), (str, "string"), (dict, "object"), (list, "array"), (bytes, "binData"),
                       (ObjectId, "objectId"), (datetime.datetime, "date"), (Decimal128, "decimal"), (float, "double")):
        if isinstance(v, kind):
            return name
    return "long" if type(v).__name__ == "Int64" or not -2**31 <= v < 2**31 else "int"


def has_type(v, wanted):
    name = type_of(v)
    return any(w in (name, _TYPES.get(name)) or (w == "number" and name in ("int", "long", "double", "decimal"))
               for w in (wanted if isinstance(wanted, list) else [wanted]))


# ── geo (distances on a sphere, polygons treated as flat) ──
def _point(v):
    if isinstance(v, dict):
        v = v.get("coordinates") if v.get("type") == "Point" else None
    if isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v):
        return v
    return None


def distance(a, b):
    (x1, y1), (x2, y2) = [(math.radians(p[0]), math.radians(p[1])) for p in (a, b)]
    h = math.sin((y2 - y1) / 2) ** 2 + math.cos(y1) * math.cos(y2) * math.sin((x2 - x1) / 2) ** 2
    return 2 * 6378100 * math.asin(min(1, math.sqrt(h)))


def _in_ring(p, ring):
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > p[1]) != (y2 > p[1]) and p[0] < (x2 - x1) * (p[1] - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def near_spec(cond, op):
    """-> (point, max metres, min metres) for $near / $nearSphere."""
    a = cond[op]
    geo = isinstance(a, dict) and "$geometry" in a
    p = _point(a["$geometry"] if geo else a)
    if p is None:
        raise tgdb.DbError(f"{op} needs a point")
    box = a if geo else cond
    if not geo:
        raise tgdb.DbError(f"{op}: use {{$geometry: {{type: 'Point', coordinates: [lng, lat]}}}}")
    return p, box.get("$maxDistance"), box.get("$minDistance")


def geo(vals, cond, op):
    points = [p for p in (_point(v) for v in vals) if p] or [
        p for v in vals if isinstance(v, list) for p in (_point(x) for x in v) if p]
    if op in ("$near", "$nearSphere"):
        centre, far, close = near_spec(cond, op)
        return any((far is None or distance(centre, p) <= far) and (close is None or distance(centre, p) >= close)
                   for p in points)
    a = cond[op]
    if "$geometry" in a:
        g = a["$geometry"]
        polys = [g["coordinates"]] if g.get("type") == "Polygon" else g["coordinates"] \
            if g.get("type") == "MultiPolygon" else None
        if polys is None:
            raise tgdb.DbError("$geoWithin needs a Polygon or MultiPolygon")
        return any(_in_ring(p, r[0]) and not any(_in_ring(p, hole) for hole in r[1:]) for p in points for r in polys)
    if "$centerSphere" in a:
        centre, radians = a["$centerSphere"]
        return any(distance(centre, p) <= radians * 6378100 for p in points)
    if "$center" in a:
        centre, radius = a["$center"]
        return any(math.dist(centre, p) <= radius for p in points)
    if "$box" in a or "$polygon" in a:
        if "$box" in a:
            (x1, y1), (x2, y2) = a["$box"]
            ring = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        else:
            ring = a["$polygon"]
        return any(_in_ring(p, ring) for p in points)
    raise tgdb.DbError("unsupported $geoWithin shape")


# ── $text (word / phrase matching, no stemming) ──
def _words(s):
    return re.findall(r"\w+", s.lower())


def text_search(spec, fields, weights):
    """-> score(doc): 0 when the document does not match."""
    search = str(spec.get("$search", ""))
    phrases = [p.lower() for p in re.findall(r'"([^"]+)"', search)]
    rest = re.sub(r'"[^"]*"', " ", search).split()
    negated = {w for t in rest if t.startswith("-") for w in _words(t[1:])}
    terms = {w for t in rest if not t.startswith("-") for w in _words(t)} | {w for p in phrases for w in _words(p)}

    def strings(v):
        if isinstance(v, str):
            yield v
        elif isinstance(v, (list, dict)):
            for x in (v.values() if isinstance(v, dict) else v):
                yield from strings(x)

    def score(doc):
        total, texts, found = 0.0, [], set()
        for f in fields if "$**" not in fields else list(doc):
            for s in strings(tgdb._values(doc, f)):
                words = _words(s)
                texts.append(s.lower())
                found.update(words)
                total += weights.get(f, 1) * sum(w in terms for w in words) / max(len(words), 1) ** 0.5
        if found & negated or not all(any(p in t for t in texts) for p in phrases):
            return 0
        return total

    return score


# ── positional update paths: a.$.b, a.$[].b, a.$[id].b ──
def _element_ok(path, item, flt):
    conds = []
    for k, cond in (flt or {}).items():
        if k == "$and":
            return all(_element_ok(path, item, f) for f in cond)
        if k == path:
            conds.append(tgdb._match_cond([item], cond))
        elif k.startswith(path + "."):
            conds.append(isinstance(item, dict) and tgdb.match(item, {k[len(path) + 1:]: cond}))
    return bool(conds) and all(conds)


def _array_filter(name, item, filters):
    for f in filters or []:
        if any(k == name or k.startswith(name + ".") for k in f):
            return tgdb.match({name: item}, f)
    raise tgdb.DbError(f"no array filter found for identifier '{name}'")


def expand(doc, path, flt, filters):
    """Turn a positional path into the concrete paths of this document."""
    parts = path.split(".")
    for i, part in enumerate(parts):
        if not part.startswith("$"):
            continue
        prefix = ".".join(parts[:i])
        node = doc
        for p in parts[:i]:
            node = node[int(p)] if isinstance(node, list) else (node or {}).get(p)
        if not isinstance(node, list):
            raise tgdb.DbError(f"'{prefix}' must be an array for {part}")
        if part == "$":
            query_path = ".".join(p for p in parts[:i] if not p.isdigit())
            chosen = [n for n, x in enumerate(node) if _element_ok(query_path, x, flt)][:1]
            if not chosen:
                raise tgdb.DbError("the positional operator did not find the match needed from the query")
        elif part == "$[]":
            chosen = range(len(node))
        else:
            chosen = [n for n, x in enumerate(node) if _array_filter(part[2:-1], x, filters)]
        return [q for n in chosen for q in expand(doc, ".".join(parts[:i] + [str(n)] + parts[i + 1:]), flt, filters)]
    return [path]
