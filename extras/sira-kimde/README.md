# Sıra Kimde bağlantıları (isteğe bağlı paket)

Sıra Kimde, "kime dönmem gerekiyor, kimden cevap bekliyorum?" sorusunu görev kayıtlarınızdan cevaplar. Bunun için
hiçbir hesap bağlamanız gerekmez. **Bağlamak şart değil; tek maili Yakala ile de iletebilirsin.**

Bu paket, posta kutunuzu ya da WhatsApp'ınızı bağlamak isterseniz Beyin'e yalnız "şu adresle temas oldu" der:

```json
{"ref": "mailto:ad@ornek.com", "from": "them", "at": "2027-03-09T10:00:00+00:00", "event_id": "…"}
```

Beyin bu adresi taşıyan (`contact_ref`) açık görevde son temas zamanını günceller. Görev açmaz, kapatmaz, durum
değiştirmez, kimseye mesaj atmaz. Adres hiçbir görevle eşleşmiyorsa yazılmaz.

## Ne okumaz

- **Posta:** yalnız `From`, `To`, `Cc`, `Date`, `Message-ID`, `Auto-Submitted`, `Precedence`, `List-Id` başlıkları ve
  sunucudaki varış saati istenir. Konu, gövde ve ek hiç istenmez. Klasörler salt okunur açılır, okundu işareti değişmez.
- **WhatsApp:** webhook isteği metni de taşır; imza doğrulandıktan sonra metin, ad ve dosya alanlarına bakılmaz, hiçbir
  yere yazılmaz. Grup, yayın listesi, durum, sistem olayı, tepki ve numarası bilinmeyen kimlik (`@lid`) atlanır.
- Ekrana ve günlüğe adres ya da numara yazılmaz.

Python 3.11+ standart kütüphanesi yeterlidir. Windows'ta `python3` yerine `py -3` yazın.

## Olay nereye gider

- Aynı bilgisayarda: `--kasa "/kasa"` (kasadaki `beyin.py temas` çalışır).
- Kasa başka bilgisayarda: `--adres http://sunucu:8484 --token-dosyasi ~/.sira-token` (orada `ingest-server` açık olmalı).
  `http` ile token ve adresler ağda açık gider; yalnız güvendiğiniz ağda ya da `https` / VPN ile kullanın.

Parola, sır ve token komut satırına yazılmaz. Her birini tek satırlık bir dosyaya koyup `chmod 600` yapın; dosyayı başka
hesaplar da okuyabiliyorsa komut durur. Windows'ta bu denetim yoktur, dosyayı kendi kullanıcı klasörünüzde tutun.

## Posta

IMAP (SSL) açık bir hesap gerekir. Birçok sağlayıcı IMAP için hesap parolanız yerine ayrı bir **uygulama parolası**
ister; sağlayıcınızın yardım sayfasından bakın. Yalnız tarayıcıyla oturum açmaya (OAuth) izin veren hesaplar bu paketle
bağlanamaz.

Görevde adresi `contact_ref: mailto:ad@ornek.com` biçiminde yazın.

Önce deneyin. `--dene` hiçbir şey göndermez, adres göstermeden kaç olay bulduğunu yazar:

```bash
python3 extras/sira-kimde/mail_bagla.py --sunucu imap.ornek.com --kullanici ben@ornek.com \
  --parola-dosyasi ~/.sira-parola --dene
```

Sonra `--dene` yerine `--kasa "/kasa"` yazın. İlk çalıştırma son 30 güne bakar, sonrakiler yalnız yeni mesajlara.
Kalınan yer `~/.sira-kimde-mail.json` dosyasındadır (adres tutmaz). İkinci bir hesap için ayrı `--durum` verin.

- Gelen mesajda gönderen, giden mesajda her alıcı (`To`, `Cc`) sayılır. Otomatik cevaplar, posta listeleri ve `noreply`
  adresleri atlanır.
- Giden klasörü sunucunun `\Sent` işaretinden bulunur. Sunucu bildirmiyorsa yalnız gelen kutusu okunur ve uyarı yazılır.

### Zamanlama

`mail_bagla.py` bir kez çalışıp çıkar; yarım saatte bir çalıştırmak yeter.

- **Linux (cron):** `*/30 * * * * python3 /tam/yol/extras/sira-kimde/mail_bagla.py --sunucu … --kasa "/kasa"`
- **macOS (launchd):** `~/Library/LaunchAgents` içine `StartInterval` değeri 1800 olan, aynı komutu çalıştıran bir plist.
- **Windows:** Görev Zamanlayıcı'da "Temel Görev Oluştur", 30 dakikada bir yineleyin, program `py`, bağımsız değişkenler
  `-3 C:\...\mail_bagla.py --sunucu … --kasa C:\...\kasa`.

## WhatsApp

`whatsapp_bagla.py` sürekli çalışan küçük bir alıcıdır (varsayılan `127.0.0.1:8485`). İmzasız ya da yanlış imzalı istek reddedilir.

```bash
python3 extras/sira-kimde/whatsapp_bagla.py --openwa-secret-dosyasi ~/.sira-openwa --kasa "/kasa"
```

`--dene` ile açarsanız gelen olayları yalnız sayar (bu sırada gelenler Beyin'e sonradan gitmez). Görevde numarayı
`contact_ref: tel:+905550000000` biçiminde yazın.

### OpenWA

[OpenWA](https://github.com/rmyndharis/OpenWA) kendi sunucunuzda çalışan, resmî olmayan bir WhatsApp ağ geçididir;
WhatsApp hesabınız için risklerini kendi belgesinden okuyun.

1. OpenWA'da oturumunuza bir webhook ekleyin (`POST /api/sessions/{oturum}/webhooks`): `url`
   `http://127.0.0.1:8485/openwa`, `events` `["message.received", "message.sent"]`, `secret` en az 16 karakter.
2. OpenWA yerel adreslere göndermeyi varsayılan olarak engeller; ortamına `SSRF_ALLOWED_HOSTS=127.0.0.1` ekleyin.
3. OpenWA kapsayıcıda (Docker) çalışıyorsa `127.0.0.1` kapsayıcının kendisidir. `--dinle` ile ona görünen arayüzü seçin ve
   o adresi izin listesine yazın.

### Meta WhatsApp Cloud API

Meta yalnız geçerli sertifikalı, herkese açık bir `https` adresine gönderir. Alıcının önüne kendi ters vekilinizi ya da
tünelinizi koyun ve yalnız `/meta` yolunu açın. Doğrulama token'ını siz seçersiniz; uygulama sırrı Meta uygulama
panelindedir.

```bash
python3 extras/sira-kimde/whatsapp_bagla.py --meta-secret-dosyasi ~/.sira-meta --meta-verify-dosyasi ~/.sira-verify --kasa "/kasa"
```

`messages` alanına abone olun. Telefonunuzdan yazdıklarınız yalnız `smb_message_echoes` ile gelir; Meta bunu WhatsApp
Business uygulamasını Cloud API ile birlikte kullanan (bir çözüm ortağıyla bağlanmış) numaralara gönderir. O yoksa yalnız
karşıdan gelenler görünür.

## Beyin meşgulse

Kalınan yer her mesajdan sonra saklanır; bağlantı koparsa ya da Beyin meşgulse sonraki çalıştırma oradan sürer. WhatsApp
alıcısı `503` döner ve gönderen yeniden dener; aynı anda 16'dan çok istek gelirse de öyle. Deneme sayısı gönderene bağlıdır,
Beyin uzun süre kapalı kalırsa o olaylar kaybolabilir.

Görev klasörüne yazma izni yoksa posta o mesajda bekler ve bu kendiliğinden düzelmez; klasörün iznini düzeltin.

Beyin olayı hiç yazamayacaksa (örneğin görev dosyası boyut sınırına dayandıysa) olay atlanır ve sayısı ekrana yazılır, adres
yazılmaz. `--adres` kullanıyorsanız bu uyarı `ingest-server` ekranında çıkar.

## Kaldırma

Zamanlanmış görevi silin ve `whatsapp_bagla.py`'yi durdurun. OpenWA ya da Meta'daki webhook'u kaldırın, uygulama parolasını
sağlayıcınızdan iptal edin. `~/.sira-kimde-mail.json` ile sır dosyalarını silin. Kasanızdaki görevlere dokunulmaz.
