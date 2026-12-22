import mongo_bot
import sys
import token_manager
"""
Render server = मूक मध्यस्थ (silent middleman) + Telegram admin bot.

• बाहेरच्या कुणालाही काहीही दिसत नाही — सगळे routes रिकामा 404 देतात
  (फक्त /, /health, /healthz → "ok", तुमच्या heartbeat / health check साठी).
• Bot: कुणीही message केलं की PASSWORD मागतो (4 प्रयत्न). बरोबर password = admin.
  Admin ids आता fix नाहीत → admin चा Telegram account गेला तरी नव्या account ने
  password टाकून परत access मिळतो.
• PC → server: दर PC long-poll करतो (/api/sync). Button दाबताच command लगेच PC ला जातो.

Environment variables (Render dashboard → Environment):
  TELEGRAM_BOT_TOKEN  तुमच्या control bot चा token                         [required]
  ADMIN_PASSWORD      bot login password (किमान 10 अक्षरं, लांब ठेवा)       [required]
  COLAB_SECRET        तुमची secret (नवीन PC च्या .env मध्ये जाते)           [required]
  PANEL_PASSWORD      सगळ्या PC च्या web terminal चा password               [required]
  MONGODB_URI         Atlas URI — admin login/lockout restart नंतरही राहतात [strongly recommended]
  KOYEB_URL           default job/poll server URL (नवीन PC साठी)            [optional]
  SESSION_KEY         Telegram sessions encrypt करणारी Fernet key           [Telegram accounts साठी]
  TG_API_ID/TG_API_HASH  default api (login वेळी वेगळा देता येतो)          [optional]
  BW_LIMIT_GB / MAX_ACCOUNTS / MAX_UPLOAD_MB / MAX_MEDIA_MB                  [optional]
  ADMIN_CHAT_ID       (optional) कायमचे admin ids, password शिवाय — रिकामं सोडा
  LOCKOUT_HOURS       4 चुकीच्या प्रयत्नांनंतर block किती तास (default 24, 0 = कायमचं)
  ADMIN_SESSION_DAYS  login किती दिवस टिकतो (default 30, 0 = कधीच संपत नाही)
  LOGIN_GLOBAL_MAX    तासाला सगळ्यांचे मिळून चुकीचे प्रयत्न (default 20) → login 1 तास बंद
  AGENT_MASTER / PUBLIC_URL / MONGODB_DB                                     [optional]
"""
import os, re, hmac, html, json, time, base64, struct, hashlib, secrets, threading, collections
import urllib.request, urllib.parse
from pathlib import Path
from flask import Flask, request, Response, abort, jsonify, has_request_context, session
try:
    import tgweb                                    # Telegram accounts (optional)
except Exception as _e:                             # pragma: no cover
    tgweb = None
    print('tgweb load failed:', _e)

app = Flask(__name__)
STORAGE = None            # storage_app module, plugged in by app.py (Backup Browser, same bot)
MONITOR = None            # monitor module, plugged in by app.py (/memory page: all servers on one page)
FILES = Path(__file__).parent / 'files'

COLAB_SECRET = os.environ['COLAB_SECRET']
PANEL_PASSWORD = os.environ['PANEL_PASSWORD']
TG_TOKEN = os.environ['TELEGRAM_BOT_TOKEN']
ENV_ADMINS = {int(x) for x in os.environ.get('ADMIN_CHAT_ID', '').replace(' ', '').split(',') if x.strip().isdigit()}
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')
if len(ADMIN_PASSWORD) < 10:
    raise RuntimeError('ADMIN_PASSWORD env लागतो आणि किमान 10 अक्षरांचा हवा (लांब, वेगळा password ठेवा)')
MAX_TRIES = 4
LOCK_SECS = int(float(os.environ.get('LOCKOUT_HOURS', '24')) * 3600)     # 0 = कायमचं
SESSION_DAYS = int(os.environ.get('ADMIN_SESSION_DAYS', '30'))           # 0 = कधीच संपत नाही
GLOBAL_MAX = int(os.environ.get('LOGIN_GLOBAL_MAX', '20'))
FOREVER = 32503680000                                                    # सन 3000
ADMIN_TOTP_SECRET = re.sub(r'\s+', '', os.environ.get('ADMIN_TOTP_SECRET', '')).upper()
# 2FA password: typed instead of the Authenticator code, it passes the 2FA step too (works even without an Authenticator secret).
# The bot's prompt stays exactly the same — the user may type this password instead of the 6 digits.
ADMIN_2FA_PASSWORD = os.environ.get('ADMIN_2FA_PASSWORD', '').strip()
if ADMIN_2FA_PASSWORD and len(ADMIN_2FA_PASSWORD) < 8:
    print('[security] ADMIN_2FA_PASSWORD is shorter than 8 characters — ignored', flush=True)
    ADMIN_2FA_PASSWORD = ''
TOTP_ON = bool(ADMIN_TOTP_SECRET) or bool(ADMIN_2FA_PASSWORD)    # the 2FA step is always asked when either is set
if ADMIN_TOTP_SECRET:
    try:
        base64.b32decode(ADMIN_TOTP_SECRET + '=' * (-len(ADMIN_TOTP_SECRET) % 8))
    except Exception:
        raise RuntimeError('ADMIN_TOTP_SECRET चुकीचा आहे (base32 अक्षरं A-Z आणि 2-7 हवीत)')
STEALTH_TRIGGER = os.environ.get('STEALTH_TRIGGER', '').strip()          # असेल तर अनोळखीला उत्तरच नाही
STEPUP_SECS = int(float(os.environ.get('STEPUP_MINUTES', '10')) * 60)
SENSITIVE = {'t', 'u', 'ua', 'n', 'bk', 'ar', 'aa', 'tg', 'tr', 'tx', 'sl', 'kn', 'kg', 'ky', 'kz', 'wy', 'dm'}                            # यासाठी ताजा 2FA code लागतो
KOYEB_DEFAULT = [os.environ.get('KOYEB_URL', '').rstrip('/')]
AGENT_MASTER = os.environ.get('AGENT_MASTER') or hashlib.sha256(
    f'agent|{COLAB_SECRET}|{TG_TOKEN}'.encode()).hexdigest()
SYNC_WAIT = float(os.environ.get('SYNC_WAIT', '20'))
BOOT = time.time()

PCS = {}                         # pcid -> {name, st, ts, url, ev, cmds, offline}
RGS = {}                         # rgid -> {name, st, ts, ev, cmds, offline} (ReelGuard Android APKs)
RG_SECRET = os.environ.get('RG_SECRET', '').strip()
RG_ENABLED = len(RG_SECRET) >= 24
print(f"[security] ReelGuard sync: {'ENABLED' if RG_ENABLED else 'DISABLED — set RG_SECRET env var (24+ random chars) to enable'}", flush=True)
MAX_RGS, MAX_PCS, STALE_SECS = 200, 500, 24 * 3600     # caps + eviction so RGS / PCS can never grow without limit
TOKENS = {}                      # one-time install tokens
PENDING = {}                     # admin user id -> ('seturl', pcid|'ALL') | ('rgpass', rgid)
LOCK = threading.Lock()

# ── PC terminal (reverse-proxy via /api/sync long-poll) ──────────────────
# shell command output is routed back here so the browser can poll it.
# _SHELL_OUT[pcid] = deque of {id, line, ts}  (last 500 lines per PC)
_SHELL_OUT = {}                  # pcid -> deque
_SHELL_LOCK = threading.Lock()
_SHELL_OUT_MAX = 500
BAD = collections.defaultdict(list)


# ───────────────────────── helpers ─────────────────────────
def eq(a, b):
    return hmac.compare_digest(str(a).encode(), str(b).encode())

def esc(s):
    return html.escape(str(s), quote=False)

TRUST_PROXY = int(os.environ.get('TRUST_PROXY', '1') or 0)

def client_ip():
    ip = request.remote_addr or '?'
    if TRUST_PROXY > 0:
        parts = [p.strip() for p in request.headers.get('X-Forwarded-For', '').split(',') if p.strip()]
        if len(parts) >= TRUST_PROXY:
            ip = parts[-TRUST_PROXY]         # right-most = added by our own proxy; a visitor can't fake it
    return ip

_BAD_LOCK = threading.Lock()

def _bad_gc(now):
    """Drop expired failure records so BAD can't grow forever (caller holds _BAD_LOCK)."""
    for k in [k for k, v in BAD.items() if not v or now - v[-1] >= 600]:
        del BAD[k]

def throttle_check():
    ip, now = client_ip(), time.time()
    with _BAD_LOCK:
        hits = [t for t in BAD.get(ip, ()) if now - t < 600]
        if hits:
            BAD[ip] = hits
        else:
            BAD.pop(ip, None)
        if len(hits) >= 10:
            abort(404)                       # lockout सुद्धा 404 — काहीच कळू देत नाही

def bad_attempt():
    now = time.time()
    with _BAD_LOCK:
        if len(BAD) > 2000:
            _bad_gc(now)
        if len(BAD) > 20000:                 # hard cap: still under attack -> forget the oldest half
            for k in sorted(BAD, key=lambda x: BAD[x][-1] if BAD[x] else 0)[:len(BAD) // 2]:
                del BAD[k]
        BAD[client_ip()].append(now)
    abort(404)

def root_url():
    u = (os.environ.get('PUBLIC_URL') or os.environ.get('RENDER_EXTERNAL_URL') or '').rstrip('/')
    if not u and has_request_context():
        u = request.url_root.rstrip('/')
    if u.startswith('http://') and 'localhost' not in u and '127.0.0.1' not in u:
        u = 'https://' + u[len('http://'):]
    return u

def agent_key(pcid):
    return hmac.new(AGENT_MASTER.encode(), pcid.encode(), hashlib.sha256).hexdigest()[:40]

def text_resp(body):
    return Response(body, mimetype='text/plain', headers={'Cache-Control': 'no-store'})

try:                                # gunicorn स्वतः "Server: gunicorn" लिहितो — त्याचं नाव बदलतो
    import gunicorn.http.wsgi as _gw
    _gw.SERVER = 'web'
except Exception:
    pass

@app.after_request
def _hygiene(resp):
    resp.headers['Server'] = 'web'                         # gunicorn/Flask चं नाव लपवतो
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    return resp

# सगळ्या चुका रिकामा 404 — route अस्तित्वात आहे का नाही हे सुद्धा बाहेरून कळू नये
for _c in (400, 403, 404, 405, 429):
    app.register_error_handler(_c, lambda e: ('', 404))
app.register_error_handler(500, lambda e: ('', 500))


# ───────────────────────── Telegram ─────────────────────────
import http.client, socket, ssl

class _V4Conn(http.client.HTTPSConnection):
    """HTTPS connection that uses IPv4 ONLY and a short connect timeout.
    Root cause of the 45-90 s delays: api.telegram.org resolves to IPv6 first; the container has no working
    IPv6 route, so every NEW connection sat in sock.connect() until the OS gave up, and only then fell back."""
    def connect(self):
        last = None
        for fam, typ, proto, _, addr in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            sock = None
            try:
                sock = socket.socket(fam, typ, proto)
                sock.settimeout(5)                      # connect timeout
                sock.connect(addr)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                self.sock.settimeout(self.timeout)
                return
            except OSError as e:
                last = e
                if sock:
                    sock.close()
        raise last or OSError('no IPv4 address for ' + str(self.host))

_TL = threading.local()
_CTX = ssl.create_default_context()

def _conn(timeout):
    c = getattr(_TL, 'c', None)
    if c is None:
        c = _TL.c = _V4Conn('api.telegram.org', 443, timeout=timeout, context=_CTX)
    c.timeout = timeout
    if c.sock is not None:
        c.sock.settimeout(timeout)
    return c

def _drop():
    c = getattr(_TL, 'c', None)
    _TL.c = None
    if c is not None:
        try:
            c.close()
        except Exception:
            pass

def tg(method, **p):
    """Bot API call. Keep-alive connection per thread (no new TCP+TLS handshake per call), IPv4 only,
    5 s connect timeout, automatic retry on a stale / broken connection."""
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in p.items()}).encode()
    rto = 45 if method == 'getUpdates' else 20
    hdr = {'Content-Type': 'application/x-www-form-urlencoded', 'Connection': 'keep-alive'}
    last = None
    for attempt in range(3):
        try:
            c = _conn(rto)
            c.request('POST', f'/bot{TG_TOKEN}/{method}', body=data, headers=hdr)
            r = c.getresponse()
            raw = r.read()
            if r.status == 200:
                return json.loads(raw.decode('utf-8'))
            try:
                body = json.loads(raw.decode('utf-8'))
            except Exception:
                body = {}
            if not isinstance(body, dict):
                body = {}
            body['ok'] = False
            body.setdefault('error_code', r.status)
            if 'not modified' not in str(body.get('description', '')):
                print(f"tg {method} failed: HTTP {r.status} {body.get('description', '')}", flush=True)
            return body
        except (ConnectionError, http.client.HTTPException, socket.timeout, ssl.SSLError, OSError) as e:
            last = e
            _drop()                                   # broken / stale connection -> new one next time
            if method == 'getUpdates' and isinstance(e, socket.timeout):
                return {}                             # long-poll simply timed out
            time.sleep(0.3 * (attempt + 1))
        except Exception as e:
            _drop()
            print(f'tg {method} failed: {e}', flush=True)
            return {}
    if 'not modified' not in str(last):
        print(f'tg {method} failed: {last}', flush=True)
    return {}

def notify(text, kb=None):
    def go(chat):
        tg('sendMessage', chat_id=chat, text=text[:4000], parse_mode='HTML',
           disable_web_page_preview=True, **({'reply_markup': kb} if kb else {}))
    for chat in AUTH.admin_ids():
        threading.Thread(target=go, args=(chat,), daemon=True).start()

def online(pc):
    return time.time() - pc['ts'] < 90

def yn(v):
    return '❓' if v is None else ('✅' if v else '❌')

def fmt_dur(s):
    s = int(s or 0)
    h, m = divmod(s // 60, 60)
    return f'{h}h {m}m' if h else f'{m}m'

def main_text():
    if not PCS:
        return '🖥 <b>Worker PCs</b>\n\nअजून एकही PC जोडलेला नाही.\n➕ दाबून नवा PC install करा.'
    lines = ['🖥 <b>Worker PCs</b>', '']
    for pcid, pc in sorted(PCS.items(), key=lambda kv: kv[1]['name']):
        st = pc['st']
        w = '✅' if st.get('running') else ('⏸' if not st.get('want', True) else '❌')
        lines.append(f"{'🟢' if online(pc) else '🔴'} <b>{esc(pc['name'])}</b> — worker {w}")
    return '\n'.join(lines)

def main_kb():
    rows = [[{'text': f"{'🟢' if online(pc) else '🔴'} {pc['name']}", 'callback_data': f'p:{pcid}'}]
            for pcid, pc in sorted(PCS.items(), key=lambda kv: kv[1]['name'])]
    rows.append([{'text': f'📱 ReelGuard APKs ({len(RGS)})', 'callback_data': 'rgl'}])
    rows.append([{'text': '🌐 सगळ्यांचा Job URL बदला', 'callback_data': 'ua'}])
    rows.append([{'text': '👤 Telegram Accounts', 'callback_data': 'ta'}])
    rows.append([{'text': f'🔑 Backup Tokens ({len(token_manager.list_tokens())})', 'callback_data': 'kl'}])
    rows.append([{'text': '📦 Storage (Backup Browser)', 'callback_data': 'sb'}])
    if re.match(r'^https://', os.environ.get('WEB_URL', '')):
        rows.append([{'text': '📊 सगळ्या Servers चे stats', 'url': os.environ['WEB_URL'].rstrip('/') + '/memory'}])
    rows.append([{'text': '👥 Admins', 'callback_data': 'adm'}])
    rows.append([{'text': '💾 PC Backup command', 'callback_data': 'bk'}])
    rows.append([{'text': '➕ नवा PC install', 'callback_data': 'n'},
                 {'text': '🔄 Refresh', 'callback_data': 'm'}])
    return {'inline_keyboard': rows}

def rg_online(rg):
    return time.time() - rg.get('ts', 0) < 60

def rg_enqueue(rgid, ctype, arg='', cmd_id=None):
    with LOCK:
        rg = RGS.get(rgid)
        if not rg:
            return False
        if len(rg['cmds']) < 20:
            rg['cmds'].append({'id': cmd_id or secrets.token_hex(3), 'type': ctype, 'arg': arg})
        rg['ev'].set()
    return True

def rg_list_view():
    if not RGS:
        txt = (
            '📱 <b>ReelGuard APKs</b>\n\n'
            'अजून एकही मोबाईल जोडलेला नाही.\n'
            'युजरच्या मोबाईलवर ReelGuard APK उघडताच तो इथे दिसेल.'
        )
        kb = {'inline_keyboard': [
            [{'text': '🔄 Refresh', 'callback_data': 'rgl'},
             {'text': '⬅️ Back', 'callback_data': 'm'}]
        ]}
        return txt, kb
    lines = [f'📱 <b>ReelGuard APKs ({len(RGS)})</b>', '']
    rows = []
    for rgid, rg in sorted(RGS.items(), key=lambda kv: kv[1]['name']):
        st = rg['st']
        on = '🟢' if rg_online(rg) else '🔴'
        sh = '🛡 चालू' if st.get('shield') else '🔓 बंद'
        lines.append(f"{on} <b>{esc(rg['name'])}</b> (<code>{rgid}</code>) — {sh}")
        rows.append([{'text': f"{on} {rg['name']} ({sh})", 'callback_data': f'rg:{rgid}'}])
    rows.append([{'text': '🔄 Refresh', 'callback_data': 'rgl'},
                 {'text': '⬅️ Back', 'callback_data': 'm'}])
    return '\n'.join(lines), {'inline_keyboard': rows}

def rg_device_view(rgid):
    rg = RGS.get(rgid)
    if not rg:
        return None, None
    st = rg['st']
    on = '🟢 Online' if rg_online(rg) else '🔴 Offline'
    txt = '\n'.join([
        f"📱 <b>{esc(rg['name'])}</b>  (<code>{rgid}</code>)",
        f"स्थिती: {on} ({int(time.time() - rg['ts'])}s पूर्वी दिसला)",
        f"🛡 Master Shield: {'✅ चालू' if st.get('shield') else '❌ बंद'}",
        f"🔒 Anti-Uninstall: {'✅ चालू' if st.get('anti_uninstall') else '❌ बंद'}",
        f"🔑 Password: {'✅ Set आहे' if st.get('password_set') else '❌ मोकळा (Unset)'}",
        f"⚙️ Device Admin: {yn(st.get('admin_active'))} · Accessibility: {yn(st.get('a11y_active'))}",
        f"📦 Blocked APKs: {st.get('blocked_apps', 0)} · आज अडवलेले Reels: {st.get('blocked_today', 0)}",
    ])
    kb = {'inline_keyboard': [
        [{'text': '🔓 पूर्ण Unlock करा (Shield + Password बंद)', 'callback_data': f'rgc:{rgid}:unlock'}],
        [{'text': '🔒 परत Lock करा (Shield चालू)', 'callback_data': f'rgc:{rgid}:lock'}],
        [{'text': '🔑 नवीन Password सेट करा', 'callback_data': f'rgp:{rgid}'}],
        [{'text': '📊 Status तपासा', 'callback_data': f'rgc:{rgid}:status'},
         {'text': '🔄 Refresh', 'callback_data': f'rg:{rgid}'}],
        [{'text': '⬅️ Back to APKs', 'callback_data': 'rgl'}],
    ]}
    return txt, kb

def pc_text(pcid):
    pc = PCS[pcid]
    st = pc['st']
    state = ('✅ चालू' if st.get('running')
             else ('⏸ थांबवलेला' if not st.get('want', True) else '❌ बंद / सुरू होतोय'))
    age = st.get('log_age')
    return '\n'.join([
        f"{'🟢' if online(pc) else '🔴'} <b>{esc(pc['name'])}</b>  <code>{pcid}</code>",
        f"Worker: {state} · uptime {fmt_dur(st.get('uptime'))} · restarts {st.get('restarts', 0)}",
        f"Internet: {yn(st.get('internet'))} · Job-server: {yn(st.get('koyeb_ok'))}",
        f"Job URL: <code>{esc(st.get('koyeb_url') or '-')}</code>",
        f"Last log: {'-' if age is None else str(age) + 's पूर्वी'} · Encoder: {esc(st.get('encoder') or '-')}",
        f"Last job: {esc(st.get('last_job') or '-')}",
        f"PC शेवटचा दिसला: {int(time.time() - pc['ts'])}s पूर्वी",
    ])

def pc_kb(pcid):
    rows = [
        [{'text': '🔄 Refresh', 'callback_data': f'p:{pcid}'},
         {'text': '🩺 Check worker', 'callback_data': f'c:{pcid}:check'}],
        [{'text': '▶️ Start', 'callback_data': f'c:{pcid}:start'},
         {'text': '⏹ Stop', 'callback_data': f'c:{pcid}:stop'},
         {'text': '🔁 Restart', 'callback_data': f'c:{pcid}:restart'}],
        [{'text': '📜 Logs', 'callback_data': f'c:{pcid}:logs'},
         {'text': '🌐 Job URL बदला', 'callback_data': f'u:{pcid}'}],
        [{'text': '♻️ Manager restart', 'callback_data': f'c:{pcid}:rmgr'}],
    ]
    if PCS[pcid].get('url'):
        rows.append([{'text': '🖥 Local Panel (एकदाचा link)', 'callback_data': f't:{pcid}'}])
    rows.append([{'text': '💻 Browser Terminal (server मधून)', 'callback_data': f'bt:{pcid}'}])
    rows.append([{'text': '⬅️ Back', 'callback_data': 'm'}])
    return {'inline_keyboard': rows}

# ── 🔑 Backup Tokens: buttons (same features as the /newtoken … commands) ───────────────────
def _fmt_mb(mb):
    return f"{mb / 1024:.0f} GB" if mb >= 1024 and mb % 1024 == 0 else f"{mb} MB"

def _fmt_bytes(n):
    n = float(n)
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or u == 'TB':
            return f"{n:.0f} {u}" if u == 'B' else f"{n:.1f} {u}"
        n /= 1024

def _bk_status(b):
    return '✅ TG' if b.get('tg_synced') else ('❌ lost' if b.get('tg_lost') else '⏳ sync')

def _ago(t):
    d = int(time.time() - (t or 0))
    return f"{d} sec" if d < 90 else (f"{d // 60} min" if d < 5400 else f"{d // 3600} तास")

def _restore_state(t):
    """(icon, short text) for a token's restore: running / ok / failed / stuck. Shown in /tokens and the token card."""
    r = t.get('restore') or {}
    st = r.get('status')
    if not st or st == 'idle':
        return '', ''
    sent, total = r.get('sent', 0), r.get('total', 0)
    prog = f"{_fmt_bytes(sent)} / {_fmt_bytes(total)}" if total else ''
    idle = time.time() - r.get('updated', 0)
    if st == 'ok':
        return '✅', f"Restore OK ({_fmt_bytes(total)}) · {_ago(r.get('finished') or r.get('updated'))} पूर्वी"
    if st == 'failed':
        return '❌', f"Restore FAILED: {r.get('error') or 'अज्ञात error'}"
    if st in ('running', 'interrupted') and idle > 120:
        return '⚠️', f"Restore अडकला आहे? {_ago(r.get('updated'))} पासून data नाही ({prog})"
    if st == 'interrupted':
        return '🔁', f"Client चं connection तुटलं, पुन्हा जुळण्याची वाट ({prog})"
    return '⏳', f"Restore चालू आहे · {prog} · part {r.get('part') or '-'}/{r.get('parts', '-')} · {r.get('source') or ''}"

def _restore_history_text(t, n=15):
    r = t.get('restore') or {}
    if not r.get('history'):
        return 'अजून restore request आली नाही.'
    out = []
    for h in r['history'][-n:]:
        out.append(f"{time.strftime('%d %b %H:%M:%S', time.localtime(h['t']))} [{h['s']}] {h['m']}")
    return '\n'.join(out)

def tk_list_view():
    toks = sorted(token_manager.list_tokens(), key=lambda t: t['name'].lower())
    mongo = token_manager.storage_mode() == 'mongo'
    lines = ['🔑 <b>Backup Tokens</b>' + ('' if mongo else '  ⚠️ <i>(Mongo नाही — state redeploy वर जाईल)</i>'), '']
    rows = []
    for t in toks:
        lb = t.get('last_backup')
        lines.append(f"• <b>{esc(t['name'])}</b> — limit {_fmt_mb(t['limit_mb'])} · {len(t['backups'])} backups"
                     + (f" · शेवटचा {_bk_status(lb)}" if lb else '')
                     + (lambda ic: f" · restore {ic}" if ic else '')(_restore_state(t)[0]))
        rows.append([{'text': f"🔑 {t['name']}", 'callback_data': f"kv:{t['token']}"}])
    if not toks:
        lines.append('अजून एकही token नाही. खालचं <b>➕ नवा Token</b> दाबा.')
    rows.append([{'text': '➕ नवा Token', 'callback_data': 'kn'}])
    rows.append([{'text': '🔄 Refresh', 'callback_data': 'kl'}, {'text': '⬅️ Back', 'callback_data': 'm'}])
    return '\n'.join(lines), {'inline_keyboard': rows}

def tk_view(tok):
    t = token_manager.get_token(tok)
    if not t:
        return None, None
    lines = [f"🔑 <b>{esc(t['name'])}</b>", f"Limit / backup: <b>{_fmt_mb(t['limit_mb'])}</b>",
             f"Token: <code>{t['token']}</code>", '']
    if not t['backups']:
        lines.append('एकही backup नाही')
    for b in reversed(t['backups'][-5:]):
        lines.append(f"📦 {esc(b.get('orig_name') or b['filename'])} · {_fmt_bytes(b['size'])} · "
                     f"{len(b['parts'])} part{'s' if len(b['parts']) > 1 else ''} · {_bk_status(b)} · "
                     f"{time.strftime('%d %b %H:%M', time.localtime(b['timestamp']))}")
    if len(t['backups']) > 5:
        lines.append(f"… आणि {len(t['backups']) - 5} जुने")
    ic, txt = _restore_state(t)
    if ic:
        lines += ['', f"🔄 <b>Restore:</b> {ic} {esc(txt)}"]
        for h in (t.get('restore') or {}).get('history', [])[-3:]:
            lines.append(f"   <i>{time.strftime('%H:%M:%S', time.localtime(h['t']))} {esc(h['m'])[:160]}</i>")
    kb = {'inline_keyboard': [
        [{'text': '📖 Guide + commands', 'callback_data': f'kg:{tok}'},
         {'text': '📜 Restore log', 'callback_data': f'kq:{tok}'}],
        [{'text': '⚙️ Limit:', 'callback_data': f'kv:{tok}'},
         {'text': '2 GB', 'callback_data': f'ks:{tok}:2048'},
         {'text': '10 GB', 'callback_data': f'ks:{tok}:10240'},
         {'text': '50 GB', 'callback_data': f'ks:{tok}:51200'},
         {'text': '✏️', 'callback_data': f'kc:{tok}'}],
        [{'text': '🍃 Backup your MongoDB (या DB मध्ये)', 'callback_data': f'dm:{tok}'}],
        [{'text': '📥 tgmongo.py (दुसऱ्या project साठी)', 'callback_data': f'df:{tok}'}],
        [{'text': '♻️ Rotate token (नवा token, backups तसेच)', 'callback_data': f'kr:{tok}'}],
        [{'text': '🔄 Refresh', 'callback_data': f'kv:{tok}'}, {'text': '🗑 Revoke', 'callback_data': f'kx:{tok}'}],
        [{'text': '⬅️ Tokens', 'callback_data': 'kl'}]]}
    return '\n'.join(lines), kb

def tk_callback(uid, chat, mid, parts, ans):
    """Callbacks kl / kn / kv / kg / ks / kc / kx / ky / kr / kz. Returns True if handled."""
    kind, arg = parts[0], (parts[1] if len(parts) > 1 else '')
    if kind == 'kl':
        ans(); show(chat, mid, *tk_list_view()); return True
    if kind == 'kn':
        PENDING[uid] = ('ktnew',)
        ans()
        tg('sendMessage', chat_id=chat, parse_mode='HTML', text=(
            '➕ नवीन token साठी <b>नाव</b> पाठवा, हवं तर limit MB मध्ये.\n'
            'उदा: <code>Akshay_PC</code> किंवा <code>Akshay_PC 20480</code> (default 10 GB)\nरद्द: /cancel'))
        return True
    t = token_manager.get_token(arg) if arg else None
    if not t:
        ans('Token सापडला नाही', True); return True
    if kind == 'kv':
        ans(); show(chat, mid, *tk_view(arg)); return True
    if kind == 'dm':
        ans(); mongo_bot.ask_url(sys.modules[__name__], uid, chat, arg); return True
    if kind == 'df':
        ans('📥 File पाठवतोय'); mongo_bot.send_client(sys.modules[__name__], chat); return True
    if kind == 'kg':
        ans('✅ Guide पाठवतोय'); _send_token_guide(chat, t); return True
    if kind == 'kq':
        ans()
        ic, txt = _restore_state(t)
        tg('sendMessage', chat_id=chat, parse_mode='HTML', text=(
            f"📜 <b>{esc(t['name'])} — restore log</b>\n{ic} {esc(txt) if ic else 'अजून restore झाला नाही'}\n\n"
            f"<pre>{esc(_restore_history_text(t))[:3300]}</pre>\nसगळे server logs: /log"))
        return True
    if kind == 'ks':
        mb = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if not mb:
            ans('चुकीचं', True); return True
        token_manager.set_limit(arg, mb)
        ans(f'✅ Limit {_fmt_mb(mb)}'); show(chat, mid, *tk_view(arg)); return True
    if kind == 'kc':
        PENDING[uid] = ('ktlim', arg)
        ans()
        tg('sendMessage', chat_id=chat, parse_mode='HTML',
           text=f"✏️ <b>{esc(t['name'])}</b> साठी नवा limit MB मध्ये पाठवा (उदा. <code>20480</code> = 20 GB)\nरद्द: /cancel")
        return True
    if kind == 'kx':
        ans()
        show(chat, mid, f"🗑 <b>{esc(t['name'])}</b> token रद्द करायचा?\n\nToken लगेच काम करणं बंद करतो आणि server वरच्या local copies "
                        "पुसल्या जातात. Telegram मधल्या backup files तशाच राहतात.",
             {'inline_keyboard': [[{'text': '🗑 हो, रद्द करा', 'callback_data': f'ky:{arg}'}],
                                  [{'text': '⬅️ नको', 'callback_data': f'kv:{arg}'}]]})
        return True
    if kind == 'kr':
        ans()
        show(chat, mid, f"♻️ <b>{esc(t['name'])}</b> चा token बदलायचा?\n\n"
                        "नवा token तयार होतो आणि <b>जुना लगेच बंद</b> होतो. Backups, limit आणि history "
                        "<b>तशीच राहते</b> — काहीही delete होत नाही.\n"
                        "⚠️ ज्या server/app मध्ये जुना token टाकलेला आहे (उदा. <code>TGBAK_TOKEN</code> env) तिथे नवा टाकेपर्यंत "
                        "backup/restore चालणार नाही. चालू असलेला upload तुटू शकतो.",
             {'inline_keyboard': [[{'text': '♻️ हो, token बदला', 'callback_data': f'kz:{arg}'}],
                                  [{'text': '⬅️ नको', 'callback_data': f'kv:{arg}'}]]})
        return True
    if kind == 'kz':
        nt = token_manager.rotate_token(arg)
        if not nt:
            ans('Token सापडला नाही', True); return True
        ans('♻️ नवा token तयार')
        text, kb = tk_view(nt['token'])
        show(chat, mid, '✅ <b>Token बदलला.</b> जुना token बंद झाला; backups तसेच आहेत. नवा token खाली 👇 — तो env/config मध्ये टाका.\n\n' + text, kb)
        return True
    if kind == 'ky':
        token_manager.revoke_token(arg)
        ans('🗑 रद्द केला'); show(chat, mid, *tk_list_view()); return True
    return False

def show(chat, mid, text, kb):
    if mid:
        tg('editMessageText', chat_id=chat, message_id=mid, text=text, parse_mode='HTML',
           disable_web_page_preview=True, reply_markup=kb)
    else:
        tg('sendMessage', chat_id=chat, text=text, parse_mode='HTML',
           disable_web_page_preview=True, reply_markup=kb)

def enqueue(pcid, ctype, arg='', cmd_id=None):
    with LOCK:
        pc = PCS.get(pcid)
        if not pc:
            return False
        if len(pc['cmds']) < 20:
            pc['cmds'].append({'id': cmd_id or secrets.token_hex(3), 'type': ctype, 'arg': arg})
        pc['ev'].set()
    return True

def new_token(uses=10, ttl=900):
    t = secrets.token_urlsafe(24)
    with LOCK:
        TOKENS[t] = {'exp': time.time() + ttl, 'left': uses}
    return t

URL_RE = re.compile(r'^https?://[^\s<>"\']{4,200}$')

def on_callback(cbid, uid, chat, mid, data):
    parts = data.split(':')
    kind = parts[0]
    pcid = parts[1] if len(parts) > 1 else ''
    ans = lambda text='', alert=False: (tg('answerCallbackQuery', callback_query_id=cbid, text=text,
                                           show_alert='true' if alert else 'false') if cbid else None)
    if TOTP_ON and kind in SENSITIVE and not AUTH.stepup_valid(uid):
        PENDING[uid] = ('otp', data, chat, mid, 0)
        ans('🔑 2FA code लागतो')
        tg('sendMessage', chat_id=chat, text='🔑 सुरक्षेसाठी Authenticator app मधला 6 अंकी code पाठवा.\nरद्द: /cancel')
        return
    if kind in ('kl', 'kn', 'kv', 'kg', 'kq', 'ks', 'kc', 'kx', 'ky', 'kr', 'kz', 'dm', 'df') and tk_callback(uid, chat, mid, parts, ans):
        return
    if kind in ('dt', 'da', 'dg', 'dx'):
        mongo_bot.callback(sys.modules[__name__], uid, chat, mid, parts, ans); return
    if kind == 'rgl':
        ans(); t, kb = rg_list_view(); show(chat, mid, t, kb); return
    if kind == 'rg':
        t, kb = rg_device_view(pcid)
        if not t:
            ans('मोबाईल सापडला नाही', True); return
        ans(); show(chat, mid, t, kb); return
    if kind == 'rgp':
        rg = RGS.get(pcid)
        if not rg:
            ans('मोबाईल सापडला नाही', True); return
        PENDING[uid] = ('rgpass', pcid)
        ans()
        tg('sendMessage', chat_id=chat, parse_mode='HTML', text=(
            f"🔑 <b>{esc(rg['name'])}</b> साठी नवीन Password पाठवा (किमान 4 अक्षरं):\nरद्द: /cancel"))
        return
    if kind == 'rgc' and len(parts) > 2 and parts[2] in ('unlock', 'lock', 'status'):
        rg = RGS.get(pcid)
        if not rg:
            ans('मोबाईल सापडला नाही', True); return
        rg_enqueue(pcid, parts[2])
        ans('⏳ आदेश पाठवला' + ('' if rg_online(rg) else ' (मोबाईल offline — online आल्यावर चालेल)'))
        return
    if kind == 'ta':
        ans(); t, kb = ta_view(); show(chat, mid, t, kb); return
    if kind == 'tb':
        st = tgweb.bw_status() if TG_ON else {'used': 0, 'limit': 0, 'month': '-'}
        ans(f"📊 {st['used'] / 1048576:.1f} MB" + (f" / {st['limit'] / 1073741824:.1f} GB" if st['limit'] else ' (no limit)') + f" ({st['month']})", True); return
    if kind == 'tg':
        if not TG_ON:
            ans('Telegram accounts बंद आहेत', True); return
        tok = tgweb.new_token()
        ans('✅ Link पाठवतोय')
        send_ephemeral(chat, f"👤 <b>Telegram UI</b>\n{esc(root_url())}/app/?k={tok}\n\n"
                             f"⏱ एकदाच चालतो, 2 मिनिटं. हा message 90 सेकंदांत आपोआप delete होईल.")
        return
    if kind in ('tp', 'tc', 'tr', 'tx'):
        aid = parts[1] if len(parts) > 1 else ''
        if not TG_ON or not re.fullmatch(r'a_[0-9a-f]{8}', aid):
            ans('चुकीचं', True); return
        if kind == 'tp':
            t, kb = tp_view(aid)
            ans() if t else ans('Account सापडला नाही', True)
            if t:
                show(chat, mid, t, kb)
            return
        if kind == 'tc':
            a = next((x for x in tgweb.M.accounts_view() if x['id'] == aid), None)
            if not a:
                ans('Account सापडला नाही', True); return
            tgweb.M.set_enabled(aid, not a['enabled'])
            ans('⏸ Disconnect केलं' if a['enabled'] else '▶️ Connect होतंय…')
            t, kb = tp_view(aid); show(chat, mid, t, kb); return
        if kind == 'tr':
            ans()
            show(chat, mid, f'🗑 <b>{aid}</b> काढायचा?\n\n• "फक्त server वरून" — Telegram मधलं session चालू राहतं\n'
                            '• "logout सकट" — Telegram मधलं हे session कायमचं रद्द होतं',
                 {'inline_keyboard': [[{'text': '🗑 फक्त server वरून काढा', 'callback_data': f'tx:{aid}:0'}],
                                      [{'text': '🚪 Telegram मधून logout + काढा', 'callback_data': f'tx:{aid}:1'}],
                                      [{'text': '⬅️ रद्द', 'callback_data': f'tp:{aid}'}]]}); return
        if kind == 'tx':
            ok = tgweb.M.remove_account(aid, logout=(len(parts) > 2 and parts[2] == '1'))
            ans('✅ काढला' if ok else 'सापडला नाही', not ok)
            t, kb = ta_view(); show(chat, mid, t, kb); return
    if kind == 'wl':
        ans(); t, kb = weblogout_view(); show(chat, mid, t, kb); return
    if kind == 'wy':
        if not TG_ON:
            ans('Telegram UI बंद आहे', True); return
        try:
            tgweb.revoke_all_web_sessions()
        except Exception as e:
            ans(f'❌ झालं नाही: {type(e).__name__}', True); return
        ans('✅ सगळे web browsers logout झाले', True)
        t, kb = ta_view()
        show(chat, mid, t + '\n\n✅ <b>सगळे web browsers logout झाले.</b> नवा link घेऊन परत login करता येईल. Telegram accounts चालूच आहेत.', kb)
        return
    if kind == 'sb':
        ans(); t, kb = sb_view(); show(chat, mid, t, kb); return
    if kind == 'sl':
        if STORAGE is None:
            ans('Storage बंद आहे', True); return
        try:
            url = STORAGE.magic_login_url()
        except Exception as e:
            ans(f'Error: {type(e).__name__}', True); return
        ans('✅ Link पाठवतोय')
        send_ephemeral(chat, f"📦 <b>Backup Browser</b>\n{esc(url)}\n\n"
                             f"⏱ 5 मिनिटं, एकदाच चालतो. हा message 90 सेकंदांत आपोआप delete होईल.")
        return
    if kind == 'adm':
        ans(); t, kb = admins_view(uid); show(chat, mid, t, kb); return
    if kind == 'ar':
        ok = pcid.isdigit() and int(pcid) != uid and AUTH.remove(int(pcid))
        if ok:
            tg('sendMessage', chat_id=int(pcid), text='🔒 तुमचा admin access काढला गेला.')
        ans('✅ काढला' if ok else 'काढता आलं नाही'); t, kb = admins_view(uid); show(chat, mid, t, kb); return
    if kind == 'al':
        if uid in ENV_ADMINS:
            ans('हा कायमचा admin आहे (env) — logout होत नाही', True); return
        AUTH.remove(uid); ans('🚪 Logout झालं')
        tg('sendMessage', chat_id=chat, text='🚪 Logout झालं. परत login साठी password लागेल.'); return
    if kind == 'aa':
        n = AUTH.remove_others(uid); ans(f'🔒 {n} जण logout केले', True)
        t, kb = admins_view(uid); show(chat, mid, t, kb); return
    if kind == 'm':
        ans(); show(chat, mid, main_text(), main_kb()); return
    if kind == 'n':
        t = new_token()
        cmd = f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm {root_url()}/i/{t} | iex"'
        ans()
        tg('sendMessage', chat_id=chat, parse_mode='HTML', disable_web_page_preview=True, text=(
            '➕ <b>नवा PC install</b>\n\n'
            '1️⃣ त्या PC वर <b>Win+R</b> दाबा\n'
            '2️⃣ खालची command paste करा\n'
            '3️⃣ <b>Enter नाही — Ctrl+Shift+Enter</b> दाबा (UAC ला Yes)\n\n'
            f'<code>{esc(cmd)}</code>\n\n'
            '⏱ ही command फक्त 15 मिनिटं चालते. कुणाला देऊ नका.'))
        return
    if kind == 'bk':
        # short-lived link made only for the logged-in admin; the script served on it carries the
        # server-side BACKUP_TOKEN, so the PC command itself never contains a permanent secret.
        t = new_token(uses=10, ttl=1800)        # 30 mins & 10 uses so UAC elevation + retries always work
        cmd = f'powershell -NoExit -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; irm {root_url()}/b/{t} | iex"'
        ans('✅ Command पाठवतोय')
        send_ephemeral(chat, '💾 <b>PC Backup (Live Progress सह)</b>\n\n1️⃣ PC वर <b>Win+R</b> दाबा\n2️⃣ खालची command paste करून <b>Enter</b> दाबा (UAC आल्यास Yes करा):\n\n'
                             f'<code>{esc(cmd)}</code>\n\n'
                             '📍 <b>बॅकअप कुठे दिसेल?</b>\n'
                             '• PC वर काळ्या/निळ्या PowerShell विंडोमध्ये लाईव्ह प्रोग्रेस दिसेल.\n'
                             '• पूर्ण होताच याच Bot वर मेसेज येईल आणि Storage वेबसाईटवर <b>💾 PC Backups (hermes-backup)</b> व <b>🕘 Recent</b> मध्ये सर्वात वर दिसेल!')
        return
    if kind == 'ua':
        PENDING[uid] = ('seturl', 'ALL')
        ans()
        tg('sendMessage', chat_id=chat, text='🌐 सगळ्या PC साठी नवा Job-server URL पाठवा (https://...)\nरद्द: /cancel')
        return
    if not re.fullmatch(r'[0-9a-f]{8}', pcid) or pcid not in PCS:
        ans('PC सापडला नाही — थोड्या वेळाने Refresh करा', True); return
    pc = PCS[pcid]
    if kind == 'p':
        ans(); show(chat, mid, pc_text(pcid), pc_kb(pcid))
    elif kind == 't':
        if not online(pc) or not pc.get('url'):
            ans('PC offline आहे किंवा URL नाही', True); return
        tok = secrets.token_urlsafe(24)
        enqueue(pcid, 'ptoken', tok)             # PC ला हा token 2 मिनिटं मान्य
        ans('✅ Link पाठवतोय')
        r = tg('sendMessage', chat_id=chat, parse_mode='HTML', disable_web_page_preview=True, text=(
            f"🖥 <b>{esc(pc['name'])}</b> terminal\n{esc(pc['url'])}/?k={tok}\n\n"
            f"⏱ एकदाच चालतो, 2 मिनिटं. हा message 90 सेकंदांत आपोआप delete होईल."))
        m2 = (r.get('result') or {}).get('message_id') if isinstance(r, dict) else None
        if m2:
            t = threading.Timer(90, tg, args=('deleteMessage',), kwargs={'chat_id': chat, 'message_id': m2})
            t.daemon = True
            t.start()
    elif kind == 'bt':
        # Browser terminal via server — no need for PC to be online right now
        tok = new_token(uses=4, ttl=600)
        term_url = f"{root_url()}/app/pc/{pcid}/term?k={tok}"
        ans('✅ Terminal link')
        r = tg('sendMessage', chat_id=chat, parse_mode='HTML', disable_web_page_preview=True, text=(
            f"💻 <b>{esc(pc['name'])}</b> Browser Terminal\n"
            f"<a href=\"{esc(term_url)}\">{esc(term_url)}</a>\n\n"
            f"🔐 Admin login लागेल. PC online असेल तर commands थेट चालतात.\n"
            f"हा message 2 मिनिटांत delete होईल."))
        m2 = (r.get('result') or {}).get('message_id') if isinstance(r, dict) else None
        if m2:
            td = threading.Timer(120, tg, args=('deleteMessage',), kwargs={'chat_id': chat, 'message_id': m2})
            td.daemon = True; td.start()
    elif kind == 'u':
        PENDING[uid] = ('seturl', pcid)
        ans()
        tg('sendMessage', chat_id=chat, parse_mode='HTML', text=(
            f"🌐 <b>{esc(pc['name'])}</b> साठी नवा Job-server URL पाठवा (https://...)\nरद्द: /cancel"))
    elif kind == 'c' and len(parts) > 2 and parts[2] in ('start', 'stop', 'restart', 'logs', 'check', 'rmgr'):
        enqueue(pcid, parts[2])
        ans('⏳ पाठवलं' + ('' if online(pc) else ' (PC offline — online आल्यावर चालेल)'))
    else:
        ans()

def monitor_cmd(chat, text):
    """/servers  /addserver <name> <url>  /delserver <name>   (admins only - on_message is only reached by logged-in admins)"""
    if MONITOR is None:
        tg('sendMessage', chat_id=chat, text='⏳ Monitor अजून सुरू होतोय, थोड्या वेळाने पुन्हा प्रयत्न करा.'); return
    cmd, _, arg = text.partition(' ')
    cmd, arg = cmd.split('@')[0].lower(), arg.strip()
    page = (os.environ.get('WEB_URL', '').rstrip('/') + '/memory') if os.environ.get('WEB_URL') else '/memory'
    if cmd == '/addserver':
        parts = arg.split(None, 1) if arg else []
        if len(parts) == 2 and re.match(r'^https?://', parts[0]):          # also accept: /addserver <url> <name>
            parts = [parts[1], parts[0]]
        if len(parts) != 2:
            tg('sendMessage', chat_id=chat, text='ऐसं लिहा:\n<code>/addserver Terminal https://hermesterminal.onrender.com</code>',
               parse_mode='HTML'); return
        ok, res = MONITOR.add_server(parts[0], parts[1])
        tg('sendMessage', chat_id=chat, parse_mode='HTML', disable_web_page_preview=True,
           text=(f'✅ <b>{esc(res)}</b> जोडला.\n📊 {esc(page)}' if ok else f'❌ {esc(res)}'))
    elif cmd == '/delserver':
        if not arg:
            tg('sendMessage', chat_id=chat, text='ऐसं लिहा: /delserver <नाव>'); return
        done = MONITOR.del_server(arg)
        tg('sendMessage', chat_id=chat, text=f'🗑 {arg} काढला.' if done else
           f'❌ "{arg}" बॉटने जोडलेला सापडला नाही. (MONITOR_SERVERS env मधले servers फक्त env मध्ये बदलता येतात.)')
    else:
        data = MONITOR.overview()
        lines = ['📊 <b>Servers</b>', '']
        icon = {'up': '🟢', 'warming': '🟡', 'checking': '🟡', 'down': '🔴', 'stale': '🔴'}
        for c in data['servers']:
            lines.append(f"{icon.get(c['status'], '⚪')} <b>{esc(c['name'])}</b> — CPU {c['cpu']['percent']}% · "
                         f"RAM {c['ram']['percent']}% · Disk {c['disk']['percent']}%" if c.get('has_data') else
                         f"{icon.get(c['status'], '⚪')} <b>{esc(c['name'])}</b> — {c['status']}")
            for a in c['alerts'][:2]:
                lines.append(f"   ⚠️ {esc(a)}")
        lines += ['', f'📄 {esc(page)}', '', '/addserver &lt;नाव&gt; &lt;url&gt; · /delserver &lt;नाव&gt;']
        tg('sendMessage', chat_id=chat, text='\n'.join(lines), parse_mode='HTML', disable_web_page_preview=True)


def _send_token_guide(chat, tok_info, new=False):
    """Token + copy-paste guide: install the tgbak client on any other server, backup, restore."""
    web_url = os.environ.get("WEB_URL", "").rstrip("/") or "https://YOUR_SERVER"
    u, t = esc(web_url), tok_info["token"]
    mongo_ok = token_manager.storage_mode() == "mongo"
    head = ["🔑 <b>नवीन Backup Token तयार झाला!</b>" if new else "🔑 <b>Backup Token</b>", "",
            f"👤 <b>Name:</b> <code>{esc(tok_info['name'])}</code>",
            f"⚡ <b>Max size / backup:</b> <code>{tok_info['limit_mb']} MB</code> ({tok_info['limit_mb']/1024:.1f} GB)",
            f"🔑 <b>Token:</b> <code>{t}</code>", "",
            ("💾 <i>Token state MongoDB मध्ये save आहे — redeploy नंतरही टिकतो.</i>" if mongo_ok else
             "⚠️ <i>MONGO_URI सेट नाही / जोडला जात नाही — token state redeploy नंतर जाऊ शकतो!</i>")]
    guide = [
        "📖 <b>कसं वापरायचं (दुसऱ्या कोणत्याही server / PC वर, Python 3 लागतो)</b>", "",
        "<b>1️⃣ एकदाच install + login</b>",
        f"<pre>curl -fsSL {u}/hapi/rclone/client -o /usr/local/bin/tgbak &amp;&amp; chmod +x /usr/local/bin/tgbak\ntgbak init {u} {t}</pre>",
        "<b>2️⃣ Backup</b>",
        "<pre>tgbak backup /path/to/folder        # folder → tar.gz\ntgbak backup /path/to/file.zip      # file जशीच्या तशी (hash same)\ntar czf - /data | tgbak backup - --name data.tar.gz   # stream</pre>",
        "<b>3️⃣ यादी</b>", "<pre>tgbak list</pre>",
        "<b>4️⃣ Restore (SHA-256 आपोआप verify)</b>",
        "<pre>tgbak restore                       # शेवटचा backup\ntgbak restore NAME -o /restore/dir  # विशिष्ट backup\ntgbak restore --stdout | tar xz -C /   # थेट extract</pre>", "",
        "ℹ️ <i>• ~2 GB पर्यंतची file Telegram वर जशीच्या तशी एकाच document म्हणून जाते. त्यापेक्षा मोठी आपोआप भागांत (.p001, .p002…) तोडून upload होते आणि restore ला "
        "बाइट-टू-बाइट जोडून देते — MD5/SHA-256 बदलत नाही.\n• Upload तुटला तर client आपोआप पुढे चालू ठेवतो (resume).\n"
        "• Client शिवाय: <code>curl -T file.tar.gz -H 'Authorization: Bearer TOKEN' "
        f"{u}/hapi/rclone/backup</code> (~1 GB पर्यंत) · restore: <code>curl -OJ -H 'Authorization: Bearer TOKEN' {u}/hapi/rclone/restore</code>\n"
        "• <code>tgbak backup</code> संपल्यावर Telegram वर सुरक्षित होईपर्यंत थांबतो (🔒 दिसलं की server restart झाला तरी restore होतो).\n• Restore: server restart / disk पुसली तरी backup Telegram मधून आपोआप server disk वर घेऊन लगेच stream सुरू होतो (speed थोडी कमी, पण पूर्ण restore होतो).</i>"]
    tg("sendMessage", chat_id=chat, text="\n".join(head), parse_mode="HTML")
    tg("sendMessage", chat_id=chat, text="\n".join(guide), parse_mode="HTML", disable_web_page_preview=True)
    tg("sendMessage", chat_id=chat, parse_mode="HTML", disable_web_page_preview=True, text="\n".join([
        "🗄 <b>हाच token MongoDB सारख्या database साठी</b>", "",
        "<b>MongoDB चा data इथे आणा:</b>",
        f"<pre>pip install pymongo\ncurl -fsSL {u}/hapi/db/script -o mongo2tg.py\nexport TGBAK_TOKEN={t}\npython3 mongo2tg.py --uri \"mongodb+srv://USER:PASS@HOST\" --db mydb</pre>",
        "<b>App मधून वापरा:</b>",
        f"<pre>curl -fsSL {u}/hapi/db/client -o tgmongo.py\nfrom tgmongo import TGDB\ndb = TGDB(token=\"...\")\ndb.users.insert_one({{\"name\": \"A\"}})</pre>"]))

    tg("sendMessage", chat_id=chat, parse_mode="HTML", disable_web_page_preview=True, text="\n".join([
        "⚙️ <b>दुसऱ्या project मध्ये setup</b>", "",
        "<b>1️⃣ File project folder मध्ये ठेवा</b>",
        f"<pre>curl -fsSL {u}/hapi/db/client -o tgmongo.py\npip install pymongo</pre>",
        "<b>2️⃣ Env मध्ये URL टाका</b> (नाव कोणतंही चालेल: MONGO_URL, MONGO_URI, TGDB_URI…)",
        f"<pre>MONGO_URL=tgdb+{esc(web_url.replace('://', '://' + t + '@', 1))}</pre>",
        "<b>3️⃣ Code मध्ये फक्त import बदला</b>",
        "<pre>import os\nfrom tgmongo import MongoClient   # आधी: from pymongo import MongoClient\n\n"
        "client = MongoClient(os.environ[\"MONGO_URL\"])\ndb = client[\"mydb\"]   # backup घेतलेल्या DB चं नाव</pre>",
        "किंवा imports न बदलता, app च्या अगदी सुरुवातीला:",
        "<pre>import tgmongo\ntgmongo.install()</pre>",
        "ℹ️ URL च्या शेवटी /dbname लावू नका. DB चं नाव <code>client[\"mydb\"]</code> मध्ये द्या, किंवा env <code>TGDB_DB=mydb</code>.",
        "🔍 Project तपासा: <code>python tgmongo.py .</code>",
        "⚠️ या URL मध्ये token आहे — GitHub वर टाकू नका."]))


def token_cmd(chat, text):
    """
    Bot Commands for Rclone-like Token Backup Manager:
    /tokenhelp <name> — show the usage guide again
    /newtoken <name> [limit_mb] — Create a new token (default limit 2 GB = 2048 MB)
    /setlimit <token_or_name> <limit_mb> — Set max limit in MB for a token
    /listtokens or /tokens — List all active tokens, limits, & backup status
    /revoketoken <token_or_name> — Revoke/delete a token (state stored in MongoDB)
    /rotatetoken <token_or_name> — NEW token string, old one dies, backups/limit are kept
    """
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    
    if cmd in ("/newtoken", "/addtoken", "/token"):
        parts = arg.split(None, 1)
        if not parts:
            tg("sendMessage", chat_id=chat, text="⚠️ <b>वापर:</b> <code>/newtoken &lt;नाव&gt; [limit_in_mb]</code>\nउदा: <code>/newtoken Akshay_PC 2048</code>", parse_mode="HTML")
            return
        name = parts[0]
        limit_mb = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10240
        try:
            tok_info = token_manager.create_token(name, limit_mb=limit_mb)
        except ValueError as e:
            tg("sendMessage", chat_id=chat, text=f"❌ {esc(str(e))} — दुसरं नाव वापरा किंवा <code>/revoketoken</code> करा.", parse_mode="HTML")
            return
        _send_token_guide(chat, tok_info, new=True)

        
    elif cmd == "/setlimit":
        parts = arg.split(None, 1)
        if len(parts) < 2 or not parts[1].isdigit():
            tg("sendMessage", chat_id=chat, text="⚠️ <b>वापर:</b> <code>/setlimit &lt;token_किंवा_नाव&gt; &lt;limit_mb&gt;</code>\nउदा: <code>/setlimit Akshay_PC 4096</code> (4 GB साठी)", parse_mode="HTML")
            return
        target, limit_mb = parts[0], int(parts[1])
        res = token_manager.set_limit(target, limit_mb)
        if res:
            tg("sendMessage", chat_id=chat, text=f"✅ <b>{esc(res['name'])}</b> साठी नवीन साईझ लिमिट <b>{limit_mb} MB</b> सेट झाले.", parse_mode="HTML")
        else:
            tg("sendMessage", chat_id=chat, text=f"❌ '{esc(target)}' नावाचा किंवा टोकनचा युझर सापडला नाही.", parse_mode="HTML")
            
    elif cmd in ("/listtokens", "/tokens"):
        tokens = token_manager.list_tokens()
        if not tokens:
            tg("sendMessage", chat_id=chat, text="ℹ️ अजुन एकही टोकन तयार केलेला नाही. <code>/newtoken &lt;नाव&gt;</code> वापरून नवीन तयार करा.", parse_mode="HTML")
            return
        lines = ["🔑 <b>Active Backup Tokens & Status</b>" + ("" if token_manager.storage_mode() == "mongo" else "  ⚠️ (Mongo नाही)"), ""]
        for t in tokens:
            lb = t.get("last_backup")
            status_str = "एकही बॅकअप नाही"
            if lb:
                sz_mb = lb["size"] // 1048576
                synced = "✅ TG Synced" if lb.get("tg_synced") else ("❌ file गेली, sync झाला नाही" if lb.get("tg_lost") else "⏳ Sync pending")
                status_str = f"📦 {esc(lb['filename'])} ({sz_mb} MB) · {synced} · एकूण {len(t['backups'])} backups"
            ic, rtxt = _restore_state(t)
            rline = f"\n  🔄 {ic} {esc(rtxt)}" if ic else ""
            lines.append(f"• <b>{esc(t['name'])}</b> (Limit: {t['limit_mb']} MB)\n  🔑 <code>{t['token']}</code>\n  {status_str}{rline}\n")
        buf = ""
        for ln in lines:                                  # Telegram limit 4096 chars per message
            if len(buf) + len(ln) > 3800:
                tg("sendMessage", chat_id=chat, text=buf, parse_mode="HTML"); buf = ""
            buf += ln + "\n"
        if buf:
            tg("sendMessage", chat_id=chat, text=buf, parse_mode="HTML")

    elif cmd in ("/tokenhelp", "/tokenguide"):
        ti = token_manager.find_token(arg) if arg else None
        if not ti:
            tg("sendMessage", chat_id=chat, text="⚠️ <b>वापर:</b> <code>/tokenhelp &lt;token_किंवा_नाव&gt;</code>", parse_mode="HTML")
            return
        _send_token_guide(chat, ti)

    elif cmd in ("/rotatetoken", "/refreshtoken"):
        if not arg:
            tg("sendMessage", chat_id=chat, text="⚠️ <b>वापर:</b> <code>/rotatetoken &lt;token_किंवा_नाव&gt;</code>", parse_mode="HTML")
            return
        nt = token_manager.rotate_token(arg)
        if nt:
            tg("sendMessage", chat_id=chat, parse_mode="HTML", text=(
                f"♻️ <b>{esc(nt['name'])}</b> चा token बदलला. जुना लगेच बंद; {len(nt['backups'])} backups आणि limit तसेच आहेत.\n\n"
                f"🔑 नवा token: <code>{nt['token']}</code>\n\nहा <code>TGBAK_TOKEN</code> म्हणून env/config मध्ये टाका."))
        else:
            tg("sendMessage", chat_id=chat, text=f"❌ '{esc(arg)}' सापडला नाही.", parse_mode="HTML")

    elif cmd in ("/revoketoken", "/deltoken"):
        if not arg:
            tg("sendMessage", chat_id=chat, text="⚠️ <b>वापर:</b> <code>/revoketoken &lt;token_किंवा_नाव&gt;</code>", parse_mode="HTML")
            return
        done = token_manager.revoke_token(arg)
        if done:
            tg("sendMessage", chat_id=chat, text=f"🗑 <b>{esc(arg)}</b> टोकन यशस्वीरित्या डिलीट/रद्द केले.", parse_mode="HTML")
        else:
            tg("sendMessage", chat_id=chat, text=f"❌ '{esc(arg)}' सापडला नाही.", parse_mode="HTML")

def _send_document(chat, path, caption=''):
    """Bot API sendDocument (multipart). Returns True on success."""
    boundary = secrets.token_hex(12)
    with open(path, 'rb') as f:
        data = f.read()
    def field(n, v):
        return (f'--{boundary}\r\nContent-Disposition: form-data; name="{n}"\r\n\r\n{v}\r\n').encode()
    body = (field('chat_id', chat) + (field('caption', caption[:900]) if caption else b'') +
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{os.path.basename(path)}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + f'\r\n--{boundary}--\r\n'.encode())
    for attempt in range(2):
        try:
            c = _conn(180)
            c.request('POST', f'/bot{TG_TOKEN}/sendDocument', body=body,
                      headers={'Content-Type': f'multipart/form-data; boundary={boundary}', 'Connection': 'keep-alive'})
            r = c.getresponse()
            raw = r.read()
            if r.status == 200:
                return True
            print(f'sendDocument failed: HTTP {r.status} {raw[:200]!r}', flush=True)
            return False
        except Exception as e:
            _drop()
            print(f'sendDocument error: {e}', flush=True)
            time.sleep(1)
    return False

def log_cmd(chat, text):
    """/log            -> zip: server logs + restore history of every token + system snapshot (secrets removed)
       /log txt        -> the same as ONE .txt file (last part of the log)
       /log <name>     -> same zip, restore section only for tokens whose name contains <name>   (add 'txt' for a txt)"""
    import logbuf
    args = text.split()[1:]
    want_txt = any(a.lower() == 'txt' for a in args)
    only = ' '.join(a for a in args if a.lower() != 'txt') or None
    tg('sendMessage', chat_id=chat, text='⏳ Logs गोळा करतोय…')
    try:
        snap = STORAGE.debug_snapshot() if STORAGE is not None and hasattr(STORAGE, 'debug_snapshot') else None
    except Exception as e:
        snap = {'snapshot_error': f'{type(e).__name__}: {e}'}
    try:
        path = logbuf.build_txt(snap, only) if want_txt else logbuf.build_zip(snap, only)
    except Exception as e:
        tg('sendMessage', chat_id=chat, text=f'❌ Log बनवता आला नाही: {type(e).__name__}: {e}')
        return
    try:
        ok = _send_document(chat, path, f"📜 tgstorage logs{' · ' + only if only else ''} (secrets काढलेले)")
        if not ok:
            tg('sendMessage', chat_id=chat, text='❌ Log file पाठवता आली नाही (Telegram upload fail) — परत /log करा.')
    finally:
        try: os.unlink(path)
        except OSError: pass

def on_message(uid, chat, text, mid=None):
    if text.split(' ', 1)[0].split('@')[0].lower() == '/log':
        log_cmd(chat, text); return
    if text.split(' ', 1)[0].split('@')[0].lower() in ('/token', '/newtoken', '/addtoken', '/setlimit', '/listtokens', '/tokens', '/revoketoken', '/deltoken', '/rotatetoken', '/refreshtoken', '/tokenhelp', '/tokenguide'):
        token_cmd(chat, text); return

    if text.split(' ', 1)[0].split('@')[0].lower() in ('/servers', '/addserver', '/delserver'):
        monitor_cmd(chat, text); return
    if text.split('@')[0].strip().lower() == '/weblogout':
        t, kb = weblogout_view()
        tg('sendMessage', chat_id=chat, text=t, parse_mode='HTML', reply_markup=kb); return
    if text == '/logout':
        if uid in ENV_ADMINS:
            tg('sendMessage', chat_id=chat, text='हा कायमचा admin आहे (env) — logout होत नाही'); return
        AUTH.remove(uid)
        tg('sendMessage', chat_id=chat, text='🚪 Logout झालं. परत login साठी password लागेल.'); return
    if text in ('/cancel',):
        PENDING.pop(uid, None)
        if not mongo_bot.SESS.get(uid, {}).get('running'):
            mongo_bot.SESS.pop(uid, None)
        tg('sendMessage', chat_id=chat, text='रद्द केलं.'); return
    pend = PENDING.get(uid)
    if pend and pend[0] == 'otp':
        if mid:
            tg('deleteMessage', chat_id=chat, message_id=mid)
        if AUTH.stepup_verify(uid, text):
            PENDING.pop(uid, None)
            tg('sendMessage', chat_id=chat, text='✅ Verify झालं')
            on_callback('', uid, pend[2], pend[3], pend[1]); return
        tries = pend[4] + 1
        if tries >= 3:
            PENDING.pop(uid, None)
            AUTH.remove(uid)                      # संशयास्पद → session बंद, परत password + code
            tg('sendMessage', chat_id=chat, text='🔒 3 चुकीचे code — तुमचं session बंद केलं. परत login करा.')
            notify(f'🚨 Admin <code>{uid}</code> च्या संवेदनशील कृतीसाठी 3 चुकीचे 2FA code — session बंद केलं.')
        else:
            PENDING[uid] = pend[:4] + (tries,)
            tg('sendMessage', chat_id=chat, text=f'❌ चुकीचा code. {3 - tries} प्रयत्न बाकी (किंवा /cancel).')
        return
    if pend and pend[0] == 'mdburl' and text and not text.startswith('/'):
        mongo_bot.got_url(sys.modules[__name__], uid, chat, text, mid); return
    if pend and pend[0] == 'mdbpick' and text and not text.startswith('/'):
        mongo_bot.got_pick(sys.modules[__name__], uid, chat, text); return
    if pend and pend[0] == 'ktnew' and text and not text.startswith('/'):
        bits = text.split()
        limit_mb = int(bits[1]) if len(bits) > 1 and bits[1].isdigit() else 10240
        PENDING.pop(uid, None)
        try:
            ti = token_manager.create_token(bits[0], limit_mb=limit_mb)
        except ValueError as e:
            tg('sendMessage', chat_id=chat, text=f'❌ {e} — दुसरं नाव द्या (➕ पुन्हा दाबा).'); return
        _send_token_guide(chat, ti, new=True)
        show(chat, None, *tk_view(ti['token']))
        return
    if pend and pend[0] == 'ktlim' and text and not text.startswith('/'):
        if not text.strip().isdigit() or int(text) < 1:
            tg('sendMessage', chat_id=chat, text='❌ फक्त MB ची संख्या पाठवा (किंवा /cancel)'); return
        PENDING.pop(uid, None)
        if token_manager.set_limit(pend[1], int(text)):
            show(chat, None, *tk_view(pend[1]))
        else:
            tg('sendMessage', chat_id=chat, text='❌ Token सापडला नाही')
        return
    if pend and pend[0] == 'rgpass' and text and not text.startswith('/'):
        if len(text.strip()) < 4:
            tg('sendMessage', chat_id=chat, text='❌ किमान 4 अक्षरांचा password पाठवा (किंवा /cancel)'); return
        rgid = pend[1]
        PENDING.pop(uid, None)
        ok = rg_enqueue(rgid, 'setpass', text.strip())
        tg('sendMessage', chat_id=chat, text='✅ नवीन Password मोबाईलला पाठवला — उत्तर इथे येईल.' if ok else '❌ मोबाईल सापडला नाही')
        return
    if pend and pend[0] == 'seturl' and text and not text.startswith('/'):
        if not URL_RE.match(text):
            tg('sendMessage', chat_id=chat, text='❌ https://... असा URL द्या (किंवा /cancel)'); return
        url = text.rstrip('/')
        PENDING.pop(uid, None)
        if pend[1] == 'ALL':
            KOYEB_DEFAULT[0] = url
            for pid in list(PCS):
                enqueue(pid, 'seturl', url)
            tg('sendMessage', chat_id=chat, text=f'✅ {len(PCS)} PC ला पाठवलं. नवीन install साठी सुद्धा हाच URL '
                                                 f'(Render restart नंतरसाठी KOYEB_URL env सुद्धा बदला).')
        else:
            ok = enqueue(pend[1], 'seturl', url)
            tg('sendMessage', chat_id=chat, text='✅ पाठवलं — result इथे येईल.' if ok else '❌ PC सापडला नाही')
        return
    show(chat, None, main_text(), main_kb())

# ───────────────────────── Admin login (password + 4 प्रयत्न) ─────────────────────────
class Store:
    """Memory मध्ये राहतो; MongoDB दिला असेल तर प्रत्येक बदल तिथे सुद्धा save होतो."""
    def __init__(self, coll=None):
        self.coll, self.data, self._warned = coll, {}, False
        if coll is not None:
            for d in coll.find({}):
                self.data[d['_id']] = d

    def get(self, k):
        return self.data.get(k)

    def put(self, k, doc):
        doc['_id'] = k
        self.data[k] = doc
        if self.coll is not None:
            try:
                self.coll.replace_one({'_id': k}, doc, upsert=True)
            except Exception as e:
                self._warn(e)

    def delete(self, k):
        self.data.pop(k, None)
        if self.coll is not None:
            try:
                self.coll.delete_one({'_id': k})
            except Exception as e:
                self._warn(e)

    def _warn(self, e):
        if not self._warned:
            self._warned = True
            print(f'⚠️ MongoDB write failed: {e}')

MONGO_DB = [None]

def make_store():
    uri = os.environ.get('MONGODB_URI', '')
    if not uri:
        print('⚠️ MONGODB_URI नाही — admin login आणि lockout फक्त memory मध्ये (Render restart नंतर जातील)')
        return Store(None)
    try:
        from pymongo import MongoClient
        c = MongoClient(uri, serverSelectionTimeoutMS=8000, socketTimeoutMS=10000)
        coll = c[os.environ.get('MONGODB_DB', 'workerhub')]['auth']
        MONGO_DB[0] = c[os.environ.get('MONGODB_DB', 'workerhub')]
        coll.find_one({})                           # connection test
        print('✅ MongoDB जोडलं')
        return Store(coll)
    except Exception as e:
        print(f'❌ MongoDB जोडता आलं नाही ({e}) — memory वर चालतोय')
        return Store(None)

def fmt_left(sec):
    sec = int(sec)
    if sec > 10 * 365 * 86400:
        return 'कायमचं'
    h, m = divmod(sec // 60, 60)
    return f'{h}h {m}m' if h else f'{max(m, 1)}m'

def fmt_ago(ts):
    sec = int(time.time() - ts)
    return f'{sec // 86400}d पूर्वी' if sec >= 86400 else (f'{sec // 3600}h पूर्वी' if sec >= 3600 else f'{max(sec // 60, 0)}m पूर्वी')

def totp_code(secret, counter):
    """RFC 6238 (SHA1, 6 अंक, 30s)."""
    key = base64.b32decode(secret + '=' * (-len(secret) % 8))
    h = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    o = h[-1] & 15
    return f'{(struct.unpack(">I", h[o:o + 4])[0] & 0x7fffffff) % 1000000:06d}'

def totp_verify(secret, code, last_used):
    """बरोबर असेल तर त्या 30s चा counter देतो; एकदा वापरलेला code पुन्हा चालत नाही (replay)."""
    code = re.sub(r'\s+', '', str(code))
    if not re.fullmatch(r'\d{6}', code):
        return None
    now = int(time.time() // 30)
    for c in (now - 1, now, now + 1):
        if c > last_used and eq(code, totp_code(secret, c)):
            return c
    return None

def second_factor(code, last_used):
    """2FA check: Authenticator code OR the ADMIN_2FA_PASSWORD. -> counter to remember (int), or None if wrong.
    The password is reusable (no counter), so it returns last_used unchanged."""
    if ADMIN_2FA_PASSWORD and eq(str(code).strip(), ADMIN_2FA_PASSWORD):
        return last_used or 0
    if not ADMIN_TOTP_SECRET:                 # never run TOTP with an empty key
        return None
    return totp_verify(ADMIN_TOTP_SECRET, code, last_used)

class Auth:
    def __init__(self, store):
        self.s = store
        self._reply = {}

    # ---- sessions
    def is_admin(self, uid):
        if uid in ENV_ADMINS:
            return True
        a = self.s.get(f'adm:{uid}')
        if not a:
            return False
        if SESSION_DAYS and time.time() - a['since'] > SESSION_DAYS * 86400:
            self.s.delete(f'adm:{uid}')
            return False
        return True

    def admin_ids(self):
        ids = set(ENV_ADMINS)
        for k in list(self.s.data):
            if k.startswith('adm:') and self.is_admin(int(k[4:])):
                ids.add(int(k[4:]))
        return ids

    def touch(self, uid):
        a = self.s.get(f'adm:{uid}')
        if a and time.time() - a.get('last', 0) > 3600:
            a['last'] = time.time()
            self.s.put(f'adm:{uid}', a)

    def listing(self):
        rows = [{'uid': u, 'name': 'env admin', 'since': 0, 'last': 0, 'env': True} for u in ENV_ADMINS]
        for k, a in list(self.s.data.items()):
            if k.startswith('adm:') and self.is_admin(a['uid']):
                rows.append({**a, 'env': False})
        return rows

    def remove(self, uid):
        if uid in ENV_ADMINS or f'adm:{uid}' not in self.s.data:
            return False
        self.s.delete(f'adm:{uid}')
        self.s.delete(f'su:{uid}')
        return True

    def remove_others(self, me):
        n = 0
        for k in [k for k in self.s.data if k.startswith('adm:')]:
            if int(k[4:]) != me:
                self.s.delete(k)
                self.s.delete(f'su:{k[4:]}')
                n += 1
        return n

    # ---- 2FA (step-up)
    def _glob(self):
        g = self.s.get('glob') or {}
        g.setdefault('fails', []); g.setdefault('paused_until', 0); g.setdefault('totp_last', 0)
        return g

    def stepup_valid(self, uid):
        if not TOTP_ON:
            return True
        d = self.s.get(f'su:{uid}')
        return bool(d and time.time() - d['at'] < STEPUP_SECS)

    def stepup_verify(self, uid, code):
        g = self._glob()
        c = second_factor(code, g['totp_last'])
        if c is None:
            return False
        g['totp_last'] = c
        self.s.put('glob', g)
        self.s.put(f'su:{uid}', {'at': time.time()})
        return True

    # ---- अनोळखी user चा flow
    def _say(self, chat, uid, text, kind='x', gap=1.0):
        now = time.time()
        if now - self._reply.get((uid, kind), 0) < gap:
            return
        self._reply[(uid, kind)] = now
        tg('sendMessage', chat_id=chat, text=text, parse_mode='HTML')

    def _grant(self, user, chat, now):
        uid = user['id']
        name = ' '.join(x for x in (user.get('first_name'), user.get('last_name')) if x) or str(uid)
        self.s.put(f'adm:{uid}', {'uid': uid, 'name': name[:40], 'username': user.get('username', ''),
                                  'since': now, 'last': now})
        self.s.put(f'su:{uid}', {'at': now})
        self.s.delete(f'att:{uid}')
        for o in self.admin_ids() - {uid}:
            tg('sendMessage', chat_id=o, parse_mode='HTML',
               text=f"🔔 नवा admin login: <b>{esc(name)}</b> (<code>{uid}</code>)")
        tg('sendMessage', chat_id=chat, text='✅ Login झाला. तुम्ही आता admin आहात.')
        show(chat, None, main_text(), main_kb())

    def _fail(self, chat, uid, user, att, g, now):
        att['fails'] += 1
        att['awaiting_until'] = now + 600
        g['fails'] = [t for t in g['fails'] if now - t < 3600] + [now]
        who = (f"{esc(' '.join(x for x in (user.get('first_name'), user.get('last_name')) if x) or uid)}"
               f"{' @' + esc(user['username']) if user.get('username') else ''} (<code>{uid}</code>)")
        if att['fails'] >= MAX_TRIES:
            att['locked_until'] = now + (LOCK_SECS or FOREVER)
            self.s.put(f'att:{uid}', att)
            self._say(chat, uid, f"🔒 {MAX_TRIES} चुकीचे प्रयत्न — तुम्ही block झालात ({fmt_left(att['locked_until'] - now)}).", 'lock', 0)
            notify(f'🚨 Login चे {MAX_TRIES} चुकीचे प्रयत्न: {who}\nBlock केलं.')
        else:
            self.s.put(f'att:{uid}', att)
            self._say(chat, uid, f"❌ चुकीचं. {MAX_TRIES - att['fails']} प्रयत्न बाकी.", 'wrong', 0)
        if len(g['fails']) >= GLOBAL_MAX and g['paused_until'] < now:
            g['paused_until'] = now + 3600
            notify(f"🚨 तासाभरात {len(g['fails'])} चुकीचे login प्रयत्न (अनेक users) — login 1 तास बंद केला.")
        self.s.put('glob', g)

    def handle_stranger(self, m):
        user, chat = m.get('from') or {}, m['chat']['id']
        uid, mid, text = user.get('id'), m.get('message_id'), (m.get('text') or '')
        now = time.time()
        g = self._glob()
        fresh = {'fails': 0, 'locked_until': 0, 'awaiting_until': 0, 'stage': 'pw', 'otp_until': 0}
        att = self.s.get(f'att:{uid}') or dict(fresh)
        if att['locked_until'] and att['locked_until'] <= now:
            att = dict(fresh)                                              # block संपला
        awaiting = att['awaiting_until'] > now
        if STEALTH_TRIGGER and not awaiting and text.strip() != STEALTH_TRIGGER:
            return                                                         # bot "मेलेला" वाटतो
        if mid:                                                            # password/code चॅटमध्ये राहू नये
            tg('deleteMessage', chat_id=chat, message_id=mid)
        if g['paused_until'] > now:
            self._say(chat, uid, '⏳ Login सध्या तात्पुरता बंद आहे. थोड्या वेळाने प्रयत्न करा.', 'pause', 30); return
        if att['locked_until'] > now:
            self._say(chat, uid, f"🔒 तुम्ही block आहात ({fmt_left(att['locked_until'] - now)} बाकी).", 'lock', 600); return
        if not awaiting or not text or text.startswith('/'):
            att['awaiting_until'], att['stage'] = now + 600, 'pw'
            self.s.put(f'att:{uid}', att)
            self._say(chat, uid, f"🔐 <b>Password पाठवा</b>\n{MAX_TRIES - att['fails']} प्रयत्न बाकी आहेत.\n"
                                 f"<i>(तुमचा message आपोआप delete होईल)</i>", 'prompt'); return
        if att.get('stage') == 'otp':
            if att.get('otp_until', 0) < now:
                att['stage'] = 'pw'
                self.s.put(f'att:{uid}', att)
                self._say(chat, uid, '⏱ Code ची वेळ संपली. परत password पाठवा.', 'prompt'); return
            c = second_factor(text, g['totp_last'])
            if c is not None:
                g['totp_last'] = c
                self.s.put('glob', g)
                self._grant(user, chat, now); return
            self._fail(chat, uid, user, att, g, now); return
        if eq(text.strip(), ADMIN_PASSWORD):
            if TOTP_ON:
                att['stage'], att['otp_until'], att['awaiting_until'] = 'otp', now + 120, now + 600
                self.s.put(f'att:{uid}', att)
                self._say(chat, uid, '✅ Password बरोबर.\nआता Authenticator app मधला <b>6 अंकी code</b> पाठवा (2 मिनिटांत).', 'otp', 0)
                return
            self._grant(user, chat, now); return
        self._fail(chat, uid, user, att, g, now)

AUTH = Auth(make_store())

app.secret_key = hashlib.sha256(
    f"flask|{os.environ['SESSION_KEY']}|{TG_TOKEN}".encode()).hexdigest()
from datetime import timedelta as _td
app.permanent_session_lifetime = _td(days=30)
app.config.update(SESSION_COOKIE_NAME='hub_session',           # storage_app uses the default 'session' cookie
                  SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', '1') == '1',
                  SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
TG_ON = bool(tgweb and tgweb.init(app, MONGO_DB[0], lambda t: notify(t)))
if tgweb and TG_ON:
    app.config['MAX_CONTENT_LENGTH'] = tgweb.CHUNK + 4 * 1024 * 1024        # upload 8 MB तुकड्यांत येतो
elif tgweb:
    print(f'ℹ️ Telegram accounts बंद: {tgweb.reason}')

def send_ephemeral(chat, text, secs=90):
    """Link/माहिती पाठवतो आणि `secs` नंतर chat मधून आपोआप delete करतो."""
    r = tg('sendMessage', chat_id=chat, parse_mode='HTML', disable_web_page_preview=True, text=text)
    m2 = (r.get('result') or {}).get('message_id') if isinstance(r, dict) else None
    if m2:
        t = threading.Timer(secs, tg, args=('deleteMessage',), kwargs={'chat_id': chat, 'message_id': m2})
        t.daemon = True
        t.start()

TG_EMOJI = {'online': '🟢', 'connecting': '🟡', 'reconnecting': '🟡', 'standby': '⚪', 'disabled': '⏸',
            'error': '🟠', 'revoked': '🔴'}

def ta_view():
    back = [{'text': '⬅️ Back', 'callback_data': 'm'}]
    if not TG_ON:
        why = tgweb.reason if tgweb else 'module नाही'
        return (f'👤 <b>Telegram Accounts</b>\n\n❌ बंद आहे: <b>{esc(why)}</b>\n\n'
                'Render env मध्ये <code>SESSION_KEY</code>, <code>MONGODB_URI</code> '
                '(आणि <code>TG_API_ID</code>/<code>TG_API_HASH</code>) टाका.'), {'inline_keyboard': [back]}
    accs = tgweb.M.accounts_view()
    lines = ['👤 <b>Telegram Accounts</b>', '']
    rows = []
    for a in accs:
        lines.append(f"{TG_EMOJI.get(a['state'], '❔')} <b>{esc(a['label'] or a['name'])}</b> — {a['state']}")
        rows.append([{'text': f"{TG_EMOJI.get(a['state'], '❔')} {a['label'] or a['name']}", 'callback_data': f"tp:{a['id']}"}])
    if not accs:
        lines.append('अजून कोणताही account नाही. UI उघडून ＋ दाबा.')
    st = tgweb.bw_status()
    lines += ['', f"📊 {st['used'] / 1048576:.1f} MB" + (f" / {st['limit'] / 1073741824:.1f} GB" if st['limit'] else ' (no limit)') + f" ({st['month']})"]
    rows.append([{'text': '🌐 UI उघडा (एकदाचा link)', 'callback_data': 'tg'}])
    rows.append([{'text': '🔒 सगळ्या web browsers वरून logout', 'callback_data': 'wl'}])
    rows.append(back)
    return '\n'.join(lines), {'inline_keyboard': rows}

def weblogout_view():
    return ('🔒 <b>सगळ्या web browsers वरून logout?</b>\n\n'
            '• Telegram UI (/app) चे सगळे browsers / installed apps आत्ता logout होतील\n'
            '• प्रत्येक user ला परत login साठी bot चा नवा link लागेल\n'
            '• तुमचे Telegram accounts logout होत नाहीत — ते चालूच राहतात'), \
           {'inline_keyboard': [[{'text': '🔒 हो, सगळे browsers logout करा', 'callback_data': 'wy'}],
                                [{'text': '⬅️ रद्द', 'callback_data': 'ta'}]]}

def tp_view(aid):
    a = next((x for x in tgweb.M.accounts_view() if x['id'] == aid), None)
    if not a:
        return None, None
    t = (f"{TG_EMOJI.get(a['state'], '❔')} <b>{esc(a['label'] or a['name'])}</b>  <code>{aid}</code>\n"
         f"नाव: {esc(a['name'])} · {esc(a['phone'])}\nस्थिती: {a['state']}"
         f"{(' — ' + esc(a['err'])) if a['err'] else ''}")
    kb = {'inline_keyboard': [
        [{'text': '⏸ Disconnect' if a['enabled'] else '▶️ Connect', 'callback_data': f'tc:{aid}'}],
        [{'text': '🗑 काढा', 'callback_data': f'tr:{aid}'}],
        [{'text': '⬅️ Back', 'callback_data': 'ta'}]]}
    return t, kb

def sb_view():
    back = [{'text': '⬅️ Back', 'callback_data': 'm'}]
    if STORAGE is None:
        return '📦 <b>Storage</b>\n\n❌ बंद आहे.', {'inline_keyboard': [back]}
    try:
        txt = STORAGE.status_text()
    except Exception as e:
        txt = f'status मिळाला नाही ({type(e).__name__})'
    rows = [[{'text': '🔓 Website login link (एकदाचा)', 'callback_data': 'sl'}],
            [{'text': '👤 Telegram user account login', 'callback_data': 'ul:begin'}],
            [{'text': '🔄 Refresh', 'callback_data': 'sb'}],
            back]
    return ('📦 <b>Storage — Backup Browser</b>\n\n' + esc(txt) +
            '\n\nCommands: /userlogin /userlogout /usercancel /unblock /status /log'), {'inline_keyboard': rows}

def admins_view(me):
    lines, rows = ['👥 <b>Admins</b>', ''], []
    for a in sorted(AUTH.listing(), key=lambda a: a['since']):
        you = ' <i>(तुम्ही)</i>' if a['uid'] == me else ''
        if a['env']:
            lines.append(f"📌 <code>{a['uid']}</code> — कायमचा (env){you}")
        else:
            lines.append(f"👤 <b>{esc(a['name'])}</b> <code>{a['uid']}</code>{you}\n    login {fmt_ago(a['since'])} · शेवटचा {fmt_ago(a['last'])}")
            if a['uid'] != me:
                rows.append([{'text': f"❌ {a['name'][:24]} काढा", 'callback_data': f"ar:{a['uid']}"}])
    rows.append([{'text': '🚪 Logout (मी)', 'callback_data': 'al'}])
    rows.append([{'text': '🔒 बाकी सगळे logout', 'callback_data': 'aa'}])
    rows.append([{'text': '⬅️ Back', 'callback_data': 'm'}])
    return '\n'.join(lines), {'inline_keyboard': rows}

def handle_update(u):
    if 'callback_query' in u:
        cb = u['callback_query']
        uid = cb['from']['id']
        if not AUTH.is_admin(uid):
            return                               # अनोळखी → काहीच उत्तर नाही
        AUTH.touch(uid)
        if STORAGE is not None and STORAGE.bot_api_claims(u):
            if not STORAGE._tg_ready.is_set():     # Pyrogram side still starting (old instance stopping) -> say so
                tg('answerCallbackQuery', callback_query_id=cb['id'], show_alert='true',
                   text='⏳ Telegram client अजून सुरू होतोय (redeploy नंतर 1–2 मिनिटं). थोड्या वेळाने पुन्हा दाबा.')
            return                               # storage (Pyrogram side) answers this button
        msg = cb.get('message') or {}
        on_callback(cb['id'], uid, msg.get('chat', {}).get('id'), msg.get('message_id'), cb.get('data', ''))
    elif 'message' in u:
        m = u['message']
        if m.get('chat', {}).get('type') != 'private' or not (m.get('from') or {}).get('id'):
            return
        uid = m['from']['id']
        if AUTH.is_admin(uid):
            AUTH.touch(uid)
            if STORAGE is not None and STORAGE.bot_api_claims(u):
                if not STORAGE._tg_ready.is_set():
                    tg('sendMessage', chat_id=m['chat']['id'],
                       text='⏳ Telegram client अजून सुरू होतोय (redeploy नंतर 1–2 मिनिटं). थोड्या वेळाने पुन्हा पाठवा.')
                return                           # storage command / user-login conversation
            on_message(uid, m['chat']['id'], (m.get('text') or '').strip(), m.get('message_id'))
        else:
            AUTH.handle_stranger(m)

BOT_ME = {}
CONFLICT = [0]          # number of consecutive 409s (another instance polling the same token)

def _bot_label():
    u = BOT_ME.get('username')
    return f"@{u}" if u else '(bot)'

def startup_notice():
    """Every (re)deploy: tell the admins which bot/server just came up, so you know which bot is live.
    If another instance is still polling the same token, warn about it in Telegram itself."""
    import socket
    ist = time.strftime('%d %b %H:%M:%S', time.gmtime(time.time() + 19800))
    inst = os.environ.get('KOYEB_SERVICE_NAME') or os.environ.get('RENDER_SERVICE_NAME') or socket.gethostname()
    time.sleep(2)
    notify(f"🟢 <b>{esc(_bot_label())}</b> सुरू झाला\n"
           f"🕒 {ist} IST\n🖥 <code>{esc(inst)}</code>\n🌐 {esc(os.environ.get('WEB_URL', '-'))}\n"
           f"👥 Admins: {len(AUTH.admin_ids())} · PCs: {len(PCS)}")
    time.sleep(75)
    if CONFLICT[0] >= 3:
        notify(f"⚠️ <b>{esc(_bot_label())}</b>: दुसरा instance त्याच token वर चालू आहे ({CONFLICT[0]}× 409).\n"
               "जुना Render/Koyeb service बंद करा किंवा BotFather मध्ये /revoke करून नवा token वापरा. "
               "तोपर्यंत commands नीट चालणार नाहीत.")

def shutdown_notice():
    """Best-effort message when the platform stops this instance (redeploy / restart)."""
    ist = time.strftime('%H:%M:%S', time.gmtime(time.time() + 19800))
    for chat in list(AUTH.admin_ids()):
        tg('sendMessage', chat_id=chat, parse_mode='HTML',
           text=f"🔴 <b>{esc(_bot_label())}</b> बंद होतोय ({ist} IST) — redeploy/restart.")

from concurrent.futures import ThreadPoolExecutor
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix='upd')

def _dump_stack(tid, label):
    """Called by a watchdog when an update is still running after 6s: prints WHERE it is stuck."""
    import sys, traceback
    fr = sys._current_frames().get(tid)
    if fr:
        print(f"[hub] ⏳ {label} अजून चालू आहे (6s+) — अडकलेली जागा:\n" + ''.join(traceback.format_stack(fr)[-8:]), flush=True)

def _run_update(u):
    """One update, in its own worker thread: a slow handler can no longer freeze the polling loop,
    and updates do NOT queue behind each other any more."""
    who = ((u.get('message') or {}).get('from') or (u.get('callback_query') or {}).get('from') or {}).get('id', 0)
    kind = 'cb' if 'callback_query' in u else ('msg' if 'message' in u else '?')
    label = f"{kind} from {who}" + (f" data={u['callback_query'].get('data')}" if kind == 'cb' else '')
    t0 = time.time()
    wd = threading.Timer(6, _dump_stack, args=(threading.get_ident(), label))
    wd.daemon = True
    wd.start()
    try:
        handle_update(u)
    except Exception as e:
        print('update error:', repr(e), flush=True)
    finally:
        wd.cancel()
    dt = time.time() - t0
    print(f"[hub] {label} handled in {dt:.1f}s" + (" ⚠️ SLOW" if dt > 5 else ''), flush=True)

def bot_loop():
    offset, cleared, last409, n409 = 0, False, 0, 0
    me = tg('getMe').get('result') or {}
    BOT_ME.update(me)
    print(f"[hub] polling as @{me.get('username', '?')} (id {me.get('id', '?')})", flush=True)
    threading.Thread(target=startup_notice, daemon=True, name='startup_notice').start()
    while True:
        if not cleared:                                   # retry until the webhook is really gone
            cleared = bool(tg('deleteWebhook').get('ok'))
            if not cleared:
                time.sleep(5)
                continue
        r = tg('getUpdates', offset=offset, timeout=30, allowed_updates=['message', 'callback_query'])
        if not r.get('ok'):
            if r.get('error_code') == 409:
                if 'webhook' in str(r.get('description', '')).lower():
                    cleared = False
                else:
                    n409 += 1
                    CONFLICT[0] = n409
                    if time.time() - last409 > 30:
                        last409 = time.time()
                        print(f'⚠️ 409 (x{n409}): दुसरा instance त्याच BOT_TOKEN वर getUpdates चालवतोय — '
                              'जुना Render/Koyeb service बंद करा, किंवा BotFather मध्ये /revoke करून नवा token वापरा. '
                              'तोपर्यंत bot चे messages दोन instance मध्ये वाटले जातात (commands उत्तर देत नाहीत).', flush=True)
                time.sleep(3)
            else:
                time.sleep(5)
            continue
        CONFLICT[0] = 0
        if n409:
            print(f'✅ getUpdates ठीक झालं ({n409} वेळा 409 आला होता)', flush=True)
            n409 = 0
        for u in r['result']:
            offset = u['update_id'] + 1
            _POOL.submit(_run_update, u)

def monitor_loop():
    while True:
        time.sleep(15)
        for pcid, pc in list(PCS.items()):
            if not online(pc) and not pc['offline']:
                pc['offline'] = True
                notify(f"🔴 <b>{esc(pc['name'])}</b> offline झाला")
        # ── evict PCs / APKs that have been offline > 24 h (stops RAM growth) ──
        now = time.time()
        with LOCK:
            for _d in (PCS, RGS):
                for _id in [i for i, v in _d.items() if v.get('offline') and now - v.get('ts', 0) > STALE_SECS]:
                    _d.pop(_id, None)
                    _SHELL_OUT.pop(_id, None)
                    _SHELL_SEQ.pop(_id, None)
        # ── ReelGuard APK offline detection (Bug Fix) ──
        with LOCK:
            for rgid, rg in list(RGS.items()):
                was_off = rg.get('offline', False)
                is_now_off = now - rg.get('ts', 0) > 90
                if is_now_off and not was_off:
                    rg['offline'] = True
                    print(f"[rg] {rg['name']} ({rgid}) offline झाला", flush=True)
                    notify(f"🔴 ReelGuard मोबाईल offline: <b>{esc(rg['name'])}</b>")
                elif not is_now_off and was_off:
                    rg['offline'] = False


# ───────────────────────── public (सगळं 404 / token-protected) ─────────────────────────
# Health check / heartbeat: फक्त "ok" — यातून काहीही माहिती उघड होत नाही.
@app.get('/')
@app.get('/health')
@app.get('/healthz')
def health():
    return text_resp('ok')

def use_token(t):
    throttle_check()
    ok = False
    with LOCK:
        now = time.time()
        for k in [k for k, v in TOKENS.items() if v['exp'] < now or v['left'] <= 0]:
            del TOKENS[k]
        for k, v in TOKENS.items():
            if eq(k, t):
                v['left'] -= 1
                ok = True
    if not ok:
        bad_attempt()

@app.get('/i/<token>')
def install_script(token):
    use_token(token)
    src = (FILES / 'install.ps1').read_text(encoding='utf-8')
    root = root_url()
    return text_resp(src.replace('__BASE__', f'{root}/f/{token}').replace('__SELF__', f'{root}/i/{token}'))

@app.get('/f/<token>/<name>')
def get_file(token, name):
    use_token(token)
    if name == 'env':
        pcid = secrets.token_hex(4)
        lines = [f'COLAB_SECRET={COLAB_SECRET}', f'PANEL_PASSWORD={PANEL_PASSWORD}', 'PANEL_PORT=8765',
                 f'REPORT_BASE={root_url()}', f'PC_ID={pcid}', f'PC_KEY={agent_key(pcid)}']
        if KOYEB_DEFAULT[0]:
            lines.append(f'KOYEB_URL={KOYEB_DEFAULT[0]}')
        return text_resp('\n'.join(lines) + '\n')
    if name in ('watermark.py', 'worker.py'):
        f = FILES / name
        if not f.exists():
            return text_resp(f'# {name} server वर ठेवलेला नाही\n'), 500
        return text_resp(f.read_text(encoding='utf-8'))
    if name == 'backup.ps1':
        return _serve_backup_script(f'{root_url()}/f/{token}/backup.ps1')
    abort(404)


def _serve_backup_script(self_url):
    """backup.ps1 serve करतो — __BASE__, __SELF__ आणि __TOKEN__ आपोआप fill होतात.
    BACKUP_TOKEN फक्त server च्या env मध्ये असतो; तो script मध्ये फक्त valid, कमी वेळाच्या
    link वरच जातो (URL मध्ये कधीच दिसत नाही)."""
    f = FILES / 'backup.ps1'
    if not f.exists():
        return text_resp('# backup.ps1 server वर ठेवलेला नाही\n'), 500
    backup_token = os.environ.get('BACKUP_TOKEN', '').strip()
    if not backup_token:
        return text_resp('# BACKUP_TOKEN env var set केलेला नाही — server वर set करा.\n'), 503
    src = f.read_text(encoding='utf-8')
    src = src.replace('__BASE__', root_url()).replace('__SELF__', self_url).replace('__TOKEN__', backup_token)
    return text_resp(src)


@app.get('/b/<token>')
def backup_script_short(token):
    """Short link made by the bot button '💾 PC Backup command':  irm https://server/b/<token> | iex"""
    use_token(token)
    return _serve_backup_script(f'{root_url()}/b/{token}')


@app.get('/backup.ps1')
def backup_script_direct():
    """Old long URL (?t=BACKUP_TOKEN) — kept only so existing commands keep working."""
    throttle_check()
    t = request.args.get('t', '')
    backup_token = os.environ.get('BACKUP_TOKEN', '').strip()
    if not backup_token or not t:
        abort(404)
    import hmac as _hmac
    if not _hmac.compare_digest(t.encode(), backup_token.encode()):
        bad_attempt()
    return _serve_backup_script(f'{root_url()}/backup.ps1?t={t}')


# ───────────────────────── PC ↔ server (long-poll) ─────────────────────────
@app.post('/api/sync')
def api_sync():
    throttle_check()
    pcid = request.headers.get('X-PC-Id', '')
    if not re.fullmatch(r'[0-9a-f]{8}', pcid) or not eq(request.headers.get('X-PC-Key', ''), agent_key(pcid)):
        bad_attempt()
    d = request.get_json(silent=True) or {}
    url = str(d.get('url', ''))
    url = url if url.startswith('https://') and len(url) < 200 else ''
    name = str(d.get('host', '?'))[:40] or '?'
    with LOCK:
        pc = PCS.get(pcid)
        new = pc is None
        if new and len(PCS) >= MAX_PCS:
            return jsonify(cmds=[]), 429
        if new:
            pc = PCS[pcid] = {'ev': threading.Event(), 'cmds': [], 'offline': False, 'url': '', 'name': name, 'st': {}}
        old_url, was_off = pc['url'], pc['offline']
        pc.update(st=d, ts=time.time(), name=name, url=url, offline=False)
    kb_pc = {'inline_keyboard': [[{'text': '📋 Menu', 'callback_data': f'p:{pcid}'}]]}
    if new and time.time() - BOOT > 90:
        notify(f'🆕 <b>{esc(name)}</b> जोडला गेला', kb_pc)
    elif was_off:
        notify(f'🟢 <b>{esc(name)}</b> परत online', kb_pc)
    elif url and url != old_url and not new:
        notify(f'🔗 <b>{esc(name)}</b> चा terminal URL बदलला', kb_pc)
    for r in (d.get('results') or [])[:10]:
        body = str(r.get('text', ''))[-3500:]
        rid  = str(r.get('id', ''))
        # shell command output → store in _SHELL_OUT (browser polls this)
        if rid.startswith('sh:'):
            if body:                              # may be empty for ptoken / housekeeping cmds
                with _SHELL_LOCK:
                    q = _SHELL_OUT.setdefault(pcid, __import__('collections').deque(maxlen=_SHELL_OUT_MAX))
                    q.append({'id': rid, 'text': body, 'ts': time.time()})
        else:
            if not body.strip():
                continue
            notify(f'🖥 <b>{esc(name)}</b>\n<pre>{esc(body)}</pre>')
    with LOCK:
        if not pc['cmds']:
            pc['ev'].clear()
        has = bool(pc['cmds'])
    if not has:
        pc['ev'].wait(SYNC_WAIT)
    with LOCK:
        cmds, pc['cmds'] = pc['cmds'][:], []
        pc['ts'] = time.time()
    return jsonify(cmds=cmds)


@app.post('/api/reelguard/sync')
def api_reelguard_sync():
    # throttle_check() इथे नाही — APK दर 20s ला poll करतो, चुकीचा request आला तरी block नको
    if not RG_ENABLED:
        abort(404)
    rgid = (request.headers.get('X-RG-Id') or '')[:16]
    key = request.headers.get('X-RG-Key') or ''
    if not re.fullmatch(r'[0-9a-f]{8}', rgid) or not eq(key, RG_SECRET):
        # a wrong key never reaches the legit-APK path; limit guessing per real client IP (key itself is never logged)
        throttle_check()
        with _BAD_LOCK:
            BAD[client_ip()].append(time.time())
        print(f"[rg-auth] FAILED — rgid={rgid!r} ip={client_ip()}", flush=True)
        return ('unauthorized', 403)
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return ('bad', 400)
    name = (str(d.get('name') or rgid))[:50]
    with LOCK:
        rg = RGS.get(rgid)
        new = rg is None
        if new and len(RGS) >= MAX_RGS:
            return ('too many devices', 429)
        if new:
            rg = RGS[rgid] = {'ev': threading.Event(), 'cmds': [], 'offline': False, 'name': name, 'st': {}}
        was_off = rg['offline']
        rg.update(st=d, ts=time.time(), name=name, offline=False)
    kb_rg = {'inline_keyboard': [[{'text': '📱 Control APK', 'callback_data': f'rg:{rgid}'}]]}
    if new and time.time() - BOOT > 30:
        notify(f'📱 नवीन ReelGuard मोबाईल जोडला: <b>{esc(name)}</b> (<code>{rgid}</code>)', kb_rg)
    elif was_off:
        notify(f'🟢 ReelGuard मोबाईल परत online: <b>{esc(name)}</b>', kb_rg)
    for r in (d.get('results') or [])[:10]:
        body = str(r.get('text', ''))[-2000:]
        if body.strip():
            notify(f'📱 <b>{esc(name)}</b> (<code>{rgid}</code>)\n{esc(body)}', kb_rg)
    with LOCK:
        if not rg['cmds']:
            rg['ev'].clear()
        has = bool(rg['cmds'])
    if not has:
        rg['ev'].wait(SYNC_WAIT)
    with LOCK:
        cmds, rg['cmds'] = rg['cmds'][:], []
        rg['ts'] = time.time()
    return jsonify(cmds=cmds)


# ───────────────────────── PC browser terminal ──────────────────────────────

_PC_TERM_PAGE = r"""<!doctype html>
<html lang="mr"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PC Terminal</title>
<link rel="stylesheet" href="/term/assets/xterm.css">
<style>
  body{margin:0;background:#1a1a2e;color:#eee;font-family:sans-serif;display:flex;flex-direction:column;height:100vh}
  #hdr{background:#16213e;padding:8px 14px;display:flex;align-items:center;gap:10px;flex-shrink:0}
  #hdr h2{margin:0;font-size:14px;flex:1}
  #dot{width:10px;height:10px;border-radius:50%;background:#888;flex-shrink:0}
  #dot.on{background:#4caf50} #dot.off{background:#e53935}
  #xterm-wrap{flex:1;overflow:hidden;padding:4px}
  #inp-row{display:flex;gap:6px;padding:8px;background:#16213e;flex-shrink:0}
  #sh-sel{padding:4px 6px;background:#0f3460;color:#eee;border:1px solid #444;border-radius:4px}
  #cmd-in{flex:1;padding:6px 10px;background:#0f3460;color:#eee;border:1px solid #444;border-radius:4px;font-family:monospace}
  #run-btn{padding:6px 14px;background:#4caf50;color:#fff;border:none;border-radius:4px;cursor:pointer}
  #run-btn:hover{background:#388e3c}
</style>
</head><body>
<div id="hdr">
  <div id="dot"></div>
  <h2 id="pc-name">PC Terminal</h2>
  <span id="st-txt" style="font-size:12px;color:#aaa"></span>
</div>
<div id="xterm-wrap"></div>
<div id="inp-row">
  <select id="sh-sel"><option value="cmd">cmd</option><option value="powershell">powershell</option></select>
  <input id="cmd-in" placeholder="command टाका... (Enter)" autocomplete="off" spellcheck="false">
  <button id="run-btn">▶ Run</button>
</div>
<script src="/term/assets/xterm.js"></script>
<script src="/term/assets/addon-fit.js"></script>
<script>
const PCID = location.pathname.split('/').pop();
const term = new Terminal({theme:{background:'#1a1a2e',foreground:'#eee'},cursorBlink:true,scrollback:5000,fontSize:13});
const fit  = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('xterm-wrap'));
fit.fit();
window.addEventListener('resize', ()=>fit.fit());

let since = 0, polling = false;
const dot = document.getElementById('dot');
const stTxt = document.getElementById('st-txt');

async function poll(){
  if(polling) return; polling=true;
  try{
    const r = await fetch(`/app/api/pc/${PCID}/term/poll?since=${since}`);
    if(!r.ok){polling=false;return;}
    const d = await r.json();
    if(d.name) document.getElementById('pc-name').textContent = d.name + ' — Terminal';
    dot.className = 'dot ' + (d.online ? 'on' : 'off');
    stTxt.textContent = d.online ? 'online' : 'offline';
    for(const e of (d.lines||[])){
      term.writeln(e.text.replace(/\r?\n/g,'\r\n'));
      since = Math.max(since, e.seq+1);
    }
  }catch(e){}
  polling=false;
}
setInterval(poll, 1000);
poll();

async function runCmd(){
  const cmd = document.getElementById('cmd-in').value.trim();
  if(!cmd) return;
  const sh  = document.getElementById('sh-sel').value;
  document.getElementById('cmd-in').value='';
  term.writeln('\x1b[33m$ ' + cmd + '\x1b[0m');
  try{
    const r = await fetch(`/app/api/pc/${PCID}/term/run`,{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({cmd,shell:sh})});
    const d = await r.json();
    if(!d.ok) term.writeln('\x1b[31m' + (d.msg||'error') + '\x1b[0m');
  }catch(e){ term.writeln('\x1b[31m'+e+'\x1b[0m'); }
}
document.getElementById('run-btn').onclick = runCmd;
document.getElementById('cmd-in').addEventListener('keydown', e=>{if(e.key==='Enter')runCmd();});
term.writeln('\x1b[36mPC Terminal — commands PC वर चालतात, output इथे दिसतो\x1b[0m');
term.writeln('\x1b[90mPC online नसेल तर commands queue होतात, PC connect झाला की चालतात.\x1b[0m');
</script>
</body></html>
"""

def _web_epoch():
    try:
        return tgweb.auth_epoch() if TG_ON else 0
    except Exception:
        return 0

def _pc_term_auth():
    """Hub च्या cookie session किंवा one-time token (?k=) ने check करतो — admin logged in असायला हवा."""
    tok = request.args.get('k', '').strip()
    if tok:
        now = time.time()
        ok = False
        with LOCK:
            for k in [k for k, v in TOKENS.items() if v['exp'] < now or v['left'] <= 0]:
                del TOKENS[k]
            for k, v in TOKENS.items():
                if eq(k, tok):
                    v['left'] -= 1
                    ok = True
        if ok:
            session['a'] = True
            session['tg_ok'] = True
            session['tg_exp'] = now + 7200
            session['ep'] = _web_epoch()
            return
    if session.get('ep', 0) == _web_epoch() and (session.get('a') or (session.get('tg_ok') and time.time() < session.get('tg_exp', 0))):
        return
    abort(403)

@app.get('/app/pc/<pcid>/term')
def pc_term_page(pcid):
    _pc_term_auth()
    if not re.fullmatch(r'[0-9a-f]{8}', pcid):
        abort(404)
    return _PC_TERM_PAGE, 200, {'Content-Type': 'text/html; charset=utf-8'}

@app.post('/app/api/pc/<pcid>/term/run')
def pc_term_run(pcid):
    _pc_term_auth()
    if not re.fullmatch(r'[0-9a-f]{8}', pcid):
        return jsonify(ok=False, msg='bad pcid'), 400
    d = request.get_json(silent=True) or {}
    cmd   = str(d.get('cmd', '')).strip()[:2000]
    shell = d.get('shell', 'cmd')
    if shell not in ('cmd', 'powershell'):
        shell = 'cmd'
    if not cmd:
        return jsonify(ok=False, msg='command empty')
    cid = 'sh:' + secrets.token_hex(4)
    ok = enqueue(pcid, 'shell', f'{shell}\x00{cmd}', cmd_id=cid)
    if not ok:
        return jsonify(ok=False, msg='PC offline किंवा सापडला नाही')
    return jsonify(ok=True, id=cid)

_SHELL_SEQ = {}   # pcid -> int counter

@app.get('/app/api/pc/<pcid>/term/poll')
def pc_term_poll(pcid):
    _pc_term_auth()
    if not re.fullmatch(r'[0-9a-f]{8}', pcid):
        return jsonify(ok=False), 400
    try:
        since = int(request.args.get('since', 0))
    except ValueError:
        since = 0
    with LOCK:
        pc = PCS.get(pcid)
    online = pc is not None and (time.time() - pc.get('ts', 0)) < 45
    name   = pc['name'] if pc else pcid
    with _SHELL_LOCK:
        raw = list(_SHELL_OUT.get(pcid) or [])
    # assign stable seq numbers (monotone, survive deque rotation)
    with _SHELL_LOCK:
        seq_map = _SHELL_SEQ.setdefault(pcid, {})
        next_seq = max(seq_map.values(), default=-1) + 1 if seq_map else 0
        lines = []
        for entry in raw:
            eid = entry['id']
            if eid not in seq_map:
                seq_map[eid] = next_seq
                next_seq += 1
            if seq_map[eid] >= since:
                lines.append({'seq': seq_map[eid], 'text': entry['text']})
    return jsonify(ok=True, online=online, name=name, lines=lines)


# ───────────────────────── start background threads ─────────────────────────
_started = False
def start_background():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=bot_loop, daemon=True).start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    if TG_ON:
        tgweb.start()

if __name__ == '__main__':                       # standalone (without Backup Browser)
    start_background()
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 10000)), threaded=True)
