"""Локальный Office и OCR. Внешние бинарники получают только фиксированные параметры."""

import csv
from datetime import date, datetime, time as cell_time
from io import BytesIO, StringIO
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from openpyxl import Workbook, load_workbook
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from xml.etree.ElementTree import iterparse
from PIL import ImageOps
from pypdf import PdfReader

from document_media import Buffer, FONT, OutputLimit, write_pdf
from document_validation import decode_text, MIB, require, DocumentError

LO = Path("/usr/bin/libreoffice")
OCR = Path("/usr/bin/tesseract")
FILTERS = {"docx": "writer", "odt": "writer", "xlsx": "calc", "pptx": "impress", "odp": "impress"}
MODULES = {"writer": "libswlo.so", "calc": "libsclo.so", "impress": "libsdlo.so"}
LANGUAGES = {"rus", "eng", "rus+eng"}
ENGINES = Path("/usr/lib/libreoffice/program")


def capabilities():
    roots = [Path("/usr/share/tesseract-ocr/5/tessdata"), Path("/usr/share/tesseract-ocr/4.00/tessdata"),
             Path("/usr/share/tessdata")]
    available = [lang for lang in ("rus", "eng") if any((root / (lang + ".traineddata")).is_file() for root in roots)]
    return {"font": FONT.is_file(), "ocr": bool(OCR.is_file() and available), "languages": available,
            "office": [kind for kind, engine in FILTERS.items() if LO.is_file() and (ENGINES / MODULES[engine]).is_file()]}


def size_of(path, cap):
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for name in files:
            item = Path(root) / name
            try:
                file = item.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(file.st_mode):
                total += file.st_size
            if total > cap:
                return total
    return total


def run_tool(args, folder, deadline, *, output=None, profile_limit=None):
    # В production вызов возможен только из socket-activated cugamwork service.
    require(os.geteuid() != 0, "Преобразователь не запускается от root.")
    require(monotonic() < deadline, "Превышен срок обработки.")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(folder), "TMPDIR": str(folder), "LANG": "C.UTF-8",
           "SAL_USE_VCLPLUGIN": "svp", "SAL_DISABLE_OPENCL": "1", "OMP_THREAD_LIMIT": "1",
           "XDG_CACHE_HOME": str(folder / "cache")}
    with subprocess.Popen([str(a) for a in args], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                          stdout=output or subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=True) as worker:
        try:
            while True:
                require(monotonic() < deadline, "Преобразователь превысил срок обработки.")
                if profile_limit:
                    require(size_of(folder / "profile", profile_limit) <= profile_limit,
                            "Профиль LibreOffice превысил лимит.")
                try:
                    return_code = worker.wait(timeout=min(0.18, max(0.01, deadline-monotonic())))
                except subprocess.TimeoutExpired:
                    continue
                require(return_code == 0, "Локальный преобразователь вернул ошибку.")
                return
        finally:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.wait()


def office_temp_pdf(raw, kind, opts, limits, deadline):
    require(kind in capabilities()["office"], "Для этого формата не установлен модуль LibreOffice.")
    with TemporaryDirectory(prefix="doc-center-", dir="/tmp") as directory:
        folder = Path(directory)
        profile = folder / "profile"
        user = profile / "user"
        user.mkdir(parents=True)
        (user / "registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
            '<item oor:path="/org.openoffice.Office.Calc/Content/Update">'
            '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item></oor:items>',
            encoding="utf-8")
        source = folder / ("input." + kind)
        source.write_bytes(excel_pdf_source(raw, opts, limits, deadline=deadline) if kind == "xlsx" else raw)
        filter_name = FILTERS[kind] + "_pdf_Export"
        run_tool([LO, "-env:UserInstallation=" + profile.as_uri(), "--headless", "--nologo", "--nodefault",
                  "--norestore", "--nolockcheck", "--convert-to", "pdf:" + filter_name, "--outdir", folder, source],
                 folder, deadline, profile_limit=limits.profile_mib * MIB)
        return read_result(folder / "input.pdf", limits.output_mib * MIB)


def read_result(path, maximum, *, allow_empty=False):
    require(path.is_file() and not path.is_symlink(), "Движок не создал файл результата.")
    if path.stat().st_size > maximum:
        raise OutputLimit(maximum)
    with path.open("rb") as file:
        result = file.read(maximum + 1)
    if len(result) > maximum:
        raise OutputLimit(maximum)
    require(allow_empty or result, "Движок создал пустой файл результата.")
    return result


def selected_sheets(book, opts, *, printing=False):
    sheet = opts.get("sheet", 0)
    require(0 <= sheet <= len(book.worksheets), "Лист отсутствует.")
    chosen = [book.worksheets[sheet - 1]] if sheet else list(book.worksheets)
    if printing:
        visible = [item for item in chosen if item.sheet_state == "visible"]
        require(visible, "Выбран скрытый лист. Открой лист в Excel или выбери видимый лист.")
        return visible
    return chosen


def cells_bounds(sheet, opts):
    if opts.get("range"):
        a, b, c, d = range_boundaries(opts["range"])
    else:
        a, b, c, d = 1, 1, sheet.max_column or 1, sheet.max_row or 1
    require(1 <= a <= c <= 256 and 1 <= b <= d <= 12000 and (c-a+1)*(d-b+1) <= 60000,
            "Диапазон или таблица превышает предел.")
    return a, b, c, d


XL_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def require_formula_cache(archive, sheet, bounds, deadline, *, count_cells=False):
    a, b, c, d = bounds or (1, 1, 0, 0)
    total = merged_total = 0
    # Кеш пустого строкового результата сериализуется как t=str и присутствующий v.
    with archive.open(sheet._worksheet_path) as source:
        for _, row in iterparse(source, events=("end",)):
            if count_cells and row.tag == XL_NS + "mergeCell":
                rect = range_boundaries(row.get("ref", ""))
                x1, y1, x2, y2 = rect
                require(all(value is not None for value in rect) and x2 >= x1 and y2 >= y1,
                        "Повреждён диапазон объединённых ячеек Excel.")
                merged_total += (x2 - x1 + 1) * (y2 - y1 + 1)
                require(merged_total <= 60000, "Объединённые ячейки исходного листа превышают предел.")
            if row.tag != XL_NS + "row":
                continue
            require(monotonic() < deadline, "Истёк срок проверки сохранённых значений Excel.")
            for cell in row:
                if cell.tag != XL_NS + "c":
                    continue
                if count_cells:
                    total += 1
                    require(total <= 60000, "Количество ячеек исходного листа превышает предел.")
                if bounds is None or cell.find(XL_NS + "f") is None:
                    continue
                address = cell.get("r")
                require(address, "Формула Excel не содержит адрес ячейки.")
                y, x = coordinate_to_tuple(address)
                if b <= y <= d and a <= x <= c:
                    value = cell.find(XL_NS + "v")
                    if value is None or (value.text is None and cell.get("t") != "str"):
                        raise DocumentError(f"Лист «{sheet.title[:31]}», {address}: формула без сохранённого значения. "
                                            "Пересчитай и сохрани книгу в Excel или вставь значения.")
            row.clear()


def excel_pdf_source(raw, opts, limits, *, deadline=None):
    # Читаются только значения из кэша. Формулы и внешние связи не попадают в LibreOffice.
    raw_book = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
    try:
        chosen = selected_sheets(raw_book, opts, printing=True)
        deadline = deadline if deadline is not None else monotonic() + limits.timeout
        scope = {sheet.title: cells_bounds(sheet, opts) for sheet in chosen}
        with ZipFile(BytesIO(raw)) as archive:
            for sheet in raw_book.worksheets:
                require_formula_cache(archive, sheet, scope.get(sheet.title), deadline, count_cells=True)
    finally:
        raw_book.close()
    data = load_workbook(BytesIO(raw), keep_links=False, data_only=True)
    try:
        chosen = [data[name] for name in scope]
        for sheet in chosen:
            require(monotonic() < deadline, "Истёк срок подготовки выбранного диапазона Excel.")
            if opts.get("range"):
                a, b, c, d = scope[sheet.title]
                for merged in list(sheet.merged_cells.ranges):
                    if merged.max_col < a or c < merged.min_col or merged.max_row < b or d < merged.min_row:
                        sheet.unmerge_cells(str(merged))
                    else:
                        require(a <= merged.min_col <= merged.max_col <= c and b <= merged.min_row <= merged.max_row <= d,
                                "Диапазон пересекает границу объединённых ячеек. Выбери их целиком.")
                for y, x in tuple(sheet._cells):
                    if not (a <= x <= c and b <= y <= d):
                        del sheet._cells[y, x]
                sheet.print_area = opts["range"]
            if opts.get("orientation") in {"landscape", "portrait"}:
                sheet.page_setup.orientation = opts["orientation"]
            if opts.get("fit"):
                sheet.sheet_properties.pageSetUpPr.fitToPage = True
                sheet.page_setup.fitToWidth = 1
                sheet.page_setup.fitToHeight = 0
        for other in list(data.worksheets):
            if other not in chosen:
                data.remove(other)
        from warehouse_files import MemoryExcelWriter
        from zipfile import ZIP_DEFLATED
        with Buffer(limits.expanded_mib * MIB) as output:
            MemoryExcelWriter(data, ZipFile(output, "w", ZIP_DEFLATED)).save()
            return output.getvalue()
    finally:
        data.close()


def cell_text(cell):
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, (date, datetime, cell_time)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if type(value) in (int, float):
        mask = cell.number_format or ""
        if re.fullmatch("0{2,40}", mask) and int(value) == value:
            return ("-" if value < 0 else "") + f"{abs(int(value)):0{len(mask)}d}"
        pct = re.fullmatch(r"0(?:\.(0{1,10}))?%", mask)
        return f"{value*100:.{len(pct[1] or '')}f}%" if pct else str(value)
    return str(value)


def excel_export(raw, opts, limits, csv_format):
    book = load_workbook(BytesIO(raw), read_only=True, keep_links=False, data_only=True)
    separator = "," if csv_format else "\t"
    try:
        sheets = selected_sheets(book, opts)
        deadline = monotonic() + limits.timeout
        with ZipFile(BytesIO(raw)) as archive:
            for sheet in sheets:
                require_formula_cache(archive, sheet, cells_bounds(sheet, opts), deadline)
        def entries():
            total = 0
            for number, sheet in enumerate(sheets, 1):
                a, b, c, d = cells_bounds(sheet, opts)
                total += (d-b+1)*(c-a+1)
                require(total <= 80000, "Выбранные листы превышают предел экспорта.")
                with StringIO(newline="") as text:
                    writer = csv.writer(text, delimiter=separator, lineterminator="\n")
                    for row in sheet.iter_rows(min_row=b,max_row=d,min_col=a,max_col=c):
                        values = [cell_text(cell) for cell in row]
                        # В CSV предотвращаем исполнение формул при открытии в Excel.
                        if csv_format:
                            values = ["'" + v if isinstance(cell.value, str) and v.lstrip().startswith(("=", "-", "+", "@"))
                                      else v for v, cell in zip(values, row)]
                        writer.writerow(values)
                        require(text.tell() <= limits.output_mib * MIB, "Размер результата превышает лимит.")
                    yield f"sheet-{number:02d}.{'csv' if csv_format else 'txt'}", text.getvalue().encode("utf-8-sig" if csv_format else "utf-8")
        if len(sheets) == 1:
            return ("csv" if csv_format else "txt"), next(entries())[1]
        from document_media import zip_files
        return "zip", zip_files(entries(), limits)
    finally:
        book.close()


def csv_xlsx(raw, opts, limits):
    text = decode_text(raw, opts.get("encoding", "utf-8-sig"))
    sep = {"comma": ",", "semicolon": ";", "tab": "\t"}.get(opts.get("delimiter"))
    if not sep:
        try:
            sep = csv.Sniffer().sniff(text[:8192], delimiters=",;\t").delimiter
        except csv.Error:
            sep = ","
    workbook = Workbook()
    sheet = workbook.active
    total = 0
    for row_index, row in enumerate(csv.reader(StringIO(text), delimiter=sep, strict=True), 1):
        total += len(row)
        require(row_index <= 12000 and len(row) <= 256 and total <= 60000, "Таблица превышает предел.")
        for column, value in enumerate(row, 1):
            require(len(value) <= 32767, "Ячейка превышает предел Excel.")
            item = sheet.cell(row_index, column, value)
            item.data_type = "s"
    from warehouse_files import MemoryExcelWriter
    from zipfile import ZIP_DEFLATED
    with Buffer(limits.output_mib * MIB) as out:
        archive = ZipFile(out, "w", ZIP_DEFLATED)
        MemoryExcelWriter(workbook, archive).save()
        return out.getvalue()


def word_export(raw):
    document = Document(BytesIO(raw))
    def blocks(container):
        for entry in container.iter_inner_content():
            if isinstance(entry, Table):
                seen = set()
                for row in entry.rows:
                    cells = []
                    for cell in row.cells:
                        if cell._tc not in seen:
                            seen.add(cell._tc)
                            cells.append("\n".join(blocks(cell)))
                    if cells:
                        yield "\t".join(cells)
            else:
                yield entry.text

    def sections(kind):
        seen = set()
        for section in document.sections:
            variants = [kind]
            if section.different_first_page_header_footer:
                variants.append("first_page_" + kind)
            if document.settings.odd_and_even_pages_header_footer:
                variants.append("even_page_" + kind)
            for name in variants:
                item = getattr(section, name)
                if not item.is_linked_to_previous and item.part.partname not in seen:
                    seen.add(item.part.partname)
                    yield from blocks(item)

    return "\n".join((*sections("header"), *blocks(document), *sections("footer")))


def ocr_frames(frames, operation, opts, limits, deadline, page_numbers=None):
    locale = opts.get("lang", "rus+eng")
    installed = set(capabilities()["languages"])
    require(locale in LANGUAGES and set(locale.split("+")) <= installed, "Выбранный язык OCR не установлен.")
    text = []
    readers = []
    with TemporaryDirectory(prefix="doc-ocr-", dir="/tmp") as directory:
        folder = Path(directory)
        source = folder / "input.png"
        for index, frame in enumerate(frames):
            require(index < limits.ocr_pages, "Для OCR выбрано слишком много страниц.")
            with ImageOps.grayscale(frame) as grayscale:
                grayscale.save(source)
            mode = "pdf" if operation == "ocr_pdf" else "txt"
            target = folder / "result"
            result = target.with_suffix("." + mode)
            result.unlink(missing_ok=True)
            run_tool([OCR, source, target, "-l", locale, "--dpi", "150", mode], folder, deadline)
            raw = read_result(result, limits.output_mib * MIB, allow_empty=mode == "txt")
            if mode == "pdf":
                readers.append((PdfReader(BytesIO(raw), strict=True), [0]))
            else:
                try:
                    text.append(raw.decode("utf-8").strip("\r\n\f"))
                except UnicodeError as error:
                    raise DocumentError("Движок OCR вернул повреждённый текст.") from error
    if readers:
        return write_pdf(readers, {}, limits)
    require(any(value.strip() for value in text), "OCR не нашёл текста ни на одной странице.")
    return "\n\n".join(value if value.strip() else f"[Страница {number}: текст не распознан]"
                        for number, value in zip(page_numbers or range(1, len(text) + 1), text))
