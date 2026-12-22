"""Bot flow on a token card: MongoDB URL -> list databases -> pick -> copy into that token's database.
MongoDB is only read. The URL is kept in memory only, never stored or logged."""
import html
import json
import os
import re
import threading
import time

SESS = {}                       # admin uid -> session
_LOCK = threading.Lock()
BATCH_DOCS, BATCH_BYTES, MAX_BUTTONS = 500, 2 << 20, 40
TTL = 900                       # a forgotten URL is dropped after 15 minutes
URL_RE = re.compile(r"mongodb(\+srv)?://\S+")


def _clean(e):
    return html.escape(URL_RE.sub("mongodb://***", str(e))[:300])


def _mb(n):
    return f"{n / 1048576:.1f} MB"


def parse_pick(text, total):
    """'all', '2', '1,3,2,4', '2-4' -> indexes in the order typed; None if not understood."""
    if text.strip().lower() in ("all", "a"):
        return list(range(total))
    out = []
    for part in text.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if not m:
            return None
        lo, hi = int(m[1]), int(m[2] or m[1])
        if not 1 <= lo <= hi <= total:
            return None
        out += [i for i in range(lo - 1, hi) if i not in out]
    return out or None


def db_report(hub, token):
    """What is stored in this token's database (the file backups list does not include it)."""
    s = {"token": token}
    st = _op(hub, s, "status", {})
    names = _op(hub, s, "collections", {})["collections"]
    if not names:
        return "🗄 या token मध्ये अजून database backup नाही."
    dbs = {}
    for name in names:
        db, _, coll = name.partition(".")
        if not coll:                                        # collection written without a database name
            db, coll = "(DB नाव नाही)", name
        dbs.setdefault(db, []).append((coll, _op(hub, s, "count", {"collection": name})["count"]))
    lines = ["🗄 <b>Database backup</b>",
             f"Documents: {st['documents']} · {_mb(st['bytes'])} / {_mb(st['limit_bytes'])}",
             "Telegram वर: " + ("✅ save झालं" if st["on_telegram"] else "⏳ अजून upload बाकी")]
    for db, colls in sorted(dbs.items()):
        lines += ["", f"📁 <b>{html.escape(db)}</b> ({len(colls)} collections)"]
        lines += [f"  • {html.escape(c)} — {n}" for c, n in colls]
    text = ""
    for line in lines:
        if len(text) + len(line) > 3800:
            return text + "… आणखी आहेत"
        text += line + "\n"
    return text


def show_db(hub, chat, token):
    def work():                                             # may first download from Telegram: not in the bot loop
        try:
            text = db_report(hub, token)
        except Exception as e:
            text = f"❌ Database वाचता आला नाही: {_clean(e)}"
        hub.tg("sendMessage", chat_id=chat, parse_mode="HTML", text=text)
    threading.Thread(target=work, daemon=True).start()


def send_client(hub, chat):
    """tgmongo.py = the file another project needs to use this database."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "files", "tgmongo.py")
    if not hub._send_document(chat, path, "दुसऱ्या project मध्ये ही file ठेवा आणि import बदला:\n"
                              "from tgmongo import MongoClient"):
        hub.tg("sendMessage", chat_id=chat, text="❌ File पाठवता आली नाही, परत प्रयत्न करा.")


def ask_url(hub, uid, chat, token):
    with _LOCK:
        if SESS.get(uid, {}).get("running"):
            hub.tg("sendMessage", chat_id=chat, text="⏳ एक Mongo backup आधीच चालू आहे. तो संपू द्या.")
            return
        SESS[uid] = {"token": token, "picked": [], "dbs": [], "uri": None, "at": time.time()}
    hub.PENDING[uid] = ("mdburl",)
    hub.tg("sendMessage", chat_id=chat, parse_mode="HTML", text=(
        "🍃 <b>तुमचा MongoDB URL पाठवा</b>\n<code>mongodb+srv://user:pass@cluster/</code>\n\n"
        "तुमचा message लगेच delete केला जाईल. URL save होत नाही.\nरद्द: /cancel"))


def got_url(hub, uid, chat, text, mid):
    if mid:
        hub.tg("deleteMessage", chat_id=chat, message_id=mid)        # it holds the password
    s = SESS.get(uid)
    if not s:
        hub.PENDING.pop(uid, None)
        return
    if not URL_RE.fullmatch(text.strip()):
        hub.tg("sendMessage", chat_id=chat, text="❌ mongodb:// किंवा mongodb+srv:// ने सुरू होणारा URL पाठवा (किंवा /cancel)")
        return
    hub.PENDING.pop(uid, None)
    hub.tg("sendMessage", chat_id=chat, text="⏳ MongoDB ला connect करतोय…")
    threading.Thread(target=_list, args=(hub, uid, chat, s, text.strip()), daemon=True).start()


def _connect(uri):
    from pymongo import MongoClient
    return MongoClient(uri, serverSelectionTimeoutMS=15000)


def _list(hub, uid, chat, s, uri):
    try:
        client = _connect(uri)
        try:
            dbs = []
            for name in sorted(client.list_database_names()):
                if name in ("admin", "local", "config"):
                    continue
                try:
                    size = client[name].command("dbstats").get("dataSize", 0)
                except Exception:
                    size = 0
                dbs.append((name, size))
        finally:
            client.close()
    except Exception as e:
        hub.PENDING[uid] = ("mdburl",)
        hub.tg("sendMessage", chat_id=chat, parse_mode="HTML",
               text=f"❌ Connect झालं नाही: {_clean(e)}\n\nURL परत पाठवा (किंवा /cancel)")
        return
    if SESS.get(uid) is not s:
        return
    if not dbs:
        hub.tg("sendMessage", chat_id=chat, text="ℹ️ एकही database सापडला नाही (user ला list करण्याची permission आहे का?)")
        return
    s.update(uri=uri, dbs=dbs, picked=[], at=time.time())
    hub.PENDING[uid] = ("mdbpick",)
    _expire(hub, uid, s)
    hub.show(chat, None, *_view(s))


def _expire(hub, uid, s):
    def drop():
        with _LOCK:
            if SESS.get(uid) is s and not s.get("running"):
                SESS.pop(uid, None)
                if hub.PENDING.get(uid, ("",))[0] == "mdbpick":
                    hub.PENDING.pop(uid, None)
    t = threading.Timer(TTL, drop)
    t.daemon = True
    t.start()


def _view(s):
    lines = ["🗄 <b>कोणत्या DB चा backup घ्यायचा?</b>", ""]
    rows = []
    for i, (name, size) in enumerate(s["dbs"]):
        mark = "✅" if i in s["picked"] else "▫️"
        if len("\n".join(lines)) < 3400:
            lines.append(f"{i + 1}. {mark} <code>{html.escape(name)}</code> — {_mb(size)}")
        if i < MAX_BUTTONS:
            rows.append([{"text": f"{mark} {i + 1}. {name}"[:60], "callback_data": f"dt:{i}"}])
    lines += ["", "Button दाबून निवडा, किंवा number पाठवा: <code>1,3,2,4</code> / <code>2-4</code> / <code>all</code>"]
    rows.append([{"text": "☑️ Select all (पूर्ण MongoDB)", "callback_data": "da"}])
    rows.append([{"text": f"▶️ Backup सुरू करा ({len(s['picked'])})", "callback_data": "dg"}])
    rows.append([{"text": "✖️ रद्द", "callback_data": "dx"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def got_pick(hub, uid, chat, text):
    s = SESS.get(uid)
    if not s or not s["dbs"]:
        hub.PENDING.pop(uid, None)
        hub.tg("sendMessage", chat_id=chat, text="⌛ Session संपलं. Token card वरून परत सुरू करा.")
        return
    chosen = parse_pick(text, len(s["dbs"]))
    if chosen is None:
        hub.tg("sendMessage", chat_id=chat, text="❌ समजलं नाही. उदा: 1,3,2,4 किंवा 2-4 किंवा all (रद्द: /cancel)")
        return
    s["picked"] = chosen
    _start(hub, uid, chat, s)


def callback(hub, uid, chat, mid, parts, ans):
    kind, s = parts[0], SESS.get(uid)
    if kind == "dx":
        if s and s.get("running"):
            s["stop"] = True
            ans("⏹ थांबवतोय…")
        else:
            SESS.pop(uid, None)
            hub.PENDING.pop(uid, None)
            ans("रद्द केलं")
        return
    if not s or not s["dbs"]:
        ans("Session संपलं — token card वरून परत सुरू करा", True)
        return
    if s.get("running"):
        ans("Backup चालू आहे")
        return
    if kind == "dt":
        i = int(parts[1])
        if i < len(s["dbs"]):
            s["picked"].remove(i) if i in s["picked"] else s["picked"].append(i)
        ans()
        hub.show(chat, mid, *_view(s))
    elif kind == "da":
        s["picked"] = [] if len(s["picked"]) == len(s["dbs"]) else list(range(len(s["dbs"])))
        ans()
        hub.show(chat, mid, *_view(s))
    elif kind == "dg":
        if not s["picked"]:
            ans("आधी किमान एक DB निवडा", True)
            return
        ans("▶️ सुरू")
        _start(hub, uid, chat, s)


def _start(hub, uid, chat, s):
    with _LOCK:
        if s.get("running"):
            return
        s["running"] = True
    hub.PENDING.pop(uid, None)
    threading.Thread(target=_run, args=(hub, uid, chat, s), daemon=True).start()


class _Stop(Exception):
    pass


def _op(hub, s, op, body):
    """One operation on this token's database; busy / starting up (503) is retried."""
    import tgdb
    engine, token = hub.STORAGE._db_engine, s["token"]
    for attempt in range(8):
        info = engine.tokens.get_token(token)
        if not info:
            raise RuntimeError("token रद्द किंवा बदलला गेला")
        try:
            if op == "flush":
                engine.flush(engine.open(token)[0])
                return {}
            return engine.run(token, op, body, int(info["limit_mb"]) << 20)
        except tgdb.DbError as e:
            if e.status != 503 or attempt == 7:
                raise
            time.sleep(min(30, 3 * (attempt + 1)))


def _batches(cursor):
    from bson import json_util
    out, size = [], 0
    for doc in cursor:
        line = json_util.dumps(doc, json_options=json_util.CANONICAL_JSON_OPTIONS)
        if out and (len(out) >= BATCH_DOCS or size + len(line) > BATCH_BYTES):
            yield out
            out, size = [], 0
        out.append(line)
        size += len(line)
    if out:
        yield out


def _index(name, index, info):
    keys = [[f, int(d) if isinstance(d, float) else d] for f, d in info["key"] if f not in ("_fts", "_ftsx")]
    keys += [[f, "text"] for f in info.get("weights", {})]
    body = {"collection": name, "name": index, "keys": keys}
    body.update({k: info[k] for k in ("unique", "sparse", "expireAfterSeconds", "partialFilterExpression", "weights")
                 if k in info})
    return body


def _run(hub, uid, chat, s):
    import tgdb
    total, done, skipped, error, client = 0, [], [], "", None
    r = hub.tg("sendMessage", chat_id=chat, text="⏳ Backup सुरू होतोय…")
    mid = ((r or {}).get("result") or {}).get("message_id")
    stop_kb = {"inline_keyboard": [[{"text": "⏹ थांबवा", "callback_data": "dx"}]]}
    last = 0
    try:
        client = _connect(s["uri"])
        for pos, i in enumerate(s["picked"], 1):
            dbname = s["dbs"][i][0]
            db = client[dbname]
            colls = sorted(c["name"] for c in db.list_collections(filter={"type": "collection"}))
            for coll in colls:
                if coll.startswith("system."):
                    continue
                name, n = f"{dbname}.{coll}", 0
                if not tgdb._NAME_OK.match(name):
                    skipped.append(f"{name} (नावात space/special characters किंवा खूप लांब)")
                    continue
                for batch in _batches(db[coll].find({}).batch_size(BATCH_DOCS)):
                    if s.get("stop"):
                        raise _Stop()
                    _op(hub, s, "import", tgdb.loads(
                        '{"collection":%s,"documents":[%s]}' % (json.dumps(name), ",".join(batch))))
                    n += len(batch)
                    total += len(batch)
                    if mid and time.time() - last > 4:
                        last = time.time()
                        hub.tg("editMessageText", chat_id=chat, message_id=mid, reply_markup=stop_kb,
                               text=f"⏳ DB {pos}/{len(s['picked'])}\n{name}: {n} documents\nएकूण: {total}")
                for index, info in db[coll].index_information().items():
                    if index != "_id_":
                        try:
                            _op(hub, s, "create_index", _index(name, index, info))
                        except tgdb.DbError as e:
                            skipped.append(f"index {name}.{index}: {e}")
            done.append(dbname)
    except _Stop:
        error = "तुम्ही थांबवला"
    except Exception as e:
        error = str(e)
    finally:
        if client:
            client.close()

    saved = False
    try:
        if total:
            if mid:
                hub.tg("editMessageText", chat_id=chat, message_id=mid, text="🔒 Telegram वर encrypted save करतोय…")
            _op(hub, s, "flush", {})
            saved = True
    except Exception as e:
        print(f"mongo backup: flush failed: {type(e).__name__}", flush=True)

    head = "❌ <b>Backup अर्धवट</b>" if error else "✅ <b>Backup पूर्ण</b>"
    lines = [head, f"Documents: {total} · पूर्ण DB: {len(done)}/{len(s['picked'])}"]
    lines += [f"• <code>{html.escape(d)}</code>" for d in done[:30]]
    if error:
        lines += ["", f"कारण: {_clean(error)}", "परत चालवलं तरी documents duplicate होत नाहीत."]
    if total:
        lines += ["", "Telegram वर save झालं." if saved else
                  "⚠️ Server disk वर आहे, Telegram वर अजून नाही — background मध्ये परत प्रयत्न होईल."]
    if skipped:
        lines += ["", f"⚠️ Copy न झालेले ({len(skipped)}):"] + [_clean(x) for x in skipped[:10]]
    s["uri"] = None
    with _LOCK:
        SESS.pop(uid, None)
    hub.tg("sendMessage", chat_id=chat, parse_mode="HTML", text="\n".join(lines)[:4000])
    if done:
        send_client(hub, chat)
