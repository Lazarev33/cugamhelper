"""Движки изображений, PDF и локального OCR."""

from contextlib import ExitStack, contextmanager
from io import BytesIO
import logging
from pathlib import Path
import re
from time import monotonic
from zipfile import ZipFile

from docx import Document
from docx.shared import Inches
from PIL import Image, ImageChops, ImageCms, ImageOps
from pypdf import PdfWriter
from reportlab import rl_config
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from document_validation import MIB, PIL_FORMATS, image, pdf_reader, require, DocumentError

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
SIZES = {"a4": (595.28, 841.89), "a5": (419.53, 595.28), "letter": (612, 792)}
QUALITY = {"max": 96, "balanced": 86, "small": 68}
JOBS = {"max": "Максимальное качество", "balanced": "Баланс", "small": "Минимальный размер"}
OMIT = ("/Annots", "/AA", "/B", "/PresSteps", "/AF", "/Dur", "/Trans")
logging.getLogger("pypdf").disabled = True


class OutputLimit(DocumentError):
    def __init__(self, maximum):
        super().__init__(f"Размер результата превышает лимит {maximum // MIB} МиБ.")


class Buffer(BytesIO):
    def __init__(self, maximum):
        super().__init__()
        self.maximum = maximum

    def write(self, value):
        if self.tell() + len(value) > self.maximum:
            raise OutputLimit(self.maximum)
        return super().write(value)


def selected(spec, count):
    if not spec:
        return list(range(count))
    require(len(spec) <= 160, "Перечень страниц слишком длинный.")
    indices = []
    for part in spec.split(","):
        match = re.fullmatch(r"([1-9][0-9]{0,2})(?:-([1-9][0-9]{0,2}))?", part.strip())
        require(match is not None, "Укажи страницы в формате 1-5,8,10-12.")
        offset, last = int(match[1]), int(match[2] or match[1])
        require(1 <= offset <= last <= count, "Страница или диапазон отсутствуют.")
        indices.extend(range(offset - 1, last))
    require(len(indices) <= count and len(set(indices)) == len(indices), "Страницы не должны повторяться.")
    return indices


def paper(opts, pixels=(595.28, 841.89)):
    width, height = SIZES.get(opts.get("paper", "a4"), pixels)
    orientation = opts.get("orientation", "auto")
    portrait = orientation == "portrait" or (orientation == "auto" and pixels[0] <= pixels[1])
    return (min(width, height), max(width, height)) if portrait else (max(width, height), min(width, height))


def photo_frames(files, limits):
    total = 0
    for raw in files:
        with image(raw, limits) as base:
            total += base.width * base.height
            require(total <= limits.total_megapixels * MIB, "Суммарное разрешение изображений превышает лимит.")
            with ImageOps.exif_transpose(base) as oriented:
                if oriented.mode in {"RGBA", "LA"} or "transparency" in oriented.info:
                    rgba = oriented.convert("RGBA")
                    frame = Image.new("RGB", rgba.size, "white")
                    frame.paste(rgba, mask=rgba.getchannel("A"))
                    rgba.close()
                else:
                    frame = oriented.convert("RGB")
        try:
            yield frame
        finally:
            frame.close()


def encode_image(frame, fmt, limits, quality="balanced"):
    with Buffer(limits.output_mib * MIB) as target:
        options = ({"quality": QUALITY[quality], "optimize": True} if fmt == "jpg" else
                   {"lossless": quality == "max", "quality": QUALITY[quality]} if fmt == "webp" else
                   {"compression": "tiff_deflate"} if fmt == "tiff" else {"optimize": True} if fmt == "png" else {})
        frame.save(target, {"jpg": "JPEG", "webp": "WEBP", "png": "PNG", "bmp": "BMP", "tiff": "TIFF"}[fmt], **options)
        return target.getvalue()


EXIF_TRANSFORMS = {
    2: (-1, 0, 0, 1, 1, 0), 3: (-1, 0, 0, -1, 1, 1), 4: (1, 0, 0, -1, 0, 1),
    5: (0, -1, -1, 0, 1, 1), 6: (0, -1, 1, 0, 0, 1),
    7: (0, 1, 1, 0, 0, 0), 8: (0, 1, -1, 0, 1, 0),
}


def pdf_photo_frames(files, limits, quality):
    total = 0
    for raw in files:
        with image(raw, limits) as source:
            total += source.width * source.height
            require(total <= limits.total_megapixels * MIB, "Суммарное разрешение изображений превышает лимит.")
            orientation = source.getexif().get(274, 1)
            direct = quality != "small" and source.format == "JPEG" and source.mode in {"RGB", "L"}
            profile = source.info.get("icc_profile")
            if profile and source.mode in {"RGB", "CMYK", "L"}:
                try:
                    frame = ImageCms.profileToProfile(source, BytesIO(profile), ImageCms.createProfile("sRGB"),
                                                      outputMode="RGB")
                except (ImageCms.PyCMSError, OSError, ValueError) as error:
                    raise DocumentError("Цветовой профиль изображения повреждён. Сохрани копию в sRGB.") from error
                with frame:
                    if direct and source.mode == "RGB":
                        with ImageChops.difference(frame, source) as difference:
                            if not difference.getbbox():
                                yield ImageReader(BytesIO(raw)), source.size, orientation
                                continue
                    if quality == "small":
                        frame.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    yield pdf_image(frame, limits, quality), source.size, orientation
                    continue
            if direct:
                yield ImageReader(BytesIO(raw)), source.size, orientation
                continue
        for frame in photo_frames((raw,), limits):
            size = frame.size
            if quality == "small":
                frame.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            yield pdf_image(frame, limits, quality), size, 1


def pdf_image(frame, limits, quality):
    return (ImageReader(frame) if quality == "max" else
            ImageReader(BytesIO(encode_image(frame, "jpg", limits, quality))))


@contextmanager
def binary_pdf_streams():
    # В изолированном процессе один запрос. Не меняем настройки остальных операций.
    previous = rl_config.useA85
    rl_config.useA85 = False
    try:
        yield
    finally:
        rl_config.useA85 = previous


def images_pdf(frames, opts, limits, *, photos=False):
    quality = opts.get("quality", "balanced" if photos else "max")
    prepared = (pdf_photo_frames(frames, limits, quality) if photos else
                ((pdf_image(frame, limits, quality), frame.size, 1) for frame in frames))
    with binary_pdf_streams(), Buffer(limits.output_mib * MIB) as target:
        doc = Canvas(target, invariant=True, pageCompression=1)
        count = 0
        for encoded, pixels, orientation in prepared:
            count += 1
            require(count <= limits.pages, "Количество страниц превышает лимит.")
            if orientation in (5, 6, 7, 8):
                pixels = pixels[::-1]
            scale = min(1, 8192 / max(pixels))
            width, height = paper(opts, tuple(x * scale for x in pixels))
            margin = opts.get("margin", 8) * 72 / 25.4
            margin = min(margin, (min(width, height) - 1) / 2)
            ratio = min((width - 2 * margin) / pixels[0], (height - 2 * margin) / pixels[1])
            dw, dh = pixels[0] * ratio, pixels[1] * ratio
            doc.setPageSize((width, height))
            doc.saveState()
            doc.translate((width-dw)/2, (height-dh)/2)
            doc.scale(dw, dh)
            if orientation in EXIF_TRANSFORMS:
                doc.transform(*EXIF_TRANSFORMS[orientation])
            doc.drawImage(encoded, 0, 0, 1, 1)
            doc.restoreState()
            doc.showPage()
            size = sum(len(obj.content) for obj in doc._doc.idToObject.values()
                       if hasattr(obj, "content") and isinstance(obj.content, bytes))
            if size > limits.output_mib * MIB:
                raise OutputLimit(limits.output_mib * MIB)
        require(count, "Добавь хотя бы одну страницу.")
        doc.save()
        return target.getvalue()


def word_text(text, limits):
    doc = Document()
    for line in text.splitlines():
        doc.add_paragraph(line)
    with Buffer(limits.output_mib * MIB) as output:
        doc.save(output)
        return output.getvalue()


def word_images(files, opts, limits):
    doc = Document()
    width, height = paper(opts)
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(width / 72), Inches(height / 72)
    margin = min(opts.get("margin", 8), 20) / 25.4
    section.left_margin = section.right_margin = section.bottom_margin = section.top_margin = Inches(margin)
    for index, frame in enumerate(photo_frames(files, limits)):
        if index:
            doc.add_page_break()
        scale = min((width / 72 - 2*margin) / frame.width,
                    (height / 72 - 2*margin - 0.38) / frame.height)
        content = encode_image(frame, "png" if opts.get("quality") == "max" else "jpg", limits,
                               opts.get("quality", "max"))
        doc.add_picture(BytesIO(content), width=Inches(scale * frame.width))
    with Buffer(limits.output_mib * MIB) as output:
        doc.save(output)
        return output.getvalue()


def text_pdf(text, opts, limits):
    require(FONT.is_file(), "Для PDF из текста нужен шрифт DejaVu Sans.")
    width, height = paper(opts)
    margin = opts.get("margin", 8) * 72 / 25.4
    pdfmetrics.registerFont(TTFont("CugamDejaVu", str(FONT)))
    with Buffer(limits.output_mib * MIB) as out:
        doc = Canvas(out, pagesize=(width, height), invariant=True, pageCompression=1)
        font = "CugamDejaVu"
        doc.setFont(font, 10)
        y = height-margin-12
        page = 1
        for source in text.expandtabs(4).splitlines():
            line = ""
            chars_width = 0
            for char in source + "\n":
                step = pdfmetrics.stringWidth(char, font, 10)
                if char == "\n" or chars_width + step > width - 2*margin:
                    if y < margin:
                        page += 1
                        require(page <= limits.pages, "Текст не помещается в предел страниц.")
                        doc.showPage()
                        doc.setFont(font, 10)
                        y = height-margin-12
                    doc.drawString(margin, y, line)
                    y -= 13
                    line, chars_width = "", 0
                if char != "\n":
                    line += char
                    chars_width += step
        doc.save()
        return out.getvalue()


def write_pdf(readers, opts, limits, *, compress=False):
    out = PdfWriter()
    with Buffer(limits.output_mib * MIB) as buffer:
        for reader, indices in readers:
            for index in indices:
                require(len(out.pages) < limits.pages, "Число страниц результата превышает лимит.")
                page = out.add_page(reader.pages[index], excluded_keys=OMIT)
                if opts.get("rotation"):
                    page.rotate(opts["rotation"])
                if compress:
                    page.compress_content_streams(level=9)
        require(len(out.pages) > 0, "В документе должна остаться хотя бы одна страница.")
        out.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        out.write(buffer)
        return buffer.getvalue()


def rendered(raw, indices, limits, *, dpi=150):
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(raw)
    try:
        for index in indices:
            page = pdf[index]
            with ExitStack() as stack:
                stack.callback(page.close)
                w, h = page.get_size()
                require(0 < w <= 20000 and 0 < h <= 20000, "Неподдерживаемый размер страницы PDF.")
                scale = min(dpi / 72, (limits.megapixels*MIB / (w*h)) ** .5 * .98)
                bitmap = page.render(scale=scale)
                stack.callback(bitmap.close)
                frame = bitmap.to_pil()
                stack.callback(frame.close)
                yield frame
    finally:
        pdf.close()


def zip_files(entries, limits):
    with Buffer(limits.output_mib * MIB) as output:
        with ZipFile(output, "w") as archive:
            for name, raw in entries:
                archive.writestr(name, raw)
        return output.getvalue()


def image_transform(raw, operation, opts, limits):
    fmt = {"image_jpg": "jpg", "image_png": "png", "image_webp": "webp"}.get(operation, "jpg")
    with image(raw, limits) as source:
        if operation == "image_resize":
            fmt = "jpg" if source.format == "JPEG" else PIL_FORMATS[source.format]
        elif operation == "image_compress" and source.format in {"PNG", "WEBP"}:
            fmt = PIL_FORMATS[source.format]
        with ImageOps.exif_transpose(source) as frame:
            if operation == "image_resize":
                require("width" in opts and "height" in opts, "Укажи предельный размер изображения.")
                if frame.mode == "P" and "transparency" in frame.info:
                    with frame.convert("RGBA") as rgba:
                        rgba.thumbnail((opts["width"], opts["height"]), Image.Resampling.LANCZOS)
                        return fmt, encode_image(rgba, fmt, limits, opts.get("quality", "balanced"))
                frame.thumbnail((opts["width"], opts["height"]), Image.Resampling.LANCZOS)
            if fmt == "jpg" and frame.mode != "RGB":
                if frame.mode in {"RGBA", "LA"} or "transparency" in frame.info:
                    rgba = frame.convert("RGBA")
                    try:
                        with Image.new("RGB", frame.size, "white") as flat:
                            flat.paste(rgba, mask=rgba.getchannel("A"))
                            return fmt, encode_image(flat, fmt, limits, opts.get("quality", "balanced"))
                    finally:
                        rgba.close()
                with frame.convert("RGB") as converted:
                    return fmt, encode_image(converted, fmt, limits, opts.get("quality", "balanced"))
            return fmt, encode_image(frame, fmt, limits, opts.get("quality", "balanced"))
