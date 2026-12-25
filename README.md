# m3u2strm 2.0

Xtream kataloğundan Jellyfin için STRM dosyaları, bir canlı TV listesi ve varsa XMLTV program rehberi üretir. Türkçe web arayüzüyle içerik seçebilir ve tüm katalogdaki yeni eklenen film, bölüm ve kanalları görebilirsin.

## Ayrı dizinde çalıştırma

`.env` dosyasında `XTREAM_URL` (örneğin `https://iptv.example`), `XTREAM_USERNAME` ve `XTREAM_PASSWORD` değerlerini tanımla. `docker compose up -d --build` ile v2'yi çalıştır. Varsayılan arayüz `http://127.0.0.1:8476` adresinde, katalog ve çıktı ise `config-v2/` ile `vods-v2/` dizinlerinde açılır. Arayüz kimlik doğrulaması içermediği için varsayılan bağlama adresi yereldir. Ağdan erişim gerekiyorsa güvenilen bir arayüz veya kimlik doğrulamalı bir ters vekil kullan.

İlk açılışta sağlayıcıya istek gönderilmez. Hazır olduğunda **Kataloğu yenile** düğmesiyle metadata ve EPG taramasını başlat. İlk taramada tüm diziler sırayla işlenir ve ilerleme veritabanına kaydedilir. Çıktı üretimi yerel katalogdan yapılır. Bir STRM ya da M3U oynatıldığında yayına erişen uygulama Jellyfin veya kullandığın oynatıcıdır.

Docker kullanmadan çalıştırmak için Python 3.12, uv ve Node 22.12 veya üzeri gerekir. Arayüz paketleri için pnpm 10.33.2 kullanılır.

```bash
pnpm --dir ui install --frozen-lockfile
pnpm --dir ui build
uv sync --locked
uv run --env-file .env m3u2strm serve
```

## Ayarlar

- Film, dizi ve canlı TV kategorileri arayüzdeki **Ayarlar** sayfasından açılıp kapatılır. Gizlenen kategoriler aranmaz ve taranmaz. Daha önce seçilen başlıklar kütüphanede kalır. Sağlayıcının yeni eklediği kategoriler görünür başlar ve **Durum** sayfasındaki işlemlerde belirtilir.
- `EXCLUDE_GROUPS` ve `LIVE_GROUPS` virgülle ayrılır. `ADULTS,DE•*` örneğinde ilki tam ad, ikincisi önek eşleşmesidir. `EXCLUDE_GROUPS` kategorileri kilitlidir, Ayarlar sayfasında görünmez ve oradan açılamaz. `LIVE_GROUPS` canlı kategorilerin başlangıç durumunu belirler, Ayarlar sayfasındaki seçim önceliklidir. Boşsa tüm canlı kategoriler açık başlar.
- Canlı yayın uzantısı için `LIVE_EXTENSION` varsayılanı `ts`. Gerekirse sağlayıcının formatına göre `m3u8` kullan.
- `REFRESH_INTERVAL_MINUTES` varsayılan olarak `0`. Otomatik metadata yenilemesi için pozitif bir dakika değeri tanımla. Katalog üç aralık boyunca (en az 2 saat) yenilenmezse `/api/status` bunu sorun olarak bildirir. `REFRESH_HOURS` isteğe bağlı `HH-HH` aralığıdır.
- `DOWNLOADS_ENABLED` varsayılan olarak kapalı. Kullanıcı etkinleştirip içerik seçtiğinde `DOWNLOAD_HOURS`, `DOWNLOAD_MIN_FREE_GB` ve `DOWNLOAD_SPEED_LIMIT_KBPS` uygulanır. Jellyfin ve Xtream boş bağlantı kontrolleri indirme öncesinde kullanılır.
- `JELLYFIN_REFRESH_ENABLED` ve `TELEGRAM_ENABLED` varsayılan olarak kapalı. Açıldıklarında sırasıyla `JELLYFIN_URL` ile `JELLYFIN_API_KEY` ve `TELEGRAM_BOT_TOKEN` ile `TELEGRAM_CHAT_ID` gerekir. Yerel sağlık bilgisi `GET /api/status` adresindedir. Home Assistant kullanılıyorsa sensörü v2 portuna ve ihtiyaç duyduğu alanlara göre ayarla.
- `EPG_FALLBACK_FILE` yerel bir XMLTV dosyasını gösterir. Docker altında dosya yolu container içinden erişilebilir olmalı, örneğin `/app/config/fallback.xml`. İsteğe bağlı `EPG_CHANNEL_MAP` bir JSON dosyasıdır. `{"channel:123": "TRT1.tr"}` biçiminde Xtream kanalını yedek rehberdeki kimliğe bağlar. Xtream rehberinin kapsamadığı kanallarda bu yerel rehber kullanılabilir. Jellyfin'de v2'nin ürettiği `live.m3u` ve `guide.xml` yollarını kullan.

## 1.x seçimlerini içe aktarma ve devralma

Önce v2'de katalog taramasını tamamla. Eski kütüphaneyi içe aktarma komutuna salt okunur sun. Komut seçim, indirme işareti ve mevcut klasör yolunu eşler. Dosyaları veya eski yapılandırmayı değiştirmez.

```bash
uv run m3u2strm import-v1 --filters /path/to/v1/filters.json --library /path/to/VODS
uv run m3u2strm import-v1 --filters /path/to/v1/filters.json --library /path/to/VODS --mapping mappings.json --apply
```

Elle eşleme anahtarı tür ve eski seçim adıdır. Aynı eski seçim birden çok Xtream kaydına karşılık geliyorsa bu anahtarın değeri bir eşleme dizisi olabilir. Örnek JSON:

```json
{"series:Örnek Dizi": {"key": "series:321", "path": "series/Örnek Dizi"}}
```

Aynı `CONFIG_DIR` ile v2'nin ayrı klasöründe **Dosyaları eşitle**. İndirici ve entegrasyonlar kapalıyken dosyaları karşılaştırıp yedekle:

```bash
uv run m3u2strm compare --staging /path/to/VODS-v2 --current /path/to/VODS
uv run m3u2strm backup --staging /path/to/VODS-v2 --current /path/to/VODS --backup-dir /path/to/backup
```

Devralmada 1.x'i durdur, v2'nin çıktı bağını mevcut `VODS` dizinine çevir ve yerel senkronu başlat. Başka bir katalog yenilemesi veya seçim değişikliği yapmadan önce aynı girdilerle hazırlanan dosyaları değerlendir. Geri dönüş gerekirse v2'yi durdur, `m3u2strm restore --backup-dir /path/to/backup --current /path/to/VODS` ile kaydedilen yolları geri yükle. Raporun `review_required` alanındaki sonradan değişmiş dosyaları incele, ardından önceki kurulumu başlat. Yedek, STRM ve canlı liste içeriği nedeniyle IPTV kimlik bilgileri içerebilir. Özel bir dizinde tut.

## Çevrimdışı doğrulama

```bash
uv run python -m unittest discover -s tests
pnpm --dir ui check
pnpm --dir ui build
```
