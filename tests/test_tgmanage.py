"""tgmanage.py — group/channel management engine, tested offline with a fake Telethon client (no network)."""
import asyncio
import os
import sys
import time
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from telethon import errors, types as T, functions as F          # noqa: E402
from telethon.tl.types import messages as TM                      # noqa: E402
import tgmanage as G                                              # noqa: E402

CH = -1001234567890          # supergroup / channel peer id
BASIC = -4242                # basic group


def user(i, **kw):
    return T.User(id=i, access_hash=i * 7, first_name=kw.pop('first', f'U{i}'), **kw)


class FakeClient:
    """cl(request, flood_sleep_threshold=…) -> scripted answers keyed by request class name."""

    def __init__(self):
        self.calls, self.script = [], {}

    def on(self, name, *answers):
        self.script[name] = list(answers)

    async def __call__(self, req, ordered=False, flood_sleep_threshold=None):
        n = type(req).__name__
        self.calls.append((n, req, flood_sleep_threshold))
        q = self.script.get(n)
        if not q:
            return True
        a = q[0] if len(q) == 1 else q.pop(0)
        if isinstance(a, Exception):
            raise a
        return a(req) if callable(a) else a

    async def get_input_entity(self, x):
        if x == 'me':
            return T.InputPeerSelf()
        if isinstance(x, str):                      # @username
            return T.InputPeerUser(5, 35)
        x = int(x)
        if x <= -1000000000000:
            return T.InputPeerChannel(-x - 1000000000000, 99)
        if x < 0:
            return T.InputPeerChat(-x)
        return T.InputPeerUser(x, x * 7)

    async def get_entity(self, x):
        if x in ('ghost_user', 999):
            raise ValueError('Cannot find any entity corresponding to "x"')
        if isinstance(x, int) and x <= -1000000000000:
            return T.Channel(id=-x - 1000000000000, title='Private', photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc), megagroup=True)
        return T.Channel(id=77, title='Pub ' + str(x), photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc), broadcast=True, username=str(x))

    async def delete_dialog(self, chat):
        self.calls.append(('delete_dialog', chat, None))


class FM(G.ManageMixin):
    def __init__(self):
        self.cl = FakeClient()
        self.cache = {}
        self.loop = None

    def _cl(self, aid):
        return self.cl

    def _dlg(self, ent):
        return {'id': utils_id(ent), 'name': G._nm(ent), 'type': 'channel'}


def utils_id(ent):
    from telethon import utils
    return utils.get_peer_id(ent)


def run(coro):
    return asyncio.run(coro)


def names(fm):
    return [c[0] for c in fm.cl.calls]


class Errors(unittest.TestCase):
    def test_flood_maps_to_429_with_seconds(self):
        e = G.to_api_error(errors.FloodWaitError(request=None, capture=45))
        self.assertEqual((e.code, e.retry_after), (429, 45))
        self.assertIn('45 s', str(e))

    def test_friendly_text(self):
        e = G.to_api_error(errors.UsernameOccupiedError(request=None))
        self.assertIn('already taken', str(e))
        self.assertTrue(G.is_not_modified(errors.ChatNotModifiedError(request=None)))

    def test_is_chan(self):
        self.assertTrue(G.is_chan(CH))
        self.assertFalse(G.is_chan(BASIC))

    def test_secs(self):
        self.assertEqual(G.fmt_secs(3700), '1 h 1 min')


class Flags(unittest.TestCase):
    def test_each_flag_sends_the_right_request(self):
        fm = FM()
        want = {'noforwards': 'ToggleNoForwardsRequest', 'join_to_send': 'ToggleJoinToSendRequest',
                'join_request': 'ToggleJoinRequestRequest', 'signatures': 'ToggleSignaturesRequest',
                'signature_profiles': 'ToggleSignaturesRequest', 'hidden_members': 'ToggleParticipantsHiddenRequest',
                'antispam': 'ToggleAntiSpamRequest', 'history_hidden': 'TogglePreHistoryHiddenRequest'}
        for k, req in want.items():
            fm.cl.calls.clear()
            run(fm.m_flag('a', CH, k, True))
            self.assertEqual(names(fm), [req], k)

    def test_noforwards_value_and_basic_group_guard(self):
        fm = FM()
        run(fm.m_flag('a', CH, 'noforwards', True))
        self.assertIs(fm.cl.calls[0][1].enabled, True)
        run(fm.m_flag('a', BASIC, 'noforwards', True))        # works for basic groups too
        with self.assertRaises(G.ApiError):
            run(fm.m_flag('a', BASIC, 'antispam', True))       # supergroup-only
        with self.assertRaises(G.ApiError):
            run(fm.m_flag('a', CH, 'nonsense', True))

    def test_not_modified_is_success(self):
        fm = FM()
        fm.cl.on('ToggleNoForwardsRequest', errors.ChatNotModifiedError(request=None))
        self.assertEqual(run(fm.m_flag('a', CH, 'noforwards', True)), {'ok': True})

    def test_permissions_are_inverted_to_banned_rights(self):
        fm = FM()
        perms = {k: True for k in G.PERM_KEYS}
        perms.update(send_media=False, send_polls=False, invite_users=False)
        run(fm.m_perms('a', CH, perms))
        br = fm.cl.calls[0][1].banned_rights
        self.assertTrue(br.send_media and br.send_polls and br.invite_users)
        self.assertFalse(br.send_messages)
        self.assertFalse(br.view_messages)

    def test_username_validation_and_private(self):
        fm = FM()
        with self.assertRaises(G.ApiError):
            run(fm.m_username('a', CH, 'ab'))
        r = run(fm.m_username('a', CH, ''))                    # make private
        self.assertEqual(r['username'], '')
        r = run(fm.m_username('a', CH, '@my_public_group'))
        self.assertEqual(r['link'], 'https://t.me/my_public_group')
        self.assertFalse(run(fm.m_username_check('a', CH, 'x'))['ok'])

    def test_ttl_and_reactions(self):
        fm = FM()
        with self.assertRaises(G.ApiError):
            run(fm.m_ttl('a', CH, 12345))
        run(fm.m_ttl('a', CH, 604800))
        run(fm.m_reactions('a', CH, 'some', ['👍', '🔥']))
        self.assertEqual(type(fm.cl.calls[-1][1].available_reactions).__name__, 'ChatReactionsSome')
        with self.assertRaises(G.ApiError):
            run(fm.m_reactions('a', CH, 'some', []))


class Flood(unittest.TestCase):
    def test_flood_is_remembered_and_fails_fast(self):
        fm = FM()
        fm.cl.on('ToggleAntiSpamRequest', errors.FloodWaitError(request=None, capture=30))
        with self.assertRaises(G.ApiError) as c:
            run(fm.m_flag('a', CH, 'antispam', True))
        self.assertEqual((c.exception.code, c.exception.retry_after), (429, 30))
        before = len(fm.cl.calls)
        with self.assertRaises(G.ApiError) as c2:              # no second request to Telegram while the flood is active
            run(fm.m_flag('a', CH, 'antispam', False))
        self.assertEqual(len(fm.cl.calls), before)
        self.assertGreaterEqual(c2.exception.retry_after, 28)

    def test_small_flood_is_passed_to_telethon_threshold(self):
        fm = FM()
        run(fm.m_flag('a', CH, 'antispam', True))
        self.assertEqual(fm.cl.calls[0][2], 4)                 # only <=4 s floods are slept inline


def channel_full_result(**ch):
    chan = T.Channel(id=1234567890, title='My Group', photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc),
                     megagroup=True, noforwards=True, join_request=True, creator=True, username=ch.get('username'),
                     default_banned_rights=T.ChatBannedRights(until_date=None, send_polls=True, invite_users=True))
    linked = T.Channel(id=555, title='News', photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc), broadcast=True)
    full = T.ChannelFull(
        id=1234567890, about='hello', read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0, chat_photo=T.PhotoEmpty(0),
        notify_settings=T.PeerNotifySettings(), exported_invite=T.ChatInviteExported(link='https://t.me/+abc', admin_id=1, date=datetime.now(timezone.utc)),
        bot_info=[], pts=1, participants_count=120, admins_count=3, kicked_count=2, banned_count=1, online_count=9,
        slowmode_seconds=30, ttl_period=86400, requests_pending=4, linked_chat_id=555, hidden_prehistory=True, antispam=True,
        available_reactions=T.ChatReactionsSome([T.ReactionEmoji('👍')]))
    return TM.ChatFull(full_chat=full, chats=[chan, linked], users=[])


class Overview(unittest.TestCase):
    def test_overview_parse_and_cache(self):
        fm = FM()
        fm.cl.on('GetFullChannelRequest', channel_full_result())
        d = run(fm.m_overview('a', CH))
        self.assertEqual((d['kind'], d['title'], d['members'], d['requests']), ('supergroup', 'My Group', 120, 4))
        self.assertTrue(d['noforwards'] and d['join_request'] and d['antispam'] and d['history_hidden'])
        self.assertFalse(d['public'])
        self.assertEqual(d['linked']['name'], 'News')
        self.assertEqual(d['reactions'], {'mode': 'some', 'emojis': ['👍']})
        self.assertFalse(d['perms']['send_polls'])
        self.assertTrue(d['perms']['send_messages'])
        self.assertTrue(d['my']['creator'] and d['my']['rights']['ban_users'])
        n = len(fm.cl.calls)
        run(fm.m_overview('a', CH))                            # cached: no new request
        self.assertEqual(len(fm.cl.calls), n)
        run(fm.m_overview('a', CH, True))                      # fresh=True bypasses cache
        self.assertEqual(len(fm.cl.calls), n + 1)

    def test_overview_cache_is_bounded(self):
        fm = FM()
        fm.cl.on('GetFullChannelRequest', channel_full_result())
        async def go():
            for i in range(100):
                await fm.m_overview('a', -1000000000000 - i - 1)
        run(go())
        self.assertLessEqual(len(fm._mg()['full']), 64)


class Members(unittest.TestCase):
    def test_members_roles(self):
        fm = FM()
        now = datetime.now(timezone.utc)
        parts = [
            T.ChannelParticipantCreator(user_id=1, admin_rights=T.ChatAdminRights(change_info=True), rank='Boss'),
            T.ChannelParticipantAdmin(user_id=2, promoted_by=1, date=now, admin_rights=T.ChatAdminRights(ban_users=True, delete_messages=True), can_edit=True, rank='Mod'),
            T.ChannelParticipantBanned(peer=T.PeerUser(3), kicked_by=1, date=now, banned_rights=T.ChatBannedRights(until_date=None, send_messages=True)),
            T.ChannelParticipantBanned(peer=T.PeerUser(4), kicked_by=1, date=now, banned_rights=T.ChatBannedRights(until_date=None, view_messages=True)),
            T.ChannelParticipant(user_id=5, date=now),
        ]
        us = [user(1), user(2, username='mod'), user(3), user(4, deleted=True), user(5, bot=True)]
        fm.cl.on('GetParticipantsRequest', T.channels.ChannelParticipants(count=5, participants=parts, chats=[], users=us))
        r = run(fm.m_members('a', CH, 'all', '', 0, 5))
        roles = [x['role'] for x in r['items']]
        self.assertEqual(roles, ['creator', 'admin', 'restricted', 'banned', 'member'])
        self.assertEqual(r['items'][1]['rights']['ban_users'], True)
        self.assertEqual(r['items'][1]['rank'], 'Mod')
        self.assertFalse(r['items'][2]['rights']['send_messages'])
        self.assertTrue(r['items'][3]['deleted'] and r['items'][4]['bot'])
        self.assertTrue(r['more'] and r['next'] == 5 and r['total'] == 5)
        flt = fm.cl.calls[0][1].filter
        self.assertEqual(type(flt).__name__, 'ChannelParticipantsSearch')
        run(fm.m_members('a', CH, 'banned', 'x', 50))
        self.assertEqual(type(fm.cl.calls[-1][1].filter).__name__, 'ChannelParticipantsKicked')
        self.assertEqual(fm.cl.calls[-1][1].offset, 50)
        with self.assertRaises(G.ApiError):
            run(fm.m_members('a', CH, 'bogus'))

    def test_kick_vs_ban(self):
        fm = FM()
        run(fm.m_member_kick('a', CH, 7, ban=False))
        self.assertEqual(names(fm), ['EditBannedRequest', 'EditBannedRequest'])          # ban, then unban -> can rejoin
        self.assertTrue(fm.cl.calls[0][1].banned_rights.view_messages)
        self.assertFalse(fm.cl.calls[1][1].banned_rights.view_messages)
        fm.cl.calls.clear()
        run(fm.m_member_kick('a', CH, 7, ban=True, delete_history=True))
        self.assertEqual(names(fm), ['EditBannedRequest', 'DeleteParticipantHistoryRequest'])
        fm.cl.calls.clear()
        run(fm.m_member_kick('a', BASIC, 7))
        self.assertEqual(names(fm), ['DeleteChatUserRequest'])

    def test_restrict_admin(self):
        fm = FM()
        perms = {k: True for k in G.PERM_KEYS}
        perms['send_messages'] = False
        run(fm.m_member_restrict('a', CH, 7, perms, 3600))
        br = fm.cl.calls[0][1].banned_rights
        self.assertTrue(br.send_messages)
        self.assertIsNotNone(br.until_date)
        fm.cl.calls.clear()
        run(fm.m_member_admin('a', CH, 7, {'ban_users': True, 'delete_messages': True}, 'Moderator of the month!'))
        req = fm.cl.calls[0][1]
        self.assertTrue(req.admin_rights.ban_users and req.admin_rights.other and not req.admin_rights.add_admins)
        self.assertEqual(req.rank, 'Moderator of the')      # custom title is cut to 16 chars
        fm.cl.calls.clear()
        run(fm.m_member_admin('a', CH, 7, {}))             # demote
        self.assertFalse(fm.cl.calls[0][1].admin_rights.other)

    def test_unban_needs_supergroup(self):
        fm = FM()
        with self.assertRaises(G.ApiError):
            run(fm.m_member_unban('a', BASIC, 7))


class Invites(unittest.TestCase):
    def test_request_needed_drops_usage_limit(self):
        fm = FM()
        fm.cl.on('ExportChatInviteRequest', T.ChatInviteExported(link='https://t.me/+x', admin_id=1, date=datetime.now(timezone.utc)))
        r = run(fm.m_invite_create('a', CH, 'Ads', 50, 0, True))
        req = fm.cl.calls[0][1]
        self.assertTrue(req.request_needed)
        self.assertIsNone(req.usage_limit)
        self.assertEqual(r['link'], 'https://t.me/+x')
        run(fm.m_invite_create('a', CH, 'Ads', 50, int(time.time()) + 86400, False))
        req = fm.cl.calls[-1][1]
        self.assertEqual(req.usage_limit, 50)
        self.assertIsNotNone(req.expire_date)

    def test_list_and_revoke(self):
        fm = FM()
        inv = T.ChatInviteExported(link='https://t.me/+z', admin_id=1, date=datetime.now(timezone.utc), title='T', usage=3,
                                   usage_limit=10, requested=2, request_needed=False)
        fm.cl.on('GetExportedChatInvitesRequest', TM.ExportedChatInvites(count=1, invites=[inv], users=[user(1)]))
        r = run(fm.m_invites('a', CH, False))
        self.assertEqual((r['items'][0]['usage'], r['items'][0]['limit'], r['items'][0]['admin']), (3, 10, 'U1'))
        run(fm.m_invite_edit('a', CH, 'https://t.me/+z', revoke=True))
        self.assertTrue(fm.cl.calls[-1][1].revoked)
        run(fm.m_invite_delete('a', CH, ''))                    # delete ALL revoked
        self.assertEqual(fm.cl.calls[-1][0], 'DeleteRevokedExportedChatInvitesRequest')


class Requests(unittest.TestCase):
    def test_join_requests_paging_token(self):
        fm = FM()
        now = datetime.now(timezone.utc)
        imps = [T.ChatInviteImporter(user_id=i, date=now, requested=True, about='hi') for i in (10, 11)]
        fm.cl.on('GetChatInviteImportersRequest', TM.ChatInviteImporters(count=9, importers=imps, users=[user(10), user(11)]))
        r = run(fm.m_requests('a', CH, limit=2))
        self.assertEqual([x['id'] for x in r['items']], [10, 11])
        self.assertEqual(r['next']['uid'], 11)
        self.assertEqual(r['next']['hash'], 77)
        self.assertEqual(r['total'], 9)
        run(fm.m_requests('a', CH, date=r['next']['date'], uid=11, uhash=77, limit=2))
        self.assertEqual(fm.cl.calls[-1][1].offset_user.user_id, 11)
        run(fm.m_request_all('a', CH, True))
        self.assertEqual(fm.cl.calls[-1][0], 'HideAllChatJoinRequestsRequest')


class LogText(unittest.TestCase):
    def test_log_events(self):
        fm = FM()
        now = datetime.now(timezone.utc)
        new_banned = T.ChannelParticipantBanned(peer=T.PeerUser(3), kicked_by=1, date=now, banned_rights=T.ChatBannedRights(until_date=None, view_messages=True))
        ev = [
            T.ChannelAdminLogEvent(id=30, date=now, user_id=1, action=T.ChannelAdminLogEventActionToggleNoForwards(True)),
            T.ChannelAdminLogEvent(id=20, date=now, user_id=1, action=T.ChannelAdminLogEventActionParticipantToggleBan(
                prev_participant=T.ChannelParticipant(user_id=3, date=now), new_participant=new_banned)),
            T.ChannelAdminLogEvent(id=10, date=now, user_id=2, action=T.ChannelAdminLogEventActionChangeTitle('Old', 'New')),
        ]
        fm.cl.on('GetAdminLogRequest', T.channels.AdminLogResults(events=ev, chats=[], users=[user(1), user(2), user(3)]))
        r = run(fm.m_log('a', CH, '', 'all', 0))
        texts = [x['text'] for x in r['items']]
        self.assertIn('protected content (no saving/forwarding) enabled', texts[0])
        self.assertEqual(texts[1], 'banned U3')
        self.assertIn('“Old” → “New”', texts[2])
        self.assertEqual(r['next'], 10)
        run(fm.m_log('a', CH, '', 'bans', 0))
        self.assertTrue(fm.cl.calls[-1][1].events_filter.ban)
        with self.assertRaises(G.ApiError):
            run(fm.m_log('a', CH, '', 'zzz', 0))


class Jobs(unittest.TestCase):
    def _wait(self, fm, aid='a', t=40):
        async def go():
            end = time.time() + t
            while time.time() < end:
                js = await fm.m_jobs(aid)
                if js and js[-1]['status'] not in ('running', 'waiting'):
                    return js[-1]
                await asyncio.sleep(0.1)
            raise AssertionError('job did not finish')
        return go()

    def test_add_job_flood_privacy_and_peerflood(self):
        async def main():
            fm = FM()
            ok = T.messages.InvitedUsers(updates=T.Updates([], [], [], datetime.now(timezone.utc), 0), missing_invitees=[])
            bad = T.messages.InvitedUsers(updates=T.Updates([], [], [], datetime.now(timezone.utc), 0),
                                          missing_invitees=[T.MissingInvitee(user_id=1)])
            fm.cl.on('InviteToChannelRequest', ok, errors.FloodWaitError(request=None, capture=1), ok, bad,
                     errors.UserPrivacyRestrictedError(request=None), errors.UserAlreadyParticipantError(request=None))
            r = await fm.m_job_start('a', CH, 'add', ['111111', '@bob_the_user', '333333', '444444', '555555', '666666'], {'delay': 0.4})
            self.assertEqual(r['job']['status'], 'running')
            j = await self._wait(fm)
            return fm, j
        fm, j = run(main())
        self.assertEqual(j['status'], 'done')
        # ok, (flood -> sleep -> ok), ok, privacy(missing_invitees), privacy(error), already-member counts as ok
        self.assertEqual((j['total'], j['done'], j['ok'], j['fail']), (6, 6, 4, 2))
        self.assertEqual(j['reasons'], {'privacy': 2})
        self.assertEqual(len(j['errors']), 2)
        # jobs must call Telegram with flood threshold 0 so the job (not Telethon) controls waiting
        self.assertTrue(all(c[2] == 0 for c in fm.cl.calls if c[0] == 'InviteToChannelRequest'))

    def test_peer_flood_stops_job(self):
        async def main():
            fm = FM()
            fm.cl.on('InviteToChannelRequest', errors.PeerFloodError(request=None))
            await fm.m_job_start('a', CH, 'add', ['111111', '222222', '333333'], {'delay': 0.4})
            return await self._wait(fm)
        j = run(main())
        self.assertEqual(j['status'], 'stopped')
        self.assertIn('PEER_FLOOD', j['note'])
        self.assertEqual(j['done'], 0)

    def test_cancel(self):
        async def main():
            fm = FM()
            r = await fm.m_job_start('a', CH, 'kick', list(range(1, 40)), {'delay': 5})
            await asyncio.sleep(0.3)
            await fm.m_job_cancel('a', r['job']['id'])
            return await self._wait(fm, t=10)
        j = run(main())
        self.assertEqual(j['status'], 'cancelled')
        self.assertLess(j['done'], 39)

    def test_clean_deleted_collects_ids_then_bans(self):
        async def main():
            fm = FM()
            us = [user(1), user(2, deleted=True), user(3), user(4, deleted=True)]
            parts = [T.ChannelParticipant(user_id=u.id, date=datetime.now(timezone.utc)) for u in us]
            fm.cl.on('GetParticipantsRequest', T.channels.ChannelParticipants(count=4, participants=parts, chats=[], users=us),
                     T.channels.ChannelParticipants(count=4, participants=[], chats=[], users=[]))
            await fm.m_job_start('a', CH, 'clean_deleted', None, {'delay': 0.4})
            return fm, await self._wait(fm)
        fm, j = run(main())
        self.assertEqual((j['status'], j['total'], j['ok']), ('done', 2, 2))
        banned = [c[1].participant.user_id for c in fm.cl.calls if c[0] == 'EditBannedRequest']
        self.assertEqual(sorted(banned), [2, 4])

    def test_limits_and_pruning(self):
        async def main():
            fm = FM()
            for _ in range(G.MAX_JOBS_PER_ACC):
                await fm.m_job_start('a', CH, 'kick', [1, 2, 3], {'delay': 30})
            with self.assertRaises(G.ApiError):
                await fm.m_job_start('a', CH, 'kick', [1], {})
            with self.assertRaises(G.ApiError):
                await fm.m_job_start('a', CH, 'bogus', [1], {})
            with self.assertRaises(G.ApiError):
                await fm.m_job_start('b', CH, 'kick', [], {})
            for j in fm._mg()['jobs'].values():
                j['cancel'] = True
            await asyncio.sleep(1.5)
            # finished jobs are pruned to <= 20
            jobs = fm._mg()['jobs']
            for i in range(40):
                jobs[f'old{i}'] = {'aid': 'a', 'status': 'done', 'ended': time.time(), 'id': f'old{i}'}
            fm._prune_jobs()
            return len(jobs)
        self.assertLessEqual(run(main()), 20)


class Create(unittest.TestCase):
    def test_create_applies_options_and_collects_warnings(self):
        fm = FM()
        chan = T.Channel(id=1234567890, title='Hi', photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc), megagroup=True, access_hash=1)

        async def a_create_chat(aid, title, about, kind):
            return {'dialog': {'id': CH, 'name': title, 'type': 'group', 'username': ''}}
        async def a_toggle_forum(aid, chat, enabled):
            return {'ok': True}
        fm.a_create_chat, fm.a_toggle_forum = a_create_chat, a_toggle_forum
        fm.cl.on('UpdateUsernameRequest', errors.UsernameOccupiedError(request=None))

        async def main():
            r = await fm.m_create('a', 'group', 'Hi', '', {'username': 'taken_name', 'noforwards': True, 'forum': True,
                                                           'members': ['@a_user', '@b_user'], 'ttl': 86400})
            for j in fm._mg()['jobs'].values():
                j['cancel'] = True
            await asyncio.sleep(1.2)
            return r
        r = run(main())
        self.assertTrue(any('Username' in w and 'taken' in w for w in r['warnings']))
        self.assertIn('ToggleNoForwardsRequest', names(fm))
        self.assertIn('SetHistoryTTLRequest', names(fm))
        self.assertEqual(r['job']['kind'], 'add')


if __name__ == '__main__':
    unittest.main()


class TgLinks(unittest.TestCase):
    def test_parser(self):
        P = G.parse_tg_link
        self.assertEqual(P('https://t.me/+AbCdEf12345'), {'type': 'invite', 'hash': 'AbCdEf12345'})
        self.assertEqual(P('tg://join?invite=AbCdEf12345')['hash'], 'AbCdEf12345')
        self.assertEqual(P('t.me/joinchat/AAAAAEabcdefg')['type'], 'invite')
        self.assertEqual(P('https://t.me/mychannel/123'), {'type': 'peer', 'username': 'mychannel', 'post': 123, 'topic': 0, 'start': ''})
        self.assertEqual(P('https://t.me/c/1234567890/7/55')['channel_id'], 1234567890)
        self.assertEqual((P('https://t.me/c/1234567890/7/55')['topic'], P('https://t.me/c/1234567890/7/55')['post']), (7, 55))
        self.assertEqual(P('https://t.me/mybot?start=abc')['start'], 'abc')
        self.assertEqual(P('tg://resolve?domain=mychannel&post=9')['post'], 9)
        self.assertEqual(P('tg://privatepost?channel=123456&post=4')['channel_id'], 123456)
        self.assertEqual(P('https://t.me/addstickers/Pack')['type'], 'external')
        self.assertEqual(P('https://example.com/x')['type'], 'external')
        self.assertEqual(P('javascript:alert(1)')['type'], 'external')
        self.assertEqual(P('javascript:alert(1)')['url'], '')

    def test_invite_preview_and_already_member(self):
        fm = FM()
        inv = T.ChatInvite(title='Cool Club', photo=T.PhotoEmpty(0), participants_count=1200, color=0, megagroup=True, request_needed=True, about='hello')
        fm.cl.on('CheckChatInviteRequest', inv)
        r = run(fm.m_tglink('a', 'https://t.me/+AbCdEf12345'))
        self.assertEqual((r['type'], r['title'], r['members'], r['request_needed'], r['join_q']),
                         ('invite', 'Cool Club', 1200, True, 'https://t.me/+AbCdEf12345'))
        chan = T.Channel(id=1234567890, title='Mine', photo=T.ChatPhotoEmpty(), date=datetime.now(timezone.utc), megagroup=True)
        fm.cl.on('CheckChatInviteRequest', T.ChatInviteAlready(chan))
        r = run(fm.m_tglink('a', 'tg://join?invite=AbCdEf12345'))
        self.assertEqual((r['type'], r['dialog']['id']), ('peer', CH))

    def test_peer_links(self):
        fm = FM()
        r = run(fm.m_tglink('a', 'https://t.me/mychannel/123'))
        self.assertEqual((r['type'], r['post'], r['dialog']['name']), ('peer', 123, 'Pub mychannel'))
        r = run(fm.m_tglink('a', 'https://t.me/c/1234567890/55'))
        self.assertEqual((r['dialog']['id'], r['post']), (CH, 55))
    def test_peer_not_found(self):
        fm = FM()
        with self.assertRaises(G.ApiError) as c:
            run(fm.m_tglink('a', 'https://t.me/ghost_user'))
        self.assertEqual(c.exception.code, 404)
        r = run(fm.m_tglink('a', 'https://t.me/addstickers/X'))
        self.assertEqual(r['type'], 'external')


class HttpRoutes(unittest.TestCase):
    """Real Flask routes (/app/api/mg/*) with the auth gate patched open and the fake Telegram client behind them."""

    def setUp(self):
        os.environ.setdefault('SESSION_KEY', 'x')
        import flask
        import tgweb
        self.tgweb = tgweb
        self.fm = FM()
        self.fm.call = lambda coro, timeout=40: asyncio.run(coro)
        self._old = (tgweb.M, tgweb.session_ok)
        tgweb.M, tgweb.session_ok = self.fm, (lambda: True)
        app = flask.Flask('t')
        app.secret_key = 'k'
        app.register_blueprint(tgweb.bp)
        self.c = app.test_client()
        self.H = {'X-Requested-With': 'app'}

    def tearDown(self):
        self.tgweb.M, self.tgweb.session_ok = self._old

    def test_post_flag_and_errors(self):
        r = self.c.post('/app/api/mg/flag', json={'acc': 'a_12345678', 'chat': CH, 'key': 'noforwards', 'value': True}, headers=self.H)
        self.assertEqual((r.status_code, r.get_json()), (200, {'ok': True}))
        self.assertEqual(names(self.fm), ['ToggleNoForwardsRequest'])
        # flood -> HTTP 429 + retry_after for the UI countdown
        self.fm.cl.on('ToggleAntiSpamRequest', errors.FloodWaitError(request=None, capture=33))
        r = self.c.post('/app/api/mg/flag', json={'acc': 'a_12345678', 'chat': CH, 'key': 'antispam', 'value': True}, headers=self.H)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.get_json()['retry_after'], 33)
        # bad account id / missing CSRF header are rejected
        r = self.c.post('/app/api/mg/flag', json={'acc': 'zzz', 'chat': CH, 'key': 'noforwards'}, headers=self.H)
        self.assertEqual(r.status_code, 400)
        r = self.c.post('/app/api/mg/flag', json={'acc': 'a_12345678', 'chat': CH, 'key': 'noforwards'})
        self.assertEqual(r.status_code, 404)

    def test_get_members_and_job_start(self):
        parts = [T.ChannelParticipant(user_id=5, date=datetime.now(timezone.utc))]
        self.fm.cl.on('GetParticipantsRequest', T.channels.ChannelParticipants(count=1, participants=parts, chats=[], users=[user(5)]))
        r = self.c.get(f'/app/api/mg/members?acc=a_12345678&chat={CH}&flt=all&offset=0')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['items'][0]['name'], 'U5')
        r = self.c.get('/app/api/mg/jobs?acc=a_12345678')
        self.assertEqual(r.get_json(), {'jobs': []})
        r = self.c.post('/app/api/mg/job/start', json={'acc': 'a_12345678', 'chat': CH, 'kind': 'bogus', 'items': [1]}, headers=self.H)
        self.assertEqual(r.status_code, 400)


class TestExtraTools(unittest.TestCase):
    CH = -1000000000055

    def run_(self, action, value=None):
        m = FM()
        r = asyncio.run(m.m_extra('a', self.CH, action, value))
        return r, m.cl.calls[-1]

    def test_each_action_sends_its_request(self):
        for action, value, name in (('autotranslate', True, 'ToggleAutotranslationRequest'),
                                    ('stickers', 'https://t.me/addstickers/abc', 'SetStickersRequest'),
                                    ('gigagroup', None, 'ConvertToGigagroupRequest'),
                                    ('clear_history', None, 'DeleteHistoryRequest')):
            r, call = self.run_(action, value)
            self.assertTrue(r['ok'])
            self.assertEqual(call[0], name)
        self.assertEqual(self.run_('stickers', 'https://t.me/addstickers/abc')[1][1].stickerset.short_name, 'abc')

    def test_basic_group_and_unknown_are_rejected(self):
        for chat, action in ((-55, 'clear_history'), (self.CH, 'nope')):
            with self.assertRaises(G.ApiError):
                asyncio.run(FM().m_extra('a', chat, action))
