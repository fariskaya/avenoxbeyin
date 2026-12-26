"""Sıra Kimde: who has the next move, the contact events behind it, and what never leaves the note."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'template/.claude/scripts'
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import beyin_v3_ingest_server as ingest_server  # noqa: E402
import beyin_v3_sira as sira_module  # noqa: E402
import beyin_v3_sync as sync_module  # noqa: E402
import v3_web_test as web_test  # noqa: E402
from beyin_v3_sync import RevisionConflict, SyncEngine, parse  # noqa: E402
from v3_package_helpers import ScratchDirectory, isolated_env  # noqa: E402

MAIL = 'mailto:siparis@mavi-kafe.example'
TODAY = date.today()


def day(back):
    return (TODAY - timedelta(days=back)).isoformat()


def moment(**back):
    return (datetime.now(timezone.utc) - timedelta(**back)).isoformat()


class SiraFixture(unittest.TestCase):
    def setUp(self):
        temp = ScratchDirectory(prefix='v3-sira-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.vault, self.state = self.root / 'vault', self.root / 'state'
        (self.vault / 'tasks').mkdir(parents=True)
        self.env = isolated_env(self.root / 'home')
        self.engine = SyncEngine(self.vault, self.state)

    def create(self, ident, status='waiting', **fields):
        return self.engine.task_create(f'tasks/{ident}.md', 'Üç duvar rafı.', {
            'id': ident, 'title': f'{ident} işi', 'status': status, 'owner': 'Ayşe', **fields})

    def hand(self, ident, header, ending='\n', bom=''):
        text = f'---\nkind: task\nid: {ident}\n{header}---\nGövde.\n'
        path = self.vault / 'tasks' / f'{ident}.md'
        path.write_bytes((bom + text.replace('\n', ending)).encode('utf-8'))
        return path

    def meta(self, ident):
        return parse((self.vault / 'tasks' / f'{ident}.md').read_bytes().decode('utf-8'))[0]

    def sira(self):
        self.engine.sync()
        return sira_module.sira(self.engine.store)

    def event(self, ref=MAIL, sender='them', at=None, event_id='e1'):
        return sira_module.temas(self.engine, {
            'ref': ref, 'from': sender, 'at': at or moment(minutes=1), 'event_id': event_id})

    def cli(self, *arguments, payload=None):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/beyin_v3.py'), '--vault', str(self.vault), '--state', str(self.state),
                               *arguments], input=None if payload is None else json.dumps(payload), capture_output=True,
                              encoding='utf-8', env=self.env, timeout=120)


class WaitingSinceTest(SiraFixture):
    def test_beyin_dates_the_wait_and_only_a_status_change_moves_it(self):
        self.create('raf', 'active', contact='Mavi Kafe')
        self.assertNotIn('waiting_since', self.meta('raf'))
        self.engine.update_task('raf', 1, {'status': 'waiting'})
        self.assertEqual(self.meta('raf')['waiting_since'], day(0))
        path = self.vault / 'tasks/raf.md'
        path.write_bytes(path.read_bytes().replace(f'"waiting_since": "{day(0)}"'.encode(), f'"waiting_since": "{day(9)}"'.encode()))
        self.engine.sync()
        self.engine.update_task('raf', 3, {'status': 'waiting', 'next_action': 'Hâlâ bekliyor'})
        self.engine.update_task('raf', 4, {'priority': '1'})
        self.assertEqual(self.meta('raf')['waiting_since'], day(9))
        self.engine.update_task('raf', 5, {'status': 'active'})
        self.assertNotIn('waiting_since', self.meta('raf'))

    def test_a_task_created_waiting_counts_from_its_creation_day(self):
        self.create('yeni')
        self.create('eski', created_at=day(9))
        self.assertEqual((self.meta('yeni')['waiting_since'], self.meta('eski')['waiting_since']), (day(0), day(9)))

    def test_the_first_write_keeps_the_day_the_list_shows(self):
        for name, header, changes, expected in (
                ('buton', f'status: waiting\nupdated_at: {day(16)}\n', {'status': 'waiting'}, day(16)),
                ('alan', f'durum: bekliyor\nupdated_at: {day(16)}\n', {'priority': '1'}, day(16)),
                ('bozuk', f'status: waiting\nwaiting_since: geçen hafta\nupdated_at: {day(3)}\n', {'priority': '1'}, day(3)),
                ('tarihsiz', 'status: waiting\n', {'status': 'waiting'}, day(0)),
                ('dokunma', 'status: waiting\n', {'priority': '1'}, None)):
            with self.subTest(name):
                self.hand(name, header)
                self.engine.sync()
                self.engine.update_task(name, 1, changes)
                self.assertEqual(self.meta(name).get('waiting_since'), expected)

    def test_any_write_drops_the_day_of_a_wait_ended_by_hand(self):
        self.hand('raf', f'status: active\nwaiting_since: {day(9)}\ncontact_seen_at: {day(9)}\n')
        self.engine.sync()
        self.engine.update_task('raf', 1, {'priority': '1'})
        self.assertFalse({'waiting_since', 'contact_seen_at'} & set(self.meta('raf')))

    def test_managed_fields_and_bad_addresses_are_refused(self):
        self.create('raf')
        for field in ('waiting_since', 'last_contact_at', 'last_contact_from'):
            with self.assertRaisesRegex(ValueError, 'unsupported task metadata'):
                self.create('x', **{field: day(1)})
            with self.assertRaisesRegex(ValueError, 'unsupported task metadata'):
                self.engine.update_task('raf', 1, {field: day(1)})
        for ref in ('', 'Mavi Kafe', 'ad@ornek.com', 'mailto:ad', 'mailto:a@b.example,c@d.example', 'tel:0555 000 00 00', 'tel:+90', 7):
            with self.subTest(ref=ref), self.assertRaises(ValueError) as caught:
                self.create('x', contact_ref=ref)
            self.assertNotIn('ornek.com', str(caught.exception))
        self.engine.update_task('raf', 1, {'contact': 'Mavi Kafe', 'contact_ref': MAIL})
        self.engine.update_task('raf', 2, {'contact': None, 'contact_ref': None})
        self.assertIsNone(self.meta('raf')['contact_ref'])
        self.assertEqual(self.event(), {'status': 'ok', 'matched': 0})


class TurnListTest(SiraFixture):
    def test_the_two_lists_and_their_order(self):
        self.create('soz', 'active', contact='Selin', updated_at=day(2))
        self.create('kisisiz', 'active')
        self.create('bitti', 'done', contact='Selin')
        self.create('iade', created_at=day(20), contact='Örnek Mağaza', next_action='Ücret iadesi bekleniyor')
        self.create('raf', created_at=day(9), contact='Mavi Kafe', contact_ref=MAIL)
        self.create('gizli', contact='Gizli Kişi', visibility='private')
        self.assertEqual(self.event(), {'status': 'ok', 'matched': 1})
        result = self.sira()
        self.assertEqual([(r['id'], r['days'], r['since_from']) for r in result['mine']], [('soz', 2, 'updated_at')])
        self.assertEqual([(r['id'], r['days'], r['new_contact']) for r in result['theirs']], [('raf', 9, True), ('iade', 20, False)])
        self.assertEqual(result['theirs'][1]['next_action'], 'Ücret iadesi bekleniyor')
        text = sira_module.format_human(result)
        self.assertIn('Sıra onda (2)\n- Mavi Kafe · raf işi · 9 gündür bekliyor · yeni temas var\n- Örnek Mağaza', text)
        self.assertNotIn('Gizli Kişi', text)

    def test_hand_written_dates_are_never_invented(self):
        cases = {
            'yok': ('status: waiting\n', None, None),
            'bekliyor': (f'durum: bekliyor\nupdated_at: {day(4)}\n', 4, 'updated_at'),
            'bozuk': (f'status: waiting\nwaiting_since: geçen hafta\nupdated_at: {day(3)}\n', 3, 'updated_at'),
            'olmayan': ('status: waiting\nwaiting_since: 2026-02-31\n', None, None),
            'gelecek': (f'status: waiting\nwaiting_since: {day(-30)}\n', 0, 'waiting_since'),
        }
        before = {name: self.hand(name, header).read_bytes() for name, (header, _, _) in cases.items()}
        rows = {row['id']: row for row in self.sira()['theirs']}
        for name, (_, days, source) in cases.items():
            with self.subTest(name):
                self.assertEqual((rows[name]['days'], rows[name]['since_from']), (days, source))
                self.assertEqual((self.vault / 'tasks' / f'{name}.md').read_bytes(), before[name])
        self.assertIn('yok · tarihsiz', sira_module.format_human(self.sira()))

    def test_a_contact_counts_from_the_day_the_wait_began(self):
        for name, at, expected in (('once', day(3) + 'T12:00:00', False), ('ayni-gun', day(2) + 'T12:00:00', True)):
            local = datetime.fromisoformat(at).astimezone().isoformat()
            self.hand(name, f'status: waiting\nwaiting_since: {day(2)}\nlast_contact_at: "{local}"\nlast_contact_from: them\n')
            with self.subTest(name):
                self.assertIs({row['id']: row for row in self.sira()['theirs']}[name]['new_contact'], expected)

    def test_only_a_waiting_status_marks_the_contact_as_seen(self):
        def badge(ident='raf'):
            return {row['id']: row for row in self.sira()['theirs']}[ident]['new_contact']
        self.create('raf', contact_ref=MAIL, created_at=day(9), updated_at=day(9))
        self.event(at=moment(hours=3), event_id='a')
        self.engine.update_task('raf', 2, {'priority': '1', 'next_action': 'Renk soruldu'})
        self.assertTrue(badge())  # another field was edited
        self.engine.update_task('raf', 3, {'status': 'waiting'})
        self.assertFalse(badge())
        self.assertEqual(self.meta('raf')['waiting_since'], day(9))
        self.event(at=moment(hours=4), event_id='b')
        self.assertFalse(badge())  # older than the one seen
        self.event(at=moment(hours=2), event_id='c')
        self.assertFalse(badge())  # written before the click, delivered after it
        self.event(at=moment(), event_id='d')
        self.assertTrue(badge())
        self.engine.update_task('raf', 6, {'status': 'active'})
        self.assertNotIn('contact_seen_at', self.meta('raf'))
        self.engine.update_task('raf', 7, {'status': 'waiting'})
        self.assertFalse(badge())  # answered, and waiting again on the same day
        with self.assertRaisesRegex(ValueError, 'unsupported task metadata'):
            self.engine.update_task('raf', 8, {'contact_seen_at': day(0)})

    def test_mail_older_than_the_wait_is_no_news(self):
        self.create('cevap', 'active', contact_ref=MAIL)
        self.engine.update_task('cevap', 1, {'status': 'waiting'})
        self.create('yeni', contact_ref=MAIL)
        with patch.object(sira_module, '_day', lambda value: value and TODAY):  # also right after midnight
            self.event(at=moment(minutes=5), event_id='a')
            self.assertEqual([row['new_contact'] for row in self.sira()['theirs']], [False, False])
            self.event(at=moment(), event_id='b')
            self.assertEqual([row['new_contact'] for row in self.sira()['theirs']], [True, True])

    def test_an_edit_keeps_the_badge_of_a_task_without_a_waiting_day(self):
        self.hand('raf', f'status: waiting\nupdated_at: {day(5)}\nlast_contact_at: "{moment(days=3)}"\nlast_contact_from: them\n')
        self.assertTrue(self.sira()['theirs'][0]['new_contact'])
        self.engine.update_task('raf', 1, {'priority': '1'})
        self.assertTrue(self.sira()['theirs'][0]['new_contact'])

    def test_cli_and_control_characters(self):
        self.hand('raf', 'status: waiting\ncontact: "Mavi\\u001b[31m Kafe"\n')
        listed = self.cli('sira')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([row['id'] for row in json.loads(listed.stdout)['theirs']], ['raf'])
        self.assertNotIn('\x1b', sira_module.format_human(self.sira()))


class ContactEventTest(SiraFixture):
    def test_it_writes_two_fields_of_every_open_match_and_nothing_else(self):
        old = {'updated_at': day(5), 'created_at': day(5), 'contact_ref': 'mailto:Siparis@Mavi-Kafe.example'}
        self.create('raf', **old)
        self.create('masa', 'active', **old)
        self.create('bitti', 'done', **old)
        self.create('baska', contact_ref='mailto:x-siparis@mavi-kafe.example')
        before = {name: self.meta(name) for name in ('raf', 'masa', 'bitti', 'baska')}
        self.assertEqual(self.event(ref='MAILTO:SIPARIS@mavi-kafe.example'), {'status': 'ok', 'matched': 2})
        for name in ('raf', 'masa'):
            after = self.meta(name)
            self.assertEqual({key for key in after if after[key] != before[name].get(key)}, {'revision', 'last_contact_at', 'last_contact_from'})
        self.assertEqual((self.meta('bitti'), self.meta('baska')), (before['bitti'], before['baska']))

    def test_phone_formats_match(self):
        self.create('tez', contact_ref='tel:+90 (555) 000-00.00')
        self.assertEqual(self.event(ref='tel:+905550000000')['matched'], 1)
        self.assertEqual(self.event(ref='tel:+905550000001')['matched'], 0)

    def test_old_and_repeated_events_change_nothing(self):
        self.create('raf', contact_ref=MAIL)
        self.event(at='2026-03-09T10:00:00+03:00', event_id='a')
        first = self.meta('raf')
        for at, ident in (('2026-03-09T06:59:59Z', 'b'), ('2026-03-09T07:00:00Z', 'c'), ('2026-03-10T07:00:00Z', 'a')):
            self.assertEqual(self.event(sender='me', at=at, event_id=ident)['matched'], 1)
            self.assertEqual(self.meta('raf'), first)
        self.event(sender='me', at='2026-03-09T07:00:01Z', event_id='d')
        self.assertEqual(self.meta('raf')['last_contact_from'], 'me')

    def test_a_future_time_is_taken_as_now(self):
        self.create('raf', contact_ref=MAIL)
        self.event(at='2999-01-01T00:00:00Z', event_id='a')
        self.assertLessEqual(datetime.fromisoformat(self.meta('raf')['last_contact_at']), datetime.now(timezone.utc))
        self.event(sender='me', at=datetime.now(timezone.utc).isoformat(), event_id='b')
        self.assertEqual(self.meta('raf')['last_contact_from'], 'me')

    def test_anything_beyond_the_four_fields_is_refused(self):
        self.create('raf', contact_ref=MAIL)
        good = {'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'}
        bad = [[], None, 'x', {}, dict(good, text='Merhaba'), dict(good, name='Mavi'), {k: v for k, v in good.items() if k != 'at'},
               dict(good, ref='siparis@mavi-kafe.example'), dict(good, ref=None), {**good, 'from': 'siparis'}, {**good, 'from': ['them']},
               dict(good, at='2026-03-09T10:00:00'), dict(good, at='2026-03-09'), dict(good, at='dün'), dict(good, at=5),
               dict(good, at='0001-01-01T00:00:00+14:00'), dict(good, event_id=''), dict(good, event_id=5), dict(good, event_id='x' * 201)]
        before = self.meta('raf')
        for event in bad:
            with self.subTest(event=event), self.assertRaises(ValueError) as caught:
                sira_module.temas(self.engine, event)
            self.assertNotIn('siparis', str(caught.exception))
        self.assertEqual(self.meta('raf'), before)

    def test_no_match_writes_nowhere(self):
        self.create('raf', contact_ref=MAIL)

        def files():
            return {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file() and path.suffix not in ('.sqlite3-shm', '.sqlite3-wal')}
        before = files()
        self.assertEqual(self.event(ref='mailto:yabanci@ornek.example'), {'status': 'ok', 'matched': 0})
        self.assertEqual(files(), before)

    def test_crlf_bom_and_a_hand_edit_after_the_last_sync(self):
        path = self.hand('raf', f'status: waiting\ncontact_ref: {MAIL}\n# açıklama\n', ending='\r\n', bom='\ufeff')
        self.engine.sync()
        path.write_bytes(path.read_bytes() + 'Elle eklenen satır.\r\n'.encode())
        self.assertEqual(self.event()['matched'], 1)
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf---\r\n'))
        self.assertEqual(raw.count(b'\n'), raw.count(b'\r\n'))
        for kept in ('# açıklama', 'Elle eklenen satır.', 'last_contact_from'):
            self.assertIn(kept.encode(), raw)

    def test_a_strict_task_without_its_evidence_does_not_stop_the_event(self):
        strict = f'contact_ref: {MAIL}\ncompletion_contract: strict\n'
        self.hand('a-kanitsiz', f'status: waiting\n{strict}completion_criterion: Raf takıldı\nevidence_refs: ["notes/yok.md"]\n')
        self.hand('b-olcutsuz', f'status: active\n{strict}')
        self.create('raf', contact_ref=MAIL)
        self.assertEqual(self.event(), {'status': 'ok', 'matched': 3})
        for name in ('a-kanitsiz', 'b-olcutsuz', 'raf'):
            self.assertEqual(self.meta(name)['last_contact_from'], 'them')

    def test_a_task_that_cannot_be_written_costs_only_itself(self):
        self.create('raf', contact_ref=MAIL)
        path = self.hand('a-dolu', f'status: waiting\ncontact_ref: {MAIL}\n')
        path.write_bytes(path.read_bytes() + b'x' * (sync_module.SOURCE_MAX_BYTES - path.stat().st_size - 20))
        event = {'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'}
        refused = self.cli('temas', '--file', '-', payload=event)
        self.assertEqual((refused.returncode, json.loads(refused.stdout)), (3, {'status': 'refused', 'matched': 2}), refused.stderr)
        self.assertEqual(self.meta('raf')['last_contact_from'], 'them')
        self.assertEqual(self.cli('temas', '--file', '-', payload=event).returncode, 0)  # not tried again

    def test_a_busy_task_is_reported_after_the_others_are_written(self):
        self.create('a-mesgul', contact_ref=MAIL)
        self.create('raf', contact_ref=MAIL)
        real = self.engine.update_task
        for error in (RevisionConflict('x'), PermissionError('x')):
            def update(ident, *arguments, **options):
                if ident == 'a-mesgul':
                    raise error
                return real(ident, *arguments, **options)
            at, name = moment(), type(error).__name__
            with self.subTest(name), patch.object(self.engine, 'update_task', update), self.assertRaises(type(error)):
                self.event(at=at, event_id=name)
            self.assertEqual(self.meta('raf')['last_contact_at'], datetime.fromisoformat(at).astimezone().isoformat())
            self.event(at=at, event_id=name)  # sent again
            self.assertEqual(self.meta('a-mesgul')['last_contact_at'], self.meta('raf')['last_contact_at'])

    def test_a_hand_written_task_is_found_before_the_next_sync(self):
        self.create('baska')
        (self.vault / 'isler').mkdir()
        self.hand('raf', f'status: waiting\ncontact_ref: {MAIL}\n').replace(self.vault / 'isler/raf.md')
        self.hand('derin', f'contact_ref: {MAIL}\nfacts: ' + '[' * 100000 + '\n')  # sync cannot read it either
        with patch.object(self.engine, 'sync', side_effect=AssertionError('no sync for a stranger')):
            self.assertEqual(self.event(ref='mailto:yabanci@ornek.example')['matched'], 0)
        self.assertEqual(self.event()['matched'], 1)
        self.assertIn('last_contact_from', (self.vault / 'isler/raf.md').read_text(encoding='utf-8'))

    def test_a_task_the_scan_leaves_out_starts_no_sync(self):
        self.create('baska')
        (self.state / 'index.json').write_text(json.dumps({'excluded_dirs': ['arşiv']}), encoding='utf-8')
        (self.state / 'index-root.json').write_text(json.dumps({'root_excluded_dirs': ['eski']}), encoding='utf-8')
        for place in ('arşiv/raf.md', 'eski/raf.md', 'tasks/setup-x.md', 'tasks/raf.sync-conflict-20260101-101010-ABCDEFG.md'):
            target = self.vault / place
            target.parent.mkdir(exist_ok=True)
            self.hand('raf', f'status: waiting\ncontact_ref: {MAIL}\n').replace(target)
        self.engine.sync()
        with patch.object(self.engine, 'sync', side_effect=AssertionError('nothing here is indexed')):
            self.assertEqual(self.event()['matched'], 0)

    def test_a_task_that_vanishes_meanwhile_is_asked_for_again(self):
        real = self.engine.update_task
        for name, synced, back in (('silinen', False, False), ('dizinden-cikan', True, False), ('esitlenen', False, True)):
            with self.subTest(name):
                self.create(name, contact_ref=f'mailto:{name}@ornek.example')
                path, aside, at = self.vault / f'tasks/{name}.md', self.root / name, moment()

                def update(*arguments, **options):
                    path.replace(aside)
                    if synced:
                        self.engine.sync()
                    return real(*arguments, **options)
                with patch.object(self.engine, 'update_task', update), self.assertRaisesRegex(ValueError, 'source missing|task not found'):
                    self.event(ref=f'mailto:{name}@ornek.example', at=at, event_id=name)
                if back:
                    aside.replace(path)
                # A deleted task ends the wait: it matches no more.
                self.assertEqual(self.event(ref=f'mailto:{name}@ornek.example', at=at, event_id=name), {'status': 'ok', 'matched': int(back)})
                if back:
                    self.assertEqual(self.meta(name)['last_contact_from'], 'them')

    def test_a_task_replaced_by_a_link_is_left_alone(self):
        self.create('raf', contact_ref=MAIL)
        path, outside = self.vault / 'tasks/raf.md', self.root / 'disari.md'
        path.replace(outside)
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest('this system does not allow links')
        before = outside.read_bytes()
        self.assertEqual(self.event()['matched'], 0)
        self.assertEqual(outside.read_bytes(), before)

    def test_writers_at_the_same_time_lose_nothing(self):
        self.create('raf', contact_ref=MAIL)
        self.create('masa', contact_ref=MAIL)
        minutes = list(range(8, 0, -1))

        def send(back):
            engine = SyncEngine(self.vault, self.state)
            event = {'ref': MAIL, 'from': 'them' if back > 1 else 'me', 'at': moment(minutes=back), 'event_id': f'e{back}'}
            for _ in range(20):  # a refused event is sent again, as a client does
                try:
                    return sira_module.temas(engine, event)['matched']
                except RevisionConflict:
                    continue
            return 'refused'
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(set(pool.map(send, minutes)), {2})
        for name in ('raf', 'masa'):
            self.assertEqual(self.meta(name)['last_contact_from'], 'me')

    def test_cli(self):
        self.create('raf', contact_ref=MAIL)
        sent = self.cli('temas', '--file', '-', payload={'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'})
        self.assertEqual((sent.returncode, json.loads(sent.stdout)), (0, {'status': 'ok', 'matched': 1}), sent.stderr)
        refused = self.cli('temas', '--file', '-', payload={'ref': MAIL, 'subject': 'Teklif'})
        self.assertEqual(refused.returncode, 1)
        self.assertNotIn('siparis', refused.stdout + refused.stderr)


class AddressStaysInTheNoteTest(SiraFixture):
    def test_no_reader_and_no_state_file_holds_the_address(self):
        created = self.create('raf', contact='Mavi Kafe', contact_ref=MAIL, next_action='Ölçü onayı', due_at=day(0))
        self.hand('elle', 'status: waiting\ntitle: Mavi Kafe masa\nContact_Ref: mailto:siparis2@mavi-kafe.example\n')
        self.event()
        outputs = [json.dumps([created, self.sira(), self.engine.store.snapshot_context()], ensure_ascii=False)]
        payload = {'event_id': 'is-1', 'summary': 'Raf teklifi gönderildi.\nÖğrenilen: yok (deneme)', 'refs': ['tasks/raf.md']}
        for arguments, sent in ((('context', 'Mavi Kafe raf siparis@mavi-kafe.example'), None), (('context', 'Mavi Kafe', '--list'), None),
                                (('receipt', '--file', '-'), payload), (('recap',), None), (('recap', '--human'), None), (('history', 'raf'), None),
                                (('triage',), None), (('sira',), None)):
            result = self.cli(*arguments, payload=sent)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs.append(result.stdout + result.stderr)
        for event, prompt in (('SessionStart', None), ('UserPromptSubmit', 'Mavi Kafe raf teklifi ne oldu?')):
            hook = subprocess.run([sys.executable, str(SCRIPTS / 'beyin_v3_hook.py'), '--vault', str(self.vault), '--state', str(self.state),
                                   '--harness', 'claude', '--event', event], capture_output=True, encoding='utf-8', timeout=120,
                                  env=dict(self.env, BEYIN_V3_NO_SPAWN='1'),
                                  input=json.dumps({'hook_event_name': event, 'session_id': 's1', 'cwd': str(self.vault), 'prompt': prompt}))
            self.assertEqual(hook.returncode, 0, hook.stderr)
            outputs.append(hook.stdout + hook.stderr)
        self.assertIn('raf', outputs[1])
        self.assertIn('Mavi Kafe', outputs[-2])
        for output in outputs:
            self.assertNotIn('siparis@', output.replace('Mavi Kafe raf siparis@mavi-kafe.example', ''))
            self.assertNotIn('siparis2@', output)
        self.assertIn(MAIL, (self.vault / 'tasks/raf.md').read_text(encoding='utf-8'))
        for path in self.state.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'siparis2@', path.read_bytes(), path)
                self.assertNotIn(b'mailto:siparis', path.read_bytes(), path)


class ContactEndpointTest(SiraFixture):
    TOKEN = 'Kq7-vT2xLm9_pRz4WcYb8NdE'

    def serve(self, **options):
        server = ingest_server.create_server(self.vault, port=0, **options)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def post(self, port, body, **headers):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
        try:
            connection.request('POST', '/temas', body, {'Content-Type': 'application/json', **headers})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_same_token_rules_and_same_answers(self):
        self.create('raf', contact='Mavi Kafe', contact_ref=MAIL)
        port = self.serve(token=self.TOKEN, state=self.state)
        event = {'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'}
        body, token = json.dumps(event), {'Authorization': 'Bearer ' + self.TOKEN}
        with patch.object(sys, 'stderr') as log:
            self.assertEqual(self.post(port, body)[0], 401)
            self.assertNotIn('last_contact_at', self.meta('raf'))
            self.assertEqual(self.post(port, body, **token), (200, {'status': 'ok'}))
            self.assertEqual(self.meta('raf')['last_contact_from'], 'them')
            self.assertEqual(self.post(port, json.dumps(dict(event, ref='mailto:yok@ornek.example')), **token), (200, {'status': 'ok'}))
            for bad in (json.dumps(dict(event, text='Merhaba')), '[]', '"x"', '5', 'null'):
                self.assertEqual(self.post(port, bad, **token)[0], 400, bad)
            self.assertEqual(self.post(port, b'{"ref":"' + b'x' * (1024 * 1024) + b'"}', **token)[0], 413)
            self.assertEqual(self.post(port, json.dumps(dict(event, event_id='x' * 1000000)), **token)[0], 400)
        self.assertNotIn('@', ''.join(str(call) for call in log.mock_calls))
        self.assertEqual([path.name for path in self.vault.iterdir()], ['tasks'])  # no capture was written

    def test_a_task_that_cannot_be_written_shows_only_on_the_server(self):
        port = self.serve(state=self.state)
        body = json.dumps({'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'})
        with patch.object(sira_module, 'temas', return_value={'status': 'refused', 'matched': 1}), patch.object(sys, 'stderr') as log:
            self.assertEqual(self.post(port, body), (200, {'status': 'ok'}))
        said = ''.join(str(call) for call in log.mock_calls)
        self.assertIn('could not be written', said)
        self.assertNotIn('@', said)

    def test_a_wrong_address_names_every_endpoint(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.serve(state=self.state), timeout=30)
        self.addCleanup(connection.close)
        connection.request('POST', '/yanlis', '{}')
        self.assertIn('/temas', json.loads(connection.getresponse().read())['message'])

    def test_a_browser_page_and_a_server_without_state_get_nothing(self):
        self.create('raf', contact_ref=MAIL)
        body = json.dumps({'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'})
        self.assertEqual(self.post(self.serve(state=self.state), body, Origin='https://kotu.example')[0], 403)
        self.assertEqual(self.post(self.serve(), body)[0], 404)
        self.assertNotIn('last_contact_at', self.meta('raf'))


class WebSiraTest(web_test.WebFixture):
    def add(self, ident, **fields):
        return self.core.run_json('task-create', {'source': f'tasks/{ident}.md', 'text': 'Üç duvar rafı.', 'metadata': {
            'id': ident, 'title': ident, 'status': 'waiting', 'owner': 'ben', **fields}})

    def test_rows_buttons_and_counts(self):
        self.add('raf', contact='<img src=x onerror=alert(1)>', contact_ref=MAIL, created_at=day(9), next_action='Ölçü onayı')
        self.add('ozel', contact='Özel Kişi', visibility='private')
        cookie, csrf = self.login()
        _, data = self.get_json('/api/gorevler', cookie)
        row = next(g for g in data['gorevler'] if g['id'] == 'raf')
        self.assertEqual({key: row[key] for key in ('sira', 'kisi', 'sonraki', 'gun', 'gun_bekleme', 'yeni_temas')},
                         {'sira': 'onda', 'kisi': '<img src=x onerror=alert(1)>', 'sonraki': 'Ölçü onayı', 'gun': 9, 'gun_bekleme': True, 'yeni_temas': False})
        self.assertEqual(data['acik_sayilari'], {'toplam': 2, 'aktif': 1, 'bekleyen': 1, 'engellenmis': 0})
        self.assertNotIn('siparis', json.dumps(data))
        self.assertNotIn('Özel Kişi', json.dumps(data, ensure_ascii=False))

        def press(status, revision):
            response, body = self.request('POST', '/api/gorev/durum', self.write_headers(cookie, csrf),
                                          {'id': 'raf', 'revizyon': revision, 'durum': status})
            return response.status, json.loads(body)
        self.assertEqual(self.core.run_json('temas', {'ref': MAIL, 'from': 'them', 'at': moment(minutes=1), 'event_id': 'e'})['matched'], 1)
        _, data = self.get_json('/api/gorevler', cookie)
        self.assertTrue(next(g for g in data['gorevler'] if g['id'] == 'raf')['yeni_temas'])
        status, body = press('waiting', 2)
        self.assertEqual((status, body['gorev']['gun'], body['gorev']['sira'], body['gorev']['yeni_temas']), (200, 9, 'onda', False))
        self.assertEqual(press('done', 2)[0], 409)  # pressed on a page that is behind
        status, body = press('active', 3)
        self.assertEqual((status, body['gorev']['sira'], body['gorev']['gun_bekleme']), (200, 'sende', False))

    def test_still_waiting_dates_a_hand_written_task(self):
        self.write('tasks/elle.md', '---\nkind: task\nid: elle\nstatus: waiting\n---\nGövde.\n')
        self.core.run('sync')
        view = self.core.set_status({'id': 'elle', 'revizyon': 1, 'durum': 'waiting'})['gorev']
        self.assertEqual((view['gun'], view['gun_bekleme'], view['guncelleme']), (0, True, day(0)))
        self.write('tasks/tarihli.md', f'---\nkind: task\nid: tarihli\nstatus: waiting\nupdated_at: {day(16)}\n---\nGövde.\n')
        self.core.run('sync')
        view = self.core.set_status({'id': 'tarihli', 'revizyon': 1, 'durum': 'waiting'})['gorev']
        self.assertEqual((view['gun'], view['guncelleme']), (16, day(0)))

    @unittest.skipUnless(shutil.which('node'), 'Node.js is only needed for this browser-side test')
    def test_the_cockpit_draws_both_lists_and_sends_the_buttons(self):
        script = Path(__file__).with_name('v3_web_sira_test.js')
        for read_only in ('0', '1'):
            with self.subTest(read_only=read_only):
                completed = subprocess.run(['node', str(script), read_only], input=web_test.ui.APP_JS, encoding='utf-8',
                                           capture_output=True, timeout=web_test.NODE_TIMEOUT)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)


if __name__ == '__main__':
    unittest.main()
