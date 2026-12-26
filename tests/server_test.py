"""Offline tests: the Mevzuat API is replaced with canned responses."""
import asyncio
import base64
import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import mevzuat_mcp_server as server


def make_pdf(text: str, image_size: int = 0) -> bytes:
    stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode()
    if image_size:
        stream += b" q %d 0 0 %d 72 100 cm /I1 Do Q" % (image_size, image_size)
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


def call(monkeypatch, tool, arguments, *, data=None, status=200, metadata={"FMTY": "SUCCESS"}):
    def handler(request):
        return httpx.Response(status, json={"metadata": metadata, "data": data})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            monkeypatch.setattr(server.mevzuat_client, "_http_client", http_client)
            async with Client(server.app) as client:
                return (await client.call_tool(tool, arguments)).structured_content

    return asyncio.run(run())


def content(raw: bytes) -> dict:
    return {"content": base64.b64encode(raw).decode()}


def test_server_lists_its_tools():
    async def run():
        async with Client(server.app) as client:
            return {tool.name for tool in await client.list_tools()}

    assert asyncio.run(run()) == {
        "search_mevzuat", "get_mevzuat_article_tree", "get_mevzuat_article_content",
    }


# madde_id == mevzuat_id asks for the full document, otherwise for one article.
@pytest.mark.parametrize("madde_id", ["1", "2"])
def test_pdf_text_is_extracted(monkeypatch, madde_id):
    result = call(monkeypatch, "get_mevzuat_article_content",
                  {"mevzuat_id": "1", "madde_id": madde_id}, data=content(make_pdf("Madde 1 Amac")))
    assert result["markdown_content"] == "Madde 1 Amac"
    assert result["error_message"] is None


@pytest.mark.parametrize("raw", [make_pdf(""), b"%PDF-1.4 broken"])
def test_unreadable_pdf_is_reported_as_an_error(monkeypatch, raw):
    result = call(monkeypatch, "get_mevzuat_article_content",
                  {"mevzuat_id": "1", "madde_id": "1"}, data=content(raw))
    assert result["markdown_content"] == ""
    assert "PDF" in result["error_message"]


@pytest.mark.parametrize("image_size, incomplete", [(40, False), (350, True)])
def test_partly_scanned_pdf_is_flagged(monkeypatch, image_size, incomplete):
    result = call(monkeypatch, "get_mevzuat_article_content", {"mevzuat_id": "1", "madde_id": "1"},
                  data=content(make_pdf("GENELGE", image_size)))
    assert result["markdown_content"] == "GENELGE"
    assert ("incomplete" in (result["error_message"] or "")) is incomplete


def test_html_fragment_becomes_markdown(monkeypatch):
    result = call(monkeypatch, "get_mevzuat_article_content", {"mevzuat_id": "1", "madde_id": "2"},
                  data=content("<h1>Başlık</h1><p>Şu <b>madde</b></p>".encode()))
    assert result["markdown_content"] == "# Başlık\n\nŞu **madde**"


@pytest.mark.parametrize("response", [
    {"status": 500},
    {"metadata": {"FMTY": "ERROR", "FMC": "OTHER", "FMTE": "Beklenmeyen hata"}},
])
def test_failed_tree_request_is_an_error(monkeypatch, response):
    with pytest.raises(ToolError, match="Failed to retrieve article tree"):
        call(monkeypatch, "get_mevzuat_article_tree", {"mevzuat_id": "1"}, **response)


def test_missing_tree_is_empty_rather_than_an_error(monkeypatch):
    result = call(monkeypatch, "get_mevzuat_article_tree", {"mevzuat_id": "1"},
                  metadata={"FMTY": "ERROR", "FMC": "MEVZUAT_ERROR_0005"})
    assert result == {"result": []}


@pytest.mark.parametrize("data", [None, {"children": None}, {"children": []}])
def test_document_without_articles_has_an_empty_tree(monkeypatch, data):
    result = call(monkeypatch, "get_mevzuat_article_tree", {"mevzuat_id": "1"}, data=data)
    assert result == {"result": []}
