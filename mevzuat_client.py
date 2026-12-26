# mevzuat_client.py
"""
API Client for interacting with the Adalet Bakanlığı Mevzuat API (bedesten.adalet.gov.tr).
This client handles the business logic of making HTTP requests and parsing responses.
"""

import httpx
import logging
import base64
import io
from bs4 import BeautifulSoup
from markitdown import MarkItDown, StreamInfo
from markitdown.converters import PdfConverter
from pdfminer.high_level import extract_pages
from pdfminer.layout import LTFigure, LTImage
from typing import Dict, List, Optional, Any, Tuple
from mevzuat_models import (
    MevzuatSearchRequest, MevzuatSearchResult, MevzuatDocument, MevzuatTur,
    MevzuatArticleNode, MevzuatArticleContent
)
logger = logging.getLogger(__name__)

PDF_BASE64_PREFIX = "JVBERi0"  # "%PDF-" in base64
NO_ARTICLE_TREE_CODE = "MEVZUAT_ERROR_0005"  # "İlgili mevzuata ait ağaç yapısı mevcut değildir."
# Images covering at least this share of a page are treated as scanned text.
SCANNED_IMAGE_PAGE_SHARE = 0.1

class MevzuatApiClient:
    BASE_URL = "https://bedesten.adalet.gov.tr/mevzuat"
    HEADERS = {
        'Accept': '*/*',
        'Content-Type': 'application/json; charset=utf-8',
        'AdaletApplicationName': 'UyapMevzuat',
        'Origin': 'https://mevzuat.adalet.gov.tr',
        'Referer': 'https://mevzuat.adalet.gov.tr/',
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    }
    def __init__(self, timeout: float = 30.0):
        self._http_client = httpx.AsyncClient(headers=self.HEADERS, timeout=timeout, follow_redirects=True)
        self._md_converter = MarkItDown()

    async def close(self):
        await self._http_client.aclose()

    def _html_from_base64(self, b64_string: str) -> str:
        try:
            decoded_bytes = base64.b64decode(b64_string)
            return decoded_bytes.decode('utf-8')
        except Exception: return ""

    def _markdown_from_html(self, html_content: str) -> str:
        if not html_content: return ""
        try:
            # State the type explicitly: without it, markitdown can take an HTML
            # fragment for plain text and return the tags unconverted.
            conv_res = self._md_converter.convert_stream(
                io.BytesIO(html_content.encode('utf-8')),
                stream_info=StreamInfo(extension=".html", mimetype="text/html", charset="utf-8"),
            )
            return conv_res.text_content.strip()
        except Exception:
            soup = BeautifulSoup(html_content, 'lxml')
            return soup.get_text(separator='\n', strip=True)

    def _has_scanned_text(self, pdf_bytes: bytes) -> bool:
        """Some circulars have a text header and signature around a scanned body."""
        def image_area(element) -> float:
            if isinstance(element, LTImage):
                return element.width * element.height
            if isinstance(element, LTFigure):
                return sum(image_area(child) for child in element)
            return 0

        return any(
            sum(image_area(element) for element in page) >= SCANNED_IMAGE_PAGE_SHARE * page.width * page.height
            for page in extract_pages(io.BytesIO(pdf_bytes))
        )

    def _content_to_markdown(self, b64_content: str, document_id: str) -> Tuple[str, Optional[str]]:
        """Converts base64 HTML or PDF content to Markdown. Returns (markdown, error_message)."""
        if not b64_content.startswith(PDF_BASE64_PREFIX):
            return self._markdown_from_html(self._html_from_base64(b64_content)), None
        try:
            pdf_bytes = base64.b64decode(b64_content)
            # MarkItDown.convert_stream falls back to plain text when PDF parsing
            # fails, which would return the raw PDF bytes as legislation text.
            result = PdfConverter().convert(
                io.BytesIO(pdf_bytes),
                StreamInfo(extension=".pdf", mimetype="application/pdf"),
            )
            markdown_content = result.text_content.strip()
            has_scanned_text = self._has_scanned_text(pdf_bytes)
        except Exception as e:
            logger.warning(f"PDF extraction failed for {document_id}: {e}")
            return "", "The document is a PDF and its text could not be extracted."
        if not markdown_content:
            return "", "The document is a PDF without extractable text (it may be a scanned image)."
        if has_scanned_text:
            return markdown_content, "The text is probably incomplete: parts of this PDF are images, which cannot be read."
        return markdown_content, None

    async def search_documents(self, request: MevzuatSearchRequest) -> MevzuatSearchResult:
        """Performs a detailed search for legislation documents."""
        payload = {
            "data": {
                "pageSize": request.page_size,
                "pageNumber": request.page_number,
                "mevzuatTurList": request.mevzuat_tur_list,
                "sortFields": [request.sort_field],
                "sortDirection": request.sort_direction,
            },
            "applicationName": "UyapMevzuat",
            "paging": True
        }
        
        if request.mevzuat_adi:
            payload["data"]["mevzuatAdi"] = request.mevzuat_adi
        if request.phrase:
            payload["data"]["phrase"] = request.phrase
        if request.mevzuat_no:
            payload["data"]["mevzuatNo"] = request.mevzuat_no
        if request.resmi_gazete_sayisi:
            payload["data"]["resmiGazeteSayi"] = request.resmi_gazete_sayisi
            
        try:
            response = await self._http_client.post(f"{self.BASE_URL}/searchDocuments", json=payload)
            response.raise_for_status()
            data = response.json()
            if data.get("metadata", {}).get("FMTY") != "SUCCESS":
                error_msg = data.get("metadata", {}).get("FMTE", "Unknown API error")
                return MevzuatSearchResult(documents=[], total_results=0, current_page=request.page_number, page_size=request.page_size, total_pages=0, query_used=request.model_dump(), error_message=error_msg)
            result_data = data.get("data", {})
            total_results = result_data.get("total", 0)
            return MevzuatSearchResult(
                documents=[MevzuatDocument.model_validate(doc) for doc in result_data.get("mevzuatList", [])],
                total_results=total_results, current_page=request.page_number, page_size=request.page_size,
                total_pages=(total_results + request.page_size - 1) // request.page_size if request.page_size > 0 else 0,
                query_used=request.model_dump()
            )
        except httpx.HTTPStatusError as e:
            return MevzuatSearchResult(documents=[], total_results=0, current_page=request.page_number, page_size=request.page_size, total_pages=0, query_used=request.model_dump(), error_message=f"API request failed: {e.response.status_code}")
        except Exception as e:
            return MevzuatSearchResult(documents=[], total_results=0, current_page=request.page_number, page_size=request.page_size, total_pages=0, query_used=request.model_dump(), error_message=f"An unexpected error occurred: {e}")

    async def get_article_tree(self, mevzuat_id: str) -> List[MevzuatArticleNode]:
        payload = { "data": {"mevzuatId": mevzuat_id}, "applicationName": "UyapMevzuat" }
        try:
            response = await self._http_client.post(f"{self.BASE_URL}/mevzuatMaddeTree", json=payload)
            response.raise_for_status()
            data = response.json()
            metadata = data.get("metadata") or {}
            if metadata.get("FMC") == NO_ARTICLE_TREE_CODE:
                return []
            if metadata.get("FMTY") != "SUCCESS":
                raise RuntimeError(metadata.get("FMTE") or "Unknown API error")
            root_node = data.get("data") or {}
            return [MevzuatArticleNode.model_validate(child) for child in root_node.get("children") or []]
        except Exception:
            # An empty list tells the caller "this document has no articles", so
            # a failed request must not be reported as one.
            logger.exception(f"Error fetching article tree for mevzuatId {mevzuat_id}")
            raise

    async def get_article_content(self, madde_id: str, mevzuat_id: str) -> MevzuatArticleContent:
        payload = {"data": {"id": madde_id, "documentType": "MADDE"}, "applicationName": "UyapMevzuat"}
        try:
            response = await self._http_client.post(f"{self.BASE_URL}/getDocumentContent", json=payload)
            response.raise_for_status()
            data = response.json()
            if data.get("metadata", {}).get("FMTY") != "SUCCESS":
                return MevzuatArticleContent(madde_id=madde_id, mevzuat_id=mevzuat_id, markdown_content="", error_message=data.get("metadata", {}).get("FMTE", "Failed to retrieve content."))
            content_data = data.get("data", {})
            b64_content = content_data.get("content", "")
            markdown_content, error_message = self._content_to_markdown(b64_content, madde_id)
            return MevzuatArticleContent(madde_id=madde_id, mevzuat_id=mevzuat_id, markdown_content=markdown_content, error_message=error_message)
        except Exception as e:
            logger.exception(f"Error fetching content for maddeId {madde_id}")
            return MevzuatArticleContent(madde_id=madde_id, mevzuat_id=mevzuat_id, markdown_content="", error_message=f"An unexpected error occurred: {e}")
    
    async def get_full_document_content(self, mevzuat_id: str) -> MevzuatArticleContent:
        """Retrieves the full content of a legislation document as a single unit."""
        payload = {"data": {"id": mevzuat_id, "documentType": "MEVZUAT"}, "applicationName": "UyapMevzuat"}
        try:
            response = await self._http_client.post(f"{self.BASE_URL}/getDocumentContent", json=payload)
            response.raise_for_status()
            data = response.json()
            if data.get("metadata", {}).get("FMTY") != "SUCCESS":
                return MevzuatArticleContent(
                    madde_id=mevzuat_id, mevzuat_id=mevzuat_id,
                    markdown_content="", 
                    error_message=data.get("metadata", {}).get("FMTE", "Failed to retrieve full document content.")
                )
            
            content_data = data.get("data", {})
            b64_content = content_data.get("content", "")
            
            markdown_content, error_message = self._content_to_markdown(b64_content, mevzuat_id)

            return MevzuatArticleContent(
                madde_id=mevzuat_id, mevzuat_id=mevzuat_id,
                markdown_content=markdown_content, error_message=error_message
            )
        except Exception as e:
            logger.exception(f"Error fetching full document content for mevzuatId {mevzuat_id}")
            return MevzuatArticleContent(
                madde_id=mevzuat_id, mevzuat_id=mevzuat_id,
                markdown_content="", 
                error_message=f"An unexpected error occurred: {str(e)}"
            )