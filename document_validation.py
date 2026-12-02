"""Распознавание формата и валидация контейнеров внутри worker."""

import csv
from io import BytesIO, StringIO
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

from lxml import etree
from PIL import Image
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject, TextStringObject

from document_spec import IMAGE_KINDS, Limits

MIB = 1024**2
PIL_FORMATS = {"JPEG": "jpeg", "PNG": "png", "WEBP": "webp", "TIFF": "tiff", "BMP": "bmp"}
XML = {"xml", "rels"}
DANGEROUS_XML = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)|\x00", re.I)
ACTIVE_PDF = {"/JavaScript", "/JS", "/Launch", "/EmbeddedFiles", "/XFA", "/RichMedia",
              "/SubmitForm", "/ImportData", "/GoToR", "/GoToE", "/Sound", "/Movie",
              "/Rendition", "/FileAttachment", "/AA"}


class DocumentError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise DocumentError(message)


def decode_text(raw, encoding="utf-8-sig"):
    try:
        result = raw.decode(encoding, errors="strict")
    except UnicodeError:
        raise DocumentError("Текст не читается в выбранной кодировке.") from None
    require(result and all(c.isprintable() or c in "\r\n\t" for c in result),
            "Файл не является обычным текстом.")
    return result


def image(raw, limits):
    source = Image.open(BytesIO(raw), formats=list(PIL_FORMATS))
    try:
        require(source.width * source.height <= limits.megapixels * MIB,
                "Разрешение изображения превышает лимит.")
        require(getattr(source, "n_frames", 1) == 1, "Отправь каждый кадр отдельным изображением.")
    except BaseException:
        source.close()
        raise
    return source


def safe_xml(raw, subject):
    require(not DANGEROUS_XML.search(raw), "Документ содержит запрещённые конструкции XML.")
    tree = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True,
                                                       load_dtd=False, huge_tree=False))
    for node in tree.iter():
        tag = etree.QName(node).localname if isinstance(node.tag, str) else ""
        if tag in {"Relationship", "externalData", "oleObject", "control", "script", "event-listener"}:
            if tag == "Relationship":
                external = node.get("TargetMode", "").lower() == "external"
                target = node.get("Target", "")
                require(not external or (node.get("Type", "").endswith("/hyperlink")
                          and target.lower().startswith(("https://", "http://", "mailto:"))),
                        "Документ содержит внешние источники данных.")
            else:
                raise DocumentError("Документ содержит активный или внешний объект.")
        if tag in {"instrText", "fldSimple"}:
            instruction = " ".join((node.text or "", *node.attrib.values()))
            require(not re.search(r"\b(DDE(?:AUTO)?|INCLUDETEXT|INCLUDEPICTURE|LINK|DATABASE|MACROBUTTON|EMBED)\b",
                                  instruction, re.I), "Документ содержит внешнюю команду Word.")
        if subject in {"odt", "odp"}:
            href = node.get("{http://www.w3.org/1999/xlink}href", "")
            require(not href or (tag == "a" and href.startswith(("https://", "http://", "mailto:")))
                    or (":" not in href and not href.startswith(("/", "\\")) and ".." not in PurePosixPath(href).parts),
                    "Документ содержит внешние ресурсы.")
    return tree


def office(raw, limits):
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        names = set()
        total = 0
        require(0 < len(entries) <= 512, "Офисный пакет содержит слишком много элементов.")
        for entry in entries:
            name = entry.filename
            parts = PurePosixPath(name).parts
            lower = name.lower()
            total += entry.file_size
            require(parts and not name.startswith("/") and "\\" not in name and ".." not in parts and name not in names
                    and not entry.flag_bits & 1 and (entry.external_attr >> 16) & 0o170000 != 0o120000,
                    "Недопустимая запись в офисном пакете.")
            require(total <= limits.expanded_mib * MIB and
                    (entry.file_size <= 262144 or entry.file_size <= 180 * max(1, entry.compress_size)),
                    "Распакованный объём офисного пакета превышает лимит.")
            require(not lower.endswith(".svg"), "В документ встроен SVG. Замени его изображением PNG и сохрани копию.")
            require(not any(part in lower for part in ("vbaproject", "/externallinks/", "embeddings/",
                         "activex/", "connections.xml", "objectreplacements/", "basic/", "scripts/"))
                    and not lower.endswith((".bin", ".zip", ".jar", ".exe", ".js", ".xlsm", ".docm", ".pptm")),
                    "Вложенные и активные элементы офисных документов не поддерживаются.")
            names.add(name)
        matches = [kind for path, kind in (("word/document.xml", "docx"), ("xl/workbook.xml", "xlsx"),
                                           ("ppt/presentation.xml", "pptx")) if path in names]
        if "mimetype" in names and "content.xml" in names:
            kind = {b"application/vnd.oasis.opendocument.text": "odt",
                    b"application/vnd.oasis.opendocument.presentation": "odp"}.get(archive.read("mimetype"))
            if kind:
                matches.append(kind)
        require(len(matches) == 1 and (matches[0] in {"odt", "odp"} or "[Content_Types].xml" in names),
                "Не удалось подтвердить формат офисного документа.")
        kind = matches[0]
        for entry in entries:
            if entry.filename.rsplit(".", 1)[-1].lower() in XML:
                safe_xml(archive.read(entry), kind)
        return kind


def pdf_reader(raw, limits, *, active=True):
    require(raw.startswith(b"%PDF-"), "Не удалось подтвердить формат PDF.")
    reader = PdfReader(BytesIO(raw), strict=True)
    require(not reader.is_encrypted, "PDF защищён паролем. Нужна открытая копия.")
    if active:
        pending = [reader.root_object]
        seen = set()
        steps = 0
        while pending:
            node = pending.pop()
            steps += 1
            require(steps <= 60000, "Структура PDF превышает лимит сложности.")
            if isinstance(node, IndirectObject):
                key = node.idnum, node.generation
                if key not in seen:
                    seen.add(key)
                    pending.append(node.get_object())
            elif isinstance(node, DictionaryObject):
                require(not (set(node) & ACTIVE_PDF) and str(node.get("/S")) not in ACTIVE_PDF,
                        "PDF содержит активные действия или вложенные файлы.")
                if "/OpenAction" in node:
                    target = node["/OpenAction"]
                    require(isinstance(target, (ArrayObject, NameObject, TextStringObject)) or
                            (isinstance(target, DictionaryObject) and target.get("/S") == "/GoTo"),
                            "PDF содержит активное действие при открытии.")
                pending.extend(node.values())
            elif isinstance(node, ArrayObject):
                pending.extend(node)
    require(0 < len(reader.pages) <= limits.pages, "Количество страниц PDF превышает лимит.")
    return reader


PDF_FLATTEN = "PDF содержит поля формы или аннотации. Сохрани плоскую копию и проверь, что значения видны."


def passive_link(annotation):
    if (not isinstance(annotation, DictionaryObject) or annotation.get("/Subtype") != "/Link"
            or any(key in annotation for key in ("/AP", "/AS", "/BS", "/Dest"))
            or annotation.get("/Border") != [0, 0, 0] or "/A" not in annotation):
        return False
    action = annotation["/A"]
    if not isinstance(action, DictionaryObject) or action.get("/S") != "/URI" or set(action) - {"/S", "/URI", "/Type"}:
        return False
    url = action.get("/URI")
    if not isinstance(url, str) or not url.isascii() or any(ch.isspace() or not ch.isprintable() for ch in url):
        return False
    try:
        target = urlsplit(url)
        return target.scheme == "https" and bool(target.hostname) and target.username is None
    except ValueError:
        return False


def pdf_annotation_policy(reader):
    if reader.root_object.get("/AcroForm"):
        return "flatten"
    links = False
    for page in reader.pages:
        for entry in (page["/Annots"] if "/Annots" in page else ()):
            if not passive_link(entry.get_object()):
                return "flatten"
            links = True
    return "links" if links else "plain"


def detect(raw, limits: Limits, hint=""):
    require(0 < len(raw) <= limits.input_mib * MIB, "Размер файла превышает предел.")
    if raw.startswith(b"%PDF-"):
        return "pdf", len(pdf_reader(raw, limits).pages)
    if raw.startswith(b"PK"):
        return office(raw, limits), None
    if raw.startswith((b"\xff\xd8", b"\x89PNG", b"RIFF", b"II*\x00", b"MM\x00*", b"BM")):
        with image(raw, limits) as source:
            kind = PIL_FORMATS[source.format]
            source.verify()
        return kind, 1
    if raw.startswith((b"\xd0\xcf\x11\xe0", b"GIF")) or raw[4:8] == b"ftyp":
        raise DocumentError("Этот бинарный формат не поддерживается.")
    try:
        text = decode_text(raw)
    except DocumentError:
        if hint not in {"txt", "csv"}:
            raise
        text = decode_text(raw, "cp1251")
    # Текст без сигнатуры может представлять таблицу. Расширение помогает только для одной строки.
    lines = text[:8192].splitlines()[:10]
    if len(text) > 8192 and len(lines) < 10:
        lines = lines[:-1]
    if len(lines) >= 2 or (lines and hint == "csv"):
        for separator in (",", ";", "\t"):
            try:
                widths = {len(row) for row in csv.reader(StringIO("\n".join(lines)), delimiter=separator, strict=True)}
            except csv.Error:
                continue
            if len(widths) == 1 and next(iter(widths)) >= 2:
                return "csv", None
    return "txt", None
