#!/usr/bin/env python3
"""
mongo2tg - restore your MongoDB data onto the Telegram backup server (under your backup token).
Needs: Python 3.8+ and  pip install pymongo

  0) easiest - run it with no options and answer the questions
  python3 mongo2tg.py

  export TGBAK_TOKEN=bk_tok_...

  # 1) from a live MongoDB
  python3 mongo2tg.py --uri "mongodb+srv://user:pass@cluster/..." --db mydb
  # 2) from a mongodump folder (the folder that holds the .bson / .bson.gz files)
  python3 mongo2tg.py --dump dump/mydb
  # 3) from one mongoexport file (.json array or one document per line)
  python3 mongo2tg.py --file users.json --collection users

Options: --collections a,b   only these     --drop   empty each target collection first
         --dry-run           only count, send nothing
Running it again is safe: documents are matched by _id (changed ones are replaced, nothing is duplicated).
Your MongoDB is only read, never changed. Indexes, views and users are not copied.
"""
import argparse
import getpass
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import bson
    from bson import json_util
except ImportError:
    sys.exit("Please install pymongo first:  pip install pymongo")

DEFAULT_URL = "__DEFAULT_URL__"
if DEFAULT_URL.startswith("__"):                         # not downloaded from a server: use the owner's server
    DEFAULT_URL = "https://dangerous-pet-mpsc-7c9b4b98.koyeb.app"
OPT = json_util.CANONICAL_JSON_OPTIONS
BATCH_DOCS, BATCH_BYTES = 1000, 4 << 20


def call(url, token, op, payload, tries=12):
    """Every operation used here is safe to repeat."""
    for attempt in range(tries):
        req = urllib.request.Request(f"{url}/hapi/db/{op}", data=payload, method="POST",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json_util.loads(r.read(), json_options=OPT)
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("msg")
            except Exception:
                msg = f"HTTP {e.code}"
            if e.code < 500:
                sys.exit(f"\nserver refused: {msg}")
        except OSError as e:
            msg = str(e)
        if attempt == tries - 1:
            sys.exit(f"\ngave up: {msg}\nRun the same command again - finished documents are not sent twice.")
        print(f"\n  retrying ({msg})", file=sys.stderr)
        time.sleep(min(30, 3 * (attempt + 1)))


def from_uri(uri, dbname, only):
    from pymongo import MongoClient
    db = MongoClient(uri, serverSelectionTimeoutMS=15000)[dbname]
    names = [c["name"] for c in db.list_collections(filter={"type": "collection"})]
    if not names:
        sys.exit(f"no collections found in database '{dbname}' - check --db")
    for n in sorted(names):
        if not n.startswith("system.") and (not only or n in only):
            yield n, db[n].find({}).batch_size(500)


def from_dump(folder, only):
    files = sorted(f for f in os.listdir(folder) if f.endswith((".bson", ".bson.gz")))
    if not files:
        sys.exit(f"no .bson files in {folder} (give the database folder inside the dump)")

    def docs(path):
        with (gzip.open if path.endswith(".gz") else open)(path, "rb") as f:
            yield from bson.decode_file_iter(f)
    for fn in files:
        n = fn[:-3] if fn.endswith(".gz") else fn
        n = n[:-5]
        if not n.startswith("system.") and (not only or n in only):
            yield n, docs(os.path.join(folder, fn))


def from_file(path, name):
    def docs():
        with open(path, encoding="utf-8") as f:
            first = f.read(1)
            while first.isspace():
                first = f.read(1)
            f.seek(0)
            if first == "[":
                yield from json_util.loads(f.read())
            else:
                for line in f:
                    if line.strip():
                        yield json_util.loads(line)
    yield name, docs()


def batches(docs):
    out, size = [], 0
    for d in docs:
        if "_id" not in d:
            sys.exit("a document has no _id (export with mongoexport / mongodump so reruns do not duplicate data)")
        s = json_util.dumps(d, json_options=OPT)
        if out and (len(out) >= BATCH_DOCS or size + len(s) > BATCH_BYTES):
            yield out
            out, size = [], 0
        out.append(s)
        size += len(s)
    if out:
        yield out


NAME_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,119}$")


def ask(question, default=""):
    try:
        return input(question + (f" [{default}]" if default else "") + ": ").strip() or default
    except (EOFError, KeyboardInterrupt):
        sys.exit("\ncancelled")


def pick(text, total):
    """'all', '2', '1,3' or '2-4' -> list of indexes; None when not understood."""
    if text.lower() in ("all", "a"):
        return list(range(total))
    chosen = set()
    for part in text.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            return None
        lo, hi = int(m[1]), int(m[2] or m[1])
        if not 1 <= lo <= hi <= total:
            return None
        chosen.update(range(lo - 1, hi))
    return sorted(chosen) or None


CONFIG = os.path.join(os.path.expanduser("~"), ".tgbak_db.json")    # remembers the URL only, never the token


def default_url():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)["url"]
    except (OSError, ValueError, KeyError):
        return DEFAULT_URL


def remember_url(url):
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump({"url": url}, f)
    except OSError:
        pass


def copy_indexes(collection, url, token, name):
    """-> list of indexes that could not be copied."""
    failed = []
    for index, info in collection.index_information().items():
        if index == "_id_":
            continue
        keys = [[f, int(d) if isinstance(d, float) else d] for f, d in info["key"] if f not in ("_fts", "_ftsx")]
        if "weights" in info:                            # MongoDB reports text indexes as _fts / _ftsx
            keys += [[f, "text"] for f in info["weights"]]
        body = {"collection": name, "name": index, "keys": keys}
        body.update({k: info[k] for k in ("unique", "sparse", "expireAfterSeconds", "partialFilterExpression", "weights")
                     if k in info})
        try:
            call(url, token, "create_index", json_util.dumps(body, json_options=OPT).encode())
        except SystemExit as e:
            failed.append(f"index {name}.{index}: {str(e).strip()}")
    return failed


def wizard(uri=None):
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    print("\n=== MongoDB -> Telegram backup ===\n")
    while True:
        uri = uri or ask("1) MongoDB URL (mongodb://... or mongodb+srv://...)")
        try:
            mongo = MongoClient(uri, serverSelectionTimeoutMS=15000)
            names = sorted(n for n in mongo.list_database_names() if n not in ("admin", "local", "config"))
            break
        except (PyMongoError, ValueError) as e:
            print(f"   could not connect: {str(e)[:200]}\n")
            uri = None
    if not names:
        sys.exit("no databases found (does this user have permission to list them?)")

    info = []
    print("\n2) Databases found:\n")
    for i, n in enumerate(names, 1):
        db = mongo[n]
        colls = sorted(c["name"] for c in db.list_collections(filter={"type": "collection"})
                       if not c["name"].startswith("system."))
        try:
            size = db.command("dbstats").get("dataSize", 0)
        except PyMongoError:
            size = 0
        info.append((n, colls, size))
        print(f"   {i}. {n:30s} {len(colls):4d} collections {size / 1048576:10.1f} MB")

    while True:
        chosen = pick(ask("\n3) Which to back up? (number, 1,3 or 2-4, or all)"), len(names))
        if chosen is not None:
            break
        print("   not understood")

    env = os.environ.get("TGDB_URI", "")
    while True:
        target = env or ask("\n4) Backup URL (Enter = default, or type a new one)", default_url())
        env = ""
        u = urllib.parse.urlsplit(target[5:] if target.startswith("tgdb+") else target)
        url = f"{u.scheme}://{u.netloc.rpartition('@')[2]}{u.path}".rstrip("/")
        token = urllib.parse.unquote(u.username or "")
        if not u.netloc or not (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))):
            print("   use an https:// url")
            continue
        token = token or getpass.getpass("5) Backup token (hidden while typing/pasting): ").strip()
        try:
            st = call(url, token, "status", b"{}", tries=4)
            remember_url(url)
            break
        except SystemExit as e:
            print(f"   {str(e).strip()}")

    size = sum(info[i][2] for i in chosen)
    free = st["limit_bytes"] - st["bytes"]
    print(f"\n   data about {size / 1048576:.1f} MB, token has {free / 1048576:.1f} MB free")
    if size * 1.3 > free:                     # Extended JSON is bigger than BSON
        print("   WARNING: it may not fit - raise the limit in the bot with /setlimit")
    if ask("   Start backup? (y/n)", "y").lower() not in ("y", "yes"):
        sys.exit("cancelled")

    done, skipped = {}, []
    for i in chosen:
        dbname, colls, _ = info[i]
        for coll in colls:
            target_name = f"{dbname}.{coll}"
            if not NAME_OK.match(target_name):
                skipped.append(f"{target_name} (name has spaces/special characters or is too long)")
                continue
            n = 0
            for batch in batches(mongo[dbname][coll].find({}).batch_size(500)):
                body = '{"collection":%s,"documents":[%s]}' % (json.dumps(target_name), ",".join(batch))
                call(url, token, "import", body.encode())
                n += len(batch)
                print(f"\r   {target_name}: {n} documents", end="", flush=True)
            print(f"\r   {target_name}: {n} documents")
            done[target_name] = n
            skipped += copy_indexes(mongo[dbname][coll], url, token, target_name)

    print("\nsaving to Telegram (encrypted) ...")
    call(url, token, "flush", b"{}")
    bad = []
    for name, n in done.items():
        have = call(url, token, "count", json.dumps({"collection": name}).encode())["count"]
        if have < n:
            bad.append(f"{name}: source {n}, server {have}")
    for line in skipped:
        print("   NOT COPIED:", line)
    if bad:
        sys.exit("count mismatch:\n  " + "\n  ".join(bad))
    scheme, host = url.split("://", 1)
    print(f"\ndone: {sum(done.values())} documents in {len(done)} collection(s).\n"
          f"\nIn your project change only this:\n"
          f"   from tgmongo import MongoClient        # instead of: from pymongo import MongoClient\n"
          f"   TGDB_URI=tgdb+{scheme}://YOUR_TOKEN@{host}\n"
          f"Get tgmongo.py:  curl -fsSL {url}/hapi/db/client -o tgmongo.py")


def main():
    if not any(a.split("=")[0] in ("--uri", "--dump", "--file", "-h", "--help") for a in sys.argv[1:]):
        return wizard()
    p = argparse.ArgumentParser(description="Restore MongoDB data to the Telegram backup server")
    p.add_argument("--url", default=os.environ.get("TGBAK_URL") or DEFAULT_URL)
    p.add_argument("--token", default=os.environ.get("TGBAK_TOKEN"), help="better: env TGBAK_TOKEN")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--uri", help="MongoDB connection string")
    src.add_argument("--dump", help="mongodump database folder")
    src.add_argument("--file", help="mongoexport .json / .jsonl")
    p.add_argument("--db", help="database name (with --uri)")
    p.add_argument("--collection", help="target collection (with --file)")
    p.add_argument("--collections", help="comma separated list")
    p.add_argument("--drop", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    url = a.url.rstrip("/")
    token = a.token
    if not a.dry_run:
        if not url or url.startswith("__"):
            sys.exit("--url is required")
        if not url.startswith("https://") and not url.startswith(("http://127.0.0.1", "http://localhost")):
            sys.exit("use an https:// url - the token and data must not travel unencrypted")
        token = token or getpass.getpass("Backup token: ").strip()
    only = set(a.collections.split(",")) if a.collections else None
    if a.uri:
        if not a.db:
            return wizard(a.uri)
        source = from_uri(a.uri, a.db, only)
    elif a.dump:
        source = from_dump(a.dump, only)
    else:
        if not a.collection:
            p.error("--file needs --collection")
        source = from_file(a.file, a.collection)

    done = {}
    for name, docs in source:
        if a.drop and not a.dry_run:
            call(url, token, "drop", json.dumps({"collection": name}).encode())
        n = 0
        for batch in batches(docs):
            if not a.dry_run:
                body = '{"collection":%s,"documents":[%s]}' % (json.dumps(name), ",".join(batch))
                call(url, token, "import", body.encode())
            n += len(batch)
            print(f"\r  {name}: {n} documents", end="", flush=True)
        print(f"\r  {name}: {n} documents")
        done[name] = n
    if a.dry_run:
        print(f"dry run: {sum(done.values())} documents in {len(done)} collection(s), nothing was sent")
        return

    print("saving to Telegram (encrypted) ...")
    call(url, token, "flush", b"{}")
    bad = []
    for name, n in done.items():
        have = call(url, token, "count", json.dumps({"collection": name}).encode())["count"]
        if have < n or (a.drop and have != n):
            bad.append(f"{name}: source {n}, server {have}")
    if bad:
        sys.exit("count mismatch:\n  " + "\n  ".join(bad))
    print(f"done: {sum(done.values())} documents in {len(done)} collection(s) are on the server and on Telegram")


if __name__ == "__main__":
    main()
