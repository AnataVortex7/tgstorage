"""
tgmanage.py — Telegram group / channel MANAGEMENT engine (mixin for tgweb.Manager) + its HTTP routes.

Real-Telegram admin features: public/private + username, protected content (disable saving/forwarding),
join-to-send, join requests (approve/reject/approve-all), anti-spam, hidden members, hidden history, signatures,
auto-delete timer, reactions, default permissions (every toggle of the official client), per-user restrict / mute /
ban / unban / kick (+delete all messages), granular admin rights + custom title, members list with filters
(admins / bots / restricted / banned), invite links (title, limit, expiry, request-approval, edit, revoke, delete),
recent actions (admin log), discussion-group linking, topics pin, convert group -> supergroup, leave / delete,
bulk add / remove / clean-deleted-accounts as BACKGROUND JOBS.

Design goals (RAM + flood safe):
  * Nothing big is cached: members/requests/log are fetched page by page (50 rows) and never kept on the server.
  * Overview cache: max 64 small dicts, 20 s TTL.  Finished jobs: max 20, max 2 h, only counters + last 50 errors.
  * Max 3 concurrent management requests per account (semaphore) -> no self-inflicted flood.
  * FLOOD_WAIT: remembered per (account, request-type); while it is active we fail locally with the exact remaining
    time instead of hitting Telegram again (hitting during a flood only makes it longer).  Background jobs sleep the
    flood out and continue, and show the countdown in the UI.  PEER_FLOOD stops a job at once (Telegram limit).
"""
import asyncio, re, time, random, collections
from datetime import datetime, timezone, timedelta

try:
    from telethon import functions, types, utils
except Exception:                                    # pragma: no cover
    functions = types = utils = None


class ApiError(Exception):
    def __init__(self, msg, code=400, retry_after=0):
        super().__init__(msg)
        self.code = code
        self.retry_after = int(retry_after or 0)


# ───────────────────────── helpers ─────────────────────────
ADMIN_KEYS = ('change_info', 'post_messages', 'edit_messages', 'delete_messages', 'ban_users', 'invite_users',
              'pin_messages', 'manage_call', 'add_admins', 'anonymous', 'manage_topics')
PERM_KEYS = ('send_messages', 'send_media', 'send_photos', 'send_videos', 'send_audios', 'send_docs', 'send_voices',
             'send_roundvideos', 'send_stickers', 'send_gifs', 'send_inline', 'embed_links', 'send_polls',
             'invite_users', 'pin_messages', 'change_info', 'manage_topics')
TTL_OK = (0, 86400, 604800, 2678400)
JOB_KINDS = ('add', 'kick', 'ban', 'unban', 'clean_deleted', 'approve', 'reject')
USERNAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$')
MAX_JOB_ITEMS = 5000
MAX_JOBS_PER_ACC = 3

LOG_FILTERS = {
    'all': None, 'members': dict(join=True, leave=True), 'invites': dict(invite=True),
    'bans': dict(ban=True, unban=True, kick=True, unkick=True), 'admins': dict(promote=True, demote=True),
    'info': dict(info=True, settings=True), 'pins': dict(pinned=True), 'edits': dict(edit=True),
    'deletes': dict(delete=True), 'topics': dict(forums=True), 'links': dict(invites=True),
}

_FRIENDLY = {
    'ChatAdminRequiredError': "You are not an admin with the required right for this action",
    'ChatAdminInviteRequiredError': "You need the 'invite users' admin right",
    'RightForbiddenError': "Your admin rights are not enough for this action",
    'UserAdminInvalidError': "You can't change this user (owner, or promoted by another admin)",
    'UserCreatorError': "This user is the owner of the chat",
    'UsernameOccupiedError': "This username is already taken",
    'UsernameInvalidError': "Invalid username (5-32 chars, letters/digits/_, must start with a letter)",
    'UsernameNotModifiedError': "Username is already set to this",
    'ChannelsAdminPublicTooMuchError': "You already own too many public chats — make one private first",
    'UserPrivacyRestrictedError': "User's privacy settings do not allow adding him to groups",
    'UserNotMutualContactError': "User is not a mutual contact (can't be added)",
    'UserAlreadyParticipantError': "Already a member",
    'UserBannedInChannelError': "You are banned from sending messages in supergroups/channels",
    'UserChannelsTooMuchError': "That user is already in too many channels/groups",
    'UsersTooMuchError': "This group has reached the maximum number of members",
    'BotGroupsBlockedError': "This bot can't be added to groups",
    'UserNotParticipantError': "User is not a member of this chat",
    'UserIdInvalidError': "User not found (open a chat with him first or use @username)",
    'InputUserDeactivatedError': "That account is deleted",
    'AdminsTooMuchError': "Too many admins in this chat",
    'AdminRankInvalidError': "Invalid custom title (max 16 chars, no emoji)",
    'ChannelPrivateError': "Chat is private or you were removed from it",
    'ChatNotModifiedError': "Nothing changed",
    'ChatAboutTooLongError': "Description is too long",
    'ChatTitleEmptyError': "Title can't be empty",
    'ChannelsTooMuchError': "You have joined/created too many groups & channels",
    'ChannelsAdminLocatedTooMuchError': "Too many location-based groups",
    'PasswordHashInvalidError': "Wrong 2-step verification password",
    'HideRequesterMissingError': "That join request no longer exists",
    'InviteHashExpiredError': "This invite link has expired",
    'InviteRequestSentError': "Join request sent — waiting for admin approval",
    'LinkNotModifiedError': "Nothing changed",
    'UsageLimitInvalidError': "Invalid usage limit (1-99999). Can't be combined with request approval",
    'ExpireDateInvalidError': "Invalid expiry date",
    'ParticipantsTooFewError': "Not enough members for this action",
    'ChatRestrictedError': "This chat is restricted by Telegram",
    'ChatWriteForbiddenError': "You can't do this in this chat",
    'BroadcastForbiddenError': "Not available in channels",
    'MegagroupRequiredError': "Works only in supergroups — convert this group first",
    'BroadcastRequiredError': "Works only in channels",
    'ChatIdInvalidError': "Chat not found",
    'PeerIdInvalidError': "Chat/user not found",
    'ChannelInvalidError': "Chat not found (open it once from the chat list)",
    'MsgIdInvalidError': "Message not found",
    'BotsTooMuchError': "Too many bots in this group",
    'ChannelTooLargeError': "Group is too large for this action",
    'ForumEnabledError': "Not allowed while Topics are enabled",
    'ChatLinkExistsError': "This chat is already linked to another one",
    'BroadcastIdInvalidError': "Invalid channel",
    'MegagroupIdInvalidError': "Invalid group",
    'MegagroupPrehistoryHiddenError': "Can't link: group history is hidden for new members",
    'PasswordTooFreshError': "Password was changed too recently — try again later",
    'SessionTooFreshError': "This login session is too new for the action — try after 24 h",
}
_NOT_MODIFIED = {'ChatNotModifiedError', 'ChatAboutNotModifiedError', 'UsernameNotModifiedError', 'LinkNotModifiedError',
                 'ChannelNotModifiedError'}


def fmt_secs(s):
    s = int(s)
    if s >= 3600:
        return f'{s // 3600} h {s % 3600 // 60} min'
    if s >= 60:
        return f'{s // 60} min {s % 60} s'
    return f'{s} s'


def to_api_error(e):
    """Telethon / asyncio exception -> ApiError (with retry_after for flood waits)."""
    if isinstance(e, ApiError):
        return e
    name = type(e).__name__
    sec = int(getattr(e, 'seconds', 0) or 0)
    if name in ('FloodWaitError', 'FloodPremiumWaitError', 'SlowModeWaitError') and sec:
        return ApiError(f'Telegram flood limit — wait {fmt_secs(sec)} and try again', 429, sec)
    if name == 'PeerFloodError':
        return ApiError('Telegram has temporarily limited this account from adding/contacting new users '
                        '(PEER_FLOOD). Wait a few hours and try again', 429, 3600)
    if name in _FRIENDLY:
        return ApiError(_FRIENDLY[name], 400)
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return ApiError('Telegram did not answer in time — try again', 504)
    if isinstance(e, ValueError) and 'Cannot find any entity' in str(e):
        return ApiError('User/chat not found (use @username or open him once)', 404)
    return ApiError(f'{name}: {e}'[:170])


def is_not_modified(e):
    return type(e).__name__ in _NOT_MODIFIED


def is_chan(chat):
    """Supergroups / channels have peer ids  <= -1000000000000 (basic groups are small negative numbers)."""
    return int(chat) <= -1000000000000


def _ep(d):
    if d is None:
        return 0
    try:
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except Exception:
        return 0


def _nm(u):
    if u is None:
        return ''
    if getattr(u, 'deleted', False):
        return 'Deleted account'
    t = getattr(u, 'title', None)
    if t:
        return str(t)
    return ' '.join(str(x) for x in (getattr(u, 'first_name', None), getattr(u, 'last_name', None)) if x) \
        or str(getattr(u, 'username', '') or '') or f'user {getattr(u, "id", "")}'


_SEEN = {'UserStatusRecently': 'last seen recently', 'UserStatusLastWeek': 'last seen within a week',
         'UserStatusLastMonth': 'last seen within a month'}


def _seen(u):
    st = getattr(u, 'status', None)
    n = type(st).__name__
    if n == 'UserStatusOnline':
        return 'online'
    if n == 'UserStatusOffline':
        w = getattr(st, 'was_online', None)
        return 'last seen ' + (w.strftime('%d %b %H:%M') if w else 'recently')
    return _SEEN.get(n, '')


def _rd(r, keys):
    return {k: bool(getattr(r, k, False)) for k in keys} if r is not None else None


def _until(seconds):
    """seconds from now -> datetime for Telegram 'until_date'; 0/None = forever."""
    seconds = int(seconds or 0)
    return datetime.now(timezone.utc) + timedelta(seconds=seconds) if seconds > 0 else None


def _banned_rights(allowed, until=None, view=False):
    kw = {k: (not bool(allowed.get(k, True))) for k in PERM_KEYS}
    return types.ChatBannedRights(until_date=until, view_messages=bool(view), **kw)


def _clean_uids(v, cap=MAX_JOB_ITEMS):
    if not isinstance(v, list) or not v or len(v) > cap:
        raise ApiError(f'Select 1 – {cap} users')
    out = []
    for x in v:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            raise ApiError('Invalid user id')
    return out


def _clip(s, n):
    s = str(s or '').replace('\n', ' ')
    return s if len(s) <= n else s[:n - 1] + '…'


# ───────────────────────── admin-log text ─────────────────────────
def _pu(p):
    if p is None:
        return None
    uid = getattr(p, 'user_id', None)
    if uid is None:
        peer = getattr(p, 'peer', None)
        uid = getattr(peer, 'user_id', None) or getattr(peer, 'channel_id', None)
    return uid


def _log_text(a, um):
    n = type(a).__name__.replace('ChannelAdminLogEventAction', '')
    g = lambda k: getattr(a, k, None)
    nm = lambda uid: um.get(uid) or (f'user {uid}' if uid else 'someone')
    onoff = lambda v: 'enabled' if v else 'disabled'
    if n == 'ParticipantJoin':
        return 'joined', 'join'
    if n == 'ParticipantLeave':
        return 'left the chat', 'leave'
    if n == 'ParticipantJoinByInvite':
        return 'joined via invite link', 'join'
    if n == 'ParticipantJoinByRequest':
        return f'join request approved ({nm(getattr(a, "approved_by", None))})', 'join'
    if n == 'ParticipantInvite':
        return f'invited {nm(_pu(g("participant")))}', 'invite'
    if n == 'ParticipantToggleBan':
        new, prev = g('new_participant'), g('prev_participant')
        who = nm(_pu(new))
        if type(new).__name__ == 'ChannelParticipantBanned':
            br = getattr(new, 'banned_rights', None)
            return (f'banned {who}' if getattr(br, 'view_messages', False) else f'restricted {who}'), 'ban'
        return f'unbanned / unrestricted {who}', 'unban'
    if n == 'ParticipantToggleAdmin':
        new = g('new_participant')
        who = nm(_pu(new))
        if type(new).__name__ in ('ChannelParticipantAdmin', 'ChannelParticipantCreator'):
            rk = getattr(new, 'rank', '') or ''
            return f'promoted {who} to admin' + (f' ({rk})' if rk else ''), 'admin'
        return f'removed {who} from admins', 'admin'
    if n == 'ParticipantEditRank':
        return f'changed custom title of {nm(getattr(a, "user_id", None))} to “{_clip(g("new_rank"), 20)}”', 'admin'
    if n == 'ChangeTitle':
        return f'renamed “{_clip(g("prev_value"), 30)}” → “{_clip(g("new_value"), 30)}”', 'info'
    if n == 'ChangeAbout':
        return 'changed the description', 'info'
    if n == 'ChangeUsername':
        return f'username: @{g("prev_value") or "—"} → @{g("new_value") or "—"}', 'info'
    if n == 'ChangePhoto':
        return 'changed the chat photo', 'info'
    if n == 'ToggleNoForwards':
        return f'protected content (no saving/forwarding) {onoff(g("new_value"))}', 'settings'
    if n == 'ToggleSignatures':
        return f'signatures {onoff(g("new_value"))}', 'settings'
    if n == 'ToggleSlowMode':
        s = int(g('new_value') or 0)
        return ('slow mode off' if not s else f'slow mode {fmt_secs(s)}'), 'settings'
    if n == 'TogglePreHistoryHidden':
        return f'history for new members {"hidden" if g("new_value") else "visible"}', 'settings'
    if n == 'ToggleInvites':
        return f'members can invite: {onoff(g("new_value"))}', 'settings'
    if n == 'ToggleAntiSpam':
        return f'anti-spam {onoff(g("new_value"))}', 'settings'
    if n == 'ToggleForum':
        return f'topics {onoff(g("new_value"))}', 'settings'
    if n == 'ChangeHistoryTTL':
        s = int(g('new_value') or 0)
        return ('auto-delete off' if not s else f'auto-delete {fmt_secs(s)}'), 'settings'
    if n == 'ChangeLinkedChat':
        return 'changed the linked discussion chat', 'settings'
    if n == 'DefaultBannedRights':
        return 'changed default member permissions', 'settings'
    if n == 'ChangeAvailableReactions':
        return 'changed allowed reactions', 'settings'
    if n == 'DeleteMessage':
        m = g('message')
        return f'deleted a message by {nm(getattr(getattr(m, "from_id", None), "user_id", None))}: “{_clip(getattr(m, "message", ""), 60)}”', 'delete'
    if n == 'EditMessage':
        m = g('new_message')
        return f'edited a message: “{_clip(getattr(m, "message", ""), 60)}”', 'edit'
    if n == 'UpdatePinned':
        m = g('message')
        return f'pinned/unpinned: “{_clip(getattr(m, "message", ""), 50)}”', 'pin'
    if n == 'CreateTopic':
        return f'created topic “{_clip(getattr(g("topic"), "title", ""), 40)}”', 'topic'
    if n == 'DeleteTopic':
        return f'deleted topic “{_clip(getattr(g("topic"), "title", ""), 40)}”', 'topic'
    if n == 'EditTopic':
        return f'edited topic “{_clip(getattr(g("new_topic"), "title", ""), 40)}”', 'topic'
    if n == 'PinTopic':
        return 'pinned/unpinned a topic', 'topic'
    if n.startswith('ExportedInvite'):
        inv = g('invite') or g('new_invite')
        return f'{n.replace("ExportedInvite", "").lower()} invite link {_clip(getattr(inv, "link", ""), 40)}', 'link'
    if n in ('StartGroupCall', 'DiscardGroupCall'):
        return 'started a voice chat' if n == 'StartGroupCall' else 'ended the voice chat', 'call'
    return re.sub(r'(?<!^)(?=[A-Z])', ' ', n).lower(), 'other'


# ───────────────────────── Telegram link parser (t.me / tg://) ─────────────────────────
_TME = re.compile(r'^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)/(.*)$', re.I)
_TG_RESERVED = {'addstickers', 'addemoji', 'addtheme', 'addlist', 'setlanguage', 'share', 'proxy', 'socks', 'boost', 'giftcode',
                'invoice', 'm', 'bg', 'login', 'confirmphone', 'contact', 'iv', 'web', 'k', 'a', 'z', 'auth', 'nft', 'giftcode'}
_HASH_RE = re.compile(r'^[\w-]{6,64}$')
_UN_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{3,31}$')


def _num(v):
    try:
        n = int(v)
        return n if 0 < n < 2 ** 40 else 0
    except (TypeError, ValueError):
        return 0


def parse_tg_link(url):
    """Any Telegram link -> {'type': invite|peer|external, …}. Pure function (no network)."""
    from urllib.parse import parse_qs
    u = str(url or '').strip()[:600]
    ext = {'type': 'external', 'url': u if re.match(r'^https?://', u, re.I) else ''}
    m = re.match(r'^tg://([A-Za-z_]+)/?\??(.*)$', u, re.I)
    if m:
        host, qs = m.group(1).lower(), parse_qs(m.group(2).split('#')[0])
        q = lambda k: (qs.get(k) or [''])[0]
        if host == 'join' and _HASH_RE.match(q('invite')):
            return {'type': 'invite', 'hash': q('invite')}
        if host == 'resolve':
            if q('phone'):
                return {'type': 'peer', 'phone': re.sub(r'\D', '', q('phone')), 'post': _num(q('post')), 'topic': _num(q('thread')), 'start': ''}
            if _UN_RE.match(q('domain')):
                return {'type': 'peer', 'username': q('domain'), 'post': _num(q('post')), 'topic': _num(q('thread')),
                        'start': (q('start') or '')[:64]}
        if host == 'privatepost' and _num(q('channel')):
            return {'type': 'peer', 'channel_id': _num(q('channel')), 'post': _num(q('post')), 'topic': _num(q('thread')), 'start': ''}
        if host == 'user' and _num(q('id')):
            return {'type': 'peer', 'user_id': _num(q('id')), 'post': 0, 'topic': 0, 'start': ''}
        return ext
    m = _TME.match(u)
    if not m:
        return ext
    path, _, query = m.group(1).split('#')[0].partition('?')
    qs = parse_qs(query)
    parts = [x for x in path.split('/') if x]
    if not parts:
        return ext
    first = parts[0]
    if first.startswith('+'):
        hh = first[1:]
        if hh.isdigit() and len(hh) >= 5:
            return {'type': 'peer', 'phone': hh, 'post': 0, 'topic': 0, 'start': ''}
        return {'type': 'invite', 'hash': hh} if _HASH_RE.match(hh) else ext
    if first.lower() == 'joinchat' and len(parts) > 1:
        return {'type': 'invite', 'hash': parts[1]} if _HASH_RE.match(parts[1]) else ext
    if first.lower() == 's' and len(parts) > 1:                 # t.me/s/<channel>/<id> (web preview form)
        parts = parts[1:]
        first = parts[0]
    nums = [_num(x) for x in parts[2:]] if first == 'c' else [_num(x) for x in parts[1:]]
    nums = [n for n in nums if n][:2]
    topic, post = (nums[0], nums[1]) if len(nums) == 2 else (0, nums[0] if nums else 0)
    start = ((qs.get('start') or qs.get('startgroup') or [''])[0])[:64]
    if first == 'c':
        return {'type': 'peer', 'channel_id': _num(parts[1]) if len(parts) > 1 else 0, 'post': post, 'topic': topic, 'start': ''} \
            if len(parts) > 1 and _num(parts[1]) else ext
    if first.lower() in _TG_RESERVED or not _UN_RE.match(first):
        return ext
    return {'type': 'peer', 'username': first, 'post': post, 'topic': topic, 'start': start}


# ───────────────────────── the mixin ─────────────────────────
class ManageMixin:
    # ----- lazily created state (so Manager.__init__ needs no change)
    def _mg(self):
        s = self.__dict__.get('_mgs')
        if s is None:
            s = self._mgs = {'sem': {}, 'flood': {}, 'full': collections.OrderedDict(), 'jobs': collections.OrderedDict()}
        return s

    # ----- request plumbing ------------------------------------------------------------------
    async def _call(self, aid, req, wait=4):
        """Raw call: per-account concurrency cap, per-call flood threshold. Raises raw Telethon errors."""
        cl = self._cl(aid)
        st = self._mg()
        sem = st['sem'].get(aid)
        if sem is None:
            sem = st['sem'][aid] = asyncio.Semaphore(3)
        async with sem:
            return await cl(req, flood_sleep_threshold=wait)

    async def _rq(self, aid, req, wait=4, idem=True):
        """Interactive call: fail-fast on active flood, friendly errors, 'not modified' == success (returns None)."""
        st = self._mg()
        key = (aid, type(req).__name__)
        until = st['flood'].get(key, 0)
        now = time.time()
        if until > now:
            left = int(until - now) + 1
            raise ApiError(f'Telegram flood limit — wait {fmt_secs(left)} and try again', 429, left)
        try:
            return await self._call(aid, req, wait)
        except Exception as e:
            if idem and is_not_modified(e):
                return None
            sec = int(getattr(e, 'seconds', 0) or 0)
            if type(e).__name__ == 'FloodWaitError' and sec:
                fl = st['flood']
                if len(fl) > 200:
                    for k in [k for k, v in fl.items() if v < now]:
                        fl.pop(k, None)
                fl[key] = now + sec
            raise to_api_error(e)

    async def _peer(self, aid, chat):
        try:
            return await self._cl(aid).get_input_entity(int(chat))
        except ApiError:
            raise
        except Exception as e:
            raise to_api_error(e)

    async def _chan(self, aid, chat):
        if not is_chan(chat):
            raise ApiError('This works only in supergroups / channels — convert this group to a supergroup first '
                           '(Manage → Danger zone)')
        return utils.get_input_channel(await self._peer(aid, chat))

    async def _user(self, aid, uid):
        try:
            return utils.get_input_user(await self._cl(aid).get_input_entity(int(uid)))
        except ApiError:
            raise
        except Exception as e:
            raise to_api_error(e)

    def _forget(self, aid, chat, dialogs=False):
        self._mg()['full'].pop((aid, int(chat)), None)
        if dialogs:
            try:
                self.cache.clear()
            except Exception:
                pass

    # ----- overview --------------------------------------------------------------------------
    async def m_overview(self, aid, chat, fresh=False):
        chat = int(chat)
        st = self._mg()
        c = st['full'].get((aid, chat))
        if c and not fresh and time.time() - c[0] < 20:
            return c[1]
        chan = is_chan(chat)
        if chan:
            r = await self._rq(aid, functions.channels.GetFullChannelRequest(await self._chan(aid, chat)))
            full = r.full_chat
            ent = next((x for x in r.chats if getattr(x, 'id', None) == full.id and type(x).__name__ == 'Channel'), None)
        else:
            r = await self._rq(aid, functions.messages.GetFullChatRequest(chat_id=-chat))
            full = r.full_chat
            ent = next((x for x in r.chats if getattr(x, 'id', None) == -chat), None)
        if ent is None:
            raise ApiError('Chat not found', 404)
        creator = bool(getattr(ent, 'creator', False))
        ar = getattr(ent, 'admin_rights', None)
        uname = getattr(ent, 'username', '') or ''
        if not uname:
            for u in (getattr(ent, 'usernames', None) or []):
                if getattr(u, 'active', False) and getattr(u, 'editable', False):
                    uname = u.username
                    break
        reactions = {'mode': 'unset', 'emojis': []}
        av = getattr(full, 'available_reactions', None)
        if av is not None:
            n = type(av).__name__
            reactions['mode'] = 'all' if n == 'ChatReactionsAll' else ('none' if n == 'ChatReactionsNone' else 'some')
            reactions['emojis'] = [x.emoticon for x in (getattr(av, 'reactions', None) or []) if hasattr(x, 'emoticon')][:40]
        linked = None
        lid = getattr(full, 'linked_chat_id', None)
        if lid:
            lc = next((x for x in r.chats if getattr(x, 'id', None) == lid), None)
            linked = {'id': utils.get_peer_id(types.PeerChannel(lid)), 'name': _nm(lc) or 'linked chat',
                      'broadcast': bool(getattr(lc, 'broadcast', False))}
        dbr = getattr(ent, 'default_banned_rights', None)
        parts = getattr(full, 'participants', None)
        members = getattr(full, 'participants_count', None)
        if members is None:
            members = len(getattr(parts, 'participants', []) or [])
        inv = getattr(full, 'exported_invite', None)
        d = {
            'id': chat, 'basic': not chan, 'title': _nm(ent), 'about': getattr(full, 'about', '') or '',
            'kind': 'channel' if getattr(ent, 'broadcast', False) else ('supergroup' if chan else 'group'),
            'username': uname, 'public': bool(uname), 'link': getattr(inv, 'link', '') or '',
            'members': int(members or 0), 'admins': int(getattr(full, 'admins_count', 0) or 0),
            'restricted': int(getattr(full, 'banned_count', 0) or 0), 'removed': int(getattr(full, 'kicked_count', 0) or 0),
            'online': int(getattr(full, 'online_count', 0) or 0), 'requests': int(getattr(full, 'requests_pending', 0) or 0),
            'noforwards': bool(getattr(ent, 'noforwards', False)), 'join_to_send': bool(getattr(ent, 'join_to_send', False)),
            'join_request': bool(getattr(ent, 'join_request', False)), 'signatures': bool(getattr(ent, 'signatures', False)),
            'signature_profiles': bool(getattr(ent, 'signature_profiles', False)),
            'hidden_members': bool(getattr(full, 'participants_hidden', False)),
            'antispam': bool(getattr(full, 'antispam', False)), 'history_hidden': bool(getattr(full, 'hidden_prehistory', False)),
            'forum': bool(getattr(ent, 'forum', False)), 'slowmode': int(getattr(full, 'slowmode_seconds', 0) or 0),
            'ttl': int(getattr(full, 'ttl_period', 0) or 0), 'reactions': reactions, 'linked': linked,
            'perms': {k: not bool(getattr(dbr, k, False)) for k in PERM_KEYS} if dbr is not None else {k: True for k in PERM_KEYS},
            'can_set_username': bool(getattr(full, 'can_set_username', creator)),
            'can_view_members': bool(getattr(full, 'can_view_participants', True)),
            'can_delete': bool(getattr(full, 'can_delete_channel', creator)),
            'my': {'creator': creator, 'rights': ({k: True for k in ADMIN_KEYS} if creator else _rd(ar, ADMIN_KEYS))},
        }
        od = st['full']
        od[(aid, chat)] = (time.time(), d)
        while len(od) > 64:
            od.popitem(last=False)
        return d

    # ----- simple flags / settings -----------------------------------------------------------
    async def m_flag(self, aid, chat, key, value):
        chat, value = int(chat), bool(value)
        fx = functions
        if key == 'noforwards':
            req = fx.messages.ToggleNoForwardsRequest(await self._peer(aid, chat), value)
        elif not is_chan(chat):
            raise ApiError('This setting needs a supergroup — convert this group first (Manage → Danger zone)')
        else:
            ch = await self._chan(aid, chat)
            if key == 'join_to_send':
                req = fx.channels.ToggleJoinToSendRequest(ch, value)
            elif key == 'join_request':
                req = fx.channels.ToggleJoinRequestRequest(ch, value)
            elif key == 'signatures':
                req = fx.channels.ToggleSignaturesRequest(ch, signatures_enabled=value)
            elif key == 'signature_profiles':
                req = fx.channels.ToggleSignaturesRequest(ch, signatures_enabled=True, profiles_enabled=value)
            elif key == 'hidden_members':
                req = fx.channels.ToggleParticipantsHiddenRequest(ch, value)
            elif key == 'antispam':
                req = fx.channels.ToggleAntiSpamRequest(ch, value)
            elif key == 'history_hidden':
                req = fx.channels.TogglePreHistoryHiddenRequest(ch, value)
            else:
                raise ApiError('Unknown setting')
        await self._rq(aid, req)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    async def m_username_check(self, aid, chat, username):
        username = (username or '').strip().lstrip('@')
        if not USERNAME_RE.match(username):
            return {'ok': False, 'msg': 'Invalid: 5–32 characters, letters / digits / _, start with a letter'}
        try:
            ok = await self._call(aid, functions.channels.CheckUsernameRequest(await self._chan(aid, chat), username))
        except Exception as e:
            ae = to_api_error(e)
            return {'ok': False, 'msg': str(ae)}
        return {'ok': bool(ok), 'msg': 'Available' if ok else 'This username is taken'}

    async def m_username(self, aid, chat, username):
        chat = int(chat)
        username = (username or '').strip().lstrip('@')
        if username and not USERNAME_RE.match(username):
            raise ApiError('Invalid username (5–32 chars, letters/digits/_, start with a letter)')
        await self._rq(aid, functions.channels.UpdateUsernameRequest(await self._chan(aid, chat), username))
        self._forget(aid, chat, dialogs=True)
        return {'ok': True, 'username': username, 'link': f'https://t.me/{username}' if username else ''}

    async def m_ttl(self, aid, chat, period):
        period = int(period or 0)
        if period not in TTL_OK:
            raise ApiError('Invalid timer')
        await self._rq(aid, functions.messages.SetHistoryTTLRequest(await self._peer(aid, chat), period))
        self._forget(aid, chat)
        return {'ok': True}

    async def m_reactions(self, aid, chat, mode, emojis):
        if mode == 'all':
            av = types.ChatReactionsAll()
        elif mode == 'none':
            av = types.ChatReactionsNone()
        elif mode == 'some':
            em = [str(e)[:8] for e in (emojis or [])][:40]
            if not em:
                raise ApiError('Choose at least one reaction')
            av = types.ChatReactionsSome([types.ReactionEmoji(e) for e in em])
        else:
            raise ApiError('Invalid mode')
        await self._rq(aid, functions.messages.SetChatAvailableReactionsRequest(await self._peer(aid, chat), av))
        self._forget(aid, chat)
        return {'ok': True}

    async def m_perms(self, aid, chat, perms):
        if not isinstance(perms, dict):
            raise ApiError('Invalid permissions')
        await self._rq(aid, functions.messages.EditChatDefaultBannedRightsRequest(
            await self._peer(aid, chat), _banned_rights(perms)))
        self._forget(aid, chat)
        return {'ok': True}

    async def m_photo_delete(self, aid, chat):
        chat = int(chat)
        if is_chan(chat):
            req = functions.channels.EditPhotoRequest(await self._chan(aid, chat), types.InputChatPhotoEmpty())
        else:
            req = functions.messages.EditChatPhotoRequest(-chat, types.InputChatPhotoEmpty())
        await self._rq(aid, req)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    async def m_unpin_all(self, aid, chat):
        await self._rq(aid, functions.messages.UnpinAllMessagesRequest(await self._peer(aid, chat)))
        return {'ok': True}

    async def m_extra(self, aid, chat, action, value=None):
        """Less common channel / supergroup tools (Manage -> More tools)."""
        chat = int(chat)
        if not is_chan(chat):
            raise ApiError('This needs a supergroup or channel — convert the group first (Manage → Danger zone)')
        ch, fx = await self._chan(aid, chat), functions
        if action == 'boosts':
            r = await self._rq(aid, fx.premium.GetBoostsStatusRequest(await self._peer(aid, chat)))
            return {'ok': True, 'level': r.level, 'boosts': r.boosts,
                    'next': getattr(r, 'next_level_boosts', None), 'url': r.boost_url}
        if action == 'autotranslate':
            req = fx.channels.ToggleAutotranslationRequest(ch, bool(value))
        elif action == 'stickers':
            name = str(value or '').strip().rstrip('/').split('/')[-1]
            st = types.InputStickerSetShortName(name) if name else types.InputStickerSetEmpty()
            req = fx.channels.SetStickersRequest(ch, st)
        elif action == 'gigagroup':
            req = fx.channels.ConvertToGigagroupRequest(ch)
        elif action == 'clear_history':
            req = fx.channels.DeleteHistoryRequest(ch, max_id=0, for_everyone=True)
        else:
            raise ApiError('Unknown action')
        await self._rq(aid, req)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    async def m_topic_pin(self, aid, chat, topic_id, pinned):
        await self._rq(aid, functions.messages.UpdatePinnedForumTopicRequest(
            await self._peer(aid, chat), int(topic_id), bool(pinned)))
        return {'ok': True}

    # ----- discussion group (comments) -------------------------------------------------------
    async def m_discussion_candidates(self, aid):
        r = await self._rq(aid, functions.channels.GetGroupsForDiscussionRequest())
        return [{'id': utils.get_peer_id(c), 'name': _nm(c)} for c in (getattr(r, 'chats', None) or [])][:50]

    async def m_discussion(self, aid, chat, group):
        chat, group = int(chat), int(group or 0)
        ov = await self.m_overview(aid, chat)
        if ov['kind'] == 'channel':
            bc = await self._chan(aid, chat)
            gr = types.InputChannelEmpty() if not group else await self._chan(aid, group)
        else:                                   # a supergroup can only be UNLINKED from its side
            if group:
                raise ApiError('Open the channel and link this group from there')
            bc, gr = types.InputChannelEmpty(), await self._chan(aid, chat)
        await self._rq(aid, functions.channels.SetDiscussionGroupRequest(bc, gr))
        self._forget(aid, chat)
        if group:
            self._forget(aid, group)
        return {'ok': True}

    # ----- danger zone -----------------------------------------------------------------------
    async def m_migrate(self, aid, chat):
        chat = int(chat)
        if is_chan(chat):
            raise ApiError('Already a supergroup')
        r = await self._rq(aid, functions.messages.MigrateChatRequest(-chat), idem=False)
        new = next((c for c in (getattr(r, 'chats', None) or []) if type(c).__name__ == 'Channel'), None)
        self.cache.clear()
        return {'new_id': utils.get_peer_id(new) if new else 0}

    async def m_leave(self, aid, chat):
        chat = int(chat)
        if is_chan(chat):
            await self._rq(aid, functions.channels.LeaveChannelRequest(await self._chan(aid, chat)))
        else:
            await self._cl(aid).delete_dialog(chat)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    async def m_delete(self, aid, chat):
        chat = int(chat)
        if is_chan(chat):
            await self._rq(aid, functions.channels.DeleteChannelRequest(await self._chan(aid, chat)), idem=False)
        else:
            await self._rq(aid, functions.messages.DeleteChatRequest(-chat), idem=False)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    # ----- members ---------------------------------------------------------------------------
    def _ser_part(self, p, users, basic_chat=False):
        t = type(p).__name__
        uid = _pu(p)
        u = users.get(uid)
        role = 'member'
        rights = until = None
        rank = getattr(p, 'rank', '') or ''
        if t in ('ChannelParticipantCreator', 'ChatParticipantCreator'):
            role = 'creator'
        elif t in ('ChannelParticipantAdmin', 'ChatParticipantAdmin'):
            role = 'admin'
            rights = _rd(getattr(p, 'admin_rights', None), ADMIN_KEYS)
        elif t == 'ChannelParticipantBanned':
            br = getattr(p, 'banned_rights', None)
            role = 'banned' if getattr(br, 'view_messages', False) else 'restricted'
            until = _ep(getattr(br, 'until_date', None))
            rights = {k: not bool(getattr(br, k, False)) for k in PERM_KEYS}
        return {'id': uid, 'name': _nm(u) if u else f'user {uid}', 'username': getattr(u, 'username', '') or '',
                'bot': bool(getattr(u, 'bot', False)), 'deleted': bool(getattr(u, 'deleted', False)),
                'premium': bool(getattr(u, 'premium', False)), 'status': _seen(u) if u else '', 'role': role, 'rank': rank,
                'joined': _ep(getattr(p, 'date', None)), 'can_edit': bool(getattr(p, 'can_edit', False)),
                'self': bool(getattr(p, 'is_self', False)) or t == 'ChannelParticipantSelf', 'rights': rights, 'until': until}

    async def m_members(self, aid, chat, flt='all', q='', offset=0, limit=50):
        chat, offset = int(chat), max(0, int(offset or 0))
        limit = max(1, min(100, int(limit or 50)))
        q = (q or '').strip()[:64]
        if is_chan(chat):
            F = types
            flt_obj = {'all': lambda: F.ChannelParticipantsSearch(q), 'recent': lambda: F.ChannelParticipantsRecent(),
                       'admins': lambda: F.ChannelParticipantsAdmins(), 'bots': lambda: F.ChannelParticipantsBots(),
                       'restricted': lambda: F.ChannelParticipantsBanned(q), 'banned': lambda: F.ChannelParticipantsKicked(q),
                       'contacts': lambda: F.ChannelParticipantsContacts(q)}.get(flt)
            if flt_obj is None:
                raise ApiError('Invalid filter')
            r = await self._rq(aid, functions.channels.GetParticipantsRequest(
                await self._chan(aid, chat), flt_obj(), offset, limit, 0))
            if not hasattr(r, 'participants'):
                return {'items': [], 'next': offset, 'more': False, 'total': 0}
            users = {u.id: u for u in r.users}
            for c in r.chats:                                    # banned channels (rare) show up as chats
                users.setdefault(c.id, c)
            items = [self._ser_part(p, users) for p in r.participants]
            return {'items': items, 'next': offset + len(items), 'more': len(items) >= limit, 'total': int(r.count)}
        r = await self._rq(aid, functions.messages.GetFullChatRequest(chat_id=-chat))
        users = {u.id: u for u in r.users}
        allp = [self._ser_part(p, users) for p in (getattr(r.full_chat.participants, 'participants', None) or [])]
        if flt == 'admins':
            allp = [x for x in allp if x['role'] in ('admin', 'creator')]
        elif flt == 'bots':
            allp = [x for x in allp if x['bot']]
        elif flt in ('restricted', 'banned'):
            allp = []
        if q:
            ql = q.lower()
            allp = [x for x in allp if ql in x['name'].lower() or ql in x['username'].lower()]
        page = allp[offset:offset + limit]
        return {'items': page, 'next': offset + len(page), 'more': offset + limit < len(allp), 'total': len(allp)}

    async def _del_history(self, aid, ch, peer):
        for _ in range(12):                                     # Telegram deletes in slices; repeat until offset==0
            r = await self._call(aid, functions.channels.DeleteParticipantHistoryRequest(ch, peer), 4)
            if not getattr(r, 'offset', 0):
                break
            await asyncio.sleep(0.6)

    async def _kick_one(self, aid, chat, uid, ban=False, delete_history=False, wait=4):
        """Remove one user. ban=True keeps him out; ban=False lets him join again. Raw errors propagate (jobs use it)."""
        chat = int(chat)
        user = await self._user(aid, uid)
        if not is_chan(chat):
            await self._call(aid, functions.messages.DeleteChatUserRequest(-chat, user, revoke_history=bool(delete_history)), wait)
            return
        ch = await self._chan(aid, chat)
        peer = types.InputPeerUser(user.user_id, user.access_hash)
        await self._call(aid, functions.channels.EditBannedRequest(ch, peer, types.ChatBannedRights(None, view_messages=True)), wait)
        if delete_history:
            await self._del_history(aid, ch, peer)
        if not ban:
            await asyncio.sleep(0.4)
            await self._call(aid, functions.channels.EditBannedRequest(ch, peer, types.ChatBannedRights(None)), wait)

    async def m_member_kick(self, aid, chat, uid, ban=False, delete_history=False):
        try:
            await self._kick_one(aid, chat, uid, ban, delete_history)
        except Exception as e:
            raise to_api_error(e)
        self._forget(aid, chat)
        return {'ok': True}

    async def m_member_unban(self, aid, chat, uid):
        ch = await self._chan(aid, chat)
        user = await self._user(aid, uid)
        await self._rq(aid, functions.channels.EditBannedRequest(
            ch, types.InputPeerUser(user.user_id, user.access_hash), types.ChatBannedRights(None)))
        self._forget(aid, chat)
        return {'ok': True}

    async def m_member_restrict(self, aid, chat, uid, perms, seconds=0):
        ch = await self._chan(aid, chat)
        user = await self._user(aid, uid)
        if not isinstance(perms, dict):
            raise ApiError('Invalid permissions')
        await self._rq(aid, functions.channels.EditBannedRequest(
            ch, types.InputPeerUser(user.user_id, user.access_hash), _banned_rights(perms, _until(seconds))))
        self._forget(aid, chat)
        return {'ok': True}

    async def m_member_admin(self, aid, chat, uid, rights, rank=''):
        chat = int(chat)
        user = await self._user(aid, uid)
        promote = bool(rights) and any(bool(v) for v in rights.values())
        if not is_chan(chat):
            await self._rq(aid, functions.messages.EditChatAdminRequest(-chat, user, promote), idem=False)
        else:
            if promote:
                ar = types.ChatAdminRights(other=True, **{k: bool(rights.get(k)) for k in ADMIN_KEYS})
            else:
                ar = types.ChatAdminRights()
            await self._rq(aid, functions.channels.EditAdminRequest(
                await self._chan(aid, chat), user, ar, (rank or '').strip()[:16]))
        self._forget(aid, chat)
        return {'ok': True}

    # ----- join requests ---------------------------------------------------------------------
    async def m_requests(self, aid, chat, link='', q='', date=0, uid=0, uhash=0, requested=True, limit=50):
        peer = await self._peer(aid, chat)
        off_user = types.InputUserEmpty() if not uid else types.InputUser(int(uid), int(uhash))
        off_date = datetime.fromtimestamp(int(date), timezone.utc) if date else None
        r = await self._rq(aid, functions.messages.GetChatInviteImportersRequest(
            peer, off_date, off_user, max(1, min(100, int(limit or 50))), requested=bool(requested) or None,
            link=link or None, q=(q or None)))
        users = {u.id: u for u in r.users}
        items = []
        for x in r.importers:
            u = users.get(x.user_id)
            items.append({'id': x.user_id, 'name': _nm(u) if u else f'user {x.user_id}', 'username': getattr(u, 'username', '') or '',
                          'date': _ep(x.date), 'about': _clip(getattr(x, 'about', ''), 140), 'bot': bool(getattr(u, 'bot', False))})
        nxt = None
        if items and len(items) >= limit:
            last = r.importers[-1]
            lu = users.get(last.user_id)
            nxt = {'date': _ep(last.date), 'uid': last.user_id, 'hash': int(getattr(lu, 'access_hash', 0) or 0)}
        return {'items': items, 'next': nxt, 'total': int(r.count)}

    async def m_request_act(self, aid, chat, uid, approve):
        await self._rq(aid, functions.messages.HideChatJoinRequestRequest(
            await self._peer(aid, chat), await self._user(aid, uid), bool(approve)), idem=False)
        self._forget(aid, chat)
        return {'ok': True}

    async def m_request_all(self, aid, chat, approve, link=''):
        await self._rq(aid, functions.messages.HideAllChatJoinRequestsRequest(
            await self._peer(aid, chat), bool(approve), link=link or None), idem=False)
        self._forget(aid, chat)
        return {'ok': True}

    # ----- invite links ----------------------------------------------------------------------
    @staticmethod
    def _ser_inv(i, users):
        a = users.get(getattr(i, 'admin_id', 0))
        return {'link': i.link, 'title': getattr(i, 'title', '') or '', 'usage': int(getattr(i, 'usage', 0) or 0),
                'limit': int(getattr(i, 'usage_limit', 0) or 0), 'requested': int(getattr(i, 'requested', 0) or 0),
                'request_needed': bool(getattr(i, 'request_needed', False)), 'expire': _ep(getattr(i, 'expire_date', None)),
                'revoked': bool(getattr(i, 'revoked', False)), 'permanent': bool(getattr(i, 'permanent', False)),
                'date': _ep(getattr(i, 'date', None)), 'admin': _nm(a) if a else ''}

    async def m_invites(self, aid, chat, revoked=False, offset_date=0, offset_link=''):
        peer = await self._peer(aid, chat)
        me = await self._cl(aid).get_input_entity('me')
        kw = {}
        if offset_date and offset_link:
            kw = {'offset_date': datetime.fromtimestamp(int(offset_date), timezone.utc), 'offset_link': str(offset_link)}
        r = await self._rq(aid, functions.messages.GetExportedChatInvitesRequest(
            peer, me, 30, revoked=bool(revoked) or None, **kw))
        users = {u.id: u for u in r.users}
        items = [self._ser_inv(i, users) for i in r.invites if hasattr(i, 'link')]
        return {'items': items, 'total': int(r.count), 'more': len(items) >= 30}

    async def m_invite_create(self, aid, chat, title='', limit=0, expire_ts=0, request_needed=False):
        kw = {'peer': await self._peer(aid, chat)}
        if title:
            kw['title'] = str(title)[:32]
        if request_needed:
            kw['request_needed'] = True                         # Telegram: can't be combined with a usage limit
        elif limit and int(limit) > 0:
            kw['usage_limit'] = min(99999, int(limit))
        if expire_ts and int(expire_ts) > time.time():
            kw['expire_date'] = datetime.fromtimestamp(int(expire_ts), timezone.utc)
        inv = await self._rq(aid, functions.messages.ExportChatInviteRequest(**kw), idem=False)
        self._forget(aid, chat)
        return {'link': getattr(inv, 'link', '')}

    async def m_invite_edit(self, aid, chat, link, title=None, limit=None, expire_ts=None, request_needed=None, revoke=False):
        kw = {'peer': await self._peer(aid, chat), 'link': str(link)}
        if revoke:
            kw['revoked'] = True
        else:
            if title is not None:
                kw['title'] = str(title)[:32]
            if request_needed is not None:
                kw['request_needed'] = bool(request_needed)
            if limit is not None and not request_needed:
                kw['usage_limit'] = min(99999, max(0, int(limit)))
            if expire_ts is not None:
                kw['expire_date'] = datetime.fromtimestamp(int(expire_ts), timezone.utc) if int(expire_ts) > time.time() \
                    else datetime.fromtimestamp(0, timezone.utc)
        await self._rq(aid, functions.messages.EditExportedChatInviteRequest(**kw))
        return {'ok': True}

    async def m_invite_delete(self, aid, chat, link=''):
        peer = await self._peer(aid, chat)
        if link:
            await self._rq(aid, functions.messages.DeleteExportedChatInviteRequest(peer, str(link)), idem=False)
        else:
            me = await self._cl(aid).get_input_entity('me')
            await self._rq(aid, functions.messages.DeleteRevokedExportedChatInvitesRequest(peer, me), idem=False)
        return {'ok': True}

    # ----- recent actions (admin log) --------------------------------------------------------
    async def m_log(self, aid, chat, q='', flt='all', max_id=0):
        if flt not in LOG_FILTERS:
            raise ApiError('Invalid filter')
        spec = LOG_FILTERS[flt]
        ef = types.ChannelAdminLogEventsFilter(**spec) if spec else None
        r = await self._rq(aid, functions.channels.GetAdminLogRequest(
            await self._chan(aid, chat), (q or '')[:64], int(max_id or 0), 0, 40, events_filter=ef))
        um = {u.id: _nm(u) for u in r.users}
        items = []
        for e in r.events:
            text, cat = _log_text(e.action, um)
            items.append({'id': e.id, 'ts': _ep(e.date), 'who': um.get(e.user_id) or f'user {e.user_id}', 'text': text, 'cat': cat})
        return {'items': items, 'more': len(items) >= 40, 'next': items[-1]['id'] if items else 0}

    # ───────── add members (inline for a few, job for many) ─────────
    async def _resolve_target(self, aid, t):
        cl = self._cl(aid)
        t = str(t).strip()
        m = re.match(r'^(?:https?://)?t\.me/([A-Za-z0-9_]{4,})/?$', t)
        if m:
            t = m.group(1)
        t = t.lstrip('@')
        if not t:
            raise ValueError('empty')
        key = int(t) if re.fullmatch(r'-?\d{4,}', t) else t
        return utils.get_input_user(await cl.get_input_entity(key))

    async def _add_one(self, aid, chat, target, wait=4):
        chat = int(chat)
        user = await self._resolve_target(aid, target)
        if is_chan(chat):
            r = await self._call(aid, functions.channels.InviteToChannelRequest(await self._chan(aid, chat), [user]), wait)
            if getattr(r, 'missing_invitees', None):
                raise _Fail('privacy', "User's privacy settings / not a mutual contact — can't be added directly")
        else:
            await self._call(aid, functions.messages.AddChatUserRequest(-chat, user, 100), wait)

    async def m_add(self, aid, chat, targets):
        targets = [str(t).strip() for t in (targets or []) if str(t).strip()]
        if not targets:
            raise ApiError('Enter @username, user id or t.me link')
        if len(targets) > 3:
            return await self.m_job_start(aid, chat, 'add', targets, {})
        done, fails = [], []
        for t in targets:
            try:
                await self._add_one(aid, chat, t)
                done.append(t)
            except _Fail as f:
                fails.append([t, str(f)])
            except Exception as e:
                ae = to_api_error(e)
                if ae.code == 429:
                    raise ae
                fails.append([t, str(ae)])
        self._forget(aid, chat)
        return {'added': done, 'failed': fails}

    # ───────── background jobs ─────────
    def _prune_jobs(self):
        jobs = self._mg()['jobs']
        now = time.time()
        for jid in [j for j, v in jobs.items() if v['status'] not in ('running', 'waiting') and now - v['ended'] > 7200]:
            jobs.pop(jid, None)
        fin = [j for j, v in jobs.items() if v['status'] not in ('running', 'waiting')]
        for jid in fin[:max(0, len(fin) - 20)]:
            jobs.pop(jid, None)

    @staticmethod
    def _job_view(j):
        return {'id': j['id'], 'chat': j['chat'], 'kind': j['kind'], 'status': j['status'], 'total': j['total'], 'done': j['done'],
                'ok': j['ok'], 'fail': j['fail'], 'note': j['note'], 'wait_until': j['wait_until'], 'started': j['started'],
                'ended': j['ended'], 'reasons': dict(j['reasons']), 'errors': list(j['errors'])[-8:]}

    async def m_job_start(self, aid, chat, kind, items=None, opts=None):
        if kind not in JOB_KINDS:
            raise ApiError('Invalid job')
        opts = opts if isinstance(opts, dict) else {}
        chat = int(chat)
        if kind in ('kick', 'ban', 'unban', 'approve', 'reject'):
            items = _clean_uids(items)
        elif kind == 'add':
            items = [str(x).strip() for x in (items or []) if str(x).strip()][:MAX_JOB_ITEMS]
            if not items:
                raise ApiError('Enter at least one @username / id')
        else:
            items = []
        if kind in ('unban', 'clean_deleted') and not is_chan(chat):
            raise ApiError('Needs a supergroup')
        self._cl(aid)
        self._prune_jobs()
        jobs = self._mg()['jobs']
        if sum(1 for v in jobs.values() if v['aid'] == aid and v['status'] in ('running', 'waiting')) >= MAX_JOBS_PER_ACC:
            raise ApiError('Too many running jobs for this account — wait for one to finish or cancel it')
        base = {'add': 2.5, 'kick': 0.9, 'ban': 0.9, 'unban': 0.9, 'clean_deleted': 0.9, 'approve': 1.2, 'reject': 1.2}[kind]
        try:
            delay = max(0.4, min(30.0, float(opts.get('delay') or base)))
        except (TypeError, ValueError):
            delay = base
        job = {'id': f'j{int(time.time() * 1000) % 10 ** 9:x}{random.randrange(4096):03x}', 'aid': aid, 'chat': chat, 'kind': kind,
               'status': 'running', 'total': len(items), 'done': 0, 'ok': 0, 'fail': 0, 'note': '', 'wait_until': 0,
               'started': time.time(), 'ended': 0, 'reasons': collections.Counter(), 'errors': collections.deque(maxlen=50),
               'cancel': False}
        jobs[job['id']] = job
        job['_task'] = asyncio.get_running_loop().create_task(self._job_run(job, items, opts, delay))
        return {'job': self._job_view(job)}

    async def m_job_cancel(self, aid, job_id):
        j = self._mg()['jobs'].get(job_id)
        if not j or j['aid'] != aid:
            raise ApiError('Job not found', 404)
        j['cancel'] = True
        return {'job': self._job_view(j)}

    async def m_jobs(self, aid, chat=None):
        self._prune_jobs()
        return [self._job_view(j) for j in self._mg()['jobs'].values()
                if j['aid'] == aid and (chat is None or j['chat'] == int(chat))][-10:]

    async def _job_sleep(self, job, secs):
        end = time.time() + secs
        while time.time() < end:
            if job['cancel']:
                return
            await asyncio.sleep(min(1.0, max(0.05, end - time.time())))

    def _job_fail(self, job, item, reason, msg):
        job['fail'] += 1
        job['reasons'][reason] += 1
        job['errors'].append([str(item)[:40], _clip(msg, 100)])

    async def _collect_deleted(self, job, aid, chat):
        """Pass 1 of 'clean deleted accounts': collect ids only (ints), never user objects."""
        ch = await self._chan(aid, chat)
        out, off = [], 0
        while not job['cancel'] and off < 10000 and len(out) < MAX_JOB_ITEMS:
            r = await self._call(aid, functions.channels.GetParticipantsRequest(ch, types.ChannelParticipantsSearch(''), off, 200, 0), 0)
            if not getattr(r, 'participants', None):
                break
            dm = {u.id for u in r.users if getattr(u, 'deleted', False)}
            out.extend(_pu(p) for p in r.participants if _pu(p) in dm)
            off += len(r.participants)
            job['note'] = f'scanning… {off} members checked, {len(out)} deleted accounts found'
            await asyncio.sleep(0.8)
        return out

    async def _job_run(self, job, items, opts, delay):
        aid, chat, kind = job['aid'], job['chat'], job['kind']
        try:
            if kind == 'clean_deleted':
                items = await self._collect_deleted(job, aid, chat)
                job['total'], job['note'] = len(items), ''
            for it in items:
                if job['cancel']:
                    job['status'] = 'cancelled'
                    break
                await self._job_item(job, kind, it, opts)
                job['done'] += 1
                await self._job_sleep(job, delay * random.uniform(0.85, 1.4))
            else:
                job['status'] = 'done'
        except _Stop as s:
            job['status'], job['note'] = 'stopped', str(s)
        except asyncio.CancelledError:
            job['status'] = 'cancelled'
            raise
        except Exception as e:
            job['status'], job['note'] = 'error', str(to_api_error(e))
        finally:
            job['ended'] = time.time()
            job['wait_until'] = 0
            job.pop('_task', None)
            self._forget(aid, chat, dialogs=False)

    async def _job_item(self, job, kind, it, opts):
        aid, chat = job['aid'], job['chat']
        for attempt in range(3):
            try:
                if kind == 'add':
                    await self._add_one(aid, chat, it, 0)
                elif kind in ('kick', 'clean_deleted'):
                    await self._kick_one(aid, chat, it, bool(opts.get('ban')) or kind == 'clean_deleted', bool(opts.get('delete_history')), 0)
                elif kind == 'ban':
                    await self._kick_one(aid, chat, it, True, bool(opts.get('delete_history')), 0)
                elif kind == 'unban':
                    u = await self._user(aid, it)
                    await self._call(aid, functions.channels.EditBannedRequest(
                        await self._chan(aid, chat), types.InputPeerUser(u.user_id, u.access_hash), types.ChatBannedRights(None)), 0)
                else:                                              # approve / reject join request
                    await self._call(aid, functions.messages.HideChatJoinRequestRequest(
                        await self._peer(aid, chat), await self._user(aid, it), kind == 'approve'), 0)
                job['ok'] += 1
                return
            except asyncio.CancelledError:
                raise
            except _Fail as f:
                self._job_fail(job, it, f.reason, str(f))
                return
            except Exception as e:
                name = type(e).__name__
                sec = int(getattr(e, 'seconds', 0) or 0)
                if name == 'FloodWaitError' and sec:
                    st = self._mg()['flood']
                    for rn in ('InviteToChannelRequest', 'EditBannedRequest', 'HideChatJoinRequestRequest', 'GetParticipantsRequest'):
                        st[(aid, rn)] = time.time() + sec
                    if sec > 3600:
                        raise _Stop(f'Telegram flood limit: wait {fmt_secs(sec)}. Job stopped — start again later '
                                    f'({job["done"]} of {job["total"]} processed).')
                    job['status'], job['wait_until'] = 'waiting', time.time() + sec + 1
                    await self._job_sleep(job, sec + 1)
                    job['status'], job['wait_until'] = 'running', 0
                    if job['cancel']:
                        return
                    continue                                       # retry the same item
                if name == 'PeerFloodError':
                    raise _Stop('Telegram limited this account from adding/contacting new users (PEER_FLOOD). '
                                'Try again after some hours.')
                if name in ('ChatAdminRequiredError', 'ChannelPrivateError', 'AuthKeyUnregisteredError'):
                    raise _Stop(str(to_api_error(e)))
                ae = to_api_error(e)
                reason = {'UserPrivacyRestrictedError': 'privacy', 'UserNotMutualContactError': 'privacy',
                          'UserAlreadyParticipantError': 'already', 'UserChannelsTooMuchError': 'too_many_chats',
                          'UserBannedInChannelError': 'banned', 'BotGroupsBlockedError': 'bot'}.get(name, 'other')
                if reason == 'already':
                    job['ok'] += 1
                    return
                self._job_fail(job, it, reason, str(ae))
                return
        self._job_fail(job, it, 'flood', 'Flood wait kept repeating — skipped')

    # ───────── Telegram links (t.me / tg://) resolved INSIDE the app ─────────
    async def m_tglink(self, aid, url):
        p = parse_tg_link(url)
        t = p['type']
        if t == 'external':
            return {'type': 'external', 'url': p.get('url', '')}
        cl = self._cl(aid)
        if t == 'invite':
            h = p['hash']
            r = await self._rq(aid, functions.messages.CheckChatInviteRequest(h), idem=False)
            if type(r).__name__ in ('ChatInviteAlready', 'ChatInvitePeek'):          # already a member -> just open it
                return {'type': 'peer', 'dialog': self._dlg(r.chat), 'post': 0, 'topic': 0, 'start': '', 'bot': False}
            return {'type': 'invite', 'hash': h, 'join_q': f'https://t.me/+{h}', 'title': _nm(r), 'about': _clip(getattr(r, 'about', ''), 300),
                    'members': int(getattr(r, 'participants_count', 0) or 0), 'is_channel': bool(getattr(r, 'broadcast', False)),
                    'request_needed': bool(getattr(r, 'request_needed', False)), 'verified': bool(getattr(r, 'verified', False))}
        try:
            if p.get('username'):
                ent = await cl.get_entity(p['username'])
            elif p.get('channel_id'):
                try:
                    ent = await cl.get_entity(int(f'-100{p["channel_id"]}'))
                except Exception:
                    raise ApiError("This message is from a private chat that you haven't joined — open its invite link first", 404)
            elif p.get('user_id'):
                ent = await cl.get_entity(int(p['user_id']))
            else:
                ent = await cl.get_entity('+' + p['phone'])
        except ApiError:
            raise
        except Exception as e:
            ae = to_api_error(e)
            if ae.code == 400 and 'not found' not in str(ae).lower():
                ae = ApiError('Link target not found (deleted, banned or never existed)', 404)
            raise ae
        return {'type': 'peer', 'dialog': self._dlg(ent), 'post': p.get('post', 0), 'topic': p.get('topic', 0),
                'start': p.get('start', ''), 'bot': bool(getattr(ent, 'bot', False))}

    # ───────── create (group / channel) with all options ─────────
    async def m_create(self, aid, kind, title, about='', opts=None):
        opts = opts if isinstance(opts, dict) else {}
        r = await self.a_create_chat(aid, title, about, kind)
        d = r['dialog']
        chat = d['id']
        warn = []

        async def step(label, coro):
            try:
                await coro
            except Exception as e:
                warn.append(f'{label}: {to_api_error(e)}')

        un = (opts.get('username') or '').strip().lstrip('@')
        if un:
            await step('Username', self.m_username(aid, chat, un))
        if opts.get('noforwards'):
            await step('Protected content', self.m_flag(aid, chat, 'noforwards', True))
        if opts.get('join_request'):
            await step('Join requests', self.m_flag(aid, chat, 'join_request', True))
        if opts.get('forum') and kind != 'channel':
            await step('Topics', self.a_toggle_forum(aid, chat, True))
        if opts.get('ttl'):
            await step('Auto-delete', self.m_ttl(aid, chat, opts['ttl']))
        job = None
        members = [str(x).strip() for x in (opts.get('members') or []) if str(x).strip()][:MAX_JOB_ITEMS]
        if members:
            try:
                job = (await self.m_job_start(aid, chat, 'add', members, {}))['job']
            except Exception as e:
                warn.append(f'Members: {to_api_error(e)}')
        self._forget(aid, chat, dialogs=True)
        if un:
            d['username'] = un
        return {'dialog': d, 'warnings': warn, 'job': job}


class _Fail(Exception):
    def __init__(self, reason, msg):
        super().__init__(msg)
        self.reason = reason


class _Stop(Exception):
    pass


# ───────────────────────── HTTP routes ─────────────────────────
def register(bp, api, get_m, _acc, _int, _json, jsonify, request):
    """Adds /app/api/mg/* routes to tgweb's blueprint (same auth gate as every other /app/api route)."""

    def call(coro, timeout=40):
        return get_m().call(coro, timeout)

    def B(d, k, default=False):
        return bool(d.get(k, default))

    @bp.get('/api/mg/overview')
    @api
    def mg_overview():
        return jsonify(info=call(get_m().m_overview(_acc(), _int('chat'), request.values.get('fresh') == '1')))

    @bp.post('/api/mg/flag')
    @api
    def mg_flag():
        d = _json()
        return jsonify(call(get_m().m_flag(_acc(d), _int('chat', src=d), str(d.get('key', '')), B(d, 'value'))))

    @bp.post('/api/mg/extra')
    @api
    def mg_extra():
        d = _json()
        return jsonify(call(get_m().m_extra(_acc(d), _int('chat', src=d), str(d.get('action', '')), d.get('value'))))

    @bp.get('/api/mg/username/check')
    @api
    def mg_username_check():
        return jsonify(call(get_m().m_username_check(_acc(), _int('chat'), request.values.get('u', '')), 20))

    @bp.post('/api/mg/username')
    @api
    def mg_username():
        d = _json()
        return jsonify(call(get_m().m_username(_acc(d), _int('chat', src=d), str(d.get('username', '')))))

    @bp.post('/api/mg/ttl')
    @api
    def mg_ttl():
        d = _json()
        return jsonify(call(get_m().m_ttl(_acc(d), _int('chat', src=d), d.get('period', 0))))

    @bp.post('/api/mg/reactions')
    @api
    def mg_reactions():
        d = _json()
        return jsonify(call(get_m().m_reactions(_acc(d), _int('chat', src=d), d.get('mode'), d.get('emojis') or [])))

    @bp.post('/api/mg/perms')
    @api
    def mg_perms():
        d = _json()
        return jsonify(call(get_m().m_perms(_acc(d), _int('chat', src=d), d.get('perms'))))

    @bp.post('/api/mg/photo/delete')
    @api
    def mg_photo_delete():
        d = _json()
        return jsonify(call(get_m().m_photo_delete(_acc(d), _int('chat', src=d))))

    @bp.post('/api/mg/unpin_all')
    @api
    def mg_unpin_all():
        d = _json()
        return jsonify(call(get_m().m_unpin_all(_acc(d), _int('chat', src=d))))

    @bp.post('/api/mg/topic/pin')
    @api
    def mg_topic_pin():
        d = _json()
        return jsonify(call(get_m().m_topic_pin(_acc(d), _int('chat', src=d), _int('topic_id', src=d), B(d, 'pinned'))))

    @bp.get('/api/mg/discussion/candidates')
    @api
    def mg_disc_cand():
        return jsonify(chats=call(get_m().m_discussion_candidates(_acc())))

    @bp.post('/api/mg/discussion')
    @api
    def mg_disc():
        d = _json()
        return jsonify(call(get_m().m_discussion(_acc(d), _int('chat', src=d), d.get('group') or 0)))

    @bp.post('/api/mg/migrate')
    @api
    def mg_migrate():
        d = _json()
        return jsonify(call(get_m().m_migrate(_acc(d), _int('chat', src=d))))

    @bp.post('/api/mg/leave')
    @api
    def mg_leave():
        d = _json()
        return jsonify(call(get_m().m_leave(_acc(d), _int('chat', src=d))))

    @bp.post('/api/mg/delete')
    @api
    def mg_delete():
        d = _json()
        return jsonify(call(get_m().m_delete(_acc(d), _int('chat', src=d))))

    @bp.get('/api/mg/members')
    @api
    def mg_members():
        v = request.values
        return jsonify(call(get_m().m_members(_acc(), _int('chat'), v.get('flt', 'all'), v.get('q', ''), _int('offset', 0))))

    @bp.post('/api/mg/member/kick')
    @api
    def mg_kick():
        d = _json()
        return jsonify(call(get_m().m_member_kick(_acc(d), _int('chat', src=d), _int('uid', src=d), B(d, 'ban'), B(d, 'delete_history'))))

    @bp.post('/api/mg/member/unban')
    @api
    def mg_unban():
        d = _json()
        return jsonify(call(get_m().m_member_unban(_acc(d), _int('chat', src=d), _int('uid', src=d))))

    @bp.post('/api/mg/member/restrict')
    @api
    def mg_restrict():
        d = _json()
        return jsonify(call(get_m().m_member_restrict(_acc(d), _int('chat', src=d), _int('uid', src=d), d.get('perms'), d.get('seconds', 0))))

    @bp.post('/api/mg/member/admin')
    @api
    def mg_admin():
        d = _json()
        return jsonify(call(get_m().m_member_admin(_acc(d), _int('chat', src=d), _int('uid', src=d), d.get('rights') or {}, str(d.get('rank', '')))))

    @bp.post('/api/mg/add')
    @api
    def mg_add():
        d = _json()
        t = d.get('targets')
        if not isinstance(t, list):
            raise ApiError('targets चुकीचे')
        return jsonify(call(get_m().m_add(_acc(d), _int('chat', src=d), t[:MAX_JOB_ITEMS]), 90))

    @bp.post('/api/mg/job/start')
    @api
    def mg_job_start():
        d = _json()
        return jsonify(call(get_m().m_job_start(_acc(d), _int('chat', src=d), str(d.get('kind', '')), d.get('items'), d.get('opts') or {}), 20))

    @bp.post('/api/mg/job/cancel')
    @api
    def mg_job_cancel():
        d = _json()
        return jsonify(call(get_m().m_job_cancel(_acc(d), str(d.get('job', ''))), 10))

    @bp.get('/api/mg/jobs')
    @api
    def mg_jobs():
        ch = request.values.get('chat')
        return jsonify(jobs=call(get_m().m_jobs(_acc(), int(ch) if ch else None), 10))

    @bp.get('/api/mg/requests')
    @api
    def mg_requests():
        v = request.values
        return jsonify(call(get_m().m_requests(_acc(), _int('chat'), v.get('link', ''), v.get('q', ''), _int('date', 0), _int('uid', 0),
                                               _int('hash', 0), v.get('requested', '1') != '0')))

    @bp.post('/api/mg/request/act')
    @api
    def mg_request_act():
        d = _json()
        return jsonify(call(get_m().m_request_act(_acc(d), _int('chat', src=d), _int('uid', src=d), B(d, 'approve'))))

    @bp.post('/api/mg/request/all')
    @api
    def mg_request_all():
        d = _json()
        return jsonify(call(get_m().m_request_all(_acc(d), _int('chat', src=d), B(d, 'approve'), str(d.get('link', '')))))

    @bp.get('/api/mg/invites')
    @api
    def mg_invites():
        v = request.values
        return jsonify(call(get_m().m_invites(_acc(), _int('chat'), v.get('revoked') == '1', _int('offset_date', 0), v.get('offset_link', ''))))

    @bp.post('/api/mg/invite/create')
    @api
    def mg_invite_create():
        d = _json()
        return jsonify(call(get_m().m_invite_create(_acc(d), _int('chat', src=d), d.get('title', ''), d.get('limit', 0),
                                                    d.get('expire_ts', 0), B(d, 'request_needed'))))

    @bp.post('/api/mg/invite/edit')
    @api
    def mg_invite_edit():
        d = _json()
        return jsonify(call(get_m().m_invite_edit(_acc(d), _int('chat', src=d), str(d.get('link', '')), d.get('title'), d.get('limit'),
                                                  d.get('expire_ts'), d.get('request_needed'), B(d, 'revoke'))))

    @bp.post('/api/mg/invite/delete')
    @api
    def mg_invite_delete():
        d = _json()
        return jsonify(call(get_m().m_invite_delete(_acc(d), _int('chat', src=d), str(d.get('link', '')))))

    @bp.get('/api/mg/log')
    @api
    def mg_log():
        v = request.values
        return jsonify(call(get_m().m_log(_acc(), _int('chat'), v.get('q', ''), v.get('flt', 'all'), _int('max_id', 0))))

    @bp.post('/api/tglink')
    @api
    def tg_link():
        d = _json()
        return jsonify(call(get_m().m_tglink(_acc(d), str(d.get('url', ''))[:600]), 30))

    @bp.post('/api/mg/create')
    @api
    def mg_create():
        d = _json()
        if d.get('kind') not in ('group', 'channel'):
            raise ApiError('bad kind')
        return jsonify(call(get_m().m_create(_acc(d), d['kind'], d.get('title'), d.get('about'), d.get('opts') or {}), 90))
