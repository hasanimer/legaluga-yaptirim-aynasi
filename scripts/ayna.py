#!/usr/bin/env python3
"""Legaluga yaptırım aynası.

OFAC SDN ve Non-SDN Consolidated listelerini resmî OFAC Sanctions List Service
adresinden indirir, bayt bayt saklar, doğrular ve GitHub Release'e konacak
dosyaları (sdn.xml, consolidated.xml, manifest.json) hazırlar.

Değişiklik verisi (isteğe bağlı, --degisiklikler-kapali ile kapanır): OFAC'ın resmî değişiklik
akışından (changes/history ve changes/{id}, DeltaFile/1.0 XML) son yayınların delta dosyalarını
ve önceki sürümün XML'lerine göre uid bazlı liste farkını degisiklikler.json'a yazar. Bu verinin
alınamaması aynayı durdurmaz: uyarı verilir, sürüm değişiklik verisi olmadan yayımlanır.

Yalnızca Python 3 standart kütüphanesi kullanır.

Çıkış kodları:
  0  başarılı
  2  doğrulama hatası (XML, sayım, tarih, önceki sürüme göre gerileme, manifest,
     izin verilmeyen yönlendirme hedefi)
  3  indirme hatası (ağ, HTTP, zaman aşımı; yeniden denemeler tükendi)
  64 komut satırı kullanım hatası

Kullanım:
  python3 scripts/ayna.py --cikti cikti [--onceki onceki/manifest.json] [--notlar notlar.md]
                          [--onceki-dizin onceki] [--degisiklikler-kapali]
                          [--gerileme-denetimini-atla]
  python3 scripts/ayna.py --degisti-mi --yeni cikti/manifest.json [--onceki onceki/manifest.json]
  python3 scripts/ayna.py --yayin-dosyalari cikti
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from datetime import datetime, timedelta, timezone

USER_AGENT = (
    "Legaluga-Yaptirim-Aynasi/1.0 (+https://github.com/hasanimer/legaluga-yaptirim-aynasi)"
)
ZAMAN_ASIMI_S = 120  # tek bir soket işlemi (bağlanma / okuma) için
DENEME_TOPLAM_S = 600  # tek bir indirme denemesinin toplam süre sınırı
YENIDEN_DENEME = 3  # ilk denemeden sonra en çok 3 yeniden deneme (toplam 4)
BEKLEMELER_S = (5, 15, 45)  # yeniden denemeler arası bekleme
# 40 MiB sert sınır. Legaluga'nın okuyucusu (karar-ara src/lib/mcp/yaptirim-ayna.ts,
# AYNA_DOSYA_MAX_BYTES) daha büyük dosyalı manifesti bütünüyle reddeder; ayna da bu sınırı aşan
# dosyayı yayımlamaz.
AZAMI_BOYUT = 40 * 1024 * 1024
PARCA_BOYUTU = 1024 * 1024
DUSUS_ESIGI_YUZDE = 10  # aynı Publish_Date ile kayıt sayısı en çok %10 düşebilir
GELECEK_PAYI_GUN = 2  # Publish_Date bugünden (UTC) en çok 2 gün ileride olabilir
MANIFEST_SURUM = 1
MANIFEST_AZAMI_BAYT = 16 * 1024
# OFAC'ın resmî dosya özetleri (SHA-256/384/512). SLS arayüzünün kullandığı, belgelenmemiş bir
# uç nokta: boş gövdeli POST, her dosya için fileName, size ve hashCodes (JSON metni) döner.
# Ayna her dosyayı bu özete ve boyuta karşı doğrular; uç nokta yanıt vermez ya da biçimi
# değişirse çalıştırma durur (hiçbir şey yayımlanmaz).
RESMI_OZET_KOKU = "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/"
RESMI_OZET_AZAMI_BAYT = 1024 * 1024

# İndirme ve her yönlendirme adımı yalnız https ve yalnız bu sunuculara gidebilir. OFAC bugün
# imzalı bir AWS GovCloud (us-gov-west-1) S3 adresine yönlendiriyor. Başka bir sunucuya
# yönlendirirse çalıştırma doğrulama hatasıyla (çıkış 2) durur; yeni sunucu doğrulanıp buraya
# eklenmelidir.
IZINLI_SUNUCULAR = frozenset(
    {"sanctionslistservice.ofac.treas.gov", "s3.us-gov-west-1.amazonaws.com"}
)
IZINLI_SUNUCU_SONEKLERI = (".s3.us-gov-west-1.amazonaws.com",)
ALT_ETIKET_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# Yalnız ASCII rakamlar: str.isdigit() ve \d "²" ya da "١" gibi karakterleri de kabul eder.
ETIKET_RE = re.compile(r"ayna-[0-9]{12}")
TARIH_RE = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{4}")
ISO_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
RAKAM_RE = re.compile(r"[0-9]+")

CIKIS_TAMAM = 0
CIKIS_DOGRULAMA = 2
CIKIS_INDIRME = 3
CIKIS_KULLANIM = 64

# Anahtarlar karar-ara src/lib/mcp/yaptirim.ts içindeki FEEDS anahtarlarıyla aynıdır.
LISTELER = (
    {
        "anahtar": "ofac:sdn",
        "ad": "sdn.xml",
        "kaynak_url": "https://sanctionslistservice.ofac.treas.gov/api/download/sdn.xml",
        "resmi_liste": "SdnList",
        "resmi_dosya": "SDN.XML",
        "asgari_kayit": 5000,
        "azami_kayit": None,
    },
    {
        "anahtar": "ofac:non_sdn",
        "ad": "consolidated.xml",
        "kaynak_url": "https://sanctionslistservice.ofac.treas.gov/api/download/consolidated.xml",
        "resmi_liste": "ConsolidatedList",
        "resmi_dosya": "CONSOLIDATED.XML",
        "asgari_kayit": 50,
        # SDN tabanının (5000) altında: yanlış yönlendirilen bir SDN dosyası consolidated.xml
        # olarak yayımlanamaz. Bugün 481 kayıt var.
        "azami_kayit": 4999,
    },
)

GIRDI_ANAHTARLARI = (
    "ad",
    "kaynak_url",
    "indirildi_at",
    "sha256",
    "boyut",
    "publish_date",
    "record_count",
    "resmi_sha256",
)
# son_kontrol_at: aynanın OFAC'ın resmî özetlerini en son karşılaştırdığı an (nabız). Dosyalar
# değişmese de her çalıştırmada yenilenir; Legaluga aynanın tazeliğini bununla ölçer.
MANIFEST_ANAHTARLARI = ("surum", "etiket", "olusturuldu_at", "son_kontrol_at", "dosyalar")
# İsteğe bağlı üst düzey alanlar. Eski manifestlerde yoktur; yeni alan eklemek surum'u
# değiştirmez (Legaluga'nın okuyucusu bilinmeyen alanları yok sayar). Bu betiğin eski sürümü
# bu alanı taşıyan manifesti reddeder; geri dönüş yolu README'de ("Değişiklik verisi").
MANIFEST_ISTEGE_BAGLI = ("degisiklikler", "ab")

# --------------------------------------------------------------------------- AB FSF (isteğe bağlı)
# Avrupa Birliği Konsolide Mali Yaptırımlar Listesi (EU Financial Sanctions Files, XML v1.1).
# İsteğe bağlıdır (--ab-kapali / AB_AYNASI=kapali ile kapanır): FSF sunucusu bakımda ya da
# erişilemez olduğunda uyarı verilir, OFAC aynası etkilenmez; önceki sürümde doğrulanmış
# eu-fsf.xml varsa yeni OFAC sürümüne son_kontrol_at değiştirilmeden taşınır.
AB_RSS_URL = "https://webgate.ec.europa.eu/fsd/fsf/public/rss"
AB_XML_YOLU = "/fsd/fsf/public/files/xmlFullSanctionsList_1_1/content"
AB_SUNUCU = "webgate.ec.europa.eu"
AB_DOSYA_ADI = "eu-fsf.xml"
AB_RSS_BASLIK = "XML (Based on XSD) - v1.1"
AB_RSS_AZAMI_BAYT = 1024 * 1024
AB_ASGARI_KAYIT = 1000
AB_RSS_PUB_DATE_RE = re.compile(r"[\x20-\x7e]{1,64}")
AB_ANAHTARLARI = (
    "ad",
    "kaynak_url",
    "indirildi_at",
    "son_kontrol_at",
    "sha256",
    "boyut",
    "generation_date",
    "rss_pub_date",
    "record_count",
)

# --------------------------------------------------------------------------- değişiklik verisi
# OFAC'ın resmî değişiklik akışı. Geçmiş: yıl başına JSON dizi [{publicationID, datePublished}].
# Delta: /changes/{id} imzalı GovCloud S3 adresine 302 verir; DeltaFile/1.0 XML'inde her
# entity'nin action özniteliği "add" ya da "remove"dur, özniteliği olmayan entity'nin alt
# öğeleri değişmiştir. Entity id'si SDN XML'indeki sdnEntry/uid ile aynıdır.
DEGISIKLIK_GECMIS_KOKU = "https://sanctionslistservice.ofac.treas.gov/changes/history/"
DEGISIKLIK_DELTA_KOKU = "https://sanctionslistservice.ofac.treas.gov/changes/"
DELTA_AD_ALANI = "https://www.treasury.gov/ofac/DeltaFile/1.0"
DEGISIKLIK_YAYIN_SAYISI = 30  # Release'e konan en yeni yayın sayısı (≈ 2 ay)
GECMIS_AZAMI_BAYT = 1024 * 1024
DELTA_TOPLAM_AZAMI_BAYT = 200 * 1024 * 1024
DEGISIKLIK_OZETI_AD = "degisiklikler.json"
DEGISIKLIK_OZETI_AZAMI_BAYT = 8 * 1024 * 1024
DEGISIKLIK_OZETI_SURUM = 1
DELTA_AD_RE = re.compile(r"ofac-delta-[1-9][0-9]{0,9}\.xml")
YAYIN_ZAMANI_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?"
)
# Delta XML'indeki datePublished: "2026-11-13T00:00:00-05:00".
DELTA_TARIHI_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
# publicationType ("Standard Action" vb.) sürüm notlarındaki Markdown tablosuna yazılır.
YAYIN_TURU_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()&/,.'-]{0,99}")
DEGISIKLIK_ISARETCI_ANAHTARLARI = ("ad", "sha256", "boyut", "son_yayin_id", "yayin_sayisi")
DEGISIKLIK_OZETI_ANAHTARLARI = (
    "surum",
    "etiket",
    "olusturuldu_at",
    "ofac_yayinlari",
    "liste_farki",
    "uyarilar",
)
YAYIN_ANAHTARLARI = (
    "yayin_id",
    "yayin_zamani",
    "delta_tarihi",
    "yayin_turu",
    "ad",
    "kaynak_url",
    "sha256",
    "boyut",
    "eklenen",
    "cikarilan",
    "degisen",
)
LISTE_FARKI_ANAHTARLARI = (
    "onceki_etiket",
    "onceki_sha256",
    "onceki_publish_date",
    "sha256",
    "publish_date",
    "eklenen",
    "cikarilan",
    "degisen",
)


class AynaHatasi(Exception):
    cikis_kodu = 1


class DogrulamaHatasi(AynaHatasi):
    cikis_kodu = CIKIS_DOGRULAMA


class IndirmeHatasi(AynaHatasi):
    cikis_kodu = CIKIS_INDIRME


class _GeciciHata(Exception):
    """Yeniden denenebilecek indirme hatası."""


class _JsonDegil(Exception):
    """200 ile gelen gövde JSON değil (bakım ya da güvenlik duvarı sayfası olabilir): yeniden
    denenir; denemeler tükenince doğrulama hatasıdır."""


class _KokBulundu(Exception):
    """XML önsözünde DTD görülmeden kök öğeye ulaşıldı."""


# --------------------------------------------------------------------------- yardımcılar


def _iso(an: datetime) -> str:
    return an.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _etiket(an: datetime) -> str:
    return "ayna-" + an.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def _yerel_ad(etiket: str) -> str:
    """'{ad-alanı}sdnList' -> 'sdnList'."""
    return etiket.rsplit("}", 1)[-1] if isinstance(etiket, str) else ""


def tarih_coz(metin: str) -> datetime:
    """MM/DD/YYYY biçimindeki Publish_Date değerini çözer; uymazsa DogrulamaHatasi."""
    if not isinstance(metin, str) or not TARIH_RE.fullmatch(metin):
        raise DogrulamaHatasi(f"Publish_Date MM/DD/YYYY biçiminde değil: {metin!r}")
    try:
        return datetime.strptime(metin, "%m/%d/%Y")
    except ValueError as hata:
        raise DogrulamaHatasi(f"Publish_Date geçerli bir tarih değil: {metin!r}") from hata


def _iso_gecerli_mi(metin: object) -> bool:
    """YYYY-MM-DDTHH:MM:SSZ biçiminde ve takvim olarak geçerli bir UTC zamanı mı?"""
    if not isinstance(metin, str) or not ISO_RE.fullmatch(metin):
        return False
    try:
        datetime.strptime(metin, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _yayin_zamani_gecerli_mi(metin: object) -> bool:
    if not isinstance(metin, str) or not YAYIN_ZAMANI_RE.fullmatch(metin):
        return False
    try:
        datetime.strptime(metin[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def _delta_tarihi_gecerli_mi(metin: object) -> bool:
    if not isinstance(metin, str) or not DELTA_TARIHI_RE.fullmatch(metin):
        return False
    try:
        datetime.strptime(metin[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    if len(metin) >= 6 and metin[-6] in "+-" and metin[-3] == ":":
        saat = int(metin[-5:-3])
        dakika = int(metin[-2:])
        if saat > 23 or dakika > 59:
            return False
    return True


def _iso_tarih_saat_coz(metin: str) -> datetime:
    """DELTA_TARIHI_RE biçimindeki tarih-saati UTC datetime'a çevirir; geçersizse DogrulamaHatasi."""
    if not _delta_tarihi_gecerli_mi(metin):
        raise DogrulamaHatasi(f"tarih-saat geçersiz: {metin!r}")
    temel = datetime.strptime(metin[:19], "%Y-%m-%dT%H:%M:%S")
    kalan = metin[19:]
    if kalan.startswith("."):
        i = 1
        while i < len(kalan) and "0" <= kalan[i] <= "9":
            i += 1
        kalan = kalan[i:]
    if not kalan or kalan == "Z":
        return temel.replace(tzinfo=timezone.utc)
    isaret = 1 if kalan[0] == "+" else -1
    fark = timedelta(hours=int(kalan[1:3]), minutes=int(kalan[4:6]))
    return temel.replace(tzinfo=timezone(isaret * fark)).astimezone(timezone.utc)


def _dtd_denetle(kaynak, on_ek: str = "XML") -> None:
    """XML önsözünde DTD (DOCTYPE) olmadığını Expat ile denetler ve akışı başa sarar."""
    ayristirici = expat.ParserCreate()

    def dtd_reddet(*_):
        raise DogrulamaHatasi(f"{on_ek} içinde DTD (DOCTYPE) kabul edilmez")

    def kok_goruldu(*_):
        raise _KokBulundu()

    ayristirici.StartDoctypeDeclHandler = dtd_reddet
    ayristirici.StartElementHandler = kok_goruldu
    try:
        while True:
            parca = kaynak.read(4096)
            if not parca:
                ayristirici.Parse(b"", True)
                break
            ayristirici.Parse(parca, False)
    except _KokBulundu:
        pass
    except expat.ExpatError as hata:
        raise DogrulamaHatasi(f"{on_ek} iyi biçimli değil: {hata}") from hata
    finally:
        kaynak.seek(0)


def _tamsayi_mi(deger: object) -> bool:
    return isinstance(deger, int) and not isinstance(deger, bool)


def _sil(yol: str) -> None:
    try:
        os.remove(yol)
    except FileNotFoundError:
        pass


def _atomik_yaz(yol: str, veri: bytes) -> None:
    gecici = yol + ".tmp"
    with open(gecici, "wb") as dosya:
        dosya.write(veri)
    os.replace(gecici, yol)


# --------------------------------------------------------------------------- indirme


def resmi_adres_mi(url: str) -> bool:
    """Adres https mi ve sunucusu izin listesinde mi (varsayılan 443 portu, kullanıcı bilgisi yok)?"""
    if not isinstance(url, str) or not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return False
    try:
        parca = urllib.parse.urlsplit(url)
        port = parca.port
    except ValueError:
        return False
    if parca.scheme != "https" or parca.username is not None or parca.password is not None:
        return False
    if port not in (None, 443):
        return False
    sunucu = (parca.hostname or "").lower()
    if sunucu in IZINLI_SUNUCULAR:
        return True
    for sonek in IZINLI_SUNUCU_SONEKLERI:
        if sunucu.endswith(sonek):
            on_ek = sunucu[: -len(sonek)]
            if on_ek and all(ALT_ETIKET_RE.fullmatch(etiket) for etiket in on_ek.split(".")):
                return True
    return False


def ab_adres_mi(url: str) -> bool:
    """AB FSF için yalnız https://webgate.ec.europa.eu üzerinde resmî RSS veya XML 1.1 yolu."""
    if not isinstance(url, str) or not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return False
    try:
        parca = urllib.parse.urlsplit(url)
        port = parca.port
    except ValueError:
        return False
    if parca.scheme != "https" or parca.username is not None or parca.password is not None:
        return False
    if port not in (None, 443):
        return False
    sunucu = (parca.hostname or "").lower()
    return sunucu == AB_SUNUCU and parca.path in ("/fsd/fsf/public/rss", AB_XML_YOLU)


def _adres_ozeti(url: str) -> str:
    """Günlüğe yazılacak adres: kullanıcı bilgisi, sorgu dizgesi (S3 imzası) ve parça atılır."""
    try:
        parca = urllib.parse.urlsplit(url)
        port = parca.port
        if parca.hostname:
            sunucu = f"[{parca.hostname}]" if ":" in parca.hostname else parca.hostname
            netloc = f"{sunucu}:{port}" if port is not None else sunucu
        else:
            netloc = ""
        return urllib.parse.urlunsplit((parca.scheme, netloc, parca.path, "", ""))
    except ValueError:
        return "<çözülemeyen adres>"


class _DenetimliYonlendirme(urllib.request.HTTPRedirectHandler):
    """Her yönlendirme adımını izlemeden önce adres denetiminden geçirir."""

    def __init__(self, adres_denetimi):
        super().__init__()
        self._adres_denetimi = adres_denetimi

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._adres_denetimi(newurl):
            fp.close()
            raise DogrulamaHatasi(
                f"izin verilmeyen yönlendirme hedefi: {_adres_ozeti(newurl)} "
                "(yalnız https ve izin listesindeki sunucular)"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _indir_bir_kez(
    url: str, hedef: str, azami: int, zaman_asimi: float, adres_denetimi
) -> tuple[str, int]:
    if not adres_denetimi(url):
        raise DogrulamaHatasi(f"izin verilmeyen indirme adresi: {_adres_ozeti(url)}")
    acici = urllib.request.build_opener(_DenetimliYonlendirme(adres_denetimi))
    istek = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/xml, text/xml;q=0.9, */*;q=0.1",
            # Resmî dosyanın baytlarını değiştirmeden almak için sıkıştırma istenmez.
            "Accept-Encoding": "identity",
        },
    )
    baslangic = time.monotonic()
    ozet = hashlib.sha256()
    boyut = 0
    # Açıcı 3xx yönlendirmelerini (OFAC -> imzalı S3 adresi) izler; her adım denetlenir.
    with acici.open(istek, timeout=zaman_asimi) as yanit:
        if not adres_denetimi(yanit.geturl()):
            raise DogrulamaHatasi(f"izin verilmeyen son adres: {_adres_ozeti(yanit.geturl())}")
        durum = yanit.getcode()
        if durum != 200:
            raise IndirmeHatasi(f"beklenmeyen HTTP durumu {durum}")
        kodlama = (yanit.headers.get("Content-Encoding") or "identity").strip().lower()
        if kodlama not in ("", "identity"):
            raise DogrulamaHatasi(
                f"sunucu sıkıştırılmış gövde gönderdi (Content-Encoding: {kodlama}); "
                "bayt bayt ayna garanti edilemez"
            )
        uzunluk_basligi = (yanit.headers.get("Content-Length") or "").strip()
        # Geçersiz Content-Length (ör. "²") bilinmeyen uzunluk sayılır; sınır okurken uygulanır.
        beklenen = int(uzunluk_basligi) if RAKAM_RE.fullmatch(uzunluk_basligi) else None
        if beklenen is not None and beklenen > azami:
            raise DogrulamaHatasi(f"dosya boyut sınırını aşıyor: {beklenen} > {azami} bayt")
        with open(hedef, "wb") as dosya:
            while True:
                parca = yanit.read(PARCA_BOYUTU)
                if not parca:
                    break
                boyut += len(parca)
                if boyut > azami:
                    raise DogrulamaHatasi(f"dosya boyut sınırını aşıyor: >{azami} bayt")
                if time.monotonic() - baslangic > DENEME_TOPLAM_S:
                    raise _GeciciHata(f"deneme {DENEME_TOPLAM_S} saniyede tamamlanmadı")
                ozet.update(parca)
                dosya.write(parca)
    if beklenen is not None and boyut != beklenen:
        raise _GeciciHata(f"eksik gövde: {boyut}/{beklenen} bayt")
    if boyut == 0:
        raise _GeciciHata("boş gövde")
    return ozet.hexdigest(), boyut


def indir(
    url: str,
    hedef: str,
    *,
    azami: int = AZAMI_BOYUT,
    yeniden_deneme: int = YENIDEN_DENEME,
    beklemeler: tuple = BEKLEMELER_S,
    zaman_asimi: float = ZAMAN_ASIMI_S,
    uyku=time.sleep,
    adres_denetimi=resmi_adres_mi,
) -> tuple[str, int]:
    """URL'yi hedef dosyaya indirir; (sha256, boyut) döner.

    Ağ hataları, zaman aşımı, 408/425/429 ve 5xx yanıtları yeniden denenir. Diğer 4xx
    yanıtları kalıcı indirme hatasıdır. Boyut sınırı, sıkıştırılmış gövde ve izin verilmeyen
    adres (https olmayan ya da izin listesi dışındaki sunucu) doğrulama hatasıdır ve yeniden
    denenmez.
    """
    son_hata: object = None
    adres = _adres_ozeti(url)
    for deneme in range(yeniden_deneme + 1):
        if deneme:
            bekle = beklemeler[min(deneme - 1, len(beklemeler) - 1)] if beklemeler else 0
            print(
                f"ayna: {adres} yeniden deneniyor ({deneme}/{yeniden_deneme}, {bekle} sn sonra): "
                f"{son_hata}",
                file=sys.stderr,
            )
            uyku(bekle)
        try:
            return _indir_bir_kez(url, hedef, azami, zaman_asimi, adres_denetimi)
        except AynaHatasi:
            _sil(hedef)
            raise
        except urllib.error.HTTPError as hata:
            _sil(hedef)
            hata.close()
            if hata.code in (408, 425, 429) or hata.code >= 500:
                son_hata = f"HTTP {hata.code}"
                continue
            raise IndirmeHatasi(f"{adres}: HTTP {hata.code} (kalıcı hata)") from hata
        except (_GeciciHata, urllib.error.URLError, http.client.HTTPException, OSError) as hata:
            _sil(hedef)
            son_hata = f"{type(hata).__name__}: {hata}"
            continue
    raise IndirmeHatasi(f"{adres}: {yeniden_deneme + 1} denemede indirilemedi ({son_hata})")


def _tekrarla(is_, aciklama: str, *, yeniden_deneme: int, beklemeler: tuple, uyku):
    """is_()'i indir() ile aynı kuralla yeniden dener: ağ hatası, 408/425/429 ve 5xx; ayrıca
    JSON olmayan 200 yanıtı (son denemede de öyleyse doğrulama hatası)."""
    son_hata: object = None
    for deneme in range(yeniden_deneme + 1):
        if deneme:
            bekle = beklemeler[min(deneme - 1, len(beklemeler) - 1)] if beklemeler else 0
            print(
                f"ayna: {aciklama} yeniden deneniyor ({deneme}/{yeniden_deneme}, {bekle} sn sonra): "
                f"{son_hata}",
                file=sys.stderr,
            )
            uyku(bekle)
        try:
            return is_()
        except AynaHatasi:
            raise
        except urllib.error.HTTPError as hata:
            hata.close()
            if hata.code in (408, 425, 429) or hata.code >= 500:
                son_hata = f"HTTP {hata.code}"
                continue
            raise IndirmeHatasi(f"{aciklama}: HTTP {hata.code}") from hata
        except _JsonDegil as hata:
            son_hata = hata
            continue
        except (_GeciciHata, urllib.error.URLError, http.client.HTTPException, OSError) as hata:
            son_hata = f"{type(hata).__name__}: {hata}"
            continue
    if isinstance(son_hata, _JsonDegil):
        raise DogrulamaHatasi(str(son_hata))
    raise IndirmeHatasi(f"{aciklama} {yeniden_deneme + 1} denemede alınamadı ({son_hata})")


def _resmi_ozet_bir_kez(url: str, dosya_adi: str, zaman_asimi: float, adres_denetimi) -> dict:
    if not adres_denetimi(url):
        raise DogrulamaHatasi(f"izin verilmeyen özet adresi: {_adres_ozeti(url)}")
    acici = urllib.request.build_opener(_DenetimliYonlendirme(adres_denetimi))
    istek = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
        },
    )
    with acici.open(istek, timeout=zaman_asimi) as yanit:
        if not adres_denetimi(yanit.geturl()):
            raise DogrulamaHatasi(f"izin verilmeyen son özet adresi: {_adres_ozeti(yanit.geturl())}")
        if yanit.getcode() != 200:
            raise IndirmeHatasi(f"resmî özet: beklenmeyen HTTP durumu {yanit.getcode()}")
        veri = yanit.read(RESMI_OZET_AZAMI_BAYT + 1)
    if len(veri) > RESMI_OZET_AZAMI_BAYT:
        raise DogrulamaHatasi("resmî özet yanıtı boyut sınırını aşıyor")

    def bicim(mesaj: str) -> DogrulamaHatasi:
        return DogrulamaHatasi(f"OFAC resmî özet yanıtı beklenen biçimde değil: {mesaj}")

    try:
        kayitlar = json.loads(veri.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as hata:
        raise _JsonDegil(str(bicim("JSON değil"))) from hata
    if not isinstance(kayitlar, list):
        raise bicim("liste değil")
    eslesen = [
        k for k in kayitlar if isinstance(k, dict) and str(k.get("fileName", "")).upper() == dosya_adi
    ]
    if len(eslesen) != 1:
        raise bicim(f"{dosya_adi} kaydı {len(eslesen)} kez bulundu")
    kayit = eslesen[0]
    ozetler = kayit.get("hashCodes")
    if isinstance(ozetler, str):
        try:
            ozetler = json.loads(ozetler)
        except json.JSONDecodeError as hata:
            raise bicim(f"{dosya_adi} hashCodes çözülemedi") from hata
    sha256 = ozetler.get("SHA-256") if isinstance(ozetler, dict) else None
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256.lower()):
        raise bicim(f"{dosya_adi} SHA-256 yok ya da geçersiz")
    boyut = kayit.get("size")
    if not _tamsayi_mi(boyut) or boyut <= 0:
        raise bicim(f"{dosya_adi} size geçersiz")
    if boyut > AZAMI_BOYUT:
        raise DogrulamaHatasi(
            f"{dosya_adi} resmî boyutu ({boyut} bayt) {AZAMI_BOYUT} bayt sınırını aşıyor"
        )
    return {"sha256": sha256.lower(), "boyut": boyut}


def resmi_ozet_al(
    liste: dict,
    *,
    yeniden_deneme: int = YENIDEN_DENEME,
    beklemeler: tuple = BEKLEMELER_S,
    zaman_asimi: float = 60,
    uyku=time.sleep,
    adres_denetimi=resmi_adres_mi,
) -> dict:
    """OFAC'ın listedeki dosya için yayımladığı resmî SHA-256 ve boyutu döner."""
    # "resmi_ozet_url" yalnızca testler içindir.
    url = liste.get("resmi_ozet_url", RESMI_OZET_KOKU + liste["resmi_liste"])
    return _tekrarla(
        lambda: _resmi_ozet_bir_kez(url, liste["resmi_dosya"], zaman_asimi, adres_denetimi),
        f"resmî özet ({liste['resmi_liste']})",
        yeniden_deneme=yeniden_deneme,
        beklemeler=beklemeler,
        uyku=uyku,
    )


# --------------------------------------------------------------------------- doğrulama


def dogrula_xml(
    yol: str,
    asgari_kayit: int,
    azami_kayit: int | None = None,
    simdi: datetime | None = None,
) -> dict:
    """OFAC XML dosyasını akışla okuyup doğrular.

    Denetimler: iyi biçimli XML; kök öğenin yerel adı sdnList; tek bir publshInformation;
    Publish_Date MM/DD/YYYY ve (simdi verildiyse) bugünden (UTC) en çok GELECEK_PAYI_GUN gün
    ileride; Record_Count tamsayı ve kökün altındaki sdnEntry sayısına eşit; kayıt sayısı asgari
    ile (verildiyse) azami eşik arasında. Ad alanlı ve ad alansız dosyalar aynı işlenir.
    """
    derinlik = 0
    kok = None
    yayin_bilgisi = 0
    publish_date = None
    publish_date_sayisi = 0
    record_count_metni = None
    record_count_sayisi = 0
    giris_sayisi = 0
    try:
        kaynak = open(yol, "rb")
    except OSError as hata:
        raise DogrulamaHatasi(f"dosya açılamadı: {hata}") from hata
    try:
        _dtd_denetle(kaynak, "XML")
        for olay, oge in ET.iterparse(kaynak, events=("start", "end")):
            if olay == "start":
                derinlik += 1
                if derinlik == 1:
                    kok = oge
                    if _yerel_ad(oge.tag) != "sdnList":
                        raise DogrulamaHatasi(
                            f"kök öğe sdnList değil: {_yerel_ad(oge.tag)!r}"
                        )
                continue
            if derinlik == 2:
                ad = _yerel_ad(oge.tag)
                if ad == "sdnEntry":
                    giris_sayisi += 1
                elif ad == "publshInformation":
                    yayin_bilgisi += 1
                    for cocuk in oge:
                        cocuk_adi = _yerel_ad(cocuk.tag)
                        if cocuk_adi == "Publish_Date":
                            publish_date_sayisi += 1
                            publish_date = (cocuk.text or "").strip()
                        elif cocuk_adi == "Record_Count":
                            record_count_sayisi += 1
                            record_count_metni = (cocuk.text or "").strip()
                # İşlenen alt ağacı bırak; bellek kullanımı kayıt sayısından bağımsız kalır.
                kok.clear()
            derinlik -= 1
    except ET.ParseError as hata:
        raise DogrulamaHatasi(f"XML iyi biçimli değil: {hata}") from hata
    finally:
        kaynak.close()

    if kok is None:
        raise DogrulamaHatasi("XML kök öğesi yok")
    if yayin_bilgisi != 1:
        raise DogrulamaHatasi(f"publshInformation öğesi {yayin_bilgisi} kez bulundu (1 beklenir)")
    if publish_date_sayisi > 1:
        raise DogrulamaHatasi(
            f"Publish_Date öğesi {publish_date_sayisi} kez bulundu (1 beklenir)"
        )
    if not publish_date:
        raise DogrulamaHatasi("Publish_Date yok veya boş")
    yayin_tarihi = tarih_coz(publish_date)
    if simdi is not None:
        en_gec = simdi.astimezone(timezone.utc).date() + timedelta(days=GELECEK_PAYI_GUN)
        if yayin_tarihi.date() > en_gec:
            # İleri tarihli bir dosya kabul edilirse sonraki bütün gerçek dosyalar "geriledi"
            # sayılıp reddedilir; ayna kilitlenir.
            raise DogrulamaHatasi(
                f"Publish_Date ileri tarihli: {publish_date} (en geç {en_gec:%m/%d/%Y} kabul edilir)"
            )
    if record_count_sayisi > 1:
        raise DogrulamaHatasi(
            f"Record_Count öğesi {record_count_sayisi} kez bulundu (1 beklenir)"
        )
    if not record_count_metni or not RAKAM_RE.fullmatch(record_count_metni):
        raise DogrulamaHatasi(f"Record_Count tamsayı değil: {record_count_metni!r}")
    record_count = int(record_count_metni)
    if record_count != giris_sayisi:
        raise DogrulamaHatasi(
            f"Record_Count ({record_count}) sdnEntry sayısına ({giris_sayisi}) eşit değil"
        )
    if giris_sayisi < asgari_kayit:
        raise DogrulamaHatasi(
            f"kayıt sayısı ({giris_sayisi}) asgari eşiğin ({asgari_kayit}) altında"
        )
    if azami_kayit is not None and giris_sayisi > azami_kayit:
        raise DogrulamaHatasi(
            f"kayıt sayısı ({giris_sayisi}) azami eşiğin ({azami_kayit}) üstünde; "
            "dosya yanlış listeye ait olabilir"
        )
    return {"publish_date": publish_date, "record_count": record_count}


def farkli_dosyalar_denetle(dosyalar: dict) -> None:
    """İki liste aynı baytları taşıyorsa (biri yanlış adrese yönlendirildiyse) DogrulamaHatasi."""
    gorulen: dict[str, str] = {}
    for anahtar, girdi in dosyalar.items():
        onceki_anahtar = gorulen.setdefault(girdi["sha256"], anahtar)
        if onceki_anahtar != anahtar:
            raise DogrulamaHatasi(
                f"{onceki_anahtar} ve {anahtar} aynı dosya (sha256 {girdi['sha256']}); "
                "adreslerden biri yanlış dosyayı veriyor"
            )


def onceki_ile_karsilastir(dosyalar: dict, onceki: dict) -> None:
    """Önceki manifeste göre gerilemeyi reddeder.

    Bir listenin Publish_Date değeri öncekinden eskiyse ya da Publish_Date ilerlemeden
    kayıt sayısı %10'dan fazla düştüyse DogrulamaHatasi.
    """
    eski_dosyalar = onceki.get("dosyalar") or {}
    sorunlar = []
    for anahtar, yeni in dosyalar.items():
        eski = eski_dosyalar.get(anahtar)
        if not isinstance(eski, dict):
            continue
        yeni_tarih = tarih_coz(yeni["publish_date"])
        eski_tarih = tarih_coz(eski["publish_date"])
        if yeni_tarih < eski_tarih:
            sorunlar.append(
                f"{anahtar}: Publish_Date geriledi ({eski['publish_date']} -> {yeni['publish_date']})"
            )
        elif yeni_tarih == eski_tarih:
            eski_sayi = eski["record_count"]
            yeni_sayi = yeni["record_count"]
            if (eski_sayi - yeni_sayi) * 100 > eski_sayi * DUSUS_ESIGI_YUZDE:
                sorunlar.append(
                    f"{anahtar}: Publish_Date aynıyken ({yeni['publish_date']}) kayıt sayısı "
                    f"%{DUSUS_ESIGI_YUZDE}'dan fazla düştü ({eski_sayi} -> {yeni_sayi})"
                )
    if sorunlar:
        raise DogrulamaHatasi("; ".join(sorunlar))


# --------------------------------------------------------------------------- AB FSF (isteğe bağlı)


def _ab_rss_bir_kez(url: str, zaman_asimi: float, adres_denetimi) -> bytes:
    if not adres_denetimi(url):
        raise DogrulamaHatasi(f"izin verilmeyen AB RSS adresi: {_adres_ozeti(url)}")
    acici = urllib.request.build_opener(_DenetimliYonlendirme(adres_denetimi))
    istek = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
            "Accept-Encoding": "identity",
        },
    )
    with acici.open(istek, timeout=zaman_asimi) as yanit:
        if not adres_denetimi(yanit.geturl()):
            raise DogrulamaHatasi(
                f"izin verilmeyen son AB RSS adresi: {_adres_ozeti(yanit.geturl())}"
            )
        if yanit.getcode() != 200:
            raise IndirmeHatasi(f"AB RSS: beklenmeyen HTTP durumu {yanit.getcode()}")
        veri = yanit.read(AB_RSS_AZAMI_BAYT + 1)
    if len(veri) > AB_RSS_AZAMI_BAYT:
        raise DogrulamaHatasi(f"AB RSS yanıtı {AB_RSS_AZAMI_BAYT} bayt sınırını aşıyor")
    if not veri:
        raise _GeciciHata("AB RSS boş gövde")
    return veri


def ab_rss_coz(veri: bytes, *, adres_denetimi=ab_adres_mi) -> dict:
    """AB FSF RSS akışından XML v1.1 indirme adresini, pubDate ve (varsa) boyutu çıkarır."""
    _dtd_denetle(io.BytesIO(veri), "AB RSS")
    try:
        kok = ET.fromstring(veri)
    except ET.ParseError as hata:
        raise DogrulamaHatasi(f"AB RSS iyi biçimli XML değil: {hata}") from hata
    if _yerel_ad(kok.tag) != "rss":
        raise DogrulamaHatasi(f"AB RSS kök öğesi rss değil: {_yerel_ad(kok.tag)!r}")
    for oge in kok.iter():
        if _yerel_ad(oge.tag) != "item":
            continue
        baslik = None
        baglanti = None
        pub_date = None
        enclosure_url = None
        enclosure_boyut = None
        for cocuk in oge:
            ad = _yerel_ad(cocuk.tag)
            if ad == "title":
                baslik = (cocuk.text or "").strip()
            elif ad == "link":
                baglanti = (cocuk.text or "").strip()
            elif ad == "pubDate":
                pub_date = (cocuk.text or "").strip()
            elif ad == "enclosure":
                enclosure_url = (cocuk.get("url") or "").strip()
                uzunluk = (cocuk.get("length") or "").strip()
                if RAKAM_RE.fullmatch(uzunluk) and not uzunluk.startswith("0"):
                    enclosure_boyut = int(uzunluk)
        if baslik != AB_RSS_BASLIK:
            continue
        url = enclosure_url or baglanti or ""
        if not url or not adres_denetimi(url):
            raise DogrulamaHatasi(f"AB RSS indirme adresi izin listesinde değil: {_adres_ozeti(url)}")
        if urllib.parse.urlsplit(url).path != AB_XML_YOLU:
            raise DogrulamaHatasi(
                f"AB RSS indirme yolu beklenen XML 1.1 yolu değil: {_adres_ozeti(url)}"
            )
        if pub_date:
            if not AB_RSS_PUB_DATE_RE.fullmatch(pub_date):
                raise DogrulamaHatasi(f"AB RSS pubDate geçersiz: {pub_date!r}")
        else:
            pub_date = None
        return {"url": url, "pub_date": pub_date, "boyut": enclosure_boyut}
    raise DogrulamaHatasi(f"AB RSS içinde {AB_RSS_BASLIK!r} öğesi bulunamadı")


def ab_rss_al(
    *,
    rss_url: str = AB_RSS_URL,
    yeniden_deneme: int = YENIDEN_DENEME,
    beklemeler: tuple = BEKLEMELER_S,
    zaman_asimi: float = 60,
    uyku=time.sleep,
    adres_denetimi=ab_adres_mi,
) -> dict:
    """AB FSF RSS akışını indirip çözümler."""
    veri = _tekrarla(
        lambda: _ab_rss_bir_kez(rss_url, zaman_asimi, adres_denetimi),
        "AB FSF RSS",
        yeniden_deneme=yeniden_deneme,
        beklemeler=beklemeler,
        uyku=uyku,
    )
    return ab_rss_coz(veri, adres_denetimi=adres_denetimi)


def ab_xml_dogrula(
    yol: str,
    asgari_kayit: int = AB_ASGARI_KAYIT,
    simdi: datetime | None = None,
) -> dict:
    """AB FSF XML v1.1 dosyasını akışla okuyup doğrular.

    Denetimler: DTD yok; iyi biçimli XML; kök öğenin yerel adı export; geçerli generationDate
    ve (simdi verildiyse) bugünden (UTC) en çok GELECEK_PAYI_GUN gün ileride; her sanctionEntity
    öğesinin tekil euReferenceNumber veya logicalId kimliği var; kayıt sayısı asgari eşiğin üstünde.
    """
    derinlik = 0
    kok = None
    generation_date = ""
    giris_sayisi = 0
    gorulen: set[str] = set()
    try:
        kaynak = open(yol, "rb")
    except OSError as hata:
        raise DogrulamaHatasi(f"AB dosyası açılamadı: {hata}") from hata
    try:
        _dtd_denetle(kaynak, "AB XML")
        for olay, oge in ET.iterparse(kaynak, events=("start", "end")):
            if olay == "start":
                derinlik += 1
                if derinlik == 1:
                    kok = oge
                    if _yerel_ad(oge.tag) != "export":
                        raise DogrulamaHatasi(
                            f"AB kök öğesi export değil: {_yerel_ad(oge.tag)!r}"
                        )
                    generation_date = (oge.get("generationDate") or "").strip()
                continue
            if derinlik == 2:
                if _yerel_ad(oge.tag) == "sanctionEntity":
                    kimlik = (
                        oge.get("euReferenceNumber") or oge.get("logicalId") or ""
                    ).strip()
                    if not kimlik:
                        raise DogrulamaHatasi(
                            "AB sanctionEntity kimliği (euReferenceNumber/logicalId) eksik"
                        )
                    if kimlik in gorulen:
                        raise DogrulamaHatasi(f"AB sanctionEntity kimliği tekrar ediyor: {kimlik}")
                    gorulen.add(kimlik)
                    giris_sayisi += 1
                kok.clear()
            derinlik -= 1
    except ET.ParseError as hata:
        raise DogrulamaHatasi(f"AB XML iyi biçimli değil: {hata}") from hata
    finally:
        kaynak.close()

    if kok is None:
        raise DogrulamaHatasi("AB XML kök öğesi yok")
    if (
        not generation_date
        or len(generation_date) > 40
        or not _delta_tarihi_gecerli_mi(generation_date)
    ):
        raise DogrulamaHatasi(f"AB generationDate yok veya geçersiz: {generation_date!r}")
    yayin_ani = _iso_tarih_saat_coz(generation_date)
    if simdi is not None:
        en_gec = simdi.astimezone(timezone.utc).date() + timedelta(days=GELECEK_PAYI_GUN)
        if yayin_ani.date() > en_gec:
            raise DogrulamaHatasi(
                f"AB generationDate ileri tarihli: {generation_date} "
                f"(en geç {en_gec:%Y-%m-%d} kabul edilir)"
            )
    if giris_sayisi < asgari_kayit:
        raise DogrulamaHatasi(
            f"AB kayıt sayısı ({giris_sayisi}) asgari eşiğin ({asgari_kayit}) altında"
        )
    return {"generation_date": generation_date, "record_count": giris_sayisi}


def ab_onceki_ile_karsilastir(yeni: dict, eski: dict) -> None:
    """Önceki AB kaydına göre gerilemeyi reddeder."""
    yeni_an = _iso_tarih_saat_coz(yeni["generation_date"])
    eski_an = _iso_tarih_saat_coz(eski["generation_date"])
    if yeni_an < eski_an:
        raise DogrulamaHatasi(
            f"ab: generation_date geriledi ({eski['generation_date']} -> {yeni['generation_date']})"
        )
    if yeni_an == eski_an:
        eski_sayi = eski["record_count"]
        yeni_sayi = yeni["record_count"]
        if (eski_sayi - yeni_sayi) * 100 > eski_sayi * DUSUS_ESIGI_YUZDE:
            raise DogrulamaHatasi(
                f"ab: generation_date aynıyken ({yeni['generation_date']}) kayıt sayısı "
                f"%{DUSUS_ESIGI_YUZDE}'dan fazla düştü ({eski_sayi} -> {yeni_sayi})"
            )


# --------------------------------------------------------------------------- değişiklik verisi


def _json_getir(url: str, azami: int, zaman_asimi: float, adres_denetimi) -> object:
    if not adres_denetimi(url):
        raise DogrulamaHatasi(f"izin verilmeyen adres: {_adres_ozeti(url)}")
    acici = urllib.request.build_opener(_DenetimliYonlendirme(adres_denetimi))
    istek = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
    )
    with acici.open(istek, timeout=zaman_asimi) as yanit:
        if not adres_denetimi(yanit.geturl()):
            raise DogrulamaHatasi(f"izin verilmeyen son adres: {_adres_ozeti(yanit.geturl())}")
        if yanit.getcode() != 200:
            raise IndirmeHatasi(f"{_adres_ozeti(url)}: beklenmeyen HTTP durumu {yanit.getcode()}")
        veri = yanit.read(azami + 1)
    if len(veri) > azami:
        raise DogrulamaHatasi(f"{_adres_ozeti(url)} yanıtı {azami} bayt sınırını aşıyor")
    try:
        return json.loads(veri.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as hata:
        raise _JsonDegil(f"{_adres_ozeti(url)} yanıtı JSON değil") from hata


def yayin_gecmisi_al(
    simdi: datetime,
    *,
    gecmis_koku: str = DEGISIKLIK_GECMIS_KOKU,
    sayi: int = DEGISIKLIK_YAYIN_SAYISI,
    yeniden_deneme: int = YENIDEN_DENEME,
    beklemeler: tuple = BEKLEMELER_S,
    zaman_asimi: float = 60,
    uyku=time.sleep,
    adres_denetimi=resmi_adres_mi,
) -> list:
    """OFAC'ın en yeni `sayi` yayınını [{yayin_id, yayin_zamani}] olarak, yeniden eskiye döner.

    Geçmiş yıl başına yayımlanır; bu yıl (UTC) yetmezse önceki yıl da okunur.
    """

    def bicim(mesaj: str) -> DogrulamaHatasi:
        return DogrulamaHatasi(f"OFAC değişiklik geçmişi beklenen biçimde değil: {mesaj}")

    yil = simdi.astimezone(timezone.utc).year
    yayinlar: dict[int, str] = {}
    for y in (yil, yil - 1):
        url = f"{gecmis_koku}{y}"
        veri = _tekrarla(
            lambda: _json_getir(url, GECMIS_AZAMI_BAYT, zaman_asimi, adres_denetimi),
            f"OFAC değişiklik geçmişi ({y})",
            yeniden_deneme=yeniden_deneme,
            beklemeler=beklemeler,
            uyku=uyku,
        )
        if not isinstance(veri, list):
            raise bicim(f"{y} liste değil")
        for kayit in veri:
            if not isinstance(kayit, dict):
                raise bicim(f"{y} kaydı nesne değil")
            yayin_id = kayit.get("publicationID")
            zaman = kayit.get("datePublished")
            if not _tamsayi_mi(yayin_id) or not 0 < yayin_id < 10**10:
                raise bicim(f"publicationID {yayin_id!r}")
            if not _yayin_zamani_gecerli_mi(zaman):
                raise bicim(f"datePublished {zaman!r}")
            if yayin_id in yayinlar:
                raise bicim(f"publicationID {yayin_id} tekrar ediyor")
            yayinlar[yayin_id] = zaman
        if len(yayinlar) >= sayi:
            break
    if not yayinlar:
        raise bicim("yayın yok")
    return [
        {"yayin_id": yayin_id, "yayin_zamani": zaman}
        for yayin_id, zaman in sorted(yayinlar.items(), reverse=True)[:sayi]
    ]


def delta_dogrula(yol: str, yayin_zamani: str) -> dict:
    """OFAC DeltaFile/1.0 XML'ini akışla okuyup doğrular; eklenen/çıkarılan/değişen id'leri döner.

    Denetimler: iyi biçimli XML; kök `{DeltaFile/1.0}sanctionsData`; tek publicationInfo ve tek
    entities; datePublished'in günü geçmişteki yayın zamanının günüyle aynı (yönlendirme başka
    bir yayının dosyasını verirse yakalanır); her entity'nin id'si pozitif tamsayı ve tekil,
    action yok, "add" ya da "remove".
    """
    derinlik = 0
    kok = None
    yol_adlari: list[str] = []
    yayin_bilgisi = 0
    entities = 0
    tarih = None
    tarih_sayisi = 0
    tur = None
    tur_sayisi = 0
    kumeler: dict[str | None, list[int]] = {"add": [], "remove": [], None: []}
    gorulen: set[int] = set()
    try:
        kaynak = open(yol, "rb")
    except OSError as hata:
        raise DogrulamaHatasi(f"delta dosyası açılamadı: {hata}") from hata
    try:
        _dtd_denetle(kaynak, "delta XML")
        for olay, oge in ET.iterparse(kaynak, events=("start", "end")):
            if olay == "start":
                derinlik += 1
                yol_adlari.append(_yerel_ad(oge.tag))
                if derinlik == 1:
                    kok = oge
                    if oge.tag != f"{{{DELTA_AD_ALANI}}}sanctionsData":
                        raise DogrulamaHatasi(
                            f"delta kök öğesi {{{DELTA_AD_ALANI}}}sanctionsData değil: {oge.tag!r}"
                        )
                continue
            ad = yol_adlari.pop()
            if derinlik == 3 and yol_adlari[1] == "entities" and ad == "entity":
                kimlik = oge.get("id") or ""
                if not RAKAM_RE.fullmatch(kimlik) or kimlik.startswith("0"):
                    raise DogrulamaHatasi(f"entity id pozitif tamsayı değil: {kimlik!r}")
                eylem = oge.get("action")
                if eylem not in kumeler:
                    raise DogrulamaHatasi(f"entity {kimlik} action değeri bilinmiyor: {eylem!r}")
                if int(kimlik) in gorulen:
                    raise DogrulamaHatasi(f"entity {kimlik} delta içinde tekrar ediyor")
                gorulen.add(int(kimlik))
                kumeler[eylem].append(int(kimlik))
                oge.clear()
            elif derinlik == 2:
                if ad == "publicationInfo":
                    yayin_bilgisi += 1
                    for cocuk in oge:
                        cocuk_adi = _yerel_ad(cocuk.tag)
                        if cocuk_adi == "datePublished":
                            tarih_sayisi += 1
                            tarih = (cocuk.text or "").strip()
                        elif cocuk_adi == "publicationType":
                            tur_sayisi += 1
                            tur = (cocuk.text or "").strip()
                elif ad == "entities":
                    entities += 1
                kok.clear()
            derinlik -= 1
    except ET.ParseError as hata:
        raise DogrulamaHatasi(f"delta XML iyi biçimli değil: {hata}") from hata
    finally:
        kaynak.close()

    if kok is None:
        raise DogrulamaHatasi("delta XML kök öğesi yok")
    if yayin_bilgisi != 1:
        raise DogrulamaHatasi(f"delta publicationInfo öğesi {yayin_bilgisi} kez bulundu")
    if entities != 1:
        raise DogrulamaHatasi(f"delta entities öğesi {entities} kez bulundu")
    if tarih_sayisi > 1:
        raise DogrulamaHatasi(f"delta datePublished öğesi {tarih_sayisi} kez bulundu")
    if not _delta_tarihi_gecerli_mi(tarih):
        raise DogrulamaHatasi(f"delta datePublished geçersiz: {tarih!r}")
    if tarih[:10] != yayin_zamani[:10]:
        raise DogrulamaHatasi(
            f"delta datePublished ({tarih}) yayının gününe ({yayin_zamani[:10]}) uymuyor"
        )
    if tur_sayisi > 1:
        raise DogrulamaHatasi(f"delta publicationType öğesi {tur_sayisi} kez bulundu")
    if not tur or not YAYIN_TURU_RE.fullmatch(tur):
        raise DogrulamaHatasi(f"delta publicationType geçersiz: {tur!r}")
    return {
        "delta_tarihi": tarih,
        "yayin_turu": tur,
        "eklenen": sorted(kumeler["add"]),
        "cikarilan": sorted(kumeler["remove"]),
        "degisen": sorted(kumeler[None]),
    }


def _normal_bicim(oge) -> str:
    """sdnEntry alt ağacının ad alanından, girintiden ve kardeş sırasından bağımsız JSON metni."""
    bas = json.dumps(
        [
            _yerel_ad(oge.tag),
            sorted((_yerel_ad(anahtar), deger) for anahtar, deger in oge.attrib.items()),
            (oge.text or "").strip(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    # Alt ağaçlar kendi metinlerine göre sıralanır; aynı kardeşler (tekrarlar) korunur.
    cocuklar = sorted(_normal_bicim(cocuk) for cocuk in oge)
    return f"{bas[:-1]},[{','.join(cocuklar)}]]"


def kayit_ozetleri(yol: str) -> dict:
    """OFAC XML'indeki her sdnEntry için {uid: normalize kaydın sha256'sı} döner.

    Normalize kayıt: öğe adları ad alanı öneki olmadan, öznitelikler ve kardeş alt öğeler sıralı,
    metinler kırpılmış. Girinti, ad alanı ve kardeş sırası değişikliği kaydı "değişmiş" yapmaz:
    OFAC dosyayı her yayında yeniden üretirken liste öğelerinin (ör. idList altındaki id'lerin)
    sırasını değiştirir; sıra anlam taşımaz.
    """
    derinlik = 0
    kok = None
    ozetler: dict[int, str] = {}
    try:
        kaynak = open(yol, "rb")
    except OSError as hata:
        raise DogrulamaHatasi(f"dosya açılamadı: {hata}") from hata
    try:
        _dtd_denetle(kaynak, "XML")
        for olay, oge in ET.iterparse(kaynak, events=("start", "end")):
            if olay == "start":
                derinlik += 1
                if derinlik == 1:
                    kok = oge
                    if _yerel_ad(oge.tag) != "sdnList":
                        raise DogrulamaHatasi(f"kök öğe sdnList değil: {_yerel_ad(oge.tag)!r}")
                continue
            if derinlik == 2:
                if _yerel_ad(oge.tag) == "sdnEntry":
                    uidler = [c for c in oge if _yerel_ad(c.tag) == "uid"]
                    metin = (uidler[0].text or "").strip() if len(uidler) == 1 else ""
                    if not RAKAM_RE.fullmatch(metin) or metin.startswith("0"):
                        raise DogrulamaHatasi(
                            f"sdnEntry uid'i tek ve pozitif tamsayı değil: {metin!r}"
                        )
                    uid = int(metin)
                    if uid in ozetler:
                        raise DogrulamaHatasi(f"sdnEntry uid {uid} tekrar ediyor")
                    ozetler[uid] = hashlib.sha256(_normal_bicim(oge).encode("utf-8")).hexdigest()
                kok.clear()
            derinlik -= 1
    except ET.ParseError as hata:
        raise DogrulamaHatasi(f"XML iyi biçimli değil: {hata}") from hata
    finally:
        kaynak.close()
    if kok is None:
        raise DogrulamaHatasi("XML kök öğesi yok")
    return ozetler


def liste_farki_hesapla(eski: dict, yeni: dict) -> dict:
    """İki {uid: özet} eşlemesinin farkı: eklenen, çıkarılan ve özeti değişen uid'ler (sıralı)."""
    return {
        "eklenen": sorted(yeni.keys() - eski.keys()),
        "cikarilan": sorted(eski.keys() - yeni.keys()),
        "degisen": sorted(uid for uid in yeni.keys() & eski.keys() if yeni[uid] != eski[uid]),
    }


def _dosya_ozeti(yol: str) -> tuple[str, int]:
    ozet = hashlib.sha256()
    boyut = 0
    with open(yol, "rb") as dosya:
        while True:
            parca = dosya.read(PARCA_BOYUTU)
            if not parca:
                break
            ozet.update(parca)
            boyut += len(parca)
    return ozet.hexdigest(), boyut


def _kisa(metin: str, azami: int = 500) -> str:
    metin = " ".join(str(metin).split())
    return metin if len(metin) <= azami else metin[: azami - 1] + "…"


def deltalari_indir(
    gecmis: list,
    cikti: str,
    *,
    delta_koku: str = DEGISIKLIK_DELTA_KOKU,
    uyku=time.sleep,
    adres_denetimi=resmi_adres_mi,
) -> tuple[list, list]:
    """Geçmişteki her yayının delta XML'ini indirip doğrular.

    (yayınlar, [(geçici yol, Release adı)]) döner; dosyalar geçici adlarındadır. Hata olursa
    indirilenler silinir ve hata yükseltilir.
    """
    yayinlar = []
    gecici_dosyalar = []
    toplam = 0
    try:
        for kayit in gecmis:
            yayin_id = kayit["yayin_id"]
            ad = f"ofac-delta-{yayin_id}.xml"
            gecici = os.path.join(cikti, f".{ad}.part")
            gecici_dosyalar.append((gecici, ad))
            try:
                sha256, boyut = indir(
                    f"{delta_koku}{yayin_id}", gecici, uyku=uyku, adres_denetimi=adres_denetimi
                )
                toplam += boyut
                if toplam > DELTA_TOPLAM_AZAMI_BAYT:
                    raise DogrulamaHatasi(
                        f"delta dosyaları toplamı {DELTA_TOPLAM_AZAMI_BAYT} bayt sınırını aşıyor"
                    )
                bilgi = delta_dogrula(gecici, kayit["yayin_zamani"])
            except AynaHatasi as hata:
                raise type(hata)(f"yayın {yayin_id}: {hata}") from hata
            yayinlar.append(
                {
                    "yayin_id": yayin_id,
                    "yayin_zamani": kayit["yayin_zamani"],
                    "delta_tarihi": bilgi["delta_tarihi"],
                    "yayin_turu": bilgi["yayin_turu"],
                    "ad": ad,
                    "kaynak_url": f"{DEGISIKLIK_DELTA_KOKU}{yayin_id}",
                    "sha256": sha256,
                    "boyut": boyut,
                    "eklenen": bilgi["eklenen"],
                    "cikarilan": bilgi["cikarilan"],
                    "degisen": bilgi["degisen"],
                }
            )
        gorulen: dict[str, int] = {}
        for yayin in yayinlar:
            onceki_id = gorulen.setdefault(yayin["sha256"], yayin["yayin_id"])
            if onceki_id != yayin["yayin_id"]:
                raise DogrulamaHatasi(
                    f"yayın {onceki_id} ve {yayin['yayin_id']} aynı delta dosyasını veriyor"
                )
    except BaseException:
        for gecici, _ in gecici_dosyalar:
            _sil(gecici)
        raise
    return yayinlar, gecici_dosyalar


def liste_farklari(
    dosyalar: dict, yeni_yollar: dict, onceki: dict | None, onceki_dizin: str | None
) -> tuple[dict, list]:
    """Her liste için önceki sürümün XML'ine göre uid farkı; (liste_farki, uyarılar) döner.

    Önceki dosya yoksa ya da manifestteki özetine uymuyorsa o liste atlanır ve uyarı eklenir.
    Özet aynıysa dosya çözümlenmez, fark boştur.
    """
    farklar: dict = {}
    uyarilar: list = []
    eski_dosyalar = (onceki or {}).get("dosyalar") or {}
    for anahtar, yeni in dosyalar.items():
        eski = eski_dosyalar.get(anahtar)
        if onceki is None or not isinstance(eski, dict):
            uyarilar.append(f"{anahtar}: önceki sürüm yok, liste farkı üretilmedi")
            continue
        kayit = {
            "onceki_etiket": onceki["etiket"],
            "onceki_sha256": eski["sha256"],
            "onceki_publish_date": eski["publish_date"],
            "sha256": yeni["sha256"],
            "publish_date": yeni["publish_date"],
        }
        if eski["sha256"] == yeni["sha256"]:
            kayit.update(eklenen=[], cikarilan=[], degisen=[])
            farklar[anahtar] = kayit
            continue
        eski_yol = os.path.join(onceki_dizin, eski["ad"]) if onceki_dizin else None
        if eski_yol is None or not os.path.isfile(eski_yol):
            uyarilar.append(
                f"{anahtar}: önceki sürümün {eski['ad']} dosyası yok, liste farkı üretilmedi"
            )
            continue
        try:
            if _dosya_ozeti(eski_yol) != (eski["sha256"], eski["boyut"]):
                uyarilar.append(
                    f"{anahtar}: önceki {eski['ad']} önceki manifestin özetine uymuyor, "
                    "liste farkı üretilmedi"
                )
                continue
            kayit.update(
                liste_farki_hesapla(kayit_ozetleri(eski_yol), kayit_ozetleri(yeni_yollar[anahtar]))
            )
        except (AynaHatasi, OSError) as hata:
            uyarilar.append(_kisa(f"{anahtar}: liste farkı üretilemedi: {hata}"))
            continue
        farklar[anahtar] = kayit
    return farklar, uyarilar


def degisiklik_ozeti_baytlari(ozet: dict) -> bytes:
    veri = (json.dumps(ozet, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(veri) > DEGISIKLIK_OZETI_AZAMI_BAYT:
        raise DogrulamaHatasi(
            f"{DEGISIKLIK_OZETI_AD} {len(veri)} bayt; sınır {DEGISIKLIK_OZETI_AZAMI_BAYT}"
        )
    return veri


def _uid_listesi_mi(deger: object) -> bool:
    return (
        isinstance(deger, list)
        and all(_tamsayi_mi(uid) and uid > 0 for uid in deger)
        and all(a < b for a, b in zip(deger, deger[1:]))
    )


def _uid_listeleri_ayrik_mi(kayit: dict) -> bool:
    eklenen = set(kayit["eklenen"])
    cikarilan = set(kayit["cikarilan"])
    degisen = set(kayit["degisen"])
    return not (eklenen & cikarilan or eklenen & degisen or cikarilan & degisen)


def degisiklik_ozeti_dogrula(
    ozet: object,
    etiket: str | None = None,
    *,
    olusturuldu_at: str | None = None,
    beklenen_anahtarlar=None,
) -> None:
    """degisiklikler.json'un sözleşmeye uyduğunu denetler; uymazsa DogrulamaHatasi."""

    def hata(mesaj: str) -> DogrulamaHatasi:
        return DogrulamaHatasi(f"{DEGISIKLIK_OZETI_AD} sözleşmeye uymuyor: {mesaj}")

    if not isinstance(ozet, dict) or sorted(ozet) != sorted(DEGISIKLIK_OZETI_ANAHTARLARI):
        raise hata("üst düzey anahtarlar")
    if not _tamsayi_mi(ozet["surum"]) or ozet["surum"] != DEGISIKLIK_OZETI_SURUM:
        raise hata(f"surum {ozet['surum']!r}")
    if not isinstance(ozet["etiket"], str) or not ETIKET_RE.fullmatch(ozet["etiket"]):
        raise hata(f"etiket {ozet['etiket']!r}")
    if etiket is not None and ozet["etiket"] != etiket:
        raise hata(f"etiket {ozet['etiket']} manifestteki {etiket} değil")
    if not _iso_gecerli_mi(ozet["olusturuldu_at"]):
        raise hata("olusturuldu_at")
    if olusturuldu_at is not None and ozet["olusturuldu_at"] != olusturuldu_at:
        raise hata(f"olusturuldu_at {ozet['olusturuldu_at']} manifestteki {olusturuldu_at} değil")
    if not isinstance(ozet["uyarilar"], list) or not all(
        isinstance(u, str) for u in ozet["uyarilar"]
    ):
        raise hata("uyarilar")
    akis = ozet["ofac_yayinlari"]
    if akis is not None:
        if not isinstance(akis, dict) or sorted(akis) != ["gecmis_url", "yayinlar"]:
            raise hata("ofac_yayinlari anahtarları")
        if akis["gecmis_url"] != DEGISIKLIK_GECMIS_KOKU:
            raise hata("ofac_yayinlari.gecmis_url")
        yayinlar = akis["yayinlar"]
        if not isinstance(yayinlar, list) or not yayinlar:
            raise hata("ofac_yayinlari.yayinlar boş ya da liste değil")
        adlar = set()
        ozetler_gorulen = set()
        onceki_id = None
        for yayin in yayinlar:
            if not isinstance(yayin, dict) or sorted(yayin) != sorted(YAYIN_ANAHTARLARI):
                raise hata("yayın alanları")
            yayin_id = yayin["yayin_id"]
            if not _tamsayi_mi(yayin_id) or not 0 < yayin_id < 10**10:
                raise hata(f"yayin_id {yayin_id!r}")
            if onceki_id is not None and yayin_id >= onceki_id:
                raise hata("yayınlar yeniden eskiye sıralı değil")
            onceki_id = yayin_id
            if yayin["ad"] != f"ofac-delta-{yayin_id}.xml" or not DELTA_AD_RE.fullmatch(yayin["ad"]):
                raise hata(f"yayın {yayin_id} ad")
            if yayin["ad"] in adlar:
                raise hata(f"yayın {yayin_id} ad tekrar ediyor")
            adlar.add(yayin["ad"])
            if yayin["kaynak_url"] != f"{DEGISIKLIK_DELTA_KOKU}{yayin_id}":
                raise hata(f"yayın {yayin_id} kaynak_url")
            if not _yayin_zamani_gecerli_mi(yayin["yayin_zamani"]):
                raise hata(f"yayın {yayin_id} yayin_zamani")
            if not _delta_tarihi_gecerli_mi(yayin["delta_tarihi"]):
                raise hata(f"yayın {yayin_id} delta_tarihi")
            if yayin["delta_tarihi"][:10] != yayin["yayin_zamani"][:10]:
                raise hata(f"yayın {yayin_id} delta_tarihi yayin_zamani gününe uymuyor")
            if not isinstance(yayin["yayin_turu"], str) or not YAYIN_TURU_RE.fullmatch(
                yayin["yayin_turu"]
            ):
                raise hata(f"yayın {yayin_id} yayin_turu")
            if not isinstance(yayin["sha256"], str) or not SHA256_RE.fullmatch(yayin["sha256"]):
                raise hata(f"yayın {yayin_id} sha256")
            if yayin["sha256"] in ozetler_gorulen:
                raise hata(f"yayın {yayin_id} sha256 tekrar ediyor")
            ozetler_gorulen.add(yayin["sha256"])
            if not _tamsayi_mi(yayin["boyut"]) or not 0 < yayin["boyut"] <= AZAMI_BOYUT:
                raise hata(f"yayın {yayin_id} boyut")
            for alan in ("eklenen", "cikarilan", "degisen"):
                if not _uid_listesi_mi(yayin[alan]):
                    raise hata(f"yayın {yayin_id} {alan}")
            if not _uid_listeleri_ayrik_mi(yayin):
                raise hata(f"yayın {yayin_id} uid listeleri kesişiyor")
    farklar = ozet["liste_farki"]
    if not isinstance(farklar, dict):
        raise hata("liste_farki nesne değil")
    izinli_anahtarlar = set(beklenen_anahtarlar) if beklenen_anahtarlar is not None else None
    for anahtar, fark in farklar.items():
        if izinli_anahtarlar is not None and anahtar not in izinli_anahtarlar:
            raise hata(f"liste_farki.{anahtar} bilinmeyen liste")
        if not isinstance(fark, dict) or sorted(fark) != sorted(LISTE_FARKI_ANAHTARLARI):
            raise hata(f"liste_farki.{anahtar} alanları")
        if not isinstance(fark["onceki_etiket"], str) or not ETIKET_RE.fullmatch(
            fark["onceki_etiket"]
        ):
            raise hata(f"liste_farki.{anahtar}.onceki_etiket")
        for alan in ("onceki_sha256", "sha256"):
            if not isinstance(fark[alan], str) or not SHA256_RE.fullmatch(fark[alan]):
                raise hata(f"liste_farki.{anahtar}.{alan}")
        for alan in ("onceki_publish_date", "publish_date"):
            try:
                tarih_coz(fark[alan])
            except DogrulamaHatasi as alt:
                raise hata(f"liste_farki.{anahtar}.{alan}") from alt
        for alan in ("eklenen", "cikarilan", "degisen"):
            if not _uid_listesi_mi(fark[alan]):
                raise hata(f"liste_farki.{anahtar}.{alan}")
        if not _uid_listeleri_ayrik_mi(fark):
            raise hata(f"liste_farki.{anahtar} uid listeleri kesişiyor")
        if fark["onceki_sha256"] == fark["sha256"] and (
            fark["eklenen"] or fark["cikarilan"] or fark["degisen"]
        ):
            raise hata(f"liste_farki.{anahtar}: aynı dosyada fark var")


# --------------------------------------------------------------------------- manifest


def manifest_olustur(dosyalar: dict, an: datetime) -> dict:
    return {
        "surum": MANIFEST_SURUM,
        "etiket": _etiket(an),
        "olusturuldu_at": _iso(an),
        "son_kontrol_at": _iso(an),
        "dosyalar": dosyalar,
    }


def manifest_dogrula(manifest: object, beklenen_anahtarlar=None) -> None:
    """Manifestin sözleşmeye uyduğunu denetler; uymazsa DogrulamaHatasi."""

    def hata(mesaj: str) -> DogrulamaHatasi:
        return DogrulamaHatasi(f"manifest sözleşmeye uymuyor: {mesaj}")

    if not isinstance(manifest, dict):
        raise hata("nesne değil")
    if not set(MANIFEST_ANAHTARLARI) <= set(manifest) <= set(
        MANIFEST_ANAHTARLARI + MANIFEST_ISTEGE_BAGLI
    ):
        raise hata(f"üst düzey anahtarlar {sorted(manifest)}")
    if not _tamsayi_mi(manifest["surum"]) or manifest["surum"] != MANIFEST_SURUM:
        raise hata(f"surum {manifest['surum']!r}")
    if not isinstance(manifest["etiket"], str) or not ETIKET_RE.fullmatch(manifest["etiket"]):
        raise hata(f"etiket {manifest['etiket']!r}")
    if not _iso_gecerli_mi(manifest["olusturuldu_at"]):
        raise hata(f"olusturuldu_at {manifest['olusturuldu_at']!r}")
    if not _iso_gecerli_mi(manifest["son_kontrol_at"]):
        raise hata(f"son_kontrol_at {manifest['son_kontrol_at']!r}")
    if manifest["son_kontrol_at"] < manifest["olusturuldu_at"]:
        raise hata("son_kontrol_at olusturuldu_at'tan önce")
    dosyalar = manifest["dosyalar"]
    if not isinstance(dosyalar, dict) or not dosyalar:
        raise hata("dosyalar boş veya nesne değil")
    if beklenen_anahtarlar is not None and sorted(dosyalar) != sorted(beklenen_anahtarlar):
        raise hata(f"dosyalar anahtarları {sorted(dosyalar)}")
    adlar = set()
    for anahtar, girdi in dosyalar.items():
        if not isinstance(girdi, dict) or sorted(girdi) != sorted(GIRDI_ANAHTARLARI):
            raise hata(f"{anahtar} girdisinin alanları hatalı")
        ad = girdi["ad"]
        if not isinstance(ad, str) or not ad or "/" in ad or "\\" in ad or ad.startswith("."):
            raise hata(f"{anahtar}.ad {ad!r}")
        if ad in adlar:
            raise hata(f"{anahtar}.ad tekrar ediyor")
        adlar.add(ad)
        if not isinstance(girdi["kaynak_url"], str) or not girdi["kaynak_url"].startswith(
            "https://"
        ):
            raise hata(f"{anahtar}.kaynak_url")
        if not _iso_gecerli_mi(girdi["indirildi_at"]):
            raise hata(f"{anahtar}.indirildi_at {girdi['indirildi_at']!r}")
        if not isinstance(girdi["sha256"], str) or not SHA256_RE.fullmatch(girdi["sha256"]):
            raise hata(f"{anahtar}.sha256")
        if not _tamsayi_mi(girdi["boyut"]) or not (0 < girdi["boyut"] <= AZAMI_BOYUT):
            raise hata(f"{anahtar}.boyut {girdi['boyut']!r}")
        try:
            tarih_coz(girdi["publish_date"])
        except DogrulamaHatasi as alt:
            raise hata(f"{anahtar}.publish_date: {alt}") from alt
        if not _tamsayi_mi(girdi["record_count"]) or girdi["record_count"] < 0:
            raise hata(f"{anahtar}.record_count {girdi['record_count']!r}")
        if girdi["resmi_sha256"] != girdi["sha256"]:
            raise hata(f"{anahtar}.resmi_sha256 sha256 ile aynı değil")
    if "degisiklikler" in manifest:
        isaretci = manifest["degisiklikler"]
        if not isinstance(isaretci, dict) or sorted(isaretci) != sorted(
            DEGISIKLIK_ISARETCI_ANAHTARLARI
        ):
            raise hata("degisiklikler alanları hatalı")
        if isaretci["ad"] != DEGISIKLIK_OZETI_AD or isaretci["ad"] in adlar:
            raise hata(f"degisiklikler.ad {isaretci['ad']!r}")
        if not isinstance(isaretci["sha256"], str) or not SHA256_RE.fullmatch(isaretci["sha256"]):
            raise hata("degisiklikler.sha256")
        if not _tamsayi_mi(isaretci["boyut"]) or not (
            0 < isaretci["boyut"] <= DEGISIKLIK_OZETI_AZAMI_BAYT
        ):
            raise hata(f"degisiklikler.boyut {isaretci['boyut']!r}")
        son = isaretci["son_yayin_id"]
        sayi = isaretci["yayin_sayisi"]
        if not _tamsayi_mi(sayi) or not 0 <= sayi <= 1000:
            raise hata(f"degisiklikler.yayin_sayisi {sayi!r}")
        if son is None:
            if sayi != 0:
                raise hata("degisiklikler: son_yayin_id yokken yayin_sayisi 0 değil")
        elif not _tamsayi_mi(son) or not 0 < son < 10**10 or sayi == 0:
            raise hata(f"degisiklikler.son_yayin_id {son!r}")
        adlar.add(isaretci["ad"])
    if "ab" in manifest:
        ab = manifest["ab"]
        if not isinstance(ab, dict) or sorted(ab) != sorted(AB_ANAHTARLARI):
            raise hata("ab alanları hatalı")
        if ab["ad"] != AB_DOSYA_ADI or ab["ad"] in adlar:
            raise hata(f"ab.ad {ab['ad']!r}")
        adlar.add(ab["ad"])
        if ab["kaynak_url"] != AB_RSS_URL:
            raise hata(f"ab.kaynak_url {ab['kaynak_url']!r}")
        if not _iso_gecerli_mi(ab["indirildi_at"]):
            raise hata(f"ab.indirildi_at {ab['indirildi_at']!r}")
        if not _iso_gecerli_mi(ab["son_kontrol_at"]):
            raise hata(f"ab.son_kontrol_at {ab['son_kontrol_at']!r}")
        if ab["son_kontrol_at"] < ab["indirildi_at"]:
            raise hata("ab.son_kontrol_at ab.indirildi_at'tan önce")
        if not isinstance(ab["sha256"], str) or not SHA256_RE.fullmatch(ab["sha256"]):
            raise hata("ab.sha256")
        if not _tamsayi_mi(ab["boyut"]) or not (0 < ab["boyut"] <= AZAMI_BOYUT):
            raise hata(f"ab.boyut {ab['boyut']!r}")
        if (
            not isinstance(ab["generation_date"], str)
            or len(ab["generation_date"]) > 40
            or not _delta_tarihi_gecerli_mi(ab["generation_date"])
        ):
            raise hata(f"ab.generation_date {ab['generation_date']!r}")
        rss_pub = ab["rss_pub_date"]
        if rss_pub is not None and (
            not isinstance(rss_pub, str) or not AB_RSS_PUB_DATE_RE.fullmatch(rss_pub)
        ):
            raise hata(f"ab.rss_pub_date {rss_pub!r}")
        if not _tamsayi_mi(ab["record_count"]) or ab["record_count"] <= 0:
            raise hata(f"ab.record_count {ab['record_count']!r}")


def manifest_baytlari(manifest: dict) -> bytes:
    veri = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(veri) >= MANIFEST_AZAMI_BAYT:
        raise DogrulamaHatasi(f"manifest {len(veri)} bayt; sınır {MANIFEST_AZAMI_BAYT}")
    return veri


def manifest_oku(yol: str) -> dict:
    try:
        with open(yol, "rb") as dosya:
            veri = dosya.read(MANIFEST_AZAMI_BAYT + 1)
    except OSError as hata:
        raise DogrulamaHatasi(f"manifest okunamadı ({yol}): {hata}") from hata
    if len(veri) > MANIFEST_AZAMI_BAYT:
        raise DogrulamaHatasi(f"manifest {MANIFEST_AZAMI_BAYT} bayttan büyük: {yol}")
    try:
        manifest = json.loads(veri.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as hata:
        raise DogrulamaHatasi(f"manifest geçerli UTF-8 JSON değil ({yol}): {hata}") from hata
    manifest_dogrula(manifest)
    return manifest


def degisti_mi(yeni: dict, onceki) -> bool:
    """Yeni manifestteki dosyalardan biri öncekinden farklıysa (veya önceki yoksa) True.

    Yeni manifest OFAC yayın verisi taşıyorsa (son_yayin_id dolu) ve öncekinde bu veri yoksa ya
    da en yeni yayın farklıysa da True: dosyalar aynıyken gelen yeni bir OFAC yayını ya da yayın
    verisinin ilk kez eklenmesi yeni sürüm gerektirir. Yayın verisi alınamayan (son_yayin_id
    boş) bir çalıştırma, dosyalar aynıysa yayın verisi olan önceki sürümün yerine geçmez.
    """
    if not onceki:
        return True
    yeni_son = (yeni.get("degisiklikler") or {}).get("son_yayin_id")
    if yeni_son is not None:
        eski_isaretci = onceki.get("degisiklikler")
        if eski_isaretci is None or eski_isaretci.get("son_yayin_id") != yeni_son:
            return True
    yeni_ab = yeni.get("ab")
    if yeni_ab is not None:
        eski_ab = onceki.get("ab")
        if (
            eski_ab is None
            or eski_ab.get("sha256") != yeni_ab.get("sha256")
            or eski_ab.get("ad") != yeni_ab.get("ad")
        ):
            return True
    eski_dosyalar = onceki.get("dosyalar") or {}
    yeni_dosyalar = yeni.get("dosyalar") or {}
    if sorted(eski_dosyalar) != sorted(yeni_dosyalar):
        return True
    for anahtar, girdi in yeni_dosyalar.items():
        eski = eski_dosyalar.get(anahtar)
        if not isinstance(eski, dict):
            return True
        if eski.get("sha256") != girdi.get("sha256") or eski.get("ad") != girdi.get("ad"):
            return True
    return False


def _degisiklik_notlari(ozet: dict) -> list:
    satirlar = ["", "### Değişiklikler", ""]
    akis = ozet["ofac_yayinlari"]
    if akis is None:
        satirlar.append("OFAC değişiklik akışı bu sürümde yok (alınamadı; uyarılara bakın).")
    else:
        satirlar += [
            f"OFAC'ın resmî değişiklik akışındaki en yeni {len(akis['yayinlar'])} yayının delta "
            f"dosyası (`ofac-delta-<id>.xml`) ve özeti `{DEGISIKLIK_OZETI_AD}` içindedir.",
            "",
            "| Yayın | Zaman | Tür | Eklenen | Çıkarılan | Değişen |",
            "|---|---|---|---|---|---|",
        ]
        for yayin in akis["yayinlar"][:10]:
            satirlar.append(
                f"| {yayin['yayin_id']} | {yayin['yayin_zamani'][:16]} | {yayin['yayin_turu']} "
                f"| {len(yayin['eklenen'])} | {len(yayin['cikarilan'])} | {len(yayin['degisen'])} |"
            )
        if len(akis["yayinlar"]) > 10:
            satirlar += [
                "",
                f"Tabloda en yeni 10 yayın gösterilir; {len(akis['yayinlar'])} yayının tamamı "
                f"`{DEGISIKLIK_OZETI_AD}` içindedir.",
            ]
    if ozet["liste_farki"]:
        satirlar += ["", "Önceki sürüme göre uid farkı:", ""]
        for anahtar, fark in ozet["liste_farki"].items():
            satirlar.append(
                f"- `{anahtar}` (`{fark['onceki_etiket']}` → bu sürüm): {len(fark['eklenen'])} "
                f"eklenen, {len(fark['cikarilan'])} çıkarılan, {len(fark['degisen'])} değişen"
            )
    if ozet["uyarilar"]:
        satirlar += ["", "Uyarılar:", ""]
        satirlar += [f"- {uyari}" for uyari in ozet["uyarilar"]]
    return satirlar


def notlar_olustur(manifest: dict, degisiklik_ozeti: dict | None = None) -> str:
    satirlar = [
        f"OFAC yaptırım listelerinin bayt bayt aynası — `{manifest['etiket']}` "
        f"({manifest['olusturuldu_at']}).",
        "",
        "| Liste | Dosya | Publish_Date | Record_Count | Boyut (bayt) | SHA-256 |",
        "|---|---|---|---|---|---|",
    ]
    for anahtar, girdi in manifest["dosyalar"].items():
        satirlar.append(
            f"| `{anahtar}` | `{girdi['ad']}` | {girdi['publish_date']} | {girdi['record_count']} "
            f"| {girdi['boyut']} | `{girdi['sha256']}` |"
        )
    satirlar.append("")
    for anahtar, girdi in manifest["dosyalar"].items():
        satirlar.append(
            f"- `{girdi['ad']}` kaynağı: {girdi['kaynak_url']} (indirildi {girdi['indirildi_at']})"
        )
    ab = manifest.get("ab")
    if ab is not None:
        satirlar += [
            "",
            "### Avrupa Birliği (EU FSF)",
            "",
            "| Liste | Dosya | generationDate | Kayıt | Boyut (bayt) | SHA-256 |",
            "|---|---|---|---|---|---|",
            f"| `ab` | `{ab['ad']}` | {ab['generation_date']} | {ab['record_count']} "
            f"| {ab['boyut']} | `{ab['sha256']}` |",
            "",
            f"- `{ab['ad']}` kaynağı: {ab['kaynak_url']} (indirildi {ab['indirildi_at']}, "
            f"son kontrol {ab['son_kontrol_at']})",
            "- AB verisi © European Union (Avrupa Komisyonu Yeniden Kullanım Kararı 2011/833/EU "
            "uyarınca kaynak gösterilerek yayımlanır; hukuken bağlayıcı metin yalnız AB Resmî "
            "Gazetesi'dir).",
        ]
    if degisiklik_ozeti is not None:
        satirlar += _degisiklik_notlari(degisiklik_ozeti)
    satirlar += [
        "",
        "Dosyalar OFAC'ın yayımladığı dosyaların değiştirilmemiş kopyasıdır; doğrulama için "
        "`manifest.json` içindeki `sha256`, `publish_date` ve `record_count` değerlerini kullanın.",
        "Bu depo resmî bir OFAC kaynağı değildir. Uyum kararları için OFAC Sanctions List "
        "Service'i esas alın.",
        "",
        "Byte-for-byte mirror of the official OFAC files. Not an official OFAC source; verify "
        "with OFAC for compliance decisions.",
        "",
    ]
    return "\n".join(satirlar)


def ozet_satiri(manifest: dict, degisti: bool) -> str:
    parcalar = [f"ayna: {manifest['etiket']} {'degisti' if degisti else 'ayni'}"]
    for anahtar, girdi in manifest["dosyalar"].items():
        parcalar.append(
            f"{anahtar} {girdi['ad']} publish_date={girdi['publish_date']} "
            f"record_count={girdi['record_count']} boyut={girdi['boyut']} sha256={girdi['sha256']}"
        )
    ab = manifest.get("ab")
    if ab is not None:
        parcalar.append(
            f"ab {ab['ad']} generation_date={ab['generation_date']} "
            f"record_count={ab['record_count']} boyut={ab['boyut']} sha256={ab['sha256']}"
        )
    isaretci = manifest.get("degisiklikler")
    if isaretci is not None:
        parcalar.append(
            f"degisiklikler son_yayin_id={isaretci['son_yayin_id']} "
            f"yayin_sayisi={isaretci['yayin_sayisi']}"
        )
    return " | ".join(parcalar)


def yayin_dosyalari(dizin: str) -> list:
    """Release'e konacak dosya adları; her dosya manifestteki özetine karşı denetlenir.

    Sıra: veri dosyaları, (varsa) eu-fsf.xml, degisiklikler.json ve delta dosyaları, en son
    manifest.json.
    """
    manifest = manifest_oku(os.path.join(dizin, "manifest.json"))
    beklenen: list[tuple[str, str, int]] = [
        (girdi["ad"], girdi["sha256"], girdi["boyut"]) for girdi in manifest["dosyalar"].values()
    ]
    ab = manifest.get("ab")
    if ab is not None:
        beklenen.append((ab["ad"], ab["sha256"], ab["boyut"]))
    isaretci = manifest.get("degisiklikler")
    if isaretci is not None:
        yol = os.path.join(dizin, isaretci["ad"])
        try:
            with open(yol, "rb") as dosya:
                veri = dosya.read(DEGISIKLIK_OZETI_AZAMI_BAYT + 1)
        except OSError as hata:
            raise DogrulamaHatasi(f"{isaretci['ad']} okunamadı: {hata}") from hata
        if (hashlib.sha256(veri).hexdigest(), len(veri)) != (isaretci["sha256"], isaretci["boyut"]):
            raise DogrulamaHatasi(f"{isaretci['ad']} manifestteki özetine uymuyor")
        try:
            ozet = json.loads(veri.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as hata:
            raise DogrulamaHatasi(f"{isaretci['ad']} geçerli UTF-8 JSON değil") from hata
        degisiklik_ozeti_dogrula(
            ozet,
            manifest["etiket"],
            olusturuldu_at=manifest["olusturuldu_at"],
            beklenen_anahtarlar=manifest["dosyalar"],
        )
        yayinlar = (ozet["ofac_yayinlari"] or {}).get("yayinlar") or []
        son = yayinlar[0]["yayin_id"] if yayinlar else None
        if (son, len(yayinlar)) != (isaretci["son_yayin_id"], isaretci["yayin_sayisi"]):
            raise DogrulamaHatasi(f"{isaretci['ad']} yayınları manifestteki işaretçiye uymuyor")
        beklenen.append((isaretci["ad"], isaretci["sha256"], isaretci["boyut"]))
        beklenen += [(yayin["ad"], yayin["sha256"], yayin["boyut"]) for yayin in yayinlar]
    adlar = []
    for ad, sha256, boyut in beklenen:
        if ad in adlar or ad == "manifest.json":
            raise DogrulamaHatasi(f"Release dosya adı tekrar ediyor: {ad}")
        try:
            gercek = _dosya_ozeti(os.path.join(dizin, ad))
        except OSError as hata:
            raise DogrulamaHatasi(f"{ad} okunamadı: {hata}") from hata
        if gercek != (sha256, boyut):
            raise DogrulamaHatasi(f"{ad} manifestteki özetine uymuyor")
        adlar.append(ad)
    return adlar + ["manifest.json"]


def _github_ciktisi_yaz(degerler: dict) -> None:
    yol = os.environ.get("GITHUB_OUTPUT")
    if not yol:
        return
    with open(yol, "a", encoding="utf-8") as dosya:
        for anahtar, deger in degerler.items():
            dosya.write(f"{anahtar}={deger}\n")


# --------------------------------------------------------------------------- komut satırı


class _Ayristirici(argparse.ArgumentParser):
    def error(self, message):  # argparse'ın 2 kodu doğrulama hatasıyla karışmasın
        self.print_usage(sys.stderr)
        self.exit(CIKIS_KULLANIM, f"{self.prog}: hata: {message}\n")


def _ayristirici() -> argparse.ArgumentParser:
    ayr = _Ayristirici(
        prog="ayna.py",
        description="OFAC SDN ve Non-SDN Consolidated listelerini indirir, doğrular, "
        "manifest.json üretir.",
    )
    ayr.add_argument("--cikti", help="çıktı dizini (sdn.xml, consolidated.xml, manifest.json)")
    ayr.add_argument("--onceki", help="önceki sürümün manifest.json yolu (gerileme denetimi)")
    ayr.add_argument("--notlar", help="sürüm notlarının (Markdown) yazılacağı dosya")
    ayr.add_argument(
        "--degisti-mi",
        action="store_true",
        help="indirme yapmadan --yeni ile --onceki manifestlerini karşılaştırır; "
        "'degisti' veya 'ayni' yazar",
    )
    ayr.add_argument("--yeni", help="--degisti-mi ile: yeni manifest.json yolu")
    ayr.add_argument(
        "--onceki-dizin",
        help="önceki sürümün sdn.xml ve consolidated.xml dosyalarının dizini (uid bazlı liste "
        "farkı için; dosyalar önceki manifestin özetine karşı denetlenir)",
    )
    ayr.add_argument(
        "--degisiklikler-kapali",
        action="store_true",
        help="değişiklik verisini (OFAC delta akışı, liste farkı, degisiklikler.json) üretmez; "
        "manifest bu özellikten önceki biçimde kalır",
    )
    ayr.add_argument(
        "--ab-kapali",
        action="store_true",
        help="AB FSF (eu-fsf.xml) denetim ve aynalamasını kapatır; OFAC aynası etkilenmez",
    )
    ayr.add_argument(
        "--yayin-dosyalari",
        metavar="DIZIN",
        help="indirme yapmadan DIZIN'deki manifesti ve dosyaları denetler, Release'e konacak "
        "dosya adlarını satır satır yazar",
    )
    ayr.add_argument(
        "--gerileme-denetimini-atla",
        action="store_true",
        help="önceki manifeste göre gerileme denetimini atlar (Publish_Date geriye gitmesi, "
        "aynı tarihte %%10'dan fazla düşüş). Yalnız elle doğrulanmış bir OFAC düzeltmesi ya da "
        "hatalı bir önceki sürüm için; değişiklik algılaması yine önceki manifestle yapılır.",
    )
    return ayr


def _hata_bildir(hata: AynaHatasi) -> int:
    print(f"ayna: HATA (çıkış {hata.cikis_kodu}): {hata}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        tur = "doğrulama" if hata.cikis_kodu == CIKIS_DOGRULAMA else "indirme"
        tek_satir = " ".join(str(hata).split())
        print(f"::error title=Yaptırım aynası {tur} hatası::{tek_satir}")
    return hata.cikis_kodu


def _uyari_bildir(mesaj: str) -> None:
    tek_satir = " ".join(str(mesaj).split())
    print(f"ayna: UYARI: {tek_satir}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=Yaptırım aynası::{tek_satir}")


def main(
    argv=None,
    *,
    listeler=LISTELER,
    uyku=time.sleep,
    saat=None,
    adres_denetimi=resmi_adres_mi,
    gecmis_koku: str = DEGISIKLIK_GECMIS_KOKU,
    delta_koku: str = DEGISIKLIK_DELTA_KOKU,
    ab_rss_url: str = AB_RSS_URL,
    ab_adres_denetimi=ab_adres_mi,
    ab_asgari_kayit: int = AB_ASGARI_KAYIT,
) -> int:
    # gecmis_koku, delta_koku ve ab_rss_url yalnızca testler içindir; çıktıya her zaman resmî
    # adresler yazılır.
    saat = saat or (lambda: datetime.now(timezone.utc))
    ayr = _ayristirici()
    args = ayr.parse_args(argv)

    if args.yayin_dosyalari:
        try:
            adlar = yayin_dosyalari(args.yayin_dosyalari)
        except AynaHatasi as hata:
            return _hata_bildir(hata)
        print("\n".join(adlar))
        return CIKIS_TAMAM

    if args.degisti_mi:
        if not args.yeni:
            ayr.error("--degisti-mi için --yeni gerekli")
        try:
            yeni = manifest_oku(args.yeni)
            onceki = manifest_oku(args.onceki) if args.onceki else None
        except AynaHatasi as hata:
            return _hata_bildir(hata)
        print("degisti" if degisti_mi(yeni, onceki) else "ayni")
        return CIKIS_TAMAM

    if not args.cikti:
        ayr.error("--cikti gerekli")

    gecici_dosyalar = []
    degisiklikler_acik = not args.degisiklikler_kapali
    ab_acik = not args.ab_kapali
    try:
        onceki = manifest_oku(args.onceki) if args.onceki else None
        os.makedirs(args.cikti, exist_ok=True)
        anahtarlar = [liste["anahtar"] for liste in listeler]
        resmi = {
            liste["anahtar"]: resmi_ozet_al(liste, uyku=uyku, adres_denetimi=adres_denetimi)
            for liste in listeler
        }
        gecmis = None
        gecmis_hatasi = None
        if degisiklikler_acik:
            try:
                gecmis = yayin_gecmisi_al(
                    saat(), gecmis_koku=gecmis_koku, uyku=uyku, adres_denetimi=adres_denetimi
                )
            except AynaHatasi as hata:
                # Değişiklik verisi isteğe bağlıdır: akış alınamazsa ayna yine çalışır.
                gecmis_hatasi = _kisa(f"OFAC değişiklik geçmişi alınamadı: {hata}")
                _uyari_bildir(gecmis_hatasi)

        eski_ab = (onceki or {}).get("ab")
        ab_ayni = True
        ab_kontrol_at: str | None = None
        ab_yeni_rss_pub: str | None = None
        ab_girdi: dict | None = None
        ab_gecici: str | None = None
        if ab_acik:
            try:
                ab_rss = ab_rss_al(
                    rss_url=ab_rss_url, uyku=uyku, adres_denetimi=ab_adres_denetimi
                )
                ab_kontrol_at = _iso(saat())
                rss_ayni = (
                    eski_ab is not None
                    and ab_rss["pub_date"] is not None
                    and eski_ab["rss_pub_date"] == ab_rss["pub_date"]
                    and (ab_rss["boyut"] is None or ab_rss["boyut"] == eski_ab["boyut"])
                )
                if not rss_ayni:
                    ab_part = os.path.join(args.cikti, f".{AB_DOSYA_ADI}.part")
                    gecici_dosyalar.append(ab_part)
                    ab_sha, ab_boyut = indir(
                        ab_rss["url"], ab_part, uyku=uyku, adres_denetimi=ab_adres_denetimi
                    )
                    ab_simdi = saat()
                    ab_bilgi = ab_xml_dogrula(ab_part, ab_asgari_kayit, simdi=ab_simdi)
                    ab_aday = {
                        "ad": AB_DOSYA_ADI,
                        "kaynak_url": AB_RSS_URL,
                        "indirildi_at": _iso(ab_simdi),
                        "son_kontrol_at": _iso(ab_simdi),
                        "sha256": ab_sha,
                        "boyut": ab_boyut,
                        "generation_date": ab_bilgi["generation_date"],
                        "rss_pub_date": ab_rss["pub_date"],
                        "record_count": ab_bilgi["record_count"],
                    }
                    if eski_ab is not None and not args.gerileme_denetimini_atla:
                        ab_onceki_ile_karsilastir(ab_aday, eski_ab)
                    if (
                        eski_ab is not None
                        and ab_sha == eski_ab["sha256"]
                        and ab_boyut == eski_ab["boyut"]
                    ):
                        _sil(ab_part)
                        ab_kontrol_at = _iso(ab_simdi)
                        ab_yeni_rss_pub = ab_rss["pub_date"]
                    else:
                        ab_girdi = ab_aday
                        ab_gecici = ab_part
                        ab_kontrol_at = _iso(ab_simdi)
                        ab_ayni = False
                        print(
                            f"ayna: ab {AB_DOSYA_ADI} indirildi ve doğrulandı "
                            f"({ab_boyut} bayt, {ab_bilgi['record_count']} kayıt, "
                            f"{ab_bilgi['generation_date']})",
                            file=sys.stderr,
                        )
            except AynaHatasi as hata:
                # AB FSF isteğe bağlıdır: bakım veya erişim hatası OFAC aynasını durdurmaz.
                _uyari_bildir(_kisa(f"AB FSF alınamadı: {hata}"))
                if ab_gecici:
                    _sil(ab_gecici)
                    ab_gecici = None
                ab_girdi = None
                ab_kontrol_at = None
                ab_yeni_rss_pub = None
                ab_ayni = True

        dosyalar_ayni = (
            onceki is not None
            and sorted(onceki["dosyalar"]) == sorted(anahtarlar)
            and all(
                onceki["dosyalar"][liste["anahtar"]]["sha256"] == resmi[liste["anahtar"]]["sha256"]
                and onceki["dosyalar"][liste["anahtar"]]["boyut"]
                == resmi[liste["anahtar"]]["boyut"]
                and onceki["dosyalar"][liste["anahtar"]]["ad"] == liste["ad"]
                for liste in listeler
            )
        )
        # Yeni bir OFAC yayını dosyalar aynıyken de yeni sürüm gerektirir; önceki manifestte
        # değişiklik verisi yoksa (ya da yayın listesi boşsa) ilk kez eklenir.
        yeni_yayin = gecmis is not None and (
            (onceki or {}).get("degisiklikler") or {}
        ).get("son_yayin_id") != gecmis[0]["yayin_id"]
        if dosyalar_ayni and not yeni_yayin and ab_ayni:
            return _nabiz_yaz(
                args.cikti,
                onceki,
                saat(),
                ab_kontrol_at=ab_kontrol_at,
                ab_rss_pub_date=ab_yeni_rss_pub,
            )
        dosyalar = {}
        yeni_yollar = {}
        for liste in listeler:
            gecici = os.path.join(args.cikti, f".{liste['ad']}.part")
            gecici_dosyalar.append(gecici)
            yeni_yollar[liste["anahtar"]] = gecici
            # "indirme_url" yalnızca testler içindir; manifestte her zaman resmî kaynak_url yazılır.
            url = liste.get("indirme_url", liste["kaynak_url"])
            try:
                sha256, boyut = indir(url, gecici, uyku=uyku, adres_denetimi=adres_denetimi)
            except DogrulamaHatasi as hata:
                raise DogrulamaHatasi(f"{liste['anahtar']} ({liste['ad']}): {hata}") from hata
            beklenen = resmi[liste["anahtar"]]
            if sha256 != beklenen["sha256"] or boyut != beklenen["boyut"]:
                raise DogrulamaHatasi(
                    f"{liste['anahtar']} ({liste['ad']}): indirilen dosya OFAC'ın resmî özetiyle "
                    f"uyuşmuyor (sha256 {sha256[:12]}… / {beklenen['sha256'][:12]}…, "
                    f"boyut {boyut} / {beklenen['boyut']})"
                )
            simdi = saat()
            indirildi_at = _iso(simdi)
            try:
                bilgi = dogrula_xml(
                    gecici, liste["asgari_kayit"], liste.get("azami_kayit"), simdi=simdi
                )
            except DogrulamaHatasi as hata:
                raise DogrulamaHatasi(f"{liste['anahtar']} ({liste['ad']}): {hata}") from hata
            dosyalar[liste["anahtar"]] = {
                "ad": liste["ad"],
                "kaynak_url": liste["kaynak_url"],
                "indirildi_at": indirildi_at,
                "sha256": sha256,
                "boyut": boyut,
                "publish_date": bilgi["publish_date"],
                "record_count": bilgi["record_count"],
                "resmi_sha256": beklenen["sha256"],
            }
            print(
                f"ayna: {liste['anahtar']} {liste['ad']} indirildi ve doğrulandı "
                f"({boyut} bayt, {bilgi['record_count']} kayıt, {bilgi['publish_date']})",
                file=sys.stderr,
            )
        farkli_dosyalar_denetle(dosyalar)
        if onceki is not None:
            if args.gerileme_denetimini_atla:
                _uyari_bildir(
                    "gerileme denetimi elle atlandı (--gerileme-denetimini-atla); "
                    "Publish_Date ve kayıt sayısı önceki sürümle karşılaştırılmadı"
                )
            else:
                onceki_ile_karsilastir(dosyalar, onceki)
        an = saat()
        manifest = manifest_olustur(dosyalar, an)

        degisiklik_ozeti = None
        degisiklik_verisi = None
        delta_dosyalari: list = []
        if degisiklikler_acik:
            uyarilar = [gecmis_hatasi] if gecmis_hatasi else []
            yayinlar = None
            if gecmis is not None:
                try:
                    yayinlar, delta_dosyalari = deltalari_indir(
                        gecmis,
                        args.cikti,
                        delta_koku=delta_koku,
                        uyku=uyku,
                        adres_denetimi=adres_denetimi,
                    )
                    gecici_dosyalar += [gecici for gecici, _ in delta_dosyalari]
                except AynaHatasi as hata:
                    mesaj = _kisa(f"OFAC delta dosyaları alınamadı: {hata}")
                    _uyari_bildir(mesaj)
                    uyarilar.append(mesaj)
            farklar, fark_uyarilari = liste_farklari(
                dosyalar, yeni_yollar, onceki, args.onceki_dizin
            )
            for mesaj in fark_uyarilari:
                _uyari_bildir(mesaj)
            uyarilar += fark_uyarilari
            aday_ozet = {
                "surum": DEGISIKLIK_OZETI_SURUM,
                "etiket": manifest["etiket"],
                "olusturuldu_at": manifest["olusturuldu_at"],
                "ofac_yayinlari": (
                    None
                    if yayinlar is None
                    else {"gecmis_url": DEGISIKLIK_GECMIS_KOKU, "yayinlar": yayinlar}
                ),
                "liste_farki": farklar,
                "uyarilar": uyarilar,
            }
            try:
                degisiklik_ozeti_dogrula(
                    aday_ozet,
                    manifest["etiket"],
                    olusturuldu_at=manifest["olusturuldu_at"],
                    beklenen_anahtarlar=anahtarlar,
                )
                degisiklik_verisi = degisiklik_ozeti_baytlari(aday_ozet)
            except AynaHatasi as hata:
                # Değişiklik verisi isteğe bağlıdır: özet doğrulama ya da 8 MiB sınırında
                # takılırsa uyarı verilir, delta dosyaları bırakılır ve ayna yine yayımlar.
                _uyari_bildir(_kisa(f"değişiklik özeti üretilemedi: {hata}"))
                for gecici, _ in delta_dosyalari:
                    _sil(gecici)
                delta_dosyalari = []
                degisiklik_ozeti = None
                degisiklik_verisi = None
            else:
                degisiklik_ozeti = aday_ozet
                manifest["degisiklikler"] = {
                    "ad": DEGISIKLIK_OZETI_AD,
                    "sha256": hashlib.sha256(degisiklik_verisi).hexdigest(),
                    "boyut": len(degisiklik_verisi),
                    "son_yayin_id": yayinlar[0]["yayin_id"] if yayinlar else None,
                    "yayin_sayisi": len(yayinlar or []),
                }

        if ab_acik:
            if ab_girdi is not None and ab_gecici is not None:
                manifest["ab"] = ab_girdi
            elif eski_ab is not None and args.onceki_dizin:
                # AB değişmedi ya da bu çalıştırmada FSF bakımda: önceki sürümün doğrulanmış
                # eu-fsf.xml dosyasını taşı ki yeni OFAC sürümü AB kopyasını kaybetmesin.
                eski_ab_yol = os.path.join(args.onceki_dizin, eski_ab["ad"])
                if os.path.isfile(eski_ab_yol):
                    try:
                        if _dosya_ozeti(eski_ab_yol) == (eski_ab["sha256"], eski_ab["boyut"]):
                            ab_gecici = os.path.join(args.cikti, f".{AB_DOSYA_ADI}.part")
                            gecici_dosyalar.append(ab_gecici)
                            shutil.copyfile(eski_ab_yol, ab_gecici)
                            tasinan = dict(eski_ab)
                            if ab_kontrol_at is not None:
                                tasinan["son_kontrol_at"] = ab_kontrol_at
                            if ab_yeni_rss_pub is not None:
                                tasinan["rss_pub_date"] = ab_yeni_rss_pub
                            manifest["ab"] = tasinan
                        else:
                            _uyari_bildir(
                                f"önceki {eski_ab['ad']} önceki manifestin özetine uymuyor; "
                                "yeni sürüme AB dosyası taşınmadı"
                            )
                    except OSError as hata:
                        _uyari_bildir(_kisa(f"önceki AB dosyası taşınamadı: {hata}"))
                else:
                    _uyari_bildir(
                        f"önceki sürümün {eski_ab['ad']} dosyası yok; yeni sürüme AB taşınmadı"
                    )

        manifest_dogrula(manifest, anahtarlar)
        manifest_verisi = manifest_baytlari(manifest)

        degisti = degisti_mi(manifest, onceki)
        if not degisti and onceki is not None:
            # Dosyalar ve OFAC yayın verisi önceki sürümle aynı (ör. yayın verisi bu kez
            # alınamadı): yeni sürüm yerine nabız; tazelik ölçütü yine yenilenir.
            return _nabiz_yaz(
                args.cikti,
                onceki,
                saat(),
                ab_kontrol_at=ab_kontrol_at,
                ab_rss_pub_date=ab_yeni_rss_pub,
            )

        # Bütün denetimler geçti: dosyaları son adlarına taşı, manifesti en son yaz.
        for liste in listeler:
            os.replace(yeni_yollar[liste["anahtar"]], os.path.join(args.cikti, liste["ad"]))
        if ab_gecici is not None and "ab" in manifest:
            os.replace(ab_gecici, os.path.join(args.cikti, manifest["ab"]["ad"]))
        for gecici, ad in delta_dosyalari:
            os.replace(gecici, os.path.join(args.cikti, ad))
        if degisiklik_verisi is not None:
            _atomik_yaz(os.path.join(args.cikti, DEGISIKLIK_OZETI_AD), degisiklik_verisi)
        _atomik_yaz(os.path.join(args.cikti, "manifest.json"), manifest_verisi)

        if args.notlar:
            _atomik_yaz(args.notlar, notlar_olustur(manifest, degisiklik_ozeti).encode("utf-8"))
        _github_ciktisi_yaz(
            {"etiket": manifest["etiket"], "degisti": "true" if degisti else "false", "nabiz": "false"}
        )
        print(ozet_satiri(manifest, degisti))
        return CIKIS_TAMAM
    except AynaHatasi as hata:
        return _hata_bildir(hata)
    finally:
        for gecici in gecici_dosyalar:
            _sil(gecici)


def _nabiz_yaz(
    cikti: str,
    onceki: dict,
    an: datetime,
    *,
    ab_kontrol_at: str | None = None,
    ab_rss_pub_date: str | None = None,
) -> int:
    """Nabız: önceki manifest yalnız son_kontrol_at (ve AB doğrulandıysa ab.son_kontrol_at)
    yenilenerek yazılır; iş akışı onu son sürüme yükler."""
    manifest = dict(onceki, son_kontrol_at=_iso(an))
    if "ab" in manifest and ab_kontrol_at is not None:
        ab = dict(manifest["ab"], son_kontrol_at=ab_kontrol_at)
        if ab_rss_pub_date is not None:
            ab["rss_pub_date"] = ab_rss_pub_date
        manifest["ab"] = ab
    manifest_dogrula(manifest)
    _atomik_yaz(os.path.join(cikti, "manifest.json"), manifest_baytlari(manifest))
    _github_ciktisi_yaz({"etiket": manifest["etiket"], "degisti": "false", "nabiz": "true"})
    print(ozet_satiri(manifest, False) + " | nabız")
    return CIKIS_TAMAM


if __name__ == "__main__":
    sys.exit(main())
