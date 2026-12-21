"""tgextra.py — bot commands, mentions, inline bots, chat-list actions, folders (offline, fake Telethon client)."""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from telethon import errors, types as T, utils  # noqa: E402
from telethon.tl.types import messages as TM, users as TU  # noqa: E402
import tgmanage as G  # noqa: E402
import tgextra as X  # noqa: E402

CH = -1001234567890
NOW = datetime.now(timezone.utc)


class FakeClient:
    def __init__(self):
        self.calls, self.script = [], {}

    def on(self, name, *a):
        self.script[name] = list(a)

    async def __call__(self, req, ordered=False, flood_sleep_threshold=None):
        n = type(req).__name__
        self.calls.append((n, req, flood_sleep_threshold))
        q = self.script.get(n)
        if not q:
            return True
        a = q[0] if len(q) == 1 else q.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    async def get_input_entity(self, x):
        if isinstance(x, str):
            return T.InputPeerUser(50, 350)
        x = int(x)
        if x <= -1000000000000:
            return T.InputPeerChannel(-x - 1000000000000, 99)
        if x < 0:
            return T.InputPeerChat(-x)
        return T.InputPeerUser(x, x * 7)


class FX(G.ManageMixin, X.ExtraMixin):
    def __init__(self):
        self.cl, self.cache = FakeClient(), {}

    def _cl(self, aid):
        return self.cl


def run(c):
    return asyncio.run(c)


def bot(i, uname):
    return T.User(id=i, access_hash=i, first_name='Bot' + str(i), username=uname, bot=True)


class Commands(unittest.TestCase):
    def test_private_bot_commands_and_menu_cached(self):
        fx = FX()
        bi = T.BotInfo(user_id=7, commands=[T.BotCommand('start', 'Begin'), T.BotCommand('help', 'Help me')],
                       menu_button=T.BotMenuButton(text='Shop', url='https://x.y/app'))
        full = TU.UserFull(full_user=T.UserFull(id=7, settings=T.PeerSettings(), notify_settings=T.PeerNotifySettings(), common_chats_count=0, bot_info=bi),
                           chats=[], users=[bot(7, 'shop_bot')])
        fx.cl.on('GetFullUserRequest', full)
        r = run(fx.x_commands('a', 7))
        self.assertEqual([c['c'] for c in r['commands']], ['start', 'help'])
        self.assertEqual(r['commands'][0]['b'], 'shop_bot')
        self.assertFalse(r['multi'])
        self.assertEqual(r['menu'], {'t': 'webapp', 'text': 'Shop', 'url': 'https://x.y/app'})
        n = len(fx.cl.calls)
        run(fx.x_commands('a', 7))                      # cached 90 s
        self.assertEqual(len(fx.cl.calls), n)

    def test_group_with_two_bots_is_multi(self):
        fx = FX()
        chan = T.Channel(id=1234567890, title='G', photo=T.ChatPhotoEmpty(), date=NOW, megagroup=True)
        full = T.ChannelFull(id=1234567890, about='', read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0, chat_photo=T.PhotoEmpty(0),
                             notify_settings=T.PeerNotifySettings(), exported_invite=None, bot_info=[
            T.BotInfo(user_id=1, commands=[T.BotCommand('ban', 'Ban')]), T.BotInfo(user_id=2, commands=[T.BotCommand('ban', 'Ban too')])], pts=1)
        fx.cl.on('GetFullChannelRequest', TM.ChatFull(full_chat=full, chats=[chan], users=[bot(1, 'a_bot'), bot(2, 'b_bot')]))
        r = run(fx.x_commands('a', CH))
        self.assertTrue(r['multi'])
        self.assertEqual({c['b'] for c in r['commands']}, {'a_bot', 'b_bot'})

    def test_cache_bounded(self):
        fx = FX()
        fx.cl.on('GetFullUserRequest', TU.UserFull(full_user=T.UserFull(id=1, settings=T.PeerSettings(), notify_settings=T.PeerNotifySettings(), common_chats_count=0), chats=[], users=[]))

        async def go():
            for i in range(1, 100):
                await fx.x_commands('a', i)
        run(go())
        self.assertLessEqual(len(fx._xs()['cmd']), 64)


class Mentions(unittest.TestCase):
    def test_only_users_with_username_max_8(self):
        fx = FX()
        us = [T.User(id=i, access_hash=i, first_name=f'N{i}', username=(f'u{i}' if i % 2 else None), deleted=(i == 3)) for i in range(1, 30)]
        parts = [T.ChannelParticipant(user_id=u.id, date=NOW) for u in us]
        fx.cl.on('GetParticipantsRequest', T.channels.ChannelParticipants(count=29, participants=parts, chats=[], users=us))
        r = run(fx.x_mentions('a', CH, 'u'))
        self.assertEqual(len(r['items']), 8)
        self.assertTrue(all(x['username'] for x in r['items']))
        self.assertNotIn(3, [x['id'] for x in r['items']])
        self.assertEqual(run(fx.x_mentions('a', 55, 'u')), {'items': []})          # private chat: nothing
        self.assertEqual(run(fx.x_mentions('a', CH, 'bad query!')), {'items': []})


class Inline(unittest.TestCase):
    def test_results_and_send(self):
        fx = FX()
        res = TM.BotResults(query_id=9007199254740993123, cache_time=1, users=[], next_offset='20', gallery=True, results=[
            T.BotInlineResult(id='r1', type='gif', send_message=T.BotInlineMessageMediaAuto(message='')),
            T.BotInlineResult(id='r2', type='article', send_message=T.BotInlineMessageText(message='x'), title='Hello', description='World')])
        fx.cl.on('GetInlineBotResultsRequest', res)
        r = run(fx.x_inline('a', CH, '@gif_bot', 'cats'))
        self.assertEqual(r['qid'], '9007199254740993123')                           # string: JS can't hold 64-bit ints
        self.assertEqual([(x['k'], x['t']) for x in r['items']], [('gif', ''), ('article', 'Hello')])
        self.assertEqual((r['next'], r['gallery']), ('20', True))
        with self.assertRaises(G.ApiError):
            run(fx.x_inline('a', CH, 'not_a_b0t_user', 'x'))
        run(fx.x_inline_send('a', CH, r['qid'], 'r2', True, 55))
        req = fx.cl.calls[-1][1]
        self.assertEqual((req.query_id, req.id, req.silent, req.reply_to.reply_to_msg_id), (9007199254740993123, 'r2', True, 55))
        with self.assertRaises(G.ApiError):
            run(fx.x_inline_send('a', CH, 'abc', 'r2'))

    def test_inline_disabled_message(self):
        fx = FX()
        fx.cl.on('GetInlineBotResultsRequest', errors.BotInlineDisabledError(request=None))
        with self.assertRaises(G.ApiError) as c:
            run(fx.x_inline('a', CH, 'plain_bot', 'x'))
        self.assertIn('inline', str(c.exception))


class ChatActions(unittest.TestCase):
    def test_mute_durations(self):
        fx = FX()
        run(fx.x_mute('a', 5, 3600))
        s = fx.cl.calls[-1][1].settings.mute_until
        self.assertGreater(int(s.timestamp()) if hasattr(s, 'timestamp') else s, 0)
        self.assertEqual(run(fx.x_mute('a', 5, -1))['until'], X.MUTE_FOREVER)
        self.assertEqual(run(fx.x_mute('a', 5, 0))['until'], 0)

    def test_mark_unread_and_report(self):
        fx = FX()
        run(fx.x_mark_unread('a', 5, True))
        self.assertTrue(fx.cl.calls[-1][1].unread)
        run(fx.x_report('a', 5, 'spam', 'junk'))
        self.assertEqual(type(fx.cl.calls[-1][1].reason).__name__, 'InputReportReasonSpam')
        with self.assertRaises(G.ApiError):
            run(fx.x_report('a', 5, 'nope'))

    def test_clear_history_loops_until_done(self):
        fx = FX()
        fx.cl.on('DeleteHistoryRequest', TM.AffectedHistory(pts=1, pts_count=1, offset=5), TM.AffectedHistory(pts=2, pts_count=1, offset=0))
        run(fx.x_clear_history('a', 5, True))
        self.assertEqual([c[0] for c in fx.cl.calls], ['DeleteHistoryRequest'] * 2)
        self.assertTrue(fx.cl.calls[0][1].just_clear and fx.cl.calls[0][1].revoke)
        fx.cl.calls.clear()
        run(fx.x_clear_history('a', CH, False))
        self.assertEqual(fx.cl.calls[0][0], 'DeleteHistoryRequest')
        self.assertEqual(type(fx.cl.calls[0][1]).__module__.split('.')[-1], 'channels')


class Folders(unittest.TestCase):
    def _flt(self, fid, include):
        return T.DialogFilter(id=fid, title=T.TextWithEntities('Work', []), pinned_peers=[], include_peers=include, exclude_peers=[])

    def test_list_and_toggle(self):
        fx = FX()
        peer = T.InputPeerUser(5, 35)
        f1, f2 = self._flt(2, [peer]), self._flt(3, [])
        fx.cl.on('GetDialogFiltersRequest', TM.DialogFilters(filters=[T.DialogFilterDefault(), f1, f2], tags_enabled=False))
        r = run(fx.x_folders('a', 5))
        self.assertEqual([(f['id'], f['title'], f['has']) for f in r['folders']], [(2, 'Work', True), (3, 'Work', False)])
        run(fx.x_folder_toggle('a', 5, 3, True))
        sent = fx.cl.calls[-1][1]
        self.assertEqual((sent.id, len(sent.filter.include_peers)), (3, 1))
        run(fx.x_folder_toggle('a', 5, 2, False))
        self.assertEqual(len(fx.cl.calls[-1][1].filter.include_peers), 0)
        with self.assertRaises(G.ApiError):
            run(fx.x_folder_toggle('a', 5, 99, True))


class Routes(unittest.TestCase):
    def test_http(self):
        os.environ.setdefault('SESSION_KEY', 'x')
        import flask
        import tgweb
        fx = FX()
        fx.call = lambda coro, timeout=30: asyncio.run(coro)
        old = (tgweb.M, tgweb.session_ok)
        tgweb.M, tgweb.session_ok = fx, (lambda: True)
        try:
            app = flask.Flask('t')
            app.secret_key = 'k'
            app.register_blueprint(tgweb.bp)
            c = app.test_client()
            H = {'X-Requested-With': 'app'}
            r = c.post('/app/api/x/mute', json={'acc': 'a_12345678', 'chat': 5, 'seconds': 3600}, headers=H)
            self.assertEqual(r.status_code, 200)
            r = c.post('/app/api/x/report', json={'acc': 'a_12345678', 'chat': 5, 'reason': 'x'}, headers=H)
            self.assertEqual(r.status_code, 400)
            fx.cl.on('GetInlineBotResultsRequest', errors.FloodWaitError(request=None, capture=20))
            r = c.get('/app/api/x/inline?acc=a_12345678&chat=5&bot=gif_bot&q=hi')
            self.assertEqual((r.status_code, r.get_json()['retry_after']), (429, 20))
        finally:
            tgweb.M, tgweb.session_ok = old


if __name__ == '__main__':
    unittest.main()
