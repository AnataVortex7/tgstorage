"""Aggregation pipeline for tgdb. Unsupported stages / operators raise an error, they are never ignored."""
import datetime, heapq, itertools, math, random, re, statistics

from bson import ObjectId
from bson.regex import Regex

from tgmore import type_of
from tgdb import DbError, _parent, _type_key, _values, dumps, match, project

MAX_HELD = 200_000          # documents / values a stage may keep in RAM
_MISSING = object()


def _get(doc, path):
    cur = doc
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part, _MISSING)
        elif isinstance(cur, list):
            cur = [x[part] for x in cur if isinstance(x, dict) and part in x]
        else:
            return _MISSING
        if cur is _MISSING:
            break
    return cur


def _utc(d):
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def ev(x, doc, env):
    """Evaluate an aggregation expression."""
    if isinstance(x, str) and x.startswith("$$"):
        name, _, rest = x[2:].partition(".")
        v = doc if name in ("ROOT", "CURRENT") else datetime.datetime.now(datetime.timezone.utc) if name == "NOW" \
            else env.get(name, _MISSING)
        if v is _MISSING:
            raise DbError(f"unknown variable $${name}")
        return _get(v, rest) if rest else v
    if isinstance(x, str) and x.startswith("$"):
        return _get(doc, x[1:])
    if isinstance(x, list):
        return [_val(i, doc, env) for i in x]
    if not isinstance(x, dict):
        return x
    if len(x) == 1 and next(iter(x)).startswith("$"):
        op, a = next(iter(x.items()))
        return _operator(op, a, doc, env)
    return {k: v for k, v in ((k, ev(v, doc, env)) for k, v in x.items()) if v is not _MISSING}


def _val(x, doc, env):
    v = ev(x, doc, env)
    return None if v is _MISSING else v


def _truth(v):
    return v not in (None, False, 0) and v is not _MISSING


def _operator(op, a, doc, env):
    one = lambda e: _val(e, doc, env)
    if op == "$literal":
        return a
    if op == "$cond":
        c, t, f = (a["if"], a["then"], a["else"]) if isinstance(a, dict) else a
        return ev(t if _truth(ev(c, doc, env)) else f, doc, env)
    if op in ("$filter", "$map"):
        name = a.get("as", "this")
        out = []
        for item in one(a["input"]) or []:
            inner = dict(env, **{name: item})
            if op == "$map":
                out.append(_val(a["in"], doc, inner))
            elif _truth(ev(a["cond"], doc, inner)):
                out.append(item)
        return out
    if op == "$switch":
        for b in a["branches"]:
            if _truth(ev(b["case"], doc, env)):
                return ev(b["then"], doc, env)
        if "default" not in a:
            raise DbError("$switch: no branch matched and there is no default")
        return ev(a["default"], doc, env)
    if op == "$reduce":
        acc = one(a["initialValue"])
        for item in one(a["input"]) or []:
            acc = _val(a["in"], doc, dict(env, value=acc, this=item))
        return acc
    if op == "$regexMatch":
        flags = re.I if "i" in a.get("options", "") else 0
        text, rx = one(a["input"]), one(a["regex"])
        return bool(text is not None and (rx.try_compile() if isinstance(rx, Regex) else re.compile(rx, flags)).search(text))
    if op == "$trim":
        v = one(a["input"])
        return None if v is None else v.strip(one(a.get("chars")))
    if op == "$dateToString":
        d = one(a["date"])
        if d is None:
            return a.get("onNull")
        if a.get("timezone", "UTC") != "UTC":
            z = a["timezone"]
            if z[0] not in "+-":
                import zoneinfo
                d = _utc(d).astimezone(zoneinfo.ZoneInfo(z))
            else:
                hours, minutes = int(z[1:3]), int(z[-2:])
                delta = datetime.timedelta(hours=hours, minutes=minutes)
                d = _utc(d).astimezone(datetime.timezone(delta if z[0] == "+" else -delta))
        f = a.get("format", "%Y-%m-%dT%H:%M:%S.%LZ").replace("%L", f"{d.microsecond // 1000:03d}")
        return d.strftime(f)
    args = [one(i) for i in a] if isinstance(a, list) else [one(a)]
    first = args[0] if args else None
    if op == "$ifNull":
        return next((v for v in args[:-1] if v is not None), args[-1])
    if op in ("$eq", "$ne", "$gt", "$gte", "$lt", "$lte"):
        l, r = _type_key(args[0]), _type_key(args[1])
        return {"$eq": l == r, "$ne": l != r, "$gt": l > r, "$gte": l >= r, "$lt": l < r, "$lte": l <= r}[op]
    if op == "$and":
        return all(_truth(v) for v in args)
    if op == "$or":
        return any(_truth(v) for v in args)
    if op == "$not":
        return not _truth(first)
    if op == "$in":
        return any(_type_key(v) == _type_key(args[0]) for v in args[1] or [])
    if op in ("$sum", "$avg", "$min", "$max"):
        vals = first if len(args) == 1 and isinstance(first, list) else args
        if op in ("$min", "$max"):
            vals = [v for v in vals if v is not None]
            return (min if op == "$min" else max)(vals, key=_type_key) if vals else None
        nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return sum(nums) if op == "$sum" else (sum(nums) / len(nums) if nums else None)
    if op == "$size":
        if not isinstance(first, list):
            raise DbError("$size needs an array")
        return len(first)
    if op in ("$first", "$last"):
        return (first[0 if op == "$first" else -1]) if first else None
    if op == "$arrayElemAt":
        arr, i = args
        return arr[i] if arr and -len(arr) <= i < len(arr) else None
    if op == "$type":
        return "missing" if ev(a, doc, env) is _MISSING else type_of(first)
    if op == "$isArray":
        return isinstance(first, list)
    if op == "$toBool":
        return None if first is None else first not in (False, 0)
    if op in ("$setUnion", "$setIntersection", "$setDifference"):
        keyed = [{dumps(x): x for x in v or []} for v in args]
        out = dict(keyed[0]) if keyed else {}
        for other in keyed[1:]:
            if op == "$setUnion":
                out.update(other)
            else:
                out = {k: v for k, v in out.items() if (k in other) == (op == "$setIntersection")}
        return list(out.values())
    if any(v is None for v in args):
        if op in ("$pow", "$sqrt", "$exp", "$ln", "$log10", "$trunc", "$toLong", "$toObjectId", "$toDate",
                  "$minute", "$second", "$dayOfWeek", "$dayOfYear", "$reverseArray", "$slice", "$strLenCP",
                  "$objectToArray", "$arrayToObject", "$indexOfArray"):
            return None
        if op in ("$add", "$subtract", "$multiply", "$divide", "$mod", "$abs", "$ceil", "$floor", "$round",
                  "$concat", "$concatArrays", "$split", "$toString", "$toInt", "$toDouble",
                  "$year", "$month", "$dayOfMonth", "$hour"):
            return None
    if op == "$pow":
        return args[0] ** args[1]
    if op in ("$sqrt", "$exp", "$ln", "$log10", "$trunc"):
        return {"$sqrt": math.sqrt, "$exp": math.exp, "$ln": math.log, "$log10": math.log10,
                "$trunc": math.trunc}[op](first)
    if op == "$toLong":
        return int(float(first))
    if op == "$toObjectId":
        return ObjectId(first)
    if op == "$toDate":
        if isinstance(first, datetime.datetime):
            return first
        if isinstance(first, ObjectId):
            return first.generation_time
        if isinstance(first, str):
            return datetime.datetime.fromisoformat(first.replace("Z", "+00:00"))
        return datetime.datetime.fromtimestamp(first / 1000, datetime.timezone.utc)
    if op in ("$minute", "$second"):
        return getattr(first, op[1:])
    if op == "$dayOfWeek":
        return first.isoweekday() % 7 + 1
    if op == "$dayOfYear":
        return first.timetuple().tm_yday
    if op == "$reverseArray":
        return first[::-1]
    if op == "$slice":
        arr = args[0]
        if len(args) == 3:
            return arr[args[1]:][:args[2]]
        return arr[:args[1]] if args[1] >= 0 else arr[args[1]:]
    if op == "$strLenCP":
        return len(first)
    if op == "$indexOfArray":
        return next((i for i, x in enumerate(args[0]) if _type_key(x) == _type_key(args[1])), -1)
    if op == "$objectToArray":
        return [{"k": k, "v": v} for k, v in first.items()]
    if op == "$arrayToObject":
        pairs = first if first and isinstance(first[0], (dict, list)) else args
        return dict((p["k"], p["v"]) if isinstance(p, dict) else p for p in pairs)
    if op == "$range":
        r = range(int(args[0]), int(args[1]), int(args[2]) if len(args) > 2 else 1)
        _hold(len(r))
        return list(r)
    if op == "$add":
        dates = [v for v in args if isinstance(v, datetime.datetime)]
        n = sum(v for v in args if not isinstance(v, datetime.datetime))
        return dates[0] + datetime.timedelta(milliseconds=n) if dates else n
    if op == "$subtract":
        l, r = args
        if isinstance(l, datetime.datetime):
            if isinstance(r, datetime.datetime):
                return int((_utc(l) - _utc(r)).total_seconds() * 1000)
            return l - datetime.timedelta(milliseconds=r)
        return l - r
    if op == "$multiply":
        return math.prod(args)
    if op in ("$divide", "$mod"):
        if args[1] == 0:
            raise DbError(f"{op} by zero")
        return args[0] / args[1] if op == "$divide" else math.fmod(args[0], args[1])
    if op in ("$abs", "$ceil", "$floor"):
        return {"$abs": abs, "$ceil": math.ceil, "$floor": math.floor}[op](first)
    if op == "$round":
        return round(first, args[1] if len(args) > 1 else 0)
    if op == "$concat":
        return "".join(args)
    if op == "$concatArrays":
        return [x for v in args for x in v]
    if op in ("$toUpper", "$toLower"):
        s = "" if first is None else str(first)
        return s.upper() if op == "$toUpper" else s.lower()
    if op == "$toString":
        return str(first).lower() if isinstance(first, bool) else str(first)
    if op == "$toInt":
        return int(float(first))
    if op == "$toDouble":
        return float(first)
    if op in ("$substr", "$substrCP"):
        s, start, n = args
        s = "" if s is None else str(s)
        return s[start:] if n < 0 else s[start:start + n]
    if op == "$split":
        return first.split(args[1])
    if op in ("$year", "$month", "$dayOfMonth", "$hour"):
        return getattr(first, {"$dayOfMonth": "day"}.get(op, op[1:]))
    if op == "$mergeObjects":
        out = {}
        for v in (first if len(args) == 1 and isinstance(first, list) else args):
            out.update(v or {})
        return out
    raise DbError(f"unsupported aggregation operator {op}")


def _hold(n):
    if n > MAX_HELD:
        raise DbError(f"aggregation would hold more than {MAX_HELD} items in memory - add $match / $limit", 413)


def _copy_set(doc, path, value):
    """Set a dotted path without changing the input document."""
    head, _, rest = path.partition(".")
    out = dict(doc)
    if rest:
        out[head] = _copy_set(out[head] if isinstance(out.get(head), dict) else {}, rest, value)
    elif value is _MISSING:
        out.pop(head, None)
    else:
        out[head] = value
    return out


class _Order:
    __slots__ = ("v", "n")

    def __init__(self, doc, spec, n):
        self.n = n
        self.v = [(_type_key((_values(doc, f) or [None])[0]), d) for f, d in spec]

    def __lt__(self, o):
        for (a, d), (b, _) in zip(self.v, o.v):
            if a != b:
                return a < b if d > 0 else a > b
        return self.n < o.n


def _sorted(docs, spec, top=None):
    count = itertools.count()
    key = lambda d: _Order(d, spec, next(count))
    if top is not None:
        _hold(top)
        return heapq.nsmallest(top, docs, key=key)
    held = list(itertools.islice(docs, MAX_HELD + 1))
    _hold(len(held))
    return sorted(held, key=key)


def _group(docs, spec, env):
    groups, held = {}, 0
    fields = [(k, *next(iter(v.items()))) for k, v in spec.items() if k != "_id"]
    for doc in docs:
        gid = _val(spec.get("_id"), doc, env)
        key = repr(_type_key(gid))
        state = groups.get(key)
        if state is None:
            held += 1
            state = groups[key] = (gid, {n: [] if op in ("$push", "$addToSet") else {} if op == "$avg" else None
                                         for n, op, _ in fields})
        acc = state[1]
        for name, op, expr in fields:
            v = 1 if op == "$count" else ev(expr, doc, env)
            old = acc[name]
            if op in ("$sum", "$count"):
                ok = isinstance(v, (int, float)) and not isinstance(v, bool)
                acc[name] = (old or 0) + (v if ok else 0)
            elif op == "$avg":
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    old["s"], old["n"] = old.get("s", 0) + v, old.get("n", 0) + 1
            elif op in ("$min", "$max"):
                if v is not _MISSING and v is not None and (
                        old is None or (_type_key(v) < _type_key(old) if op == "$min" else _type_key(v) > _type_key(old))):
                    acc[name] = v
            elif op in ("$first", "$last"):
                if op == "$last" or "_seen_" + name not in acc:
                    acc[name], acc["_seen_" + name] = None if v is _MISSING else v, True
            elif op == "$push":
                if v is not _MISSING:
                    old.append(v)
                    held += 1
            elif op == "$mergeObjects":
                acc[name] = dict(old or {}, **(v if isinstance(v, dict) else {}))
            elif op in ("$stdDevPop", "$stdDevSamp"):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    acc[name] = old or []
                    acc[name].append(v)
                    held += 1
            elif op == "$addToSet":
                if v is not _MISSING and all(_type_key(v) != _type_key(x) for x in old):
                    old.append(v)
                    held += 1
            else:
                raise DbError(f"unsupported accumulator {op}")
        _hold(held)
    for gid, acc in groups.values():
        out = {"_id": gid}
        for name, op, _ in fields:
            v = acc[name]
            if op == "$avg":
                v = v["s"] / v["n"] if v else None
            elif op in ("$stdDevPop", "$stdDevSamp"):
                n = len(v or [])
                minimum = 1 if op == "$stdDevPop" else 2
                v = (statistics.pstdev if op == "$stdDevPop" else statistics.stdev)(v) if n >= minimum else None
            out[name] = v
        yield out


def _project(docs, spec, env):
    plain = all(v in (0, 1, True, False) and not isinstance(v, (dict, str)) for v in spec.values())
    for d in docs:
        if plain:
            yield project(d, spec)
            continue
        out = {"_id": d["_id"]} if "_id" in d and spec.get("_id", 1) not in (0, False) else {}
        for path, expr in spec.items():
            if expr in (0, False) and not isinstance(expr, str):
                continue
            v = _get(d, path) if expr in (1, True) and not isinstance(expr, str) else ev(expr, d, env)
            if v is not _MISSING:
                out = _copy_set(out, path, v)
        yield out


def _unwind(docs, spec):
    spec = {"path": spec} if isinstance(spec, str) else spec
    path, keep, index = spec["path"][1:], spec.get("preserveNullAndEmptyArrays"), spec.get("includeArrayIndex")
    for d in docs:
        v = _get(d, path)
        items = v if isinstance(v, list) else [] if v is _MISSING or v is None else [v]
        if not items and keep:
            out = _copy_set(d, path, _MISSING) if isinstance(v, list) else d
            yield dict(out, **{index: None}) if index else out
        for i, item in enumerate(items):
            out = _copy_set(d, path, item)
            yield dict(out, **{index: i}) if index else out


def _lookup(docs, spec, source, env):
    if "pipeline" in spec or "let" in spec:
        other = list(itertools.islice(source(spec["from"]), MAX_HELD + 1))
        _hold(len(other))
        for d in docs:
            inner = dict(env, **{k: _val(v, d, env) for k, v in (spec.get("let") or {}).items()})
            rows = other
            if "localField" in spec:
                local = {dumps(v) for v in (_values(d, spec["localField"]) or [None])}
                rows = [f for f in other if local & {dumps(v) for v in (_values(f, spec["foreignField"]) or [None])}]
            yield _copy_set(d, spec["as"], list(run(iter(rows), spec.get("pipeline") or [], source, inner)))
        return
    foreign, held = {}, 0
    for f in source(spec["from"]):                  # hash join: the foreign side is read once
        held += 1
        _hold(held)
        vals = _values(f, spec["foreignField"]) or [None]
        for v in {repr(_type_key(x)) for val in vals for x in (val if isinstance(val, list) else [val])}:
            foreign.setdefault(v, []).append(f)
    for d in docs:
        vals = _values(d, spec["localField"]) or [None]
        found = {}
        for val in vals:
            for x in val if isinstance(val, list) else [val]:
                for f in foreign.get(repr(_type_key(x)), ()):
                    found[dumps(f["_id"])] = f
        yield _copy_set(d, spec["as"], list(found.values()))


def _matches(doc, flt, env):
    """$match, where $expr may use $lookup's `let` variables."""
    rest = dict(flt)
    if "$expr" in rest and not _truth(ev(rest.pop("$expr"), doc, env)):
        return False
    for op in ("$and", "$or"):
        if op in rest:
            results = (_matches(doc, f, env) for f in rest.pop(op))
            if not (all(results) if op == "$and" else any(results)):
                return False
    return match(doc, rest)


def _bucket(docs, a, env, auto):
    held = list(itertools.islice(docs, MAX_HELD + 1))
    _hold(len(held))
    output = a.get("output") or {"count": {"$sum": 1}}
    keyed = [(_val(a["groupBy"], d, env), d) for d in held]
    groups = []
    if auto:
        keyed.sort(key=lambda p: _type_key(p[0]))
        size = max(1, round(len(keyed) / a["buckets"]))
        i = 0
        while i < len(keyed):
            j = len(keyed) if len(groups) == a["buckets"] - 1 else min(i + size, len(keyed))
            while j < len(keyed) and keyed[j][0] == keyed[j - 1][0]:
                j += 1
            high = keyed[j][0] if j < len(keyed) else keyed[-1][0]
            groups.append(({"min": keyed[i][0], "max": high}, [d for _, d in keyed[i:j]]))
            i = j
    else:
        bounds = a["boundaries"]
        boxes, other = [[] for _ in bounds[:-1]], []
        for v, d in keyed:
            for n, (lo, hi) in enumerate(zip(bounds, bounds[1:])):
                if _type_key(lo) <= _type_key(v) < _type_key(hi):
                    boxes[n].append(d)
                    break
            else:
                if "default" not in a:
                    raise DbError("$bucket: a value is outside the boundaries and there is no default")
                other.append(d)
        groups = list(zip(bounds, boxes)) + ([(a["default"], other)] if other else [])
    for gid, rows in groups:
        if rows:
            out = next(_group(iter(rows), dict(output, _id=None), env))
            out["_id"] = gid
            yield out


def run(docs, pipeline, source, env=None):
    """docs: iterator of documents. source(name) -> documents of another collection (for $lookup)."""
    env = env or {}
    i = 0
    while i < len(pipeline):
        stage = pipeline[i]
        if not isinstance(stage, dict) or len(stage) != 1:
            raise DbError("each pipeline stage must have exactly one $operator")
        op, a = next(iter(stage.items()))
        if op == "$match":
            docs = (d for d in docs if _matches(d, a, env))
        elif op == "$project":
            docs = _project(docs, a, env)
        elif op in ("$addFields", "$set"):
            def add(src, spec=a):
                for d in src:
                    out = d
                    for path, expr in spec.items():
                        out = _copy_set(out, path, ev(expr, d, env))
                    yield out
            docs = add(docs)
        elif op == "$unset":
            docs = _project(docs, {f: 0 for f in ([a] if isinstance(a, str) else a)}, env)
        elif op == "$group":
            docs = _group(docs, a, env)
        elif op == "$sort":
            top = None
            following = pipeline[i + 1] if i + 1 < len(pipeline) else {}
            if "$limit" in following:
                top = following["$limit"]
            docs = iter(_sorted(docs, list(a.items()), top))
        elif op == "$limit":
            docs = itertools.islice(docs, a)
        elif op == "$skip":
            docs = itertools.islice(docs, a, None)
        elif op == "$unwind":
            docs = _unwind(docs, a)
        elif op == "$lookup":
            docs = _lookup(docs, a, source, env)
        elif op == "$unionWith":
            spec = {"coll": a} if isinstance(a, str) else a
            docs = itertools.chain(docs, run(source(spec["coll"]), spec.get("pipeline") or [], source, env))
        elif op in ("$bucket", "$bucketAuto"):
            docs = iter(_bucket(docs, a, env, op == "$bucketAuto"))
        elif op == "$count":
            n = sum(1 for _ in docs)
            docs = iter([{a: n}] if n else [])
        elif op == "$sortByCount":
            docs = iter(_sorted(_group(docs, {"_id": a, "count": {"$sum": 1}}, env), [("count", -1)]))
        elif op in ("$replaceRoot", "$replaceWith"):
            expr = a["newRoot"] if op == "$replaceRoot" else a
            docs = (ev(expr, d, env) for d in docs)
        elif op == "$sample":
            held = list(itertools.islice(docs, MAX_HELD + 1))
            _hold(len(held))
            docs = iter(random.sample(held, min(a["size"], len(held))))
        elif op == "$facet":
            held = list(itertools.islice(docs, MAX_HELD + 1))
            _hold(len(held))
            docs = iter([{name: list(run(iter(held), sub, source, env)) for name, sub in a.items()}])
        else:
            raise DbError(f"unsupported aggregation stage {op}")
        i += 1
    return docs
