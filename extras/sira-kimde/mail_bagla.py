#!/usr/bin/env python3
"""Sıra Kimde, posta: IMAP'ten yalnız başlık okur, "şu adresle temas oldu" olayını Beyin'e iletir.

    python3 mail_bagla.py --sunucu imap.ornek.com --kullanici ben@ornek.com --parola-dosyasi ~/.sira-parola --kasa <kasa>

Konu ve gövde hiç istenmez. Klasörler salt okunur açılır (EXAMINE); okundu işareti değişmez.
"""
import argparse
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parsedate_to_datetime
import imaplib
import json
from pathlib import Path
import re
import ssl
import sys
import time

import beyine_ilet

ISTEK = '(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO CC DATE MESSAGE-ID AUTO-SUBMITTED PRECEDENCE LIST-ID)])'
ILK_GUN = 30  # ilk çalıştırmada ve sunucu numaraları yenilediğinde geriye bakılan süre
EN_ESKI = datetime(2000, 1, 1, tzinfo=timezone.utc)
AYLAR = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()  # IMAP tarihi yerel dile bağlı değildir
ADRES = re.compile(r'[^@\s<>()\[\]\\,;:?"\']+@[^@\s<>()\[\]\\,;:?"\']+\.[^@\s<>()\[\]\\,;:?"\']+')  # Beyin '?' kabul etmez
MAKINE = re.compile(r'(no|do[-_.]?not)[-_.]?reply|^(mailer-daemon|postmaster)$|^bounces?([+.-]|$)')


def adresler(basliklar, ad):
    bulunan = []
    for deger in basliklar.get_all(ad, []):  # ayrı ayrı: bozuk bir başlık diğerini düşürmesin
        for _, adres in getaddresses([str(deger)]):
            if len(adres) <= 254 and ADRES.fullmatch(adres):
                bulunan.append(adres.lower())
    return list(dict.fromkeys(bulunan))


def olaylar(basliklar, gelen, ben, varis, yedek_kimlik):
    """Bir mesajın olayları. `varis`: sunucudaki saat (Date bozuk, ileri ya da saçma eski ise kullanılır)."""
    if str(basliklar.get('auto-submitted', 'no')).strip().lower() != 'no' or basliklar.get('list-id') \
            or str(basliklar.get('precedence', '')).strip().lower() in ('bulk', 'list', 'junk', 'auto_reply'):
        return []
    if gelen:
        kisiler = adresler(basliklar, 'from')
        if len(kisiler) != 1:  # birden çok gönderen: kimle temas olduğu belli değil
            return []
    else:
        kisiler = adresler(basliklar, 'to') + adresler(basliklar, 'cc')
    try:
        an = parsedate_to_datetime(str(basliklar['date']))
        # Beyin'in reddedeceği bir tarih (örneğin 1. yıl) kalınan yeri sonsuza dek kilitlerdi.
        if an.tzinfo is None or not EN_ESKI <= an <= datetime.now(timezone.utc) + timedelta(minutes=5):
            an = varis
    except (TypeError, ValueError, OverflowError):
        an = varis
    kimlik = str(basliklar.get('message-id', '')).strip() or yedek_kimlik
    return [beyine_ilet.olay('mailto:' + adres, 'them' if gelen else 'me', an, kimlik + '\0' + adres)
            for adres in dict.fromkeys(kisiler) if adres != ben and not MAKINE.search(adres.partition('@')[0])]


def gonderilmis(imap):
    """`\\Sent` özellikli klasörün adı (select'e verilecek haliyle); yoksa None. Ada bakılmaz."""
    durum, satirlar = imap.list()
    for satir in satirlar if durum == 'OK' else []:
        satir, sabit = satir if isinstance(satir, tuple) else (satir, None)
        parca = re.match(rb'\(([^)]*)\) (?:"(?:\\.|[^"\\])*"|NIL) (.+)', satir or b'')
        if parca and b'\\sent' in parca[1].lower().split():
            ad = parca[2] if sabit is None else sabit
            if sabit is None and ad.startswith(b'"'):
                return ad
            return b'"' + ad.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'
    return None


def tamam(cevap):
    durum, veri = cevap
    if durum != 'OK':
        raise imaplib.IMAP4.error('sunucu komutu reddetti')
    return veri


def mesajlar(imap, uidler):
    """(uid, varış saati, başlıklar) sırayla."""
    for bas in range(0, len(uidler), 100):
        veri = tamam(imap.uid('FETCH', ','.join(map(str, uidler[bas:bas + 100])), ISTEK))
        sonuc = {}
        for sira, parca in enumerate(veri):
            if not isinstance(parca, tuple):
                continue
            # Sunucu UID'yi başlık bloğundan önce de sonra da yazabilir.
            ust = parca[0] + (veri[sira + 1] if sira + 1 < len(veri) and isinstance(veri[sira + 1], bytes) else b'')
            uid = re.search(rb'\bUID (\d+)', ust)
            saat = imaplib.Internaldate2tuple(ust)
            if uid:
                varis = datetime.fromtimestamp(time.mktime(saat) if saat else time.time(), timezone.utc)
                sonuc[int(uid[1])] = (varis, BytesHeaderParser().parsebytes(parca[1]))
        for uid in sorted(sonuc):
            yield (uid, *sonuc[uid])


def klasor(imap, ad, gelen, ben, kayit, gonder, kaydet):
    """Son çalıştırmadan sonrakileri iletir; `kayit` her mesajda ilerler ve saklanır. (iletilen, reddedilen, hepsi bitti mi)"""
    tamam(imap.select(ad, readonly=True))
    gecerlilik = int(imap.response('UIDVALIDITY')[1][0])
    if kayit.get('uidvalidity') != gecerlilik:
        kayit.clear()
        kayit.update(uidvalidity=gecerlilik, uid=0)
    son = kayit['uid']
    if son:
        kosul = f'UID {son + 1}:*'
    else:
        gun = datetime.now() - timedelta(days=ILK_GUN)
        kosul = f'SINCE {gun.day}-{AYLAR[gun.month - 1]}-{gun.year}'
    # "n:*" hiç yeni mesaj yokken son mesajı yine döndürür.
    uidler = sorted(uid for uid in map(int, (tamam(imap.uid('SEARCH', kosul))[0] or b'').split()) if uid > son)
    sayi = ret = 0
    for uid, varis, basliklar in mesajlar(imap, uidler):
        for olay in olaylar(basliklar, gelen, ben, varis, f'{gecerlilik}:{uid}:{gelen}'):
            sonuc = gonder(olay) if gonder else beyine_ilet.TAMAM
            if sonuc == beyine_ilet.MESGUL:
                return sayi, ret, False
            if sonuc == beyine_ilet.RET:
                ret += 1
            else:
                sayi += 1
        kayit['uid'] = uid
        kaydet()
    return sayi, ret, True


def calistir(args, parola):
    gonder = None if args.dene else beyine_ilet.gonderici(args)
    durum_dosyasi = Path(args.durum).expanduser()
    try:
        durum = json.loads(durum_dosyasi.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):  # yarım kalmış yazım da baştan başlar; olaylar tekrar edilebilir
        durum = {}

    def kaydet():
        if not args.dene:
            durum_dosyasi.write_text(json.dumps(durum), encoding='utf-8')

    ben = args.kullanici.lower()
    sayi, ret, bitti = 0, 0, True
    imap = imaplib.IMAP4_SSL(args.sunucu, args.port, ssl_context=ssl.create_default_context(), timeout=60)
    try:
        imap.login(args.kullanici, parola)
        giden = gonderilmis(imap)
        if giden is None:
            print('Sunucu gönderilmiş klasörünü (\\Sent) bildirmiyor; yalnız gelen kutusu okunuyor.', file=sys.stderr)
        for anahtar, ad in (('gelen', 'INBOX'), ('giden', giden)):
            if ad is None:
                continue
            adet, reddedilen, bitti = klasor(imap, ad, anahtar == 'gelen', ben, durum.setdefault(anahtar, {}), gonder, kaydet)
            sayi, ret = sayi + adet, ret + reddedilen
            if not bitti:
                break
    finally:
        try:
            imap.logout()
        except (OSError, imaplib.IMAP4.error):
            pass
    if args.dene:
        print(f'{sayi} olay bulundu. Hiçbir şey gönderilmedi.')
    else:
        print(f'{sayi} olay iletildi.')
    if ret:
        print(f'Beyin {ret} olayı görev dosyasına yazamadı; atlandı, yeniden denenmeyecek.', file=sys.stderr)
    if not bitti:
        print('Beyin olayı kabul etmedi; kalanlar bir sonraki çalıştırmada yeniden denenecek.', file=sys.stderr)
    return 0 if bitti else 1


def main(argv=None):
    secenek = argparse.ArgumentParser(description='IMAP başlıklarından temas olayı çıkarır.')
    secenek.add_argument('--sunucu', required=True, help='IMAP sunucusu')
    secenek.add_argument('--port', type=int, default=993)
    secenek.add_argument('--kullanici', required=True, help='posta adresiniz')
    secenek.add_argument('--parola-dosyasi', help='yoksa SIRA_PAROLA ortam değişkeni')
    secenek.add_argument('--durum', default='~/.sira-kimde-mail.json', help='kalınan yer; adres tutmaz')
    beyine_ilet.hedef_secenekleri(secenek)
    args = secenek.parse_args(argv)
    try:
        parola = beyine_ilet.gizli('SIRA_PAROLA', args.parola_dosyasi)
        if not parola:
            sys.exit('Parola yok: --parola-dosyasi ya da SIRA_PAROLA.')
        return calistir(args, parola)
    except Exception as exc:  # sunucunun ya da kitaplığın iletisi parolayı ya da adresi taşıyabilir: yazılmaz
        print(f'Posta okunamadı ({type(exc).__name__}). Sunucu, kullanıcı adı, parola ve dosya yollarını denetleyin.',
              file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
