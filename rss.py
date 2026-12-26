
#!/usr/bin/env python3
"""RSS de Acerinox adaptada a la nueva web (diciembre de 2026).

Lee los sitemaps de noticias de Yoast y las fechas reales de publicación
de cada noticia. Reutiliza el propio rss.xml como caché, conservando el
nombre del archivo y el flujo de trabajo de GitHub ya existente.
"""
from __future__ import annotations

import re
import time
import unicodedata
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import urllib.request
import urllib.error


BASE = "https://www.acerinox.com"
ROBOTS = BASE + "/robots.txt"
SITEMAP_INDEX = BASE + "/sitemap_index.xml"
NEWS_PATH = "/sala-de-prensa/noticias-y-comunicados/"
OLD_NEWS_PATH = "/es/comunicacion/noticias/"
NEWS_URL = BASE + NEWS_PATH + "categoria/corporativa/"
SELF_URL = "https://raw.githubusercontent.com/plis2100/acerinox-noticias-rss/main/rss.xml"
RSS_FILE = Path(__file__).resolve().parent / "rss.xml"
FEED_TITLE = "Últimas noticias de Acerinox"
USER_AGENT = "AcerinoxNewsRSS/2.0 (lector personal de noticias)"
MAX_ITEMS = 30
MAX_ARTICLES_PER_RUN = 75
MIN_INTERVAL = 1.2
UTC = timezone.utc
MADRID = ZoneInfo("Europe/Madrid")
CACHE_NS = "urn:acerinox-news-rss:cache:v1"
ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("ax", CACHE_NS)
ET.register_namespace("atom", ATOM_NS)


class SourceError(RuntimeError):
    pass


class AccessLimited(SourceError):
    pass


def texto(s):
    return " ".join(str(s or "").split())


def safe_xml(s):
    return "".join(c for c in str(s or "") if c in "\t\n\r" or
                   0x20 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD or
                   0x10000 <= ord(c) <= 0x10FFFF)


def name(e):
    return e.tag.rsplit("}", 1)[-1]


def child_text(element, tag):
    return next((texto(e.text) for e in element if name(e) == tag), "")


def parse_date(s):
    s = texto(s)
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(s)
        except (ValueError, TypeError, OverflowError):
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=MADRID)
    return d.astimezone(UTC)


def now():
    return datetime.now(UTC).replace(microsecond=0)


def url_oficial(url):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname in {"www.acerinox.com", "acerinox.com"}
                and not p.username and not p.password and p.port in (None, 443))
    except ValueError:
        return False


def canonical_news(url):
    """Sólo noticias españolas, nunca categorías, páginas o medios externos."""
    if not url_oficial(url):
        return ""
    p = urlsplit(url)
    if not p.path.startswith(NEWS_PATH):
        return ""
    slug = p.path[len(NEWS_PATH):].strip("/")
    if not slug or "/" in slug or slug == "index.html":
        return ""
    if re.fullmatch(r"plantilla(?:-\d+)?", slug, re.I):
        return ""
    return BASE + NEWS_PATH + slug + "/"


def slug_key(url):
    """Relaciona enlaces de la web anterior con sus nuevas URL, si coinciden."""
    path = unquote(urlsplit(url).path)
    slug = path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"\.html?$", "", slug, flags=re.I)
    slug = re.sub(r"-\d{5}$", "", slug)
    slug = "".join(c for c in unicodedata.normalize("NFKD", slug.lower())
                   if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", slug)


def warning(message):
    print("AVISO: " + message)


class HTTP:
    def __init__(self):
        self.last = 0.0
        self.robots = None

    def get(self, url, *, check_robots=True):
        if not url_oficial(url):
            raise SourceError("URL fuera del dominio oficial.")
        if check_robots and self.robots and not self.robots.can_fetch(USER_AGENT, url):
            raise AccessLimited("robots.txt no permite consultar " + url)
        for attempt in range(2):
            delay = MIN_INTERVAL - (time.monotonic() - self.last)
            if delay > 0:
                time.sleep(delay)
            self.last = time.monotonic()
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                        "Accept-Language": "es"})
            try:
                with urllib.request.urlopen(req, timeout=30) as reply:
                    if not url_oficial(reply.geturl()):
                        raise SourceError("Redirección fuera del dominio de Acerinox.")
                    payload = reply.read(8 * 1024 * 1024 + 1)
                    if len(payload) > 8 * 1024 * 1024:
                        raise SourceError("Respuesta demasiado grande: " + url)
                    return payload
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403, 429):
                    raise AccessLimited(f"Acerinox respondió HTTP {exc.code}; no se insiste.") from None
                if exc.code in (500, 502, 503, 504) and attempt == 0:
                    time.sleep(2)
                    continue
                raise SourceError(f"HTTP {exc.code}: {url}") from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise SourceError("Error de conexión en " + url) from exc
        raise SourceError("No se pudo consultar " + url)

    def iniciar(self):
        raw = self.get(ROBOTS, check_robots=False)
        lines = raw.decode("utf-8-sig", "replace").splitlines()
        self.robots = RobotFileParser()
        self.robots.parse(lines)
        indicados = [line.split(":", 1)[1].strip() for line in lines
                     if line.lower().startswith("sitemap:")]
        return [s for s in indicados if url_oficial(s)] or [SITEMAP_INDEX]


def parse_xml(raw):
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise SourceError("La fuente no ha devuelto un sitemap XML válido.") from exc


def obtener_enlaces(http, sitemaps):
    """Lee el sitemap oficial de entradas, incluidas posibles páginas adicionales."""
    pending = list(sitemaps)
    done = set()
    urls = {}
    while pending:
        sitemap = pending.pop(0)
        if sitemap in done:
            continue
        if len(done) >= 20:
            raise SourceError("Demasiados sitemaps; se detiene por prudencia.")
        done.add(sitemap)
        root = parse_xml(http.get(sitemap))
        if name(root) == "sitemapindex":
            for entry in root:
                if name(entry) != "sitemap":
                    continue
                loc = child_text(entry, "loc")
                if not url_oficial(loc):
                    continue
                fname = urlsplit(loc).path.rsplit("/", 1)[-1]
                # Yoast usa post-sitemap.xml, post-sitemap2.xml, etc.
                if re.fullmatch(r"(?:post|news|noticias(?:-y-comunicados)?)-sitemap\d*\.xml", fname, re.I):
                    pending.append(loc)
        elif name(root) == "urlset":
            for entry in root:
                if name(entry) != "url":
                    continue
                link = canonical_news(child_text(entry, "loc"))
                if not link:
                    continue
                modified = child_text(entry, "lastmod")
                if link not in urls or modified > urls[link]:
                    urls[link] = modified
        else:
            raise SourceError("El XML no es un sitemap reconocido: " + sitemap)
    if not urls:
        raise SourceError("No se encontraron URL de noticias en el nuevo sitemap.")
    return urls


class ArticleMeta(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.canonical = ""
        self.main_depth = 0
        self.in_h1 = False
        self.h1 = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "main":
            self.main_depth += 1
        if tag == "h1" and self.main_depth and not self.h1:
            self.in_h1 = True
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            content = a.get("content") or ""
            if key and content:
                self.meta.setdefault(key, content)
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            self.canonical = a.get("href") or ""

    def handle_endtag(self, tag):
        if tag == "h1":
            self.in_h1 = False
        if tag == "main":
            self.main_depth = max(0, self.main_depth - 1)

    def handle_data(self, data):
        if self.in_h1:
            self.h1.append(data)


def leer_articulo(raw, enlace, modified):
    parser = ArticleMeta()
    parser.feed(raw.decode("utf-8-sig", "replace"))
    parser.close()
    if parser.canonical:
        actual = canonical_news(urljoin(enlace, parser.canonical))
        if actual != enlace:
            raise SourceError("La noticia tiene una URL canónica distinta: " + enlace)
    title = texto(" ".join(parser.h1)) or texto(parser.meta.get("og:title"))
    title = re.sub(r"\s*[-|–]\s*Acerinox(?:\s+SA|\s+S\.A\.)?\s*$", "", title, flags=re.I)
    published = parse_date(parser.meta.get("article:published_time"))
    if not title or not published:
        raise SourceError("Noticia sin título o fecha de publicación verificable: " + enlace)
    if published > now() + timedelta(days=1):
        raise SourceError("Fecha futura inesperada: " + enlace)
    return {"link": enlace, "title": title, "published": published.isoformat(),
            "modified": modified, "guid": enlace}


def leer_anterior(path):
    """Lee RSS anterior y caché embebida; compatible con la versión antigua."""
    if not path.exists():
        return {}, {}, False, ""
    try:
        root = ET.parse(path).getroot()
        channel = root.find("channel")
        if channel is None or root.tag != "rss":
            raise ValueError("No es RSS 2.0")
        previous_guids = {}
        for item in channel.findall("item"):
            link = item.findtext("link", "")
            guid = item.findtext("guid", "") or link
            key = slug_key(link)
            if key and guid:
                previous_guids[key] = guid
        cache = {}
        container = channel.find(f"{{{CACHE_NS}}}cache")
        if container is not None:
            for record in container.findall(f"{{{CACHE_NS}}}record"):
                link = canonical_news(record.get("link", ""))
                title = record.get("title", "")
                published = parse_date(record.get("published", ""))
                if link and title and published:
                    cache[link] = {"link": link, "title": title,
                                   "published": published.isoformat(),
                                   "modified": record.get("modified", ""),
                                   "guid": record.get("guid", "") or link}
                    previous_guids.setdefault(slug_key(link), cache[link]["guid"])
        return cache, previous_guids, bool(channel.findall("item")), channel.findtext("lastBuildDate", "")
    except (ET.ParseError, OSError, ValueError):
        warning("El RSS anterior no se pudo leer; no se considerará una caché válida.")
        return {}, {}, False, ""


def actualizar(http, links, cache, previous_guids):
    output = {u: dict(r) for u, r in cache.items() if u in links}
    ordered = sorted(links.items(), key=lambda p: (p[1], p[0]), reverse=True)
    attempted = 0
    failed = []
    reused = 0
    for link, modified in ordered:
        old = cache.get(link)
        if old and modified and old["modified"] == modified:
            reused += 1
            continue
        if attempted >= MAX_ARTICLES_PER_RUN:
            warning("Límite de consultas de noticias alcanzado; continuará en próximas ejecuciones.")
            break
        attempted += 1
        try:
            record = leer_articulo(http.get(link), link, modified)
        except AccessLimited:
            raise
        except SourceError as exc:
            failed.append(link)
            warning(str(exc))
            # Conserva el dato válido anterior y reintentará en otro ciclo.
            continue
        record["guid"] = (old or {}).get("guid") or previous_guids.get(slug_key(link)) or link
        output[link] = record
    print(f"Sitemap: {len(links)} noticias españolas; {attempted} consultas; "
          f"{reused} datos reutilizados; {len(failed)} incidencias.")
    if not output:
        raise SourceError("No se encontraron noticias con fecha de publicación válida.")
    return output


def crear_rss(cache, last_build):
    root = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(root, "channel")
    fields = {
        "title": FEED_TITLE,
        "link": NEWS_URL,
        "description": "Nuevas noticias corporativas publicadas por Acerinox.",
        "language": "es",
        "lastBuildDate": last_build,
    }
    for k, v in fields.items():
        ET.SubElement(channel, k).text = safe_xml(v)
    ET.SubElement(channel, f"{{{ATOM_NS}}}link", {
        "href": SELF_URL, "rel": "self", "type": "application/rss+xml"})
    # La caché permanece dentro del mismo rss.xml: no hace falta tocar el workflow.
    cached = ET.SubElement(channel, f"{{{CACHE_NS}}}cache")
    for link, r in sorted(cache.items()):
        ET.SubElement(cached, f"{{{CACHE_NS}}}record", {
            k: safe_xml(r[k]) for k in ("link", "title", "published", "modified", "guid")})
    items = sorted(cache.values(), key=lambda r: (r["published"], r["link"]), reverse=True)
    seen_guids = set()
    count = 0
    for r in items:
        if r["guid"] in seen_guids:
            continue
        seen_guids.add(r["guid"])
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = safe_xml(r["title"])
        ET.SubElement(item, "link").text = r["link"]
        ET.SubElement(item, "guid", {
            "isPermaLink": "true" if r["guid"] == r["link"] else "false"}).text = safe_xml(r["guid"])
        ET.SubElement(item, "pubDate").text = format_datetime(parse_date(r["published"]), usegmt=True)
        ET.SubElement(item, "description").text = "Noticia publicada en la web oficial de Acerinox."
        count += 1
        if count >= MAX_ITEMS:
            break
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), count


def main():
    cache, previous_guids, has_old, old_build = leer_anterior(RSS_FILE)
    try:
        client = HTTP()
        sitemaps = client.iniciar()
        links = obtener_enlaces(client, sitemaps)
        data = actualizar(client, links, cache, previous_guids)
    except SourceError as exc:
        warning(str(exc))
        if has_old:
            print("Se conserva rss.xml sin cambios. No se publica un feed vacío.")
            return 0
        print("ERROR: No existe un RSS anterior válido para conservar.", file=sys.stderr)
        return 1
    # No modifica el RSS si no hay cambios: evita commits inútiles y mantiene los GUID.
    payload, count = crear_rss(data, old_build or format_datetime(now(), usegmt=True))
    if RSS_FILE.exists() and RSS_FILE.read_bytes() == payload:
        print(f"Sin novedades; RSS válida con {count} noticias.")
        return 0
    payload, count = crear_rss(data, format_datetime(now(), usegmt=True))
    ET.fromstring(payload)
    temp = RSS_FILE.with_suffix(".xml.tmp")
    temp.write_bytes(payload)
    temp.replace(RSS_FILE)
    print(f"RSS de Acerinox actualizada con {count} noticias.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

