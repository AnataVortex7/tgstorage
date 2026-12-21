"""
tgextra.py — more real-Telegram client features (mixin for tgweb.Manager, used together with tgmanage.ManageMixin):

  * "/" bot command menu + bot Menu button (private bots, and every bot inside a group)
  * @mention suggestions in groups
  * inline bots  (@gif, @vid, @pic …  -> results list -> send)
  * chat-list actions: mute for 1 h / 8 h / 2 days / 1 week / forever, mark as unread, clear history,
    report chat, add / remove chat to folders

Same rules as tgmanage.py: nothing big is cached (commands: max 64 small entries, 90 s), every call goes through
the per-account semaphore + FloodWait guard, flood errors reach the UI as HTTP 429 + retry_after.
"""
import re, time, asyncio, collections

try:
    from telethon import functions, types, utils
except Exception:                                    # pragma: no cover
    functions = types = utils = None

from tgmanage import ApiError, to_api_error, is_chan, _nm, _clip, _FRIENDLY

_FRIENDLY.update({
    'BotInlineDisabledError': "This bot doesn't support inline mode",
    'BotResponseTimeoutError': "The bot didn't answer in time — try again",
    'QueryIdInvalidError': "These inline results expired — type the query again",
    'ResultIdInvalidError': "That inline result expired — type the query again",
    'FilterIncludeEmptyError': "A folder can't be empty — add a chat or enable a category first",
    'FilterIdInvalidError': "Folder not found",
    'FiltersTooMuchError': "Too many folders",
    'ChatsTooMuchError': "That folder already has the maximum number of chats",
    'BotMethodInvalidError': "Not available for bots",
    'MessageIdInvalidError': "Message not found",
})

MUTE_FOREVER = 2 ** 31 - 1
REASONS = ('spam', 'violence', 'porn', 'child', 'other')
_BOT_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{2,30}[Bb][Oo][Tt]$')
_KIND = {'gif': 'gif', 'photo': 'photo', 'video': 'video', 'audio': 'audio', 'voice': 'voice', 'sticker': 'sticker',
         'article': 'article', 'document': 'file', 'file': 'file', 'venue': 'venue', 'contact': 'contact', 'game': 'game',
         'geo': 'venue', 'mpeg4_gif': 'gif'}


class ExtraMixin:
    def _xs(self):
        s = self.__dict__.get('_xst')
        if s is None:
            s = self._xst = {'cmd': collections.OrderedDict()}
        return s

    # ───────── bot commands / menu button ─────────
    async def x_commands(self, aid, chat):
        chat = int(chat)
        st = self._xs()['cmd']
        c = st.get((aid, chat))
        if c and time.time() - c[0] < 90:
            return c[1]
        bots = []                                   # [(BotInfo, user_obj)]
        if chat > 0:
            r = await self._rq(aid, functions.users.GetFullUserRequest(await self._user(aid, chat)))
            users = {u.id: u for u in r.users}
            bi = getattr(r.full_user, 'bot_info', None)
            if bi is not None:
                bots.append((bi, users.get(chat)))
        else:
            if is_chan(chat):
                r = await self._rq(aid, functions.channels.GetFullChannelRequest(await self._chan(aid, chat)))
            else:
                r = await self._rq(aid, functions.messages.GetFullChatRequest(chat_id=-chat))
            users = {u.id: u for u in r.users}
            for bi in (getattr(r.full_chat, 'bot_info', None) or []):
                bots.append((bi, users.get(getattr(bi, 'user_id', 0))))
        cmds, withcmds, menu = [], 0, None
        for bi, u in bots:
            cl = [x for x in (getattr(bi, 'commands', None) or []) if not getattr(x, 'ephemeral', False)]
            if cl:
                withcmds += 1
            for x in cl:
                cmds.append({'c': x.command, 'd': _clip(x.description, 120), 'b': getattr(u, 'username', '') or '',
                             'n': _nm(u) if u else ''})
            mb = getattr(bi, 'menu_button', None)
            if mb is not None and len(bots) == 1:
                n = type(mb).__name__
                if n == 'BotMenuButton':
                    menu = {'t': 'webapp', 'text': _clip(mb.text, 24), 'url': mb.url}
                elif n == 'BotMenuButtonCommands':
                    menu = {'t': 'commands'}
        out = {'commands': cmds[:120], 'multi': withcmds > 1, 'menu': menu}
        st[(aid, chat)] = (time.time(), out)
        while len(st) > 64:
            st.popitem(last=False)
        return out

    # ───────── @mention suggestions ─────────
    async def x_mentions(self, aid, chat, q=''):
        chat = int(chat)
        q = (q or '').strip()
        if chat > 0 or not re.fullmatch(r'\w{0,32}', q):
            return {'items': []}
        r = await self.m_members(aid, chat, 'all', q, 0, 25)
        out = []
        for u in r['items']:
            if u['username'] and not u['deleted'] and not u['self']:
                out.append({'id': u['id'], 'name': u['name'], 'username': u['username'], 'bot': u['bot']})
            if len(out) >= 8:
                break
        return {'items': out}

    # ───────── inline bots ─────────
    async def x_inline(self, aid, chat, bot, query, offset=''):
        bot = (bot or '').strip().lstrip('@')
        if not _BOT_RE.match(bot):
            raise ApiError('Not a bot username')
        peer = await self._peer(aid, chat)
        try:
            bu = utils.get_input_user(await self._cl(aid).get_input_entity(bot))
        except Exception as e:
            raise to_api_error(e)
        r = await self._rq(aid, functions.messages.GetInlineBotResultsRequest(bu, peer, (query or '')[:256], (offset or '')[:64]), idem=False)
        items = []
        for x in (getattr(r, 'results', None) or [])[:40]:
            items.append({'id': x.id, 'k': _KIND.get(x.type, 'article'), 't': _clip(getattr(x, 'title', '') or '', 80),
                          'd': _clip(getattr(x, 'description', '') or '', 100)})
        return {'qid': str(r.query_id), 'items': items, 'next': getattr(r, 'next_offset', '') or '', 'gallery': bool(getattr(r, 'gallery', False))}

    async def x_inline_send(self, aid, chat, qid, result_id, silent=False, reply_to=0):
        try:
            qid = int(qid)
        except (TypeError, ValueError):
            raise ApiError('Invalid inline result')
        rt = types.InputReplyToMessage(reply_to_msg_id=int(reply_to)) if reply_to else None
        await self._rq(aid, functions.messages.SendInlineBotResultRequest(
            await self._peer(aid, chat), qid, str(result_id)[:128], silent=bool(silent) or None, reply_to=rt), idem=False)
        return {'ok': True}

    # ───────── chat-list actions ─────────
    async def x_mute(self, aid, chat, seconds):
        seconds = int(seconds)
        until = 0 if seconds == 0 else (MUTE_FOREVER if seconds < 0 or seconds > 10 * 365 * 86400 else int(time.time()) + seconds)
        peer = await self._peer(aid, chat)
        await self._rq(aid, functions.account.UpdateNotifySettingsRequest(
            types.InputNotifyPeer(peer), types.InputPeerNotifySettings(mute_until=until)))
        try:
            self.cache.clear()
        except Exception:
            pass
        return {'ok': True, 'until': until}

    async def x_mark_unread(self, aid, chat, unread=True):
        await self._rq(aid, functions.messages.MarkDialogUnreadRequest(
            types.InputDialogPeer(await self._peer(aid, chat)), unread=bool(unread) or None))
        try:
            self.cache.clear()
        except Exception:
            pass
        return {'ok': True}

    async def x_clear_history(self, aid, chat, revoke=False):
        chat = int(chat)
        try:
            if is_chan(chat):
                await self._call(aid, functions.channels.DeleteHistoryRequest(await self._chan(aid, chat), 0, for_everyone=bool(revoke) or None), 4)
            else:
                peer = await self._peer(aid, chat)
                for _ in range(40):                       # Telegram deletes in slices until offset == 0
                    r = await self._call(aid, functions.messages.DeleteHistoryRequest(
                        peer, 0, just_clear=True, revoke=bool(revoke) or None), 4)
                    if not getattr(r, 'offset', 0):
                        break
                    await asyncio.sleep(0.5)
        except Exception as e:
            raise to_api_error(e)
        try:
            self.cache.clear()
        except Exception:
            pass
        return {'ok': True}

    async def x_report(self, aid, chat, reason, text=''):
        t = types
        rs = {'spam': t.InputReportReasonSpam, 'violence': t.InputReportReasonViolence, 'porn': t.InputReportReasonPornography,
              'child': t.InputReportReasonChildAbuse, 'other': t.InputReportReasonOther}.get(reason)
        if rs is None:
            raise ApiError('Choose a reason')
        await self._rq(aid, functions.account.ReportPeerRequest(await self._peer(aid, chat), rs(), (text or '')[:200]), idem=False)
        return {'ok': True}

    # ───────── folders ─────────
    @staticmethod
    def _filters(r):
        flts = r if isinstance(r, list) else getattr(r, 'filters', None) or []
        return [f for f in flts if type(f).__name__ == 'DialogFilter']

    async def x_folders(self, aid, chat):
        peer = await self._peer(aid, chat)
        pid = utils.get_peer_id(peer)
        r = await self._rq(aid, functions.messages.GetDialogFiltersRequest())
        out = []
        for f in self._filters(r):
            ti = getattr(f, 'title', '')
            title = getattr(ti, 'text', ti) or ''
            has = any(utils.get_peer_id(p) == pid for p in list(f.include_peers) + list(f.pinned_peers))
            out.append({'id': f.id, 'title': str(title)[:40], 'has': has})
        return {'folders': out}

    async def x_folder_toggle(self, aid, chat, fid, add):
        peer = await self._peer(aid, chat)
        pid = utils.get_peer_id(peer)
        r = await self._rq(aid, functions.messages.GetDialogFiltersRequest())
        f = next((x for x in self._filters(r) if x.id == int(fid)), None)
        if f is None:
            raise ApiError('Folder not found (it may be a shared folder, which can’t be edited here)', 404)
        same = lambda p: utils.get_peer_id(p) == pid
        if add:
            if not any(same(p) for p in f.include_peers):
                f.include_peers = list(f.include_peers) + [peer]
            f.exclude_peers = [p for p in f.exclude_peers if not same(p)]
        else:
            f.include_peers = [p for p in f.include_peers if not same(p)]
            f.pinned_peers = [p for p in f.pinned_peers if not same(p)]
        await self._rq(aid, functions.messages.UpdateDialogFilterRequest(f.id, f), idem=False)
        return {'ok': True}


# ───────────────────────── HTTP routes ─────────────────────────
def register(bp, api, get_m, _acc, _int, _json, jsonify, request):
    def call(coro, timeout=30):
        return get_m().call(coro, timeout)

    @bp.get('/api/x/commands')
    @api
    def x_commands():
        return jsonify(call(get_m().x_commands(_acc(), _int('chat'))))

    @bp.get('/api/x/mentions')
    @api
    def x_mentions():
        return jsonify(call(get_m().x_mentions(_acc(), _int('chat'), request.values.get('q', '')), 15))

    @bp.get('/api/x/inline')
    @api
    def x_inline():
        v = request.values
        return jsonify(call(get_m().x_inline(_acc(), _int('chat'), v.get('bot', ''), v.get('q', ''), v.get('offset', '')), 25))

    @bp.post('/api/x/inline/send')
    @api
    def x_inline_send():
        d = _json()
        return jsonify(call(get_m().x_inline_send(_acc(d), _int('chat', src=d), d.get('query_id'), d.get('result_id'),
                                                  bool(d.get('silent')), _int('reply_to', 0, src=d) if d.get('reply_to') else 0)))

    @bp.post('/api/x/mute')
    @api
    def x_mute():
        d = _json()
        return jsonify(call(get_m().x_mute(_acc(d), _int('chat', src=d), d.get('seconds', -1))))

    @bp.post('/api/x/unread')
    @api
    def x_unread():
        d = _json()
        return jsonify(call(get_m().x_mark_unread(_acc(d), _int('chat', src=d), d.get('unread', True))))

    @bp.post('/api/x/clear')
    @api
    def x_clear():
        d = _json()
        return jsonify(call(get_m().x_clear_history(_acc(d), _int('chat', src=d), bool(d.get('revoke'))), 90))

    @bp.post('/api/x/report')
    @api
    def x_report():
        d = _json()
        return jsonify(call(get_m().x_report(_acc(d), _int('chat', src=d), str(d.get('reason', '')), str(d.get('text', '')))))

    @bp.get('/api/x/folders')
    @api
    def x_folders():
        return jsonify(call(get_m().x_folders(_acc(), _int('chat'))))

    @bp.post('/api/x/folder')
    @api
    def x_folder():
        d = _json()
        return jsonify(call(get_m().x_folder_toggle(_acc(d), _int('chat', src=d), _int('folder', src=d), bool(d.get('add')))))
