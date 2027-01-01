import datetime as dt
import threading
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
from xml.etree import ElementTree as ET

import pytest

from signal_matin.ereader_server import (
    DailyPublisher,
    ReaderLibrary,
    consume_pairing_code,
    ensure_access_token,
    ensure_pairing_code,
    make_handler,
    parse_refresh_time,
    prune_editions,
    render_library_page,
)


def test_access_token_is_created_once_and_not_served(tmp_path):
    first = ensure_access_token(tmp_path)
    second = ensure_access_token(tmp_path)
    assert first == second
    assert len(first) >= 32
    assert all(item.path.name != ".access-token" for item in ReaderLibrary(tmp_path).files())


def test_pairing_code_is_short_temporary_and_single_use(tmp_path):
    code = ensure_pairing_code(tmp_path)
    assert len(code) == 6
    assert code.isdigit()
    assert ensure_pairing_code(tmp_path) == code
    assert consume_pairing_code(tmp_path, "000000") is False
    assert consume_pairing_code(tmp_path, code) is True
    assert consume_pairing_code(tmp_path, code) is False


def test_library_page_links_only_generated_reader_files(tmp_path):
    epub = tmp_path / "2026-09-28-signal-matin.epub"
    epub.write_bytes(b"epub-content")
    (tmp_path / "config.yaml").write_text("secret: true", encoding="utf-8")
    page = render_library_page(ReaderLibrary(tmp_path), "private-token").decode("utf-8")
    assert "Télécharger" in page
    assert "EPUB" in page
    assert "2026-09-28-signal-matin.epub" in page
    assert "config.yaml" not in page


def test_http_server_pairs_with_short_code_and_downloads_epub(tmp_path):
    epub = tmp_path / "2026-09-28-signal-matin.epub"
    epub.write_bytes(b"epub-content")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(ReaderLibrary(tmp_path), "private-token"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    pairing_code = ensure_pairing_code(tmp_path)
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    try:
        with urlopen(base + "/", timeout=2) as response:
            assert "Associer cette liseuse" in response.read().decode("utf-8")
        request = Request(
            base + "/pair",
            data=urlencode({"code": pairing_code}).encode("ascii"),
            method="POST",
        )
        with opener.open(request, timeout=2) as response:
            assert response.status == 200
            assert "Signal Matin" in response.read().decode("utf-8")
        with opener.open(
            base + "/download/2026-09-28-signal-matin.epub",
            timeout=2,
        ) as response:
            assert response.headers.get_content_type() == "application/epub+zip"
            assert response.read() == b"epub-content"
        with pytest.raises(HTTPError) as error:
            urlopen(base + "/download/2026-09-28-signal-matin.epub", timeout=2)
        assert error.value.code == 401
    finally:
        server.shutdown()
        server.server_close()


def test_daily_publisher_refreshes_missing_then_at_scheduled_time(tmp_path):
    library = ReaderLibrary(tmp_path)
    generated = []

    def generate(date):
        generated.append(date)
        (tmp_path / f"{date.isoformat()}-signal-matin.epub").write_bytes(b"epub")

    publisher = DailyPublisher(library, generate, dt.time(8, 0))
    before = dt.datetime(2026, 9, 28, 7, 0)
    after = dt.datetime(2026, 9, 28, 8, 1)
    assert publisher.tick(before) is True
    assert publisher.tick(before) is False
    assert publisher.tick(after) is True
    assert publisher.tick(after) is False
    assert generated == [dt.date(2026, 9, 28), dt.date(2026, 9, 28)]
    assert publisher.tick(dt.datetime(2026, 9, 29, 0, 0)) is False
    assert publisher.tick(dt.datetime(2026, 9, 29, 8, 0)) is True
    assert publisher.tick(dt.datetime(2026, 9, 29, 8, 1)) is False


def test_opds_requires_token_and_links_to_downloadable_editions(tmp_path):
    (tmp_path / "2026-09-28-signal-matin.epub").write_bytes(b"older")
    (tmp_path / "2026-09-29-signal-matin.epub").write_bytes(b"current")
    (tmp_path / "2026-09-29-signal-matin-eink.pdf").write_bytes(b"pdf")
    (tmp_path / "2026-09-29-secret.json").write_bytes(b"secret")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(ReaderLibrary(tmp_path), "private-token"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    atom = {"a": "http://www.w3.org/2005/Atom"}
    try:
        for path in ("/opds", "/opds?token=wrong", "/opds?token=%C3%A9"):
            with pytest.raises(HTTPError) as error:
                urlopen(base + path, timeout=2)
            assert error.value.code == 401
        with urlopen(base + "/opds?token=private-token", timeout=2) as response:
            assert response.headers.get_content_type() == "application/atom+xml"
            assert response.headers.get_param("profile") == "opds-catalog"
            feed = ET.fromstring(response.read())
        entries = feed.findall("a:entry", atom)
        assert [entry.findtext("a:id", namespaces=atom) for entry in entries] == [
            "urn:signal-matin:editions:2026-09-29",
            "urn:signal-matin:editions:2026-09-28",
        ]
        downloads = {}
        for link in entries[0].findall("a:link", atom):
            assert link.attrib["rel"] == "http://opds-spec.org/acquisition"
            with urlopen(base + link.attrib["href"], timeout=2) as response:
                assert response.headers.get_content_type() == link.attrib["type"]
                downloads[link.attrib["type"]] = response.read()
        assert downloads == {"application/epub+zip": b"current", "application/pdf": b"pdf"}
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_refresh_time_validation():
    assert parse_refresh_time("08:05") == dt.time(8, 5)
    with pytest.raises(ValueError):
        parse_refresh_time("25:00")


def test_retention_keeps_seven_calendar_days_and_unrelated_files(tmp_path):
    expired = ["2026-09-22-signal-matin.epub", "2026-09-22-signal-matin-eink.pdf",
               "2026-09-22-signal-matin-a4.pdf"]
    kept = ["2026-09-23-signal-matin.epub", "2026-09-29-signal-matin.epub",
            "2026-09-22-other.epub", ".access-token"]
    for name in expired + kept:
        (tmp_path / name).touch()
    prune_editions(tmp_path, dt.date(2026, 9, 29), 7, (".epub", "-eink.pdf", "-a4.pdf"))
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(kept)


def test_daily_publisher_backfills_missing_a4_before_refresh_time(tmp_path):
    day = dt.date(2027, 1, 1)
    (tmp_path / f"{day}-signal-matin.epub").touch()
    pdf = tmp_path / f"{day}-signal-matin-a4.pdf"
    publisher = DailyPublisher(
        ReaderLibrary(tmp_path), lambda date: pdf.touch(), dt.time(8, 0),
        required_suffixes=(".epub", "-a4.pdf"),
    )
    assert publisher.tick(dt.datetime.combine(day, dt.time(7, 0)))
    assert pdf.is_file()
    assert not publisher.tick(dt.datetime.combine(day, dt.time(7, 1)))
