"""Bounded whole-book TXT parsing. Comparison text never replaces display text."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from collections import defaultdict

from app.services.aggregate_alignment import _normalize_chapter_title, chapter_title_similarity
from app.services.novel_file_cache import looks_like_garbled_text

MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_CHAPTERS = 20000
MAX_CHAPTER_CHARS = 150000
_HEADING = re.compile(r"^\s*(?:正文\s*)?(第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[章节回](?:\s*.*)?|(?:序章|楔子|序言|后记|尾声|番外|完结感言)(?:\s*.*)?)\s*$")
_VOLUME = re.compile(r"^\s*第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[卷部篇](?:\s*.*)?\s*$")

@dataclass(frozen=True)
class TxtChapter:
    title: str
    content: str
    volume: str
    ordinal: int


def decode_txt(raw: bytes, encoding: str = "") -> tuple[str, str]:
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ValueError("TXT 为空或超过 100 MiB")
    if encoding and encoding not in {"utf-8-sig", "utf-16", "gb18030"}:
        raise ValueError("不支持的文本编码")
    candidates = [encoding] if encoding else (["utf-16"] if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"])
    for codec in candidates:
        try:
            text = raw.decode(codec)
        except UnicodeError:
            continue
        if "\x00" not in text and "\ufffd" not in text and not looks_like_garbled_text(text):
            return text.replace("\r\n", "\n").replace("\r", "\n"), codec
    raise ValueError("无法可靠解码 TXT，请选择编码或重新保存为 UTF-8")


def parse_txt(raw: bytes, encoding: str = "") -> tuple[list[TxtChapter], str]:
    text, codec = decode_txt(raw, encoding)
    if "LEGADOHUB_TRACE_BEGIN" in text or "LEGADOHUB_TRACE_END" in text:
        raise ValueError("TXT 包含内部元数据标记，请提供原始小说文本")
    chapters: list[TxtChapter] = []
    title, volume, lines = "", "", []
    def flush():
        body = "\n".join(lines).strip()
        if title and body:
            if len(body) > MAX_CHAPTER_CHARS:
                raise ValueError("单章超过 15 万字符，请检查章节分隔")
            chapters.append(TxtChapter(title, body, volume, len(chapters)))
            if len(chapters) > MAX_CHAPTERS:
                raise ValueError("章节超过 20000 章")
    for line in text.splitlines():
        heading = line.strip().lstrip("\ufeff")
        if len(heading) <= 120 and _VOLUME.fullmatch(heading):
            flush(); title, lines, volume = "", [], heading
        elif len(heading) <= 120 and _HEADING.fullmatch(heading):
            flush(); title, lines = heading, []
        elif title:
            lines.append(line)
    flush()
    if not chapters:
        raise ValueError("未识别到带正文的章节，请使用“第 N 章 标题”格式的整本 TXT")
    return chapters, codec


def toc_revision(rows: list[dict]) -> str:
    import json
    return hashlib.sha256(json.dumps([(r["chapter_id"], r["source_chapter_id"], r["chapter_index"], r["title"]) for r in rows], ensure_ascii=False).encode()).hexdigest()


def match_toc(chapters: list[TxtChapter], official: list[dict]) -> dict[str, list[TxtChapter]]:
    """Index titles first; nearby fuzzy candidates are bounded and still need previews."""
    index: dict[str, list[TxtChapter]] = defaultdict(list)
    for chapter in chapters:
        index[_normalize_chapter_title(chapter.title)].append(chapter)
    matches: dict[str, list[TxtChapter]] = {}
    for position, row in enumerate(official):
        candidates = index.get(_normalize_chapter_title(row["title"]), [])
        if row.get("volume_name") and len(candidates) > 1:
            by_volume = [c for c in candidates if _normalize_chapter_title(c.volume) == _normalize_chapter_title(row["volume_name"])]
            candidates = by_volume or candidates
        if not candidates:
            candidates = [c for c in chapters[max(0, position-8):position+9]
                          if chapter_title_similarity(c.title, row["title"]) >= 0.8]
        if len(candidates) > 8:
            candidates = []  # ambiguous repeated titles, never select by ordinal alone
        matches[row["chapter_id"]] = candidates
    return matches
