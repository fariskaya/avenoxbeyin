"""Sıra Kimde bağlantıları (extras/sira-kimde): posta başlığından ve WhatsApp webhook'undan temas olayı.

Gerçek yerel soketlerde sahte IMAP sunucusu ve gerçek HTTP istekleri; `temas` alıcısı sahtedir.
Adresler ve numaralar uydurmadır.
"""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import imaplib
import io
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'extras/sira-kimde'))
import beyine_ilet  # noqa: E402
import mail_bagla  # noqa: E402
import whatsapp_bagla  # noqa: E402

PAROLA = 'uydurma-parola-7391'
BEN = 'ben@atolye.example'
SIMDI = '"06-Mar-2025 09:00:00 +0000"'
# Sahte `beyin.py temas --file -`: olayı kaydeder; yanında "mesgul" varsa geçici, "ret" varsa kalıcı reddeder.
SAHTE_BEYIN = '''import json, pathlib, sys
kasa = pathlib.Path(__file__).parent
assert sys.argv[1:] == ['temas', '--file', '-']
kayit = json.load(sys.stdin)
assert set(kayit) == {'ref', 'from', 'at', 'event_id'}
if (kasa / 'mesgul').exists():
    sys.exit(1)
if (kasa / 'ret').exists():
    sys.exit(3)
with open(kasa / 'olaylar.jsonl', 'a') as akis:
    akis.write(json.dumps(kayit) + '\\n')
print(json.dumps({'status': 'ok', 'matched': 0}, indent=2))
'''


def ileti(**basliklar):
    basliklar.setdefault('Date', 'Wed, 05 Mar 2025 10:00:00 +0000')
    return ''.join(f'{ad.replace("_", "-")}: {deger}\r\n' for ad, deger in basliklar.items()).encode() + b'\r\n'


class SahteImap(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), ImapOturumu)
        self.komutlar, self.hata, self.kopacak = [], None, None  # kopacak: bağlantının koptuğu FETCH sırası
        self.klasorler = {'INBOX': [7, {}], 'Yollanm&AUE-': [3, {}]}
        self.liste = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Sent"',
                      b'(\\HasNoChildren \\Sent) "/" "Yollanm&AUE-"']

    def ekle(self, klasor, uid, **basliklar):
        self.klasorler[klasor][1][uid] = ileti(**basliklar)


class ImapOturumu(socketserver.StreamRequestHandler):
    def yaz(self, *satirlar):
        self.wfile.write(b''.join(satir + b'\r\n' for satir in satirlar))

    def handle(self):
        sunucu, secili = self.server, None
        self.yaz(b'* OK hazir')
        for satir in self.rfile:
            satir = satir.decode().rstrip('\r\n')
            sunucu.komutlar.append(satir)
            etiket, komut, kalan = (satir.split(' ', 2) + [''])[:3]
            tamam = etiket.encode() + b' OK bitti'
            if komut == 'CAPABILITY':
                self.yaz(b'* CAPABILITY IMAP4rev1', tamam)
            elif komut == 'LOGIN' and sunucu.hata:
                self.yaz(f'{etiket} NO {sunucu.hata}'.encode())
            elif komut == 'LIST':
                self.yaz(*[b'* LIST ' + satir for satir in sunucu.liste], tamam)
            elif komut in ('EXAMINE', 'SELECT'):
                secili = sunucu.klasorler[kalan.strip('"')]
                self.yaz(b'* OK [UIDVALIDITY %d] ok' % secili[0], tamam)
            elif komut == 'UID' and kalan.startswith('SEARCH'):
                aralik = re.search(r'UID (\d+):\*', kalan)
                uidler = sorted(secili[1])
                if aralik:  # gerçek sunucu gibi: "n:*" en azından son mesajı döndürür
                    uidler = [u for u in uidler if u >= int(aralik[1])] or uidler[-1:]
                self.yaz(b'* SEARCH ' + ' '.join(map(str, uidler)).encode(), tamam)
            elif komut == 'UID' and kalan.startswith('FETCH'):
                if sum(' UID FETCH ' in k for k in sunucu.komutlar) == sunucu.kopacak:
                    return
                for sira, uid in enumerate(map(int, kalan.split()[1].split(',')), 1):
                    blok = secili[1][uid]
                    self.wfile.write(b'* %d FETCH (INTERNALDATE %s BODY[HEADER.FIELDS (FROM)] {%d}\r\n%s UID %d)\r\n'
                                     % (sira, SIMDI.encode(), len(blok), blok, uid))
                self.yaz(tamam)
            elif komut == 'LOGOUT':
                self.yaz(b'* BYE', tamam)
                return
            else:
                self.yaz(tamam)


class Temel(unittest.TestCase):
    def setUp(self):
        gecici = tempfile.TemporaryDirectory(prefix='sira-kimde-')
        self.addCleanup(gecici.cleanup)
        self.kok = Path(gecici.name).resolve()
        (self.kok / 'beyin.py').write_text(SAHTE_BEYIN, encoding='utf-8')

    def gelenler(self):
        dosya = self.kok / 'olaylar.jsonl'
        return [json.loads(s) for s in dosya.read_text(encoding='utf-8').splitlines()] if dosya.exists() else []

    def calistir(self, sunucu):
        threading.Thread(target=sunucu.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(sunucu.server_close)
        self.addCleanup(sunucu.shutdown)
        return sunucu


class PostaTest(Temel):
    def setUp(self):
        super().setUp()
        self.imap = self.calistir(SahteImap())
        self.parola = self.kok / 'parola'
        self.parola.write_text(PAROLA + '\n', encoding='utf-8')
        os.chmod(self.parola, 0o600)
        self.durum = self.kok / 'durum.json'
        self.baglantilar = []

        def sifresiz(host, port, ssl_context, timeout):  # sahte sunucu TLS konuşmaz; bağlam ayrıca denetlenir
            self.baglantilar.append(ssl_context)
            return imaplib.IMAP4(host, port, timeout=timeout)
        yama = patch.object(mail_bagla.imaplib, 'IMAP4_SSL', sifresiz)
        yama.start()
        self.addCleanup(yama.stop)

    def posta(self, *ek, hedef=None):
        cikti = io.StringIO()
        argv = ['--sunucu', '127.0.0.1', '--port', str(self.imap.server_address[1]), '--kullanici', BEN,
                '--parola-dosyasi', str(self.parola), '--durum', str(self.durum),
                *(['--kasa', str(self.kok)] if hedef is None else hedef), *ek]
        with redirect_stdout(cikti), redirect_stderr(cikti):
            kod = mail_bagla.main(argv)
        return kod, cikti.getvalue()

    def refler(self):
        return [(o['ref'], o['from']) for o in self.gelenler()]

    def test_only_headers_are_asked_read_only_and_both_directions_arrive(self):
        self.imap.ekle('INBOX', 4, From='=?utf-8?b?xZ51bGU=?= <Sule@Kagit.example>', To=BEN, Message_ID='<a@x>')
        self.imap.ekle('Yollanm&AUE-', 9, From=BEN, To='"Ak, Deniz" <deniz@ahsap.example>, ' + BEN,
                       Cc='noreply@kargo.example, usta@ahsap.example', Message_ID='<b@x>')
        kod, cikti = self.posta()
        self.assertEqual(kod, 0, cikti)
        self.assertEqual(self.refler(), [('mailto:sule@kagit.example', 'them'), ('mailto:deniz@ahsap.example', 'me'),
                                         ('mailto:usta@ahsap.example', 'me')])
        self.assertEqual(self.gelenler()[0]['at'], '2025-03-05T10:00:00+00:00')
        self.assertEqual(len({o['event_id'] for o in self.gelenler()}), 3)
        komutlar = [k.split(' ', 1)[1] for k in self.imap.komutlar]
        self.assertFalse([k for k in komutlar if k.startswith(('SELECT', 'STORE', 'UID STORE'))])
        self.assertEqual([k for k in komutlar if k.startswith('EXAMINE')], ['EXAMINE INBOX', 'EXAMINE "Yollanm&AUE-"'])
        istekler = [k for k in komutlar if k.startswith('UID FETCH')]
        self.assertEqual(len(istekler), 2)
        for istek in istekler:
            self.assertEqual(istek.split(' ', 3)[3], mail_bagla.ISTEK)
        self.assertNotRegex(mail_bagla.ISTEK, r'SUBJECT|TEXT|RFC822|BODY(?!\.PEEK\[HEADER)')
        self.assertEqual(self.baglantilar[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(self.baglantilar[0].check_hostname)
        self.assertNotIn('@', cikti)

    def test_machine_mail_and_unclear_senders_are_skipped(self):
        atlanan = [dict(From='a@x.example', Auto_Submitted='auto-replied'), dict(From='a@x.example', Precedence='bulk'),
                   dict(From='a@x.example', List_Id='<liste.x.example>'), dict(From='no-reply@x.example'),
                   dict(From='donotreply@x.example'), dict(From='MAILER-DAEMON@x.example'),
                   dict(From='a@x.example, b@x.example'), dict(From='bozuk <<>> @@'), dict(From=BEN),
                   dict(Subject='gonderensiz')]
        for uid, basliklar in enumerate(atlanan, 1):
            self.imap.ekle('INBOX', uid, **basliklar)
        iki = b'From: a@x.example\r\nFrom: b@x.example\r\n\r\n'
        self.imap.klasorler['INBOX'][1][len(atlanan) + 1] = iki
        self.imap.klasorler['INBOX'][1][len(atlanan) + 2] = b'From: \xff\xfe <c@x.example>\r\nDate: dun\r\n\r\n'
        self.imap.ekle('INBOX', 50, From='d@x.example', Auto_Submitted='no', Date='Fri, 05 Mar 2999 10:00:00 +0000')
        self.imap.ekle('INBOX', 51, From='e@x.example', Date='Fri, 01 Jan 1971 00:00:00 +0000')
        self.imap.ekle('INBOX', 52, From='soru?@x.example')
        kod, cikti = self.posta()
        self.assertEqual(kod, 0, cikti)
        self.assertEqual(self.refler(), [('mailto:c@x.example', 'them'), ('mailto:d@x.example', 'them'),
                                         ('mailto:e@x.example', 'them')])
        # Bozuk, ileri ya da saçma eski tarih yerine sunucunun varış saati.
        self.assertEqual({o['at'] for o in self.gelenler()}, {'2025-03-06T09:00:00+00:00'})

    def test_later_runs_take_only_new_mail_until_the_folder_is_renumbered(self):
        self.imap.ekle('INBOX', 4, From='a@x.example', Message_ID='<a@x>')
        self.posta()
        self.assertRegex(' '.join(self.imap.komutlar), r'UID SEARCH SINCE \d+-[A-Z][a-z]{2}-\d{4}')
        self.posta()
        self.assertEqual(len(self.gelenler()), 1)
        self.imap.ekle('INBOX', 5, From='b@x.example', Message_ID='<b@x>')
        self.posta()
        self.assertEqual(self.refler()[1:], [('mailto:b@x.example', 'them')])
        self.assertNotIn('@', self.durum.read_text(encoding='utf-8'))
        self.imap.klasorler['INBOX'] = [8, {}]
        self.imap.ekle('INBOX', 1, From='c@x.example', Message_ID='<c@x>')
        self.posta()
        self.assertEqual(self.refler()[2:], [('mailto:c@x.example', 'them')])

    def test_a_busy_brain_loses_nothing(self):
        self.imap.ekle('INBOX', 4, From='a@x.example', Message_ID='<a@x>')
        (self.kok / 'mesgul').touch()
        kod, cikti = self.posta()
        self.assertEqual((kod, self.gelenler()), (1, []), cikti)
        (self.kok / 'mesgul').unlink()
        self.assertEqual(self.posta()[0], 0)
        self.assertEqual(self.refler(), [('mailto:a@x.example', 'them')])

    def test_a_lost_connection_keeps_what_was_sent(self):
        for uid in range(1, 251):
            self.imap.ekle('INBOX', uid, From=f'a{uid}@x.example')
        self.imap.kopacak = 3
        gonderilen = []
        with patch.object(mail_bagla.beyine_ilet, 'gonderici', lambda args: lambda olay: gonderilen.append(olay['ref']) or 0):
            self.assertEqual(self.posta()[0], 1)
            self.assertEqual(len(gonderilen), 200)
            self.assertEqual(self.posta()[0], 0)
        self.assertEqual((len(gonderilen), len(set(gonderilen))), (250, 250))

    def test_a_final_refusal_is_counted_and_passed(self):
        self.imap.ekle('INBOX', 4, From='a@x.example', Message_ID='<a@x>')
        (self.kok / 'ret').touch()
        kod, cikti = self.posta()
        self.assertEqual(kod, 0, cikti)
        self.assertIn('0 olay iletildi', cikti)
        self.assertIn('1 olay', cikti.replace('0 olay iletildi', ''))
        self.assertNotIn('@', cikti)
        (self.kok / 'ret').unlink()
        self.assertEqual((self.posta()[0], self.gelenler()), (0, []))

    def test_trial_counts_without_sending_or_remembering(self):
        self.imap.ekle('INBOX', 4, From='a@x.example')
        kod, cikti = self.posta('--dene', hedef=[])
        self.assertEqual(kod, 0)
        self.assertIn('1 olay bulundu', cikti)
        self.assertNotIn('a@x', cikti)
        self.assertEqual((self.gelenler(), self.durum.exists()), ([], False))

    def test_without_the_sent_mark_no_folder_name_is_guessed(self):
        self.imap.liste = self.imap.liste[:2]
        kod, cikti = self.posta()
        self.assertEqual(kod, 0)
        self.assertIn('\\Sent', cikti)
        self.assertEqual([k for k in self.imap.komutlar if 'EXAMINE' in k][0].split(' ', 1)[1], 'EXAMINE INBOX')
        self.assertEqual(sum('EXAMINE' in k for k in self.imap.komutlar), 1)

    def test_the_password_stays_out_of_messages_and_open_files_are_refused(self):
        self.imap.hata = 'parola yanlis: ' + PAROLA
        kod, cikti = self.posta()
        self.assertEqual(kod, 1)
        self.assertIn('Posta okunamadı', cikti)
        self.assertNotIn(PAROLA, cikti)
        if os.name != 'nt':
            os.chmod(self.parola, 0o644)
            with self.assertRaises(SystemExit) as red:
                self.posta()
            self.assertIn('chmod 600', str(red.exception))
            self.assertNotIn(PAROLA, str(red.exception))

    def test_the_server_address_takes_the_same_events_with_the_token(self):
        gorulen = []

        class Ingest(BaseHTTPRequestHandler):
            kod = 302

            def log_message(self, *args):
                pass

            def do_POST(self):
                govde = self.rfile.read(int(self.headers['Content-Length']))
                gorulen.append((self.path, self.headers['Authorization'], json.loads(govde)))
                self.send_response(Ingest.kod)
                self.send_header('Location', '/baska')
                self.send_header('Content-Length', '16')
                self.end_headers()
                self.wfile.write(b'{"status": "ok"}')

        sunucu = self.calistir(ThreadingHTTPServer(('127.0.0.1', 0), Ingest))
        token = self.kok / 'token'
        token.write_text('uydurma-token', encoding='utf-8')
        os.chmod(token, 0o600)
        hedef = ['--adres', f'http://127.0.0.1:{sunucu.server_port}', '--token-dosyasi', str(token)]
        self.imap.ekle('INBOX', 4, From='a@x.example', Message_ID='<a@x>')
        self.assertEqual(self.posta(hedef=hedef)[0], 1)  # yönlendirme izlenmez
        Ingest.kod = 200
        self.assertEqual(self.posta(hedef=hedef)[0], 0)
        self.assertEqual([(p, a) for p, a, _ in gorulen], [('/temas', 'Bearer uydurma-token')] * 2)
        self.assertEqual(gorulen[0][2], gorulen[1][2])


SIR = 'uydurma-imza-sirri-123456'
NUMARA = '905550000001'


def openwa(event='message.received', **data):
    mesaj = {'id': 'false_1', 'from': NUMARA + '@c.us', 'to': '905550000009@c.us', 'chatId': NUMARA + '@c.us',
             'body': 'GIZLI-METIN', 'type': 'text', 'timestamp': 1700000000, 'fromMe': event == 'message.sent',
             'isGroup': False, 'kind': 'individual'}
    if event == 'message.sent':
        mesaj.update({'from': mesaj['to'], 'to': mesaj['from']})
    return {'event': event, 'sessionId': 's', 'data': {**mesaj, **data}}


def meta(*mesajlar, field='messages'):
    anahtar = 'messages' if field == 'messages' else 'message_echoes'
    return {'object': 'whatsapp_business_account', 'entry': [{'id': '1', 'changes': [{'field': field, 'value': {
        'contacts': [{'wa_id': NUMARA, 'profile': {'name': 'GIZLI-AD'}}], anahtar: list(mesajlar)}}]}]}


def mm(**ek):
    return {'from': NUMARA, 'id': 'wamid.1', 'timestamp': '1700000000', 'type': 'text', 'text': {'body': 'GIZLI'}, **ek}


class WhatsappTest(Temel):
    def setUp(self):
        super().setUp()
        self.gonder = beyine_ilet.gonderici(type('A', (), {'kasa': str(self.kok)}))
        self.alici = self.calistir(whatsapp_bagla.Alici(('127.0.0.1', 0), {'/meta': SIR, '/openwa': SIR}, 'dogrulama',
                                                  self.gonder))
        self.cikti = io.StringIO()
        for akis in (redirect_stdout(self.cikti), redirect_stderr(self.cikti)):
            akis.__enter__()
            self.addCleanup(akis.__exit__, None, None, None)

    def istek(self, yol, veri=None, imza=None, yontem='POST', basliklar=None):
        govde = veri if isinstance(veri, bytes) else json.dumps(veri).encode()
        if basliklar is None:
            ad = 'X-Hub-Signature-256' if yol == '/meta' else 'X-OpenWA-Signature'
            if imza is None:
                imza = 'sha256=' + hmac.new(SIR.encode(), govde, hashlib.sha256).hexdigest()
            basliklar = {ad: imza} if imza else {}
        baglanti = http.client.HTTPConnection('127.0.0.1', self.alici.server_port, timeout=60)
        self.addCleanup(baglanti.close)
        baglanti.request(yontem, yol, govde if yontem == 'POST' else None, basliklar)
        cevap = baglanti.getresponse()
        return cevap.status, cevap.read()

    def test_unsigned_and_forged_requests_are_refused(self):
        for yol, veri in (('/openwa', openwa()), ('/meta', meta(mm()))):
            for imza in ('', 'sha256=' + '0' * 64, 'sha256=ü', 'sha1=abc'):
                with self.subTest(yol=yol, imza=imza):
                    self.assertEqual(self.istek(yol, veri, imza)[0], 401)
        baskasi = 'sha256=' + hmac.new(SIR.encode(), b'{}', hashlib.sha256).hexdigest()
        self.assertEqual(self.istek('/openwa', openwa(), baskasi)[0], 401)
        self.assertEqual(self.gelenler(), [])

    def test_both_formats_give_only_the_contact(self):
        self.assertEqual(self.istek('/openwa', openwa())[0], 200)
        self.assertEqual(self.istek('/openwa', openwa('message.sent', id='true_2'))[0], 200)
        self.assertEqual(self.istek('/meta', meta(mm()))[0], 200)
        giden = {'from': '905550000009', 'to': '+' + NUMARA, 'id': 'wamid.2', 'timestamp': '1700000001', 'type': 'text'}
        self.assertEqual(self.istek('/meta', meta(giden, field='smb_message_echoes'))[0], 200)
        self.assertEqual([(o['ref'], o['from']) for o in self.gelenler()],
                         [('tel:+' + NUMARA, 'them'), ('tel:+' + NUMARA, 'me')] * 2)
        self.assertEqual(self.gelenler()[0]['event_id'], hashlib.sha256(b'false_1').hexdigest())
        self.assertEqual(self.gelenler()[0]['at'], '2023-11-14T22:13:20+00:00')
        kayit = (self.kok / 'olaylar.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('GIZLI', kayit)
        self.assertNotRegex(self.cikti.getvalue(), 'GIZLI|9055')

    def test_groups_broadcasts_status_system_and_unknown_ids_are_skipped(self):
        grup = dict(isGroup=True, chatId='1203@g.us', author=NUMARA + '@c.us', kind='group')
        for veri in (openwa(**grup), openwa(senderPhone=NUMARA, **grup),
                     openwa(chatId='status@broadcast', isStatusBroadcast=True, kind='status'),
                     openwa(chatId='1@broadcast', kind='broadcast'), openwa(chatId='1@newsletter', kind='channel'),
                     openwa(chatId='998877665544@lid'), openwa('message.sent', chatId='998877665544@lid',
                                                              senderPhone=NUMARA),
                     openwa(type='revoked'), openwa(type='unknown'), openwa(id=''),
                     openwa(to=NUMARA + '@c.us'), {'event': 'session.status', 'data': {'status': 'ready'}}):
            with self.subTest(veri=veri['data']):
                self.assertEqual(self.istek('/openwa', veri)[0], 200)
        bsuid = mm(from_user_id='TR.1')
        del bsuid['from']
        for veri in (meta(mm(group_id='g1')), meta(mm(type='system')), meta(mm(type='reaction')), meta(bsuid),
                     meta({'to': NUMARA, 'id': 'w', 'timestamp': '1', 'type': 'revoke'}, field='smb_message_echoes'),
                     meta(mm(), field='history')):
            with self.subTest(veri=veri):
                self.assertEqual(self.istek('/meta', veri)[0], 200)
        self.assertEqual(self.gelenler(), [])
        # OpenWA numarayı kendisi çözdüyse (senderPhone) kullanılır.
        self.istek('/openwa', openwa(chatId='998877665544@lid', senderPhone=NUMARA))
        self.assertEqual([o['ref'] for o in self.gelenler()], ['tel:+' + NUMARA])

    def test_a_repeat_goes_once_and_a_busy_brain_asks_for_a_retry(self):
        (self.kok / 'mesgul').touch()
        self.assertEqual(self.istek('/openwa', openwa())[0], 503)
        (self.kok / 'mesgul').unlink()
        self.assertEqual([self.istek('/openwa', openwa())[0] for _ in range(3)], [200] * 3)
        self.assertEqual(len(self.gelenler()), 1)

    def test_a_final_refusal_is_not_asked_for_again(self):
        (self.kok / 'ret').touch()
        self.assertEqual(self.istek('/openwa', openwa())[0], 200)
        self.assertIn('yazamadı', self.cikti.getvalue())
        self.assertNotIn(NUMARA, self.cikti.getvalue())
        (self.kok / 'ret').unlink()
        self.assertEqual((self.istek('/openwa', openwa())[0], self.gelenler()), (200, []))

    def test_too_many_requests_at_once_get_503(self):
        acik = [socket.create_connection(('127.0.0.1', self.alici.server_port), timeout=10)
                for _ in range(whatsapp_bagla.ESZAMANLI)]
        for soket in acik:
            self.addCleanup(soket.close)
            soket.sendall(b'POST /openwa HTTP/1.1\r\n')
        with socket.create_connection(('127.0.0.1', self.alici.server_port), timeout=10) as fazla:
            self.assertIn(b' 503 ', fazla.recv(100))
        for soket in acik:
            soket.close()
        son = time.monotonic() + 10
        kod = 503
        while kod == 503 and time.monotonic() < son:
            try:
                kod = self.istek('/openwa', openwa())[0]
            except OSError:  # 503'ten sonra kapanan bağlantı
                time.sleep(0.05)
        self.assertEqual(kod, 200)

    def test_broken_huge_and_unlisted_requests(self):
        for govde in (b'{', b'[]', b'\xff', b'[' * 100000, json.dumps(meta(mm(timestamp='x'))).encode(),
                      b'{"object": "whatsapp_business_account", "entry": 5}'):
            with self.subTest(govde=govde[:40]):
                self.assertEqual(self.istek('/meta', govde)[0], 400)
        self.assertEqual(self.istek('/baska', openwa())[0], 404)
        for uzunluk, kod in ((str(whatsapp_bagla.GOVDE_SINIRI + 1), 413), ('-1', 411), ('9' * 5000, 411)):
            with self.subTest(uzunluk=uzunluk[:12]):
                with socket.create_connection(('127.0.0.1', self.alici.server_port), timeout=10) as soket:
                    soket.sendall(f'POST /openwa HTTP/1.1\r\nContent-Length: {uzunluk}\r\n\r\n'.encode())
                    self.assertIn(str(kod).encode(), soket.recv(100))
        self.assertEqual(self.gelenler(), [])

    def test_a_dripping_client_is_cut_off_while_others_are_served(self):
        with patch.object(whatsapp_bagla, 'ISTEK_SURESI', 1), \
                socket.create_connection(('127.0.0.1', self.alici.server_port), timeout=10) as yavas:
            yavas.sendall(b'POST /openwa HTTP/1.1\r\n')
            self.assertEqual(self.istek('/openwa', openwa())[0], 200)
            basla = time.monotonic()
            yavas.settimeout(0.2)
            while time.monotonic() - basla < 5:  # her bayt soket süresini yeniler
                try:
                    yavas.sendall(b'X')
                    if not yavas.recv(1):
                        break
                except TimeoutError:
                    continue
                except OSError:
                    break
            self.assertLess(time.monotonic() - basla, 4)

    def test_the_address_check_needs_the_right_token(self):
        yol = '/meta?hub.mode=subscribe&hub.challenge=4815&hub.verify_token='
        self.assertEqual(self.istek(yol + 'dogrulama', yontem='GET', basliklar={}), (200, b'4815'))
        self.assertEqual(self.istek(yol + 'yanlis', yontem='GET', basliklar={})[0], 404)
        self.assertNotIn('dogrulama', self.cikti.getvalue())

    def test_no_secret_no_listener(self):
        with patch.dict(os.environ, {'SIRA_META_SECRET': '', 'SIRA_OPENWA_SECRET': ''}), \
                self.assertRaises(SystemExit) as red:
            whatsapp_bagla.main(['--dene'])
        self.assertIn('İmzasız', str(red.exception))


if __name__ == '__main__':
    unittest.main()
