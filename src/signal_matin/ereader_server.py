"""Serveur local minimal pour retirer l'édition du jour depuis une liseuse.

Le serveur n'expose que les fichiers liseuse générés par Signal Matin. Il ne
sert jamais le dépôt, ``config.yaml`` ou les fichiers de sources.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import secrets
import shutil
import socket
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote, urlsplit
from xml.etree import ElementTree as ET


TOKEN_FILE = ".access-token"
PAIRING_FILE = ".pairing-code.json"
READER_MEDIA_TYPES = {".epub": "application/epub+zip", ".pdf": "application/pdf"}
OPDS_MEDIA_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"
OPDS_PATH = "/opds"


def parse_refresh_time(value: str) -> dt.time:
    """Valide une heure locale au format HH:MM."""
    try:
        parsed = dt.datetime.strptime(value, "%H:%M")
    except ValueError as error:
        raise ValueError("heure attendue au format HH:MM") from error
    return parsed.time()


def ensure_access_token(directory: Path) -> str:
    """Crée une fois un jeton local non versionné, puis le réutilise."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / TOKEN_FILE
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    return token


def ensure_pairing_code(directory: Path, *, lifetime_minutes: int = 60) -> str:
    """Retourne un code court, temporaire et consommable une seule fois."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / PAIRING_FILE
    now = dt.datetime.now(dt.timezone.utc)
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            expires_at = dt.datetime.fromisoformat(str(payload["expires_at"]))
            code = str(payload["code"])
            if expires_at > now and len(code) == 6 and code.isdigit():
                return code
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
    code = f"{secrets.randbelow(1_000_000):06d}"
    payload = {
        "code": code,
        "expires_at": (now + dt.timedelta(minutes=lifetime_minutes)).isoformat(),
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return code


def consume_pairing_code(directory: Path, supplied: str) -> bool:
    path = directory / PAIRING_FILE
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        expires_at = dt.datetime.fromisoformat(str(payload["expires_at"]))
        valid = (
            expires_at > dt.datetime.now(dt.timezone.utc)
            and secrets.compare_digest(str(payload["code"]), supplied)
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        valid = False
    if valid:
        path.unlink(missing_ok=True)
    return valid


def _edition_date(path: Path) -> dt.date | None:
    try:
        return dt.date.fromisoformat(path.name[:10])
    except ValueError:
        return None


def prune_editions(directory: Path, today: dt.date, days: int, suffixes: tuple[str, ...]) -> None:
    cutoff = today - dt.timedelta(days=days - 1)
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        date = _edition_date(path)
        if date is None or date >= cutoff:
            continue
        if path.name in {f"{date.isoformat()}-signal-matin{suffix}" for suffix in suffixes}:
            if not path.is_symlink() and path.is_file():
                path.unlink(missing_ok=True)


@dataclass(frozen=True)
class ReaderFile:
    path: Path
    date: dt.date


class ReaderLibrary:
    """Vue bornée du dossier de publication liseuse."""

    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    def files(self) -> list[ReaderFile]:
        items: list[ReaderFile] = []
        for path in self.directory.iterdir():
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in READER_MEDIA_TYPES:
                continue
            date = _edition_date(path)
            if date:
                items.append(ReaderFile(path=path, date=date))
        return sorted(items, key=lambda item: (item.date, item.path.name), reverse=True)

    def latest(self, suffix: str) -> ReaderFile | None:
        suffix = suffix.lower()
        return next((item for item in self.files() if item.path.suffix.lower() == suffix), None)

    def named(self, name: str) -> ReaderFile | None:
        if Path(name).name != name:
            return None
        candidate = (self.directory / name).resolve()
        if candidate.parent != self.directory or candidate.suffix.lower() not in READER_MEDIA_TYPES:
            return None
        date = _edition_date(candidate)
        if not candidate.is_file() or date is None:
            return None
        return ReaderFile(path=candidate, date=date)


def _date_fr(value: dt.date) -> str:
    months = (
        "janvier", "février", "mars", "avril", "mai", "juin",
        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
    )
    return f"{value.day} {months[value.month - 1]} {value.year}"


def render_opds(library: ReaderLibrary, token: str) -> bytes:
    feed = ET.Element("feed", xmlns="http://www.w3.org/2005/Atom")
    feed_id = "urn:signal-matin:editions"
    ET.SubElement(feed, "id").text = feed_id
    ET.SubElement(feed, "title").text = "Signal Matin"
    ET.SubElement(ET.SubElement(feed, "author"), "name").text = "Signal Matin"
    updated = ET.SubElement(feed, "updated")
    updated.text = "1970-01-01T00:00:00Z"
    for relation in ("self", "start"):
        ET.SubElement(feed, "link", rel=relation, type=OPDS_MEDIA_TYPE,
                      href=f"{OPDS_PATH}?token={quote(token, safe='')}")

    editions: dict[dt.date, list[tuple[ReaderFile, str]]] = {}
    for item in library.files():
        try:
            mtime = item.path.stat().st_mtime
        except FileNotFoundError:
            continue
        timestamp = dt.datetime.fromtimestamp(mtime, dt.timezone.utc).isoformat(timespec="seconds")
        editions.setdefault(item.date, []).append((item, timestamp))
    for date, formats in editions.items():
        entry = ET.SubElement(feed, "entry")
        ET.SubElement(entry, "id").text = f"{feed_id}:{date.isoformat()}"
        ET.SubElement(entry, "title").text = f"Signal Matin du {_date_fr(date)}"
        timestamp = max(stamp for _, stamp in formats)
        ET.SubElement(entry, "updated").text = timestamp
        updated.text = max(updated.text, timestamp)
        for item, _ in formats:
            ET.SubElement(entry, "link", rel="http://opds-spec.org/acquisition",
                          type=READER_MEDIA_TYPES[item.path.suffix.lower()],
                          href=f"/download/{quote(item.path.name)}?token={quote(token, safe='')}")
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def render_library_page(library: ReaderLibrary, token: str) -> bytes:
    """Produit une page volontairement légère pour les navigateurs e-ink."""
    latest_epub = library.latest(".epub")
    latest_pdf = library.latest(".pdf")
    buttons = []
    for item, label in ((latest_epub, "Télécharger l'EPUB"), (latest_pdf, "Télécharger le PDF e-ink")):
        if item:
            href = f"/download/{quote(item.path.name)}?token={quote(token)}"
            buttons.append(f'<a class="download" href="{href}">{html.escape(label)}</a>')
    if buttons:
        latest_date = max(item.date for item in (latest_epub, latest_pdf) if item)
        content = (
            f"<p class=\"date\">Édition du {_date_fr(latest_date)}</p>"
            f"{''.join(buttons)}"
        )
    else:
        content = "<p>Aucune édition n'est encore disponible. Actualisez dans quelques minutes.</p>"
    body = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Signal Matin</title><style>
body{{max-width:36rem;margin:10vh auto;padding:0 1.4rem;color:#111;background:#fff;
font-family:Georgia,serif;line-height:1.55}}h1{{font-size:2.4rem;line-height:1;margin:0}}
.tag{{font:700 .72rem Arial,sans-serif;letter-spacing:.12em;text-transform:uppercase}}
.date{{border-top:2px solid #111;border-bottom:1px solid #111;padding:.7rem 0}}
.download{{display:block;margin:1rem 0;padding:1rem;border:2px solid #111;color:#111;
font:bold 1rem Arial,sans-serif;text-align:center;text-decoration:none}}
small{{display:block;margin-top:2rem}}
</style></head><body><p class="tag">Le journal anti-scroll</p><h1>Signal Matin</h1>
{content}<small>Page locale — disponible uniquement depuis le réseau de la maison.</small>
</body></html>"""
    return body.encode("utf-8")


def render_pairing_page(*, invalid: bool = False) -> bytes:
    error = "<p><strong>Code incorrect ou expiré.</strong></p>" if invalid else ""
    body = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Associer Signal Matin</title><style>
body{{max-width:32rem;margin:10vh auto;padding:0 1.4rem;color:#111;background:#fff;
font-family:Georgia,serif;line-height:1.55}}h1{{font-size:2rem;line-height:1.05}}
label,input,button{{display:block;width:100%;box-sizing:border-box}}
input{{font-size:1.6rem;letter-spacing:.25em;padding:.7rem;margin:.7rem 0}}
button{{padding:1rem;border:2px solid #111;background:#111;color:#fff;font-weight:bold}}
</style></head><body><h1>Associer cette liseuse</h1>
<p>Saisis le code temporaire à 6 chiffres affiché par Signal Matin.</p>{error}
<form method="post" action="/pair"><label for="code">Code</label>
<input id="code" name="code" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" required>
<button type="submit">Associer la liseuse</button></form></body></html>"""
    return body.encode("utf-8")


def make_handler(library: ReaderLibrary, token: str) -> type[BaseHTTPRequestHandler]:
    class ReaderHandler(BaseHTTPRequestHandler):
        server_version = "SignalMatinReader/1.0"

        def log_message(self, _format: str, *_args: object) -> None:
            # Ne jamais écrire le jeton présent dans l'URL dans un journal.
            return

        def _authorized(self, query: dict[str, list[str]]) -> bool:
            supplied = (query.get("token") or [""])[0]
            if supplied and secrets.compare_digest(supplied.encode(), token.encode()):
                return True
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            saved = cookie.get("signal_matin")
            return bool(saved and secrets.compare_digest(saved.value.encode(), token.encode()))

        def _send(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
            request = urlsplit(self.path)
            if request.path == "/health":
                body = json.dumps({"ok": True}).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", body)
                return
            query = parse_qs(request.query)
            if request.path == "/" and not self._authorized(query):
                self._send(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    render_pairing_page(),
                )
                return
            if not self._authorized(query):
                self._send(
                    HTTPStatus.UNAUTHORIZED,
                    "text/plain; charset=utf-8",
                    "Lien invalide ou expiré.".encode("utf-8"),
                )
                return
            if request.path == "/":
                self._send(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    render_library_page(library, token),
                )
                return
            if request.path == OPDS_PATH:
                self._send(HTTPStatus.OK, OPDS_MEDIA_TYPE, render_opds(library, token))
                return
            prefix = "/download/"
            if request.path.startswith(prefix):
                from urllib.parse import unquote

                item = library.named(unquote(request.path[len(prefix):]))
                if item is None:
                    self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Introuvable")
                    return
                try:
                    stream = item.path.open("rb")
                except FileNotFoundError:
                    self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Introuvable")
                    return
                with stream:
                    size = os.fstat(stream.fileno()).st_size
                    content_type = READER_MEDIA_TYPES[item.path.suffix.lower()]
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(size))
                    self.send_header("Content-Disposition", f'attachment; filename="{item.path.name}"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.end_headers()
                    try:
                        shutil.copyfileobj(stream, self.wfile, length=64 * 1024)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Introuvable")

        def do_POST(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
            request = urlsplit(self.path)
            if request.path != "/pair":
                self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Introuvable")
                return
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 1024)
            except ValueError:
                length = 0
            form = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
            supplied = (form.get("code") or [""])[0].strip()
            if not consume_pairing_code(library.directory, supplied):
                self._send(
                    HTTPStatus.UNAUTHORIZED,
                    "text/html; charset=utf-8",
                    render_pairing_page(invalid=True),
                )
                return
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header(
                "Set-Cookie",
                f"signal_matin={token}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict",
            )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

    return ReaderHandler


class DailyPublisher:
    """Génère au plus une fois par jour après l'heure choisie, plus au démarrage si absent."""

    def __init__(
        self,
        library: ReaderLibrary,
        generate: Callable[[dt.date], None],
        refresh_at: dt.time,
        *,
        poll_seconds: float = 30.0,
        maintain: Callable[[dt.date], None] | None = None,
        required_suffixes: tuple[str, ...] = (".epub",),
    ):
        self.library = library
        self.generate = generate
        self.refresh_at = refresh_at
        self.poll_seconds = poll_seconds
        self.last_scheduled_refresh: dt.date | None = None
        self.last_error: str = ""
        self._initial_publication = True
        self.maintain = maintain
        self.required_suffixes = required_suffixes
        self._maintained_date: dt.date | None = None
        self._stop = threading.Event()

    def _has_today(self, today: dt.date) -> bool:
        names = [item.path.name.lower() for item in self.library.files() if item.date == today]
        return all(any(name.endswith(suffix) for name in names) for suffix in self.required_suffixes)

    def tick(self, now: dt.datetime | None = None) -> bool:
        now = now or dt.datetime.now().astimezone()
        today = now.date()
        if self.maintain and self._maintained_date != today:
            try:
                self.maintain(today)
                self._maintained_date = today
            except OSError:
                logging.warning("Impossible de purger toutes les éditions expirées.")
        due = now.timetz().replace(tzinfo=None) >= self.refresh_at
        if self._initial_publication and self._has_today(today):
            self._initial_publication = False
        should_generate = self._initial_publication or (due and self.last_scheduled_refresh != today)
        if not should_generate:
            return False
        try:
            self.generate(today)
            self._initial_publication = False
            self.last_error = ""
            if due:
                self.last_scheduled_refresh = today
            return True
        except Exception as error:  # le serveur doit conserver l'édition précédente
            if not self.last_error:
                logging.warning("Publication du %s en échec (%s), nouvel essai prévu.",
                                today, type(error).__name__)
            self.last_error = str(error)
            return False

    def run(self) -> None:
        self.tick()
        while not self._stop.wait(self.poll_seconds):
            self.tick()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="signal-matin-publisher", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


def local_ipv4_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if not address.startswith("127.") and not address.startswith("169.254."):
                addresses.add(address)
    except OSError:
        pass
    return sorted(addresses)


def reader_urls(host: str, port: int, token: str | None = None, *, path: str = "/") -> list[str]:
    hosts = local_ipv4_addresses() if host in {"0.0.0.0", "::"} else [host]
    if not hosts:
        hosts = ["127.0.0.1"]
    suffix = f"?token={quote(token)}" if token else ""
    return [f"http://{address}:{port}{path}{suffix}" for address in hosts]


def serve_reader(
    library: ReaderLibrary,
    *,
    host: str,
    port: int,
    token: str,
) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(library, token))
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

