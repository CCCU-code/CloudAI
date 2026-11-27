import hashlib
import os
import ipaddress
import re
import socket
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit, urljoin
import httpx
from bs4 import BeautifulSoup
from sqlalchemy import delete, select
from .config import DATA, MAX_FILE, SCHOOL, EMBED_MODEL, is_official_host
from .db import Document, Chunk, ChunkContext, DocumentSection, Competition, Candidate, Audit, timestamp
from .model import embeddings

def uid():
    return str(uuid.uuid4())

def validate_url(url):
    p = urlsplit(url)
    host = (p.hostname or '').lower()
    if p.scheme not in ('http', 'https') or p.username or p.password or p.port not in (None, 80, 443):
        raise ValueError('仅允许无凭据的 HTTP/HTTPS 官网链接')
    if not is_official_host(host):
        raise ValueError(f'当前导入范围仅限{SCHOOL}官网；其他来源请导入授权文件')
    addresses = socket.getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80))
    if any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('禁止访问本地或内网地址')
    return url

_archive_client = ContextVar('archive_fetch_client', default=None)


@contextmanager
def pooled_archive_fetches():
    """Reuse HTTP connections within one locked batch; no global session."""
    if _archive_client.get() is not None:
        yield
        return
    with httpx.Client(timeout=35, follow_redirects=False, trust_env=False,
            headers={'User-Agent': 'CampusAgent/0.1 (public notices; local archive)'},
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4,
                                keepalive_expiry=30)) as client:
        token = _archive_client.set(client)
        try:
            yield
        finally:
            _archive_client.reset(token)


@contextmanager
def fetch_client():
    shared = _archive_client.get()
    if shared is not None:
        # Preserve anonymous fetch isolation while reusing only the transport.
        shared.cookies.clear()
        yield shared
    else:
        with httpx.Client(timeout=35, follow_redirects=False, trust_env=False,
                headers={'User-Agent': 'CampusAgent/0.1 (public notices; local archive)'}) as client:
            yield client


def fetch(url, guard=None):
    # 每一跳单独核验，避免重定向进入校内系统或本地服务。
    # Optional caller policy runs before DNS or HTTP on the initial URL and
    # every redirect. Other import callers retain their existing URL checks.
    with fetch_client() as client:
        for _ in range(5):
            if guard is not None:
                guard(url)
            validate_url(url)
            with client.stream('GET', url) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    url = urljoin(url, r.headers['location'])
                    continue
                r.raise_for_status()
                content = bytearray()
                for block in r.iter_bytes():
                    content.extend(block)
                    if len(content) > MAX_FILE:
                        raise ValueError('资料超过 20MB，需拆分后导入')
                return bytes(content), r.headers.get('content-type', ''), url
    raise ValueError('重定向次数过多')

def paragraphs(text):
    # 保留段落顺序；长段落分窗，定位含偏移。
    blocks = []
    for n, line in enumerate(text.splitlines(), 1):
        line = re.sub(r'[ \t]+', ' ', line).strip()
        if len(line) < 2:
            continue
        for start in range(0, len(line), 900):
            blocks.append((f'段落 {n} / 字符 {start + 1}', line[start:start+1000]))
    return blocks

def pdf_text_paragraphs(page, page_number, fallback_text):
    """Group PDF text lines into paragraphs without splitting normal prose."""
    try:
        lines = page.extract_text_lines()
    except Exception:
        lines = []
    entries = []
    for line in lines:
        value = re.sub(r'\s+', ' ', line.get('text') or '').strip()
        if value:
            entries.append((float(line.get('top', 0)), float(line.get('bottom', 0)), value))
    if not entries:
        value = re.sub(r'\s+', ' ', fallback_text or '').strip()
        return [(f'第 {page_number} 页 / 段落 1', value)] if value else []

    gaps = [max(0, entries[i][0] - entries[i - 1][1]) for i in range(1, len(entries))]
    positive = sorted(gap for gap in gaps if gap > 0)
    baseline = positive[len(positive) // 2] if positive else 4.0
    threshold = max(baseline * 1.7, baseline + 4)

    def join_lines(values):
        text = ''
        for value in values:
            if text and re.search(r'[A-Za-z0-9]$', text) and re.match(r'[A-Za-z0-9]', value):
                text += ' '
            text += value
        return text

    paragraphs, current = [], []
    for index, (_, _, value) in enumerate(entries):
        if current and gaps[index - 1] > threshold:
            paragraphs.append(join_lines(current))
            current = []
        current.append(value)
    if current:
        paragraphs.append(join_lines(current))
    return [(f'第 {page_number} 页 / 段落 {number}', text)
            for number, text in enumerate(paragraphs, 1) if text.strip()]


def pdf_page_blocks(text, page_number):
    """Keep a whole PDF page in bounded windows so table relationships survive."""
    cleaned = re.sub(r'\n{3,}', '\n\n', (text or '').strip())
    if not cleaned:
        return []
    blocks = []
    for start in range(0, len(cleaned), 1600):
        blocks.append((f'第 {page_number} 页 / 全文 / 字符 {start + 1}',
                       cleaned[start:start + 1800]))
    return blocks


def pdf_table_blocks(page, page_number, heading=None):
    """Flatten each PDF table row with its own nearest table heading."""
    blocks = []
    try:
        tables = page.find_tables()
    except Exception:
        return blocks
    compact = lambda value: re.sub(r'\s+', ' ', value or '').strip()
    for table_index, table in enumerate(tables[:20], 1):
        rows = table.extract()
        if not rows or len(rows) < 2:
            continue
        table_heading = heading
        try:
            top = table.bbox[1]
            above = page.crop((0, max(0, top - 60), page.width, top)).extract_text() or ''
            candidates = [compact(line) for line in above.splitlines() if len(compact(line)) >= 6]
            if candidates:
                table_heading = max(candidates, key=len)
        except Exception:
            pass
        header = [compact(value) for value in rows[0]]
        for row_index, row in enumerate(rows[1:], 2):
            fields = []
            for column, value in enumerate(row):
                value = compact(value)
                if not value:
                    continue
                label = header[column] if column < len(header) and header[column] else (
                    '项目' if column == 0 else f'列 {column + 1}')
                fields.append(f'{label}={value}')
            if not fields:
                continue
            prefix = f'{compact(table_heading)}；' if table_heading else ''
            text = prefix + f'表 {table_index} 行 {row_index}：' + '；'.join(fields)
            blocks.append((f'第 {page_number} 页 / 表 {table_index} / 行 {row_index}', text[:1000]))
    return blocks

def preferred_document_title(filename, parsed_title):
    stem = Path(filename).stem.strip()
    value = re.sub(r'\s+', ' ', parsed_title or '').strip()
    compact = re.sub(r'\s+', '', value)
    if not value:
        return stem
    if (value.count('.') >= 6 or '……' in value or compact in {SCHOOL, '文件'}
            or (compact.endswith('文件') and len(compact) <= 20)):
        return stem or value
    return value


def parse(content, suffix, source_url=None):
    title, published, publisher, links = None, None, None, []
    warnings = []
    # Historical WebPlus originals retain their .psp raw_name. Route only
    # positively identified HTML; never rename the original or infer a type
    # from the URL alone, and never fetch embedded resources here.
    if suffix == '.psp':
        prefix = content[:4096].removeprefix(b'\xef\xbb\xbf').lstrip()
        if b'\x00' in prefix or not re.match(br'(?:<!doctype\s+html(?:\s|>)|<html(?:\s|>))', prefix, re.I):
            raise ValueError('PSP 原件未识别为 HTML；保留原件，需核验实际格式')
        suffix = '.html'
        warnings.append('历史 PSP 原件按已识别的 HTML 只读解析；原件名称、来源和审核状态不变。')
    from .file_formats import office_package_suffix
    detected = office_package_suffix(content,suffix)
    if detected and detected != suffix:
        warnings.append(f'原件后缀 {suffix} 与内部OOXML格式 {detected} 不一致；按内部格式只读解析，未修改原件或来源。')
        suffix = detected
    if suffix in ('.html', '.htm'):
        soup = BeautifulSoup(content, 'html.parser', from_encoding='utf-8')
        heading = soup.select_one('.arti_title, .Article_Title, .article-title, h1')
        title = heading.get_text(' ', strip=True) if heading else (soup.title.get_text(strip=True) if soup.title else None)
        page_text = soup.get_text(' ', strip=True)
        date_match = re.search(r'(?:发布时间|发布日期|发布于)[：:\s]*(\d{4}-\d{2}-\d{2})', page_text)
        published = date_match.group(1) if date_match else None
        if published is None:
            from .html_metadata import displayed_article_date
            published,date_warnings,_=displayed_article_date(soup)
            warnings.extend(date_warnings)
        body = soup.select_one('.wp_articlecontent, .Article_Content, .article-content, #content')
        if body is None:
            body = soup.body or soup
            warnings.append('未找到固定正文容器；请审核是否含导航内容')
        for node in body.select('script, style, nav, footer'):
            node.decompose()
        if source_url:
            for anchor in body.select('a[href]'):
                link = urljoin(source_url, anchor['href'])
                if re.search(r'\.(pdf|docx?|xlsx?|png|jpe?g)(?:\?|$)', link, re.I):
                    links.append({'title': anchor.get_text(strip=True), 'url': link, 'status': 'not_imported'})
        # 内联 span 不应切断“我校报名时间：即日起至”和后面的日期。
        nodes = body.find_all(['p', 'tr', 'li', 'h2', 'h3'])
        blocks = [(f'网页段落 {n}', node.get_text(' ', strip=True)) for n,node in enumerate(nodes,1) if node.get_text(' ',strip=True)]
        # Empty layout/image paragraphs do not prove the article has no text.
        # Preserve normal paragraph locations; use the existing body fallback
        # only when none of the structural nodes yielded literal text.
        if not blocks:
            blocks = paragraphs(body.get_text('\n', strip=True))
        blocks = [(loc + f' / 字符 {i+1}', text[i:i+1000]) for loc,text in blocks for i in range(0,len(text),900)]
        # 来源子域名不等于发布单位，保留未知，交由来源正文/教师审核。
        publisher = None
    elif suffix == '.pdf':
        import pdfplumber
        import logging
        logging.getLogger('pdfminer').setLevel(logging.ERROR)
        from io import BytesIO
        blocks = []
        with pdfplumber.open(BytesIO(content)) as reader:
            if len(reader.pages) > 300:
                raise ValueError('PDF 超过 300 页，需拆分')
            ocr_pages = 0
            for n, page in enumerate(reader.pages, 1):
                # 官方 PDF 存在同位置重复字形；仅消除重叠字形，不猜测文字。
                text = page.dedupe_chars(extra_attrs=()).extract_text() or ''
                page_lines = [line.strip() for line in text.splitlines() if line.strip()]
                page_heading = page_lines[0] if page_lines else None
                if title is None and page_heading:
                    title = page_heading[:300]
                if len(text.strip()) < 20:
                    if ocr_pages >= 20:
                        warnings.append(f'第 {n} 页待 OCR；单文件限 20 个扫描页，请拆分')
                        continue
                    import pypdfium2
                    pdf = pypdfium2.PdfDocument(content)
                    bitmap = pdf[n-1].render(scale=1.5)
                    try:
                        raster = bitmap.to_numpy()
                        result = local_ocr(raster)
                        from .raster_ocr import positioned_blocks
                        page_blocks, page_warnings = positioned_blocks(result, raster.shape[1], raster.shape[0], f'第 {n} 页 / ')
                        blocks.extend(page_blocks)
                        warnings.extend(page_warnings)
                        warnings.append(f'第 {n} 页 OCR xy为1.5倍页面渲染像素坐标；各框独立，不推定跨框日期或表格关系')
                        if not result:
                            warnings.append(f'第 {n} 页 OCR 无结果，待 OCR 复核')
                        else:
                            warnings.append(f'第 {n} 页使用本地 OCR；关键字段须人工核对图像')
                    finally:
                        bitmap.close(); pdf.close()
                    ocr_pages += 1
                else:
                    try:
                        tables = page.find_tables()
                    except Exception:
                        tables = []
                    if tables:
                        blocks.extend(pdf_page_blocks(text, n))
                        try:
                            blocks.extend(pdf_table_blocks(page, n, page_heading))
                        except Exception as exc:
                            warnings.append(f'第 {n} 页表格结构化失败：{type(exc).__name__}；已保留整页文本')
                    else:
                        blocks.extend(pdf_text_paragraphs(page, n, text))
    elif suffix == '.docx':
        from docx import Document as WordDocument
        from io import BytesIO
        word = WordDocument(BytesIO(content))
        paragraph_blocks = [(f'Word 段落 {n}', p.text)
                            for n, p in enumerate(word.paragraphs, 1) if p.text.strip()]
        blocks = paragraph_blocks
        if title is None and paragraph_blocks:
            title = re.sub(r'\s+', ' ', paragraph_blocks[0][1]).strip()[:300]
        compact = lambda value: re.sub(r'\s+', ' ', value or '').strip()
        for table_number, table in enumerate(word.tables, 1):
            rows = [[compact(cell.text) for cell in row.cells] for row in table.rows]
            if not rows:
                continue
            header = rows[0]
            for row_number, row in enumerate(rows[1:], 2):
                fields = []
                for column, value in enumerate(row):
                    if not value:
                        continue
                    label = header[column] if column < len(header) and header[column] else f'列 {column + 1}'
                    fields.append(f'{label}={value}')
                if fields:
                    prefix = f'{title}；' if title else ''
                    blocks.append((f'Word 表 {table_number} 行 {row_number}',
                                   prefix + '；'.join(fields)))
        from .docx_images import extract_docx_images
        image_blocks, image_warnings = extract_docx_images(word, local_ocr)
        blocks.extend(image_blocks)
        warnings.extend(image_warnings)
    elif suffix == '.xlsx':
        from openpyxl import load_workbook
        from io import BytesIO
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
        blocks = []
        try:
            for sheet in workbook:
                for n, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    if n > 10000:
                        warnings.append(f'{sheet.title} 超过 10000 行；已截断，需拆分')
                        break
                    text = ' | '.join('' if v is None else str(v) for v in row)
                    if text.strip(' |'):
                        blocks.append((f'工作表 {sheet.title} 行 {n}', text))
        finally:
            workbook.close()
        warnings.append('XLSX本地只读解析；不执行宏、不计算公式，仅保留缓存值，图表和嵌入对象未解析')
    elif suffix == '.xls':
        import xlrd
        workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        blocks = []
        try:
            for sheet in workbook.sheets():
                for n in range(min(sheet.nrows, 10000)):
                    values = []
                    for cell in sheet.row(n):
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            value = xlrd.xldate_as_datetime(cell.value, workbook.datemode).isoformat(sep=' ')
                        elif cell.ctype == xlrd.XL_CELL_NUMBER and cell.value.is_integer():
                            value = str(int(cell.value))
                        else:
                            value = str(cell.value) if cell.value != '' else ''
                        values.append(value)
                    text = ' | '.join(values)
                    if text.strip(' |'):
                        blocks.append((f'工作表 {sheet.name} 行 {n+1}', text))
                if sheet.nrows > 10000:
                    warnings.append(f'{sheet.name} 超过 10000 行；已截断，需拆分')
        finally:
            workbook.release_resources()
        warnings.append('旧版XLS本地只读解析；不执行宏，不计算公式，仅保留缓存单元格值；图表和嵌入对象未解析')
    elif suffix in ('.png', '.jpg', '.jpeg', '.webp'):
        import numpy as np
        import cv2
        image = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None or image.shape[0] * image.shape[1] > 25000000:
            raise ValueError('图片无效或超过 2500 万像素')
        result = local_ocr(image)
        from .raster_ocr import positioned_blocks
        blocks, ocr_warnings = positioned_blocks(result, image.shape[1], image.shape[0])
        warnings.extend(ocr_warnings)
        warnings.append('OCR xy为原图像素坐标；各框独立，不推定跨框日期或表格关系')
        warnings.append('OCR 候选：所有日期、人数和资格均须人工复核')
    elif suffix in ('.txt', '.md', '.csv'):
        try:
            text = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = content.decode('gb18030')
        blocks = paragraphs(text)
    else:
        raise ValueError('不支持该文件格式；旧版 DOC/XLS 请另存为 DOCX/XLSX')
    return title, published, publisher, blocks, warnings, links


_ocr_engine = None
def parse_with_structure(content, suffix, source_url=None, filename=None):
    """Parse a document, returning optional section tree and structured blocks."""
    if suffix == '.pdf':
        from .document_structure import structured_pdf
        source_name = filename or Path(urlsplit(source_url).path).name or 'document.pdf'
        try:
            structured = structured_pdf(content, source_name)
        except Exception:
            structured = None
        if structured is not None:
            return (None, None, None, structured['blocks'], structured['warnings'], [],
                    structured)
    title, published, publisher, blocks, warnings, links = parse(content, suffix, source_url)
    return title, published, publisher, blocks, warnings, links, None


def block_parts(block):
    if isinstance(block, tuple):
        location, text = block
        return {'location': location, 'text': text, 'section_path': '',
                'section_title': '', 'start_page': None, 'end_page': None,
                'ordinal': 0, 'overlap_before': 0, 'overlap_after': 0}
    return {'location': block.location, 'text': block.text,
            'section_path': block.section_path, 'section_title': block.section_title,
            'start_page': block.start_page, 'end_page': block.end_page,
            'ordinal': block.ordinal, 'overlap_before': block.overlap_before,
            'overlap_after': block.overlap_after}


def save_document_structure(session, doc, structure, chunk_pairs):
    """Persist the section tree and chunk-to-section context mapping."""
    if not structure:
        return 0
    section_ids = {}
    for section in structure.get('sections', []):
        if not section.path or section.path in section_ids:
            continue
        section_ids[section.path] = uid()
    written = set()
    for section in structure.get('sections', []):
        section_id = section_ids.get(section.path)
        if not section_id or section.path in written:
            continue
        written.add(section.path)
        session.add(DocumentSection(
            id=section_id, document_id=doc.id,
            parent_id=section_ids.get(section.parent_path),
            ordinal=section.ordinal, level=section.level, title=section.title,
            path=section.path, start_page=section.start_page, end_page=section.end_page))
    session.flush()
    for chunk, parts in chunk_pairs:
        path = parts.get('section_path') or ''
        session.add(ChunkContext(
            chunk_id=chunk.id, section_id=section_ids.get(path),
            section_path=path, overlap_before=parts.get('overlap_before') or 0,
            overlap_after=parts.get('overlap_after') or 0))
    session.flush()
    return len(section_ids)


def local_ocr(image):
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    result, _ = _ocr_engine(image)
    return result

def extract_candidates(session, comp, chunks, document):
    year = comp.year
    for chunk in chunks:
        text = chunk.text
        fields = []
        if re.search(r'参赛对象|全校学生|本科生|研究生|跨专业|年级|在校学生', text):
            fields.append(('eligibility', {'text': text}))
        if re.search(r'报名时间|报名截止|报名.*至', text):
            # 跨段、省略年份/时间、24:00 都保留原文精度，不猜测截止。
            # 同段可能先写开放时间再写截止；不能把第一个日期当截止。
            normalized=re.sub(r'(\d)\s+(\d)(?=\s*日)',r'\1\2',text)
            all_dates=re.findall(r'\d{1,2}\s*月\s*\d{1,2}\s*日',normalized)
            if len(all_dates)>1:
                fields.append(('internal_deadline' if re.search(r'我校报名|校内.*报名|校赛.*报名',text) else 'organizer_deadline',{'text':text,'precision':'ambiguous','timezone':'Asia/Shanghai','reason':'同段存在多个日期，需分别核对开始与截止'}))
            match = None if len(all_dates)>1 else re.search(r'(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*[:：]\s*(\d{2})', normalized)
            if not match and len(all_dates)<=1:
                match = re.search(r'(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日', normalized)
            if match and ('截止' in text or '至' in text):
                y = int(match[1]) if match[1] else year
                if y:
                    value = {'value': f'{y:04d}-{int(match[2]):02d}-{int(match[3]):02d}', 'precision': 'date', 'timezone': 'Asia/Shanghai', 'year_inferred': not bool(match[1])}
                    if len(match.groups()) == 5:
                        hour = int(match[4])
                        value.update(value=value['value'] + f'T{hour:02d}:{int(match[5]):02d}:00+08:00', precision='minute')
                        if hour == 24:
                            value = {'text': text, 'precision': 'ambiguous', 'timezone': 'Asia/Shanghai'}
                    internal = bool(re.search(r'我校报名|校内.*报名|校赛.*报名|校赛参赛报名', text))
                    fields.append(('internal_deadline' if internal else 'organizer_deadline', value))
        if re.search(r'每[支个]?队.*\d.*人|[组队团队].*人数', text):
            fields.append(('team_size', {'text': text}))
        if re.search(r'费用|收费|报销', text):
            fields.append(('fee', {'text': text}))
        if re.search(r'材料|提交|承诺书|论文|报名表', text):
            fields.append(('materials', {'text': text}))
        if re.search(r'报名方式|报名.*群|报名.*网|报名入口', text):
            fields.append(('registration', {'text': text}))
        if re.search(r'认定|学分|奖励|一类|二类|三类', text):
            fields.append(('recognition', {'text': text}))
        for field, value in fields:
            session.add(Candidate(id=uid(), competition_id=comp.id, field=field, value=value, quote=text, chunk_id=chunk.id))

def ingest_bytes(session, content, filename, url=None, visibility='private', kind='notice', parent_id=None, embed=True, auto_publish=False):
    digest = hashlib.sha256(content).hexdigest()
    existing = session.scalar(select(Document).where(Document.sha256 == digest, Document.source_url == url, Document.visibility == visibility))
    if existing:
        existing.checked_at = timestamp()
        if auto_publish:
            existing.status = 'published'
            existing.visibility = 'public'
        if parent_id and not existing.parent_id:
            existing.parent_id = parent_id
        link_attachment(session, parent_id, url, existing)
        session.commit()
        return existing, True
    suffix = Path(urlsplit(url).path if url else filename).suffix.lower()
    if suffix in ('.htm', '.psp', '') and url:
        suffix = '.html'
    raw_name = digest + suffix
    raw_path = DATA / 'raw' / raw_name
    # Never overwrite an existing original, even when a duplicate source URL
    # legitimately needs its own provenance document.
    staged = raw_path.with_name(raw_name + '.' + uid() + '.incoming')
    try:
        with staged.open('xb') as original:
            original.write(content)
        try:
            os.link(staged, raw_path)  # atomic no-replace on the local NTFS store
        except FileExistsError:
            if hashlib.sha256(raw_path.read_bytes()).hexdigest() != digest:
                raise ValueError('Existing original differs from its SHA256; retained without overwrite.')
    finally:
        staged.unlink(missing_ok=True)
    doc = Document(id=uid(), title=filename, source_url=url, sha256=digest, raw_name=raw_name, mime=suffix, visibility=visibility, kind=kind, parent_id=parent_id)
    session.add(doc)
    session.flush()
    try:
        title, published, publisher, blocks, warnings, links, structure = parse_with_structure(
            content, suffix, url, filename)
        doc.title = preferred_document_title(filename, title)
        doc.published_at, doc.publisher, doc.attachments = published, publisher, links
        chunks, chunk_pairs = [], []
        for block in blocks:
            parts = block_parts(block)
            if not parts['text'].strip():
                continue
            chunk = Chunk(id=uid(), document_id=doc.id, text=parts['text'],
                          location=parts['location'])
            chunks.append(chunk)
            chunk_pairs.append((chunk, parts))
        if not chunks:
            empty_messages = {
                '.html': '未提取到网页正文；请核验正文容器及嵌入附件、正文图片的独立处理结果',
                '.htm': '未提取到网页正文；请核验正文容器及嵌入附件、正文图片的独立处理结果',
                '.pdf': '未提取到 PDF 正文；文字提取和本地 OCR 无可用结果，请核对原页及文件限制',
            }
            doc.status, doc.error = 'parse_failed', empty_messages.get(
                suffix, '未提取到可检索文本；请核验原件内容、文件格式及图像清晰度')
        elif auto_publish:
            doc.status = 'published'
            doc.visibility = 'public'
        elif any('待 OCR' in warning or '截断' in warning for warning in warnings):
            doc.status = 'partial_parse'
        session.add_all(chunks)
        session.flush()
        if structure:
            save_document_structure(session, doc, structure, chunk_pairs)
        if embed and chunks:
            try:
                context_by_chunk = {chunk.id: parts.get('section_path') or ''
                                    for chunk, parts in chunk_pairs}
                for i in range(0, len(chunks), 12):
                    batch = chunks[i:i+12]
                    vectors = embeddings([doc.title + '\n' + context_by_chunk.get(c.id, '') + '\n' + c.text
                                          for c in batch])
                    for c, vector in zip(batch, vectors):
                        c.vector, c.embedding_model = vector, EMBED_MODEL
            except Exception as exc:
                warnings.append(f'语义索引未完成：{type(exc).__name__}；仍可关键词检索')
        # 相同 URL 再发布视为修订候选；审核发布前旧版仍有效。
        previous = session.scalars(select(Document).where(Document.source_url == url, Document.id != doc.id).order_by(Document.version.desc())).first() if url else None
        if previous:
            doc.version, doc.supersedes = previous.version + 1, previous.id
            warnings.append('同来源内容已变更：须审核后替代旧版')
        years = re.findall(r'(20\d{2})', doc.title)
        year = int(years[0]) if years else None
        full_text = '\n'.join(c.text for c in chunks)
        if year and re.search(rf'20\d{{2}}年.*(?:开始|集训)', full_text):
            for wrong in re.findall(r'(20\d{2})年.{0,25}(?:开始|集训)', full_text):
                if int(wrong) != year:
                    warnings.append(f'年份冲突：标题 {year}，正文 {wrong}；需联系发布单位核实')
        if auto_publish:
            previous_title = session.scalars(select(Document).where(
                Document.id != doc.id, Document.title == doc.title, Document.kind == kind,
                Document.visibility == 'public', Document.status == 'published'
            ).order_by(Document.version.desc(), Document.imported_at.desc())).first()
            if previous_title:
                doc.version = previous_title.version + 1
                doc.supersedes = previous_title.id
                previous_title.status = 'superseded'
                warnings.append('检测到同名资料更新，旧版本已自动下线')
        doc.warnings = warnings
        if kind == 'notice' and chunks and not auto_publish:
            comp = Competition(id=uid(), name=doc.title, year=year, document_id=doc.id, school=SCHOOL, fields={})
            session.add(comp)
            session.flush()
            extract_candidates(session, comp, chunks, doc)
    except Exception as exc:
        doc.status, doc.error = 'parse_failed', f'{type(exc).__name__}: {str(exc)[:400]}'
    link_attachment(session, parent_id, url, doc)
    session.add(Audit(id=uid(), action='import', entity_id=doc.id, changes={'sha256': digest, 'status': doc.status}))
    session.commit()
    return doc, False


def link_attachment(session, parent_id, url, doc):
    parent = session.get(Document, parent_id) if parent_id else None
    if parent:
        parent.attachments = [{**a, 'status':doc.status, 'document_id':doc.id} if a['url']==url else a for a in parent.attachments]

def reparse_document(session, doc, embed=True):
    """Rebuild chunks from the immutable original and publish them immediately."""
    raw_path = DATA / 'raw' / doc.raw_name
    if not raw_path.exists():
        raise FileNotFoundError('原始文件不存在，无法重新解析')
    content = raw_path.read_bytes()
    chunk_ids = list(session.scalars(select(Chunk.id).where(Chunk.document_id == doc.id)))
    if chunk_ids:
        session.execute(delete(Candidate).where(Candidate.chunk_id.in_(chunk_ids)))
    session.execute(delete(Chunk).where(Chunk.document_id == doc.id))
    title, published, publisher, blocks, warnings, links, structure = parse_with_structure(
        content, doc.mime, doc.source_url,
        doc.title + (Path(doc.raw_name).suffix or doc.mime))
    doc.title = title or doc.title
    doc.published_at = published
    doc.publisher = publisher
    doc.attachments = links
    chunks, chunk_pairs = [], []
    for block in blocks:
        parts = block_parts(block)
        if not parts['text'].strip():
            continue
        chunk = Chunk(id=uid(), document_id=doc.id, text=parts['text'],
                      location=parts['location'])
        chunks.append(chunk)
        chunk_pairs.append((chunk, parts))
    if not chunks:
        doc.status = 'parse_failed'
        doc.visibility = 'public'
        doc.error = '未提取到可检索文本；请核对原始 PDF 内容或扫描清晰度'
        doc.warnings = warnings
        session.commit()
        return doc, 0
    doc.status = 'published'
    doc.visibility = 'public'
    doc.error = None
    session.add_all(chunks)
    session.flush()
    if structure:
        save_document_structure(session, doc, structure, chunk_pairs)
    if embed:
        try:
            context_by_chunk = {chunk.id: parts.get('section_path') or ''
                                for chunk, parts in chunk_pairs}
            for i in range(0, len(chunks), 12):
                batch = chunks[i:i + 12]
                vectors = embeddings([doc.title + '\n' + context_by_chunk.get(chunk.id, '') + '\n' + chunk.text
                                      for chunk in batch])
                for chunk, vector in zip(batch, vectors):
                    chunk.vector, chunk.embedding_model = vector, EMBED_MODEL
        except Exception as exc:
            warnings.append(f'语义索引未完成：{type(exc).__name__}；仍可关键词检索')
    doc.warnings = warnings
    doc.checked_at = timestamp()
    session.add(Audit(id=uid(), action='reparse', entity_id=doc.id,
                      changes={'chunks': len(chunks), 'status': doc.status}))
    session.commit()
    return doc, len(chunks)


def ingest_url(session, url, kind='notice', embed=True, parent_id=None):
    content, mime, final_url = fetch(url)
    return ingest_bytes(session, content, Path(urlsplit(final_url).path).name, final_url, 'public', kind, parent_id, embed)







