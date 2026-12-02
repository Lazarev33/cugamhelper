"""Регрессия Document Center на синтетических документах."""

import asyncio
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZIP_DEFLATED, ZipFile

from aiogram.methods import SendDocument
from aiogram.exceptions import TelegramNetworkError
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image, ImageDraw, ImageFont, ImageCms, ImageChops, ImageOps, ImageStat
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, TextStringObject
from reportlab.pdfgen.canvas import Canvas

from document_bot import choices
from document_engine import execute, ocr_result
from document_ipc import pack, unpack
from document_media import FONT, rendered
from document_office import capabilities, excel_pdf_source, run_tool
from document_spec import DOC_KEYS, Limits, load_limits
from document_validation import DocumentError
from features import DEFAULT_FEATURES, Features
from test_bot import TelegramCase, USER


def image(color="red", fmt="JPEG"):
    output = BytesIO()
    Image.new("RGB", (320, 180), color).save(output, format=fmt)
    return output.getvalue()


def photo():
    # NASA, Eileen Collins, public domain, thumbnail from scikit-image data.astronaut.
    return Image.open(BytesIO(b64decode(Path(__file__).with_name("test-photo-nasa.b64").read_bytes())))


def pdf(*texts):
    stream = BytesIO()
    canvas = Canvas(stream)
    for page in texts:
        canvas.drawString(50, 100, page)
        canvas.showPage()
    canvas.save()
    return stream.getvalue()


def job(op, *sources, **options):
    result = execute({"op": op, "options": options}, sources)
    if "error" in result:
        raise AssertionError(result["error"])
    return result["format"], b64decode(result["content"]), result["pages"]


def office_samples():
    name = "SYNTHETIC TEST 071"
    doc = Document()
    doc.add_paragraph(name)
    book = Workbook()
    book.active["A1"] = name
    docx, xlsx, pptx = BytesIO(), BytesIO(), BytesIO()
    doc.save(docx)
    book.save(xlsx)
    p = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    ct = "application/vnd.openxmlformats-officedocument.presentationml"
    with ZipFile(pptx, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         f'<Override PartName="/ppt/presentation.xml" ContentType="{ct}.presentation.main+xml"/>'
                         f'<Override PartName="/ppt/slides/slide1.xml" ContentType="{ct}.slide+xml"/></Types>')
        archive.writestr("_rels/.rels", f'<Relationships xmlns="{rel}"><Relationship Id="rId1" '
                         f'Type="{r}/officeDocument" Target="ppt/presentation.xml"/></Relationships>')
        archive.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{p}" xmlns:r="{r}">'
                         '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
                         '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>')
        archive.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{rel}">'
                         f'<Relationship Id="rId1" Type="{r}/slide" Target="slides/slide1.xml"/></Relationships>')
        archive.writestr("ppt/slides/slide1.xml", f'<p:sld xmlns:p="{p}" xmlns:a="{a}"><p:cSld><p:spTree>'
                         '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
                         '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Text"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
                         '<p:spPr><a:xfrm><a:off x="250000" y="250000"/><a:ext cx="5000000" cy="900000"/></a:xfrm>'
                         '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr/><a:lstStyle/>'
                         f'<a:p><a:r><a:rPr sz="2200"/><a:t>{name}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
    return {"docx":docx.getvalue(), "xlsx":xlsx.getvalue(), "pptx":pptx.getvalue(),
            "odt":open_document(name), "odp":open_document(name, slides=True)}


def open_document(text, *, slides=False):
    kind = "presentation" if slides else "text"
    mime = "application/vnd.oasis.opendocument." + kind
    manifest = "urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"
    ns = "urn:oasis:names:tc:opendocument:xmlns:"
    content = (f'<draw:page draw:name="Test"><draw:frame svg:x="1cm" svg:y="1cm" svg:width="18cm" '
               f'svg:height="4cm"><draw:text-box><text:p>{text}</text:p></draw:text-box></draw:frame></draw:page>'
               if slides else f"<text:p>{text}</text:p>")
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("mimetype", mime)
        archive.writestr("META-INF/manifest.xml", f'<manifest:manifest xmlns:manifest="{manifest}" manifest:version="1.2">'
                         f'<manifest:file-entry manifest:full-path="/" manifest:media-type="{mime}"/>'
                         '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                         '</manifest:manifest>')
        archive.writestr("content.xml", f'<office:document-content xmlns:office="{ns}office:1.0" office:version="1.2" '
                         f'xmlns:text="{ns}text:1.0" xmlns:draw="{ns}drawing:1.0" xmlns:svg="{ns}svg-compatible:1.0">'
                         f'<office:body><office:{kind}>{content}</office:{kind}></office:body></office:document-content>')
    return data.getvalue()


class DocumentEngineTests(unittest.TestCase):
    def test_ac002_passive_https_link_allows_text_and_raster_exports(self):
        from document_bot import choices
        for linked in (False, True):
            source = BytesIO()
            canvas = Canvas(source)
            canvas.drawString(50, 100, "Warehouse control sheet")
            if linked:
                canvas.linkURL("https://example.invalid/test", (48, 96, 190, 110), thickness=0)
            canvas.showPage()
            canvas.save()
            data = source.getvalue()
            metadata = execute({"op":"inspect"}, [data])["files"][0]
            self.assertEqual(bool(metadata.get("safe_reads_only")), linked)
            self.assertNotIn("restriction", metadata)
            options = dict(choices(DEFAULT_FEATURES, ["pdf"], {}, safe_reads_only=linked))
            self.assertIn("pdf_png", options)
            self.assertEqual("pdf_rotate" in options, not linked)
            _, text, _ = job("pdf_text", data)
            self.assertEqual(text.decode().strip(), "Warehouse control sheet")
            _, png, count = job("pdf_png", data)
            with Image.open(BytesIO(png)) as frame:
                self.assertEqual(count, 1)
                self.assertLess(frame.convert("L").getextrema()[0], 128)
            rotated = execute({"op":"pdf_rotate","options":{"rotation":90}}, [data])
            self.assertEqual("error" in rotated, linked)

    def test_ac002_visible_links_and_active_actions_not_allowed_on_fast_path(self):
        for url, border in (("https://example.invalid/test", 2), ("file:///example", 0)):
            source = BytesIO()
            canvas = Canvas(source)
            canvas.drawString(50, 100, "Text")
            canvas.linkURL(url, (48, 96, 190, 110), thickness=border)
            canvas.showPage()
            canvas.save()
            self.assertIn("restriction", execute({"op":"inspect"}, [source.getvalue()])["files"][0])
            self.assertIn("error", execute({"op":"pdf_png"}, [source.getvalue()]))
        source = BytesIO()
        writer = PdfWriter(clone_from=BytesIO(pdf("Text")))
        writer.root_object[NameObject("/OpenAction")] = DictionaryObject({
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("/* Synthetic action, never executed */"),
        })
        writer.write(source)
        self.assertIn("активное действие", execute({"op":"pdf_text"}, [source.getvalue()])["error"])

    def ac003_book(self):
        book = Workbook()
        sheet = book.active
        sheet["A1"], sheet["IW1"] = "WAREHOUSE-RANGE", "OUTSIDE-RANGE"
        source = BytesIO()
        book.save(source)
        return source.getvalue()

    def test_ac003_bounded_range_replaces_whole_wide_sheet(self):
        source = self.ac003_book()
        with self.assertRaisesRegex(DocumentError, "превышает предел"):
            excel_pdf_source(source, {}, Limits())
        prepared = excel_pdf_source(source, {"range":"A1:C4"}, Limits())
        result = load_workbook(BytesIO(prepared), data_only=True).active
        self.assertEqual((result.max_row, result.max_column, result["A1"].value), (1,1,"WAREHOUSE-RANGE"))
        self.assertEqual(result.print_area, "'Sheet'!$A$1:$C$4")
        self.assertIsNone(result["IW1"].value)
        book = load_workbook(BytesIO(source))
        book.active["IW1"] = "=1+2"
        book.active["A2"] = "=3+4"
        transformed = BytesIO()
        book.save(transformed)
        excel_pdf_source(transformed.getvalue(), {"range":"A1:C1"}, Limits())
        with self.assertRaisesRegex(DocumentError, "A2: формула без сохранённого"):
            excel_pdf_source(transformed.getvalue(), {"range":"A1:C4"}, Limits())

    def test_ac003_small_range_does_not_bypass_original_sheet_budget(self):
        book = Workbook(write_only=True)
        sheet = book.create_sheet()
        for _ in range(601):
            sheet.append(range(100))
        stream = BytesIO()
        book.save(stream)
        with self.assertRaisesRegex(DocumentError, "Количество ячеек исходного листа"):
            excel_pdf_source(stream.getvalue(), {"range":"A1:C4"}, Limits())

    @unittest.skipUnless("xlsx" in capabilities()["office"], "Нужен LibreOffice Calc")
    def test_ac003_calc_renders_only_selected_range(self):
        _, printed, count = job("office_pdf", self.ac003_book(), range="A1:C4")
        self.assertEqual(count, 1)
        text = PdfReader(BytesIO(printed)).pages[0].extract_text()
        self.assertIn("WAREHOUSE-RANGE", text)
        self.assertNotIn("OUTSIDE-RANGE", text)

    def test_pdf_forms_and_annotations_are_rejected_before_conversion(self):
        for structure in ("form", "annotation"):
            output = BytesIO()
            canvas = Canvas(output)
            canvas.drawString(50, 240, "Synthetic")
            if structure == "form":
                canvas.acroForm.textfield(name="quantity", value="12345", x=50, y=110)
                canvas.acroForm.checkbox(name="marked", checked=True, x=50, y=50)
            else:
                canvas.textAnnotation("Synthetic note", Rect=(50, 50, 70, 70))
            canvas.showPage()
            canvas.drawString(50, 100, "Page two")
            canvas.showPage()
            canvas.save()
            raw = output.getvalue()
            found = execute({"op":"inspect"}, [raw])
            self.assertIn("плоскую копию", found["files"][0]["restriction"])
            for operation in ("pdf_merge", "pdf_split", "pdf_extract", "pdf_remove", "pdf_order",
                              "pdf_rotate", "pdf_compress"):
                sources = [pdf("plain"), raw] if operation == "pdf_merge" else [raw]
                for mode in (("max", "small") if operation == "pdf_compress" else ("max",)):
                    with self.subTest(structure=structure, operation=operation, mode=mode):
                        result = execute({"op": operation, "options": {"quality":mode,"pages":"1","rotation":90}}, sources)
                        self.assertIn("плоскую копию", result["error"])
                        self.assertNotIn("content", result)

    def test_xlsx_text_distinguishes_formula_caches(self):
        book = Workbook()
        book.active.title = "Расчёт"
        book.active.append(["001", "=2+3", "=2+4", None, "=\"\"", ""])
        book.create_sheet("Второй").append(["проверено"])
        original = BytesIO()
        book.save(original)
        output = BytesIO()
        with ZipFile(original) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
            for name in source.namelist():
                content = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    content = content.replace(b"<f>2+3</f><v></v>", b"<f>2+3</f><v>5</v>")
                    content = content.replace(b'<c r="E1"><f>', b'<c r="E1" t="str"><f>')
                target.writestr(name, content)
        raw = output.getvalue()
        for operation, separator in (("excel_csv", ","), ("office_text", "\t")):
            with self.subTest(operation=operation):
                fail = execute({"op":operation}, [raw])
                self.assertIn("Расчёт», C1: формула без сохранённого значения", fail["error"])
                _, content, _ = job(operation, raw, sheet=1, range="A1:B1")
                self.assertEqual(content.decode("utf-8-sig"), f"001{separator}5\n")
                _, content, _ = job(operation, raw, sheet=1, range="D1:F1")
                self.assertEqual(content.decode("utf-8-sig"), separator * 2 + "\n")
                kind, bundle, _ = job(operation, raw, range="A1:B1")
                self.assertEqual(kind, "zip")
                with ZipFile(BytesIO(bundle)) as archive:
                    self.assertEqual(len(archive.namelist()), 2)

    def test_high_resolution_jpeg_stays_compressed(self):
        size = (3900, 2500)
        with photo() as original, original.resize(size, Image.Resampling.LANCZOS) as scaled:
            with Image.frombytes("L", size, Random(51).randbytes(size[0] * size[1])).convert("RGB") as grain:
                with Image.blend(scaled, grain, .16) as textured:
                    output = BytesIO()
                    textured.save(output, "JPEG", quality=96)
        raw = output.getvalue()
        self.assertGreater(len(raw), 1024**2)
        result = execute({"op":"photo_pdf"}, [raw])
        self.assertEqual(result.get("quality"), "balanced", result.get("error"))
        pdf = b64decode(result["content"])
        self.assertLess(len(pdf), 7 * 1024**2)
        page = PdfReader(BytesIO(pdf)).pages[0]
        stream = next(iter(page["/Resources"]["/XObject"].values())).get_object()
        self.assertEqual(stream.get_data(), raw)

    def test_exif_orientation_and_mixed_album(self):
        with photo() as source:
            rectangle = source.crop((0,0,230,155))
            png = BytesIO()
            rectangle.save(png, "PNG")
            for orientation in range(1, 9):
                with self.subTest(orientation=orientation):
                    jpeg = BytesIO()
                    exif = rectangle.getexif()
                    exif[274] = orientation
                    rectangle.save(jpeg, "JPEG", exif=exif)
                    _, pdf, pages = job("photo_pdf", jpeg.getvalue(), png.getvalue(), paper="original", margin=0)
                    self.assertEqual(pages, 2)
                    with Image.open(jpeg) as reference:
                        expected = ImageOps.exif_transpose(reference).convert("RGB")
                        for actual in rendered(pdf, [0], Limits(), dpi=72):
                            self.assertEqual(actual.size, expected.size)
                            means = ImageStat.Stat(ImageChops.difference(expected, actual.convert("RGB"))).mean
                            self.assertLess(max(means), 6)
                    page = PdfReader(BytesIO(pdf)).pages[1]
                    self.assertEqual((int(page.mediabox.width), int(page.mediabox.height)), rectangle.size)

    def test_large_photo_album_keeps_original_dct_and_fits_default_limits(self):
        size = (3000, 2200)
        sources = []
        with photo() as original, original.resize(size) as scaled:
            for seed in (51, 52):
                with Image.frombytes("L", size, Random(seed).randbytes(size[0] * size[1])).convert("RGB") as grain:
                    with Image.blend(scaled, grain, .073) as textured:
                        buffer = BytesIO()
                        textured.save(buffer, "JPEG", quality=96)
                        sources.append(buffer.getvalue())
        self.assertGreater(sum(map(len, sources)), 5.6 * 1024**2)
        self.assertLessEqual(sum(map(len, sources)), 6 * 1024**2)
        _, output, count = job("photo_pdf", *sources)
        self.assertEqual(count, 2)
        self.assertLessEqual(len(output), 7 * 1024**2)
        for raw, page in zip(sources, PdfReader(BytesIO(output)).pages, strict=True):
            stream = next(iter(page["/Resources"]["/XObject"].values())).get_object()
            self.assertEqual(list(stream["/Filter"]), ["/DCTDecode"])
            self.assertEqual(stream.get_data(), raw)
        self.assertEqual(sum(1 for _ in rendered(output, [0, 1], Limits(), dpi=72)), 2)

    def test_pdf_photo_normalizes_tagged_gamut_without_reencoding_srgb(self):
        # Синтетический ICC Display P3 из LittleCMS с первичными цветами P3 и белой точкой D65.
        display_p3 = b64decode(
            b"AAACSGxjbXMEQAAAbW50clJHQiBYWVogB+oADAACAAsABAAmYWNzcEFQUEwAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
            b"AAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAL"
            b"ZGVzYwAAAQgAAAA0Y3BydAAAATwAAABMd3RwdAAAAYgAAAAUY2hhZAAAAZwAAAAsclhZWgAAAcgAAAAUYlhZWgAA"
            b"AdwAAAAUZ1hZWgAAAfAAAAAUclRSQwAAAgQAAAAgZ1RSQwAAAgQAAAAgYlRSQwAAAgQAAAAgY2hybQAAAiQAAAAk"
            b"bWx1YwAAAAAAAAABAAAADGVuVVMAAAAYAAAAHABSAEcAQgAgAGIAdQBpAGwAdAAtAGkAbm1sdWMAAAAAAAAAAQAA"
            b"AAxlblVTAAAAMAAAABwATgBvACAAYwBvAHAAeQByAGkAZwBoAHQALAAgAHUAcwBlACAAZgByAGUAZQBsAHlYWVog"
            b"AAAAAAAA9tYAAQAAAADTLXNmMzIAAAAAAAEMQgAABd7///MlAAAHkwAA/ZD///uh///9ogAAA9wAAMBuWFlaIAAA"
            b"AAAAAIPfAAA9v////7tYWVogAAAAAAAAKDgAABELAADIuVhZWiAAAAAAAABKvwAAsTcAAAq5cGFyYQAAAAAAAwAA"
            b"AAJmZgAA8qcAAA1ZAAAT0AAACltjaHJtAAAAAAADAAAAAK4UAABR7AAAQ9cAALCkAAAmZgAAD1w=")
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
        with Image.new("RGB", (280, 165), "#20de65") as frame:
            for profile, unchanged in ((srgb.tobytes(), True), (display_p3, False)):
                original = BytesIO()
                frame.save(original, "JPEG", icc_profile=profile)
                _, output, _ = job("photo_pdf", original.getvalue(), paper="original", margin=0)
                page = PdfReader(BytesIO(output)).pages[0]
                stream = next(iter(page["/Resources"]["/XObject"].values())).get_object()
                self.assertEqual(stream.get_data() == original.getvalue(), unchanged)
                with Image.open(original) as encoded:
                    expected = ImageCms.profileToProfile(encoded, BytesIO(profile), srgb, outputMode="RGB")
                for actual in rendered(output, [0], Limits(), dpi=72):
                    self.assertLessEqual(max(ImageStat.Stat(ImageChops.difference(expected, actual)).mean), 3.0)
            original = BytesIO()
            frame.save(original, "JPEG", icc_profile=b"INVALID-ICC")
            reply = execute({"op":"photo_pdf"}, [original.getvalue()])
            self.assertIn("Цветовой профиль изображения повреждён", reply["error"])

    def test_resize_keeps_format_and_transparency(self):
        for fmt, extension in (("PNG","png"), ("WEBP","webp"), ("TIFF","tiff"), ("BMP","bmp"), ("JPEG","jpg")):
            with self.subTest(fmt=fmt):
                alpha = fmt in {"PNG", "WEBP"}
                frame = Image.new("RGBA" if alpha else "RGB", (80, 40), (255, 80, 0, 0) if alpha else "red")
                if alpha:
                    frame.paste((0, 0, 200, 255), (40, 0, 80, 40))
                source = BytesIO()
                kwargs = {"lossless": True} if fmt == "WEBP" else {}
                if fmt == "JPEG":
                    exif = frame.getexif()
                    exif[274] = 6
                    kwargs["exif"] = exif
                frame.save(source, fmt, **kwargs)
                suffix, output, _ = job("image_resize", source.getvalue(), width=40, height=40)
                with Image.open(BytesIO(output)) as resized:
                    self.assertEqual((suffix, resized.format), (extension, fmt))
                    self.assertEqual(resized.size, (20, 40) if fmt == "JPEG" else (40, 20))
                    if alpha:
                        self.assertEqual(resized.convert("RGBA").getchannel("A").getpixel((2, 7)), 0)
        palette = Image.new("P", (80, 40), color=1)
        palette.putpalette([0,0,0,255,255,0] + [0]*762)
        palette.paste(0, (0, 0, 40, 40))
        source = BytesIO()
        palette.save(source, "PNG", transparency=0)
        _, output, _ = job("image_resize", source.getvalue(), width=40, height=40)
        with Image.open(BytesIO(output)) as resized:
            self.assertEqual(resized.getpixel((2, 5))[3], 0)
            self.assertEqual(resized.getpixel((36, 5))[3], 255)

    def test_docx_text_includes_distinct_headers_footers_and_nested_table(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "FIRST-HEADER"
        doc.sections[0].footer.paragraphs[0].text = "SHARED-FOOTER"
        doc.add_paragraph("BODY")
        cell = doc.add_table(rows=1, cols=1).cell(0, 0)
        cell.text = "OUTER-CELL"
        cell.add_table(rows=1, cols=1).cell(0, 0).text = "INNER-CELL"
        section = doc.add_section()
        section.header.is_linked_to_previous = False
        section.header.paragraphs[0].text = "SECOND-HEADER"
        doc.add_section()
        source = BytesIO()
        doc.save(source)
        _, output, _ = job("office_text", source.getvalue())
        text = output.decode()
        markers = ["FIRST-HEADER", "SECOND-HEADER", "BODY", "OUTER-CELL", "INNER-CELL", "SHARED-FOOTER"]
        self.assertEqual([text.count(marker) for marker in markers], [1] * len(markers))
        self.assertEqual([text.index(marker) for marker in markers], sorted(text.index(marker) for marker in markers))

    def test_ocr_marks_empty_pages_but_rejects_empty_or_damaged_result(self):
        frames = [Image.new("RGB", (24, 24)) for _ in range(2)]

        def replies(contents):
            values = iter(contents)
            def run(argv, *_args):
                if (value := next(values)) is not None:
                    argv[2].with_suffix(".txt").write_bytes(value)
            return run

        with patch("document_office.capabilities", return_value={"languages": ["rus", "eng"]}):
            for mode in ("ocr_txt", "ocr_word"):
                with patch("document_office.run_tool", side_effect=replies((b"", "SYNTHETIC ТЕКСТ\n".encode()))):
                    fmt, output, count = ocr_result(frames, mode, {}, Limits(), monotonic() + 5, 2, page_numbers=[3, 4])
                self.assertEqual(count, 2)
                text = output.decode() if fmt == "txt" else "\n".join(p.text for p in Document(BytesIO(output)).paragraphs)
                self.assertIn("Страница 3: текст не распознан", text)
                self.assertIn("SYNTHETIC ТЕКСТ", text)
            for value, message in ((b"", "ни на одной"), (None, "не создал"),
                                   (b"\xff", "повреждённый"), (b"X" * (7*1024**2 + 1), "лимит 7 МиБ")):
                with patch("document_office.run_tool", side_effect=replies((value, value))):
                    with self.assertRaisesRegex(DocumentError, message):
                        ocr_result(frames, "ocr_txt", {}, Limits(), monotonic() + 5, 2)

    def test_excel_pdf_scope_excludes_hidden_and_very_hidden_sheets(self):
        book = Workbook()
        book.active.title = "Visible"
        book.active["A1"] = "VISIBLE"
        for state in ("hidden", "veryHidden"):
            sheet = book.create_sheet(state)
            sheet.sheet_state = state
            sheet["A1"] = "=1+2"
        source = BytesIO()
        book.save(source)
        for num in (2, 3):
            with self.assertRaisesRegex(DocumentError, "скрытый лист"):
                excel_pdf_source(source.getvalue(), {"sheet": num}, Limits())
        output = load_workbook(BytesIO(excel_pdf_source(source.getvalue(), {}, Limits())))
        self.assertEqual(output.sheetnames, ["Visible"])
        self.assertEqual(output["Visible"]["A1"].value, "VISIBLE")

    def test_office_svg_rejection_explains_raster_alternative(self):
        doc = Document()
        doc.add_picture(BytesIO(image(fmt="PNG")))
        source = BytesIO()
        doc.save(source)
        self.assertEqual(execute({"op":"inspect"}, [source.getvalue()])["files"][0]["kind"], "docx")
        target = BytesIO(source.getvalue())
        with ZipFile(target, "a") as archive:
            archive.writestr("word/media/image2.svg", '<svg xmlns="http://www.w3.org/2000/svg"/>')
        self.assertIn("Замени его изображением PNG", execute({"op":"inspect"}, [target.getvalue()])["error"])

    def test_explicit_small_mode_fits_a_tight_limit(self):
        size = (3000, 1800)
        with photo() as source, source.resize(size) as scaled:
            with Image.frombytes("L", size, Random(42).randbytes(size[0] * size[1])).convert("RGB") as grain:
                with Image.blend(scaled, grain, .20) as textured:
                    buffer = BytesIO()
                    textured.save(buffer, "JPEG", quality=96)
        source = buffer.getvalue()
        for mode in ("max", "balanced"):
            result = execute({"op":"photo_pdf", "limits":{"output_mib":1}, "options":{"quality":mode}}, [source])
            self.assertEqual(result.get("code"), "output_limit", result)
            self.assertIn("1 МиБ", result["error"])
        result = execute({"op":"photo_pdf", "limits":{"output_mib":1}, "options":{"quality":"small"}}, [source])
        self.assertEqual(result.get("quality"), "small", result.get("error"))
        self.assertLess(result["output"], 1024**2)

    def test_content_detection_and_ipc_frame(self):
        photo = image()
        request = {"op": "inspect", "hints": ["docx", "jpg", "csv"]}
        sources = [photo, pdf("alpha"), b"00012,002\n00012,003"]
        frame = b"".join(pack(request, sources))
        parsed, payloads = unpack(BytesIO(frame))
        result = execute(parsed, payloads)
        self.assertEqual([item["kind"] for item in result["files"]], ["jpeg", "pdf", "csv"])
        with self.assertRaises((DocumentError, ValueError)):
            unpack(BytesIO(frame[:-1]))

    def test_photo_pdf_order_and_word_placement(self):
        red, blue = image(), image("blue", "PNG")
        fmt, data, pages = job("photo_pdf", blue, red, paper="a4", margin=12, orientation="landscape")
        self.assertEqual((fmt, pages), ("pdf", 2))
        self.assertGreater(PdfReader(BytesIO(data)).pages[0].mediabox.width, 700)
        _, data, _ = job("pdf_png", data)
        with ZipFile(BytesIO(data)) as parts:
            colors = []
            for entry in parts.namelist():
                with Image.open(BytesIO(parts.read(entry))) as page:
                    colors.append(page.getpixel((page.width // 2, page.height // 2)))
        self.assertGreater(colors[0][2], 200)
        self.assertGreater(colors[1][0], 200)
        _, doc, _ = job("photo_word", red, blue)
        self.assertEqual(len(Document(BytesIO(doc)).inline_shapes), 2)
        _, resized, _ = job("image_resize", blue, width=120, height=120)
        self.assertEqual(Image.open(BytesIO(resized)).size, (120, 68))

    def test_pdf_page_operations_and_unsigned_output(self):
        one, two = pdf("alpha", "beta"), pdf("gamma")
        _, joined, count = job("pdf_merge", one, two)
        self.assertEqual(count, 3)
        _, text, _ = job("pdf_text", joined)
        self.assertEqual(text.split(), [b"alpha", b"beta", b"gamma"])
        _, reordered, _ = job("pdf_order", joined, pages="3,1,2")
        _, selected, _ = job("pdf_extract", reordered, pages="1-2")
        _, rotated, _ = job("pdf_rotate", selected, pages="2", rotation=90)
        self.assertEqual([p.rotation for p in PdfReader(BytesIO(rotated)).pages], [0, 90])
        _, single, _ = job("pdf_remove", selected, pages="1")
        self.assertEqual(PdfReader(BytesIO(single)).pages[0].extract_text().strip(), "alpha")
        _, archived, _ = job("pdf_split", joined, pages="1,3")
        with ZipFile(BytesIO(archived)) as pages:
            self.assertEqual([PdfReader(BytesIO(pages.read(name))).pages[0].extract_text().strip()
                              for name in pages.namelist()], ["alpha", "gamma"])
        _, cleaned, _ = job("pdf_compress", selected)
        self.assertEqual(job("pdf_text", cleaned)[1], job("pdf_text", selected)[1])
        self.assertEqual(job("pdf_compress", selected, quality="small")[2], 2)
        self.assertIn("error", execute({"op": "pdf_extract", "options": {"pages":"11"}}, [one]))

    @unittest.skipUnless(FONT.is_file(), "Нужен локальный шрифт DejaVu")
    def test_unicode_txt_pdf_and_office_round_trip(self):
        source = "Код 0007\n Test".encode()
        _, data, _ = job("txt_pdf", source)
        self.assertIn("Код 0007", PdfReader(BytesIO(data)).pages[0].extract_text())
        _, data, _ = job("txt_word", source)
        self.assertIn(b"0007", job("office_text", data)[1])
        _, data, _ = job("csv_excel", b"00007, ab\n00007,=2+2\n")
        sheet = load_workbook(BytesIO(data)).active
        self.assertEqual(sheet["A1"].value, "00007")
        self.assertEqual(sheet["B1"].value, " ab")
        self.assertEqual(sheet["B2"].data_type, "s")
        _, csv, _ = job("excel_csv", data, sheet=1)
        self.assertIn(b"00007,'=2+2", csv)

    def test_damage_encryption_size_and_archive_limits(self):
        for invalid in (b"%PDF-1.7\n", b"PKbroken", b"\x89PNG\r\n\x1a\nbroken", b"x" * (1024**2+1)):
            with self.subTest(signature=invalid[:4]):
                self.assertIn("error", execute({"op": "inspect", "limits": {"input_mib":1}}, [invalid]))
        new = PdfWriter()
        new.add_blank_page(width=200, height=300)
        new.encrypt("synthetic")
        data = BytesIO()
        new.write(data)
        self.assertIn("паролем", execute({"op":"inspect"}, [data.getvalue()])["error"])
        compressed = BytesIO()
        with ZipFile(compressed, "w", ZIP_DEFLATED) as package:
            package.writestr("word/document.xml", b"a" * 900000)
        self.assertIn("Распакованный", execute({"op":"inspect"}, [compressed.getvalue()])["error"])

    def test_deferred_pdf_word_and_switches(self):
        self.assertNotIn("pdf_word", dict(choices(DEFAULT_FEATURES, {"pdf"}, {})))
        self.assertFalse(Features(DOC_KEYS).documents)
        for flag in DOC_KEYS:
            options = dict(choices(Features(frozenset({flag})), {"pdf"}, {"ocr":True}))
            self.assertTrue(all(op.flag != flag for op in options.values()))

    @unittest.skipUnless(capabilities()["ocr"] and FONT.is_file(), "Нужен локальный Tesseract и DejaVu")
    def test_ocr_languages_and_searchable_result(self):
        for lang, value in (("eng", "SYNTHETIC TEST 071"), ("rus", "ПРОВЕРКА ТЕКСТА"),
                            ("rus+eng", "ТЕКСТ SAMPLE 071")):
            if not set(lang.split("+")) <= set(capabilities()["languages"]):
                continue
            with self.subTest(lang=lang):
                output = BytesIO()
                frame = Image.new("RGB", (1000, 180), color="white")
                ImageDraw.Draw(frame).text((30,35), value, fill="black", font=ImageFont.truetype(str(FONT), 65))
                frame.save(output, format="PNG")
                _, text, _ = job("ocr_txt", output.getvalue(), lang=lang)
                self.assertEqual(text.decode().strip(), value)
                _, data, count = job("ocr_pdf", output.getvalue(), lang=lang)
                self.assertEqual(count, 1)
                self.assertEqual(PdfReader(BytesIO(data)).pages[0].extract_text().strip(), value)

    def test_subprocess_deadline(self):
        with TemporaryDirectory(dir="/tmp") as tmp:
            with self.assertRaisesRegex(DocumentError, "срок"):
                run_tool(["/usr/bin/sleep", "30"], Path(tmp), monotonic()+0.15)

    @unittest.skipUnless(set(capabilities()["office"]) >= {"docx", "xlsx", "pptx"}, "Нужны Writer, Calc и Impress")
    def test_local_office_documents(self):
        for kind, source in office_samples().items():
            with self.subTest(kind=kind):
                fmt, data, count = job("office_pdf", source)
                self.assertEqual((fmt, count), ("pdf", 1))
                self.assertIn("SYNTHETIC TEST 071", PdfReader(BytesIO(data)).pages[0].extract_text())


class DocumentTelegramTests(TelegramCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        path = Path(work.name) / "document-limits.json"
        path.write_text('{"images": 2}', encoding="utf-8")
        self.enterContext(patch("document_bot.load_limits", side_effect=lambda: load_limits(path)))

    def button(self, title):
        for method in reversed(self.session.requests):
            for row in getattr(getattr(method, "reply_markup", None), "inline_keyboard", []):
                for button in row:
                    if button.text == title:
                        return button.callback_data
        self.fail(f"Кнопка отсутствует: {title}")

    async def file(self, number=20, album=None, ext="pdf"):
        await self.feed(message={"message_id":number, "date":1, "chat":{"id":42,"type":"private"}, "from":USER,
                                 "media_group_id":album, "document":{"file_id":f"test-{number}","file_unique_id":str(number),
                                                                    "file_name":f"sample.{ext}"}})

    async def test_confirmation_real_result_and_old_button(self):
        async def download(_file, destination, **kwargs):
            destination.write(image())

        async def worker(request, files, timeout):
            return execute(request, files)

        with patch.object(self.bot, "download", new=AsyncMock(side_effect=download)) as download_call, patch(
                "document_bot.exchange", new=AsyncMock(side_effect=worker)):
            await self.file()
            download_call.assert_not_awaited()
            await self.click(self.button("Работа с файлами"))
            self.clock.now += 3
            await self.click(self.button("Создать PDF"))
            self.clock.now += 3
            confirm = self.button("Подтвердить")
            await self.click(confirm)
            sent = [method for method in self.session.requests if isinstance(method, SendDocument)]
            self.assertEqual(len(sent), 1)
            self.assertEqual(len(PdfReader(BytesIO(sent[0].document.data)).pages), 1)
            self.clock.now += 5
            await self.click(confirm)
            self.assertIn("устарела", self.session.requests[-1].text)

    async def test_album_order_and_cancel(self):
        await self.click("dc:open")
        await self.file(21, "synthetic", "png")
        await self.click(self.button("Проверить формат и выбрать действие"), settle=False)
        self.assertIn("Получаю альбом", self.session.requests[-1].text)
        await self.file(20, "synthetic", "png")
        from bot import dp
        state = dp.fsm.get_context(bot=self.bot, chat_id=42, user_id=42)
        self.assertEqual([entry["id"] for entry in (await state.get_data())["files"]], ["test-20","test-21"])
        self.assertIn("Файлов в подборке: 2", self.session.requests[-1].text)
        await self.file(22, "synthetic", "png")
        self.assertIn("Лимит", self.session.requests[-1].text)
        self.assertEqual(len((await state.get_data())["files"]), 2)
        self.clock.now += 4
        await self.click(self.button("Отмена"))
        self.assertIsNone(await state.get_state())
        await self.file(23, "synthetic", "png")
        self.assertIsNone(await state.get_state())

    async def test_expired_document_queue_reports_once_and_allows_retry(self):
        blocked = asyncio.Event()
        exchange = AsyncMock(side_effect=lambda request, files, timeout: execute(request, files))

        async def download(_file, destination, **kwargs):
            destination.write(image())

        with patch.object(self.bot, "download", new=AsyncMock(side_effect=download)), patch(
                "document_bot.exchange", exchange), patch("document_bot.DOCUMENT_QUEUE_TIMEOUT", 0.025):
            await self.file()
            for uid in range(99, 99 + self.guard.heavy.long_parallel):
                self.assertTrue(self.guard.heavy.submit(uid, blocked.wait, long=True))
            await self.click(self.button("Работа с файлами"), settle=False)
            await asyncio.sleep(.06)
            self.assertEqual(sum("до истечения срока ожидания" in getattr(req, "text", "")
                                 for req in self.session.requests), 1)
            exchange.assert_not_awaited()
            blocked.set()
            await self.settle()
            self.clock.now += 4
            await self.click(self.button("Повторить"))
            exchange.assert_awaited_once()
            self.button("Создать PDF")

    async def test_limit_offers_explicit_retry_without_downloading_again(self):
        raw = image()

        async def download(_file, destination, **kwargs):
            destination.write(raw)

        async def worker(request, files, timeout):
            self.assertEqual(files, [raw])
            if request["op"] == "photo_pdf" and request["options"].get("quality") != "small":
                return {"error": "Размер результата превышает лимит 7 МиБ.", "code": "output_limit"}
            return execute(request, files)

        with patch.object(self.bot, "download", new=AsyncMock(side_effect=download)) as downloads, patch(
                "document_bot.exchange", new=AsyncMock(side_effect=worker)):
            await self.file()
            await self.click(self.button("Работа с файлами"))
            self.clock.now += 3
            await self.click(self.button("Создать PDF"))
            await self.click(self.button("Подтвердить"))
            self.assertIn("лимит 7 МиБ", self.session.requests[-1].text)
            self.assertIn("с потерями", self.session.requests[-1].text)
            self.assertFalse(any(isinstance(method, SendDocument) for method in self.session.requests))
            self.clock.now += 8
            await self.click(self.button("Повторить с меньшим размером"))
            self.assertEqual(downloads.await_count, 2)  # Проверка формата и первая конвертация.
            sent = [method for method in self.session.requests if isinstance(method, SendDocument)]
            self.assertEqual(len(sent), 1)
            self.assertIn("минимальный размер", sent[0].caption)

    async def test_revoked_or_disabled_during_conversion(self):
        for mode in ("revoke", "feature", "cancel"):
            with self.subTest(mode=mode):
                self.clock.now += 10
                began, finish = asyncio.Event(), asyncio.Event()

                async def download(_file, destination, **kwargs):
                    destination.write(image())

                async def worker(request, files, timeout):
                    if request["op"] != "inspect":
                        began.set()
                        await finish.wait()
                    return execute(request, files)

                with patch.object(self.bot, "download", new=AsyncMock(side_effect=download)), patch(
                        "document_bot.exchange", new=AsyncMock(side_effect=worker)), patch.object(
                        self.repo, "allowed", wraps=self.repo.allowed) as allowed:
                    store = unittest.mock.Mock()
                    store.current.return_value = DEFAULT_FEATURES
                    self.guard.feature_store = store
                    await self.file()
                    await self.click(self.button("Работа с файлами"))
                    self.clock.now += 5
                    await self.click(self.button("Создать PDF"))
                    await self.click(self.button("Подтвердить"), settle=False)
                    await asyncio.wait_for(began.wait(), 1)
                    if mode == "revoke":
                        allowed.return_value = False
                    elif mode == "cancel":
                        await self.send("/cancel", settle=False)
                    else:
                        store.current.return_value = Features(frozenset({"doc_create_pdf"}))
                    finish.set()
                    await self.settle()
                    self.assertFalse(any(isinstance(method, SendDocument) for method in self.session.requests))

    async def test_telegram_send_failure_is_not_retried(self):
        async def download(_file, destination, **kwargs):
            destination.write(image())

        async def worker(request, files, timeout):
            return execute(request, files)

        orig_send = self.session.make_request
        attempts = []

        async def reject(bot, method, timeout=None):
            if isinstance(method, SendDocument):
                attempts.append(method)
                raise TelegramNetworkError(method=method, message="synthetic failure")
            return await orig_send(bot, method, timeout)

        with patch.object(self.bot, "download", new=AsyncMock(side_effect=download)), patch(
                "document_bot.exchange", new=AsyncMock(side_effect=worker)), patch.object(self.session, "make_request", reject):
            await self.file()
            await self.click(self.button("Работа с файлами"))
            self.clock.now += 5
            await self.click(self.button("Создать PDF"))
            await self.click(self.button("Подтвердить"))
        self.assertEqual(len(attempts), 1)
        self.assertIn("Telegram не подтвердил", self.session.requests[-1].text)
