"""Offline tests: no browser and no request to mevzuat.gov.tr."""
import asyncio
import sys
import types

import httpx
import pytest
from fastmcp import Client

import mevzuat_mcp_server as server
from article_search import search_articles_by_keyword, split_into_articles
from mevzuat_client import MevzuatApiClientNew


def make_pdf(text: str, image_size: int = 0, image_y: int = 100) -> bytes:
    stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode()
    if image_size:
        stream += b" q %d 0 0 %d 72 %d cm /I1 Do Q" % (image_size, image_size, image_y)
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>/XObject<</I1 6 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Type/XObject/Subtype/Image/Width 1/Height 1/ColorSpace/DeviceGray"
        b"/BitsPerComponent 8/Length 1>>stream\n0\nendstream",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 7\n0000000000 65535 f \n"
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer<</Size 7/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref


def test_server_lists_its_tools():
    async def run():
        async with Client(server.app) as client:
            return {tool.name for tool in await client.list_tools()}

    names = asyncio.run(run())
    assert len(names) == 18
    assert {"search_kanun", "search_within_kanun", "get_cbgenelge_content"} <= names


def get_decision(monkeypatch, pdf: bytes):
    """Fetches a CB Kararı, which the site only offers as a PDF."""
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client = MevzuatApiClientNew()
    client._antiforgery_token, client._cookies = "token", {"session": "1"}
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=pdf))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=transport))
    return asyncio.run(client.get_content("1", 20, "5"))


def test_pdf_text_is_extracted(monkeypatch):
    result = get_decision(monkeypatch, make_pdf("Karar metni", image_size=40))
    assert (result.markdown_content, result.error_message) == ("Karar metni", None)


def test_partly_scanned_pdf_is_flagged(monkeypatch):
    result = get_decision(monkeypatch, make_pdf("GENELGE", image_size=350))
    assert result.markdown_content == "GENELGE"
    assert "incomplete" in result.error_message


def test_scan_with_a_text_layer_is_not_flagged(monkeypatch):
    result = get_decision(monkeypatch, make_pdf("Karar metni", image_size=350, image_y=400))
    assert (result.markdown_content, result.error_message) == ("Karar metni", None)


def test_not_found_page_instead_of_a_pdf(monkeypatch):
    result = get_decision(monkeypatch, "<h1>404 - Sayfa Bulunamadı</h1>".encode())
    assert result.markdown_content == ""
    assert "failed" in result.error_message


@pytest.mark.parametrize("pdf", [make_pdf(""), b"%PDF-1.4 broken"])
def test_unreadable_pdf_is_reported_as_an_error(monkeypatch, pdf):
    result = get_decision(monkeypatch, pdf)
    assert result.markdown_content == ""
    assert "PDF" in result.error_message


def test_html_fragment_becomes_markdown():
    html = "<h1>Başlık</h1><p>Şu <b>madde</b></p>"
    assert MevzuatApiClientNew()._markdown_from_html(html) == "# Başlık\n\nŞu **madde**"


def test_not_found_page_is_not_returned_as_legislation(monkeypatch):
    class Page:
        async def goto(self, *args, **kwargs): pass
        async def wait_for_selector(self, *args, **kwargs): pass
        async def content(self): return "<body>Menü<h1>404 - Sayfa Bulunamadı</h1></body>"

    class Browser:
        async def new_page(self): return Page()
        async def close(self): pass

    class Playwright:
        chromium = types.SimpleNamespace()
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass

    async def launch(**kwargs): return Browser()
    Playwright.chromium.launch = launch
    monkeypatch.setitem(sys.modules, "playwright.async_api", types.SimpleNamespace(async_playwright=Playwright))

    result = asyncio.run(MevzuatApiClientNew().get_content_from_html("999", 1, "5"))
    assert result.markdown_content == ""
    assert result.error_message == "Legislation not found"


def test_ocr_client_is_created_when_a_key_is_set():
    assert MevzuatApiClientNew(mistral_api_key="test")._mistral_client is not None


@pytest.mark.parametrize("header, number", [
    ("**MADDE 1 –** (1) metin", "1"),
    ("**MADDE 1**- (1) metin", "1"),
    ("**Madde 81-** (1) metin", "81"),
    ("**Madde** **12-** (1) metin", "12"),
    ("**Madde 123/A-** (1) metin", "123/A"),
    ("**MADDE 3** (1) metin", "3"),
    ("**MADDE 61. -** (1) metin", "61"),
    ("\xa0**MADDE\n99**- metin", "99"),
    ("Madde 5 – metin", "5"),
    ("**GEÇİCİ MADDE 1-** metin", "GEÇİCİ 1"),
    ("**Ek Madde 2 –** metin", "EK 2"),
    ("**Mükerrer Madde 20/A –** metin", "MÜKERRER 20/A"),
])
def test_article_headers(header, number):
    assert [article["madde_no"] for article in split_into_articles(header)] == [number]


def test_reference_to_an_article_does_not_start_one():
    text = "**Madde 1-** (1) Bu Kanunun\nmadde 5 hükmü uyarınca işlem yapılır."
    assert [article["madde_no"] for article in split_into_articles(text)] == ["1"]


@pytest.mark.parametrize("query, found", [
    ("işçi", True),
    ("İŞÇİ", True),
    ("ısı", True),
    ("isi", False),
    ("kira bedeli", True),
    ("bedeli kira", False),
    ("kira AND yok", False),
    ("yok AND kira OR ısı", True),
    ("ısı OR yok AND kira", True),
    ('"yok" OR "kira bedeli"', True),
    ('"kira bedeli" OR yok', True),
    ('kira NOT "ısı"', False),
    ("kira AND NOT yok", True),
    ("NOT yok", False),
    ('"kira AND bedeli"', False),
])
def test_article_query(query, found):
    text = "**MADDE 1 –** İŞÇİ, ISI ve kira bedeli"
    assert bool(search_articles_by_keyword(text, query)) is found
