import asyncio
from base64 import b64decode,b64encode
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from aiogram.methods import SendDocument, SendMessage
from aiogram.fsm.storage.base import StorageKey
from docx import Document
from lxml import etree
from openpyxl import Workbook,load_workbook
from openpyxl.worksheet.filters import FilterColumn, Filters
from openpyxl.xml.constants import SHEET_MAIN_NS, SHEET_DRAWING_NS, REL_NS, PKG_REL_NS
from pypdf import PdfReader
from test_bot import TelegramCase, dp
from dialogs import DialogStorage
from document_office import LO, capabilities, office_temp_pdf, run_tool
from document_media import rendered
from document_spec import Limits
from warehouse import blocks,compare,order
from warehouse_bot import Data
from warehouse_files import process,inspect_zip


def item(kind,raw,**opts):
    return {"kind":kind,"data":b64encode(raw),"opts":opts}


def saved(book):
    output=BytesIO()
    book.save(output)
    return output.getvalue()


def workbook_with_drawing(book, *, absolute=False, children="", resource=None, part=True):
    result = BytesIO()
    part_name = "xl/drawings/drawing1.xml"
    target = "/" + part_name if absolute else "../drawings/drawing1.xml"
    with ZipFile(BytesIO(saved(book))) as source, ZipFile(result, "w", ZIP_DEFLATED) as output:
        for name in source.namelist():
            raw = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                sheet = etree.fromstring(raw)
                etree.SubElement(sheet, f"{{{SHEET_MAIN_NS}}}drawing", {f"{{{REL_NS}}}id": "rId1"})
                raw = etree.tostring(sheet)
            if name == "[Content_Types].xml":
                types = etree.fromstring(raw)
                etree.SubElement(types, f"{{{etree.QName(types).namespace}}}Override",
                                 PartName="/" + part_name,
                                 ContentType="application/vnd.openxmlformats-officedocument.drawing+xml")
                raw = etree.tostring(types)
            output.writestr(name, raw)
        output.writestr("xl/worksheets/_rels/sheet1.xml.rels", f'<Relationships xmlns="{PKG_REL_NS}">'
                        f'<Relationship Id="rId1" Type="{REL_NS}/drawing" Target="{target}"/></Relationships>')
        if part:
            output.writestr(part_name, f'<xdr:wsDr xmlns:xdr="{SHEET_DRAWING_NS}">{children}</xdr:wsDr>')
        if resource:
            output.writestr("xl/drawings/_rels/drawing1.xml.rels", f'<Relationships xmlns="{PKG_REL_NS}">'
                            f'<Relationship Id="rId2" Type="{REL_NS}/image" Target="{resource}"/></Relationships>')
    return result.getvalue()


class ProcessingTests(unittest.TestCase):
    def audit_alignment(self, book):
        raw = saved(book) if isinstance(book, Workbook) else book
        result = process({"mode": "align", "limit": 30, "items": [item("xlsx", raw, a="A", b="B", link="C")]})
        raw = b64decode(result["outputs"][0]["data"])
        return raw, load_workbook(BytesIO(raw)).active

    def extra_017_report(self):
        book = Workbook()
        sheet = book.active
        sheet.append(("A", "A", "first", "office note"))
        sheet.append((None, None, None, None))
        sheet.append((None, "EXTRA-017", "visible extra"))
        sheet.row_dimensions[2].hidden = True
        sheet.print_area = "A1:C3"
        return self.audit_alignment(book)

    def test_ac001_original_hidden_row_and_print_boundary(self):
        raw, view = self.extra_017_report()
        for _ in range(2):
            self.assertEqual((view["B6"].value, view["B11"].value, view["C11"].value),
                             (1, "EXTRA-017", "visible extra"))
            self.assertFalse(view.row_dimensions[11].hidden)
            self.assertEqual(view["D10"].value, "office note")
            self.assertEqual(view.print_area, f"'Sheet'!$A$1:$C${view.max_row}")
            self.assertEqual(sum(cell.value == "ОТЧЁТ О СВЕРКЕ" for cell in view["A"]), 1)
            raw, view = self.audit_alignment(raw)

    def test_ac001_discrepancies_and_source_dimensions(self):
        book = Workbook()
        sheet = book.active
        for row in (("DUP","DUP","one"), ("DUP",None,None), ("MATCH","MATCH","three"),
                    (None,"EXTRA-017","four"), (None,"EXTRA-017","five")):
            sheet.append(row)
        sheet.row_dimensions[2].hidden = sheet.row_dimensions[3].hidden = sheet.row_dimensions[4].hidden = True
        sheet.row_dimensions[4].height = 28
        sheet.row_dimensions[5].height = 32
        for i in (2, 3, 4):
            sheet.row_dimensions[i].outlineLevel = 1
        sheet.row_dimensions[5].collapsed = True
        sheet.auto_filter.ref = "A1:C5"
        sheet.print_area = "A1:C5"
        raw, view = self.audit_alignment(book)
        for _ in range(2):
            self.assertEqual((view["B5"].value, view["B6"].value), (1, 2))
            self.assertEqual([tuple(cell.value for cell in view[i][:3]) for i in (11,13,14)],
                             [("DUP",None,None), (None,"EXTRA-017","four"), (None,"EXTRA-017","five")])
            for i in (11,13,14):
                row = view.row_dimensions[i]
                self.assertEqual((row.hidden,row.outlineLevel,row.collapsed), (False,0,False))
            self.assertTrue(view.row_dimensions[12].hidden)
            self.assertEqual((view.row_dimensions[13].height, view.row_dimensions[14].height), (28,32))
            self.assertEqual(view.auto_filter.ref, "A9:C14")
            raw, view = self.audit_alignment(raw)
        sheet.auto_filter.filterColumn.append(FilterColumn(colId=1, filters=Filters(filter=["DUP"])))
        with self.assertRaisesRegex(ValueError, "без фильтров"):
            self.audit_alignment(book)
        sheet.auto_filter.filterColumn.clear()
        sheet.print_area = "A1:B5"
        with self.assertRaisesRegex(ValueError, "все столбцы сверки"):
            self.audit_alignment(book)

    @unittest.skipUnless("xlsx" in capabilities()["office"], "Нужен LibreOffice Calc")
    def test_ac001_calc_print_shows_extra_without_excluded_notes(self):
        raw, _ = self.extra_017_report()
        for _ in range(2):
            limits = Limits()
            printed = office_temp_pdf(raw, "xlsx", {"fit": True}, limits, monotonic() + limits.timeout)
            pages = PdfReader(BytesIO(printed)).pages
            text = " ".join(" ".join(page.extract_text().split()) for page in pages)
            self.assertIn("EXTRA-017", text)
            self.assertIn("visible extra", text)
            self.assertNotIn("office note", text)
            for frame in rendered(printed, range(len(pages)), limits, dpi=72):
                self.assertLess(frame.convert("L").getextrema()[0], 128)
            raw, _ = self.audit_alignment(raw)

    def test_alignment_print_ranges_and_row_properties_reopen_and_repeat(self):
        book = Workbook()
        sheet = book.active
        for row in (("A","B","Bin"),("001","A ","1"),("001","001","2"),("A ","X","3")):
            sheet.append(row)
        sheet.print_area = "A1:C6"
        sheet.print_title_rows = "1:1"
        sheet.row_dimensions[2].hidden = True
        sheet.row_dimensions[3].height = 28
        sheet.auto_filter.ref = "A1:C4"
        other = book.create_sheet("Отдельный")
        other["A1"] = "Исходный"
        other.print_area = "A1:B5"
        raw = saved(book)
        for _ in range(2):
            result = process({"mode":"align","limit":30,"items":[item("xlsx", raw, sheet=1, a="A", b="B", link="C", header=1)]})
            raw = b64decode(result["outputs"][0]["data"])
            result_book = load_workbook(BytesIO(raw))
            view = result_book.active
            self.assertEqual(view.print_area, "'Sheet'!$A$1:$C$13")
            self.assertEqual(view.print_title_rows, "$1:$9")
            self.assertEqual(view.auto_filter.ref, "A9:C13")
            self.assertFalse(view.row_dimensions[2].hidden)
            self.assertTrue(view.row_dimensions[10].hidden)
            self.assertEqual(view.row_dimensions[11].height, 28)
            self.assertEqual(list(view.values)[9:], [("001","001","2"),("001",None,None),("A ","A ","1"),(None,"X","3")])
            self.assertEqual(result_book["Отдельный"]["A1"].value, "Исходный")
            self.assertEqual(result_book["Отдельный"].print_area, "'Отдельный'!$A$1:$B$5")

    def test_empty_drawing_preserves_identifiers_in_sort_and_reconciliation(self):
        book = Workbook()
        values = ["002", " A ", "002", " A", "A ", "0001"]
        for value in values:
            book.active.append([value])
        book.active["A7"], book.active["A7"].number_format = 3, "000"
        sort_indices, _ = order([*values, "003"], "asc")
        expected = [([*values, 3])[index] for index in sort_indices]
        for absolute in (False, True):
            with self.subTest(absolute=absolute):
                workbook = workbook_with_drawing(book, absolute=absolute)
                response = process({"mode":"asc", "limit":50, "items":[item("xlsx", workbook)]})
                with BytesIO(b64decode(response["outputs"][0]["data"])) as output:
                    sorted_book = load_workbook(output)
                    self.assertEqual([cell.value for cell in sorted_book.active["A"]], expected)
                    self.assertEqual(sorted_book.active[f"A{expected.index(3)+1}"].number_format, "000")
                compared = process({"mode":"ref", "limit":50, "items":[item("xlsx", workbook),
                                    item("text", "\n".join([*reversed(values), "003"]).encode())]})
                self.assertIn("Сошлось: 7/7", compared["report"])

    def test_drawing_rejects_objects_resources_and_broken_sheet_link(self):
        book = Workbook()
        for options, message in (({"children":"<xdr:twoCellAnchor/>"}, "объекты DrawingML"),
                                 ({"resource":"../media/image1.png"}, "связан с ресурсами"),
                                 ({"part":False}, "повреждена связь")):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                inspect_zip(workbook_with_drawing(book, **options), xlsx=True)

    @unittest.skipUnless("xlsx" in capabilities()["office"], "Нужен LibreOffice Calc")
    def test_libreoffice_export_with_empty_drawing_can_be_sorted(self):
        book = Workbook()
        for value in ("002", " A ", "002", "0001"):
            book.active.append([value])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input.xlsx").write_bytes(workbook_with_drawing(book))
            output = root / "export"
            output.mkdir()
            run_tool([LO, "-env:UserInstallation=" + (root / "profile").as_uri(), "--headless",
                      "--convert-to", "xlsx", "--outdir", output, root / "input.xlsx"],
                     root, monotonic() + 25)
            response = process({"mode":"asc", "limit":50,
                                "items":[item("xlsx", (output / "input.xlsx").read_bytes())]})
        result = load_workbook(BytesIO(b64decode(response["outputs"][0]["data"])))
        self.assertEqual([cell.value for cell in result.active["A"]], ["0001", "002", "002", " A "])
    def test_sort_and_multiplicity(self):
        values=["A-10"," A","A-2","A-02","A-1","A-2","a"]
        for mode in ("asc","desc","dups","unique"):
            ix,_=order(values,mode)
            out=[values[i] for i in ix]
            self.assertCountEqual(out,set(values) if mode=="unique" else values)
        self.assertIn("Сошлось: 3/4",compare(list("AABC"),list("ABCC")))
        self.assertIn("Обнаружены расхождения.",compare(["A"],["A","B"]))

    def test_pairs(self):
        values=[str(i) for i in range(50)]*2
        for seq,good in [(values,50),(values[:-1],49),(values+["1","1"],49)]:
            ix,report=order(seq,"pairs",50)
            self.assertIn(f"Сошлось: {good}/50",report)
            self.assertEqual(len(ix),len(seq))
        self.assertIn("Обнаружены расхождения.",order(values,"pairs",51)[1])

    def test_blocks_and_txt(self):
        self.assertEqual(blocks([""," A "," \t","","a",""]),[[" A "],["a"]])
        req={"mode":"quick","limit":50,"items":[item("txt",b"2\r\n1\r\n \t\r\n1\n2")]}
        output=process(req)["outputs"][0]
        self.assertEqual(b64decode(output["data"]),b"1\n2\n\n1\n2")
        req["items"]=[item("txt",b"a\n\nb\n\nc")]
        with self.assertRaises(ValueError):process(req)

    def test_excel_alignment(self):
        w=Workbook()
        for row in [["Key","Counted","Bin"],["02","A","X"],["A","02","Y"],["A","Z","Q"]]:
            w.active.append(row)
        source = saved(w)
        with patch("openpyxl.worksheet._writer.create_temporary_file",
                   side_effect=AssertionError("XLSX worksheet must not touch disk")):
            r=process({"mode":"align","limit":50,"items":[item("xlsx",source,a="A",b="B",link="C",header=1)]})
        s=load_workbook(BytesIO(b64decode(r["outputs"][0]["data"]))).active
        self.assertEqual(list(s.values)[9:],[("02","02","Y"),("A","A","X"),("A",None,None),(None,"Z","Q")])
        self.assertEqual(tuple(cell.value for cell in s[9]), ("Key", "Counted", "Bin"))
        self.assertEqual(tuple(s.cell(row, 2).value for row in range(2, 8)), (3, 3, 2, 1, 1, 0.6667))

    def test_integrated_report_is_reusable_and_classifies_mismatches(self):
        cases = ((["002", " A ", "002"], (3, 3, 3, 0, 0, 1), "match"),
                 (["002", " A ", "002", "extra"], (3, 4, 3, 0, 1, 1), "missing"),
                 (["a", "A"], (3, 2, 0, 3, 2, 0), "missing"))
        for observed, counters, outcome in cases:
            with self.subTest(observed=observed):
                book = Workbook()
                for index, value in enumerate(("002", " A ", "002"), 1):
                    book.active.cell(index, 2, value)
                for index, value in enumerate(observed, 1):
                    book.active.cell(index, 1, value)
                    cell = book.active.cell(index, 3, "=literal " + str(index))
                    cell.data_type = "s"
                original = saved(book)

                def align(data, **options):
                    output = process({"mode":"align", "limit":50, "items":[item("xlsx", data, **options)]})
                    return b64decode(output["outputs"][0]["data"])

                first = align(original, a="B", b="A", link="C")
                sheet = load_workbook(BytesIO(first)).active
                self.assertEqual(sheet["A1"].value, "ОТЧЁТ О СВЕРКЕ")
                self.assertEqual(sheet["A1"].font.color.rgb, "FFFFFFFF")
                self.assertEqual(sheet["A9"].fill.fgColor.rgb, "FF244A63")
                self.assertEqual(sheet.freeze_panes, "A10")
                self.assertEqual([sheet.cell(i, 2).value for i in range(10, 13)], ["002", " A ", "002"])
                self.assertEqual(tuple(sheet.cell(row, 2).value for row in range(2, 8)), counters)
                self.assertEqual(sheet["A7"].fill.fgColor.rgb, "FFCDEBD9" if outcome == "match" else "FFF8D5D5")
                self.assertTrue(all(cell.data_type != "f" for row in sheet for cell in row))
                repeated = load_workbook(BytesIO(align(first))).active
                self.assertEqual(list(repeated.values), list(sheet.values))
                self.assertEqual(load_workbook(BytesIO(original)).active["B1"].value, "002")

    def test_docx_and_mixed_reference(self):
        d=Document()
        for v in ["B","A","","A","B"]:d.add_paragraph(v)
        r=process({"mode":"quick","limit":20,"items":[item("docx",saved(d))]})
        out=Document(BytesIO(b64decode(r["outputs"][0]["data"])))
        self.assertEqual([p.text for p in out.paragraphs],["A","B","","A","B"])
        d=Document();d.add_paragraph("B");d.add_paragraph("A")
        r=process({"mode":"ref","limit":20,"items":[item("docx",saved(d)),item("text",b"A\nB")]})
        self.assertIn("Сошлось: 2/2",r["report"])
        self.assertEqual([x["kind"] for x in r["outputs"]],["docx","text"])

    def test_zip_limits(self):
        for body in [b'x'*17000000,b'<!DOCTYPE x><x/>']:
            stream=BytesIO()
            with ZipFile(stream,"w",ZIP_DEFLATED) as z:z.writestr("a.xml",body)
            with self.assertRaises(ValueError):inspect_zip(stream.getvalue())


class TelegramProcessing(TelegramCase):
    async def test_alignment_delivers_only_the_xlsx_report_with_buttons(self):
        book = Workbook()
        book.active.append(["002", "001"])
        book.active.append(["001", "002"])
        source = saved(book)

        async def download(file_id, destination):
            destination.write(source)

        await self.click("data:align")
        before = len(self.session.requests)
        with patch.object(self.bot, "download", side_effect=download):
            await self.feed(message={"message_id": 6, "date": 1, "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "first_name": "A", "is_bot": False},
                "document": {"file_id": "example", "file_unique_id": "u", "file_name": "stock.xlsx"}})
        outgoing = [message for message in self.session.requests[before:] if isinstance(message, (SendDocument, SendMessage))]
        self.assertEqual(len(outgoing), 1)
        result = outgoing[0]
        self.assertIsInstance(result, SendDocument)
        self.assertEqual(result.caption, "Сверка завершена")
        self.assertEqual([b.text for row in result.reply_markup.inline_keyboard for b in row],
                         ["Повторить", "Обработка данных"])
        self.assertEqual(load_workbook(BytesIO(result.document.data)).active["B4"].value, 2)

    async def test_direct_text_offer_and_stale_button(self):
        await self.send("B\nA\n\nA\nB")
        prompt = self.session.requests[-1]
        button = next(b for row in prompt.reply_markup.inline_keyboard for b in row if b.text == "Сверить два списка")
        await self.click(button.callback_data)
        report, first, second = self.session.requests[-3:]
        self.assertIn("Сошлось: 2/2", report.text)
        self.assertEqual(first.text, "A\nB")
        self.assertEqual(second.text, first.text)
        await self.click(button.callback_data)
        self.assertIn("устарел", self.session.requests[-1].text)

    async def test_direct_file_becomes_reference(self):
        await self.feed(message={"message_id":6,"date":1,"chat":{"id":42,"type":"private"},
            "from":{"id":42,"first_name":"A","is_bot":False},
            "document":{"file_id":"example","file_unique_id":"u","file_name":"stock.xlsx"}})
        route = next(b for row in self.session.requests[-1].reply_markup.inline_keyboard for b in row
                     if b.text == "Складская обработка")
        await self.click(route.callback_data)
        prompt = self.session.requests[-1]
        buttons = [b for row in prompt.reply_markup.inline_keyboard for b in row]
        self.assertTrue(any(b.text=="Сопоставить столбцы" for b in buttons))
        await self.click(next(b.callback_data for b in buttons if b.callback_data.endswith(":ref")))
        self.assertIn("Эталон получен", self.session.requests[-1].text)

    async def test_file_result_remains_in_chat_and_session_is_cleared(self):
        book = Workbook()
        book.active.append(["PALLET-002"])
        book.active.append(["PALLET-001"])
        source = saved(book)

        async def download(file_id, destination):
            destination.write(source)

        await self.click("data:asc")
        with patch.object(self.bot, "download", side_effect=download):
            await self.feed(message={"message_id": 6, "date": 1, "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "first_name": "A", "is_bot": False},
                "document": {"file_id": "example", "file_unique_id": "u", "file_name": "stock.xlsx"}})
        report, result = self.session.requests[-2:]
        self.assertIn("Сортировка завершена", report.text)
        self.assertIsInstance(result, SendDocument)
        actual = load_workbook(BytesIO(result.document.data))
        self.assertEqual(list(actual.active.values), [("PALLET-001",), ("PALLET-002",)])
        self.assertFalse(any("deleteMessage" in request.__api_method__ for request in self.session.requests))
        ctx = dp.fsm.get_context(bot=self.bot, chat_id=42, user_id=42)
        self.assertIsNone(await ctx.get_state())
        self.assertEqual(await ctx.get_data(), {})

    async def test_quick_three_messages(self):
        await self.click("data:check")
        before=len(self.session.requests)
        await self.send("123456\n123455\n12376\n19876\n\n19876\n123455\n12376\n123456")
        report,a,b=self.session.requests[before:]
        self.assertIn("Сошлось: 4/4",report.text)
        self.assertEqual(a.text,b.text)
        self.assertEqual(a.text,"12376\n19876\n123455\n123456")
        for m in (a,b):
            self.assertIsNone(m.parse_mode)
            self.assertIsNone(m.entities)
            self.assertIsNone(m.reply_markup)

    async def test_reference_and_cancel(self):
        await self.click("data:ref")
        await self.send("A\nA\nB")
        await self.send("A\nB\nB")
        report,a,b=self.session.requests[-3:]
        self.assertIn("Сошлось: 2/3",report.text)
        self.assertNotEqual(a.text,b.text)
        await self.click("data:ref")
        await self.send("private reference")
        await self.send("/cancel")
        self.clock.now+=10
        await self.click("menu:clean")
        await self.send("0009")
        self.assertEqual(self.session.requests[-1].text,"0009")

    async def test_expired_dialog(self):
        with patch("warehouse_bot.monotonic", self.clock), patch.object(dp.storage, "clock", self.clock):
            await self.click("data:ref")
            await self.send("A")
            self.clock.now += 1000
            await self.send("B")
        self.assertEqual(self.session.requests[-1].text, "Что сделать с текстом?")

    async def test_dialog_expires_with_no_new_updates(self):
        storage = DialogStorage(ttl=600)
        storage.data_ttl = 0.01
        self.addAsyncCleanup(storage.close)
        key = StorageKey(bot_id=1, chat_id=42, user_id=42)
        await storage.set_state(key, Data.input)
        await storage.set_data(key, {"at": storage.clock(), "first": {"text": "PALLET-001"}})
        self.assertIn(key, storage.storage)
        await asyncio.sleep(0.05)
        self.assertNotIn(key, storage.storage)
        self.assertNotIn(key, storage.timers)


class TableTests(unittest.TestCase):
    def test_word_table_extras(self):
        d=Document()
        t=d.add_table(rows=0,cols=2)
        for a,b in [("B","A"),("A","C"),("A","B")]:
            cells=t.add_row().cells
            cells[0].text=a
            cells[1].text=b
        r=process({"mode":"align","limit":20,"items":[item("docx",saved(d))]})
        out=Document(BytesIO(b64decode(r["outputs"][0]["data"])))
        self.assertEqual([[c.text for c in row.cells] for row in out.tables[0].rows],
                         [["B","B"],["A","A"],["A",""],["","C"]])

    def test_excel_sort_whole_rows(self):
        w=Workbook()
        w.active.append(["Key","Place"])
        w.active.append(["A-10","west"])
        w.active.append(["A-2","east"])
        r=process({"mode":"asc","limit":20,"items":[item("xlsx",saved(w),a="A",header=1)]})
        out=load_workbook(BytesIO(b64decode(r["outputs"][0]["data"])))
        self.assertEqual(list(out.active.values),[("Key","Place"),("A-2","east"),("A-10","west")])
