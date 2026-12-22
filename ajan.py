import os
import re
import json
import time
import html
import ssl
import smtplib
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate


# ============================================================
# AYARLAR
# ============================================================

BASE_URL = "https://www.resmigazete.gov.tr"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
GEMINI_FALLBACK_MODEL = os.getenv(
    "GEMINI_FALLBACK_MODEL", "gemini-3.8-flash"
)

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "")
GITHUB_OWNER = os.getenv("GITHUB_REPOSITORY_OWNER", "")

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")

TURKEY_TZ = timezone(timedelta(hours=3))

NOW = datetime.now(TURKEY_TZ)
CUTOFF = NOW - timedelta(hours=24)

TODAY = NOW.strftime("%Y-%m-%d")
DATE_TITLE = NOW.strftime("%d.%m.%Y")

MAX_ITEMS = 60
MAX_DESCRIPTION = 200
MAX_CONTENT = 1500

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
}


# ============================================================
# YARDIMCI FONKSİYONLAR
# ============================================================

def log(message):
    print(message, flush=True)


def clean_text(value):
    if not value:
        return ""

    value = html.unescape(str(value))
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"\s+", " ", value)

    return value.strip()


def clean_url(url, base=None):
    if not url:
        return ""

    url = html.unescape(url.strip())

    if base:
        url = urllib.parse.urljoin(base, url)

    return url.split("#")[0].strip()


def normalize_url(url):
    parsed = urllib.parse.urlsplit(url)

    return urllib.parse.urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path.rstrip("/"),
        parsed.query,
        ""
    ))


def parse_date(value):
    if not value:
        return None

    value = value.strip()

    try:
        result = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(TURKEY_TZ)

    except Exception:
        pass

    try:
        from email.utils import parsedate_to_datetime

        result = parsedate_to_datetime(value)

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(TURKEY_TZ)

    except Exception:
        return None


def format_date(value):
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")

    return str(value or "Tarih belirtilmemiş")


def request_url(url, timeout=30, headers=None):
    request_headers = dict(HEADERS)

    if headers:
        request_headers.update(headers)

    last_error = None

    for attempt in range(3):
        try:
            request = urllib.request.Request(
                url,
                headers=request_headers
            )

            with urllib.request.urlopen(
                request,
                timeout=timeout
            ) as response:

                return response.read()

        except Exception as error:
            last_error = error

            log(
                f"İstek hatası ({attempt + 1}/3): "
                f"{url} - {error}"
            )

            if attempt < 2:
                time.sleep(3)

    raise RuntimeError(str(last_error))


def read_text_file(filename):
    try:
        with open(filename, "r", encoding="utf-8-sig") as file:
            return [
                line.strip()
                for line in file
                if line.strip() and not line.strip().startswith("#")
            ]

    except FileNotFoundError:
        return []


# ============================================================
# HTML İÇERİK ÇIKARICI
# ============================================================

class TextExtractor(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):

        if tag.lower() in (
            "script", "style", "noscript",
            "svg", "nav", "footer", "header"
        ):
            self.skip_depth += 1

        if tag.lower() in ("p", "div", "br", "h1", "h2", "h3", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):

        if tag.lower() in (
            "script", "style", "noscript",
            "svg", "nav", "footer", "header"
        ):
            self.skip_depth = max(0, self.skip_depth - 1)

        if tag.lower() in ("p", "div", "br", "h1", "h2", "h3", "li"):
            self.parts.append(" ")

    def handle_data(self, data):

        if not self.skip_depth:
            self.parts.append(data)

    def get_text(self):

        text = " ".join(self.parts)
        text = html.unescape(text)
        text = re.sub(r"\s+", " ", text)

        return text.strip()


def extract_html_text(content, encoding="utf-8"):
    decoded = content.decode(encoding, errors="replace")

    parser = TextExtractor()
    parser.feed(decoded)

    return parser.get_text()


# ============================================================
# RESMÎ GAZETE
# ============================================================

class GazetteParser(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)

        self.items = []
        self.inside_item = False
        self.inside_anchor = False
        self.current_href = ""
        self.current_text = []
        self.div_depth = 0

    def handle_starttag(self, tag, attrs):

        attrs = dict(attrs)

        if tag == "div":
            classes = attrs.get("class", "").split()

            if "fihrist-item" in classes:
                self.inside_item = True
                self.div_depth = 1
            elif self.inside_item:
                self.div_depth += 1

        elif tag == "a" and self.inside_item:
            self.inside_anchor = True
            self.current_href = attrs.get("href", "")
            self.current_text = []

    def handle_data(self, data):

        if self.inside_anchor:
            self.current_text.append(data)

    def handle_endtag(self, tag):

        if tag == "a" and self.inside_anchor:

            title = "".join(self.current_text).strip()
            title = re.sub(r"^[\s–—-]+", "", title)

            if title and self.current_href:

                self.items.append({
                    "title": title,
                    "url": clean_url(
                        self.current_href,
                        BASE_URL
                    )
                })

            self.inside_anchor = False

        elif tag == "div" and self.inside_item:

            self.div_depth -= 1

            if self.div_depth <= 0:
                self.inside_item = False


def collect_gazette(items, status):

    log("Resmî Gazete okunuyor...")

    url = f"{BASE_URL}/fihrist?tarih={TODAY}"

    try:
        data = request_url(url)

        parser = GazetteParser()
        parser.feed(data.decode("utf-8", errors="replace"))

        count = 0

        for entry in parser.items:

            items.append({
                "title": entry["title"],
                "url": entry["url"],
                "date": DATE_TITLE,
                "source": "Resmî Gazete",
                "description": ""
            })

            count += 1

        status["Resmî Gazete"] = f"{count} madde"

        log(f"Resmî Gazete: {count} madde alındı.")

    except Exception as error:

        status["Resmî Gazete"] = f"HATA: {error}"
        log(f"Resmî Gazete hatası: {error}")


# ============================================================
# RSS OKUYUCU
# ============================================================

def get_xml_entries(data):

    root = ET.fromstring(data)

    entries = []

    for item in root.iter():

        tag = item.tag.split("}")[-1].lower()

        if tag in ("item", "entry"):
            entries.append(item)

    return entries


def get_element_text(element, names):

    for child in element:

        tag = child.tag.split("}")[-1].lower()

        if tag in names:

            value = child.text or ""

            if value:
                return value.strip()

    return ""


def get_entry_link(entry):

    for child in entry:

        tag = child.tag.split("}")[-1].lower()

        if tag == "link":

            href = child.attrib.get("href")

            if href:
                return href

            if child.text:
                return child.text.strip()

    return ""


def parse_rss_item(entry, source):

    title = get_element_text(entry, {"title"})

    description = get_element_text(
        entry,
        {"description", "summary", "content", "encoded"}
    )

    date_value = get_element_text(
        entry,
        {"pubdate", "published", "updated", "date"}
    )

    link = get_entry_link(entry)

    parsed_date = parse_date(date_value)

    if parsed_date and parsed_date < CUTOFF:
        return None

    if parsed_date and parsed_date > NOW + timedelta(hours=1):
        return None

    if not title or not link:
        return None

    return {
        "title": clean_text(title),
        "url": clean_url(link),
        "date": format_date(parsed_date),
        "datetime": parsed_date,
        "source": source,
        "description": clean_text(description)[:MAX_DESCRIPTION]
    }


def collect_rss(items, status, url, source, limit):

    log(f"{source} RSS okunuyor...")

    try:

        data = request_url(url)

        entries = get_xml_entries(data)

        count = 0

        for entry in entries[:limit]:

            item = parse_rss_item(entry, source)

            if item:
                items.append(item)
                count += 1

        status[source] = f"{count} madde"

        log(f"{source}: {count} madde alındı.")

    except Exception as error:

        status[source] = f"HATA: {error}"

        log(f"{source} hatası: {error}")


# ============================================================
# GOOGLE HABERLER
# ============================================================

def collect_google_news(items, status, interests):

    log("Google Haberler taranıyor...")

    for interest in interests:

        source_name = f"Google Haberler - {interest}"

        query = urllib.parse.quote(interest, safe="")

        url = (
            "https://news.google.com/rss/search?q="
            + query
            + "+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        )

        try:

            data = request_url(url)
            entries = get_xml_entries(data)

            count = 0

            for entry in entries[:5]:

                item = parse_rss_item(
                    entry,
                    "Google Haberler"
                )

                if item:

                    publisher = get_element_text(
                        entry,
                        {"source"}
                    )

                    if publisher:
                        item["source"] = clean_text(publisher)

                    item["interest"] = interest

                    items.append(item)
                    count += 1

            status[source_name] = f"{count} madde"

            log(f"{interest}: {count} haber alındı.")

        except Exception as error:

            status[source_name] = f"HATA: {error}"

            log(f"Google Haberler hatası ({interest}): {error}")


# ============================================================
# EK RSS KAYNAKLARI
# ============================================================

def collect_extra_sources(items, status):

    sources = read_text_file("kaynaklar.txt")

    if not sources:
        log("Ek RSS kaynakları bulunamadı, adım atlanıyor.")
        return

    for url in sources:

        source_name = urllib.parse.urlsplit(url).netloc or url

        collect_rss(
            items,
            status,
            url,
            source_name,
            10
        )


# ============================================================
# TEKRAR EDEN HABERLERİ ELEME
# ============================================================

def get_previous_links():

    log("Son 7 GitHub issue kontrol ediliyor...")

    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GitHub ortam değişkenleri eksik.")

    url = (
        f"https://api.github.com/repos/"
        f"{GITHUB_REPOSITORY}/issues"
        "?state=all&per_page=7"
    )

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json"
    }

    data = request_url(url, headers=headers)

    issues = json.loads(data.decode("utf-8"))

    previous = set()

    for issue in issues:

        body = issue.get("body") or ""

        links = re.findall(
            r"https?://[^\s<>\"')\]]+",
            body
        )

        for link in links:
            previous.add(
                normalize_url(link.rstrip(".,;"))
            )

    log(f"Önceki bültenlerden {len(previous)} bağlantı bulundu.")

    return previous


def deduplicate_items(items, previous):

    unique = []
    seen = set()

    for item in items:

        url = item.get("url", "")

        if not url:
            continue

        normalized = normalize_url(url)

        if normalized in seen:
            continue

        if normalized in previous:
            continue

        seen.add(normalized)

        item["description"] = (
            item.get("description", "")[:MAX_DESCRIPTION]
        )

        unique.append(item)

    unique = unique[:MAX_ITEMS]

    log(f"Tekrarsız ve yeni toplam {len(unique)} madde hazır.")

    return unique


# ============================================================
# GEMINI API
# ============================================================

def call_gemini_once(model, prompt):

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + urllib.parse.quote(model, safe="-._")
        + ":generateContent"
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": prompt
                    }
                ]
            }
        ]
    }

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    headers = {
        "User-Agent": HEADERS["User-Agent"],
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY
    }

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST"
    )

    with urllib.request.urlopen(
        request,
        timeout=180
    ) as response:

        result = json.loads(
            response.read().decode("utf-8")
        )

    candidates = result.get("candidates", [])

    if not candidates:
        raise RuntimeError(
            "Gemini cevap üretmedi: " + str(result)[:1000]
        )

    parts = candidates[0].get(
        "content", {}
    ).get("parts", [])

    text_result = "\n".join(
        part.get("text", "")
        for part in parts
        if part.get("text")
    )

    if not text_result.strip():
        raise RuntimeError("Gemini boş cevap döndürdü.")

    return text_result


def call_gemini(prompt):

    models = [
        GEMINI_MODEL,
        GEMINI_FALLBACK_MODEL
    ]

    errors = []

    for model_index, model in enumerate(models):

        attempts = 3 if model_index == 0 else 1

        for attempt in range(attempts):

            try:

                log(
                    f"Gemini çağrısı: {model} "
                    f"({attempt + 1}/{attempts})"
                )

                result = call_gemini_once(
                    model,
                    prompt
                )

                return result, model, errors

            except Exception as error:

                message = f"{model}: {error}"
                errors.append(message)

                log(f"Gemini hatası: {message}")

                if attempt < attempts - 1:

                    log("20 saniye bekleniyor...")
                    time.sleep(20)

                elif model_index == 0:

                    log("Yedek Gemini modeline geçiliyor...")

    raise RuntimeError(
        "Gemini'ye ulaşılamadı. "
        + " | ".join(errors)
    )


# ============================================================
# GEMINI SEÇİM AŞAMASI
# ============================================================

def select_items(items, interests):

    log("Gemini haber seçimi yapıyor...")

    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY tanımlanmamış.")

    compact_items = []

    for index, item in enumerate(items, start=1):

        compact_items.append({
            "numara": index,
            "baslik": item["title"],
            "kaynak": item["source"],
            "tarih": item["date"],
            "aciklama": item["description"]
        })

    prompt = f"""
Sen deneyimli bir eğitim politikaları ve gündem
analistisin.

Aşağıdaki ilgi alanlarına göre son 24 saatte yayımlanan
haberleri önem, güncellik, güvenilirlik ve kullanıcıya
sağlayacağı fayda bakımından değerlendir.

İLGİ ALANLARI:
{json.dumps(interests, ensure_ascii=False)}

HABER LİSTESİ:
{json.dumps(compact_items, ensure_ascii=False)}

GÖREV:

1. Her ilgi alanı için en ilgili en fazla 3 haberi seç.
2. Toplam seçilen haber sayısı en fazla 10 olsun.
3. Öncelik Millî Eğitim Bakanlığı, ortaöğretim,
eğitim politikaları, öğretmenler ve eğitim teknolojileri
ile doğrudan ilişkili haberlere verilsin.
4. Aynı haberi birden fazla ilgi alanında tekrar seçme.
5. Verilen haber listesinde bulunmayan hiçbir maddeyi
uydurma.
6. Haber numaralarını aynen kullan.
7. Her ilgi alanını sonuçta mutlaka göster.
8. Haber yoksa maddeler dizisini boş bırak.

ÇIKTI KURALI:

Yalnızca geçerli JSON döndür.
Markdown kod bloğu, açıklama veya başka metin yazma.

Beklenen biçim:

[
  {{
    "ilgi_alani": "İlgi alanı adı",
    "maddeler": [1, 3]
  }}
]
"""

    response, model, errors = call_gemini(prompt)

    time.sleep(5)

    match = re.search(
        r"\[[\s\S]*\]",
        response
    )

    if not match:
        raise RuntimeError(
            "Gemini seçim cevabında JSON dizisi bulunamadı."
        )

    try:
        selection = json.loads(match.group(0))

    except Exception as error:
        raise RuntimeError(
            f"Gemini JSON okunamadı: {error}"
        )

    if not isinstance(selection, list):
        raise RuntimeError("Gemini seçim formatı geçersiz.")

    result = {}
    selected_numbers = set()
    total = 0

    for interest in interests:
        result[interest] = []

    for group in selection:

        if not isinstance(group, dict):
            continue

        interest = group.get("ilgi_alani", "")

        if interest not in result:
            continue

        numbers = group.get("maddeler", [])

        if not isinstance(numbers, list):
            continue

        for number in numbers[:3]:

            if (
                not isinstance(number, int)
                or isinstance(number, bool)
                or number < 1
                or number > len(items)
                or number in selected_numbers
                or total >= 10
            ):
                continue

            selected_numbers.add(number)
            result[interest].append(number)
            total += 1

    log(f"Gemini {total} haber seçti.")

    return result, model, errors


# ============================================================
# HABER İÇERİĞİNİ GETİRME
# ============================================================

def fetch_article(item):

    url = item["url"]

    try:

        log(f"İçerik okunuyor: {item['title'][:65]}")

        data = request_url(url)

        if "/eskiler/" in urllib.parse.urlsplit(url).path:

            text = extract_html_text(
                data,
                encoding="windows-1254"
            )

        else:

            try:

                text = extract_html_text(
                    data,
                    encoding="utf-8"
                )

                if "\ufffd" in text:
                    raise UnicodeError("UTF-8 kodlama sorunu")

            except Exception:

                text = extract_html_text(
                    data,
                    encoding="windows-1254"
                )

        item["content"] = text[:MAX_CONTENT]

        if not item["content"]:
            item["content"] = item["description"]

    except Exception as error:

        log(f"İçerik alınamadı: {error}")

        item["content"] = item["description"] or (
            "Sayfa açılamadı. Başlık ve kısa açıklama "
            "üzerinden değerlendirme yapılmalıdır."
        )


# ============================================================
# GEMINI BÜLTEN YAZIMI
# ============================================================

def create_newsletter(items, selection, interests):

    selected_items = []

    for interest in interests:

        for number in selection.get(interest, []):

            item = items[number - 1]

            selected_items.append({
                "interest": interest,
                "title": item["title"],
                "url": item["url"],
                "source": item["source"],
                "date": item["date"],
                "description": item["description"],
                "content": item.get("content", "")
            })

    if not selected_items:

        return "\n".join(
            f"### {interest}\n\nBugün yeni bir şey yok."
            for interest in interests
        )

    prompt = f"""
Sen profesyonel bir eğitim politikaları,
kamu yönetimi ve gündem editörüsün.

Türkiye'de Millî Eğitim Bakanlığı Ortaöğretim
Genel Müdürlüğü bünyesinde çalışan bir proje
ve eğitim yöneticisi için günlük haber bülteni
hazırlıyorsun.

TARİH: {DATE_TITLE}

İLGİ ALANLARI:
{json.dumps(interests, ensure_ascii=False)}

GEMINI TARAFINDAN SEÇİLEN HABERLER:
{json.dumps(selected_items, ensure_ascii=False)}

YAZIM KURALLARI:

1. Yalnızca sana verilen metinlere dayan.
2. Bilgi, tarih, rakam, kişi veya kurum uydurma.
3. Haber başlıklarını ve bağlantılarını aynen koru.
4. Yabancı dildeki haberleri Türkçe özetle.
5. Her ilgi alanını ayrı bir ### ara başlık olarak yaz.
6. Her haber için aşağıdaki formatı kullan:

*[Haber Başlığı](Haber Bağlantısı)* Kaynak Adı · Tarih

Haberin içeriğini 2-3 cümlede açıkla.
Son cümlede bu gelişmenin kullanıcının görevleri,
çalışmaları ve ilgi alanları açısından neden önemli
olduğunu açıkça belirt.

7. Her ilgi alanında haber yoksa:

Bugün yeni bir şey yok.

8. Aynı haberi tekrar etme.
9. Gereksiz giriş ve sonuç yazısı yazma.
10. Resmî, anlaşılır, analitik ve akıcı Türkçe kullan.
11. Haberin içeriği sınırlıysa bunu aşan yorum
ve çıkarımlar yapma.
12. Markdown biçimini kullan.

SADECE BÜLTENİ DÖNDÜR.
"""

    log("Gemini günlük bülteni yazıyor...")

    response, model, errors = call_gemini(prompt)

    log("Bülten hazırlandı.")

    return response, model, errors


# ============================================================
# GITHUB ISSUE OLUŞTURMA
# ============================================================

def format_source_status(status):

    lines = ["## Kaynak durumu", ""]

    for source, result in status.items():

        lines.append(f"- **{source}:** {result}")

    return "\n".join(lines)


def create_issue(title, body):

    log("GitHub issue oluşturuluyor...")

    url = (
        f"https://api.github.com/repos/"
        f"{GITHUB_REPOSITORY}/issues"
    )

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28"
    }

    payload = {
        "title": title,
        "body": body,
        "assignees": [GITHUB_OWNER] if GITHUB_OWNER else []
    }

    data = json.dumps(
        payload,
        ensure_ascii=False
    ).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST"
    )

    with urllib.request.urlopen(
        request,
        timeout=30
    ) as response:

        result = json.loads(
            response.read().decode("utf-8")
        )

    issue_url = result["html_url"]

    log(f"GitHub issue oluşturuldu: {issue_url}")

    return issue_url


# ============================================================
# E-POSTA GÖNDERME
# ============================================================

def markdown_to_html(markdown):

    lines = markdown.splitlines()

    output = []

    in_list = False

    for line in lines:

        line = line.strip()

        if not line:

            if in_list:
                output.append("</ul>")
                in_list = False

            continue

        if line.startswith("### "):

            output.append(
                "<h3>" + html.escape(line[4:]) + "</h3>"
            )

        elif line.startswith("## "):

            output.append(
                "<h2>" + html.escape(line[3:]) + "</h2>"
            )

        elif line.startswith("- "):

            if not in_list:
                output.append("<ul>")
                in_list = True

            output.append(
                "<li>" + html.escape(line[2:]) + "</li>"
            )

        else:

            if in_list:
                output.append("</ul>")
                in_list = False

            escaped = html.escape(line)

            escaped = re.sub(
                r"\*\*\*(.*?)\*\*\*",
                r"<strong><em>\1</em></strong>",
                escaped
            )

            escaped = re.sub(
                r"\*\*(.*?)\*\*",
                r"<strong>\1</strong>",
                escaped
            )

            escaped = re.sub(
                r"\*(.*?)\*",
                r"<em>\1</em>",
                escaped
            )

            escaped = re.sub(
                r"\[(.*?)\]\((https?://[^ )]+)\)",
                r'<a href="\2">\1</a>',
                escaped
            )

            output.append("<p>" + escaped + "</p>")

    if in_list:
        output.append("</ul>")

    return "\n".join(output)


def send_email(markdown, issue_url):

    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:

        log("E-posta ayarları eksik. E-posta gönderimi atlandı.")
        return

    log("Gmail üzerinden bülten gönderiliyor...")

    try:

        message = MIMEMultipart("alternative")

        message["Subject"] = (
            f"Günlük Eğitim ve Gündem Bülteni - {DATE_TITLE}"
        )

        message["From"] = GMAIL_ADDRESS
        message["To"] = GMAIL_ADDRESS
        message["Date"] = formatdate(localtime=True)

        plain_text = (
            f"GÜNLÜK EĞİTİM VE GÜNDEM BÜLTENİ\n"
            f"{DATE_TITLE}\n\n"
            f"{markdown}\n\n"
            f"GitHub Issue: {issue_url}"
        )

        html_content = (
            "<html><body style='font-family:Arial;"
            "line-height:1.6;max-width:850px;margin:auto;'>"
            "<h2>Günlük Eğitim ve Gündem Bülteni</h2>"
            f"<p>{DATE_TITLE}</p>"
            f"{markdown_to_html(markdown)}"
            "<hr>"
            f'<p><a href="{html.escape(issue_url, quote=True)}">'
            "Bültenin GitHub kaydını görüntüle</a></p>"
            "</body></html>"
        )

        message.attach(
            MIMEText(plain_text, "plain", "utf-8")
        )

        message.attach(
            MIMEText(html_content, "html", "utf-8")
        )

        context = ssl.create_default_context()

        with smtplib.SMTP_SSL(
            "smtp.gmail.com",
            465,
            context=context,
            timeout=30
        ) as server:

            server.login(
                GMAIL_ADDRESS,
                GMAIL_APP_PASSWORD
            )

            server.sendmail(
                GMAIL_ADDRESS,
                [GMAIL_ADDRESS],
                message.as_string()
            )

        log("E-posta başarıyla gönderildi.")

    except Exception as error:

        log(f"E-posta gönderilemedi: {error}")


# ============================================================
# GEMINI HATA RAPORU
# ============================================================

def create_failure_report(error, items, status):

    lines = [
        "# Gemini'ye ulaşılamadı",
        "",
        f"**Tarih:** {DATE_TITLE}",
        "",
        "## Hata bilgisi",
        "",
        str(error),
        "",
        "## Toplanan başlıklar",
        ""
    ]

    for item in items[:20]:

        lines.append(
            f"- [{item['title']}]({item['url']}) "
            f"({item['source']})"
        )

    lines.extend([
        "",
        format_source_status(status)
    ])

    return "\n".join(lines)


# ============================================================
# ANA PROGRAM
# ============================================================

def main():

    log("=" * 55)
    log("GÜNLÜK GECE AJANI BAŞLATILDI")
    log(f"Tarih: {DATE_TITLE}")
    log(f"Saat: {NOW.strftime('%H:%M:%S')} (Türkiye)")
    log("=" * 55)

    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:

        log("GitHub ortam değişkenleri eksik.")
        return

    interests = read_text_file("ilgi_alanlari.txt")

    if not interests:

        log("ilgi_alanlari.txt boş veya bulunamadı.")
        return

    log(f"{len(interests)} ilgi alanı okundu.")

    items = []
    status = {}

    # 1. Kaynaklardan veri toplama

    collect_gazette(items, status)

    collect_rss(
        items,
        status,
        "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml",
        "OGM Duyuru ve Haberleri",
        15
    )

    collect_google_news(
        items,
        status,
        interests
    )

    collect_extra_sources(
        items,
        status
    )

    log(f"Toplanan ham madde sayısı: {len(items)}")

    # 2. Önceki issue kontrolü

    try:

        previous = get_previous_links()

    except Exception as error:

        status["GitHub geçmiş kontrolü"] = f"HATA: {error}"

        log(f"Geçmiş kontrolü yapılamadı: {error}")

        # Önceki issue kontrolü yapılamadıysa
        # tekrarları önlemek için güvenli biçimde dur.
        report = create_failure_report(
            error,
            items,
            status
        )

        try:

            create_issue(
                f"Günlük bülten - {DATE_TITLE}",
                report
            )

        except Exception as issue_error:

            log(f"Hata raporu oluşturulamadı: {issue_error}")

        return

    items = deduplicate_items(items, previous)

    # 3. Gemini seçim

    try:

        selection, selection_model, selection_errors = (
            select_items(items, interests)
        )

    except Exception as error:

        report = create_failure_report(
            error,
            items,
            status
        )

        try:

            issue_url = create_issue(
                f"Gemini'ye ulaşılamadı - {DATE_TITLE}",
                report
            )

            send_email(report, issue_url)

        except Exception as issue_error:

            log(f"Hata raporu oluşturulamadı: {issue_error}")

        return

    # 4. Seçilen haberleri belirleme

    selected_numbers = set()

    for numbers in selection.values():
        selected_numbers.update(numbers)

    selected_items = [
        items[number - 1]
        for number in sorted(selected_numbers)
    ]

    log(f"İçeriği alınacak haber sayısı: {len(selected_items)}")

    # 5. İçerikleri çekme

    for item in selected_items:

        fetch_article(item)

    # 6. Gemini özet

    if selected_items:

        try:

            newsletter, summary_model, summary_errors = (
                create_newsletter(
                    items,
                    selection,
                    interests
                )
            )

        except Exception as error:

            report = create_failure_report(
                error,
                items,
                status
            )

            try:

                issue_url = create_issue(
                    f"Gemini'ye ulaşılamadı - {DATE_TITLE}",
                    report
                )

                send_email(report, issue_url)

            except Exception as issue_error:

                log(f"Rapor oluşturulamadı: {issue_error}")

            return

    else:

        log("Seçilen haber yok. İkinci Gemini çağrısı yapılmayacak.")

        newsletter = "\n\n".join(
            f"### {interest}\n\nBugün yeni bir şey yok."
            for interest in interests
        )

        summary_model = "Kullanılmadı"
        summary_errors = []

    # 7. Model ve hata bilgileri

    model_information = (
        f"\n\n---\n"
        f"**Gemini seçim modeli:** {selection_model}\n"
        f"**Gemini özet modeli:** {summary_model}\n"
    )

    all_errors = selection_errors + summary_errors

    if all_errors:

        model_information += (
            "\n### Gemini hata ve yeniden deneme kayıtları\n\n"
            + "\n".join(f"- {error}" for error in all_errors)
        )

    # 8. Issue oluşturma

    final_body = (
        f"# Günlük Eğitim ve Gündem Bülteni\n\n"
        f"**Tarih:** {DATE_TITLE}\n\n"
        f"**Seçilen haber sayısı:** {len(selected_items)}\n\n"
        f"{newsletter}\n\n"
        f"{model_information}\n\n"
        f"---\n\n"
        f"{format_source_status(status)}"
    )

    try:

        issue_url = create_issue(
            f"Günlük bülten - {DATE_TITLE}",
            final_body
        )

    except Exception as error:

        log(f"Issue oluşturulamadı: {error}")

        return

    # 9. E-posta gönderimi

    send_email(
        final_body,
        issue_url
    )

    log("=" * 55)
    log("GÜNLÜK AJAN BAŞARIYLA TAMAMLANDI.")
    log(f"Issue: {issue_url}")
    log("=" * 55)


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        log(f"BEKLENMEYEN HATA: {error}")
        raise
