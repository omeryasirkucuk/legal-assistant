# Folonto Legal kalite başlangıç ölçümü

Ölçüm tarihi 29 Kasım 2026 (TSİ). Arama davranışının referansı `fb41526` (v0.16.0).
Soru seti denetimin §3.3 bölümündeki 28 sentetik soruyu ve üç ek vakayı kapsar.
Ek vakalar elektronik tebligat, mesafeli sözleşmede bedel iadesi ve yapı denetimi
ile ilgilidir.

## Yerel ölçüm

Aynı Postgres örneğindeki `legal_regression` veritabanı, `127.0.0.1:15433`
üzerinden erişilir. Şema Alembic ile kurulur. Yerel mevzuat dizini ve kamuya açık
karar korpusu kullanılır. Karar arşivinin ana girdileri v0.13.0'ın
[`a29d904` commit’i](https://github.com/omeryasirkucuk/legal-assistant/commit/a29d904)
ve [dağıtım kılavuzundaki karar arşivi komutu](DEPLOYMENT.md#decision-archive) ile
eşleşen `train-00015-of-00017.parquet` ve `train-00016-of-00017.parquet` dosyalarıdır.

Daire kotaları hukuk için 2.800, ceza için 1.400 ve genel kurullar için
Hukuk Genel Kurulu 1.274 / Ceza Genel Kurulu 705 olarak uygulandı. Konu
listesi dağıtım kılavuzundaki `--topic` değeriyle aynı. Yerel mevzuat dizini
`legal` geliştirme veritabanından kopyalandı. Ölçüm kopyasında Mesafeli
Sözleşmeler Yönetmeliğinin 19 ve 20. maddesi, üretimde dizinlenen kamuya
açık metinle eşitlendi.

İçe aktarma 52.089 Parquet kararı seçti. Üretimdeki 34 kamuya açık Bedesten
kararıyla birlikte 52.123 karar kimliğinin tamamı eşleşti. 272.348 pasajın
karar kimliği, sıra numarası ve metin sağlama toplamı üretimle birebir
eşleşti. v0.13 için geliştirme makinesinde üretilmiş e5 vektörleri bu
eşleşmeye göre yerelde yeniden kullanıldı. HNSW dizini ölçüm
veritabanında kuruldu.

```sh
cd services/api
HF_HUB_OFFLINE=1 uv run --locked pytest -q -s tests/test_retrieval_regression.py
```

`REGRESSION_DATABASE_URL`, farklı bir loopback veritabanı seçer. Test salt okunur
bir işlem içinde `search_statutes` ve `hybrid.search` çağırır. Soru metni
doğrudan arama girdisidir. Sorgu vektörü, önbellekteki multilingual-e5-small
ağırlıklarıyla yerelde üretilir. Mevzuat için hem tüm dizin hem hedef mevzuat
numarasıyla filtrelenmiş dizin sorgulanır. Filtreli koşunun paydası yalnızca
hedef maddeleri yerel dizinde bulunan sorulardır. Keşif vakalarının raporu,
başlığın yerel mevzuat dizininde çözümlenip çözümlenmediğini gösterir.
Üretim sohbetine, canlı kaynak aramasına ve ücretli modele çağrı yapılmaz.

Test, her sorunun sırasını ve dört içtihat sorgusunun ilk on pasajını
`services/api/var/regression/retrieval.json` dosyasına yazar. Korpus yoksa veya
karar vektörleri henüz tamamlanmadıysa ölçüm atlanır. Fixture testi her koşuda
çalışır.

## İlk koşu sonuçları

Yerel dizinde 93 mevzuata ait 12.532 madde ve 52.123 karara ait tamamı
vektörlü 272.348 pasaj vardı. Ölçüm veritabanı 2.578 MB, içtihat
HNSW dizini 611 MB yer kapladı.

| Ölçüm | İlk 1 | İlk 5 | İlk 10 |
|---|---:|---:|---:|
| Ham mevzuat araması | 7/31 (%22,6) | 20/31 (%64,5) | 24/31 (%77,4) |
| Hedef mevzuatla filtreli arama | 15/27 (%55,6) | 26/27 (%96,3) | 27/27 (%100) |
| İlgili içtihat pasajı | 2/4 (%50) | 2/4 (%50) | 2/4 (%50) |

Dört kapsam dışı vaka (`q22`, `q27`, `q28`, `q31`) yerel mevzuat
dizininde başlıktan çözümlenemedi. Dört içtihat sorusunun her biri için
rapora ilk 10 pasaj yazıldı. Bu koşuda model sağlayıcı harcaması 0 USD.

Çevrimdışı tam test koşusunda 295 test geçti. Arama raporu tekrar koşuda
birebir aynı çıktı. Yeni test dosyası Ruff kontrolünü geçti. Depo genelinde
denetimde kayıtlı dört Ruff bulgusu sürüyor (`atoms.py` için bir `RUF012`,
`chats.py` için iki `BLE001` ve `test_regulation_index.py` için bir `I001`).

## İçtihat pasajlarını etiketleme

Dört etiket bu çalışma kapsamında elle verildi. İlk 10'da bulunamayan vaka,
korpusun tamamı hakkında bir sonuç vermez.

| Soru | İlk ilgili sıra | Pasaj değerlendirmesi |
|---|---:|---|
| q23 · Likit alacak | 1 | 6. HD, E. 2024/2089, K. 2025/1575. Daire likit alacak ölçütünü açıklıyor ve alacağın bu dosyada neden likit sayılmadığını gerekçelendiriyor. |
| q24 · On yıllık uzama | — | İlk pasaj TBK 347'yi aktarıyor. İlk 10'da hükmü somut olaydaki on yıllık uzama ve bildirim tarihine uygulayan pasaj bulunmadı. |
| q25 · Ücret indirimi | 1 | HGK, E. 2024/490, K. 2025/735. Kurul ücret indiriminin esaslı değişiklik sayıldığını ve yazılı kabul olmadan değişikliğin işçiyi bağlamadığını kendi gerekçesinde açıklıyor. Pasaj somut uyuşmazlığın sonucunu içermiyor. |
| q26 · Gerçek, samimi ve zorunlu ihtiyaç | — | İlk pasaj kabul gerekçesini ilk derece mahkemesinden aktarıyor. Sıralanan pasajlarda ihtiyaç olgularına ilişkin Yargıtay değerlendirmesi bulunmadı. |


`q23`–`q26` sorularında ilgili olguyu ve hukuki sonucu aynı pasajda taşıyan
Yargıtay gerekçesini veya hükmünü arayın. Taraf iddiası ve ilk derece özeti
tek başına isabet sayılmaz. İlk uygun pasajın sıra numarasını, uygun pasaj
yoksa «ilk 10'da yok» bilgisini kaydedin.

Onaylı sıra `case_law.expected_passage_rank` alanına yazılır. Pozitif etiketin
`case_law.expected_passage` alanı rapordaki `decision_id` ve `passage_start`
değerlerini taşır. Bu referans, aynı pasajın sonraki koşulda hangi sıraya
geldiğini ölçer. İncelenip ilk 10'da isabet bulunmayan sorularda sıra alanı
`null` olur. Sıra alanı bulunmayan vakalar inceleme bekler ve isabet
oranının paydasına girmez.

## Üretim uyarı ölçümü

Son 30 kayıtlı asistan cevabının **18’i (%60)** en az bir doğrulama uyarısı
içeriyordu. Yalnızca toplu sayılar sorgulandı. Payda kayıtlı asistan
mesajlarından oluşur. Uyarı oranı, hukuki hata oranını veya doğrulama
uyarılarının isabetini ölçmez.

```sql
BEGIN READ ONLY;

WITH recent AS (
    SELECT meta->'checked'->'claims' AS claims
    FROM messages
    WHERE role = 'assistant'
    ORDER BY created_at DESC
    LIMIT 30
)
SELECT count(*) AS answers,
       count(*) FILTER (
           WHERE CASE WHEN jsonb_typeof(claims::jsonb) = 'array'
                      THEN jsonb_array_length(claims::jsonb) > 0
                      ELSE false END
       ) AS flagged_answers
FROM recent;

COMMIT;
```

## Üretim servis kontrolü

Bu paket için canlı release çalıştırılmaz. Ölçüm sırasında `/api/health`
ve `/api/ready` HTTP 200 ve `status=ok`, `/login` HTTP 200 döndü.
VM kök diski 48 GiB toplam, 19 GiB kullanım ve 30 GiB boş alan gösterdi.
11 GiB RAM’in 9,5 GiB’ı kullanılabilirdi.

## Paket 1 sonrası

v0.18.0, aynı 52.123 karar ve 272.348 pasaj üzerinde denendi. Yerel arama
ana sorguyu ve el ile yazılmış mesele ifadelerini kullandı. Bu ifadeler,
analiz aşamasının ürettiği arama planını çevrimdışı olarak temsil eder.
Aynı pasaj ölçütü kullanıldı ve önceden etiketlenen ilk pasaja ek olarak
açıkça ilgili bulunan diğer pasajlar da kimlik ve ofsetleriyle kaydedildi.

| Vaka | v0.17.0 ilk ilgili sıra | v0.18.0 ilk ilgili sıra | Gözlem |
|---|---:|---:|---|
| q23 · Likit alacak | 1 | 2 | 6. HD, E. 2023/2845, K. 2024/5199, fatura alacağının hangi nedenle likit sayıldığını açıklıyor. İlk sıradaki pasaj ölçütü açıklıyor ve somut dosya uygulamasını sonraki pasajlara bırakıyor. |
| q24 · On yıllık uzama | — | — | Zayıf adaylar elendi ve bir pasaj kaldı. 3. HD'nin E. 2024/2446, K. 2025/1440 kararı TBK 347'yi aktarıyor. İncelenen uyuşmazlık ihtiyaç nedeniyle tahliyede sözleşmedeki ihbar şartına ilişkin. |
| q25 · Ücret indirimi | 1 | 1 | HGK'nın ücret indirimi ve yazılı kabul açıklaması ilk sırada kaldı. 9. HD, E. 2024/12789, K. 2025/63 de ücret farkı ve görev değişikliği yönünden ilgili bir karşılaştırma sağladı. |
| q26 · Konut ihtiyacı | — | — | İlk derece özeti yerine Yargıtay bölümü öne çıktı. Yakın kararlar dava açma süresine ve işyeri ihtiyacına ilişkindi. |

İlk 5 ve ilk 10 isabeti dört vakanın tamamında **2/4 → 2/4**.
Korpusta uygun pasajı doğrulanan iki vakanın ilk 5 isabeti **2/2 → 2/2**.
Bu iki vakalık örneklem %80 hedefinin geneline ilişkin bir tahmine yetmez.
İlk 1 isabeti **2/4 → 1/4**. Ham ve filtreli mevzuat sonuçları aynı kaldı.

İki kira vakası için ilk 10 dışında da ek FTS ifadeleri ve 3. HD, 6. HD
ile Hukuk Genel Kurulu metinlerinde desen taraması kullanıldı. On yıllık
uzama desenini iki karar karşıladı. Bunlardan biri sözleşmesel ihbar
şartına, diğeri çatılı işyeri uyuşmazlığına ilişkindi. Konut ihtiyacı
için geniş tarama 77 karar döndürdü. İncelenen ilgili sonuçlar arasında
konut ihtiyacının gerçek, samimi ve zorunlu olup olmadığına ilişkin
somut Yargıtay değerlendirmesi doğrulanamadı.

Kapsam sınırında cevap akışı, boş karar kanıtı için
`no_verified_precedent` bilgisini ve yerelleştirilmiş uyarıyı üretir.
Model sağlayıcı harcaması 0 USD. Çevrimdışı 297 test ve depo genelinde
Ruff kontrolü geçti.

## Paket 2 sonrası

Bedesten'in resmî tür listesi 12 tür döndürdü. Tür bazında
`searchDocuments` sorgusunda en çok 20 kayıt geliyor. Tam tarama
mevzuat numarasına göre artan sırada ilerliyor. Günlük arama kayıt
tarihinden geriye doğru kısa bir pencereyi tekrar tarıyor.
[UYAP Mevzuat ve İçtihat Programı](https://mevzuat.adalet.gov.tr/)

İlk Bedesten ölçümünde 20.861 kayıt görünüyordu ve en yeni kayıt tarihi
17 Eylül 2026 idi. Resmî Gazete arşivi bu tarihten sonraki yayımları
başlık dizinine ekledi. Dizin, konsolide kayıt bulunamadığında yayımlanan
belgenin başlığını ve varsa kanun numarasını doğrular. Bu kaynağın
atıfları «Resmî Gazete, ilk yayım» etiketi taşır.
[28 Kasım 2026 fihristi](https://www.resmigazete.gov.tr/eskiler/2026/11/20261128.htm)

Yerel doğrulama 6.455 Bedesten kaydı ve 498 Resmî Gazete başlığı içerdi.
Konsolide corpus dışındaki dört hedefin tamamı başlıktan çözüldü ve
canlı, ücretsiz kaynakla hedef maddeye ulaşıldı.

| Vaka | Yerelde bulunan kimlik | Hedef |
|---|---|---|
| q22 · Mal alımı | R12917 | Madde 4 |
| q27 · Maden | 3213 | Madde 7 |
| q28 · Afet sonrası hak sahipliği | 7269 | Madde 29 |
| q31 · Yapı denetimi | 4708 | Madde 2 |
| 28 Kasım ilk yayım kontrolü | 7598, RG 33444 | Madde 1 |

Yerel örnekte dizin ve tablo toplamı 4.680 kB. Ayrı tam eşleşme ve
trigram sorguları kullanılır. Bu ayrım genel benzerlik eşiğiyle oluşan
tablo taramasını önler. Çevrimdışı 303 test ve
depo genelinde Ruff kontrolü geçti. Kaynak doğrulaması sırasında model
sağlayıcı çağrısı yapılmadı.
