#!/usr/bin/env python3
"""
mongo2tg - restore your MongoDB data onto the Telegram backup server (under your backup token).
Needs: Python 3.8+ and  pip install pymongo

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
import sys
import time
import urllib.error
import urllib.request

try:
    import bson
    from bson import json_util
except ImportError:
    sys.exit("Please install pymongo first:  pip install pymongo")

DEFAULT_URL = "__DEFAULT_URL__"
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


def main():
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
            p.error("--uri needs --db")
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
