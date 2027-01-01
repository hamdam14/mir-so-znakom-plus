"""Извлечение и строгая лицензионная/техническая проверка фото и видео для M1R NEWS 2.0.

КРИТИЧЕСКОЕ ПРАВИЛО АВТОРСКИХ ПРАВ:
- Наличие файла в RSS, Open Graph или на домене NASA/ESA/NIH само по себе НЕ разрешение.
- Права проверяются у конкретного материала: подпись, исключения, обязательная атрибуция.
- Домен агентства только повод проверить страницу, а не автоматический допуск.
- Wikimedia Commons — только после ответа Commons API по этому файлу.
- Страница с явной CC BY / CC BY-SA / CC0 допускает файл того же сайта, если у него нет исключения.
- Стоки, водяные знаки, «courtesy of», «all rights reserved» и «used with permission» отклоняются.
"""

from __future__ import annotations

import io
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from PIL import Image

from mir_media.models import MediaAsset, NewsItem
from mir_media.security import is_safe_http_url, is_x_url

logger = logging.getLogger("mir_media.media.extractor")

# Официальные домены Public Domain (федеральные научные агентства США — works of US Gov)
PUBLIC_DOMAIN_DOMAINS: Dict[str, Tuple[str, str]] = {
    "nasa.gov": ("Public Domain (NASA)", "https://www.nasa.gov/nasa-brand-center/images-and-media/"),
    "noaa.gov": ("Public Domain (NOAA)", "https://www.noaa.gov/disclaimer"),
    "nih.gov": ("Public Domain (NIH)", "https://www.nih.gov/web-policies-notices"),
    "nsf.gov": ("Public Domain (NSF)", "https://www.nsf.gov/policies/reuse.jsp"),
    "usgs.gov": ("Public Domain (USGS)", "https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits"),
    "cdc.gov": ("Public Domain (CDC)", "https://www.cdc.gov/other/agencymaterials.html"),
}

# Официальные научные/международные организации с открытой редакционной лицензией CC
OPEN_PRESS_DOMAINS: Dict[str, Tuple[str, str]] = {
    "esa.int": ("CC BY-SA 3.0 IGO (ESA)", "https://www.esa.int/ESA_Multimedia/Terms_and_conditions_of_use_of_images_and_videos_available_on_the_esa_website"),
    "esahubble.org": ("CC BY 4.0 (ESA/Hubble)", "https://esahubble.org/copyright/"),
    "esawebb.org": ("CC BY 4.0 (ESA/Webb)", "https://esawebb.org/copyright/"),
    "eso.org": ("CC BY 4.0 (ESO)", "https://www.eso.org/public/outreach/copyright/"),
    "cern.ch": ("CC BY 4.0 (CERN)", "https://copyright.web.cern.ch/"),
    "plos.org": ("CC BY 4.0 (PLOS)", "https://journals.plos.org/plosone/s/licenses-and-copyright"),
    # European Southern / space imagery already above; JAXA often requires case-by-case — not auto-allowed.
}

# Дополнительно: Wikimedia Commons API остаётся основным источником лицензированных фото/видео.
# OG/RSS image никогда не считается разрешением (см. проверку ниже).

# Запрещённые стоки, фотоагентства, водяные знаки и декоративный мусор
BLOCKED_MEDIA_PATTERNS = re.compile(
    r"(?i)(gettyimages|shutterstock|istockphoto|alamy\.com|dreamstime|123rf|depositphotos|"
    r"reuters\.com/resizer|apnews\.com/dims|afp\.com|watermark|stockphoto|"
    r"favicon|apple-touch-icon|/icon[-_.]|/logo[-_.]|avatar|gravatar|pixel\.gif|1x1|spacer|blank\.png|sprite|badge|emoji)"
)

ALLOWED_WIKIMEDIA_LICENSES = (
    "cc0",
    "public domain",
    "pd-",
    "cc by 4.0",
    "cc by 3.0",
    "cc by 2.0",
    "cc by-sa 4.0",
    "cc by-sa 3.0",
    "cc-by-4.0",
    "cc-by-3.0",
    "cc-by-sa-4.0",
    "cc-by-sa-3.0",
)

# Поиск открытой CC-лицензии на странице первоисточника (строго исключая ND/NC-only если не разрешено, и требуя явный URL CC)
PAGE_CC_LICENSE_RE = re.compile(
    r"(?i)https?://creativecommons\.org/(publicdomain/zero/1\.0|licenses/by(?:-sa)?/[234]\.0)/?"
)

OG_IMAGE_RE = re.compile(
    r"""(?i)<meta[^>]+(?:property|name)=["'](?:og:image|twitter:image)["'][^>]+content=["']([^"']+)["']"""
)
OG_IMAGE_REV_RE = re.compile(
    r"""(?i)<meta[^>]+content=["']([^"']+)["'][^>]+(?:property|name)=["'](?:og:image|twitter:image)["']"""
)
OG_VIDEO_RE = re.compile(
    r"""(?i)<meta[^>]+(?:property|name)=["'](?:og:video|og:video:url|og:video:secure_url)["'][^>]+content=["']([^"']+)["']"""
)
VIDEO_SRC_RE = re.compile(
    r"""(?i)<(?:video|source)[^>]+src=["']([^"']+\.(?:mp4|mov)(?:\?[^"']*)?)["']"""
)

ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/jpg", "image/png"}
ALLOWED_VIDEO_MIMES = {"video/mp4", "video/quicktime"}


def _host_matches(host: str, domain: str) -> bool:
    h = (host or "").lower().strip(".")
    d = domain.lower().strip(".")
    return h == d or h.endswith("." + d)


def verify_wikimedia_license(
    image_url: str,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> Tuple[bool, str, str, str]:
    """Проверяет лицензию файла на upload.wikimedia.org через официальный Wikimedia Commons API."""
    parsed = urlparse(image_url)
    if not _host_matches(parsed.hostname or "", "upload.wikimedia.org"):
        return False, "", "", "not_wikimedia"

    # Извлекаем имя файла из URL вида /wikipedia/commons/a/ab/Filename.jpg или /thumb/.../Filename.jpg/800px-Filename.jpg
    parts = [p for p in parsed.path.split("/") if p]
    filename = ""
    if "thumb" in parts:
        idx = parts.index("thumb")
        if idx + 3 < len(parts):
            filename = unquote(parts[idx + 3])
    elif parts:
        filename = unquote(parts[-1])

    if not filename or "." not in filename:
        return False, "", "", "wikimedia_filename_unparseable"

    sess = session or requests.Session()
    try:
        resp = sess.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "titles": f"File:{filename}",
                "prop": "imageinfo",
                "iiprop": "extmetadata",
                "format": "json",
            },
            headers={"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return False, "", "", f"wikimedia_api_http_{resp.status_code}"
        data = resp.json()
        pages = (data.get("query") or {}).get("pages") or {}
        for page in pages.values():
            infos = page.get("imageinfo") or []
            if not infos:
                continue
            ext = infos[0].get("extmetadata") or {}
            lic_short = str((ext.get("LicenseShortName") or {}).get("value") or "").strip()
            lic_url = str((ext.get("LicenseUrl") or {}).get("value") or "").strip()
            artist = re.sub(r"<[^>]+>", "", str((ext.get("Artist") or {}).get("value") or "")).strip()[:100]
            lic_low = lic_short.lower()
            if any(ok in lic_low for ok in ALLOWED_WIKIMEDIA_LICENSES) and "nc" not in lic_low and "nd" not in lic_low:
                credit = f"Wikimedia Commons / {artist}" if artist else "Wikimedia Commons"
                return True, lic_short, lic_url or "https://commons.wikimedia.org/", credit
            return False, lic_short, lic_url, f"wikimedia_license_not_allowed({lic_short})"
    except Exception as exc:
        logger.debug("Ошибка проверки лицензии Wikimedia для %s: %s", image_url, exc)
        return False, "", "", f"wikimedia_error:{type(exc).__name__}"

    return False, "", "", "wikimedia_metadata_missing"


# Подпись конкретного кадра. Голое слово copyright в футере политики не считаем кредитом.
# Только явные подписи к кадру; не путать с CSS-классами вроде credits-and-details.
_CREDIT_RE = re.compile(
    r"(?i)(?:image\s*credits?|photo\s*credits?|picture\s*credits?|media\s*credits?|"
    r"(?<![a-z0-9_-])credits?)\s*[:：]\s*([^<\n]{2,140})"
)
_RESTRICTION_RE = re.compile(
    r"(?i)(all rights reserved|все права защищены|do not (?:reproduce|reuse)|not for (?:re-?use|republication)|"
    r"reprinted with permission|reproduced with permission|used with permission|courtesy of|©)"
)
# Чей кредит подтверждает открытые права именно этого кадра, а не всего домена.
_ASSET_OWNER_RE = {
    "nasa.gov": re.compile(r"(?i)\b(nasa|jpl(?:-caltech)?|goddard|gsfc)\b"),
    "noaa.gov": re.compile(r"(?i)\bnoaa\b"),
    "nih.gov": re.compile(r"(?i)\b(nih|national institutes of health)\b"),
    "nsf.gov": re.compile(r"(?i)\bnsf\b"),
    "usgs.gov": re.compile(r"(?i)\busgs\b"),
    "cdc.gov": re.compile(r"(?i)\bcdc\b"),
    "esa.int": re.compile(r"(?i)\besa\b"),
    "esahubble.org": re.compile(r"(?i)\b(esa|hubble)\b"),
    "esawebb.org": re.compile(r"(?i)\b(esa|webb|nasa)\b"),
    "eso.org": re.compile(r"(?i)\beso\b"),
    "cern.ch": re.compile(r"(?i)\bcern\b"),
    "plos.org": re.compile(r"(?i)\b(plos|public library of science)\b"),
}
_TERMS_HINT_RE = re.compile(
    r"(?i)(creativecommons\.org/(?:publicdomain/zero|licenses/by(?:-sa)?)/|"
    r"terms_and_conditions_of_use_of_images|cc\s*by-sa\s*3\.0\s*igo|cc\s*by\s*4\.0)"
)


def _page_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _credits_in_page(page_html: str) -> List[str]:
    if not page_html:
        return []
    found = []
    for raw in _CREDIT_RE.findall(page_html):
        credit = re.sub(r"<[^>]+>", " ", raw)
        credit = re.sub(r"\s+", " ", credit).strip(" .-|")
        if credit and credit not in found:
            found.append(credit[:140])
    return found


def _owner_for_host(host: str):
    for domain, (lic_name, lic_url) in {**PUBLIC_DOMAIN_DOMAINS, **OPEN_PRESS_DOMAINS}.items():
        if _host_matches(host, domain):
            return domain, lic_name, lic_url, _ASSET_OWNER_RE.get(domain)
    return None


def _confirm_specific_asset(
    media_url: str,
    source_page_url: str,
    page_html: str,
) -> Tuple[bool, str, str, str, str]:
    """Допуск только если права подтверждены у этого кадра, с учётом исключений и атрибуции."""
    media_host = (urlparse(media_url).hostname or "").lower()
    page_host = (urlparse(source_page_url).hostname or "").lower() if source_page_url else ""
    credits = _credits_in_page(page_html)
    restricted = [c for c in credits if _RESTRICTION_RE.search(c)]
    owner = _owner_for_host(media_host)

    if owner:
        _domain, lic_name, lic_url, owner_re = owner
        confirming = [c for c in credits if owner_re and owner_re.search(c) and not _RESTRICTION_RE.search(c)]
        if restricted and not confirming:
            return False, "", "", "", "asset_exception_or_third_party"
        if restricted and confirming:
            return False, "", "", "", "ambiguous_credits_on_page"
        if not confirming:
            return False, "", "", "", "domain_match_without_asset_rights"
        # У ESA/ESO/CERN/PLOS кредит агентства недостаточен: на странице должна быть и сама лицензия.
        needs_terms = _domain in OPEN_PRESS_DOMAINS
        if needs_terms and not _TERMS_HINT_RE.search(page_html or ""):
            return False, "", "", "", "credit_without_license_terms"
        return True, lic_name, lic_url, confirming[0], "specific_asset_credit_confirmed"

    if page_html and page_host:
        match = PAGE_CC_LICENSE_RE.search(page_html)
        if match:
            filename = unquote(urlparse(media_url).path.rsplit("/", 1)[-1]).lower()
            on_page = filename and filename in page_html.lower()
            page_root = ".".join(page_host.split(".")[-2:])
            same_site = _host_matches(media_host, page_root)
            if on_page and same_site and not restricted:
                lic_url = match.group(0)
                low = lic_url.lower()
                lic_tag = "CC0 1.0" if "publicdomain/zero" in low else ("CC BY-SA" if "by-sa" in low else "CC BY")
                credit = credits[0] if credits else page_host
                return True, f"{lic_tag} (этот материал)", lic_url, credit, "page_cc_asset_clear"
            if on_page and restricted:
                return False, "", "", "", "cc_page_but_asset_restricted"

    return False, "", "", "", "unverified_copyright_license"


def verify_media_license(
    media_url: str,
    source_page_url: str = "",
    page_html: str = "",
    session: Optional[requests.Session] = None,
) -> Tuple[bool, str, str, str, str]:
    """Проверяет право на повторную публикацию медиафайла.

    Возвращает: (allowed, license_name, license_url, source_credit, reason).
    """
    if not is_safe_http_url(media_url):
        return False, "", "", "", "unsafe_url"
    if BLOCKED_MEDIA_PATTERNS.search(media_url):
        return False, "", "", "", "blocked_stock_watermark_or_icon"

    media_host = (urlparse(media_url).hostname or "").lower()

    # Wikimedia — права конкретного файла через Commons API, не по домену.
    if _host_matches(media_host, "upload.wikimedia.org"):
        ok, lic_name, lic_url, credit_or_err = verify_wikimedia_license(media_url, session=session)
        if ok:
            return True, lic_name, lic_url, credit_or_err, "wikimedia_license_verified"
        return False, lic_name, lic_url, "", credit_or_err

    return _confirm_specific_asset(media_url, source_page_url, page_html)


def validate_image_candidate(
    url: str,
    license_name: str,
    license_url: str,
    source_credit: str,
    session: Optional[requests.Session] = None,
    max_bytes: int = 8 * 1024 * 1024,
    min_width: int = 320,
    timeout: int = 12,
) -> Optional[MediaAsset]:
    """Проверяет доступность URL, MIME-type (JPEG/PNG), размер <= 8 MB, разрешение и соотношение сторон."""
    if not is_safe_http_url(url):
        return None
    sess = session or requests.Session()
    headers = {"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"}
    try:
        resp = sess.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True)
        if resp.status_code != 200:
            return None
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_IMAGE_MIMES:
            return None
        clen = resp.headers.get("Content-Length")
        if clen and clen.isdigit() and int(clen) > max_bytes:
            return None

        buf = io.BytesIO()
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                return None
            buf.write(chunk)

        if total < 4096:  # отсекаем микро-иконки и битые файлы < 4 КБ
            return None

        buf.seek(0)
        with Image.open(buf) as img:
            img.verify()
        buf.seek(0)
        with Image.open(buf) as img:
            width, height = img.size
            fmt = (img.format or "").upper()
            if fmt not in ("JPEG", "PNG"):
                return None

        if width < min_width or height < 240:
            return None
        aspect = width / max(1, height)
        if aspect < 0.45 or aspect > 2.6:
            return None

        return MediaAsset(
            kind="image",
            url=resp.url or url,
            license_name=license_name,
            license_url=license_url,
            source_credit=source_credit,
            mime_type="image/jpeg" if fmt == "JPEG" else "image/png",
            width=width,
            height=height,
            size_bytes=total,
            verified=True,
        )
    except Exception as exc:
        logger.debug("Изображение %s не прошло техническую валидацию: %s", url, exc)
        return None


def validate_video_candidate(
    url: str,
    license_name: str,
    license_url: str,
    source_credit: str,
    session: Optional[requests.Session] = None,
    max_bytes: int = 100 * 1024 * 1024,
    max_duration_seconds: float = 300.0,
    duration_hint: Optional[float] = None,
    timeout: int = 12,
) -> Optional[MediaAsset]:
    """Проверяет разрешённое видео (MP4/MOV, размер <= 100 MB, длительность <= 5 мин) без перезаливки чужих роликов."""
    if not is_safe_http_url(url):
        return None
    if duration_hint is not None and duration_hint > max_duration_seconds:
        return None

    sess = session or requests.Session()
    headers = {"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"}
    try:
        resp = sess.head(url, headers=headers, timeout=timeout, allow_redirects=True)
        if resp.status_code in (405, 403):
            resp = sess.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True)
            resp.close()
        if resp.status_code != 200:
            return None
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_VIDEO_MIMES:
            return None
        clen = resp.headers.get("Content-Length")
        size_bytes = int(clen) if (clen and clen.isdigit()) else 0
        if size_bytes > max_bytes:
            return None

        return MediaAsset(
            kind="video",
            url=resp.url or url,
            license_name=license_name,
            license_url=license_url,
            source_credit=source_credit,
            mime_type=ctype,
            size_bytes=size_bytes,
            duration_seconds=duration_hint,
            verified=True,
        )
    except Exception as exc:
        logger.debug("Видео %s не прошло техническую валидацию: %s", url, exc)
        return None


def _extract_page_media_urls(page_url: str, html: str) -> Tuple[List[str], List[str]]:
    """Извлекает кандидаты фото и видео из HTML-метаданных официальной страницы."""
    images: List[str] = []
    videos: List[str] = []
    for pat in (OG_IMAGE_RE, OG_IMAGE_REV_RE):
        for m in pat.findall(html):
            u = urljoin(page_url, m.strip())
            if is_safe_http_url(u) and u not in images:
                images.append(u)
    for pat in (OG_VIDEO_RE, VIDEO_SRC_RE):
        for m in pat.findall(html):
            u = urljoin(page_url, m.strip())
            if is_safe_http_url(u) and u not in videos:
                videos.append(u)
    return images, videos


SPACE_RE = re.compile(r"(?i)\b(nasa|artemis|hubble|webb|curiosity|perseverance|orion|iss|mars|moon|lunar|марс\w*|лун\w*|космо\w*)\b")
API_HEADERS = {"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"}


def _commons_search_query(item: NewsItem) -> str:
    """Запрос составляет шеф-редактор (что должно быть в кадре). Без него ищем по заголовку."""
    if "media_query" in item.extra:
        words = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*", str(item.extra.get("media_query") or ""))
        return " ".join(words[:5])
    words = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", item.title or "")
    return " ".join(words[:6])


def search_wikimedia_commons(
    query: str,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
    limit: int = 5,
) -> List[str]:
    """Ищет фото на Wikimedia Commons по релевантности, возвращает URL оригиналов."""
    q = (query or "").strip()
    if len(q) < 3:
        return []
    sess = session or requests.Session()
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"filetype:bitmap {q}", "gsrlimit": limit, "gsrnamespace": 6,
        "prop": "imageinfo", "iiprop": "url|mime|size|extmetadata",
    }
    data: Dict[str, Any] = {}
    try:
        for attempt in range(4):
            resp = sess.get("https://commons.wikimedia.org/w/api.php", params=params, headers=API_HEADERS, timeout=timeout)
            data = resp.json() if resp.status_code == 200 else {}
            # «Search is currently too busy» приходит с HTTP 200 и не значит, что фото нет
            if data and not data.get("error"):
                break
            if attempt < 3:
                time.sleep(2.0 * (attempt + 1))
        pages = sorted(((data.get("query") or {}).get("pages") or {}).values(), key=lambda p: p.get("index", 999))
    except Exception as exc:
        logger.warning("Поиск Commons не удался для %r: %s", q, exc)
        return []
    urls: List[str] = []
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        url = str(info.get("url") or "").strip()
        if str(info.get("mime") or "").lower() in ALLOWED_IMAGE_MIMES and is_safe_http_url(url) and url not in urls:
            urls.append(url)
    return urls


def search_wikipedia_photo(query: str, session: Optional[requests.Session] = None, timeout: int = 10) -> List[str]:
    """Главное фото статьи Википедии, если её название совпадает с запросом: точнее поиска по файлам."""
    q = (query or "").strip()
    if len(q) < 3:
        return []
    sess = session or requests.Session()
    try:
        resp = sess.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "format": "json", "titles": q[:1].upper() + q[1:], "redirects": 1,
                    "prop": "pageimages", "piprop": "original", "pilicense": "free"},
            headers=API_HEADERS, timeout=timeout,
        )
        pages = ((resp.json().get("query") or {}).get("pages") or {}) if resp.status_code == 200 else {}
        urls = [str((page.get("original") or {}).get("source") or "") for page in pages.values()]
    except Exception as exc:
        logger.warning("Фото из Википедии не получено для %r: %s", q, exc)
        return []
    # Логотипы и файлы вне Commons не берём
    return [
        u for u in urls
        if "/wikipedia/commons/" in u and u.lower().split("?")[0].endswith((".jpg", ".jpeg", ".png")) and "logo" not in u.lower()
    ]


def _duration_seconds(raw: str) -> Optional[float]:
    """Понимает «0:10:34» и «34.5 s» из метаданных NASA."""
    text = str(raw or "").strip()
    try:
        if ":" in text:
            total = 0.0
            for part in text.split(":"):
                total = total * 60 + float(part)
            return total
        return float(text.split()[0]) if text else None
    except ValueError:
        return None


def search_nasa_video(
    query: str,
    session: Optional[requests.Session] = None,
    timeout: int = 12,
    max_duration: float = 300.0,
) -> Optional[Tuple[str, float]]:
    """Короткий mp4 из открытой библиотеки NASA за последний год: (url, длительность)."""
    sess = session or requests.Session()
    try:
        resp = sess.get(
            "https://images-api.nasa.gov/search",
            params={"q": query, "media_type": "video", "page_size": 6,
                    "year_start": str(datetime.now(timezone.utc).year - 1)},
            headers=API_HEADERS, timeout=timeout,
        )
        rows = resp.json()["collection"]["items"] if resp.status_code == 200 else []
        for row in rows:
            info = row["data"][0]
            title = str(info.get("title") or "").lower()
            if not all(word in title for word in query.lower().split()):
                continue
            # Права проверяем у ролика, а не у домена: партнёрские кадры пропускаем
            if re.search(r"(?i)courtesy|copyright|\u00a9|all rights reserved|used with permission|getty", str(info)):
                continue
            nasa_id = quote(str(info["nasa_id"]))
            base = f"https://images-assets.nasa.gov/video/{nasa_id}"
            meta = sess.get(f"{base}/metadata.json", headers=API_HEADERS, timeout=timeout)
            if meta.status_code != 200:
                continue
            fields = meta.json()
            duration = _duration_seconds(fields.get("QuickTime:Duration") or "")
            owner = " ".join(str(v) for k, v in fields.items() if "opyright" in k or "Rights" in k)
            if not duration or duration > max_duration or "\u00a9" in owner:
                continue
            return f"{base}/{nasa_id}~medium.mp4", duration
    except Exception as exc:
        logger.warning("Поиск видео NASA не удался для %r: %s", query, exc)
    return None


def extract_and_verify_media_for_item(
    item: NewsItem,
    media_config: Dict[str, Any],
    session: Optional[requests.Session] = None,
) -> Tuple[Optional[MediaAsset], List[Dict[str, str]]]:
    """Подбирает и проверяет лучшее ЛЕГАЛЬНОЕ фото или видео для новости.

    Порядок: страница первоисточника / пресс-материалы → RSS-кандидаты → Wikimedia Commons search.
    Возвращает: (verified_asset_or_None, audit_log_entries).
    Если права конкретного кадра не подтверждены — возвращает None, и пост остаётся текстом.
    """
    sess = session or requests.Session()
    timeout = int(media_config.get("request_timeout_seconds", 12))
    max_img_bytes = int(media_config.get("max_image_bytes", 8 * 1024 * 1024))
    min_img_width = int(media_config.get("min_image_width", 320))
    max_vid_bytes = int(media_config.get("max_video_bytes", 100 * 1024 * 1024))
    max_vid_dur = float(media_config.get("max_video_duration_seconds", 300))
    commons_enabled = bool(media_config.get("wikimedia_commons_search", True))
    commons_limit = int(media_config.get("wikimedia_commons_search_limit", 5))

    audit_log: List[Dict[str, str]] = []
    video_urls: List[str] = []
    image_urls: List[str] = []

    for cand in item.extra.get("media_candidates") or []:
        u = str(cand.get("url") or "").strip()
        mt = str(cand.get("mime_type") or "").lower()
        if not u:
            continue
        if "video" in mt or u.lower().endswith((".mp4", ".mov")):
            if u not in video_urls:
                video_urls.append(u)
        else:
            if u not in image_urls:
                image_urls.append(u)

    page_html = ""
    if media_config.get("inspect_source_page_metadata", True) and is_safe_http_url(item.url) and not is_x_url(item.url):
        try:
            r = sess.get(
                item.url,
                headers={"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"},
                timeout=min(timeout, 10),
                allow_redirects=True,
            )
            if r.status_code == 200 and "text/html" in (r.headers.get("Content-Type") or "").lower():
                page_html = r.text[:120000]
                p_imgs, p_vids = _extract_page_media_urls(r.url or item.url, page_html)
                for u in p_vids:
                    if u not in video_urls:
                        video_urls.append(u)
                for u in p_imgs:
                    if u not in image_urls:
                        image_urls.append(u)
                # Пресс-киты / галереи: ссылки на multimedia / images / press
                for m in re.findall(
                    r"""(?i)href=["']([^"']+(?:multimedia|press[-_]?kit|/images?/|/photos?/)[^"']*)["']""",
                    page_html[:80000],
                ):
                    u = urljoin(r.url or item.url, m.strip())
                    if is_safe_http_url(u) and u not in image_urls and not u.lower().endswith((".css", ".js")):
                        # Не скачиваем HTML-галереи целиком — только прямые медиа из OG уже учтены;
                        # оставляем URL в audit для трассировки
                        audit_log.append({"url": u, "kind": "press_link", "status": "noted", "reason": "press_gallery_link"})
        except Exception as exc:
            logger.debug("Пропуск HTML-метаданных %s: %s", item.url, exc)

    video_asset: Optional[MediaAsset] = None
    image_assets: List[MediaAsset] = []

    # Приоритет 1: разрешённое видео (если найдено и подтверждено)
    for vurl in video_urls[:3]:
        ok_lic, lic_name, lic_url, credit, reason = verify_media_license(
            vurl, source_page_url=item.url, page_html=page_html, session=sess
        )
        if not ok_lic:
            audit_log.append({"url": vurl, "kind": "video", "status": "rejected", "reason": reason})
            continue
        asset = validate_video_candidate(
            vurl,
            license_name=lic_name,
            license_url=lic_url,
            source_credit=credit,
            session=sess,
            max_bytes=max_vid_bytes,
            max_duration_seconds=max_vid_dur,
            timeout=timeout,
        )
        if asset is not None:
            audit_log.append({"url": vurl, "kind": "video", "status": "accepted", "license": lic_name})
            video_asset = asset
            break
        audit_log.append({"url": vurl, "kind": "video", "status": "rejected", "reason": "technical_validation_failed"})

    nasa_query = _commons_search_query(item)
    if (
        video_asset is None
        and media_config.get("nasa_video_search", True)
        and nasa_query
        and SPACE_RE.search(f"{item.title} {nasa_query}")
    ):
        found = search_nasa_video(nasa_query, session=sess, timeout=timeout, max_duration=max_vid_dur)
        if found:
            lic_name, lic_url = PUBLIC_DOMAIN_DOMAINS["nasa.gov"]
            video_asset = validate_video_candidate(
                found[0], license_name=lic_name, license_url=lic_url, source_credit="NASA", session=sess,
                max_bytes=max_vid_bytes, max_duration_seconds=max_vid_dur, duration_hint=found[1], timeout=timeout,
            )
        audit_log.append({
            "status": "nasa_video_search", "query": nasa_query,
            "url": found[0] if found else "", "hits": "1" if video_asset else "0",
        })

    # Приоритет 2: все подтверждённые фото (для одиночного кадра или карусели реальных снимков)
    for iurl in image_urls[:8]:
        ok_lic, lic_name, lic_url, credit, reason = verify_media_license(
            iurl, source_page_url=item.url, page_html=page_html, session=sess
        )
        if not ok_lic:
            audit_log.append({"url": iurl, "kind": "image", "status": "rejected", "reason": reason})
            continue
        asset = validate_image_candidate(
            iurl,
            license_name=lic_name,
            license_url=lic_url,
            source_credit=credit,
            session=sess,
            max_bytes=max_img_bytes,
            min_width=min_img_width,
            timeout=timeout,
        )
        if asset is not None:
            audit_log.append({"url": iurl, "kind": "image", "status": "accepted", "license": lic_name})
            image_assets.append(asset)
        else:
            audit_log.append({"url": iurl, "kind": "image", "status": "rejected", "reason": "technical_validation_failed"})

    # Приоритет 3: Wikimedia Commons search по теме (только после проверки лицензии файла)
    if not video_asset and not image_assets and commons_enabled:
        query = _commons_search_query(item)
        commons_urls = search_wikipedia_photo(query, session=sess, timeout=timeout)
        if not commons_urls:
            commons_urls = search_wikimedia_commons(query, session=sess, timeout=timeout, limit=commons_limit)
        audit_log.append({"status": "commons_search", "query": query, "hits": str(len(commons_urls))})
        for iurl in commons_urls:
            ok_lic, lic_name, lic_url, credit, reason = verify_media_license(
                iurl, source_page_url=item.url, page_html="", session=sess
            )
            if not ok_lic:
                audit_log.append({"url": iurl, "kind": "image", "status": "rejected", "reason": reason})
                continue
            asset = validate_image_candidate(
                iurl,
                license_name=lic_name,
                license_url=lic_url,
                source_credit=credit,
                session=sess,
                max_bytes=max_img_bytes,
                min_width=min_img_width,
                timeout=timeout,
            )
            if asset is not None:
                audit_log.append({"url": iurl, "kind": "image", "status": "accepted", "license": lic_name, "via": "commons"})
                image_assets.append(asset)
                # Из поиска берём один самый подходящий кадр: пять похожих — это уже не про событие
                break
            else:
                audit_log.append({"url": iurl, "kind": "image", "status": "rejected", "reason": "technical_validation_failed"})

    if video_asset is not None:
        return video_asset, audit_log
    if image_assets:
        # Дополнительные кадры кладём в audit для composer (карусель без текстовых карточек)
        audit_log.append({
            "status": "bundle",
            "kind": "images",
            "count": str(len(image_assets)),
            "urls": ",".join(a.url for a in image_assets[:5]),
        })
        # Сохраняем объекты через side-channel на item.extra, чтобы не ломать сигнатуру
        item.extra["verified_image_assets"] = [a.to_dict() for a in image_assets]
        return image_assets[0], audit_log

    return None, audit_log
