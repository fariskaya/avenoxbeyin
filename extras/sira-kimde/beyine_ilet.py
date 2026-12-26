"""mail_bagla.py ve whatsapp_bagla.py'nin ortak parçası: sırrı okur, temas olayını Beyin'e iletir.

Olay yalnız dört alandır: {"ref": "mailto:…|tel:+…", "from": "them|me", "at": ISO 8601, "event_id": …}.
"""
import hashlib
import http.client
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from urllib.parse import urlsplit

TAMAM, MESGUL, RET = 0, 1, 3  # RET: Beyin'in kalıcı ret çıkış kodu; yeniden göndermek sonucu değiştirmez


def olay(ref, kimden, an, kimlik):
    """`an` saat dilimli datetime; `kimlik` olayı tekil yapan metin, yalnız özeti gider."""
    return {'ref': ref, 'from': kimden, 'at': an.isoformat(timespec='seconds'),
            'event_id': hashlib.sha256(kimlik.encode('utf-8', 'surrogateescape')).hexdigest()}


def gizli(ortam, dosya):
    """Sır: verildiyse yalnız sahibinin okuyabildiği dosyadan, yoksa ortam değişkeninden. Yoksa ''."""
    if not dosya:
        return os.environ.get(ortam, '').strip()
    with open(Path(dosya).expanduser(), 'rb') as akis:
        bilgi = os.fstat(akis.fileno())
        # Windows'ta bu bitler anlamsızdır; orada kullanıcı klasörünün izinleri geçerli.
        if os.name != 'nt' and (bilgi.st_uid != os.geteuid() or stat.S_IMODE(bilgi.st_mode) & 0o077):
            sys.exit(f'Sır dosyasını başka hesaplar da okuyabiliyor; önce: chmod 600 {dosya}')
        return akis.read(4096).decode('utf-8-sig').strip()


def hedef_secenekleri(secenek):
    hedef = secenek.add_mutually_exclusive_group()
    hedef.add_argument('--kasa', help="Beyin kasasının klasörü (aynı bilgisayar)")
    hedef.add_argument('--adres', help='ingest-server adresi, örneğin http://127.0.0.1:8484')
    secenek.add_argument('--token-dosyasi', help='--adres için token dosyası (yoksa SIRA_TOKEN)')
    secenek.add_argument('--dene', action='store_true', help='hiçbir şey göndermez, yalnız sayar')


def gonderici(args):
    """Olayı iletip TAMAM, RET ya da MESGUL döndüren işlev. MESGUL 'sonra yeniden dene' demektir."""
    if args.kasa:
        beyin = Path(args.kasa).expanduser().resolve() / 'beyin.py'
        if not beyin.is_file():
            sys.exit('--kasa içinde beyin.py yok.')
        ortam = {ad: deger for ad, deger in os.environ.items() if not ad.startswith('SIRA_')}

        def ilet(kayit):
            try:
                sonuc = subprocess.run([sys.executable, str(beyin), 'temas', '--file', '-'],
                                       input=json.dumps(kayit).encode(), capture_output=True, env=ortam, timeout=60)
                if sonuc.returncode == RET:
                    return RET
                return TAMAM if sonuc.returncode == 0 and json.loads(sonuc.stdout)['status'] == 'ok' else MESGUL
            except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
                return MESGUL
        return ilet
    if not args.adres:
        sys.exit('--kasa ya da --adres verin (yalnız saymak için --dene).')
    adres = urlsplit(args.adres)
    token = gizli('SIRA_TOKEN', args.token_dosyasi)
    if adres.scheme not in ('http', 'https') or not adres.hostname or not token:
        sys.exit('--adres http(s) ile başlamalı ve token verilmeli (--token-dosyasi ya da SIRA_TOKEN).')
    sinif = http.client.HTTPSConnection if adres.scheme == 'https' else http.client.HTTPConnection

    def ilet(kayit):
        baglanti = sinif(adres.hostname, adres.port, timeout=30)  # yönlendirme izlenmez: token başka yere gitmez
        try:
            baglanti.request('POST', adres.path.rstrip('/') + '/temas', json.dumps(kayit).encode(),
                             {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            cevap = baglanti.getresponse()
            return TAMAM if cevap.status == 200 and json.loads(cevap.read(65536))['status'] == 'ok' else MESGUL
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return MESGUL
        finally:
            baglanti.close()
    return ilet
