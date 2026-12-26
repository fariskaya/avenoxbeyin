#!/usr/bin/env python3
"""Sıra Kimde, WhatsApp: yerel webhook alıcısı; "şu numarayla temas oldu" olayını Beyin'e iletir.

    python3 whatsapp_bagla.py --openwa-secret-dosyasi ~/.sira-openwa --kasa <kasa>    (adres: /openwa)
    python3 whatsapp_bagla.py --meta-secret-dosyasi ~/.sira-meta --meta-verify-dosyasi ~/.sira-verify --kasa <kasa>    (/meta)

Metin, ad ve dosya alanları okunmaz, hiçbir yere yazılmaz. Günlükte adres ya da numara yoktur.

Biçim kaynakları (yalnız buralarda geçen alanlar kullanılır):
  Meta imzası ve doğrulama isteği:
    https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint
  Meta gelen mesaj, grup (group_id), telefondan giden (smb_message_echoes):
    .../whatsapp/webhooks/reference/messages/text  .../reference/messages/group  .../reference/smb_message_echoes
  OpenWA (commit 78c0b4b) imza başlığı, zarf ve mesaj alanları:
    https://github.com/rmyndharis/OpenWA/blob/main/src/modules/webhook/utils/deliver-once.ts
    https://github.com/rmyndharis/OpenWA/blob/main/src/modules/webhook/webhook-delivery.service.ts  (WebhookPayload)
    https://github.com/rmyndharis/OpenWA/blob/main/src/engine/interfaces/whatsapp-engine.interface.ts  (IncomingMessage)
"""
import argparse
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

import beyine_ilet

GOVDE_SINIRI = 4 << 20  # Meta 3 MB'a kadar gönderir; OpenWA küçük medyayı gövdeye koyar
ISTEK_SURESI = 30  # saniye: isteğin tamamı (başlık ve gövde) bu sürede gelmeli
ESZAMANLI = 16  # aynı anda açık istek; aşan 503 alır (imza gövde okunmadan denetlenemez)
HATIRLANAN = 10000  # tekrar teslimatı tanımak için tutulan olay sayısı


def telefon(rakamlar):
    rakamlar = str(rakamlar).removeprefix('+')
    return 'tel:+' + rakamlar if re.fullmatch(r'[1-9][0-9]{6,14}', rakamlar) else None


def _olay(ref, kimden, saniye, kimlik):
    if not ref or not kimlik or not isinstance(kimlik, str):
        return []
    an = datetime.fromtimestamp(min(int(saniye), int(time.time())), timezone.utc)
    return [beyine_ilet.olay(ref, kimden, an, kimlik)]


def meta_olaylari(veri):
    sonuc = []
    if veri.get('object') != 'whatsapp_business_account':
        return sonuc
    for giris in veri.get('entry', []):
        for degisim in giris.get('changes', []):
            alan = degisim.get('field')
            if alan == 'messages':
                liste, kimden, karsi = 'messages', 'them', 'from'
            elif alan == 'smb_message_echoes':
                liste, kimden, karsi = 'message_echoes', 'me', 'to'
            else:  # durum bildirimleri, geçmiş eşitleme, hesap olayları
                continue
            for mesaj in degisim.get('value', {}).get(liste, []):
                if 'group_id' in mesaj or mesaj.get('type') in (
                        'system', 'unsupported', 'errors', 'revoke', 'edit', 'reaction'):
                    continue
                # Numara bildirilmediyse (yalnız kullanıcı kimliği) eşleme yapılmaz.
                sonuc += _olay(telefon(mesaj.get(karsi, '')), kimden, mesaj.get('timestamp'), mesaj.get('id'))
    return sonuc


def openwa_olaylari(veri):
    kimden = {'message.received': 'them', 'message.sent': 'me'}.get(veri.get('event'))
    if not kimden:
        return []
    mesaj = veri.get('data', {})
    if mesaj.get('fromMe') is not (kimden == 'me') or mesaj.get('isGroup') or mesaj.get('isStatusBroadcast') \
            or mesaj.get('kind', 'individual') != 'individual' or mesaj.get('type') in ('revoked', 'unknown'):
        return []
    sohbet = str(mesaj.get('chatId', ''))
    if mesaj.get('from') == mesaj.get('to'):  # kendine not
        return []
    if sohbet.endswith('@c.us'):
        ref = telefon(sohbet.removesuffix('@c.us'))
    elif sohbet.endswith('@lid') and kimden == 'them' and mesaj.get('senderPhone'):
        ref = telefon(mesaj['senderPhone'])  # OpenWA'nın kendisinin çözdüğü numara
    else:
        ref = None
    return _olay(ref, kimden, mesaj.get('timestamp'), mesaj.get('id'))


# yol -> (imza başlığı, ayrıştırıcı)
YOLLAR = {'/meta': ('X-Hub-Signature-256', meta_olaylari), '/openwa': ('X-OpenWA-Signature', openwa_olaylari)}


class Alici(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, adres, sirlar, dogrulama, gonder):
        self.sirlar, self.dogrulama, self.gonder = sirlar, dogrulama, gonder
        self.iletilen, self.kilit = {}, threading.Lock()
        self.yer = threading.BoundedSemaphore(ESZAMANLI)
        if ':' in adres[0]:
            self.address_family = socket.AF_INET6
        super().__init__(adres, Istek)

    def process_request(self, request, client_address):
        if self.yer.acquire(blocking=False):
            return super().process_request(request, client_address)
        try:
            request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n')
        except OSError:
            pass
        self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.yer.release()

    def isle(self, olaylar):
        """Beyin meşgul değilse True; yazamadığı olay yeniden istenmez. --dene'de (gonder yok) yalnız sayar."""
        with self.kilit:
            yeni = [olay for olay in olaylar if olay['event_id'] not in self.iletilen]
            for olay in yeni:
                sonuc = self.gonder(olay) if self.gonder else beyine_ilet.TAMAM
                if sonuc == beyine_ilet.RET:
                    print('Beyin bir olayı görev dosyasına yazamadı; atlandı.', file=sys.stderr, flush=True)
                elif sonuc == beyine_ilet.MESGUL:
                    print('Beyin olayı kabul etmedi; gönderene 503 döndü.', file=sys.stderr, flush=True)
                    return False
                self.iletilen[olay['event_id']] = None
                if len(self.iletilen) > HATIRLANAN:
                    del self.iletilen[next(iter(self.iletilen))]
            if yeni:
                print(f'{len(yeni)} olay ' + ('iletildi.' if self.gonder else 'bulundu (gönderilmedi).'), flush=True)
        return True

    def handle_error(self, request, client_address):
        print('Bir bağlantı yarıda kaldı.', file=sys.stderr, flush=True)  # iz dökümü istek içeriği taşıyabilir


class Istek(BaseHTTPRequestHandler):
    timeout = 10

    def handle(self):
        # Soket süresi her baytta yenilenir; damla damla gönderen için toplam süre ayrıca sınırlanır.
        self.sayac = threading.Timer(ISTEK_SURESI, self.kes)
        self.sayac.daemon = True
        self.sayac.start()
        try:
            super().handle()
        finally:
            self.sayac.cancel()

    def kes(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def log_message(self, *args):  # istek satırı doğrulama token'ını taşır
        pass

    def cevap(self, kod, govde=b''):
        self.send_response(kod)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(govde)))
        self.end_headers()
        self.wfile.write(govde)

    def do_GET(self):  # Meta'nın adres doğrulaması
        adres = urlsplit(self.path)
        soru = {ad: degerler[0] for ad, degerler in parse_qs(adres.query).items()}
        beklenen = self.server.dogrulama
        if adres.path == '/meta' and beklenen and soru.get('hub.mode') == 'subscribe' \
                and hmac.compare_digest(soru.get('hub.verify_token', '').encode(), beklenen.encode()):
            self.cevap(200, soru.get('hub.challenge', '').encode())
        else:
            self.cevap(404)

    def do_POST(self):
        yol = urlsplit(self.path).path
        sir = self.server.sirlar.get(yol)
        if not sir:
            return self.cevap(404)
        uzunluk = self.headers.get('Content-Length', '')
        if not re.fullmatch(r'[0-9]{1,10}', uzunluk):
            return self.cevap(411)
        if int(uzunluk) > GOVDE_SINIRI:
            return self.cevap(413)
        govde = self.rfile.read(int(uzunluk))
        self.sayac.cancel()  # istek geldi; Beyin'e iletim süresi bundan sayılmaz
        if len(govde) != int(uzunluk):
            return self.cevap(400)
        baslik, ayristir = YOLLAR[yol]
        imza = 'sha256=' + hmac.new(sir.encode(), govde, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(self.headers.get(baslik, '').encode('latin-1'), imza.encode()):
            return self.cevap(401)
        try:
            olaylar = ayristir(json.loads(govde))
        except (ValueError, TypeError, AttributeError, OverflowError, OSError, RecursionError):
            return self.cevap(400)
        self.cevap(200 if self.server.isle(olaylar) else 503)


def main(argv=None):
    secenek = argparse.ArgumentParser(description='WhatsApp webhook alıcısı (Meta Cloud API, OpenWA).')
    secenek.add_argument('--dinle', default='127.0.0.1', help='dinlenecek arayüz (varsayılan 127.0.0.1)')
    secenek.add_argument('--port', type=int, default=8485)
    secenek.add_argument('--meta-secret-dosyasi', help='Meta uygulama sırrı (yoksa SIRA_META_SECRET)')
    secenek.add_argument('--meta-verify-dosyasi', help='Meta doğrulama token\'ı (yoksa SIRA_META_VERIFY)')
    secenek.add_argument('--openwa-secret-dosyasi', help='OpenWA webhook sırrı (yoksa SIRA_OPENWA_SECRET)')
    beyine_ilet.hedef_secenekleri(secenek)
    args = secenek.parse_args(argv)
    sirlar = {'/meta': beyine_ilet.gizli('SIRA_META_SECRET', args.meta_secret_dosyasi),
              '/openwa': beyine_ilet.gizli('SIRA_OPENWA_SECRET', args.openwa_secret_dosyasi)}
    if not any(sirlar.values()):
        sys.exit('İmza sırrı verin: Meta ya da OpenWA. İmzasız istek kabul edilmez.')
    gonder = None if args.dene else beyine_ilet.gonderici(args)
    sunucu = Alici((args.dinle, args.port), sirlar,
                   beyine_ilet.gizli('SIRA_META_VERIFY', args.meta_verify_dosyasi), gonder)
    print('Dinleniyor: port %d, yol %s' % (sunucu.server_port, ' '.join(yol for yol, sir in sirlar.items() if sir)),
          flush=True)
    try:
        sunucu.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sunucu.server_close()


if __name__ == '__main__':
    main()
