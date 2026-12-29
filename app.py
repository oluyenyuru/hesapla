"""
Kamu Alımları Fiyat Analiz Aracı (düzeltilmiş sürüm)

Doğrulama için test değerleri (20.03.2024 -> Kasım 2026 başı):
  Yİ-ÜFE  Mart 2024 = 3252.79      Ekim 2026 = 5998.51
  TÜFE    (2025=100) Mart 2024 = 67.210681   Ekim 2026 = 140.77
  USD satış 20.03.2024 = 32.3876   EUR satış 20.03.2024 = 35.1452
Bu değerler çıkmıyorsa seri kodlarını veya EVDS tarih etiketlemesini kontrol edin.
"""

import os
import ssl
import statistics
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import requests
import streamlit as st
from requests.adapters import HTTPAdapter

TR_TZ = ZoneInfo("Europe/Istanbul")


def today_tr():
    """Sunucu saat diliminden bağımsız olarak İstanbul saatine göre bugün."""
    return datetime.now(TR_TZ).date()


# -------------------------------------------------
# SAYFA AYARLARI
# -------------------------------------------------
st.set_page_config(
    page_title="Kamu Alımları Fiyat Analiz Aracı",
    page_icon="⚖️",
    layout="wide",
)

# -------------------------------------------------
# EVDS (TCMB) AYARLARI
# -------------------------------------------------
# API anahtarı ve seri kodları koda yazılmak zorunda değildir. Sırayla aranır:
#   1) .streamlit/secrets.toml
#   2) Ortam değişkeni
#   3) Ekrandaki giriş kutuları
EVDS_BASE = "https://evds3.tcmb.gov.tr/igmevdsms-dis/"

# TÜFE: TÜİK baz yılını 2025=100'e taşıdı. Eski TP.FG.J0 (2003=100) serisi
# Ocak 2026'da sona erdi. Yeni seri TP.TUKFIY2025.GENEL, 2005'ten bugüne tek ve
# tutarlı seri sunar; geçmiş ve güncel endeks bu nedenle aynı bazdadır.
# Yine de araç, seri güncel değilse eski veriyle hesap yapmaz, durur.
DEFAULT_SERIES = {
    "TUFE": "TP.TUKFIY2025.GENEL",
    "YIUFE": "TP.YURTICIUFE.BE36",  # eski kod TP.TUFE1YI.T1 EVDS'te artık 400 veriyor
    "USD": "TP.DK.USD.S.YTL",  # TCMB döviz SATIŞ
    "EUR": "TP.DK.EUR.S.YTL",  # TCMB döviz SATIŞ
}


def get_setting(name, default=""):
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except Exception:
        pass
    return os.environ.get(name, default)


class LegacySSLAdapter(HTTPAdapter):
    """TCMB sunucusu eski SSL ayarı gerektirebilir."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        try:
            ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        except ssl.SSLError:
            pass
        ctx.options |= 0x4  # OP_LEGACY_SERVER_CONNECT
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def evds_request(api_key, series, start, end, frequency=None):
    """EVDS v3'ten seriyi çeker, DataFrame döndürür."""
    url = (
        f"{EVDS_BASE}series={series}"
        f"&startDate={start.strftime('%d-%m-%Y')}"
        f"&endDate={end.strftime('%d-%m-%Y')}"
        "&type=json"
    )
    if frequency:
        url += f"&frequency={frequency}"
    session = requests.Session()
    session.mount("https://", LegacySSLAdapter())
    res = session.get(
        url,
        headers={"key": api_key, "Accept": "application/json"},
        timeout=20,
    )
    ctype = res.headers.get("Content-Type", "")
    if res.status_code != 200 or "json" not in ctype.lower():
        snippet = res.text[:150].replace("\n", " ")
        raise RuntimeError(
            f"EVDS beklenmeyen yanıt verdi [seri: {series}] (HTTP {res.status_code}, "
            f"{ctype or 'içerik türü yok'}): {snippet} | istek: {url}"
        )
    data = res.json()
    items = data.get("items", []) if isinstance(data, dict) else data
    return pd.DataFrame(items)


def evds_get_json(api_key, path):
    """EVDS'in meta veri uçları (datagroups, serieList) için ham JSON döndürür."""
    session = requests.Session()
    session.mount("https://", LegacySSLAdapter())
    url = EVDS_BASE + path
    res = session.get(url, headers={"key": api_key, "Accept": "application/json"}, timeout=20)
    ctype = res.headers.get("Content-Type", "")
    if res.status_code != 200 or "json" not in ctype.lower():
        raise RuntimeError(f"HTTP {res.status_code}: {res.text[:150]} | istek: {url}")
    data = res.json()
    return data.get("items", data) if isinstance(data, dict) else data


def _tr_lower(t):
    return str(t).translate({ord("İ"): "i", ord("I"): "ı"}).lower()


# TÜİK'in yayımladığı, değişmeyen Yİ-ÜFE (2003=100) değerleri. Yedek seri aramasında
# bir serinin gerçekten genel Yİ-ÜFE olduğunu doğrulamak için kullanılır.
YIUFE_ANCHORS = {"2024-03": 3252.79, "2025-12": 4783.04}


def _anchors_ok(mp):
    return all(k in mp and abs(mp[k] / v - 1) < 0.001 for k, v in YIUFE_ANCHORS.items())


def _ci(d, key, default=""):
    """Büyük/küçük harf duyarsız sözlük erişimi (EVDS alan adı biçimi değişebilir)."""
    if not isinstance(d, dict):
        return default
    for k, v in d.items():
        if str(k).lower() == key.lower():
            return v
    return default


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def discover_yiufe_candidates(api_key):
    """EVDS meta verisinden (datagroups, serieList: resmî EVDS Web Servis Kılavuzu)
    'Üretici Fiyat' veri gruplarındaki serileri listeler. 'Yurt İçi' grupları öne alınır;
    Yurt Dışı grupları hariç tutulur. Seçim ayrıca resmî değer doğrulamasından geçer."""
    groups = evds_get_json(api_key, "datagroups/mode=0&type=json")
    wanted = []
    for g in groups:
        name = _tr_lower(_ci(g, "DATAGROUP_NAME"))
        if "üretici" in name and "dışı" not in name:
            wanted.append((0 if "yurt içi" in name else 1, _ci(g, "DATAGROUP_CODE"), name))
    wanted.sort()
    cands = []
    for _, code, _name in wanted:
        try:
            rows = evds_get_json(api_key, f"serieList/type=json&code={code}")
        except Exception:  # noqa: BLE001
            continue
        for sr in rows:
            cands.append(
                {
                    "Veri grubu": code,
                    "Seri kodu": _ci(sr, "SERIE_CODE"),
                    "Seri adı": _ci(sr, "SERIE_NAME"),
                    "Frekans": _ci(sr, "FREQUENCY_STR"),
                    "Bitiş": _ci(sr, "END_DATE"),
                }
            )
        if len(cands) > 800:
            break
    return cands


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def find_yiufe_series(api_key):
    """Aday serilerden, TÜİK'in bilinen resmî değerleriyle (YIUFE_ANCHORS) birebir
    örtüşeni bulur. Ad benzerliğine güvenilmez; yalnızca değer doğrulaması geçerlidir.
    (kod, ad) döndürür, bulunamazsa istisna fırlatır."""
    cands = discover_yiufe_candidates(api_key)
    names = {c["Seri kodu"]: c.get("Seri adı", "") for c in cands if c.get("Seri kodu")}
    codes = list(names)
    start = date(2024, 1, 1)
    for i in range(0, len(codes), 20):
        batch = codes[i : i + 20]
        try:
            df = evds_request(api_key, "-".join(batch), start, today_tr(), frequency=5)
            frames = [(c, df) for c in batch]
        except Exception:  # noqa: BLE001
            frames = []
            for c in batch:
                try:
                    frames.append((c, evds_request(api_key, c, start, today_tr(), frequency=5)))
                except Exception:  # noqa: BLE001
                    pass
        for c, d in frames:
            if _anchors_ok(_monthly_dict(d, c)):
                return c, names[c]
    raise RuntimeError(
        f"EVDS'te resmî değerlerle örtüşen genel Yİ-ÜFE serisi bulunamadı ({len(codes)} aday tarandı)"
    )


def _monthly_dict(df, series):
    col = series.replace(".", "_")
    out = {}
    if df.empty or col not in df:
        return out
    for _, row in df.iterrows():
        val = row.get(col)
        if val is None or val == "" or pd.isna(val):
            continue
        y, m = str(row["Tarih"]).split("-")[:2]
        out[f"{int(y)}-{int(m):02d}"] = float(val)
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_monthly_index(api_key, series, start_year):
    """{'2026-03': 1234.5, ...} biçiminde aylık endeks sözlüğü.
    Önce aylık frekans parametresiyle, olmazsa parametresiz (serinin kendi
    frekansıyla) denenir; ayrıca başlangıç bir yıl ileri alınarak yeniden
    denenir. Hepsi başarısız olursa tüm denemelerin hata özeti fırlatılır."""
    errors = []
    for sy in (start_year, start_year + 1):  # ikincisi de alım yılını kapsar
        for freq in (5, None):
            try:
                df = evds_request(api_key, series, date(sy, 1, 1), today_tr(), frequency=freq)
                out = _monthly_dict(df, series)
                if out:
                    return out
                errors.append(f"başlangıç {sy}, frekans {freq}: boş veri")
            except Exception as e:  # noqa: BLE001
                errors.append(f"başlangıç {sy}, frekans {freq}: {e}")
    raise RuntimeError(" || ".join(errors))


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def fetch_fx_monthly(api_key, series, start, end):
    """Aylık ortalama kur (yalnızca zaman çizgisi grafiği için)."""
    df = evds_request(api_key, series, start, end, frequency=5)
    return _monthly_dict(df, series)


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_fx(api_key, target_date, usd_series, eur_series):
    """Hedef tarihte veya ondan önceki son iş gününde USD ve EUR kuru.
    Hafta sonu / tatil için 10 gün geriye bakılır. Dönen sözlükte 'USD', 'EUR'
    ve kullanılan kur tarihleri ('USD_date', 'EUR_date') ile hata mesajları
    ('errors') bulunur."""
    start = target_date - timedelta(days=10)
    result = {"errors": []}
    for name, series in (("USD", usd_series), ("EUR", eur_series)):
        try:
            df = evds_request(api_key, series, start, target_date)
            col = series.replace(".", "_")
            if df.empty or col not in df:
                result["errors"].append(f"{name}: veri dönmedi")
                continue
            df = df[df[col].notna() & (df[col] != "")]
            if df.empty:
                result["errors"].append(f"{name}: veri dönmedi")
                continue
            last = df.iloc[-1]
            result[name] = float(last[col])
            result[name + "_date"] = str(last["Tarih"])
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"{name}: {e}")
    return result


def parse_evds_date(s):
    try:
        return datetime.strptime(s, "%d-%m-%Y").date()
    except (ValueError, TypeError):
        return None


def lookup_index(index_map, d):
    """(kullanılan_ay, değer, tam_eşleşme_mi)."""
    ym = d.strftime("%Y-%m")
    if ym in index_map:
        return ym, index_map[ym], True
    earlier = sorted(k for k in index_map if k <= ym)
    if earlier:
        return earlier[-1], index_map[earlier[-1]], False
    return None, None, False


def resolve_index(index_map, d, manual, label):
    """(değer, kullanılan_ay). Seri güncel değilse eski veriyle devam ETMEZ.
    - Geçmiş tarih için ilgili ayın endeksi şarttır.
    - İçinde bulunulan ay için, TÜİK açıklaması bekleniyorsa en fazla
      1 ay (ayın 1-2'sinde 2 ay) geriye gidilir."""
    if manual > 0:
        return manual, "elle girildi"
    if not index_map:
        return None, None
    ym, val, exact = lookup_index(index_map, d)
    if val is None:
        st.error(f"{label}: {d.strftime('%m/%Y')} veya öncesine ait endeks bulunamadı.")
        return None, None
    lag = (d.year - int(ym[:4])) * 12 + (d.month - int(ym[5:7]))
    now = today_tr()
    is_current_month = (d.year, d.month) == (now.year, now.month)
    # TÜİK endeksleri ayın 3'ünde açıklar; EVDS'e yansıması birkaç gün sürebilir.
    max_lag = (2 if now.day <= 5 else 1) if is_current_month else 0
    if lag > max_lag:
        st.error(
            f"❌ {label}: seride {d.strftime('%m/%Y')} için veri yok; son veri {ym} "
            f"({lag} ay geride). Seri güncel değil veya yanlış seri kodu girilmiş "
            "olabilir. Eski veriyle hesap yapılmadı."
        )
        return None, None
    if lag > 0:
        st.info(
            f"ℹ️ {label}: {d.strftime('%m/%Y')} endeksi henüz yayımlanmadı; "
            f"son yayımlanan ay ({ym}) kullanıldı."
        )
    return val, ym


def pct(new, old):
    return (new / old - 1) * 100 if old else 0.0


def to_net(price, status, rate):
    """Fiyatı KDV hariç esasa çevirir."""
    return price / (1 + rate / 100) if status == "KDV dahil" else price


def classify(offer, mid, upper, vhigh_margin):
    if offer <= mid:
        return "UYGUN"
    if offer <= upper:
        return "SINIRDA UYGUN"
    if offer <= upper * (1 + vhigh_margin / 100):
        return "YÜKSEK"
    return "ÇOK YÜKSEK"


CLASS_STYLE = {
    "UYGUN": ("#16a34a", "✅"),
    "SINIRDA UYGUN": ("#d97706", "⚠️"),
    "YÜKSEK": ("#dc2626", "🚨"),
    "ÇOK YÜKSEK": ("#991b1b", "🚨"),
}
CLASS_TEXT = {
    "UYGUN": "Teklif, referans fiyat aralığının orta değerine eşit veya altındadır.",
    "SINIRDA UYGUN": "Teklif, referans aralığının üst bölümünde (orta değer ile üst sınır arasında).",
    "YÜKSEK": "Teklif, referans aralığının üst sınırını aşıyor. Maliyet veya piyasa gerekçesi aranmalıdır.",
    "ÇOK YÜKSEK": "Teklif, referans aralığının üst sınırının çok üzerinde. Gerekçelendirilmeli veya yeniden değerlendirilmelidir.",
}

# -------------------------------------------------
# BAŞLIK
# -------------------------------------------------
st.title("⚖️ Kamu Alımları Fiyat Analiz Aracı")
st.caption(
    "TCMB EVDS verileriyle kur ve enflasyon bazlı **yaklaşık** fiyat kontrolü. "
    "Ekonomik göstergelere dayalı referans aralığıdır; piyasa fiyatı kanıtı veya "
    "hukuki uygunluk kararı değildir."
)

# -------------------------------------------------
# API ANAHTARI VE SERİ KODLARI
# -------------------------------------------------
api_key = get_setting("EVDS_API_KEY")
if not api_key:
    with st.expander("🔑 EVDS API Anahtarı (Secrets'ta bulunamadı)", expanded=True):
        api_key = st.text_input("EVDS API Anahtarı", type="password")

series_tufe = get_setting("EVDS_SERIES_TUFE", DEFAULT_SERIES["TUFE"])
series_yiufe = get_setting("EVDS_SERIES_YIUFE", DEFAULT_SERIES["YIUFE"])
series_usd = get_setting("EVDS_SERIES_USD", DEFAULT_SERIES["USD"])
series_eur = get_setting("EVDS_SERIES_EUR", DEFAULT_SERIES["EUR"])

with st.expander("🔧 Sınıflandırma eşikleri"):
    th1, th2 = st.columns(2)
    with th1:
        vhigh_margin = st.number_input(
            "ÇOK YÜKSEK eşiği: üst sınırın % kaç üzeri?",
            min_value=0.0,
            value=25.0,
            step=1.0,
            help="Kurum uygulamasına veya mevzuata göre belirleyin.",
        )
    with th2:
        low_margin = st.number_input(
            "Aşırı düşük teklif uyarısı: alt sınırın % kaç altı?",
            min_value=0.0,
            value=30.0,
            step=1.0,
        )

# -------------------------------------------------
# GİRDİLER
# -------------------------------------------------
st.divider()
col1, col2 = st.columns(2)
with col1:
    st.subheader("📝 Geçmiş Alım Bilgileri")
    initial_date = st.date_input(
        "Son Alım Tarihi", value=date(2024, 3, 20), format="DD/MM/YYYY"
    )
    initial_price = st.number_input(
        "Son Alım Birim Fiyatı (₺)", min_value=0.0, value=1120.0, step=1.0
    )
    initial_vat = st.selectbox("Geçmiş fiyat KDV durumu", ["KDV hariç", "KDV dahil"], key="v1")
with col2:
    st.subheader("📅 Güncel Teklif Bilgileri")
    tender_date = st.date_input(
        "İhale / Güncelleme Tarihi", value=today_tr(), format="DD/MM/YYYY"
    )
    new_offer_price = st.number_input(
        "Firma Teklif Birim Fiyatı (₺)", min_value=0.0, value=2400.0, step=1.0
    )
    offer_vat = st.selectbox("Teklif KDV durumu", ["KDV hariç", "KDV dahil"], key="v2")

vat_rate = st.number_input(
    "KDV oranı (%) (yalnızca 'KDV dahil' seçiliyse kullanılır)",
    min_value=0.0,
    value=20.0,
    step=1.0,
)

if tender_date < initial_date:
    st.error("İhale tarihi son alım tarihinden önce olamaz.")
    st.stop()
if initial_price <= 0:
    st.error("Son alım birim fiyatı sıfırdan büyük olmalıdır.")
    st.stop()
if new_offer_price <= 0:
    st.error("Firma teklif fiyatı sıfırdan büyük olmalıdır.")
    st.stop()

# Her iki fiyatı KDV hariç esasa getir
initial_net = to_net(initial_price, initial_vat, vat_rate)
offer_net = to_net(new_offer_price, offer_vat, vat_rate)
if initial_vat == "KDV dahil" or offer_vat == "KDV dahil":
    st.info(
        f"KDV esası: karşılaştırma KDV hariç yapıldı (oran %{vat_rate:g}). "
        f"Geçmiş fiyat: {initial_net:,.2f} ₺, teklif: {offer_net:,.2f} ₺ (KDV hariç)."
    )

with st.expander("🩺 EVDS bağlantı tanılama"):
    st.caption("Veri alınamıyorsa her seri için ham EVDS yanıtını gösterir (API anahtarı gösterilmez).")
    if st.button("Serileri test et"):
        if not api_key:
            st.warning("API anahtarı yok.")
        else:
            for nm, sr in (("TÜFE", series_tufe), ("Yİ-ÜFE", series_yiufe), ("USD", series_usd), ("EUR", series_eur)):
                try:
                    d = evds_request(api_key, sr, today_tr() - timedelta(days=120), today_tr())
                    st.success(f"{nm} [{sr}]: {len(d)} satır, son: {d.iloc[-1].to_dict() if len(d) else '-'}")
                except Exception as e:  # noqa: BLE001
                    st.error(f"{nm} [{sr}]: {e}")
    if st.button("Yİ-ÜFE kodunun EVDS kaydını sorgula"):
        if not api_key:
            st.warning("API anahtarı yok.")
        else:
            try:
                st.json(evds_get_json(api_key, f"serieList/type=json&code={series_yiufe}"))
            except Exception as e:  # noqa: BLE001
                st.error(f"serieList sorgusu başarısız: {e}")
    if st.button("Yİ-ÜFE serilerini EVDS'te ara"):
        if not api_key:
            st.warning("API anahtarı yok.")
        else:
            try:
                cands = discover_yiufe_candidates(api_key)
                if cands:
                    st.dataframe(pd.DataFrame(cands), hide_index=True)
                else:
                    st.warning("EVDS veri gruplarında 'Üretici Fiyat' adlı grup bulunamadı.")
            except Exception as e:  # noqa: BLE001
                st.error(f"Arama başarısız: {e}")

# -------------------------------------------------
# VERİ ÇEKME (EVDS)
# -------------------------------------------------
tufe_map, yiufe_map, fx_old, fx_new = {}, {}, None, None
idx_start_year = max(initial_date.year - 1, 2003)
errors = []

if api_key:
    with st.spinner("EVDS verileri çekiliyor..."):
        try:
            tufe_map = fetch_monthly_index(api_key, series_tufe, idx_start_year)
        except Exception as e:  # noqa: BLE001
            errors.append(f"TÜFE verisi alınamadı: {e}")
        try:
            yiufe_map = fetch_monthly_index(api_key, series_yiufe, idx_start_year)
        except Exception as e:  # noqa: BLE001
            # Yapılandırılmış kod çalışmıyor: EVDS'te resmî değerlerle örtüşen seriyi ara.
            try:
                code_found, name_found = find_yiufe_series(api_key)
                yiufe_map = fetch_monthly_index(api_key, code_found, idx_start_year)
                st.info(
                    f"ℹ️ Yİ-ÜFE için tanımlı kod ({series_yiufe}) çalışmadı; EVDS'te TÜİK'in "
                    f"resmî değerleriyle (Mart 2024 ve Aralık 2025) birebir örtüşen seri bulundu: "
                    f"{code_found} ({name_found}). Kalıcı çözüm için bu kodu "
                    "EVDS_SERIES_YIUFE olarak tanımlayın."
                )
            except Exception as e2:  # noqa: BLE001
                errors.append(f"Yİ-ÜFE verisi alınamadı: {e} || yedek arama: {e2}")
        try:
            fx_old = fetch_fx(api_key, initial_date, series_usd, series_eur)
            fx_new = fetch_fx(api_key, tender_date, series_usd, series_eur)
            for f in (fx_old, fx_new):
                for m in f.get("errors", []):
                    errors.append(f"Kur verisi: {m}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"Kur verisi alınamadı: {e}")
else:
    errors.append("EVDS API anahtarı girilmedi; veri çekilemiyor.")

for msg in errors:
    st.warning("⚠️ " + msg)

# Tüm veriler EVDS'den otomatik alınır; elle giriş yoktur.
man_tufe_old = man_tufe_new = man_yiufe_old = man_yiufe_new = 0.0
man_usd_old = man_usd_new = man_eur_old = man_eur_new = 0.0
allow_partial = False


def fx_value(fx, key, manual):
    if manual > 0:
        return manual
    return fx.get(key) if fx else None


# -------------------------------------------------
# GÖSTERGELERİN HAZIRLANMASI
# -------------------------------------------------
indicators = {}  # ad -> dict(old, new, old_lbl, new_lbl)
missing = []

v_old, l_old = resolve_index(yiufe_map, initial_date, man_yiufe_old, "Yİ-ÜFE (geçmiş)")
v_new, l_new = resolve_index(yiufe_map, tender_date, man_yiufe_new, "Yİ-ÜFE (güncel)")
if None in (v_old, v_new):
    missing.append("Yİ-ÜFE")
else:
    indicators["Yİ-ÜFE"] = dict(old=v_old, new=v_new, old_lbl=l_old, new_lbl=l_new)

v_old, l_old = resolve_index(tufe_map, initial_date, man_tufe_old, "TÜFE (geçmiş)")
v_new, l_new = resolve_index(tufe_map, tender_date, man_tufe_new, "TÜFE (güncel)")
if None in (v_old, v_new):
    missing.append("TÜFE")
else:
    indicators["TÜFE"] = dict(old=v_old, new=v_new, old_lbl=l_old, new_lbl=l_new)

for cur, m_old, m_new in (("USD", man_usd_old, man_usd_new), ("EUR", man_eur_old, man_eur_new)):
    o = fx_value(fx_old, cur, m_old)
    n = fx_value(fx_new, cur, m_new)
    if None in (o, n):
        missing.append(f"{cur}/TL")
    else:
        o_lbl = "elle girildi" if m_old > 0 else (fx_old or {}).get(cur + "_date", "")
        n_lbl = "elle girildi" if m_new > 0 else (fx_new or {}).get(cur + "_date", "")
        indicators[f"{cur}/TL"] = dict(old=o, new=n, old_lbl=o_lbl, new_lbl=n_lbl)

if not indicators:
    st.error("Hiçbir gösterge doğrulanamadı. EVDS API anahtarını ve bağlantıyı kontrol edin.")
    st.stop()
if missing:
    st.error(
        "Doğrulanamayan gösterge(ler): **" + ", ".join(missing) + "**. "
        "Eksik veriyle kesin sonuç gösterilmez. EVDS bağlantısını ve seri "
        "kodlarını kontrol edin."
    )
    st.stop()

# Kur tarihi şeffaflığı
fx_rows = []
for cur in ("USD", "EUR"):
    for lbl, d_target, fx in (("Geçmiş", initial_date, fx_old), ("Güncel", tender_date, fx_new)):
        if fx and cur in fx:
            used = fx.get(cur + "_date", "")
            used_d = parse_evds_date(used)
            gap = (d_target - used_d).days if used_d else None
            fx_rows.append(
                {
                    "Kur": f"{cur}/TL ({lbl})",
                    "Hedef tarih": d_target.strftime("%d.%m.%Y"),
                    "EVDS'ten gelen kur tarihi": used,
                    "Değer": f"{fx[cur]:.4f}",
                    "Gün farkı": gap,
                }
            )

# -------------------------------------------------
# GÖSTERGE KARTLARI
# -------------------------------------------------
st.divider()
st.subheader("📈 Ekonomik Göstergeler (TCMB EVDS / TÜİK)")
cols = st.columns(len(indicators))
for c, (name, v) in zip(cols, indicators.items()):
    fmt = ".4f" if "TL" in name else (".6f" if name == "TÜFE" else ".2f")
    c.metric(
        name,
        f"{v['new']:{fmt}}",
        delta=f"{pct(v['new'], v['old']):+.2f}% (geçmiş: {v['old']:{fmt}})",
        delta_color="off",
    )
    c.caption(f"Geçmiş: {v['old_lbl']} → Güncel: {v['new_lbl']}")

if fx_rows:
    with st.expander("🔎 Kur tarihi kontrolü (hedef tarih ↔ EVDS tarihi)"):
        st.dataframe(pd.DataFrame(fx_rows), hide_index=True)
        st.caption(
            "EVDS günlük kurları, 15:30'da açıklanan kuru ertesi güne yazabilir. "
            "Hedef tarih ile gelen tarih arasında beklenmeyen fark varsa kuru "
            "tcmb.gov.tr/kurlar arşivinden doğrulayın."
        )

# -------------------------------------------------
# HESAPLAMA
# -------------------------------------------------
prices = {name: initial_net * (v["new"] / v["old"]) for name, v in indicators.items()}
alt = min(prices.values())
ust = max(prices.values())
orta = statistics.median(prices.values())

firma_artis = pct(offer_net, initial_net)
karar = classify(offer_net, orta, ust, vhigh_margin)
renk, ikon = CLASS_STYLE[karar]

# -------------------------------------------------
# SONUÇ KARTLARI
# -------------------------------------------------
st.divider()
st.subheader("🎯 Fiyat Kontrol Sonucu")
m1, m2, m3, m4 = st.columns(4)
m1.metric("Firma Artış Oranı", f"%{firma_artis:.2f}")
m2.metric("Referans Alt Sınır", f"{alt:,.2f} ₺")
m3.metric("Referans Orta Değer (medyan)", f"{orta:,.2f} ₺")
m4.metric("Referans Üst Sınır", f"{ust:,.2f} ₺")

n1, n2 = st.columns(2)
n1.metric("Firma Teklifi (KDV hariç)", f"{offer_net:,.2f} ₺")
n2.metric(
    "Teklifin üst sınırdan farkı",
    f"{offer_net - ust:+,.2f} ₺",
    delta=f"{pct(offer_net, ust):+.2f}%",
    delta_color="off",
)

usd_ind = indicators.get("USD/TL")
if usd_ind:
    d1, d2 = st.columns(2)
    d1.metric("Son alım fiyatı (USD)", f"{initial_net / usd_ind['old']:,.2f} $")
    d2.metric(
        "Firma teklifi (USD)",
        f"{offer_net / usd_ind['new']:,.2f} $",
        delta=f"{pct(offer_net / usd_ind['new'], initial_net / usd_ind['old']):+.2f}%",
        delta_color="off",
    )

st.markdown(
    f"""
<div style="border-left:8px solid {renk};background:{renk}1f;
padding:18px 22px;border-radius:10px;margin:14px 0;">
  <div style="font-size:1.7rem;font-weight:700;color:{renk};">{ikon} {karar}</div>
  <div style="font-size:1.1rem;margin-top:6px;">
    Medyana göre: <b>{offer_net - orta:+,.2f} ₺</b> ({pct(offer_net, orta):+.2f}%) ·
    Üst sınıra göre: <b>{offer_net - ust:+,.2f} ₺</b> ({pct(offer_net, ust):+.2f}%)
  </div>
  <div style="opacity:.85;margin-top:4px;">{CLASS_TEXT[karar]}</div>
</div>
""",
    unsafe_allow_html=True,
)
if offer_net < alt * (1 - low_margin / 100):
    st.warning(
        f"⚠️ Teklif, referans alt sınırın %{low_margin:g}'inden fazla altında "
        "(aşırı düşük teklif riski). Ürün/marka/model eşdeğerliği ve maliyet "
        "açıklaması kontrol edilmelidir."
    )
st.caption(
    "Bu sınıflandırma bir fiyat analizidir, hukuki uygunluk kararı değildir. "
    "Göstergeler her ürün için eşit ağırlıkta anlamlı değildir: USD/EUR ithal "
    "ürünlerde, Yİ-ÜFE üretici maliyetlerinde, TÜFE tüketici fiyatlarında daha "
    "anlamlıdır. Ürün özellikleri, marka/model ve teslim koşullarının aynılığı "
    "ayrıca doğrulanmalıdır."
)

# -------------------------------------------------
# KARŞILAŞTIRMA TABLOSU
# -------------------------------------------------
table_rows = []
for name, v in indicators.items():
    upd = prices[name]
    table_rows.append(
        {
            "Gösterge": name,
            "Değişim (%)": pct(v["new"], v["old"]),
            "Güncel karşılık (₺)": upd,
            "Firma teklifi (₺)": offer_net,
            "Fark (₺)": offer_net - upd,
            "Fark (%)": pct(offer_net, upd),
        }
    )
df_tbl = pd.DataFrame(table_rows)

st.divider()
st.subheader("📋 Karşılaştırma Tablosu")
st.dataframe(
    df_tbl.style.format(
        {
            "Değişim (%)": "{:,.2f}",
            "Güncel karşılık (₺)": "{:,.2f}",
            "Firma teklifi (₺)": "{:,.2f}",
            "Fark (₺)": "{:+,.2f}",
            "Fark (%)": "{:+,.2f}",
        }
    ),
    hide_index=True,
    width="stretch",
)
st.caption(
    f"Firma artış oranı: %{firma_artis:.2f}. Pozitif fark teklifin ilgili "
    "göstergeye göre güncellenmiş fiyatın üzerinde, negatif fark altında olduğunu gösterir."
)

with st.expander("🧮 Ara hesaplar"):
    for name, v in indicators.items():
        st.write(
            f"**{name}:** {v['new']} / {v['old']} = {v['new'] / v['old']:.6f} → "
            f"{initial_net:,.4f} × {v['new'] / v['old']:.6f} = {prices[name]:,.4f} ₺"
        )

# -------------------------------------------------
# GRAFİKLER
# -------------------------------------------------
tab1, tab2 = st.tabs(["📊 Fiyat Karşılaştırması", "📈 Zaman Çizgisi"])

with tab1:
    rows = [("Son Alım Fiyatı", initial_net)]
    rows += [(f"{n} bazlı", p) for n, p in prices.items()]
    rows += [("Firma Teklifi", offer_net)]
    dfp = pd.DataFrame(rows, columns=["Kriter", "Tutar"]).sort_values("Tutar")
    colors = []
    for k in dfp["Kriter"]:
        if k == "Son Alım Fiyatı":
            colors.append("#94a3b8")
        elif k == "Firma Teklifi":
            colors.append(renk)
        else:
            colors.append("#60a5fa")
    fig = go.Figure(
        go.Bar(
            x=dfp["Kriter"],
            y=dfp["Tutar"],
            marker_color=colors,
            text=[f"{v:,.0f} ₺" for v in dfp["Tutar"]],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{x}<br>%{y:,.2f} ₺<extra></extra>",
        )
    )
    fig.add_hline(
        y=ust,
        line_color="#dc2626",
        line_dash="dash",
        annotation_text=f"Üst sınır: {ust:,.0f} ₺",
        annotation_position="top left",
    )
    fig.add_hline(
        y=alt,
        line_color="#16a34a",
        line_dash="dot",
        annotation_text=f"Alt sınır: {alt:,.0f} ₺",
        annotation_position="bottom left",
    )
    fig.update_layout(
        title="Firma Teklifinin Güncellenmiş Referans Fiyatlarla Karşılaştırması (KDV hariç)",
        showlegend=False,
        height=480,
        yaxis_title="Tutar (₺)",
        yaxis_tickformat=",.0f",
        margin=dict(t=70, b=40),
    )
    st.plotly_chart(fig, width="stretch")

    chg = pd.DataFrame(
        [{"Kriter": n, "Değişim (%)": pct(v["new"], v["old"])} for n, v in indicators.items()]
        + [{"Kriter": "Firma teklifi", "Değişim (%)": firma_artis}]
    )
    fig_c = px.bar(
        chg,
        x="Kriter",
        y="Değişim (%)",
        text=chg["Değişim (%)"].map(lambda x: f"%{x:,.2f}"),
        title="Toplam Değişim Oranları",
    )
    fig_c.update_traces(textposition="outside", cliponaxis=False)
    fig_c.update_layout(height=420, showlegend=False, margin=dict(t=70, b=40))
    st.plotly_chart(fig_c, width="stretch")

with tab2:
    keys = [
        str(m)
        for m in pd.period_range(
            initial_date.strftime("%Y-%m"), tender_date.strftime("%Y-%m"), freq="M"
        )
    ]
    defs = []
    if yiufe_map:
        defs.append(("Yİ-ÜFE", yiufe_map))
    if tufe_map:
        defs.append(("TÜFE", tufe_map))
    if api_key:
        for cur, series in (("USD", series_usd), ("EUR", series_eur)):
            try:
                mp = fetch_fx_monthly(api_key, series, initial_date.replace(day=1), tender_date)
                if mp:
                    defs.append((f"{cur} (aylık ort.)", mp))
            except Exception:  # noqa: BLE001
                pass

    rows_tl = []
    for name, mp in defs:
        avail = [k for k in keys if k in mp]
        if not avail:
            continue
        base = mp[avail[0]]
        for k in avail:
            rows_tl.append(
                {
                    "Ay": pd.Period(k).to_timestamp(),
                    "Gösterge": name,
                    "Değer": mp[k] / base * 100,
                }
            )
    df_tl = pd.DataFrame(rows_tl)

    if df_tl.empty or df_tl["Ay"].nunique() < 2:
        st.info(
            "Zaman çizgisi için en az iki farklı ay ve EVDS verisi gerekir. "
            "Tarih aralığı tek aya denk geliyor veya veri alınamadı."
        )
    else:
        teklif_endeks = offer_net / initial_net * 100
        fig2 = px.line(
            df_tl,
            x="Ay",
            y="Değer",
            color="Gösterge",
            markers=True,
            title="Göstergelerin Değişimi (Son alım ayı = 100)",
        )
        fig2.add_hline(
            y=teklif_endeks,
            line_color=renk,
            line_dash="dash",
            annotation_text=f"Firma teklifi: {teklif_endeks:,.1f}",
            annotation_position="top left",
        )
        fig2.update_layout(
            height=480,
            yaxis_title="Endeks (başlangıç = 100)",
            xaxis_title="",
            legend_title_text="",
            hovermode="x unified",
        )
        st.plotly_chart(fig2, width="stretch")
        st.caption(
            "Kesikli çizgi firma teklifinin son alım fiyatına göre seviyesini gösterir. "
            "Çizginin üzerinde kalan göstergeler teklifin o göstergeden daha az "
            "arttığını, altında kalanlar ise daha fazla arttığını ifade eder. "
            "Seri değişikliği (ör. TÜFE baz yılı) varsa eski seri bu grafikte "
            "güncel dönemi göstermeyebilir."
        )

st.caption(
    "Bu araç, TCMB EVDS'den alınan kur ve TÜİK endeks verileriyle yaklaşık bir fiyat "
    "kontrolü sunar. Kuruma sunulacak hesaplarda kur ve endeks değerlerini TCMB "
    "(tcmb.gov.tr/kurlar) ve TÜİK veri portalından ayrıca doğrulayın."
)
