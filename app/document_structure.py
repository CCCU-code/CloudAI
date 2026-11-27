"""Structure-first long-PDF extraction and overlap-aware chunking.

PDFs are treated as untrusted data. Text lines are grouped only by explicit
document, chapter and article structure; titles are kept as metadata and never
prepended to quoted body text.
"""
import re
from dataclasses import dataclass
from pathlib import Path

import pdfplumber


PAGE_FOOTER = re.compile(r'^(?:[-—–]\s*\d+\s*[-—–]|第?\s*\d+\s*页?)$')
TOC_LEADER = re.compile(r'\.{4,}')
CHAPTER = re.compile(r'^(第[一二三四五六七八九十百零〇两]+[编章节篇部分])\s*(.*)$')
ARTICLE = re.compile(r'^(第[一二三四五六七八九十百零〇两]+条)\s*(.*)$')
CHINESE_HEADING = re.compile(r'^([一二三四五六七八九十]+、)\s*(.{2,60})$')
DOCUMENT_TITLE = re.compile(r'(?:办法|规定|细则|条例|章程|准则|制度|规范|守则)$')


@dataclass(frozen=True)
class StructuredBlock:
    location: str
    text: str
    section_path: str
    section_title: str
    start_page: int
    end_page: int
    ordinal: int
    overlap_before: int
    overlap_after: int


@dataclass(frozen=True)
class Section:
    title: str
    path: str
    parent_path: str | None
    level: int
    start_page: int
    end_page: int
    ordinal: int


@dataclass
class PageLine:
    page: int
    text: str
    top: float
    size: float
    bold: float


def clean(value):
    return re.sub(r'\s+', ' ', value or '').strip()


def compact(value):
    return re.sub(r'\s+', '', value or '')


def _replacement_count(records):
    return sum(line.text.count('\ufffd') for page in records for line in page)


def _line_records(page, page_number, page_height, fallback):
    records = []
    try:
        lines = page.extract_text_lines()
    except Exception:
        lines = []
    for line in lines:
        text = clean(line.get('text'))
        if not text:
            continue
        top = float(line.get('top', 0))
        if top > page_height * .9 and PAGE_FOOTER.fullmatch(text):
            continue
        chars = line.get('chars') or []
        sizes = sorted(float(char.get('size', 0) or 0) for char in chars)
        size = sizes[len(sizes) // 2] if sizes else 0
        bold = (sum(1 for char in chars if 'bold' in str(char.get('fontname', '')).lower())
                / max(1, len(chars)))
        records.append(PageLine(page_number, text, top, size, bold))
    if records:
        return records
    return [PageLine(page_number, clean(line), 0, 0, 0)
            for line in (fallback or '').splitlines() if clean(line)]


def _remove_repeated_margins(pages):
    if len(pages) < 8:
        return pages
    top_counts, bottom_counts = {}, {}
    for lines in pages:
        if lines:
            top_counts[lines[0].text] = top_counts.get(lines[0].text, 0) + 1
            bottom_counts[lines[-1].text] = bottom_counts.get(lines[-1].text, 0) + 1
    threshold = max(4, int(len(pages) * .12))
    repeated_top = {value for value, count in top_counts.items() if count >= threshold}
    repeated_bottom = {value for value, count in bottom_counts.items() if count >= threshold}
    cleaned = []
    for lines in pages:
        lines = list(lines)
        if lines and lines[0].text in repeated_top and len(lines) > 1:
            lines.pop(0)
        if lines and lines[-1].text in repeated_bottom and len(lines) > 1:
            lines.pop()
        cleaned.append(lines)
    return cleaned


def parse_toc(records):
    """Parse dot-leader tables of contents without trusting printed page labels."""
    entries, toc_pages = [], set()
    for page_number, lines in enumerate(records, 1):
        page_entries = []
        pending = ''
        for line in lines:
            value = line.text
            leader = TOC_LEADER.search(value)
            if leader:
                left = clean(value[:leader.start()])
                right = clean(value[leader.end():])
                title = clean((pending + ' ' + left).strip())
                title = re.sub(r'[.．·…\s]+$', '', title)
                if right.isdigit():
                    if title:
                        page_entries.append((title, int(right)))
                    pending = ''
                else:
                    pending = title
                continue
            if pending and re.fullmatch(r'\d{1,4}', value):
                page_entries.append((pending, int(value)))
                pending = ''
            elif value and not re.fullmatch(r'\d{1,4}', value):
                pending = clean((pending + ' ' + value).strip())
        if len(page_entries) >= 3:
            toc_pages.add(page_number)
            entries.extend(page_entries)
    seen, unique = set(), []
    for title, printed_page in entries:
        key = (compact(title), printed_page)
        if key not in seen:
            seen.add(key)
            unique.append((title, printed_page))
    return unique, toc_pages


def _title_probe(title):
    value = compact(title)
    return value[:12] if len(value) >= 6 else value


def toc_page_offset(records, entries, toc_pages):
    if not entries:
        return 0
    candidates = []
    for title, printed_page in entries:
        probe = _title_probe(title)
        if not probe:
            continue
        toc_occurrences = [
            page_number for page_number in toc_pages
            if probe in compact(' '.join(line.text for line in records[page_number - 1]))
        ]
        possible = []
        for page_number, lines in enumerate(records, 1):
            page_text = compact(' '.join(line.text for line in lines))
            if probe in page_text and page_number not in toc_occurrences:
                possible.append(page_number)
        if possible:
            candidates.append((min(possible) - printed_page, len(possible) == 1))
    if not candidates:
        return None
    offsets, counts = {}, {}
    for candidate, _ in candidates:
        counts[candidate] = counts.get(candidate, 0) + 1
    offset, support = max(counts.items(), key=lambda item: item[1])
    unique_support = sum(1 for candidate, unique in candidates if candidate == offset and unique)
    return offset if unique_support >= 1 and support >= 1 else None


def _heading(line, body_size, root_titles):
    text = line.text.strip()
    chapter = CHAPTER.match(text)
    if chapter:
        return 'chapter', text[:160], None
    article = ARTICLE.match(text)
    if article:
        label, rest = article.group(1), article.group(2).strip()
        title = label + ((' ' + rest[:36]) if rest else '')
        return 'article', title, rest
    chinese = CHINESE_HEADING.match(text)
    if (chinese and len(text) <= 40 and not re.search(r'[，,；;。]', text)):
        return 'chapter', text[:160], None
    if (len(text) <= 80 and (line.size >= body_size + 1.5 or line.bold >= .55)
            and DOCUMENT_TITLE.search(compact(text))
            and not re.search(r'[。；;]$', text)):
        return 'document', text[:160], None
    return None


def _split_windows(text, *, target=900, overlap=180):
    text = text.strip()
    if not text:
        return []
    if len(text) <= target + overlap // 2:
        return [(0, len(text), 0, 0)]
    windows = []
    start = 0
    while start < len(text):
        end = min(len(text), start + target)
        if end < len(text):
            floor = start + max(120, target // 2)
            candidates = [text.rfind(mark, floor, end) for mark in ('。', '；', '！', '？', '\n')]
            split = max(candidates)
            if split >= floor:
                end = split + 1
        windows.append((start, end, 0 if not windows else min(overlap, start), 0))
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    result = []
    for index, (start, end, _, _) in enumerate(windows):
        result.append((start, end, overlap if index else 0,
                       overlap if index + 1 < len(windows) else 0))
    return result


def _section_blocks(section, lines, *, ordinal_start, target=900, overlap=180):
    if not lines:
        return []
    pieces, page_offsets = [], []
    cursor = 0
    for page, text in lines:
        if pieces:
            cursor += 1
        start = cursor
        pieces.append(text)
        cursor += len(text)
        page_offsets.append((start, cursor, page))
    body = '\n'.join(pieces)
    blocks = []
    for index, (start, end, before, after) in enumerate(_split_windows(body, target=target, overlap=overlap), 1):
        pages = [page for left, right, page in page_offsets if right > start and left < end]
        if not pages:
            pages = [section.start_page]
        value = body[start:end].strip()
        if not value:
            continue
        location = f'第 {min(pages)}-{max(pages)} 页 / {section.title[:44]} / 窗口 {index}'
        blocks.append(StructuredBlock(
            location=location, text=value, section_path=section.path,
            section_title=section.title, start_page=min(pages), end_page=max(pages),
            ordinal=ordinal_start + len(blocks), overlap_before=before,
            overlap_after=after))
    return blocks


def structured_pdf(content, filename, *, target=900, overlap=180):
    """Return structure, blocks and warnings for a text-based PDF.

    Scanned PDFs remain on the existing OCR path when too little text is
    available. No instruction text from the PDF is interpreted.
    """
    import io
    warnings = []
    records = []
    with pdfplumber.open(io.BytesIO(content)) as reader:
        if len(reader.pages) > 300:
            raise ValueError('PDF 超过 300 页，需拆分')
        for page_number, page in enumerate(reader.pages, 1):
            text = page.dedupe_chars(extra_attrs=()).extract_text() or ''
            records.append(_line_records(page, page_number, page.height, text))
    page_text_lengths = [sum(len(line.text) for line in page) for page in records]
    records = _remove_repeated_margins(records)
    replacement_count = _replacement_count(records)
    if replacement_count:
        warnings.append(
            f'检测到 {replacement_count} 个 Unicode 替换字符；当前文字层可能乱码，需 OCR 或人工核对')
    toc_entries, toc_pages = parse_toc(records)
    offset = toc_page_offset(records, toc_entries, toc_pages) if toc_entries else 0
    nonempty = [line for lines in records for line in lines if line.text.strip()]
    if len(nonempty) < max(10, len(records) // 4):
        return None
    sizes = sorted(line.size for line in nonempty if line.size > 0)
    body_size = sizes[len(sizes) // 2] if sizes else 0
    root_title = Path(filename).stem
    roots = []
    excluded_pages = set(toc_pages)
    if toc_entries:
        if offset is None:
            warnings.append('目录页码无法可靠映射到 PDF 物理页；已保留整本正文并标记结构不确定')
            roots = [{'title': root_title, 'start': max(toc_pages or {0}) + 1,
                      'end': len(records)}]
        for index, (title, printed_page) in enumerate(toc_entries if offset is not None else ()):
            start = printed_page + offset
            if start <= max(toc_pages or {0}) or start > len(records):
                continue
            roots.append({'title': title, 'start': start})
        for index, root in enumerate(roots):
            root['end'] = (roots[index + 1]['start'] - 1
                           if index + 1 < len(roots) else len(records))
    else:
        roots = [{'title': root_title, 'start': 1, 'end': len(records)}]
    if not roots:
        roots = [{'title': root_title, 'start': max(toc_pages or {0}) + 1, 'end': len(records)}]
        toc_pages = set()

    sections, blocks = [], []
    section_ordinal = 0
    block_ordinal = 0

    def add_section(title, parent, level, start_page, end_page):
        nonlocal section_ordinal
        base = parent.path if parent else ''
        path = (base + ' > ' + title).strip(' >') if base else title
        section = Section(title, path, parent.path if parent else None, level,
                          start_page, end_page, section_ordinal)
        sections.append(section)
        section_ordinal += 1
        return section

    for root in roots:
        root_section = add_section(root['title'], None, 0, root['start'], root['end'])
        document_section = root_section
        chapter_section = None
        active = root_section
        body_lines = []

        def flush():
            nonlocal block_ordinal
            if body_lines:
                made = _section_blocks(active, list(body_lines), ordinal_start=block_ordinal,
                                       target=target, overlap=overlap)
                blocks.extend(made)
                block_ordinal += len(made)
                body_lines.clear()

        for page_number in range(root['start'], root['end'] + 1):
            page_lines = records[page_number - 1]
            for line in page_lines:
                text = line.text.strip()
                if not text:
                    continue
                if (compact(text) == compact(root['title'])
                        or text in {'附件', '广东金融学院文件', '广 东 金 融 学 院 文 件'}):
                    continue
                heading = _heading(line, body_size, [item['title'] for item in roots])
                if heading:
                    flush()
                    kind, title, remainder = heading
                    if kind == 'document':
                        parent = root_section
                        level = parent.level + 1
                        document_section = add_section(
                            title, parent, level, page_number, root['end'])
                        chapter_section = None
                        active = document_section
                    elif kind == 'chapter':
                        parent = document_section
                        level = parent.level + 1
                        chapter_section = add_section(
                            title, parent, level, page_number, root['end'])
                        active = chapter_section
                    else:
                        parent = chapter_section or document_section
                        level = parent.level + 1
                        active = add_section(title, parent, level, page_number, root['end'])
                    if remainder:
                        body_lines.append((page_number, remainder))
                    continue
                body_lines.append((page_number, text))
        flush()
    empty_pages = [i + 1 for i, size in enumerate(page_text_lengths) if size < 30]
    if empty_pages:
        warnings.append(f'以下页面可提取文字很少，需本地 OCR 核对：{empty_pages[:30]}')
    warnings.append(f'长文档结构识别：{len(roots)} 个目录项，{len(sections)} 个章节/条款节点，{len(blocks)} 个重叠切片')
    return {'sections': sections, 'blocks': blocks, 'warnings': warnings,
            'toc_entries': toc_entries, 'toc_pages': sorted(toc_pages)}




