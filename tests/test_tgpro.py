"""Comprehensive mock-data unit & integration tests for tgpro.py and tgpro_ui.py."""
import asyncio
import datetime
import types as pytypes
import unittest
from unittest.mock import patch

import tgpro
import tgpro_ui
import tgui
from tgmanage import ApiError


def _ns(**kw):
    return pytypes.SimpleNamespace(**kw)


def _build_mock_telethon():
    """Creates a realistic fake telethon (functions, types, utils) for offline testing."""
    def _mk_cls(name):
        def _init(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)
        return type(name, (), {'__init__': _init})

    # functions namespaces
    fn_messages = _ns(**{
        n: _mk_cls(n) for n in [
            'SaveDraftRequest', 'GetPeerDialogsRequest', 'SendMessageRequest',
            'SendMediaRequest', 'GetAvailableEffectsRequest', 'GetAllStickersRequest',
            'GetStickerSetRequest', 'GetSavedGifsRequest', 'SaveGifRequest',
            'ForwardMessagesRequest', 'GetMessageReadParticipantsRequest',
            'GetUnreadMentionsRequest', 'GetUnreadReactionsRequest',
            'SearchGlobalRequest', 'GetSavedDialogsRequest', 'GetSavedReactionTagsRequest',
            'GetDialogFiltersRequest', 'ReadHistoryRequest', 'GetRepliesRequest',
            'GetDiscussionMessageRequest', 'GetChatInviteImportersRequest',
            'RequestWebViewRequest', 'GetDefaultHistoryTTLRequest', 'SetDefaultHistoryTTLRequest',
        ]
    })
    fn_contacts = _ns(**{n: _mk_cls(n) for n in ['SearchRequest', 'GetBlockedRequest', 'UnblockRequest']})
    fn_channels = _ns(**{n: _mk_cls(n) for n in [
        'ReadHistoryRequest', 'EditCreatorRequest', 'UpdateColorRequest',
        'GetSendAsRequest', 'GetParticipantsRequest', 'EditBannedRequest',
        'GetChannelRecommendationsRequest',
    ]})
    fn_stats = _ns(**{n: _mk_cls(n) for n in ['GetBroadcastStatsRequest', 'GetMegagroupStatsRequest']})
    fn_account = _ns(**{n: _mk_cls(n) for n in [
        'GetPasswordRequest', 'GetPrivacyRequest', 'SetPrivacyRequest', 'GetAccountTTLRequest',
    ]})
    fn_premium = _ns(GetBoostsStatusRequest=_mk_cls('GetBoostsStatusRequest'))
    fn_chatlists = _ns(ExportChatlistInviteRequest=_mk_cls('ExportChatlistInviteRequest'))
    fn_stories = _ns(**{n: _mk_cls(n) for n in ['GetAllStoriesRequest', 'SendReactionRequest', 'SendStoryRequest']})
    fn_photos = _ns(GetUserPhotosRequest=_mk_cls('GetUserPhotosRequest'))

    fake_functions = _ns(
        messages=fn_messages, contacts=fn_contacts, channels=fn_channels,
        stats=fn_stats, account=fn_account, premium=fn_premium,
        chatlists=fn_chatlists, stories=fn_stories, photos=fn_photos,
    )

    fake_types = _ns(**{
        n: _mk_cls(n) for n in [
            'InputReplyToMessage', 'InputDialogPeer', 'InputMediaDice', 'InputMediaContact',
            'InputGeoPoint', 'InputMediaGeoPoint', 'InputMediaVenue', 'TextWithEntities',
            'PollAnswer', 'Poll', 'InputMediaPoll', 'InputStickerSetShortName',
            'InputDocument', 'InputDocumentFileLocation', 'InputMediaDocument',
            'InputMessagesFilterEmpty', 'InputPeerEmpty', 'InputChatlistDialogFilter',
            'InputUserEmpty', 'ChannelParticipantsRecent', 'ChatBannedRights',
            'ReactionEmoji', 'InputMediaUploadedPhoto', 'InputMediaUploadedDocument',
            'InputPrivacyValueAllowAll', 'InputPrivacyValueAllowContacts',
            'InputPrivacyValueDisallowAll', 'InputPeerSelf',
            'InputPrivacyKeyStatusTimestamp', 'InputPrivacyKeyPhoneNumber',
            'InputPrivacyKeyProfilePhoto', 'InputPrivacyKeyForwards',
            'InputPrivacyKeyPhoneCall', 'InputPrivacyKeyChatInvite',
            'InputPrivacyKeyVoiceMessages', 'InputPrivacyKeyAbout', 'InputPrivacyKeyBirthday',
        ]
    })

    fake_utils = _ns(
        get_peer_id=lambda p: getattr(p, 'id', getattr(p, 'channel_id', getattr(p, 'user_id', 100))),
        get_input_channel=lambda p: p,
        get_input_peer=lambda p: p,
    )
    return fake_functions, fake_types, fake_utils


class _FakeClient:
    async def get_entity(self, uid):
        return _ns(id=uid, first_name=f'User{uid}', last_name='', username=f'user{uid}')

    async def download_file(self, loc, buf, **kw):
        buf.write(b'FAKE_WEBP_BYTES')

    async def send_message(self, peer, text, reply_to=None):
        return _ns(id=777, message=text)

    async def upload_file(self, bio):
        return _ns(id=999, name=getattr(bio, 'name', 'file.jpg'))


class _MockManager(tgpro.ProMixin):
    def __init__(self):
        self.client = _FakeClient()
        self.calls = []

    def call(self, coro, timeout=30):
        return asyncio.run(coro)

    def _cl(self, aid):
        return self.client

    async def _peer(self, aid, chat):
        return _ns(id=int(chat))

    async def _chan(self, aid, chat):
        return _ns(channel_id=int(chat))

    async def _user(self, aid, uid):
        return _ns(user_id=int(uid))

    def _forget(self, aid, chat, dialogs=False):
        pass

    async def _rq(self, aid, req, wait=4, idem=True):
        name = type(req).__name__
        self.calls.append((name, req))
        now = datetime.datetime(2026, 12, 21, 12, 0, 0)

        if name == 'GetPeerDialogsRequest':
            DraftMessage = type('DraftMessage', (), {})
            dr = DraftMessage()
            dr.message = 'Synced cloud draft!'
            dr.no_webpage = True
            dr.reply_to = _ns(reply_to_msg_id=42)
            dr.date = now
            return _ns(dialogs=[_ns(draft=dr)])
        if name == 'SendMessageRequest':
            return _ns(updates=[_ns(message=_ns(id=501))])
        if name == 'GetAvailableEffectsRequest':
            return _ns(effects=[_ns(id=11, emoticon='🔥', premium_required=False)])
        if name == 'GetAllStickersRequest':
            return _ns(sets=[_ns(id=1, short_name='cats_pack', title='Cats', count=20, animated=True, videos=False)])
        if name == 'GetStickerSetRequest':
            return _ns(set=_ns(title='Cats'), documents=[
                _ns(id=101, access_hash=202, file_reference=b'\xaa\xbb', mime_type='image/webp',
                    attributes=[_ns(alt='🐱')], size=12345)
            ])
        if name == 'GetSavedGifsRequest':
            return _ns(gifs=[_ns(id=301, access_hash=402, file_reference=b'\xcc', mime_type='video/mp4', size=54321)])
        if name == 'GetMessageReadParticipantsRequest':
            return [_ns(user_id=55, date=now)]
        if name in ('GetUnreadMentionsRequest', 'GetUnreadReactionsRequest'):
            return _ns(messages=[_ns(id=88), _ns(id=99)])
        if name == 'SearchRequest':
            return _ns(
                users=[_ns(id=10, first_name='Alice', last_name='', username='alice', bot=False, verified=True)],
                chats=[_ns(id=-100123, title='Tech News', username='technews', broadcast=True, participants_count=5000, verified=True)],
            )
        if name == 'SearchGlobalRequest':
            return _ns(
                chats=[_ns(id=-100123, title='Tech News')],
                users=[],
                messages=[_ns(id=77, peer_id=_ns(id=-100123), message='Hello #python', date=now)],
            )
        if name == 'GetSavedDialogsRequest':
            return _ns(
                chats=[_ns(id=-100555, title='Study Notes')],
                users=[],
                messages=[_ns(id=12, message='Important formula')],
                dialogs=[_ns(peer=_ns(id=-100555), top_message=12, pinned=True)],
            )
        if name == 'GetSavedReactionTagsRequest':
            return _ns(tags=[_ns(reaction=_ns(emoticon='⭐'), title='Important', count=4)])
        if name == 'GetDialogFiltersRequest':
            return _ns(filters=[_ns(id=2, title='Work', include_peers=[_ns(id=-100123)], pinned_peers=[])])
        if name == 'ExportChatlistInviteRequest':
            return _ns(invite=_ns(url='https://t.me/addlist/abc123', title='Work'))
        if name == 'GetBroadcastStatsRequest':
            return _ns(
                period=_ns(min_date=now, max_date=now),
                followers=_ns(current=1200, previous=1100),
                views_per_post=_ns(current=450, previous=400),
                shares_per_post=_ns(current=30, previous=25),
                reactions_per_post=_ns(current=80, previous=70),
                enabled_notifications=_ns(part=600, total=1200),
            )
        if name == 'GetPasswordRequest':
            return _ns(has_password=True)
        if name == 'GetBoostsStatusRequest':
            return _ns(level=3, boosts=12, current_level_boosts=10, next_level_boosts=15, my_boost=False, boost_url='https://t.me/boost/test')
        if name == 'GetRepliesRequest':
            return _ns(count=1, users=[_ns(id=5, first_name='Bob', last_name='')], chats=[],
                       messages=[_ns(id=901, from_id=_ns(id=5), message='Nice post!', date=now, out=False)])
        if name == 'GetDiscussionMessageRequest':
            return _ns(messages=[_ns(id=900, peer_id=_ns(id=-100999))])
        if name == 'GetSendAsRequest':
            return _ns(users=[_ns(id=1, first_name='Me', last_name='')], chats=[_ns(id=-100123, title='My Channel')],
                       peers=[_ns(peer=_ns(id=-100123), premium_required=False)])
        if name == 'GetChatInviteImportersRequest':
            return _ns(count=1, users=[_ns(id=7, first_name='Ravi', last_name='', username='ravi')],
                       importers=[_ns(user_id=7, date=now, requested=False)])
        if name == 'GetParticipantsRequest':
            return _ns(users=[_ns(id=66, deleted=True), _ns(id=67, deleted=False)])
        if name == 'GetChannelRecommendationsRequest':
            return _ns(chats=[_ns(id=-100888, title='Python Daily', username='pydaily', participants_count=9000, verified=False)])
        if name == 'GetAllStoriesRequest':
            return _ns(users=[_ns(id=9, first_name='Neha', last_name='')], chats=[],
                       peer_stories=[_ns(peer=_ns(id=9), stories=[_ns(id=3, caption='Morning!', date=now, expire_date=now, views=_ns(views_count=20, reactions_count=5))])])
        if name == 'RequestWebViewRequest':
            return _ns(url='https://miniapp.example.com/?tgWebAppData=xyz', query_id=12345)
        if name == 'GetPrivacyRequest':
            AllowContacts = type('PrivacyValueAllowContacts', (), {})
            return _ns(rules=[AllowContacts()])
        if name == 'GetDefaultHistoryTTLRequest':
            return _ns(period=86400)
        if name == 'GetAccountTTLRequest':
            return _ns(days=180)
        if name == 'GetBlockedRequest':
            return _ns(users=[_ns(id=44, first_name='Spammer', last_name='', username='spam')],
                       blocked=[_ns(peer_id=_ns(id=44), date=now)])
        if name == 'GetUserPhotosRequest':
            return _ns(photos=[_ns(id=5001, date=now), _ns(id=5002, date=now)])
        return _ns(ok=True)


class _FakeBlueprint:
    def __init__(self):
        self.routes = {}

    def get(self, path, **_kw):
        def dec(fn):
            self.routes[('GET', path)] = fn
            return fn
        return dec

    def post(self, path, **_kw):
        def dec(fn):
            self.routes[('POST', path)] = fn
            return fn
        return dec


class TestTgProFullMockSuite(unittest.TestCase):
    def setUp(self):
        self.fns, self.tps, self.uts = _build_mock_telethon()
        self.mgr = _MockManager()
        self.p1 = patch.object(tgpro, 'functions', self.fns)
        self.p2 = patch.object(tgpro, 'types', self.tps)
        self.p3 = patch.object(tgpro, 'utils', self.uts)
        self.p4 = patch.object(tgpro, '_srp_check', lambda info, pwd: f'srp:{pwd}')
        self.p1.start(); self.p2.start(); self.p3.start(); self.p4.start()

    def tearDown(self):
        self.p1.stop(); self.p2.stop(); self.p3.stop(); self.p4.stop()

    def test_ui_injection_and_fixed_selectors(self):
        self.assertIn('#pro-picker', tgui.UI_PAGE)
        self.assertIn('popMenu(', tgui.UI_PAGE)
        self.assertIn('allDialogs()', tgui.UI_PAGE)
        self.assertNotIn('S.dialogs', tgpro_ui.PRO_JS)
        self.assertNotIn('#lbc img', tgpro_ui.PRO_JS)
        self.assertIn('#lb img', tgpro_ui.PRO_JS)

    def test_all_pro_mixin_methods_with_mock_data(self):
        m = self.mgr
        run = lambda coro: asyncio.run(coro)

        # 1. Cloud drafts
        self.assertTrue(run(m.pro_save_draft(1, 100, 'hello', reply_to=5))['ok'])
        dr = run(m.pro_get_draft(1, 100))
        self.assertEqual(dr['text'], 'Synced cloud draft!')
        self.assertEqual(dr['reply_to'], 42)

        # 2. Rich send + Send When Online + Special sends + Effects
        sr = run(m.pro_send_rich(1, 100, '<b>Hi</b>', schedule_online=True, quote_text='part', effect=11, send_as=-100123))
        self.assertEqual(sr['id'], 501)
        self.assertTrue(sr['scheduled'])
        self.assertEqual(run(m.pro_send_special(1, 100, 'dice', {'emoticon': '🎯'}))['emoticon'], '🎯')
        self.assertTrue(run(m.pro_send_special(1, 100, 'contact', {'phone': '+919999999999', 'first_name': 'Akshay'}))['ok'])
        self.assertTrue(run(m.pro_send_special(1, 100, 'geo', {'lat': 19.07, 'lon': 72.87, 'title': 'Mumbai'}))['ok'])
        self.assertTrue(run(m.pro_send_special(1, 100, 'quiz', {'question': '2+2?', 'options': ['3', '4'], 'correct': 1, 'solution': 'Basic math'}))['ok'])
        self.assertTrue(run(m.pro_send_special(1, 100, 'checklist', {'title': 'Tasks', 'items': ['Deploy', 'Test']}))['ok'])
        self.assertEqual(run(m.pro_effects(1))['effects'][0]['emoticon'], '🔥')

        # 3. Stickers & GIFs
        self.assertEqual(run(m.pro_stickers(1))['sets'][0]['short_name'], 'cats_pack')
        ss = run(m.pro_sticker_set(1, 'cats_pack'))
        self.assertEqual(ss['stickers'][0]['file_ref'], 'aabb')
        raw, mime = run(m.pro_sticker_bytes(1, 101, 202, 'aabb', 'image/webp'))
        self.assertEqual(raw, b'FAKE_WEBP_BYTES')
        self.assertEqual(mime, 'image/webp')
        self.assertTrue(run(m.pro_send_sticker(1, 100, 101, 202, 'aabb'))['ok'])
        self.assertEqual(len(run(m.pro_gifs(1))['gifs']), 1)
        self.assertTrue(run(m.pro_save_gif(1, 301, 402, 'cc'))['ok'])

        # 4. Forward options, Read-By, Unread Jumps, Global Search
        fw = run(m.pro_forward_opts(1, -100123, [100, 200], [10, 11], drop_author=True, drop_captions=True))
        self.assertEqual(fw, {'ok': True, 'targets': 2, 'count': 2})
        self.assertEqual(run(m.pro_read_by(1, -100123, 10))['users'][0]['id'], 55)
        uj = run(m.pro_unread_jumps(1, -100123))
        self.assertEqual(uj['mentions'], [88, 99])
        gs = run(m.pro_global_search(1, 'python'))
        self.assertEqual(len(gs['peers']), 2)
        self.assertEqual(len(gs['messages']), 1)

        # 5. Saved 2.0 & Folders
        sv = run(m.pro_saved_dialogs(1))
        self.assertEqual(sv['dialogs'][0]['title'], 'Study Notes')
        self.assertEqual(sv['tags'][0]['emoji'], '⭐')
        self.assertEqual(run(m.pro_folder_share(1, 2, 'Work'))['url'], 'https://t.me/addlist/abc123')
        self.assertEqual(run(m.pro_folder_read_all(1, [100, -100123]))['marked'], 2)

        # 6. Group & Channel Pro Management
        st = run(m.pro_stats(1, -100123))
        self.assertEqual(st['followers']['current'], 1200)
        self.assertTrue(run(m.pro_transfer_owner(1, -100123, 55, 'secret2fa'))['ok'])
        self.assertEqual(run(m.pro_boosts(1, -100123))['level'], 3)
        self.assertTrue(run(m.pro_chat_color(1, -100123, 3))['ok'])
        self.assertEqual(run(m.pro_comments(1, -100123, 10))['comments'][0]['sender'], 'Bob')
        self.assertEqual(run(m.pro_comment_send(1, -100123, 10, 'Great!'))['id'], 777)
        self.assertEqual(run(m.pro_send_as(1, -100123))['peers'][0]['name'], 'My Channel')
        self.assertEqual(run(m.pro_invite_importers(1, -100123, 'https://t.me/+abc'))['importers'][0]['username'], 'ravi')
        cln = run(m.pro_clean_deleted(1, -100123))
        self.assertEqual((cln['found'], cln['kicked']), (1, 1))
        self.assertEqual(run(m.pro_similar_channels(1, -100123))['channels'][0]['username'], 'pydaily')

        # 7. Stories & Mini Apps
        self.assertEqual(run(m.pro_stories_full(1))['peers'][0]['name'], 'Neha')
        self.assertTrue(run(m.pro_story_react(1, 9, 3, '🔥'))['ok'])
        self.assertTrue(run(m.pro_story_post(1, b'JPGDATA', 'pic.jpg', 'Hi'))['ok'])
        self.assertIn('miniapp.example.com', run(m.pro_webapp(1, 99, 100))['url'])

        # 8. Privacy, Security, Blocked, User Photos
        pr = run(m.pro_get_privacy(1))
        self.assertEqual(pr['global_ttl'], 86400)
        self.assertEqual(pr['privacy']['status'], 'contacts')
        self.assertTrue(run(m.pro_set_privacy(1, 'phone', 'nobody'))['ok'])
        self.assertTrue(run(m.pro_set_global_ttl(1, 604800))['ok'])
        self.assertEqual(run(m.pro_blocked(1))['blocked'][0]['username'], 'spam')
        self.assertTrue(run(m.pro_unblock(1, 44))['ok'])
        self.assertEqual(run(m.pro_user_photos(1, 44))['count'], 2)

    def test_validation_and_error_handling(self):
        m = self.mgr
        run = lambda coro: asyncio.run(coro)
        with self.assertRaises(ApiError):
            run(m.pro_send_rich(1, 100, '   '))
        with self.assertRaises(ApiError):
            run(m.pro_sticker_bytes(1, 'not_an_int', 202, 'aabb'))
        with self.assertRaises(ApiError):
            run(m.pro_sticker_bytes(1, 101, 202, 'ZZZZ_BAD_HEX'))
        with self.assertRaises(ApiError):
            run(m.pro_forward_opts(1, 100, [], [1]))
        with self.assertRaises(ApiError):
            run(m.pro_transfer_owner(1, -100123, 55, ''))
        with self.assertRaises(ApiError):
            run(m.pro_story_post(1, b'', 'empty.jpg'))
        with self.assertRaises(ApiError):
            run(m.pro_set_privacy(1, 'invalid_key', 'nobody'))

    def test_route_registration_uses_manager_call(self):
        bp = _FakeBlueprint()
        req = _ns(values={'chat': '100', 'q': 'python', 'msg_id': '10', 'short_name': 'cats_pack',
                          'link': 'https://t.me/+x', 'user_id': '44'}, form={}, files={})
        tgpro.register(bp, lambda f: f, lambda: self.mgr,
                       lambda *a: 1, lambda k, d=0, src=None: int((src or req.values).get(k, d)),
                       lambda: {'chat': 100, 'text': 'hi'}, lambda x: x, req)
        # Actually invoke registered Flask handlers end-to-end through get_m().call(...)
        self.assertEqual(bp.routes[('GET', '/api/pro/draft')]()[ 'text'], 'Synced cloud draft!')
        self.assertEqual(bp.routes[('GET', '/api/pro/stickers')]()['sets'][0]['short_name'], 'cats_pack')
        self.assertEqual(bp.routes[('GET', '/api/pro/global_search')]()['peers'][0]['username'], 'alice')
        self.assertEqual(bp.routes[('GET', '/api/pro/privacy')]()['global_ttl'], 86400)


if __name__ == '__main__':
    unittest.main()
