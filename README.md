# Worker Hub + Backup Browser (एकच server, एकच bot)

दोन्ही repo एका process मध्ये चालतात:

| File | काम |
|---|---|
| `app.py` | entrypoint — दोन्ही भाग सुरू करतो, web request योग्य भागाकडे पाठवतो |
| `hub_app.py` | Worker Hub: control bot (password + 2FA), PC worker manager (`/api/sync`, `/i`, `/f`) |
| `tgweb.py`, `tgui.py` | अनेक Telegram accounts चा engine + Telegram-सारखा UI (`/app`) |
| `storage_app.py` | Backup Browser (tgstorage): groups browse/stream, backup API (`/hapi/...`), website login |
| `files/` | PC installer / worker / watermark (जुना code तसाच) |

## एकच bot कसा चालतो
* **Worker Hub** = bot चं main menu + login (Bot API). कुणीही bot ला message केलं की password (+2FA) मागतो.
* **Backup Browser** = त्याच token वर Pyrogram client (group files वाचणं/stream करणं).
* **एकदा Hub मध्ये login** केलं की Backup Browser चे commands पण चालतात (वेगळा owner check नाही).
  अनोळखी माणसाला Backup Browser काहीच उत्तर देत नाही.
* Bot menu → **📦 Storage**: website login link (एकदाचा, 2FA लागतो), Telegram user-account login, status.
  Commands: `/userlogin /userlogout /usercancel /unblock /status`.
* `/start` = Hub चा menu. (`/start <token>` = Backup Browser website चा "bot ने login" approve.)

## URLs
| Path | कुणाचं |
|---|---|
| `/`, `/login`, `/browse`, `/api/*`, `/download`, `/stream`, `/hapi/*` | Backup Browser |
| `/app` (+ `/app/...`) | Telegram accounts UI (bot menu → Telegram Accounts → UI उघडा) |
| `/api/sync`, `/i/<tok>`, `/f/<tok>/...` | Worker PCs |
| `/healthz`, `/health` | `ok` — health check / heartbeat साठी **`/healthz`** वापरा |
| `/memory` (+ `/memory/api` JSON) | **Public, read-only** — सगळ्या servers चे live stats एकाच page वर (खाली "Server monitor") |

> जुना Hub heartbeat `/` वर होता; आता `/` Backup Browser चा आहे (login वर redirect). Pinger `/healthz` वर लावा.

## Environment variables
**आवश्यक** (नसेल तर app सुरू होतच नाही आणि कमतरता print करतो):

| Key | अर्थ |
|---|---|
| `BOT_TOKEN` (किंवा `TELEGRAM_BOT_TOKEN`) | एकच bot |
| `API_ID`, `API_HASH` (किंवा `TG_API_ID`, `TG_API_HASH`) | my.telegram.org |
| `WEB_PASSWORD` | Backup Browser website password (किमान 10 अक्षरं) |
| `ADMIN_PASSWORD` | bot login password (किमान 10 अक्षरं) |
| `COLAB_SECRET`, `PANEL_PASSWORD` | Worker PCs |

**जोरदार सुचवलेले:** `MONGO_URI` (किंवा `MONGODB_URI`) — Koyeb/Render free वर restart नंतर index, admin login, accounts टिकण्यासाठी ·
`SESSION_KEY` (Telegram accounts engine साठी, Fernet key) · `ADMIN_TOTP_SECRET` (2FA) · `SECRET_KEY` (64 random) ·
`WEB_URL` (public https URL — `PUBLIC_URL` आपोआप तोच) · `BOT_NAME` · `BACKUP_GROUP_ID` · `OWNER_CHAT_ID`
(Backup Browser "send to bot" साठी; रिकामं असेल तर पहिला admin).

बाकी optional env जुन्या दोन्ही README प्रमाणेच (`BW_LIMIT_GB`, `MAX_ACCOUNTS`, `DISK_CACHE_GB`, `STEALTH_TRIGGER`,
`LOCKOUT_HOURS`, `POLL_INTERVAL`, `CACHE_MAX_GB`, `BACKUP_TOKEN` …). `BACKUP_API.md` पहा.

**2FA bypass password (optional):** `ADMIN_2FA_PASSWORD` (किमान 8 अक्षरं). Bot ने "code पाठवा" म्हटल्यावर Authenticator चा 6 अंकी code
किंवा हा password — दोन्हीपैकी काहीही चालतं. Bot चा मजकूर बदलत नाही. (`ADMIN_TOTP_SECRET` किंवा `ADMIN_2FA_PASSWORD` यापैकी काहीही सेट असेल तर 2FA step नेहमी येतो.)

**Server Terminal (ऐच्छिक, DEFAULT बंद):** `TERMINAL_PASSWORD` (किमान 12 अक्षरं) सेट केलं तर website च्या
`⋯` menu मध्ये **💻 Server Terminal** दिसेल — `/term` वर खरा shell (bash) browser मधून उघडतो, redeploy न करता
server वर file बदलणं / package install करणं / debug करणं यासाठी. हे काम करण्याआधी website login (`WEB_PASSWORD`)
+ वेगळा `TERMINAL_PASSWORD` दोन्ही लागतात; shell उघडला की bot owner ला Telegram वर notification जातं; 30 मिनिटं
निष्क्रिय राहिला तर आपोआप बंद होतो.
⚠️ **हे server चा full root access आहे** — हा password जो कोणाकडे जाईल तो या container वर काहीही करू शकतो
(सगळे secrets वाचणं, files delete करणं, नवीन software चालवणं). `WEB_PASSWORD` पेक्षा वेगळा, लांब, फक्त इथेच
वापरलेला password ठेव; गरज नसेल तेव्हा `TERMINAL_PASSWORD` env काढून हे पूर्ण बंद कर.
(Terminal UI साठी लागणारी xterm.js library `term_assets/` मध्ये bundled आहे — कोणत्याही बाहेरच्या CDN वर अवलंबून नाही.)

## 🖥 Machines (`/machines`) — सगळ्या SSH terminals चा file manager
Website च्या `⋯` menu → **🖥 Machines**. PC सारखा file manager: folders, open/edit text, image/video preview, upload (drag-drop), download,
new folder, rename, cut / copy / paste, delete — आणि **एका machine वरून दुसऱ्या machine वर** copy/move (clipboard machines मध्ये चालतं).
* Website login (`WEB_PASSWORD`) लागतो — हा server public आहे, म्हणून. Machines वर स्वतः कोणताही token/password नाही (tailnet ही security).
* ही env टाका: `TAILSCALE_AUTHKEY` (hermes terminal साठी वापरलेलीच key). `TS_HOSTNAME` (default `tgstorage`), `TS_IDLE_MIN` (10), `FS_PORT` (8765),
  `MACHINES="name=host:port"` (auto-discovery शिवाय हातानं जोडायला).
* **RAM/CPU:** tailscaled (~30 MB) फक्त Machines page उघडल्यावर सुरू होतो आणि `TS_IDLE_MIN` मिनिटं वापर नसेल तर बंद होतो. Files नेहमी 256 KB
  तुकड्यांनी stream होतात — मोठ्या files साठी पण RAM वाढत नाही. Upload दरम्यान body आधी disk वर (RAM नाही) येते.
* प्रत्येक SSH terminal repo (`hermesterminal`) मध्ये `fsd.py` असावा — तो tailnet-only आहे, बाहेरून दिसत नाही.

## 📊 Server monitor (`/memory`)
एकाच public page वर: **हा server** (container चे अचूक CPU / RAM / Disk, `sysstats.py`) + तुमचे **इतर servers**
(SSH terminal `hermes-ts`, `hermes` PicoClaw …). त्या servers च्या repo मध्ये काहीच बदलावं लागत नाही — monitor त्यांचं
स्वतःचं stats JSON वाचतो (`<url>/api` किंवा `<url>/api/stats`, format आपोआप ओळखतो).

**Server जोडणं (दोन मार्ग):**
* env: `MONITOR_SERVERS="Terminal=https://hermesterminal.onrender.com, Hermes=https://xxx.koyeb.app"`
* bot (फक्त logged-in admins): `/addserver Terminal https://hermesterminal.onrender.com` · `/delserver Terminal` · `/servers`
  (bot ने जोडलेले MongoDB मध्ये — नसेल तर `/data/monitor_servers.json` मध्ये — save होतात). Bot menu मध्ये **📊 सगळ्या Servers चे stats** बटन पण येतं.

**खर्च कमी:** page कोणी उघडला नसेल तर इतर servers ना **एकही request जात नाही** आणि इथे sampling पण थांबतं (दर 10 s ला एक cgroup file वाचन).
Page उघडला की इथलं sampling 2 s ला आणि इतर servers चं polling 5 s ला (parallel, 4 s timeout); शेवटच्या visit नंतर ~15 s नी पुन्हा idle.
Page कधीच servers चे URL दाखवत नाही; redirect follow होत नाहीत; loopback / link-local / metadata address नाकारले जातात.
Render free वरचा server झोपला असेल तर page उघडल्यावर तो "waking up…" दिसतो आणि जागा होताच आकडे येतात.

Env (optional): `MONITOR_SELF_NAME` (default `tgstorage`), `MONITOR_POLL_SECONDS` (5), `MONITOR_FILE`, `RAM_LIMIT_MB` / `CPU_LIMIT` / `DISK_LIMIT_MB`
(हा server आणि बाकी — plan ची limit दिसली नाही तर default 512 MB / 0.1 vCPU / 15 GB).

**Limits बंद आहेत:** bandwidth limit आणि account limit default ने लागू होत नाहीत. परत हवे असतील तर `ENFORCE_LIMITS=1`
(मग `BW_LIMIT_GB` आणि `MAX_ACCOUNTS` लागू होतात).

Secret बनवण्याच्या commands:
* `SESSION_KEY`: `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`
* `ADMIN_TOTP_SECRET`: `python -c "import secrets,base64;print(base64.b32encode(secrets.token_bytes(20)).decode())"`

## Deploy (Koyeb / Render / Docker)
1. हा folder private GitHub repo मध्ये टाका (`Dockerfile` वरच्या पातळीवर).
2. Docker service बनवा, port = `PORT` (default 8080), health check path `/healthz`.
3. वरचे env टाका. Bot ला backup group मध्ये admin करा (Post messages + Manage topics).
4. Bot ला message करा → password → 2FA code → menu.

## लक्षात ठेवा
* एका वेळी एकच instance (Telegram sessions / Mongo lease) — redeploy वेळी जुना बंद होईपर्यंत नवा थांबतो.
* RAM: Backup Browser + Telegram accounts (प्रत्येकी ~30-50 MB). Free 512 MB वर `MAX_ACCOUNTS` कमी ठेवा.
* Free tier ची disk ephemeral आहे — म्हणूनच Mongo आवश्यक.

## Koyeb / 512 MB — troubleshooting
* **Port सुरुवातीलाच उघडतो** (`/healthz` लगेच `ok`), मग Mongo/Telegram भाग हळूहळू सुरू होतात. Boot वेळी बाकी paths `503 starting` देतात.
* **`getUpdates failed: HTTP 409`** = दुसरा instance त्याच `BOT_TOKEN` वर bot चालवतोय (जुना Render Worker Hub!) किंवा webhook लागलेला.
  जुना Render service **Suspend/Delete** करा. Redeploy वेळी काही सेकंद 409 येणं normal आहे.
* **`Waiting for N seconds (channels.GetMessages)`** = पहिल्या वेळचं index scan (Telegram flood-limit). Snapshot save झाल्यावर पुढच्या start ला फक्त नवीन files scan होतात (Mongo आवश्यक).
* 512 MB ओळखलं तर defaults आपोआप: `MAX_ACCOUNTS=3`, `DISK_CACHE_GB=1`. Outbound limit नसल्याने `BW_LIMIT_GB=100000`. सगळे env ने बदलता येतात.
* Bot → 📦 Storage मध्ये 🧠 RAM वापर दिसतो. 400 MB च्या वर गेला तर `MAX_ACCOUNTS` कमी करा.

## 🔑 Token Backup (rclone-सारखा) — bot menu → **🔑 Backup Tokens** (buttons) किंवा `/newtoken`, `/tokenhelp`, `/tokens`, `/setlimit`, `/revoketoken`
* **♻️ Rotate token** (token उघडा → ♻️, किंवा `/rotatetoken <नाव>`): *नवा* token string तयार होतो, **जुना लगेच बंद**, पण backups / limit / history / Telegram sync / server cache तसेच राहतात (Revoke सारखं काही delete होत नाही). 2FA (असेल तर) लागतो. नंतर नवा token `TGBAK_TOKEN` म्हणून client मध्ये टाका; चालू असलेला upload तुटू शकतो (tgbak परत चालवा).
* Buttons: token list → ➕ नवा Token (नाव + optional limit) · token उघडा: backups/status, 📖 Guide, limit (2/10/50 GB/✏️ custom), 🔄, 🗑 Revoke (confirm). Token तयार करणं / guide / revoke ला 2FA (असेल तर) लागतो.
* Token, limit, backup history, parts आणि Telegram-sync status **MongoDB** (`backup_tokens`, `MONGO_URI`) मध्ये save — redeploy नंतर टिकतात.
  Mongo नसेल तर फक्त local JSON — bot इशारा देतो. जुना JSON आपोआप Mongo मध्ये migrate होतो.
* **Client (कोणत्याही server वर):** `curl -fsSL <WEB_URL>/hapi/rclone/client -o /usr/local/bin/tgbak && chmod +x /usr/local/bin/tgbak`
  → `tgbak init <WEB_URL> <TOKEN>` → `tgbak backup <file|folder|->` · `tgbak list` · `tgbak restore [नाव] [-o path] [--stdout]`.
  `/newtoken` नंतर bot हेच copy-paste guide token सकट पाठवतो (`/tokenhelp <नाव>` ने परत).
* **~2 GB पर्यंत:** file जशीच्या तशी एकाच Telegram document म्हणून. **त्यापेक्षा मोठी:** `TOKEN_PART_MB` (default 1990) च्या भागांत (`.p001, .p002…`)
  तोडून; restore बाइट-टू-बाइट जोडतो → MD5/SHA-256 तेच. Server upload आणि restore दोन्हीवर SHA-256 तपासतो/देतो (`X-Backup-SHA256`).
  हाताने जोडायचं तर: `cat NAME.p* > NAME`.
* Upload 32 MB तुकड्यांत, resumable (प्रॉक्सी/timeout वर अवलंबून नाही); restore `Range` support, तुटला तर client पुढे चालू ठेवतो.
* Raw HTTP: `POST /hapi/rclone/backup/<token>` (Content-Length, ~`MAX_BODY_GB`=4) · `GET /hapi/rclone/list/<token>` · `GET /hapi/rclone/restore/<token>[?file=<नाव>]`.
* **Retention:** backups per token are **unlimited**, but of each *file name* only the newest `TOKEN_KEEP` (default **3**) versions stay in the list. A new backup with the same name replaces the oldest version: its local copy is removed and its Telegram message is deleted (`TOKEN_TG_DELETE=0` keeps the Telegram copies; the bot needs the *Delete messages* admin right, otherwise the ids stay queued and are retried). The newest version that is already safe on Telegram is never dropped while a newer one is still uploading. `tgbak list` shows max 3 versions per name; `tgbak restore` = newest; `tgbak restore <file name>` = newest version of that name; `tgbak restore <full listed name>` = that exact (older) version.
* Env: `TOKEN_KEEP` (versions per file name, default 3), `TOKEN_TG_DELETE` (1), `TOKEN_SYNC_SEC` (600), `TOKEN_DISK_GB` (रिकामं = disk च्या `CACHE_PERCENT`), `CACHE_PERCENT` (70), `CACHE_DAYS` (30), `TOKEN_PART_MB` (1990), `MAX_BODY_GB` (4).
* **Restart-safe restore:** backup Telegram वर पोहोचला की (`tgbak backup` 🔒 दाखवतो) server restart/redeploy/disk-wipe नंतरही restore होतो — तो भाग Telegram मधून server disk वर खेचला जातो आणि त्याच क्षणी user ला stream होतो (disk भरली असेल तर थेट pass-through). Restart नंतर Telegram client सुरू होईपर्यंत `503` + retry, client आपोआप थांबून पुढे चालू ठेवतो.
* ⚠️ Backup आधी server disk वर येतो, मग Telegram ला जातो — मोठ्या backups साठी server ला तेवढी free disk हवी (नसेल तर server `507` देतो).
* Token चं *नाव* password म्हणून चालत नाही — फक्त पूर्ण token.

## 🗄 MongoDB सारखा database (त्याच backup token वर)
एक token = एक database. Data Telegram वर **encrypted** राहतो; restart नंतर पहिल्या request ला decrypt होऊन server disk वर येतो.
तुमचा MongoDB data आणण्यासाठी `files/mongo2tg.py`, app मधून वापरण्यासाठी `files/tgmongo.py`. **पूर्ण setup: [DATABASE.md](DATABASE.md)**

## 🎬 Video / download स्थिरता (env, सगळे optional)
| Key | Default | अर्थ |
|---|---|---|
| `TG_MAX_TRANSMISSIONS` | `8` | एकाच वेळी किती Telegram file transfers (pyrogram default 1 होतं → video अडकत होता) |
| `STREAM_STALL_SECONDS` | `25` (Backup Browser) / `30` (`/app`) | Telegram कडून इतके सेकंद data आला नाही तर stream त्याच byte वरून पुन्हा उघडतो |
| `DL_STALL_SECONDS` | `60` | `/app` server-download मध्ये एक तुकडा इतका वेळ अडकला तर पुन्हा प्रयत्न |
| `BG_CACHE_FILL_LIMIT` | `2` | एकाच वेळी background cache fills |

`/download` आता फाइल आधी server वर पूर्ण उतरवत नाही — लगेच Telegram मधून stream करतो (Range + ETag) आणि background मध्ये cache भरतो; cache पूर्ण झाली की बाकी users ना disk वरून जाते, म्हणून browser बंद करून
पुन्हा उघडल्यावर **Resume** त्याच byte पासून पुढे चालतो.

## 🛠 Group / Channel Manage Center (`tgmanage.py` + `tgmanage_ui.py`)
Telegram accounts UI (`/app`) → कोणतंही group/channel उघडा → Info (ⓘ) → **⚙ Manage** (owner/admin ला दिसतो; admin ला फक्त त्याच्या rights चे options चालतात).

| Section | काय करता येतं |
|---|---|
| ✏️ Name, description & photo | title / description बदला, photo बदला / काढा |
| 🔗 Chat type | **Private ↔ Public** (@username, live availability check), invite link copy |
| 🔒 Privacy & protection | **Restrict saving content** (forward / save बंद), Approve new members, Join-to-send, Hide members, Hide history, Anti-spam, Signatures, Slow mode, Auto-delete timer, Reactions, Discussion group link/unlink |
| 🧩 Default permissions | Telegram चे सगळे toggles (text, photos, videos, music, files, voice, stickers, GIF, links, polls, inline bots, add members, pin, change info, topics) |
| 👥 Members & admins | filters (All / Admins / Recent / Bots / Restricted / Banned) + search + Load more; per-user: promote/edit admin (granular rights + custom title), restrict / mute (वेळ ठरवून), remove (परत join होऊ शकतो), ban (+ सगळे messages delete), unban; **➕ Add members** (list किंवा contacts मधून), **☑ multi-select** bulk remove/ban/unban, **🧹 Remove deleted accounts** |
| 🙋 Join requests | approve / reject, approve all / reject all |
| 📨 Invite links | title, usage limit, expiry, request-approval, edit, revoke, delete, revoked list |
| 📜 Recent actions | admin log (48 तास), filters + search |
| 💬 Topics | enable/disable, create, close, pin, delete |
| ⚠️ Danger zone | Convert to supergroup, Unpin all, Leave, Delete (नाव टाइप करून confirm) |

New Group / Channel dialog मध्येच: public/private + username, protected content, join approval, topics, auto-delete, आणि सुरुवातीचे members.

**RAM / Flood:** members/requests/log फक्त 50-50 च्या pages मध्ये येतात, server वर साठवले जात नाहीत; overview cache 64 × 20 s; bulk काम background job (काउंटर + शेवटचे 50 errors, max 3 एकाच वेळी, 20 finished jobs); प्रत्येक account साठी एकावेळी फक्त 3 requests; `FLOOD_WAIT` आला की त्या request-type साठी Telegram ला पुन्हा request जात नाही (UI वर अचूक countdown), jobs flood संपेपर्यंत थांबून पुढे चालू राहतात; `PEER_FLOOD` आला तर job थांबतो.

API: `/app/api/mg/*` (तेच login gate). Tests: `python -m unittest tests.test_tgmanage`.

### 🔗 Telegram links UI मध्येच उघडतात
Message मधली / bio-caption मधली / preview card किंवा bot button मधली कोणतीही Telegram link (`t.me/+invite`, `t.me/joinchat/…`, `t.me/username`, `t.me/channel/123`, `t.me/c/ID/123`, `t.me/bot?start=x`, `tg://join`, `tg://resolve`, `tg://privatepost`, `tg://user`) आता external browser / device Telegram app मध्ये न जाता **याच UI मध्ये** उघडते:
invite link → preview card (नाव, members, description) + **Join / Request to join**; आधीच member असाल तर थेट chat; message link → chat उघडून त्या message वर jump; bot `?start=` → composer मध्ये `/start x`. Sticker packs, proxy, share सारख्या लिंक्स (UI मध्ये support नाही) फक्त त्याच वेळी बाहेर उघडतात. Ctrl/Cmd/मधला click केला तर normal browser behaviour. Endpoint: `POST /app/api/tglink`.

## ⌨️ Composer & chat-list extras (`tgextra.py` + `tgextra_ui.py`)
- **`/` command menu:** bot chat किंवा group मध्ये `/` टाइप केलं की commands ची list (description सह) येते; ↑/↓, Tab/Enter किंवा click. Private bot मध्ये tap केलं की command लगेच send होते, group मध्ये composer मध्ये insert होते (एकापेक्षा जास्त bots असतील तर `/cmd@bot`). Composer च्या डाव्या बाजूला **☰ Menu** (bot) / **/** (group) बटण.
- **@mention:** group मध्ये `@` टाइप केलं की members ची suggestion list (@username असलेल्या).
- **Inline bots:** `@gif_bot cats` (कोणताही `…bot`) टाइप करा → results list (text rows, thumbnails नाहीत = कमी RAM) → click करून send.
- **Chat list menu (right-click / long-press):** Pin, **Mute (1 h / 8 h / 2 days / 1 week / forever)**, Mark as read / **unread**, **Add to folder**, Archive, Block, **Clear history** (सर्वांसाठी पर्यायासह), **Report**, Delete / Leave.
- **Join bar:** link/search मधून उघडलेला public group/channel ज्यात तुम्ही नाही — तिथे composer ऐवजी **Join** बटण.
API: `/app/api/x/*`. Tests: `python -m unittest tests.test_tgextra`.
