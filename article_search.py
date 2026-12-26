"""
Article-level keyword search for legislation.
Splits legislation into articles and searches for keywords within them.
"""
import re
from typing import List, Dict
from pydantic import BaseModel


# Laws write "**Madde 1-**", regulations "**MADDE 1 –**" or "**MADDE 1**-", and
# provisional or additional articles "**GEÇİCİ MADDE 1-**" or "**Ek Madde 1-**".
# A header without a dash only counts when it is bold, so that a line of running
# text which starts with a reference ("madde 5 uyarınca") does not start an article.
ARTICLE_HEADER = re.compile(
    r"^[ \t\xa0|]*"
    r"(?:(?P<bold>\*{2,})[ \t]*)?"
    r"(?:(?P<prefix>ek|ge[çÇ][iİ]c[iİ]|m[üÜ]kerrer)\s+)?"
    r"madde[\s*]+"
    r"(?P<number>\d+(?:/[a-zçğışöü0-9]+)?)\.?"
    r"(?(bold)(?:[\s*]*[–—-]|[ \t]*\*\*)|\s*[–—-])",
    re.IGNORECASE | re.MULTILINE,
)
ARTICLE_PREFIXES = {"ek": "EK", "geçici": "GEÇİCİ", "mükerrer": "MÜKERRER"}


def turkish_lower(text: str) -> str:
    """Lowercase with Turkish İ/i and I/ı. Keeps the length, so offsets stay valid."""
    return text.replace("İ", "i").replace("I", "ı").lower()


class MaddeMatch(BaseModel):
    """A single article match result."""
    madde_no: str  # e.g., "1", "15", "142"
    madde_title: str  # e.g., "Amaç", "Tanımlar"
    madde_content: str  # Full article text
    match_count: int  # Number of keyword occurrences
    preview: str  # Short preview showing keyword in context


class ArticleSearchResult(BaseModel):
    """Search results within a legislation."""
    mevzuat_no: str
    mevzuat_tur: int
    keyword: str
    total_matches: int
    matching_articles: List[MaddeMatch]


def split_into_articles(markdown_content: str) -> List[Dict[str, str]]:
    """
    Split markdown content into individual articles.

    Returns list of dicts with keys: madde_no, madde_title, madde_content
    """
    articles = []

    # Find all article positions
    matches = list(ARTICLE_HEADER.finditer(markdown_content))

    if not matches:
        return []

    for i, match in enumerate(matches):
        prefix = turkish_lower(match['prefix'] or '')
        madde_no = f"{ARTICLE_PREFIXES[prefix]} {match['number']}" if prefix else match['number']
        start_pos = match.start()

        # Find end position (start of next article or end of content)
        if i < len(matches) - 1:
            end_pos = matches[i + 1].start()
        else:
            end_pos = len(markdown_content)

        # Extract full article content
        article_text = markdown_content[start_pos:end_pos].strip()

        # Try to extract title (usually follows the article number)
        # Pattern: **MADDE X –** (1) or **Title** after article number
        title = ""
        lines = article_text.split('\n', 3)
        if len(lines) > 1:
            # Check if second line is a title (surrounded by **)
            second_line = lines[1].strip()
            if second_line.startswith('**') and second_line.endswith('**'):
                title = second_line.strip('*').strip()

        articles.append({
            'madde_no': madde_no,
            'madde_title': title,
            'madde_content': article_text
        })

    return articles


def _matches_query(content: str, query: str, case_sensitive: bool = False) -> tuple[bool, int]:
    """
    Check if content matches query with support for AND, OR, NOT, and exact match.

    Query syntax:
    - "exact phrase" - Exact match with quotes
    - word1 AND word2 - Both words must be present (AND must be uppercase)
    - word1 OR word2 - At least one word must be present (OR must be uppercase)
    - word1 NOT word2 - word1 present but word2 must not be (NOT must be uppercase)
    - Combinations: "exact phrase" AND word1 OR word2 NOT word3

    Returns:
        (matches: bool, score: int) - Whether content matches and relevance score
    """
    def normalize(text: str) -> str:
        return text if case_sensitive else turkish_lower(text)

    search_content = normalize(content)
    score = 0
    matches = False

    # AND binds tighter than OR: "a AND b OR c" is "(a AND b) OR c".
    # A quoted phrase is one token, so operators inside it are plain text.
    tokens = re.findall(r'"[^"]*"|[^\s"]+', query)
    group_matches, group_score, group_has_term = True, 0, False
    negate = False
    words: List[str] = []

    def close_term(term: str, weight: int) -> None:
        nonlocal group_matches, group_score, group_has_term, negate
        term = normalize(term).strip()
        if term:
            count = search_content.count(term)
            if negate:
                group_matches = group_matches and count == 0
            else:
                group_has_term = True
                group_matches = group_matches and count > 0
                group_score += count * weight
        negate = False

    def close_words() -> None:
        # Words without an operator between them are searched as written.
        if words:
            close_term(" ".join(words), 1)
            words.clear()

    for token in tokens + ["OR"]:
        if token.startswith('"') and len(token) > 1:
            close_words()
            close_term(token.strip('"'), 2)  # Exact phrases are worth more
        elif token in ("AND", "OR", "NOT"):
            close_words()
            if token == "NOT":
                negate = True
            elif token == "OR":
                if group_matches and group_has_term:
                    matches = True
                    score += group_score
                group_matches, group_score, group_has_term = True, 0, False
                negate = False
        else:
            words.append(token)

    return matches, score


def search_articles_by_keyword(
    markdown_content: str,
    keyword: str,
    case_sensitive: bool = False,
    max_results: int = 50
) -> List[MaddeMatch]:
    """
    Search for keyword within articles with support for advanced operators.

    Query syntax:
    - Simple keyword: "yatırımcı"
    - Exact phrase: "mali sıkıntı"
    - AND operator: yatırımcı AND tazmin
    - OR operator: yatırımcı OR müşteri
    - NOT operator: yatırımcı NOT kurum
    - Combinations: "mali sıkıntı" AND yatırımcı NOT kurum

    Args:
        markdown_content: Full legislation content in markdown
        keyword: Search query with optional operators (AND, OR, NOT, "exact phrase")
        case_sensitive: Whether to match case
        max_results: Maximum number of matching articles to return

    Returns:
        List of matching articles sorted by relevance (score based on match count)
    """
    articles = split_into_articles(markdown_content)
    matches = []

    for article in articles:
        content = article['madde_content']

        # Check if article matches query
        matches_query, score = _matches_query(content, keyword, case_sensitive)

        if matches_query and score > 0:
            # Generate preview (first occurrence of a search term)
            search_content = content if case_sensitive else turkish_lower(content)
            search_keyword = keyword

            # Try to find first quoted phrase or first word
            preview_terms = re.findall(r'"([^"]*)"', search_keyword)
            if not preview_terms:
                # Use first word (excluding operators)
                words = re.split(r'\s+(?:AND|OR|NOT)\s+', search_keyword)
                preview_terms = [w.strip() for w in words if w.strip() and w.strip() not in ('AND', 'OR', 'NOT')]

            preview = ""
            if preview_terms:
                first_term = preview_terms[0] if case_sensitive else turkish_lower(preview_terms[0])
                if first_term in search_content:
                    keyword_pos = search_content.find(first_term)
                    start = max(0, keyword_pos - 100)
                    end = min(len(content), keyword_pos + len(first_term) + 100)
                    preview = content[start:end]

                    if start > 0:
                        preview = "..." + preview
                    if end < len(content):
                        preview = preview + "..."

            if not preview:
                preview = content[:200] + "..."

            matches.append(MaddeMatch(
                madde_no=article['madde_no'],
                madde_title=article['madde_title'],
                madde_content=content,
                match_count=score,
                preview=preview
            ))

    # Sort by score (most relevant first)
    matches.sort(key=lambda x: x.match_count, reverse=True)

    return matches[:max_results]


def format_search_results(result: ArticleSearchResult) -> str:
    """Format search results as readable text."""
    output = []
    output.append(f"Keyword: '{result.keyword}'")
    output.append(f"Total matching articles: {result.total_matches}")
    output.append("")

    for i, match in enumerate(result.matching_articles, 1):
        output.append(f"=== MADDE {match.madde_no} ===")
        if match.madde_title:
            output.append(f"Title: {match.madde_title}")
        output.append(f"Matches: {match.match_count}")
        output.append("")
        output.append("Full content:")
        output.append(match.madde_content)
        output.append("")

    return "\n".join(output)
