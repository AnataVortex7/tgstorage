"""
tgpro.py — Pro Telegram Web features mixin for tgweb.Manager (512 MB RAM safe).

All endpoints are stateless Telethon RPC wrappers (zero server-side FFmpeg/Pillow
transcoding, zero WebRTC media relay, bounded tiny caches):
  * Cloud-synced drafts (SaveDraft / GetPeerDialogs)
  * Rich send options (HTML/MD formatting, silent, send-when-online, link preview
    above/below/off, partial quote reply, message effects, send-as channel)
  * Special sends (Dice/Dart/Slot, Contact card, Location pin, Quiz poll, Checklist)
  * Stickers & GIFs (installed packs, raw sticker stream for browser Lottie/WebM,
    send sticker, Saved GIFs, save/unsave GIF)
  * Forward options (multi-chat, drop author / hide sender, drop captions)
  * Message Read-By participants, Unread Mentions & Unread Reactions jumps
  * Global public search (channels, users, posts, hashtags)
  * Saved Messages 2.0 (View as Chats + reaction tags) & Shareable Chat Folders
  * Group/Channel Pro Management (Native Stats, Transfer Ownership w/ 2FA,
    Boosts status, Chat accent color, Inline Channel Comments, Send-As list,
    Per-invite-link joiners, Bulk kick deleted accounts, Similar channels)
  * Stories (full viewer + react + post), Telegram Mini Apps (RequestWebView)
  * Granular Privacy & Security Settings (GetPrivacy/SetPrivacy, Global Auto-Delete
    TTL, Blocked Users list + unblock, Multiple Profile Photos)
"""
import io
import html
import random
import time
import asyncio
import datetime
import collections

try:
    from telethon import functions, types, utils
    from telethon.password import compute_check as _srp_check
except Exception:                                    # pragma: no cover
    functions = types = utils = _srp_check = None

from tgmanage import ApiError, to_api_error, is_chan, _nm, _clip, _FRIENDLY

_FRIENDLY.update({
    'BroadcastRequiredError': 'This works only in channels',
    'ChannelPrivateError': 'Channel is private or you are not a member',
    'ChatAdminRequiredError': 'Admin rights required for this action',
    'PasswordHashInvalidError': 'Incorrect 2FA cloud password',
    'UserCreatorError': 'Target user is already the creator',
    'UserNotMutualContactError': 'User must be a contact to perform this action',
    'PremiumAccountRequiredError': 'Telegram Premium is required for this feature',
    'BoostsRequiredError': 'Channel needs more boosts for this feature',
    'StoriesTooMuchError': 'Story limit reached — try again later',
    'StoryNotModifiedError': 'Story unchanged',
    'WebpageCurlFailedError': 'Could not fetch link preview',
    'MessageTooLongError': 'Message is too long (max 4096 characters)',
    'StickersetInvalidError': 'Sticker pack not found',
    'ChatlistInviteAlreadyError': 'Folder invite link already exists',
    'FilterNotSupportedError': 'This folder cannot be shared',
})

_PRIVACY_KEYS = {
    'status': 'InputPrivacyKeyStatusTimestamp',
    'phone': 'InputPrivacyKeyPhoneNumber',
    'photo': 'InputPrivacyKeyProfilePhoto',
    'forwards': 'InputPrivacyKeyForwards',
    'calls': 'InputPrivacyKeyPhoneCall',
    'invites': 'InputPrivacyKeyChatInvite',
    'voice': 'InputPrivacyKeyVoiceMessages',
    'about': 'InputPrivacyKeyAbout',
    'birthday': 'InputPrivacyKeyBirthday',
}


def _rid():
    return random.randrange(-2 ** 63, 2 ** 63)


def _hex(h):
    try:
        return bytes.fromhex(str(h or '').strip()) if h else b''
    except ValueError:
        raise ApiError('Invalid file_ref hex')


def _int_id(v, name='id'):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ApiError(f'Invalid {name}')


def _iso(dt):
    if not dt:
        return ''
    if isinstance(dt, (int, float)):
        return datetime.datetime.utcfromtimestamp(dt).isoformat() + 'Z'
    try:
        return dt.isoformat()
    except Exception:
        return str(dt)


def _priv_rule_name(rules):
    for r in (rules or []):
        n = type(r).__name__
        if 'AllowAll' in n:
            return 'everybody'
        if 'AllowContacts' in n:
            return 'contacts'
        if 'DisallowAll' in n:
            return 'nobody'
    return 'contacts'


class ProMixin:
    def _ps(self):
        s = self.__dict__.get('_pst')
        if s is None:
            s = self._pst = {
                'stickers': collections.OrderedDict(),
                'effects': None,
            }
        return s

    # ───────── 1. Cloud-Synced Drafts ─────────
    async def pro_save_draft(self, aid, chat, text='', reply_to=0, no_webpage=False, top_msg_id=0):
        peer = await self._peer(aid, chat)
        kw = {'peer': peer, 'message': str(text or '')[:4096], 'no_webpage': bool(no_webpage)}
        if reply_to:
            inp_reply = getattr(types, 'InputReplyToMessage', None)
            if inp_reply:
                rkw = {'reply_to_msg_id': int(reply_to)}
                if top_msg_id:
                    rkw['top_msg_id'] = int(top_msg_id)
                kw['reply_to'] = inp_reply(**rkw)
            else:
                kw['reply_to_msg_id'] = int(reply_to)
        await self._rq(aid, functions.messages.SaveDraftRequest(**kw))
        return {'ok': True}

    async def pro_get_draft(self, aid, chat):
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, functions.messages.GetPeerDialogsRequest(peers=[types.InputDialogPeer(peer=peer)]))
        for d in getattr(r, 'dialogs', []) or []:
            dr = getattr(d, 'draft', None)
            if dr and type(dr).__name__ == 'DraftMessage':
                rep = getattr(dr, 'reply_to', None)
                return {
                    'text': getattr(dr, 'message', '') or '',
                    'no_webpage': bool(getattr(dr, 'no_webpage', False)),
                    'reply_to': int(getattr(rep, 'reply_to_msg_id', 0) or 0) if rep else 0,
                    'date': _iso(getattr(dr, 'date', None)),
                }
        return {'text': '', 'no_webpage': False, 'reply_to': 0, 'date': ''}

    # ───────── 2. Rich Send, Send When Online, Partial Quote, Effects, Send-As ─────────
    async def pro_send_rich(self, aid, chat, text, parse_mode='html', reply_to=0, quote_text='',
                            silent=False, no_webpage=False, invert_media=False,
                            schedule_ts=0, schedule_online=False, effect=0, send_as=0, top_msg_id=0):
        cl = self._cl(aid)
        text = str(text or '').strip()
        if not text:
            raise ApiError('Message text is empty')
        peer = await self._peer(aid, chat)

        # Parse entities cleanly
        entities = None
        clean_text = text
        if parse_mode in ('html', 'md', 'markdown'):
            try:
                from telethon.extensions import html as tg_html, markdown as tg_md
                parser = tg_html if parse_mode == 'html' else tg_md
                clean_text, entities = parser.parse(text)
            except Exception:
                clean_text, entities = text, None

        kw = {
            'peer': peer,
            'message': clean_text,
            'no_webpage': bool(no_webpage),
            'silent': bool(silent),
        }
        if entities:
            kw['entities'] = entities
        if invert_media:
            kw['invert_media'] = True
        if effect:
            kw['effect'] = int(effect)
        if send_as:
            kw['send_as'] = await self._peer(aid, send_as)
        if schedule_online:
            # Telegram magic timestamp for "Send When Online" = 0x7FFFFFFE (2147483646)
            kw['schedule_date'] = 0x7FFFFFFE
        elif schedule_ts:
            kw['schedule_date'] = int(schedule_ts)

        if reply_to or top_msg_id:
            inp_reply = getattr(types, 'InputReplyToMessage', None)
            if inp_reply:
                rkw = {'reply_to_msg_id': int(reply_to or top_msg_id)}
                if top_msg_id and reply_to:
                    rkw['top_msg_id'] = int(top_msg_id)
                if quote_text:
                    rkw['quote_text'] = str(quote_text)[:512]
                kw['reply_to'] = inp_reply(**rkw)
            else:
                kw['reply_to_msg_id'] = int(reply_to or top_msg_id)

        # Drop kwargs unsupported by older Telethon builds gracefully
        req_cls = functions.messages.SendMessageRequest
        try:
            res = await self._rq(aid, req_cls(**kw), idem=False)
        except TypeError:
            for opt in ('invert_media', 'effect', 'send_as'):     # keep reply_to (topic / reply target)
                kw.pop(opt, None)
            res = await self._rq(aid, req_cls(**kw), idem=False)

        msg_id = 0
        for u in getattr(res, 'updates', []) or []:
            m = getattr(u, 'message', None)
            if getattr(m, 'id', 0):
                msg_id = int(m.id)
                break
        if not msg_id:
            msg_id = int(getattr(res, 'id', 0) or 0)
        return {'ok': True, 'id': msg_id, 'scheduled': bool(schedule_ts or schedule_online)}

    async def pro_send_special(self, aid, chat, kind, data):
        cl = self._cl(aid)
        peer = await self._peer(aid, chat)
        data = data or {}
        silent = bool(data.get('silent'))
        reply_to = int(data.get('reply_to') or 0) or None

        if kind == 'dice':
            emoticon = str(data.get('emoticon') or '🎲')
            if emoticon not in ('🎲', '🎯', '🏀', '⚽', '🎳', '🎰'):
                emoticon = '🎲'
            media = types.InputMediaDice(emoticon=emoticon)
            mkw = {'peer': peer, 'media': media, 'message': '', 'silent': silent}
            if reply_to:
                ir = getattr(types, 'InputReplyToMessage', None)
                if ir: mkw['reply_to'] = ir(reply_to_msg_id=int(reply_to))
                else: mkw['reply_to_msg_id'] = int(reply_to)
            await self._rq(aid, functions.messages.SendMediaRequest(**mkw), idem=False)
            return {'ok': True, 'kind': 'dice', 'emoticon': emoticon}

        if kind == 'contact':
            phone = str(data.get('phone') or '').strip()
            first = str(data.get('first_name') or '').strip()
            last = str(data.get('last_name') or '').strip()
            if not phone or not first:
                raise ApiError('Phone number and first name are required')
            media = types.InputMediaContact(phone_number=phone, first_name=first, last_name=last, vcard='')
            mkw = {'peer': peer, 'media': media, 'message': '', 'silent': silent}
            if reply_to:
                ir = getattr(types, 'InputReplyToMessage', None)
                if ir: mkw['reply_to'] = ir(reply_to_msg_id=int(reply_to))
                else: mkw['reply_to_msg_id'] = int(reply_to)
            await self._rq(aid, functions.messages.SendMediaRequest(**mkw), idem=False)
            return {'ok': True, 'kind': 'contact'}

        if kind == 'geo':
            lat = float(data.get('lat', 0))
            lon = float(data.get('lon', 0))
            title = str(data.get('title') or '').strip()
            addr = str(data.get('address') or '').strip()
            gp = types.InputGeoPoint(lat=lat, long=lon)
            if title:
                media = types.InputMediaVenue(geo_point=gp, title=title, address=addr or title,
                                              provider='', venue_id='', venue_type='')
            else:
                media = types.InputMediaGeoPoint(geo_point=gp)
            mkw = {'peer': peer, 'media': media, 'message': '', 'silent': silent}
            if reply_to:
                ir = getattr(types, 'InputReplyToMessage', None)
                if ir: mkw['reply_to'] = ir(reply_to_msg_id=int(reply_to))
                else: mkw['reply_to_msg_id'] = int(reply_to)
            await self._rq(aid, functions.messages.SendMediaRequest(**mkw), idem=False)
            return {'ok': True, 'kind': 'geo'}

        if kind == 'quiz':
            q = str(data.get('question') or '').strip()
            opts = [str(x).strip() for x in (data.get('options') or []) if str(x).strip()][:10]
            if not q or len(opts) < 2:
                raise ApiError('Question and at least 2 options are required')
            quiz = bool(data.get('quiz', True))
            correct_idx = int(data.get('correct', 0))
            solution = str(data.get('solution') or '').strip()[:200]
            close_period = int(data.get('close_period') or 0) or None
            multi = bool(data.get('multiple', False)) and not quiz
            public_voters = bool(data.get('public_voters', False))

            # Handle both Telethon <1.36 (str) and >=1.36 (TextWithEntities)
            tw = getattr(types, 'TextWithEntities', None)
            def _t(s):
                return tw(text=s, entities=[]) if tw else s

            answers = [types.PollAnswer(text=_t(o), option=bytes([i])) for i, o in enumerate(opts)]
            poll = types.Poll(
                id=int(time.time() * 1000) & 0x7FFFFFFF,
                question=_t(q),
                answers=answers,
                quiz=quiz,
                multiple_choice=multi,
                public_voters=public_voters,
                close_period=close_period,
            )
            media_kw = {'poll': poll}
            if quiz and 0 <= correct_idx < len(opts):
                media_kw['correct_answers'] = [bytes([correct_idx])]
                if solution:
                    media_kw['solution'] = solution
                    media_kw['solution_entities'] = []
            media = types.InputMediaPoll(**media_kw)
            mkw = {'peer': peer, 'media': media, 'message': '', 'silent': silent}
            if reply_to:
                ir = getattr(types, 'InputReplyToMessage', None)
                if ir: mkw['reply_to'] = ir(reply_to_msg_id=int(reply_to))
                else: mkw['reply_to_msg_id'] = int(reply_to)
            await self._rq(aid, functions.messages.SendMediaRequest(**mkw), idem=False)
            return {'ok': True, 'kind': 'quiz'}

        if kind == 'checklist':
            title = str(data.get('title') or 'Checklist').strip()
            items = [str(x).strip() for x in (data.get('items') or []) if str(x).strip()][:30]
            if not items:
                raise ApiError('Add at least one checklist item')
            lines = [f'<b>☑️ {html.escape(title)}</b>', ''] + [f'☐ {html.escape(it)}' for it in items]
            return await self.pro_send_rich(aid, chat, '\n'.join(lines), parse_mode='html',
                                            reply_to=reply_to or 0, silent=silent)

        raise ApiError(f'Unknown special message kind: {kind}')


    async def pro_send_media_opts(self, aid, chat, file_bytes, filename, caption='',
                                  spoiler=False, ttl_seconds=0, force_document=False,
                                  invert_media=False, silent=False, reply_to=0):
        if not file_bytes:
            raise ApiError('Uploaded file is empty')
        cl = self._cl(aid)
        peer = await self._peer(aid, chat)
        bio = io.BytesIO(file_bytes)
        bio.name = filename or 'media.jpg'
        up = await cl.upload_file(bio)
        ext = str(filename or '').lower()
        is_img = ext.endswith(('.jpg', '.jpeg', '.png', '.webp'))
        is_vid = ext.endswith(('.mp4', '.mov', '.webm'))
        if force_document or (not is_img and not is_vid):
            mime = 'application/pdf' if ext.endswith('.pdf') else 'application/octet-stream'
            mkw = {'file': up, 'mime_type': mime, 'attributes': [types.DocumentAttributeFilename(file_name=bio.name)]}
            if spoiler:
                mkw['spoiler'] = True
            if ttl_seconds:
                mkw['ttl_seconds'] = int(ttl_seconds)
            try:
                media = types.InputMediaUploadedDocument(**mkw)
            except TypeError:
                mkw.pop('spoiler', None); mkw.pop('ttl_seconds', None)
                media = types.InputMediaUploadedDocument(**mkw)
        elif is_img:
            mkw = {'file': up}
            if spoiler:
                mkw['spoiler'] = True
            if ttl_seconds:
                mkw['ttl_seconds'] = int(ttl_seconds)
            try:
                media = types.InputMediaUploadedPhoto(**mkw)
            except TypeError:
                mkw.pop('spoiler', None); mkw.pop('ttl_seconds', None)
                media = types.InputMediaUploadedPhoto(**mkw)
        else:
            mkw = {'file': up, 'mime_type': 'video/mp4', 'attributes': [types.DocumentAttributeFilename(file_name=bio.name)]}
            if spoiler:
                mkw['spoiler'] = True
            if ttl_seconds:
                mkw['ttl_seconds'] = int(ttl_seconds)
            try:
                media = types.InputMediaUploadedDocument(**mkw)
            except TypeError:
                mkw.pop('spoiler', None); mkw.pop('ttl_seconds', None)
                media = types.InputMediaUploadedDocument(**mkw)
        rkw = {'peer': peer, 'media': media, 'message': str(caption or '')[:1024], 'silent': bool(silent)}
        if invert_media:
            rkw['invert_media'] = True
        if reply_to:
            ir = getattr(types, 'InputReplyToMessage', None)
            if ir:
                rkw['reply_to'] = ir(reply_to_msg_id=int(reply_to))
            else:
                rkw['reply_to_msg_id'] = int(reply_to)
        try:
            await self._rq(aid, functions.messages.SendMediaRequest(**rkw), idem=False)
        except TypeError:
            rkw.pop('invert_media', None); rkw.pop('reply_to', None)
            await self._rq(aid, functions.messages.SendMediaRequest(**rkw), idem=False)
        return {'ok': True}

    async def pro_effects(self, aid):
        st = self._ps()
        c = st.get('effects')
        if c and time.time() - c[0] < 3600:
            return c[1]
        req_cls = getattr(functions.messages, 'GetAvailableEffectsRequest', None)
        if not req_cls:
            return {'effects': []}
        try:
            r = await self._rq(aid, req_cls(hash=0))
            out = []
            for e in getattr(r, 'effects', []) or []:
                out.append({
                    'id': str(getattr(e, 'id', 0)),
                    'emoticon': getattr(e, 'emoticon', '') or '✨',
                    'premium': bool(getattr(e, 'premium_required', False)),
                })
            res = {'effects': out[:40]}
            st['effects'] = (time.time(), res)
            return res
        except Exception:
            return {'effects': []}

    # ───────── 3. Stickers & GIFs (Zero Server Processing) ─────────
    async def pro_stickers(self, aid):
        r = await self._rq(aid, functions.messages.GetAllStickersRequest(hash=0))
        sets = []
        for s in getattr(r, 'sets', []) or []:
            sets.append({
                'id': str(s.id),
                'short_name': getattr(s, 'short_name', '') or '',
                'title': getattr(s, 'title', '') or '',
                'count': int(getattr(s, 'count', 0) or 0),
                'animated': bool(getattr(s, 'animated', False)),
                'videos': bool(getattr(s, 'videos', False)),
            })
        return {'sets': sets[:60]}

    async def pro_sticker_set(self, aid, short_name):
        short_name = str(short_name or '').strip()
        if not short_name:
            raise ApiError('Sticker pack name required')
        r = await self._rq(aid, functions.messages.GetStickerSetRequest(
            stickerset=types.InputStickerSetShortName(short_name=short_name), hash=0))
        docs = []
        for d in getattr(r, 'documents', []) or []:
            alt = ''
            for a in getattr(d, 'attributes', []) or []:
                if getattr(a, 'alt', ''):
                    alt = a.alt
                    break
            docs.append({
                'id': str(d.id),
                'access_hash': str(d.access_hash),
                'file_ref': (d.file_reference or b'').hex(),
                'mime': getattr(d, 'mime_type', 'image/webp') or 'image/webp',
                'emoji': alt,
                'size': int(getattr(d, 'size', 0) or 0),
            })
        return {
            'title': getattr(getattr(r, 'set', None), 'title', short_name),
            'short_name': short_name,
            'stickers': docs[:120],
        }

    async def pro_sticker_bytes(self, aid, doc_id, access_hash, file_ref_hex, mime='image/webp'):
        cl = self._cl(aid)
        doc = types.InputDocument(
            id=_int_id(doc_id, 'doc_id'),
            access_hash=_int_id(access_hash, 'access_hash'),
            file_reference=_hex(file_ref_hex),
        )
        buf = io.BytesIO()

        def _cap(done, total):                 # stickers / GIFs are small; never buffer a big file in RAM
            if max(done or 0, total or 0) > 8 * 1024 * 1024:
                raise ApiError('File too large for sticker / GIF preview', 413)

        await cl.download_file(types.InputDocumentFileLocation(
            id=doc.id, access_hash=doc.access_hash, file_reference=doc.file_reference, thumb_size=''),
            buf, progress_callback=_cap)
        # the mime comes from the URL: allow only media types (text/html here would be XSS)
        safe = ('image/webp', 'image/png', 'image/jpeg', 'image/gif', 'video/webm', 'video/mp4',
                'application/x-tgsticker')
        return buf.getvalue(), (mime if mime in safe else 'application/octet-stream')

    async def pro_send_sticker(self, aid, chat, doc_id, access_hash, file_ref_hex, reply_to=0, silent=False):
        peer = await self._peer(aid, chat)
        doc = types.InputDocument(
            id=_int_id(doc_id, 'doc_id'),
            access_hash=_int_id(access_hash, 'access_hash'),
            file_reference=_hex(file_ref_hex),
        )
        media = types.InputMediaDocument(id=doc)
        kw = {'peer': peer, 'media': media, 'message': '', 'silent': bool(silent)}
        if reply_to:
            inp_reply = getattr(types, 'InputReplyToMessage', None)
            if inp_reply:
                kw['reply_to'] = inp_reply(reply_to_msg_id=int(reply_to))
            else:
                kw['reply_to_msg_id'] = int(reply_to)
        await self._rq(aid, functions.messages.SendMediaRequest(**kw), idem=False)
        return {'ok': True}

    async def pro_gifs(self, aid):
        r = await self._rq(aid, functions.messages.GetSavedGifsRequest(hash=0))
        out = []
        for d in getattr(r, 'gifs', []) or []:
            out.append({
                'id': str(d.id),
                'access_hash': str(d.access_hash),
                'file_ref': (d.file_reference or b'').hex(),
                'mime': getattr(d, 'mime_type', 'video/mp4') or 'video/mp4',
                'size': int(getattr(d, 'size', 0) or 0),
            })
        return {'gifs': out[:80]}

    async def pro_save_gif(self, aid, doc_id, access_hash, file_ref_hex, unsave=False):
        doc = types.InputDocument(
            id=_int_id(doc_id, 'doc_id'),
            access_hash=_int_id(access_hash, 'access_hash'),
            file_reference=_hex(file_ref_hex),
        )
        await self._rq(aid, functions.messages.SaveGifRequest(id=doc, unsave=bool(unsave)))
        return {'ok': True}

    # ───────── 4. Forward Options, Read-By, Unread Jumps, Global Search ─────────
    async def pro_forward_opts(self, aid, from_chat, to_chats, msg_ids,
                               drop_author=False, drop_captions=False, silent=False):
        src = await self._peer(aid, from_chat)
        ids = [int(x) for x in (msg_ids or []) if int(x) > 0][:100]
        targets = [int(x) for x in (to_chats or []) if int(x) != 0][:20]
        if not ids or not targets:
            raise ApiError('Select at least one message and one target chat')
        sent = 0
        for tc in targets:
            if sent:
                await asyncio.sleep(0.8)      # pacing: burst forwarding looks like spam
            dst = await self._peer(aid, tc)
            await self._rq(aid, functions.messages.ForwardMessagesRequest(
                from_peer=src,
                id=ids,
                to_peer=dst,
                random_id=[_rid() for _ in ids],
                silent=bool(silent),
                drop_author=bool(drop_author),
                drop_media_captions=bool(drop_captions),
            ), idem=False)
            sent += 1
        return {'ok': True, 'targets': sent, 'count': len(ids)}

    async def pro_read_by(self, aid, chat, msg_id):
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, functions.messages.GetMessageReadParticipantsRequest(
            peer=peer, msg_id=int(msg_id)))
        cl = self._cl(aid)
        users = []
        for item in (r or [])[:50]:
            uid = getattr(item, 'user_id', item)
            dt = getattr(item, 'date', None)
            name = str(uid)
            username = ''
            try:
                u = await cl.get_entity(int(uid))
                name = _nm(u)
                username = getattr(u, 'username', '') or ''
            except Exception:
                pass
            users.append({'id': int(uid), 'name': name, 'username': username, 'date': _iso(dt)})
        return {'users': users}

    async def pro_unread_jumps(self, aid, chat):
        peer = await self._peer(aid, chat)
        mentions = []
        reactions = []
        try:
            rm = await self._rq(aid, functions.messages.GetUnreadMentionsRequest(
                peer=peer, offset_id=0, add_offset=0, limit=30, max_id=0, min_id=0))
            mentions = [int(m.id) for m in (getattr(rm, 'messages', []) or []) if getattr(m, 'id', 0)]
        except Exception:
            pass
        try:
            rr_cls = getattr(functions.messages, 'GetUnreadReactionsRequest', None)
            if rr_cls:
                rr = await self._rq(aid, rr_cls(
                    peer=peer, offset_id=0, add_offset=0, limit=30, max_id=0, min_id=0))
                reactions = [int(m.id) for m in (getattr(rr, 'messages', []) or []) if getattr(m, 'id', 0)]
        except Exception:
            pass
        return {'mentions': mentions, 'reactions': reactions}

    async def pro_global_search(self, aid, q, limit=30):
        q = str(q or '').strip()
        if not q:
            return {'peers': [], 'messages': []}
        peers = []
        msgs = []
        try:
            rc = await self._rq(aid, functions.contacts.SearchRequest(q=q, limit=min(int(limit), 25)))
            seen = set()
            for u in getattr(rc, 'users', []) or []:
                if u.id not in seen:
                    seen.add(u.id)
                    peers.append({
                        'id': int(u.id), 'type': 'bot' if getattr(u, 'bot', False) else 'user',
                        'name': _nm(u), 'username': getattr(u, 'username', '') or '',
                        'verified': bool(getattr(u, 'verified', False)),
                    })
            for c in getattr(rc, 'chats', []) or []:
                cid = utils.get_peer_id(c)
                if cid not in seen:
                    seen.add(cid)
                    peers.append({
                        'id': int(cid),
                        'type': 'channel' if getattr(c, 'broadcast', False) else 'group',
                        'name': getattr(c, 'title', '') or str(cid),
                        'username': getattr(c, 'username', '') or '',
                        'members': int(getattr(c, 'participants_count', 0) or 0),
                        'verified': bool(getattr(c, 'verified', False)),
                    })
        except Exception:
            pass
        try:
            rg = await self._rq(aid, functions.messages.SearchGlobalRequest(
                q=q,
                filter=types.InputMessagesFilterEmpty(),
                min_date=None, max_date=None,
                offset_rate=0, offset_peer=types.InputPeerEmpty(), offset_id=0,
                limit=min(int(limit), 30),
            ))
            chats_map = {utils.get_peer_id(c): getattr(c, 'title', '') for c in (getattr(rg, 'chats', []) or [])}
            users_map = {int(u.id): _nm(u) for u in (getattr(rg, 'users', []) or [])}
            for m in getattr(rg, 'messages', []) or []:
                if not getattr(m, 'id', 0):
                    continue
                pid = utils.get_peer_id(m.peer_id) if getattr(m, 'peer_id', None) else 0
                msgs.append({
                    'id': int(m.id),
                    'chat_id': int(pid),
                    'chat_title': chats_map.get(pid) or users_map.get(pid) or str(pid),
                    'text': _clip(getattr(m, 'message', '') or '', 180),
                    'date': _iso(getattr(m, 'date', None)),
                })
        except Exception:
            pass
        return {'peers': peers, 'messages': msgs}

    # ───────── 5. Saved Messages 2.0 & Shareable Chat Folders ─────────
    async def pro_saved_dialogs(self, aid, limit=40):
        req_cls = getattr(functions.messages, 'GetSavedDialogsRequest', None)
        if not req_cls:
            return {'dialogs': [], 'tags': []}
        r = await self._rq(aid, req_cls(offset_date=0, offset_id=0, offset_peer=types.InputPeerEmpty(),
                                        limit=min(int(limit), 60), hash=0))
        chats_map = {utils.get_peer_id(c): getattr(c, 'title', '') for c in (getattr(r, 'chats', []) or [])}
        users_map = {int(u.id): _nm(u) for u in (getattr(r, 'users', []) or [])}
        msg_map = {int(m.id): _clip(getattr(m, 'message', '') or '[Media]', 120)
                   for m in (getattr(r, 'messages', []) or []) if getattr(m, 'id', 0)}
        out = []
        for d in getattr(r, 'dialogs', []) or []:
            pid = utils.get_peer_id(d.peer) if getattr(d, 'peer', None) else 0
            tid = int(getattr(d, 'top_message', 0) or 0)
            out.append({
                'peer_id': int(pid),
                'title': chats_map.get(pid) or users_map.get(pid) or 'Saved Notes',
                'top_message': tid,
                'preview': msg_map.get(tid, ''),
                'pinned': bool(getattr(d, 'pinned', False)),
            })
        tags = []
        tag_cls = getattr(functions.messages, 'GetSavedReactionTagsRequest', None)
        if tag_cls:
            try:
                tr = await self._rq(aid, tag_cls(hash=0))
                for t in getattr(tr, 'tags', []) or []:
                    em = getattr(getattr(t, 'reaction', None), 'emoticon', '') or '🏷'
                    tags.append({'emoji': em, 'title': getattr(t, 'title', '') or '', 'count': int(getattr(t, 'count', 0) or 0)})
            except Exception:
                pass
        return {'dialogs': out, 'tags': tags}

    async def pro_folder_share(self, aid, folder_id, title=''):
        chatlists_mod = getattr(functions, 'chatlists', None)
        if not chatlists_mod:
            raise ApiError('Shareable folders require a newer Telethon version')
        # Resolve existing folder peers first
        fl = await self._rq(aid, functions.messages.GetDialogFiltersRequest())
        fobj = None
        for f in (getattr(fl, 'filters', fl) or []):
            if int(getattr(f, 'id', 0) or 0) == int(folder_id):
                fobj = f
                break
        if not fobj:
            raise ApiError('Folder not found')
        peers = list(getattr(fobj, 'include_peers', []) or []) + list(getattr(fobj, 'pinned_peers', []) or [])
        if not peers:
            raise ApiError('Add at least one chat to this folder before sharing')
        r = await self._rq(aid, chatlists_mod.ExportChatlistInviteRequest(
            chatlist=types.InputChatlistDialogFilter(filter_id=int(folder_id)),
            title=str(title or getattr(fobj, 'title', '') or 'Shared Folder')[:32],
            peers=peers[:100],
        ))
        inv = getattr(r, 'invite', None)
        return {'ok': True, 'url': getattr(inv, 'url', '') or '', 'title': getattr(inv, 'title', '') or ''}

    async def pro_folder_read_all(self, aid, chat_ids):
        done = 0
        for cid in [int(x) for x in (chat_ids or [])][:40]:
            try:
                peer = await self._peer(aid, cid)
                if is_chan(cid):
                    await self._rq(aid, functions.channels.ReadHistoryRequest(
                        channel=utils.get_input_channel(peer), max_id=0))
                else:
                    await self._rq(aid, functions.messages.ReadHistoryRequest(peer=peer, max_id=0))
                done += 1
                await asyncio.sleep(0.35)
            except ApiError as e:
                if e.code == 429:
                    break
            except Exception:
                pass
        return {'ok': True, 'marked': done}

    # ───────── 6. Group & Channel Pro Management ─────────
    async def pro_stats(self, aid, chat):
        ch = await self._chan(aid, chat)
        def _val(obj):
            if obj is None:
                return None
            return {'current': getattr(obj, 'current', 0), 'previous': getattr(obj, 'previous', 0)}
        try:
            r = await self._rq(aid, functions.stats.GetBroadcastStatsRequest(channel=ch, dark=False))
            return {
                'kind': 'channel',
                'period': {'min': _iso(getattr(getattr(r, 'period', None), 'min_date', None)),
                           'max': _iso(getattr(getattr(r, 'period', None), 'max_date', None))},
                'followers': _val(getattr(r, 'followers', None)),
                'views_per_post': _val(getattr(r, 'views_per_post', None)),
                'shares_per_post': _val(getattr(r, 'shares_per_post', None)),
                'reactions_per_post': _val(getattr(r, 'reactions_per_post', None)),
                'enabled_notifications': {
                    'part': getattr(getattr(r, 'enabled_notifications', None), 'part', 0),
                    'total': getattr(getattr(r, 'enabled_notifications', None), 'total', 0),
                },
            }
        except Exception:
            r = await self._rq(aid, functions.stats.GetMegagroupStatsRequest(channel=ch, dark=False))
            return {
                'kind': 'group',
                'period': {'min': _iso(getattr(getattr(r, 'period', None), 'min_date', None)),
                           'max': _iso(getattr(getattr(r, 'period', None), 'max_date', None))},
                'members': _val(getattr(r, 'members', None)),
                'messages': _val(getattr(r, 'messages', None)),
                'viewers': _val(getattr(r, 'viewers', None)),
                'posters': _val(getattr(r, 'posters', None)),
            }

    async def pro_transfer_owner(self, aid, chat, user_id, password):
        if not password:
            raise ApiError('2FA cloud password is required to transfer ownership')
        ch = await self._chan(aid, chat)
        usr = await self._user(aid, user_id)
        pwd_info = await self._rq(aid, functions.account.GetPasswordRequest())
        if not getattr(pwd_info, 'has_password', False):
            raise ApiError('Enable 2FA cloud password on your account before transferring ownership')
        if not _srp_check:
            raise ApiError('2FA SRP helper unavailable in this Telethon build')
        srp = _srp_check(pwd_info, str(password))
        await self._rq(aid, functions.channels.EditCreatorRequest(channel=ch, user_id=usr, password=srp), idem=False)
        self._forget(aid, chat, dialogs=True)
        return {'ok': True}

    async def pro_boosts(self, aid, chat):
        prem_mod = getattr(functions, 'premium', None)
        if not prem_mod or not hasattr(prem_mod, 'GetBoostsStatusRequest'):
            raise ApiError('Boosts API not available in installed Telethon version')
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, prem_mod.GetBoostsStatusRequest(peer=peer))
        return {
            'level': int(getattr(r, 'level', 0) or 0),
            'boosts': int(getattr(r, 'boosts', 0) or 0),
            'current_level_boosts': int(getattr(r, 'current_level_boosts', 0) or 0),
            'next_level_boosts': int(getattr(r, 'next_level_boosts', 0) or 0),
            'my_boost': bool(getattr(r, 'my_boost', False)),
            'boost_url': getattr(r, 'boost_url', '') or '',
        }

    async def pro_chat_color(self, aid, chat, color_id, bg_emoji_id=0, for_profile=False):
        req_cls = getattr(functions.channels, 'UpdateColorRequest', None)
        if not req_cls:
            raise ApiError('Chat color API not available in installed Telethon version')
        ch = await self._chan(aid, chat)
        kw = {'channel': ch, 'color': int(color_id), 'for_profile': bool(for_profile)}
        if bg_emoji_id:
            kw['background_emoji_id'] = int(bg_emoji_id)
        await self._rq(aid, req_cls(**kw))
        return {'ok': True}

    async def pro_comments(self, aid, chat, msg_id, limit=40):
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, functions.messages.GetRepliesRequest(
            peer=peer, msg_id=int(msg_id), offset_id=0, offset_date=None,
            add_offset=0, limit=min(int(limit), 60), max_id=0, min_id=0, hash=0))
        users = {int(u.id): _nm(u) for u in (getattr(r, 'users', []) or [])}
        chats = {utils.get_peer_id(c): getattr(c, 'title', '') for c in (getattr(r, 'chats', []) or [])}
        out = []
        for m in reversed(getattr(r, 'messages', []) or []):
            if not getattr(m, 'id', 0):
                continue
            fid = utils.get_peer_id(m.from_id) if getattr(m, 'from_id', None) else 0
            out.append({
                'id': int(m.id),
                'sender': users.get(fid) or chats.get(fid) or 'Member',
                'text': getattr(m, 'message', '') or ('[Media]' if getattr(m, 'media', None) else ''),
                'date': _iso(getattr(m, 'date', None)),
                'out': bool(getattr(m, 'out', False)),
            })
        return {'count': int(getattr(r, 'count', len(out)) or len(out)), 'comments': out}

    async def pro_comment_send(self, aid, chat, msg_id, text):
        text = str(text or '').strip()
        if not text:
            raise ApiError('Comment text is empty')
        peer = await self._peer(aid, chat)
        dm = await self._rq(aid, functions.messages.GetDiscussionMessageRequest(peer=peer, msg_id=int(msg_id)))
        dmsgs = getattr(dm, 'messages', []) or []
        if not dmsgs:
            raise ApiError('No discussion group linked to this channel')
        root = dmsgs[0]
        disc_peer = await self._peer(aid, utils.get_peer_id(root.peer_id))
        cl = self._cl(aid)
        m = await cl.send_message(disc_peer, text, reply_to=int(root.id))
        return {'ok': True, 'id': int(getattr(m, 'id', 0) or 0)}

    async def pro_send_as(self, aid, chat):
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, functions.channels.GetSendAsRequest(peer=peer))
        users = {int(u.id): _nm(u) for u in (getattr(r, 'users', []) or [])}
        chats = {utils.get_peer_id(c): getattr(c, 'title', '') for c in (getattr(r, 'chats', []) or [])}
        out = []
        for p in getattr(r, 'peers', []) or []:
            pid = utils.get_peer_id(p.peer) if getattr(p, 'peer', None) else 0
            out.append({
                'id': int(pid),
                'name': users.get(pid) or chats.get(pid) or str(pid),
                'premium': bool(getattr(p, 'premium_required', False)),
            })
        return {'peers': out}

    async def pro_invite_importers(self, aid, chat, link):
        peer = await self._peer(aid, chat)
        r = await self._rq(aid, functions.messages.GetChatInviteImportersRequest(
            peer=peer, link=str(link or ''), offset_date=0, offset_user=types.InputUserEmpty(), limit=50))
        users = {int(u.id): u for u in (getattr(r, 'users', []) or [])}
        out = []
        for imp in getattr(r, 'importers', []) or []:
            u = users.get(int(imp.user_id))
            out.append({
                'user_id': int(imp.user_id),
                'name': _nm(u) if u else str(imp.user_id),
                'username': getattr(u, 'username', '') or '' if u else '',
                'date': _iso(getattr(imp, 'date', None)),
                'requested': bool(getattr(imp, 'requested', False)),
            })
        return {'count': int(getattr(r, 'count', len(out)) or len(out)), 'importers': out}

    async def pro_clean_deleted(self, aid, chat, max_kick=50):
        ch = await self._chan(aid, chat)
        r = await self._rq(aid, functions.channels.GetParticipantsRequest(
            channel=ch, filter=types.ChannelParticipantsRecent(), offset=0, limit=200, hash=0))
        deleted = [u for u in (getattr(r, 'users', []) or []) if getattr(u, 'deleted', False)]
        kicked = 0
        for u in deleted[:max(1, min(int(max_kick or 50), 50))]:
            try:
                rights = types.ChatBannedRights(until_date=int(time.time()) + 60, view_messages=True)
                await self._rq(aid, functions.channels.EditBannedRequest(
                    channel=ch, participant=utils.get_input_peer(u), banned_rights=rights))
                kicked += 1
                await asyncio.sleep(0.8)
            except ApiError as e:
                if e.code == 429:
                    break
            except Exception:
                pass
        return {'ok': True, 'found': len(deleted), 'kicked': kicked}

    async def pro_similar_channels(self, aid, chat):
        req_cls = getattr(functions.channels, 'GetChannelRecommendationsRequest', None)
        if not req_cls:
            return {'channels': []}
        ch = await self._chan(aid, chat)
        r = await self._rq(aid, req_cls(channel=ch))
        out = []
        for c in getattr(r, 'chats', []) or []:
            out.append({
                'id': int(utils.get_peer_id(c)),
                'title': getattr(c, 'title', '') or '',
                'username': getattr(c, 'username', '') or '',
                'members': int(getattr(c, 'participants_count', 0) or 0),
                'verified': bool(getattr(c, 'verified', False)),
            })
        return {'channels': out[:30]}

    # ───────── 7. Stories & Telegram Mini Apps ─────────
    async def pro_stories_full(self, aid):
        st_mod = getattr(functions, 'stories', None)
        if not st_mod or not hasattr(st_mod, 'GetAllStoriesRequest'):
            return {'peers': []}
        r = await self._rq(aid, st_mod.GetAllStoriesRequest(next=False, hidden=False, state=''))
        users = {int(u.id): _nm(u) for u in (getattr(r, 'users', []) or [])}
        chats = {utils.get_peer_id(c): getattr(c, 'title', '') for c in (getattr(r, 'chats', []) or [])}
        out = []
        for ps in getattr(r, 'peer_stories', []) or []:
            pid = utils.get_peer_id(ps.peer) if getattr(ps, 'peer', None) else 0
            items = []
            for s in getattr(ps, 'stories', []) or []:
                if not getattr(s, 'id', 0):
                    continue
                views = getattr(s, 'views', None)
                items.append({
                    'id': int(s.id),
                    'caption': getattr(s, 'caption', '') or '',
                    'date': _iso(getattr(s, 'date', None)),
                    'expire': _iso(getattr(s, 'expire_date', None)),
                    'views': int(getattr(views, 'views_count', 0) or 0) if views else 0,
                    'reactions': int(getattr(views, 'reactions_count', 0) or 0) if views else 0,
                })
            if items:
                out.append({
                    'peer_id': int(pid),
                    'name': users.get(pid) or chats.get(pid) or str(pid),
                    'stories': items,
                })
        return {'peers': out[:50]}

    async def pro_story_react(self, aid, peer_id, story_id, emoji='❤️'):
        st_mod = getattr(functions, 'stories', None)
        if not st_mod or not hasattr(st_mod, 'SendReactionRequest'):
            raise ApiError('Stories reaction API unavailable')
        peer = await self._peer(aid, peer_id)
        react = types.ReactionEmoji(emoticon=str(emoji or '❤️'))
        await self._rq(aid, st_mod.SendReactionRequest(peer=peer, story_id=int(story_id), reaction=react))
        return {'ok': True}

    async def pro_story_post(self, aid, file_bytes, filename, caption='', period=86400, privacy='everybody'):
        st_mod = getattr(functions, 'stories', None)
        if not st_mod or not hasattr(st_mod, 'SendStoryRequest'):
            raise ApiError('Story posting requires a newer Telethon version')
        cl = self._cl(aid)
        if not file_bytes:
            raise ApiError('Uploaded story file is empty')
        bio = io.BytesIO(file_bytes)
        bio.name = filename or 'story.jpg'
        up = await cl.upload_file(bio)
        is_vid = str(filename or '').lower().endswith(('.mp4', '.mov', '.webm'))
        media = (types.InputMediaUploadedDocument(file=up, mime_type='video/mp4', attributes=[])
                 if is_vid else types.InputMediaUploadedPhoto(file=up))
        rule = (types.InputPrivacyValueAllowAll() if privacy == 'everybody'
                else types.InputPrivacyValueAllowContacts() if privacy == 'contacts'
                else types.InputPrivacyValueDisallowAll())
        await self._rq(aid, st_mod.SendStoryRequest(
            peer=types.InputPeerSelf(),
            media=media,
            caption=str(caption or '')[:200],
            privacy_rules=[rule],
            period=int(period or 86400),
        ), idem=False)
        return {'ok': True}

    async def pro_webapp(self, aid, bot_id, chat_id=0, url=''):
        bot = await self._user(aid, bot_id)
        peer = await self._peer(aid, chat_id) if chat_id else bot
        req_cls = getattr(functions.messages, 'RequestWebViewRequest', None)
        if not req_cls:
            raise ApiError('Mini Apps API not available in installed Telethon version')
        r = await self._rq(aid, req_cls(
            peer=peer, bot=bot, platform='web',
            url=str(url or '') or None, from_bot_menu=not bool(url),
        ))
        return {'ok': True, 'url': getattr(r, 'url', '') or '', 'query_id': str(getattr(r, 'query_id', 0) or '')}

    # ───────── 8. Privacy, Security, Global Auto-Delete, Blocked, User Photos ─────────
    async def pro_get_privacy(self, aid):
        rules = {}
        for k, cls_name in _PRIVACY_KEYS.items():
            cls = getattr(types, cls_name, None)
            if not cls:
                continue
            try:
                r = await self._rq(aid, functions.account.GetPrivacyRequest(key=cls()))
                rules[k] = _priv_rule_name(getattr(r, 'rules', []))
            except Exception:
                rules[k] = 'unknown'
        ttl = 0
        try:
            rt = await self._rq(aid, functions.messages.GetDefaultHistoryTTLRequest())
            ttl = int(getattr(rt, 'period', 0) or 0)
        except Exception:
            pass
        acc_ttl = 0
        try:
            ra = await self._rq(aid, functions.account.GetAccountTTLRequest())
            acc_ttl = int(getattr(ra, 'days', 0) or 0)
        except Exception:
            pass
        return {'privacy': rules, 'global_ttl': ttl, 'account_ttl_days': acc_ttl}

    async def pro_set_privacy(self, aid, key, rule):
        cls_name = _PRIVACY_KEYS.get(str(key or ''))
        cls = getattr(types, cls_name, None) if cls_name else None
        if not cls:
            raise ApiError(f'Unknown privacy setting: {key}')
        val = (types.InputPrivacyValueAllowAll() if rule == 'everybody'
               else types.InputPrivacyValueAllowContacts() if rule == 'contacts'
               else types.InputPrivacyValueDisallowAll())
        await self._rq(aid, functions.account.SetPrivacyRequest(key=cls(), rules=[val]))
        return {'ok': True, 'key': key, 'rule': rule}

    async def pro_set_global_ttl(self, aid, period):
        await self._rq(aid, functions.messages.SetDefaultHistoryTTLRequest(period=int(period or 0)))
        return {'ok': True, 'period': int(period or 0)}

    async def pro_blocked(self, aid):
        r = await self._rq(aid, functions.contacts.GetBlockedRequest(offset=0, limit=100))
        users = {int(u.id): u for u in (getattr(r, 'users', []) or [])}
        out = []
        for b in getattr(r, 'blocked', []) or []:
            pid = utils.get_peer_id(b.peer_id) if getattr(b, 'peer_id', None) else 0
            u = users.get(pid)
            out.append({
                'id': int(pid),
                'name': _nm(u) if u else str(pid),
                'username': getattr(u, 'username', '') or '' if u else '',
                'date': _iso(getattr(b, 'date', None)),
            })
        return {'blocked': out}

    async def pro_unblock(self, aid, user_id):
        peer = await self._peer(aid, user_id)
        await self._rq(aid, functions.contacts.UnblockRequest(id=peer))
        return {'ok': True}

    async def pro_user_photos(self, aid, user_id):
        usr = await self._user(aid, user_id)
        r = await self._rq(aid, functions.photos.GetUserPhotosRequest(
            user_id=usr, offset=0, max_id=0, limit=20))
        out = []
        for p in getattr(r, 'photos', []) or []:
            out.append({'id': str(getattr(p, 'id', 0)), 'date': _iso(getattr(p, 'date', None))})
        return {'count': len(out), 'photos': out}


def register(bp, api, get_m, _acc, _int, _json, jsonify, request):
    """Attach /app/api/pro/* endpoints onto tgweb's Blueprint."""
    def call(coro, timeout=35):
        return get_m().call(coro, timeout)

    # 1. Cloud Drafts
    @bp.get('/api/pro/draft')
    @api
    def pro_get_draft():
        return jsonify(call(get_m().pro_get_draft(_acc(), _int('chat'))))

    @bp.post('/api/pro/draft')
    @api
    def pro_save_draft():
        d = _json()
        return jsonify(call(get_m().pro_save_draft(
            _acc(d), _int('chat', src=d), d.get('text', ''),
            _int('reply_to', 0, src=d) if d.get('reply_to') else 0,
            bool(d.get('no_webpage')),
            _int('top_msg_id', 0, src=d) if d.get('top_msg_id') else 0,
        )))

    # 2. Rich Send, Special Send & Effects
    @bp.post('/api/pro/send_rich')
    @api
    def pro_send_rich():
        d = _json()
        return jsonify(call(get_m().pro_send_rich(
            _acc(d), _int('chat', src=d), d.get('text', ''),
            parse_mode=str(d.get('parse_mode', 'html')),
            reply_to=_int('reply_to', 0, src=d) if d.get('reply_to') else 0,
            quote_text=str(d.get('quote_text', '') or ''),
            silent=bool(d.get('silent')),
            no_webpage=bool(d.get('no_webpage')),
            invert_media=bool(d.get('invert_media')),
            schedule_ts=int(d.get('schedule_ts') or 0),
            schedule_online=bool(d.get('schedule_online')),
            effect=int(d.get('effect') or 0),
            send_as=int(d.get('send_as') or 0),
            top_msg_id=int(d.get('top_msg_id') or 0),
        )))

    @bp.post('/api/pro/send_special')
    @api
    def pro_send_special():
        d = _json()
        return jsonify(call(get_m().pro_send_special(
            _acc(d), _int('chat', src=d), str(d.get('kind', '')), d.get('data') or {})))


    @bp.post('/api/pro/send_media_opts')
    @api
    def pro_send_media_opts():
        f = request.files.get('file')
        if not f:
            raise ApiError('Select a file to send')
        raw = f.read()
        return jsonify(call(get_m().pro_send_media_opts(
            _acc(), _int('chat'), raw, f.filename or 'media.jpg',
            caption=request.form.get('caption', ''),
            spoiler=request.form.get('spoiler') in ('1', 'true', 'True'),
            ttl_seconds=int(request.form.get('ttl_seconds') or 0),
            force_document=request.form.get('force_document') in ('1', 'true', 'True'),
            invert_media=request.form.get('invert_media') in ('1', 'true', 'True'),
            silent=request.form.get('silent') in ('1', 'true', 'True'),
            reply_to=int(request.form.get('reply_to') or 0),
        ), 90))

    @bp.get('/api/pro/effects')
    @api
    def pro_effects():
        return jsonify(call(get_m().pro_effects(_acc())))

    # 3. Stickers & GIFs
    @bp.get('/api/pro/stickers')
    @api
    def pro_stickers():
        return jsonify(call(get_m().pro_stickers(_acc())))

    @bp.get('/api/pro/sticker_set')
    @api
    def pro_sticker_set():
        return jsonify(call(get_m().pro_sticker_set(_acc(), request.values.get('short_name', ''))))

    @bp.get('/api/pro/sticker_file')
    @api
    def pro_sticker_file():
        v = request.values
        raw, mime = call(get_m().pro_sticker_bytes(
            _acc(), v.get('id', '0'), v.get('ah', '0'), v.get('ref', ''), v.get('mime', 'image/webp')), 30)
        from flask import Response
        return Response(raw, mimetype=mime, headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff',
                                                       'Content-Security-Policy': "default-src 'none'; sandbox"})

    @bp.post('/api/pro/sticker/send')
    @api
    def pro_sticker_send():
        d = _json()
        return jsonify(call(get_m().pro_send_sticker(
            _acc(d), _int('chat', src=d), d.get('id'), d.get('access_hash'), d.get('file_ref', ''),
            _int('reply_to', 0, src=d) if d.get('reply_to') else 0, bool(d.get('silent')))))

    @bp.get('/api/pro/gifs')
    @api
    def pro_gifs():
        return jsonify(call(get_m().pro_gifs(_acc())))

    @bp.post('/api/pro/gif/save')
    @api
    def pro_gif_save():
        d = _json()
        return jsonify(call(get_m().pro_save_gif(
            _acc(d), d.get('id'), d.get('access_hash'), d.get('file_ref', ''), bool(d.get('unsave')))))

    # 4. Forward Options, Read-By, Unread Jumps, Global Search
    @bp.post('/api/pro/forward_opts')
    @api
    def pro_forward_opts():
        d = _json()
        return jsonify(call(get_m().pro_forward_opts(
            _acc(d), _int('from_chat', src=d), d.get('to_chats') or [], d.get('msg_ids') or [],
            bool(d.get('drop_author')), bool(d.get('drop_captions')), bool(d.get('silent'))), 60))

    @bp.get('/api/pro/read_by')
    @api
    def pro_read_by():
        return jsonify(call(get_m().pro_read_by(_acc(), _int('chat'), _int('msg_id'))))

    @bp.get('/api/pro/unread_jumps')
    @api
    def pro_unread_jumps():
        return jsonify(call(get_m().pro_unread_jumps(_acc(), _int('chat'))))

    @bp.get('/api/pro/global_search')
    @api
    def pro_global_search():
        v = request.values
        return jsonify(call(get_m().pro_global_search(_acc(), v.get('q', ''), int(v.get('limit') or 30)), 25))

    # 5. Saved Messages 2.0 & Shareable Folders
    @bp.get('/api/pro/saved_dialogs')
    @api
    def pro_saved_dialogs():
        return jsonify(call(get_m().pro_saved_dialogs(_acc(), int(request.values.get('limit') or 40))))

    @bp.post('/api/pro/folder_share')
    @api
    def pro_folder_share():
        d = _json()
        return jsonify(call(get_m().pro_folder_share(_acc(d), _int('folder_id', src=d), d.get('title', ''))))

    @bp.post('/api/pro/folder_read_all')
    @api
    def pro_folder_read_all():
        d = _json()
        return jsonify(call(get_m().pro_folder_read_all(_acc(d), d.get('chat_ids') or []), 60))

    # 6. Group & Channel Pro Management
    @bp.get('/api/pro/stats')
    @api
    def pro_stats():
        return jsonify(call(get_m().pro_stats(_acc(), _int('chat'))))

    @bp.post('/api/pro/transfer_owner')
    @api
    def pro_transfer_owner():
        d = _json()
        return jsonify(call(get_m().pro_transfer_owner(
            _acc(d), _int('chat', src=d), _int('user_id', src=d), str(d.get('password', '')))))

    @bp.get('/api/pro/boosts')
    @api
    def pro_boosts():
        return jsonify(call(get_m().pro_boosts(_acc(), _int('chat'))))

    @bp.post('/api/pro/chat_color')
    @api
    def pro_chat_color():
        d = _json()
        return jsonify(call(get_m().pro_chat_color(
            _acc(d), _int('chat', src=d), int(d.get('color_id') or 0),
            int(d.get('bg_emoji_id') or 0), bool(d.get('for_profile')))))

    @bp.get('/api/pro/comments')
    @api
    def pro_comments():
        return jsonify(call(get_m().pro_comments(
            _acc(), _int('chat'), _int('msg_id'), int(request.values.get('limit') or 40))))

    @bp.post('/api/pro/comment_send')
    @api
    def pro_comment_send():
        d = _json()
        return jsonify(call(get_m().pro_comment_send(
            _acc(d), _int('chat', src=d), _int('msg_id', src=d), d.get('text', ''))))

    @bp.get('/api/pro/send_as')
    @api
    def pro_send_as():
        return jsonify(call(get_m().pro_send_as(_acc(), _int('chat'))))

    @bp.get('/api/pro/invite_importers')
    @api
    def pro_invite_importers():
        return jsonify(call(get_m().pro_invite_importers(_acc(), _int('chat'), request.values.get('link', ''))))

    @bp.post('/api/pro/clean_deleted')
    @api
    def pro_clean_deleted():
        d = _json()
        return jsonify(call(get_m().pro_clean_deleted(_acc(d), _int('chat', src=d), int(d.get('max_kick') or 50)), 60))

    @bp.get('/api/pro/similar_channels')
    @api
    def pro_similar_channels():
        return jsonify(call(get_m().pro_similar_channels(_acc(), _int('chat'))))

    # 7. Stories & Mini Apps
    @bp.get('/api/pro/stories_full')
    @api
    def pro_stories_full():
        return jsonify(call(get_m().pro_stories_full(_acc())))

    @bp.post('/api/pro/story_react')
    @api
    def pro_story_react():
        d = _json()
        return jsonify(call(get_m().pro_story_react(
            _acc(d), _int('peer_id', src=d), _int('story_id', src=d), d.get('emoji', '❤️'))))

    @bp.post('/api/pro/story_post')
    @api
    def pro_story_post():
        f = request.files.get('file')
        if not f:
            raise ApiError('Upload a photo or video for the story')
        raw = f.read()
        return jsonify(call(get_m().pro_story_post(
            _acc(), raw, f.filename or 'story.jpg',
            request.form.get('caption', ''),
            int(request.form.get('period') or 86400),
            request.form.get('privacy', 'everybody'),
        ), 60))

    @bp.post('/api/pro/webapp')
    @api
    def pro_webapp():
        d = _json()
        return jsonify(call(get_m().pro_webapp(
            _acc(d), _int('bot_id', src=d),
            _int('chat_id', 0, src=d) if d.get('chat_id') else 0,
            str(d.get('url', '') or ''))))

    # 8. Privacy, Security, Global Auto-Delete, Blocked, User Photos
    @bp.get('/api/pro/privacy')
    @api
    def pro_get_privacy():
        return jsonify(call(get_m().pro_get_privacy(_acc())))

    @bp.post('/api/pro/privacy')
    @api
    def pro_set_privacy():
        d = _json()
        return jsonify(call(get_m().pro_set_privacy(_acc(d), d.get('key', ''), d.get('rule', 'contacts'))))

    @bp.post('/api/pro/global_ttl')
    @api
    def pro_set_global_ttl():
        d = _json()
        return jsonify(call(get_m().pro_set_global_ttl(_acc(d), int(d.get('period') or 0))))

    @bp.get('/api/pro/blocked')
    @api
    def pro_blocked():
        return jsonify(call(get_m().pro_blocked(_acc())))

    @bp.post('/api/pro/unblock')
    @api
    def pro_unblock():
        d = _json()
        return jsonify(call(get_m().pro_unblock(_acc(d), _int('user_id', src=d))))

    @bp.get('/api/pro/user_photos')
    @api
    def pro_user_photos():
        return jsonify(call(get_m().pro_user_photos(_acc(), _int('user_id'))))
