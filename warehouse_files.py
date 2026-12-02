"""Локальные адаптеры простых офисных документов."""
from collections import Counter
from base64 import b64decode, b64encode
from copy import copy, deepcopy
from io import BytesIO
import re
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile
from lxml import etree
from openpyxl import load_workbook
from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.styles import Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.xml.constants import SHEET_MAIN_NS, SHEET_DRAWING_NS, REL_NS, PKG_REL_NS
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.worksheet._writer import WorksheetWriter
from openpyxl.writer.excel import ExcelWriter
from docx import Document
from warehouse import alignment, blocks, compare, order


class MemoryExcelWriter(ExcelWriter):
    def write_worksheet(self, worksheet):
        # Штатный ExcelWriter пишет XML листа через NamedTemporaryFile.
        worksheet._drawing = SpreadsheetDrawing()
        worksheet._drawing.charts = worksheet._charts
        worksheet._drawing.images = worksheet._images
        with self._archive.open(worksheet.path[1:], "w") as sheet_xml:
            writer = WorksheetWriter(worksheet, out=sheet_xml)
            writer.write()
        worksheet._rels = writer._rels
        self.manifest.append(worksheet)


DRAWING_PART = re.compile(r"xl/drawings/drawing[0-9]+\.xml")
DRAWING_RELS = re.compile(r"xl/drawings/_rels/drawing[0-9]+\.xml\.rels")
SHEET_PART = re.compile(r"xl/worksheets/[^/]+\.xml")
SHEET_RELS = re.compile(r"xl/worksheets/_rels/([^/]+\.xml)\.rels")
DRAWING_TARGET = re.compile(r"(?:\.\./drawings/|/xl/drawings/)(drawing[0-9]+\.xml)")
RELATIONSHIP = f"{{{PKG_REL_NS}}}Relationship"


def inspect_drawings(drawings, sheet_refs, links):
    for sheet in sheet_refs.keys() | links.keys():
        refs = sheet_refs.get(sheet, [])
        relations = links.get(sheet, {})
        if (None in refs or len(refs) != len(set(refs)) or set(refs) != relations.keys()
                or not all(target in drawings for target in relations.values())):
            raise ValueError("В XLSX повреждена связь листа с DrawingML.")


def inspect_zip(raw, *, xlsx=False):
    with ZipFile(BytesIO(raw)) as z:
        files = z.infolist()
        if len(files)>300 or sum(f.file_size for f in files)>16*1024**2 or len(set(z.namelist()))!=len(files):
            raise ValueError("Слишком большой или неоднозначный архив.")
        drawings, sheet_refs, links = set(), {}, {}
        for f in files:
            name = f.filename.lower()
            if xlsx and name.startswith((
                "xl/pivotcache/", "xl/pivottables/", "xl/slicers/",
                "xl/threadedcomments/", "xl/embeddings/",
            )):
                raise ValueError("Сохрани простую копию XLSX без сложных объектов.")
            if name.endswith((".xml",".rels")):
                try:
                    root = etree.fromstring(z.read(f), etree.XMLParser(resolve_entities=False, no_network=True))
                except etree.XMLSyntaxError:
                    raise ValueError("В документе повреждён XML.") from None
                if root.getroottree().docinfo.doctype:
                    raise ValueError("Документ содержит внешние ссылки или DTD.")
                if xlsx and name.startswith("xl/drawings/drawing"):
                    if (not DRAWING_PART.fullmatch(f.filename) or root.tag != f"{{{SHEET_DRAWING_NS}}}wsDr"
                            or (root.text or "").strip()):
                        raise ValueError("В XLSX некорректный контейнер DrawingML.")
                    if any(isinstance(node.tag, str) or (node.tail or "").strip() for node in root):
                        raise ValueError("В XLSX есть объекты DrawingML. Удали рисунки, диаграммы и фигуры.")
                    drawings.add(f.filename)
                if xlsx and DRAWING_RELS.fullmatch(name) and (
                        root.tag != f"{{{PKG_REL_NS}}}Relationships" or len(root)):
                    raise ValueError("Контейнер DrawingML в XLSX связан с ресурсами.")
                if xlsx and SHEET_PART.fullmatch(f.filename):
                    sheet_refs[f.filename] = [node.get(f"{{{REL_NS}}}id")
                                               for node in root.iter(f"{{{SHEET_MAIN_NS}}}drawing")]
                for relation in root.iter():
                    kind = relation.get("Type", "")
                    if xlsx and kind == REL_NS + "/drawing":
                        sheet = SHEET_RELS.fullmatch(f.filename)
                        target = DRAWING_TARGET.fullmatch(relation.get("Target", ""))
                        identity = relation.get("Id")
                        if (not sheet or not target or not identity or relation.tag != RELATIONSHIP
                                or relation.get("TargetMode", "Internal") != "Internal"):
                            raise ValueError("В XLSX недопустимая связь с DrawingML.")
                        refs = links.setdefault("xl/worksheets/" + sheet[1], {})
                        if identity in refs:
                            raise ValueError("В XLSX повторяется связь с DrawingML.")
                        refs[identity] = "xl/drawings/" + target[1]
                    if relation.get("TargetMode") != "External":
                        continue
                    target = relation.get("Target", "")
                    if not (xlsx and name.endswith(".rels") and
                            relation.get("Type") == "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" and
                            urlsplit(target).scheme in {"http", "https", "mailto"}):
                        raise ValueError("Документ содержит неподдерживаемые внешние ссылки.")
            elif name.endswith(".bin"):
                raise ValueError("Встроенные программы не поддерживаются.")
            elif xlsx and name.startswith("xl/drawings/drawing"):
                raise ValueError("В XLSX некорректный контейнер DrawingML.")
        inspect_drawings(drawings, sheet_refs, links)


def identifier(cell):
    v = cell.value
    if v is None:
        return None
    if isinstance(v,str) and cell.data_type not in {"f","e"}:
        return v
    if type(v) is int and len(str(abs(v)))<=15:
        if cell.number_format in ("General","0"):
            return str(v)
        if re.fullmatch("0+",cell.number_format) and v>=0:
            return str(v).zfill(len(cell.number_format))
    raise ValueError("Используй текстовые идентификаторы или целые числа с простым форматом.")


REPORT_LABELS = ("ОТЧЁТ О СВЕРКЕ", "Записей в эталоне", "Проверено записей", "Совпадения",
                 "Пропуски", "Лишние записи", "Итог")
REPORT_MAPPING = "CUGAM_ALIGNMENT_COLUMNS"
REPORT_HEADER = 9
NAVY = PatternFill("solid", fgColor="FF244A63")
WHITE_BOLD = Font(bold=True, color="FFFFFFFF")
STRIPES = {kind: tuple(PatternFill("solid", fgColor="FF" + rgb) for rgb in colors)
           for kind, colors in {"plain": ("FFFFFF", "EFF4F7"), "match": ("E3F3E9", "CDEBD9"),
                                "missing": ("FCE8E8", "F8D5D5"), "extra": ("FFF0DF", "FFE2BF")}.items()}


def report_columns(sheet):
    mapping = sheet.defined_names.get(REPORT_MAPPING)
    if mapping is None or tuple(sheet.cell(row, 1).value for row in range(1, 8)) != REPORT_LABELS:
        return ()
    fields = mapping.attr_text or ""
    if len(fields) > 256 or not re.fullmatch(r"\$[A-Z]{1,3}\$9(?:,\$[A-Z]{1,3}\$9)+", fields):
        raise ValueError("Не удалось прочитать столбцы отчёта XLSX.")
    return tuple(field.split("$")[1] for field in fields.split(","))


def style_report(sheet, width, a, b, linked, matched, extras, reference_rows, extra_start):
    count = sum(index is not None for index in matched)
    missing = len(matched) - count
    complete = not (missing or extras)
    percent = round(count / len(matched), 4) if matched else 0
    status = "Полное совпадение" if complete else "Есть расхождения"
    for row, label in enumerate(REPORT_LABELS, 1):
        sheet.cell(row, 1, label)
    for row, value in enumerate((len(matched), count + len(extras), count, missing, len(extras), percent), 2):
        sheet.cell(row, 2, value)
    sheet["B7"].number_format = f'"{status} · "0.00%'
    colors = {**{row: "plain" for row in range(2, 7)}, 7: "match" if complete else "missing"}
    roles = {a: " — эталон", b: " — проверено"}
    for column in range(1, width + 1):
        index = column - 1
        header = sheet.cell(REPORT_HEADER, column)
        if header.value is None:
            header.value = "Столбец " + header.column_letter + roles.get(index, "")
        for cell in (sheet.cell(1, column), header):
            cell.fill, cell.font = NAVY, WHITE_BOLD
        for row, kind in colors.items():
            sheet.cell(row, column).fill = STRIPES[kind][row % 2]

    row_status = {dest + 1: "missing" if idx is None else "match" for dest, idx in zip(reference_rows, matched)}
    row_status.update((row, "extra") for row in range(extra_start + 1, extra_start + len(extras) + 1))
    involved = {a, b, *linked}
    widths = [14] * width
    widths[1] = len(status) + 13
    for row in sheet.iter_rows(min_row=2, max_row=sheet.max_row, max_col=width):
        for index, cell in enumerate(row):
            if cell.row > REPORT_HEADER:
                kind = row_status.get(cell.row, "plain") if index in involved else "plain"
                cell.fill = STRIPES[kind][cell.row % 2]
            if cell.value is not None:
                widths[index] = min(56, max(widths[index], len(str(cell.value)) + 3))
    for column, size in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column)].width = size
    sheet.freeze_panes = "A10"
    columns = ",".join(f"${get_column_letter(i + 1)}${REPORT_HEADER}" for i in (a, b, *linked))
    sheet.defined_names[REPORT_MAPPING] = DefinedName(REPORT_MAPPING, attr_text=columns)
    return tuple(sheet.cell(row, 2).value for row in range(2, 8))


def cell_record(cell, *, ignore_fill=False):
    link = cell.hyperlink
    comment = cell.comment
    style = cell._style
    if style and ignore_fill:
        style = copy(style)
        style.fillId = 0
    return (
        cell.value, cell.data_type if cell.value is not None else None,
        tuple(style) if style and any(style) else None,
        (comment.text, comment.author) if comment else None,
        (link.target, link.location, link.display, link.tooltip) if link else None,
    )


def place_cell(target, source):
    target._hyperlink = copy(source.hyperlink) if source else None
    if target.hyperlink:
        target.hyperlink.ref = target.coordinate
        target.hyperlink.id = None
    target.comment = copy(source.comment) if source else None
    target._style = copy(source._style) if source else None
    target.value = source.value if source else None
    if source:
        target.data_type = source.data_type


class Source:
    def __init__(self, item, opts, mode, limit):
        self.kind = item["kind"]
        raw = b64decode(item["data"])
        self.table = False
        self.alignment_report = False
        self.opts = opts
        self.groups = []
        self.positions = []
        if self.kind in {"xlsx","docx"}:
            inspect_zip(raw, xlsx=self.kind == "xlsx")
        if self.kind=="xlsx":
            self.book = load_workbook(BytesIO(raw), rich_text=True)
            if len(self.book.worksheets)>16:
                raise ValueError("Превышен размер таблицы.")
            if len(self.book.worksheets)>1 and "sheet" not in opts:
                raise ValueError("Выбери лист командой настройки. Листы: "+", ".join(self.book.sheetnames))
            self.sheet = self.book.worksheets[int(opts.get("sheet",1))-1]
            previous_columns = report_columns(self.sheet) if mode == "align" else ()
            if any(s.max_column * (s.max_row - (REPORT_HEADER if s is self.sheet and previous_columns else 0)) > 50000
                   for s in self.book.worksheets):
                raise ValueError("Превышен размер таблицы.")
            if any(s.merged_cells or s.tables or s._charts or s._images or any(c.data_type=="f" for c in s._cells.values()) for s in self.book.worksheets):
                raise ValueError("Сохрани простую копию без формул, объединений и объектов.")
            if self.sheet.conditional_formatting or self.sheet.auto_filter.filterColumn or self.sheet.data_validations and self.sheet.data_validations.count:
                raise ValueError("Сохрани простую копию таблицы без фильтров и правил оформления.")
            if previous_columns:
                opts = {"a": previous_columns[0], "b": previous_columns[1], "link": ",".join(previous_columns[2:]), **opts}
            if mode == "align":
                self.alignment_report = True
                if not previous_columns:
                    offset = REPORT_HEADER - int(opts.get("header", 0))
                    self.sheet.insert_rows(1, offset)
                    for index in sorted(self.sheet.row_dimensions, reverse=True):
                        dim = self.sheet.row_dimensions.pop(index)
                        dim.index = index + offset
                        self.sheet.row_dimensions[dim.index] = dim
                    for cell in self.sheet._cells.values():
                        if cell.hyperlink:
                            cell.hyperlink.ref = cell.coordinate
                opts = {**opts, "header": REPORT_HEADER}
            self.rows = list(self.sheet.rows)
            self.table = True
        elif self.kind=="docx":
            self.book = Document(BytesIO(raw))
            if sum(1 for _ in self.book.element.iter())>60000:
                raise ValueError("Слишком большой документ.")
            if self.book.tables and opts.get("sheet")!="0":
                if len(self.book.tables)>1 and "sheet" not in opts:
                    raise ValueError("Укажи номер нужной таблицы.")
                self.wordtable = self.book.tables[int(opts.get("sheet",1))-1]
                self.rows = [r.cells for r in self.wordtable.rows]
                if any(len(row)!=len(self.wordtable.columns) for row in self.rows) or self.wordtable._tbl.xpath('.//w:gridSpan|.//w:vMerge|.//w:tbl'):
                    raise ValueError("Нужна простая прямоугольная таблица Word.")
                self.table = True
            else:
                self.paras=self.book.paragraphs
                lo, hi = map(int,opts.get("area",f"1-{len(self.paras)}").split("-"))
                if not 1<=lo<=hi<=len(self.paras): raise ValueError("Проверь диапазон абзацев.")
                self.paras=self.paras[lo-1:hi]
                if "area" not in opts and any(len(p.text.split())>3 for p in self.paras):
                    raise ValueError("Выбери область абзацев: например «область 2-15».")
                lines=[p.text for p in self.paras]
        else:
            self.encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else opts.get("encoding","utf-8")
            lines=re.split(r"\r\n|\r|\n",raw.decode(self.encoding))
            if any("\x00" in s for s in lines): raise ValueError("Ожидается текстовый файл.")
        if self.table:
            self.start=int(opts.get("header",0))
            width=len(self.rows[0])
            self.a=column_index_from_string(opts.get("a","A"))-1
            self.b=column_index_from_string(opts.get("b","B"))-1
            self.link=[column_index_from_string(x)-1 for x in opts.get("link","").split(",") if x]
            if (width>2 if mode=="align" else width>1) and "a" not in opts:
                raise ValueError("Выбери столбцы через настройку «столбцы».")
            cols=[self.a]+([self.b,*self.link] if mode=="align" else [])
            if max(cols)>=width or len(set(cols))!=len(cols): raise ValueError("Проверь выбранные столбцы.")
            for col in cols[:2]:
                group=[]; positions=[]
                for i,row in enumerate(self.rows[self.start:],self.start):
                    val=identifier(row[col]) if self.kind=="xlsx" else row[col].text
                    if val not in (None,""):
                        group.append(val);positions.append(i)
                    elif mode!="align" and any(
                        (c.value not in (None, "") or c.comment or c.hyperlink) if self.kind == "xlsx" else c.text
                        for c in row
                    ):
                        raise ValueError("В заполненной строке отсутствует ключ сортировки.")
                    elif mode=="align" and col==self.b and any(
                        ((j != self.b and row[j].value not in (None, "")) or row[j].comment or row[j].hyperlink)
                        if self.kind == "xlsx" else (j != self.b and row[j].text)
                        for j in [col, *self.link]
                    ):
                        raise ValueError("У связанных данных отсутствует идентификатор.")
                self.groups.append(group);self.positions.append(positions)
        else:
            if len(lines)>limit*2+2: raise ValueError("Слишком много строк в источнике.")
            self.groups=blocks(lines)
            self.positions=[[i for i,line in enumerate(lines) if line.strip()]]
        if not self.groups or not any(self.groups) or sum(map(len,self.groups))>limit:
            raise ValueError("Пустой список или превышен предел строк.")

    def output(self, orders, plan=None):
        align = plan is not None
        expected_cells = {}
        summary = None
        discrepancies = set()
        lists=[[group[i] for i in ix] for group,ix in zip(self.groups,orders)]
        if not self.table:
            if self.kind=="text": return lists
            if self.kind=="txt":
                return "\n\n".join("\n".join(g) for g in lists).encode(self.encoding)
            targets=[self.paras[i]._p for i in self.positions[0]]
            offset=0
            for group,ix in zip(self.groups,orders):
                originals=[deepcopy(x) for x in targets[offset:offset+len(group)]]
                for idx,node in enumerate(targets[offset:offset+len(group)]):
                    if idx<len(ix): node.addprevious(originals[ix[idx]])
                    node.getparent().remove(node)
                offset+=len(group)
        else:
            width=len(self.rows[0])
            if align:
                matched, extra = plan
                cols=[self.b,*self.link]
                moves={dest:self.positions[1][idx] for dest,idx in zip(self.positions[0],matched) if idx is not None}
                extra_start = len(self.rows)
                if self.alignment_report:
                    last_untouched = max((cell.row for row in self.rows[self.start:] for cell in row
                                          if cell.column - 1 not in cols and
                                          (cell.value is not None or cell.comment or cell.hyperlink)), default=self.start)
                    extra_start = max(last_untouched, max(self.positions[0], default=self.start - 1) + 1)
                    areas = list(self.sheet._print_area.ranges)
                    left, right = 1, width
                    if areas:
                        if len(areas) != 1:
                            raise ValueError("Для отчёта задай одну прямоугольную область печати.")
                        left, right = areas[0].min_col, areas[0].max_col
                        if left != 1 or not all(left <= col + 1 <= right for col in (self.a, *cols)):
                            raise ValueError("Область печати должна включать столбец A для сводки и все столбцы сверки.")
                    # Эталон закрепляет общую строку. Лишняя запись переносит размерность
                    # своей исходной строки. Пустая позиция назначения ей ничего не передаёт.
                    extra_dimensions = [copy(self.sheet.row_dimensions.get(self.positions[1][idx] + 1)) for idx in extra]
                    references = set(self.positions[0])
                    for source in self.positions[1]:
                        if source not in references and not any(
                                cell.value is not None or cell.comment or cell.hyperlink
                                for col, cell in enumerate(self.rows[source]) if col not in cols):
                            self.sheet.row_dimensions.pop(source + 1, None)
                    for row, dimension in enumerate(extra_dimensions, extra_start + 1):
                        self.sheet.row_dimensions.pop(row, None)
                        if dimension is not None:
                            dimension.index = row
                            self.sheet.row_dimensions[row] = dimension
                    discrepancies.update(dest + 1 for dest, idx in zip(self.positions[0], matched) if idx is None)
                    discrepancies.update(range(extra_start + 1, extra_start + len(extra) + 1))
                    for row in discrepancies:
                        dimension = self.sheet.row_dimensions.get(row)
                        if dimension is not None:
                            dimension.hidden = dimension.collapsed = False
                            dimension.outlineLevel = 0
                            if dimension.height == 0:
                                dimension.height = None
                            if not dict(dimension):
                                del self.sheet.row_dimensions[row]
                for j,idx in enumerate(extra,extra_start): moves[j]=self.positions[1][idx]
                check=[self.groups[1][i] for i in matched if i is not None]+[self.groups[1][i] for i in extra]
                if Counter(check)!=Counter(self.groups[1]):raise ValueError("Ошибка сопоставления.")
            else:
                cols=range(width)
                moves={dest:self.positions[0][i] for dest,i in zip(self.positions[0],orders[0])}
            if self.kind=="xlsx":
                saved={(i,c):copy(self.rows[i][c]) for i in set(moves.values()) for c in cols}
                destinations = (set(self.positions[1]) | moves.keys()
                                if align else self.positions[0])
                for i in destinations:
                    for c in cols:
                        cell=self.sheet.cell(i+1,c+1)
                        source = saved[moves[i], c] if i in moves else None
                        expected_cells[i+1, c+1] = cell_record(source, ignore_fill=self.alignment_report) if source else (None,)*5
                        place_cell(cell, source)
                if self.alignment_report:
                    summary = style_report(self.sheet, width, self.a, self.b, self.link, matched, extra,
                                           self.positions[0], extra_start)
                    last_column = get_column_letter(width)
                    self.sheet.print_area = f"A1:{get_column_letter(right)}{self.sheet.max_row}"
                    if self.sheet.print_title_rows:
                        self.sheet.print_title_rows = f"1:{REPORT_HEADER}"
                    if self.sheet.auto_filter.ref:
                        self.sheet.auto_filter.ref = f"A{REPORT_HEADER}:{last_column}{self.sheet.max_row}"
            else:
                saved={(i,c):deepcopy(self.rows[i][c]._tc) for i in set(moves.values()) for c in cols}
                for i in range(self.start,max([len(self.rows)-1,*moves])+1):
                    row=self.rows[i] if i<len(self.rows) else self.wordtable.add_row().cells
                    for c in cols:
                        if i in moves:
                            node=row[c]._tc;node.getparent().replace(node,deepcopy(saved[moves[i],c]))
                        else: row[c].text=""
        stream=BytesIO()
        if self.kind == "xlsx":
            with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
                MemoryExcelWriter(self.book, archive).write_data()
        else:
            self.book.save(stream)
        if self.table:
            if self.kind=="xlsx":
                reopened=load_workbook(BytesIO(stream.getvalue()), rich_text=True)[self.sheet.title]
                if summary is not None and (not report_columns(reopened) or
                        tuple(reopened.cell(row, 2).value for row in range(2, 8)) != summary or
                        reopened.print_area != self.sheet.print_area or
                        reopened.print_title_rows != self.sheet.print_title_rows or
                        reopened.auto_filter.ref != self.sheet.auto_filter.ref or
                        any((dim := reopened.row_dimensions.get(row)) is not None and
                            (dim.hidden or dim.height == 0 or dim.outlineLevel or dim.collapsed)
                            for row in discrepancies) or
                        {idx: dict(dim) for idx, dim in reopened.row_dimensions.items()} !=
                        {idx: dict(dim) for idx, dim in self.sheet.row_dimensions.items()} or
                        reopened.freeze_panes != "A10" or any(cell.value is not None for cell in reopened[8])):
                    raise ValueError("Контрольное чтение XLSX обнаружило ошибку в отчёте.")
                for position, record in expected_cells.items():
                    cell = reopened.cell(*position)
                    if cell_record(cell, ignore_fill=self.alignment_report) != record or cell.hyperlink and cell.hyperlink.ref != cell.coordinate:
                        raise ValueError("Контрольное чтение XLSX обнаружило изменение атрибутов записи.")
                rows=list(reopened.rows)
                read=identifier
            else:
                reopened=Document(BytesIO(stream.getvalue()))
                rows=[r.cells for r in reopened.tables[int(self.opts.get("sheet",1))-1].rows]
                read=lambda cell:cell.text
            values=[read(r[self.a]) for r in rows[self.start:]]
            if [v for v in values if v not in (None,"")] != (self.groups[0] if align else lists[0]):
                raise ValueError("Контрольное чтение результата обнаружило изменение строк.")
            if align:
                actual=[read(r[self.b]) for r in rows[self.start:]]
                target=[None]*(len(rows)-self.start)
                for dest,idx in zip(self.positions[0],matched):
                    if idx is not None:target[dest-self.start]=self.groups[1][idx]
                for dest,idx in enumerate(extra,extra_start-self.start):target[dest]=self.groups[1][idx]
                if [v if v!="" else None for v in actual]!=target:
                    raise ValueError("Контрольное чтение обнаружило расхождение в проверяемом столбце.")
        return stream.getvalue()


def process(request):
    mode=request["mode"]
    sources=[Source(it,it.get("opts",{}),mode,request["limit"]) for it in request["items"]]
    groups=[g for src in sources for g in src.groups]
    plan = None
    if mode in {"quick","ref","align"}:
        if len(groups)!=2 or mode=="align" and not sources[0].table or mode=="ref" and len(sources)!=2:
            raise ValueError("Для сверки нужны ровно два списка. Раздели блоки пустой строкой либо выбери сверку с эталоном.")
        if mode == "align":
            plan = alignment(*groups)
        report = ["Сверка завершена"] if sources[0].alignment_report else compare(*groups)
    else:
        report=[]
    outputs=[]
    for src in sources:
        orders=[]
        for g in src.groups:
            ix,info=order(g,mode,request.get("expected"));orders.append(ix)
            if mode not in {"quick","ref","align"}:report.extend(info)
        out=src.output(orders,plan)
        outputs.append({"kind":src.kind,"data":out if isinstance(out,list) else b64encode(out).decode()})
    return {"report":"\n".join([*report,"Потерь: 0"]), "outputs":outputs}
