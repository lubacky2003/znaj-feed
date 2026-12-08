#!/usr/bin/env python3
"""
Агрегатор новин -> один RSS (news_feed.xml).

Використання:
    python feedgen/build.py --config sources.yaml --out site
    python feedgen/build.py --only suspilne --debug     # перевірити одне джерело

Стан (вже зібрані новини) зберігається в <out>/state/items.json,
тож повний текст кожної статті завантажується лише один раз.
"""
from __future__ import annotations

import argparse
import signal
import copy
import hashlib
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from lxml import etree

try:
    import trafilatura
except ImportError:  # trafilatura необов'язковий
    trafilatura = None

log = logging.getLogger("feedgen")


class FetchTimeout(Exception):
    pass


def _fetch_alarm(signum, frame):
    raise FetchTimeout()

NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "media": "http://search.yahoo.com/mrss/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "atom": "http://www.w3.org/2005/Atom",
}
IMG_EXT_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif",
}
UTC = timezone.utc
STATE_VERSION = 4   # збільшити - і всі збережені новини перезберуться з новою очисткою
MERGE_LIST_KEYS = {"strip_phrases", "strip_regex", "cut_after", "remove_selectors",
                   "exclude_image_patterns", "exclude_url_patterns", "junk_class_patterns",
                   "remove_text_regex", "exclude_keywords", "image_rewrite"}
BUILTIN_DEFAULTS = {
    "enabled": True, "type": "rss", "max_items": 15, "full_text": True,
    "content_selector": "", "title_selector": "", "image_selector": "",
    "remove_selectors": ["script", "style", "noscript", "form"],
    "strip_phrases": [], "strip_regex": [], "include_keywords": [],
    "exclude_keywords": [], "exclude_url_patterns": [], "min_text_length": 300,
    "categories": [], "links_nofollow": True, "remove_links": False,
    "timeout": 20, "delay": 0.5, "encoding": "",
    # [regex, заміна] для URL картинок: просимо у CDN донора більшу версію (Discover хоче >=1200px)
    "image_rewrite": [
        [r"(static\.dw\.com/image/\d+)_(?:6|105|303|304|401|403|604|605)\.(jpg|jpeg|webp|png)", r"\1_606.\2"],
    ],
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
}


# ---------------------------------------------------------------- utils
def now() -> datetime:
    return datetime.now(UTC)


def parse_date(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, time.struct_time):
        return datetime(*value[:6], tzinfo=UTC)
    try:
        dt = dateparser.parse(str(value), dayfirst=True)
    except (ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        # дати без зони вважаємо київським часом
        dt = dt.replace(tzinfo=ZoneInfo("Europe/Kyiv"))  # з урахуванням літнього часу
    return dt.astimezone(UTC)


def img_type(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext, t in IMG_EXT_TYPES.items():
        if path.endswith(ext):
            return t
    return "image/jpeg"


def clean_url(url: str) -> str:
    url = url.strip()
    # прибираємо utm-мітки
    url = re.sub(r"([?&])utm_[^=&]+=[^&]*", r"\1", url)
    return url.rstrip("?&")


def guid_for(url: str) -> str:
    return clean_url(url)


class Fetcher:
    def __init__(self):
        self.session = requests.Session()

    MAX_BYTES = 6 * 1024 * 1024

    def get(self, url: str, src: dict) -> requests.Response:
        """Жорсткий ліміт часу на все завантаження (SIGALRM), зовнішній сторож відновлюється."""
        limit = max(5, int(float(src["timeout"]) * 2))
        prev_handler = signal.signal(signal.SIGALRM, _fetch_alarm)
        prev_left = signal.alarm(0)
        started = time.monotonic()
        signal.alarm(min(limit, prev_left) if prev_left else limit)
        try:
            return self._get(url, src)
        except FetchTimeout:
            if prev_left and time.monotonic() - started >= prev_left - 1:
                raise ItemTimeout()
            raise RuntimeError(f"завантаження довше {limit} с")
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, prev_handler)
            if prev_left:
                signal.alarm(max(1, int(prev_left - (time.monotonic() - started))))

    def _get(self, url: str, src: dict) -> requests.Response:
        timeout = float(src["timeout"])
        r = self.session.get(
            url,
            headers={"User-Agent": src["user_agent"],
                     "Accept-Language": "uk,ru;q=0.8,en;q=0.5"},
            timeout=(10, timeout), stream=True,
        )
        r.raise_for_status()
        # загальний ліміт часу і розміру (timeout у requests - це лише пауза між пакетами)
        started, buf = time.monotonic(), bytearray()
        for chunk in r.iter_content(chunk_size=None):
            buf.extend(chunk)
            if len(buf) > self.MAX_BYTES:
                r.close()
                raise RuntimeError(f"занадто велика сторінка (> {self.MAX_BYTES // 1048576} МБ)")
            if time.monotonic() - started > timeout * 2:
                r.close()
                raise RuntimeError(f"завантаження довше {int(timeout * 2)} с")
        r._content = bytes(buf)
        if src.get("encoding"):
            r.encoding = src["encoding"]
        elif r.encoding and r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return r


class ItemTimeout(Exception):
    pass


def _alarm(signum, frame):
    raise ItemTimeout()


DEADLINE = [float("inf")]  # time.monotonic(), після якого нові статті не беремо


# ---------------------------------------------------------------- config
def load_config(path: Path) -> tuple[dict, list[dict]]:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    feed = cfg.get("feed", {})
    defaults = dict(BUILTIN_DEFAULTS)
    defaults.update(cfg.get("defaults") or {})
    sources = []
    for raw in cfg.get("sources", []):
        src = copy.deepcopy(defaults)
        for k, v in raw.items():
            # списки фільтрів ДОПОВНЮЮТЬ значення з defaults (replace_lists: true - замінюють)
            if k in MERGE_LIST_KEYS and isinstance(v, list) and not raw.get("replace_lists"):
                src[k] = list(src.get(k) or []) + [x for x in v if x not in (src.get(k) or [])]
            else:
                src[k] = v
        if "id" not in src:
            src["id"] = urlparse(src.get("url") or src["urls"][0]).netloc
        src.setdefault("name", src["id"])
        # category_rules: [*набір1, *набір2] -> один плоский список
        flat = []
        for r in src.get("category_rules") or []:
            flat.extend(r if isinstance(r, list) else [r])
        src["category_rules"] = flat
        sources.append(src)
    return feed, sources


def rewrite_img(url: str, rules: list) -> str:
    for pat, rep in rules or []:
        url = re.sub(pat, rep, url)
    return url


# ---------------------------------------------------------------- listing
def list_rss(src: dict, fetcher: Fetcher) -> list[dict]:
    r = fetcher.get(src["url"], src)
    parsed = feedparser.parse(r.content)
    out = []
    for e in parsed.entries:
        link = e.get("link")
        if not link:
            continue
        image = None
        for key in ("media_content", "media_thumbnail"):
            for m in e.get(key, []) or []:
                if m.get("url"):
                    image = m["url"]
                    break
            if image:
                break
        if not image:
            for enc in e.get("enclosures", []) or []:
                if enc.get("type", "").startswith("image") and enc.get("href"):
                    image = enc["href"]
                    break
        content = ""
        if e.get("content"):
            content = e.content[0].get("value", "")
        out.append({
            "link": urljoin(src["url"], link),
            "title": BeautifulSoup(e.get("title", ""), "html.parser").get_text(" ", strip=True),
            "summary": e.get("summary", ""),
            "rss_content": content,
            "date": parse_date(e.get("published_parsed") or e.get("updated_parsed")
                               or e.get("published")),
            "image": image,
        })
    return out


def list_html(src: dict, fetcher: Fetcher) -> list[dict]:
    urls = src.get("urls") or []
    if urls:  # кілька сторінок-списків одного джерела
        out, seen = [], set()
        for u in urls:
            try:
                for it in list_html({**src, "url": u, "urls": []}, fetcher):
                    if it["link"] not in seen:
                        seen.add(it["link"]); out.append(it)
            except Exception as e:  # одна сторінка впала - інші працюють
                log.warning("  %s: %s: %s", src.get("id"), u, e)
        return out
    conf = src.get("list", {})
    r = fetcher.get(src["url"], src)
    soup = BeautifulSoup(r.text, "lxml")
    out, seen = [], set()
    # простий режим: усі посилання сторінки, адреса яких підходить під регулярку (без CSS-селекторів)
    if conf.get("link_regex"):
        rx = re.compile(conf["link_regex"])
        for a in soup.find_all("a", href=True):
            link = urljoin(src["url"], a["href"]).split("#")[0]
            if link in seen or not rx.search(link):
                continue
            title = a.get_text(" ", strip=True)
            if len(title) < int(conf.get("min_title", 20)):
                continue  # посилання-картинки, "Читати далі" тощо
            seen.add(link)
            out.append({"link": link, "title": title, "summary": "", "rss_content": "",
                        "date": None, "image": None})
        return out
    for block in soup.select(conf.get("item_selector", "article")):
        a = block.select_one(conf.get("link_selector", "a")) if conf.get("link_selector", "a") else block
        if a is None or not a.get("href"):
            continue
        link = urljoin(src["url"], a["href"])
        if link in seen:
            continue
        seen.add(link)
        title_el = block.select_one(conf["title_selector"]) if conf.get("title_selector") else None
        title = (title_el or a).get_text(" ", strip=True)
        date = None
        if conf.get("date_selector"):
            d = block.select_one(conf["date_selector"])
            if d is not None:
                date = parse_date(d.get(conf["date_attr"]) if conf.get("date_attr") else d.get_text(" ", strip=True))
        image = None
        if conf.get("image_selector"):
            im = block.select_one(conf["image_selector"])
            if im is not None:
                src_attr = im.get("data-src") or im.get("data-lazy-src") or im.get("src")
                if src_attr:
                    image = urljoin(src["url"], src_attr)
        out.append({"link": link, "title": title, "summary": "", "rss_content": "",
                    "date": date, "image": image})
    return out


# ---------------------------------------------------------------- filters
def text_matches(text: str, words: list[str]) -> bool:
    t = text.lower()
    return any(w.lower() in t for w in words)


def passes_filters(src: dict, entry: dict, text: str = "") -> bool:
    url = entry["link"]
    for pat in src.get("exclude_url_patterns") or []:
        if re.search(pat, url):
            return False
    hay = f"{entry['title']} {BeautifulSoup(entry.get('summary') or '', 'html.parser').get_text(' ')} {text}"
    if src.get("exclude_keywords") and text_matches(hay, src["exclude_keywords"]):
        return False
    if src.get("include_keywords") and not text_matches(hay, src["include_keywords"]):
        return False
    return True


def _rule_hit(rule: dict, text: str, link: str = "") -> bool:
    """keywords - без урахування регістру; keywords_cs - з урахуванням (назви клубів: Рух, Колос);
    url - регулярки для адреси статті (рубрика в URL: /politics/, /lite/stars/)."""
    t = text.lower()
    hit = any(k.lower() in t for k in rule.get("keywords") or []) \
        or any(re.search(rf"(?<!\w){re.escape(k)}(?!\w)", text) for k in rule.get("keywords_cs") or []) \
        or bool(link and any(re.search(u, link) for u in rule.get("url") or []))
    if not hit:
        return False
    return not any(k.lower() in t for k in rule.get("exclude") or [])


def match_categories(src: dict, title: str, summary: str, link: str = "") -> list[str] | None:
    """Категорії за правилами category_rules.
    Спочатку шукаємо збіг у заголовку, потім в описі.
    None = новину треба відкинути (require_category: true і жодне правило не спрацювало)."""
    base = list(src.get("categories") or [])
    rules = src.get("category_rules") or []
    if not rules:
        return base
    summary_text = BeautifulSoup(summary or "", "html.parser").get_text(" ")
    for hay in (title, f"{title} {summary_text}"):
        hits = [r["category"] for r in rules if _rule_hit(r, hay, link)]
        if hits:
            if not src.get("multi_category", False):
                hits = hits[:1]
            out = list(base)
            for h in hits:  # category може бути рядком або списком
                for c in (h if isinstance(h, list) else [h]):
                    if c not in out:
                        out.append(c)
            return out
    return None if src.get("require_category", False) else base


# ---------------------------------------------------------------- extraction
def absolutize(soup: BeautifulSoup, base: str) -> None:
    for img in soup.find_all("img"):
        s = img.get("data-src") or img.get("data-lazy-src") or img.get("data-original") or img.get("src")
        if not s or s.startswith("data:"):
            img.decompose()
            continue
        attrs = {"src": urljoin(base, s), "alt": img.get("alt", "")}
        img.attrs = attrs
    for a in soup.find_all("a"):
        if a.get("href"):
            a["href"] = urljoin(base, a["href"])


# класи/id службових блоків: реклама, схожі статті, поділитися, автор, теги, коментарі...
JUNK_ATTR_RE = re.compile(
    r"(^|[\s_-])("
    r"ad|ads|adv|advert\w*|banner\w*|sponsor\w*|promo\w*|teaser\w*|outbrain|taboola|"
    r"related|recommend\w*|read-?more|readmore|also|more-news|other-news|similar|popular|"
    r"most-?read|trending|next-?up|latest|news-?list|"
    r"share\w*|social\w*|subscribe\w*|newsletter\w*|telegram|follow|"
    r"author\w*|byline|bio|avatar|tags?|tag-list|breadcrumbs?|comments?|disqus|rating|"
    r"nav\w*|menu|sidebar|widget\w*|footer|header|cookie\w*|consent|modal|popup|"
    r"bet\w*|bookmaker|odds|caption|credit\w*|copyright|video\w*|player|embed\w*|gallery-nav"
    r")([\s_-]|$)", re.I)

# слова всередині тексту (імена-посилання, виділення) ніколи не видаляємо як "службові"
INLINE_TAGS = {"a", "span", "strong", "em", "b", "i", "u", "abbr", "mark", "small", "sup", "sub", "time"}

JUNK_TAGS = ["script", "style", "noscript", "iframe", "video", "audio", "svg", "button",
             "form", "input", "select", "nav", "footer", "header", "aside", "template", "object"]


def preclean_page(soup: BeautifulSoup, src: dict) -> None:
    """Чистимо всю сторінку ДО виділення тексту."""
    for t in soup.find_all(JUNK_TAGS):
        t.decompose()
    body = soup.body or soup
    total = len(body.get_text(" ", strip=True)) or 1
    extra = [re.compile(p, re.I) for p in src.get("junk_class_patterns") or []]
    for el in body.find_all(True):
        if getattr(el, "decomposed", False) or el.name in ("html", "body", "main", "article") \
                or el.name in INLINE_TAGS:
            continue
        attrs = " ".join(el.get("class") or []) + " " + (el.get("id") or "")
        if not attrs.strip():
            continue
        if JUNK_ATTR_RE.search(attrs) or any(r.search(attrs) for r in extra):
            # захист: не видаляти блок, що містить більшість тексту сторінки
            if len(el.get_text(" ", strip=True)) < total * 0.4:
                el.decompose()


def _is_link_only(el) -> bool:
    txt = el.get_text(" ", strip=True)
    if not txt:
        return False
    link_txt = " ".join(a.get_text(" ", strip=True) for a in el.find_all("a"))
    return len(link_txt) >= len(txt) * 0.8


def sanitize(html: str, src: dict, base: str, title: str = "") -> str:
    soup = BeautifulSoup(html, "lxml")
    body = soup.body or soup
    for t in body.find_all(JUNK_TAGS):
        t.decompose()
    for sel in src.get("remove_selectors") or []:
        for el in body.select(sel):
            # [class*='tags'] тощо не повинні зачіпати посилання-імена в тексті
            if el.name in INLINE_TAGS and sel.startswith("[class"):
                continue
            el.decompose()
    absolutize(body, base)

    # 1. обрізаємо все, починаючи з заголовка "Читайте також", "Related Articles"...
    cut = [p.lower() for p in src.get("cut_after") or []]
    if cut:
        for el in body.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "strong", "span"]):
            if getattr(el, "decomposed", False):
                continue
            txt = el.get_text(" ", strip=True).lower().rstrip(":").strip()
            if not txt or len(txt) >= 60:
                continue
            m = next((c for c in cut if txt.startswith(c)), None)
            if m is None:
                continue
            # "Читайте також: <посилання>" усередині тексту - видаляємо тільки цей рядок
            if el.find("a") is not None or len(txt) > len(m) + 3:
                el.decompose()
                continue
            if True:  # заголовок блоку ("Схожі новини") - ріжемо від нього до кінця
                node = el
                while node.parent is not None and node.parent is not body and \
                        len(node.parent.get_text(strip=True)) == len(node.get_text(strip=True)):
                    node = node.parent
                total = len(body.get_text(strip=True)) or 1
                before = sum(len(s.strip()) for s in node.find_all_previous(string=True))
                if before > total * 0.3:   # блок у нижній частині - ріжемо все після нього
                    for sib in list(node.find_next_siblings()):
                        sib.decompose()
                    node.decompose()
                    break
                node.decompose()

    # 2б. видаляємо фрагменти тексту (згадки джерела: "- повідомляє Sport.ua" тощо)
    rtr = [re.compile(r, re.I) for r in src.get("remove_text_regex") or []]
    if rtr:
        for node in body.find_all(string=True):
            new_txt = str(node)
            for r in rtr:
                new_txt = r.sub("", new_txt)
            if new_txt != str(node):
                node.replace_with(new_txt)

    # 2. абзаци з промо-фразами
    phrases = [p.lower() for p in src.get("strip_phrases") or []]
    regexes = [re.compile(r, re.I) for r in src.get("strip_regex") or []]
    if phrases or regexes:
        for el in body.find_all(["p", "li", "blockquote", "h2", "h3", "h4", "h5", "strong", "em", "div"]):
            if getattr(el, "decomposed", False):
                continue
            # обгортки з абзацами всередині не чіпаємо - лише кінцеві блоки
            if el.name in ("div", "blockquote", "li") and el.find(["p", "div", "ul", "ol", "table", "h2", "h3", "h4"]):
                continue
            txt = el.get_text(" ", strip=True)
            if not txt or len(txt) > 400:
                continue
            low = txt.lower()
            if any(p in low for p in phrases) or any(r.search(txt) for r in regexes):
                el.decompose()

    # 3. заголовок статті в тексті (h1 і повтор заголовка)
    for h in body.find_all("h1"):
        h.decompose()
    if title:
        tnorm = re.sub(r"\W+", "", title.lower())
        for el in body.find_all(["h2", "h3", "p"], limit=3):
            if re.sub(r"\W+", "", el.get_text().lower()) == tnorm:
                el.decompose()

    # 4. абзаци/списки, що складаються лише з посилань ("Читайте: ...", блоки схожих новин)
    if src.get("remove_link_blocks", True):
        for el in body.find_all(["p", "li", "div", "h3", "h4"]):
            if getattr(el, "decomposed", False):
                continue
            if el.find("img"):
                continue
            if _is_link_only(el) and len(el.get_text(strip=True)) < 250:
                el.decompose()
        for lst in body.find_all(["ul", "ol"]):
            if getattr(lst, "decomposed", False):
                continue
            items = lst.find_all("li")
            if items and sum(_is_link_only(li) for li in items) >= len(items) * 0.6:
                lst.decompose()

    # 5. підписи до фото, джерела фото
    if src.get("remove_captions", True):
        for el in body.find_all(["figcaption", "cite", "small"]):
            el.decompose()
        for img in body.find_all("img"):
            img["alt"] = ""
    for fig in body.find_all("figure"):
        fig.unwrap()

    # 6. сміттєві картинки: логотипи, аватари авторів, іконки, шаблони
    img_pats = [re.compile(p, re.I) for p in src.get("exclude_image_patterns") or []]
    for img in body.find_all("img"):
        s = img.get("src", "")
        if any(r.search(s) for r in img_pats):
            img.decompose()

    # 7. посилання
    src_host = urlparse(base).netloc.replace("www.", "")
    for a in body.find_all("a"):
        href = a.get("href", "")
        host = urlparse(href).netloc.replace("www.", "")
        if src.get("remove_links") or not href or href.startswith("#") \
                or (src.get("unwrap_internal_links", True) and (not host or host == src_host)):
            a.unwrap()   # внутрішні посилання сайту-джерела -> звичайний текст
            continue
        if src.get("links_nofollow", True):
            a["rel"] = "nofollow noopener"
            a["target"] = "_blank"

    # 8. атрибути
    keep = {"a": {"href", "rel", "target"}, "img": {"src", "alt"},
            "td": {"colspan", "rowspan"}, "th": {"colspan", "rowspan"}}
    for el in body.find_all(True):
        allowed = keep.get(el.name, set())
        el.attrs = {k: v for k, v in el.attrs.items() if k in allowed}

    # 9. div/span -> прибираємо обгортки, порожні теги
    for el in body.find_all(["span", "section", "article", "main", "font"]):
        el.unwrap()
    for el in body.find_all(["p", "div", "li", "ul", "ol", "h2", "h3", "h4", "strong", "em", "b", "i", "blockquote"]):
        if not el.get_text(strip=True) and not el.find("img"):
            el.decompose()

    html = "".join(str(c) for c in body.contents) if body.name in ("body", "[document]") else str(body)
    html = re.sub(r"(\s*<br/?>\s*){2,}", "<br/>", html)
    return html.strip()


def extract_article(src: dict, entry: dict, fetcher: Fetcher) -> dict:
    """Повертає {'content', 'images', 'title', 'date', 'status'}"""
    res = {"content": "", "images": [], "title": None, "date": None, "status": "skipped"}
    try:
        r = fetcher.get(entry["link"], src)
    except Exception as exc:  # noqa: BLE001
        log.warning("  ! %s: %s", entry["link"], exc)
        res["status"] = "error"
        return res
    page = r.text
    soup = BeautifulSoup(page, "lxml")

    # головне фото
    main_img = None
    if src.get("image_selector"):
        el = soup.select_one(src["image_selector"])
        if el is not None:
            main_img = el.get("content") or el.get("data-src") or el.get("src")
    if not main_img:
        og = soup.select_one("meta[property='og:image']") or soup.select_one("meta[name='twitter:image']")
        if og is not None:
            main_img = og.get("content")
    if main_img and not any(re.search(p, main_img, re.I) for p in src.get("exclude_image_patterns") or []):
        res["images"].append(urljoin(entry["link"], main_img))

    if src.get("title_selector"):
        t = soup.select_one(src["title_selector"])
        if t is not None:
            res["title"] = t.get_text(" ", strip=True)

    if src.get("date_page_selector"):
        d = soup.select_one(src["date_page_selector"])
        if d is not None:
            res["date"] = parse_date(d.get("content") or d.get("datetime") or d.get_text(" ", strip=True))
    if not res["date"]:
        m = soup.select_one("meta[property='article:published_time']")
        if m is not None:
            res["date"] = parse_date(m.get("content"))

    preclean_page(soup, src)
    raw = ""
    if src.get("content_selector"):
        for sel in [x.strip() for x in src["content_selector"].split("||")]:
            el = soup.select_one(sel)
            if el is not None:
                raw = str(el)
                break
    if not raw and trafilatura is not None:
        raw = trafilatura.extract(str(soup), url=entry["link"], output_format="html",
                                  include_images=True, include_links=True,
                                  include_tables=True, favor_precision=True) or ""
    if not raw:
        res["status"] = "failed"
        return res

    html = sanitize(raw, src, entry["link"], entry.get("title", ""))
    text_len = len(BeautifulSoup(html, "lxml").get_text(" ", strip=True))
    if text_len < int(src.get("min_text_length", 0)):
        res["status"] = "short"
        return res
    res["content"] = html
    for img in BeautifulSoup(html, "lxml").find_all("img"):
        if img.get("src") and img["src"] not in res["images"]:
            res["images"].append(img["src"])
    res["status"] = "ok"
    return res


def make_summary(html: str, limit: int = 300) -> str:
    text = BeautifulSoup(html or "", "lxml").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",.;:-") + "…"


# ---------------------------------------------------------------- дублі між джерелами
STOP = set("""що як але для про при від після через щодо його її їх вже ще також який яка яке які цей ця це ці той та те ті там тут коли якщо тому бути було буде може може має мали понад the and for with from that this was were has have will after over into about their they del los las con por para una que der die das und mit von les des pour avec dans sur""".split())


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[^\W\d_]{3,}|\d+", (text or "").lower())
    # грубий стемінг: перші 5 літер - "Шахтар/Шахтаря/Шахтарем" стають одним словом
    return [w[:5] if not w.isdigit() else w for w in words if w not in STOP]


def _shingles(tokens: list[str], n: int = 3) -> set:
    return {" ".join(tokens[i:i + n]) for i in range(max(0, len(tokens) - n + 1))}


def _entities(text: str) -> set:
    """Імена, назви команд, абревіатури і числа."""
    ents = set()
    for sent in re.split(r"[.!?:;\n]+", text or ""):
        words = re.findall(r"[^\W_]+", sent)
        for i, w in enumerate(words):
            if w.isdigit():
                if w not in ("1", "2", "3") or len(words) < 3:
                    ents.add(w)
            elif w[0].isupper() and len(w) >= 3 and w.lower() not in STOP:
                ents.add(w.lower()[:4])
    return ents


def fingerprint(title: str, text: str) -> dict:
    plain = BeautifulSoup(text or "", "lxml").get_text(" ")
    tt = [w[:4] for w in _tokens(title)]
    bt = _tokens(plain)[:150]
    return {"t": sorted(set(tt)), "s": sorted(_shingles(bt)),
            "e": sorted(_entities(title))}


def is_duplicate(fp: dict, state: dict, cfg: dict, now_dt: datetime, own_source: str = "") -> str | None:
    """Повертає guid схожої новини, якщо така вже є у фіді."""
    window = timedelta(hours=float(cfg.get("window_hours", 36)))
    t_thr = float(cfg.get("title_threshold", 0.6))
    s_thr = float(cfg.get("text_threshold", 0.3))
    ft, fs = set(fp["t"]), set(fp["s"])
    for gid, it in state.items():
        if cfg.get("other_sources_only", False) and it.get("source_id") == own_source:
            continue
        try:
            if now_dt - datetime.fromisoformat(it["date"]) > window:
                continue
        except (KeyError, ValueError):
            continue
        ofp = it.get("fp")
        if not ofp:
            continue
        ot, os_ = set(ofp["t"]), set(ofp["s"])
        fe, oe = set(fp.get("e") or []), set(ofp.get("e") or [])
        tj = len(ft & ot) / len(ft | ot) if ft and ot else 0
        # у кожної новини є свої імена/числа, яких немає в іншій -> різні події (Арсенал-Челсі vs Ліверпуль-Челсі)
        conflict = bool(fe - oe) and bool(oe - fe)
        if len(ft) >= 4 and len(ot) >= 4 and tj >= t_thr and (not conflict or tj >= 0.85):
            return gid
        # ті самі імена/команди/числа + схожий заголовок.
        # Якщо в обох новинах є "свої" імена (Арсенал-Челсі vs Ліверпуль-Челсі, 15-й vs 16-й тур) - це різні новини.
        common = fe & oe
        if len(common) >= 2 and tj >= float(cfg.get("entity_title_threshold", 0.25)):
            subset = fe <= oe or oe <= fe
            if subset or len(common) / len(fe | oe) >= float(cfg.get("entity_threshold", 0.75)):
                return gid
        if len(fs) >= 10 and len(os_) >= 10:
            c = len(fs & os_) / min(len(fs), len(os_))
            if c >= s_thr:
                return gid
    return None


# ---------------------------------------------------------------- per source
def process_source(src: dict, state: dict, rejected: dict, fetcher: Fetcher,
                   max_age: timedelta, dedup: dict | None = None, stats: dict | None = None) -> int:
    dedup = dedup or {}
    stats = stats if stats is not None else {}
    lister = list_html if src.get("type") == "html" else list_rss
    entries = lister(src, fetcher)
    log.info("[%s] у списку: %d", src["id"], len(entries))
    added = 0
    for entry in entries[: int(src.get("max_items", 15))]:
        entry["link"] = clean_url(entry["link"])
        gid = guid_for(entry["link"])
        if gid in state or gid in rejected:
            continue
        if entry["date"] and now() - entry["date"] > max_age:
            continue
        if not passes_filters(src, entry):
            log.debug("  - фільтр: %s", entry["title"])
            rejected[gid] = now().isoformat()
            continue
        cats = match_categories(src, entry["title"], entry.get("summary") or "", entry["link"])
        if cats is None:
            log.debug("  - без категорії: %s", entry["title"])
            rejected[gid] = now().isoformat()
            continue

        # дубль за заголовком - ще до завантаження статті
        if dedup.get("enabled", True):
            dup = is_duplicate(fingerprint(entry["title"], entry.get("summary") or ""), state, dedup, now(), src["id"])
            if dup:
                log.info("  = дубль: %s  ~  %s", entry["title"][:70], state[dup]["title"][:70])
                rejected[gid] = now().isoformat()
                stats["duplicates"] = stats.get("duplicates", 0) + 1
                continue

        if time.monotonic() > DEADLINE[0]:
            log.warning("[%s] вичерпано час запуску - решту новин візьмемо наступного разу", src["id"])
            break

        art = {"content": "", "images": [], "title": None, "date": None, "status": "skipped"}
        if src.get("full_text", True):
            signal.signal(signal.SIGALRM, _alarm)
            signal.alarm(int(src.get("item_time_limit", 60)))
            try:
                art = extract_article(src, entry, fetcher)
            except ItemTimeout:
                log.warning("  ! завис на статті, пропускаю: %s", entry["link"])
                rejected[gid] = now().isoformat()
                continue
            finally:
                signal.alarm(0)
            time.sleep(float(src.get("delay", 0)))
            if art["status"] == "ok" and (src.get("include_keywords") or src.get("exclude_keywords")):
                if not passes_filters(src, entry, BeautifulSoup(art["content"], "lxml").get_text(" ")):
                    rejected[gid] = now().isoformat()
                    continue

        content = art["content"]
        if not content:
            fallback = entry.get("rss_content") or entry.get("summary") or ""
            content = sanitize(fallback, src, entry["link"], entry["title"]) if fallback else ""
        images = list(art["images"])
        if entry.get("image") and entry["image"] not in images:
            images.insert(0, urljoin(entry["link"], entry["image"]))
        if src.get("image_rewrite"):
            rw = src["image_rewrite"]
            images = list(dict.fromkeys(rewrite_img(u, rw) for u in images))
            content = re.sub(r'(<img\b[^>]*?\bsrc=")([^"]+)', lambda m: m.group(1) + rewrite_img(m.group(2), rw), content)

        fp = fingerprint(art["title"] or entry["title"], content)
        if dedup.get("enabled", True):
            dup = is_duplicate(fp, state, dedup, now(), src["id"])
            if dup:
                log.info("  = дубль за текстом: %s  ~  %s", entry["title"][:70], state[dup]["title"][:70])
                rejected[gid] = now().isoformat()
                stats["duplicates"] = stats.get("duplicates", 0) + 1
                continue

        date = entry["date"] or art["date"] or now()
        if now() - date > max_age:  # стара стаття (дату дізналися лише зі сторінки) - більше не завантажуємо
            rejected[gid] = now().isoformat()
            continue
        item = {
            "guid": gid,
            "link": entry["link"],
            "title": art["title"] or entry["title"],
            "date": date.isoformat(),
            "source_id": src["id"],
            "source_name": src["name"],
            "categories": cats,
            "summary": make_summary(entry.get("summary") or content),
            "content": content,
            "images": images[:10],
            "extraction": art["status"],
            "fetched": now().isoformat(),
            "v": STATE_VERSION,
            "fp": fp,
        }
        state[gid] = item
        added += 1
        log.info("  + %s [%s]", item["title"][:90], art["status"])
    return added


# ---------------------------------------------------------------- output
def build_xml(feed_cfg: dict, items: list[dict]) -> bytes:
    tz = ZoneInfo(feed_cfg.get("timezone") or "Europe/Kyiv")
    for p, uri in NS.items():
        etree.register_namespace(p, uri)
    rss = etree.Element("rss", version="2.0", nsmap=NS)
    ch = etree.SubElement(rss, "channel")

    def sub(parent, tag, text=None, **attrs):
        if ":" in tag:
            p, t = tag.split(":")
            tag = f"{{{NS[p]}}}{t}"
        el = etree.SubElement(parent, tag, **attrs)
        if text is not None:
            el.text = text
        return el

    sub(ch, "title", feed_cfg.get("title", "News feed"))
    sub(ch, "link", feed_cfg.get("link", ""))
    sub(ch, "description", feed_cfg.get("description", ""))
    sub(ch, "language", feed_cfg.get("language", "uk"))
    sub(ch, "lastBuildDate", format_datetime(now().astimezone(tz)))
    sub(ch, "ttl", str(feed_cfg.get("ttl", 5)))
    sub(ch, "generator", "news-feed-aggregator/1.0")
    if feed_cfg.get("self_url"):
        sub(ch, "atom:link", href=feed_cfg["self_url"], rel="self", type="application/rss+xml")

    for it in items:
        i = sub(ch, "item")
        sub(i, "title", it["title"])
        sub(i, "link", it["link"])
        sub(i, "guid", it["guid"], isPermaLink="true")
        sub(i, "pubDate", format_datetime(datetime.fromisoformat(it["date"]).astimezone(tz)))
        sub(i, "dc:creator", it["source_name"])
        sub(i, "source", it["source_name"], url=it["link"])
        for c in it.get("categories", []):
            sub(i, "category", c)
        sub(i, "category", f"source:{it['source_id']}")
        sub(i, "category", f"extraction:{it['extraction']}")

        img = it["images"][0] if it.get("images") else None
        desc = (f'<p><img alt="" src="{img}"/></p>' if img else "") + f"<p>{it['summary']}</p>"
        d = sub(i, "description")
        d.text = etree.CDATA(desc)
        if it.get("content"):
            c = sub(i, "content:encoded")
            c.text = etree.CDATA(it["content"])
        if img:
            sub(i, "enclosure", url=img, type=img_type(img), length="0")
            sub(i, "media:thumbnail", url=img)
        for im in it.get("images", []):
            sub(i, "media:content", url=im, medium="image", type=img_type(im))

    return etree.tostring(rss, xml_declaration=True, encoding="UTF-8", pretty_print=True)


UA_TR = {"а":"a","б":"b","в":"v","г":"h","ґ":"g","д":"d","е":"e","є":"ie","ж":"zh","з":"z","и":"y","і":"i",
         "ї":"i","й":"i","к":"k","л":"l","м":"m","н":"n","о":"o","п":"p","р":"r","с":"s","т":"t","у":"u",
         "ф":"f","х":"kh","ц":"ts","ч":"ch","ш":"sh","щ":"shch","ь":"","ю":"iu","я":"ia","'":"","’":"","ʼ":""}


def slugify(name: str) -> str:
    s = "".join(UA_TR.get(c, c) for c in name.lower())
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "other"


def write_category_feeds(out: Path, feed_cfg: dict, items: list[dict]) -> dict:
    """Окремий фід на кожну рубрику. Новина йде лише в одну - найточнішу (останню в списку)."""
    groups: dict[str, list] = {}
    for it in items:
        cats = it.get("categories") or []
        if not cats:
            continue
        groups.setdefault(cats[-1], []).append(it)
    d = out / "feeds"
    d.mkdir(parents=True, exist_ok=True)
    for f in d.glob("*.xml"):
        f.unlink()
    base = (feed_cfg.get("self_url") or "").rsplit("/", 1)[0]
    index = {}
    for cat, its in sorted(groups.items()):
        slug = slugify(cat)
        cfg = dict(feed_cfg)
        cfg["title"] = f"{feed_cfg.get('title', '')} - {cat}"
        cfg["self_url"] = f"{base}/feeds/{slug}.xml" if base else ""
        (d / f"{slug}.xml").write_bytes(build_xml(cfg, its))
        index[cat] = {"url": cfg["self_url"], "items": len(its)}
    (out / "feeds.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return index


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="sources.yaml")
    ap.add_argument("--out", default="site")
    ap.add_argument("--only", help="id джерела (через кому) - обробити лише їх")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(message)s")

    feed_cfg, sources = load_config(Path(args.config))
    out = Path(args.out)
    state_file = out / "state" / "items.json"
    state: dict = {}
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state пошкоджений - починаємо з нуля")
    state = {k: v for k, v in state.items() if v.get("v") == STATE_VERSION}

    rejected_file = out / "state" / "rejected.json"
    rejected: dict = {}
    if rejected_file.exists():
        try:
            rejected = json.loads(rejected_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            rejected = {}
    if args.only:  # при ручній перевірці джерела - не використовуємо кеш відкинутих
        rejected = {}

    only = set(args.only.split(",")) if args.only else None
    max_age = timedelta(hours=float(feed_cfg.get("max_age_hours", 72)))
    fetcher = Fetcher()
    report = {}
    stats: dict = {}
    DEADLINE[0] = time.monotonic() + float(feed_cfg.get("run_budget_sec", 480))
    for src in sources:
        if only and src["id"] not in only:
            continue
        if time.monotonic() > DEADLINE[0]:
            report[src["id"]] = "skipped: час запуску вичерпано"
            continue
        if not src.get("enabled", True):
            continue
        try:
            report[src["id"]] = process_source(src, state, rejected, fetcher, max_age,
                                               feed_cfg.get("dedup") or {}, stats)
        except Exception as exc:  # noqa: BLE001 - одне джерело не валить увесь фід
            log.error("[%s] ПОМИЛКА: %s", src["id"], exc)
            report[src["id"]] = f"error: {exc}"

    # видаляємо новини вимкнених/видалених джерел і застарілі
    active = {s["id"] for s in sources if s.get("enabled", True)}
    cutoff = now() - max_age
    state = {k: v for k, v in state.items()
             if v["source_id"] in active and datetime.fromisoformat(v["date"]) >= cutoff}
    items = sorted(state.values(), key=lambda x: x["date"], reverse=True)
    items = items[: int(feed_cfg.get("max_items", 200))]
    state = {it["guid"]: it for it in items}

    out.mkdir(parents=True, exist_ok=True)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    rejected = {k: v for k, v in rejected.items() if datetime.fromisoformat(v) >= cutoff}
    rejected_file.write_text(json.dumps(rejected), encoding="utf-8")
    (out / feed_cfg.get("output", "news_feed.xml")).write_bytes(build_xml(feed_cfg, items))
    if feed_cfg.get("category_feeds", False):
        write_category_feeds(out, feed_cfg, items)
    (out / "state" / "last_run.json").write_text(
        json.dumps({"time": now().astimezone(ZoneInfo(feed_cfg.get("timezone") or "Europe/Kyiv")).isoformat(), "added": report, "duplicates": stats.get("duplicates", 0), "total": len(items)},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    (out / ".nojekyll").touch()
    log.info("Готово: %d новин у фіді, нових: %s", len(items), report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
