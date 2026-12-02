"""Реестр команд worker, проверка параметров и повторная проверка результата."""

from base64 import b64decode, b64encode
from dataclasses import asdict
from pathlib import Path
import re
from time import monotonic
from zipfile import BadZipFile

from lxml.etree import XMLSyntaxError
from PIL import Image, UnidentifiedImageError
from pypdf.errors import PdfReadError

from document_media import (JOBS, OutputLimit, images_pdf, word_images, word_text, text_pdf, write_pdf,
                            rendered, selected, zip_files, photo_frames, encode_image, image_transform)
from document_office import capabilities, excel_export, csv_xlsx, word_export, office_temp_pdf, ocr_frames
from document_spec import OPERATIONS, IMAGE_KINDS, limits_from, MAX_RESPONSE, PDF_LINK_READS
from document_validation import (MIB, detect, pdf_reader, pdf_annotation_policy, PDF_FLATTEN,
                                 decode_text, require, DocumentError)


SAFE_DEFAULT = "Файл повреждён, содержит неподдерживаемые данные или превысил лимит."
ENUMS = {
    "paper": {"original","a4","a5","letter"}, "orientation": {"auto","landscape","portrait"},
    "quality": set(JOBS), "encoding": {"utf-8-sig","cp1251"}, "lang": {"eng","rus","rus+eng"},
    "delimiter": {"comma","semicolon","tab"},
}
BOUNDS = {"margin":(0,35), "width":(16,4096), "height":(16,4096), "sheet":(0,64)}
FLAGS = {"fit", "pages", "range", "rotation"}


def options(value):
    require(type(value) is dict and value.keys() <= ENUMS.keys() | BOUNDS.keys() | FLAGS,
            "Некорректные параметры преобразования.")
    for key, choice in value.items():
        if key in ENUMS:
            valid = isinstance(choice, str) and choice in ENUMS[key]
        elif key in BOUNDS:
            low, high = BOUNDS[key]
            valid = type(choice) is int and low <= choice <= high
        elif key == "fit":
            valid = type(choice) is bool
        elif key == "rotation":
            valid = type(choice) is int and choice in {90,180,270}
        elif key == "range":
            valid = isinstance(choice, str) and re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,4}:[A-Z]{1,3}[1-9][0-9]{0,4}", choice)
        else:
            valid = isinstance(choice, str) and len(choice) <= 160 and re.fullmatch(r"[0-9,\- ]+", choice)
        require(valid, "Некорректные параметры преобразования.")
    return value


def permits(operation, kind, caps):
    match = OPERATIONS[operation]
    return kind in match.kinds and (not match.capability or
           (kind in caps["office"] if match.capability == "office" else caps[match.capability]))


def pdf_operation(raws, operation, opts, limits, deadline):
    raw = raws[0]
    readers = [pdf_reader(value, limits) for value in raws]
    for item in readers:
        policy = pdf_annotation_policy(item)
        require(policy == "plain" or (policy == "links" and operation in PDF_LINK_READS), PDF_FLATTEN)
    reader = readers[0]
    count = len(reader.pages)
    indices = selected(opts.get("pages"), count)
    if operation == "pdf_merge":
        require(len(readers) > 1, "Для объединения добавь минимум два PDF.")
        data = write_pdf([(item, range(len(item.pages))) for item in readers], {}, limits)
        return "pdf", data, sum(len(r.pages) for r in readers)
    if operation in {"pdf_text", "pdf_word"}:
        extracted = "\n\n".join(reader.pages[i].extract_text() or "" for i in indices)
        require(extracted.strip(), "В PDF нет текстового слоя. Выбери OCR в TXT или Word.")
        return (("docx", word_text(extracted, limits), len(indices)) if operation == "pdf_word"
                else ("txt", extracted.encode(), len(indices)))
    if operation.startswith("ocr_"):
        require(len(indices) <= limits.ocr_pages, "Сократи диапазон страниц для OCR.")
        return ocr_result(rendered(raw, indices, limits), operation, opts, limits, deadline, len(indices),
                          page_numbers=[i + 1 for i in indices])
    if operation in {"pdf_png", "pdf_jpg"}:
        return export_pages(raw, indices, operation.removeprefix("pdf_"), opts, limits)
    if operation == "pdf_split":
        return "zip", zip_files(((f"page-{i+1:03d}.pdf", write_pdf([(reader,[i])], {}, limits))
                                 for i in indices), limits), len(indices)
    if operation == "pdf_compress":
        quality = opts.get("quality", "max")
        if quality == "max":
            data = write_pdf([(reader, range(count))], {}, limits, compress=True)
        else:
            data = images_pdf(rendered(raw, range(count), limits, dpi=144 if quality == "balanced" else 96),
                              {"quality":quality, "paper":"original", "margin":0}, limits)
        return "pdf", data, count

    if operation in {"pdf_extract","pdf_remove","pdf_order"}:
        require("pages" in opts, "Укажи номера страниц перед подтверждением.")
    if operation == "pdf_remove":
        indices = [i for i in range(count) if i not in set(indices)]
    if operation == "pdf_order":
        require(len(indices) == count, "Для изменения порядка перечисли все страницы.")
    if operation == "pdf_rotate":
        require("rotation" in opts, "Укажи угол поворота.")
        result = PdfWriter()
        from document_media import Buffer, OMIT
        for index, source in enumerate(reader.pages):
            page = result.add_page(source, excluded_keys=OMIT)
            if index in indices:
                page.rotate(opts["rotation"])
        with Buffer(limits.output_mib * MIB) as output:
            result.write(output)
            return "pdf", output.getvalue(), count
    return "pdf", write_pdf([(reader, indices)], {}, limits), len(indices)


from pypdf import PdfWriter


def export_pages(raw, indices, fmt, opts, limits):
    entries = ((f"page-{index+1:03d}.{fmt}", encode_image(frame, fmt, limits, opts.get("quality","balanced")))
               for index, frame in zip(indices, rendered(raw, indices, limits), strict=True))
    if len(indices) == 1:
        return fmt, next(entries)[1], 1
    return "zip", zip_files(entries, limits), len(indices)


def ocr_result(frames, operation, opts, limits, deadline, count, *, page_numbers=None):
    found = ocr_frames(frames, operation, opts, limits, deadline, page_numbers)
    if operation == "ocr_pdf":
        return "pdf", found, count
    if operation == "ocr_word":
        return "docx", word_text(found, limits), count
    return "txt", found.encode(), count


def convert(raws, kinds, operation, opts, limits):
    kind, raw = kinds[0], raws[0]
    deadline = monotonic() + limits.timeout
    if kind in IMAGE_KINDS:
        if operation == "photo_pdf":
            return "pdf", images_pdf(raws, opts, limits, photos=True), len(raws)
        if operation == "photo_word":
            return "docx", word_images(raws, opts, limits), len(raws)
        if operation.startswith("ocr_"):
            return ocr_result(photo_frames(raws, limits), operation, opts, limits, deadline, len(raws))
        fmt, data = image_transform(raw, operation, opts, limits)
        return fmt, data, 1
    if kind == "pdf":
        return pdf_operation(raws, operation, opts, limits, deadline)
    if operation in {"office_pdf", "slides_png"}:
        data = office_temp_pdf(raw, kind, opts, limits, deadline)
        count = len(pdf_reader(data, limits).pages)
        return ("pdf", data, count) if operation == "office_pdf" else export_pages(data, range(count), "png", opts, limits)
    if operation == "office_text":
        if kind == "docx":
            return "txt", word_export(raw).encode(), None
        fmt, data = excel_export(raw, opts, limits, False)
        return fmt, data, None
    if operation == "excel_csv":
        fmt, data = excel_export(raw, opts, limits, True)
        return fmt, data, None
    if operation == "csv_excel":
        return "xlsx", csv_xlsx(raw, opts, limits), None
    content = decode_text(raw, opts.get("encoding", "utf-8-sig"))
    if operation == "txt_word":
        return "docx", word_text(content, limits), None
    return "pdf", text_pdf(content, opts, limits), None


def execute(request, raws):
    try:
        require(type(request) is dict and request.keys() <= {"op","hints","options","limits"},
                "Некорректное задание.")
        opcode = request["op"]
        caps = capabilities()
        if opcode == "capabilities":
            require(not raws, "Некорректное задание.")
            return {"capabilities": caps}
        limits = limits_from(request.get("limits", {}))
        hints = request.get("hints", [""] * len(raws))
        require(0 < len(raws) <= limits.images and sum(map(len, raws)) <= limits.input_mib * MIB
                and type(hints) is list and len(hints) == len(raws)
                and all(isinstance(hint, str) and len(hint) <= 10 for hint in hints),
                "Входные файлы превышают общий лимит.")
        identified = [detect(value, limits, hint) for value, hint in zip(raws, hints)]
        if opcode == "inspect":
            files = [{"kind": kind, "pages": pages} for kind, pages in identified]
            for item, raw in zip(files, raws):
                if item["kind"] == "pdf":
                    policy = pdf_annotation_policy(pdf_reader(raw, limits))
                    if policy == "flatten":
                        item["restriction"] = PDF_FLATTEN
                    elif policy == "links":
                        item["safe_reads_only"] = True
            return {"files": files, "capabilities": caps}
        kinds = [kind for kind, _ in identified]
        require(opcode in OPERATIONS and all(permits(opcode, kind, caps) for kind in kinds)
                and (len(raws) == 1 or OPERATIONS[opcode].multiple), "Операция недоступна для этого формата.")
        opts = options(request.get("options", {}))
        fmt, data, count = convert(raws, kinds, opcode, opts, limits)
        require(data, "Получен пустой результат.")
        if len(data) > limits.output_mib * MIB:
            raise OutputLimit(limits.output_mib * MIB)
        if fmt == "pdf":
            count = len(pdf_reader(data, limits).pages)
        size = sum(map(len, raws))
        return {"format": fmt, "content": b64encode(data).decode("ascii"), "input": size, "output": len(data),
                "pages": count, "quality": opts.get("quality", "max" if opcode == "pdf_compress" else "balanced")}
    except OutputLimit as error:
        return {"error": str(error), "code": "output_limit"}
    except DocumentError as error:
        return {"error": str(error)}
    except (OSError, ValueError, ArithmeticError, RecursionError, KeyError, TypeError, MemoryError,
            BadZipFile, XMLSyntaxError, PdfReadError, Image.DecompressionBombError):
        return {"error": SAFE_DEFAULT}
