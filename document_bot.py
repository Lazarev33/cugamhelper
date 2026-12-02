"""Telegram-диалог работы с файлами; разбора входных байтов в боте нет."""

import asyncio
from base64 import b64decode
from collections import OrderedDict
from dataclasses import asdict
from io import BytesIO
from pathlib import PurePath
import re
from secrets import token_hex
from time import monotonic

from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton, Message

from document_ipc import exchange
from document_spec import OPERATIONS, load_limits, PDF_LINK_READS, PDF_LINK_NOTICE
from protection import send_permission

MIB = 1024**2
FORMATS = {"pdf","docx","txt","xlsx","csv","zip","png","jpg","webp","bmp","tiff"}
DOCUMENT_QUEUE_TIMEOUT = 24
ALBUM_QUIET_SECONDS = 0.65
MODE_NAMES = {"max":"максимальное качество", "balanced":"баланс", "small":"минимальный размер"}
PRESETS = {
    "paper": {"original":"Исходная страница", "a4":"A4", "a5":"A5", "letter":"Letter"},
    "orientation": {"auto":"Авто", "portrait":"Книжная", "landscape":"Альбомная"},
    "quality": MODE_NAMES,
    "rotation": {"90":"Повернуть 90°", "180":"Повернуть 180°", "270":"Повернуть 270°"},
    "lang": {"eng":"Английский", "rus":"Русский", "rus+eng":"Русский + английский"},
    "encoding": {"utf-8-sig":"UTF-8", "cp1251":"Windows-1251"},
}
SETTING_HELP = (
    "Параметры можно прислать строками:\n"
    "страницы 1-5,8 · поворот 90 · лист 2 (0 — вся книга)\n"
    "диапазон A2:D50 · поля 10 · размер 1200x800\n"
    "бумага a4/a5/letter/original · ориентация auto/portrait/landscape\n"
    "качество max/balanced/small · язык rus/eng/rus+eng\n"
    "кодировка 1251/utf8 · вписать да/нет"
)
TITLE = ("Пришли фотографию или документ. Можно добавить несколько страниц или отправить альбом. "
         "Telegram сжимает фото. Для максимального качества отправь изображение как файл.")


class DocumentFlow(StatesGroup):
    collect = State()
    options = State()


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data=target)] for title, target in buttons
    ])


def source(message):
    if message.document:
        doc = message.document
        suffix = PurePath(doc.file_name or "").suffix.lower().removeprefix(".")[:10]
    else:
        doc, suffix = message.photo[-1], "jpeg"
    return {"id": doc.file_id, "size": doc.file_size or 0, "hint": suffix, "msg": message.message_id,
            "album": message.media_group_id}


def choices(features, kinds, caps, *, safe_reads_only=False):
    formats = set(kinds)
    for code, op in OPERATIONS.items():
        if safe_reads_only and code not in PDF_LINK_READS:
            continue
        if not features.enabled(op.flag) or (len(kinds) > 1 and not op.multiple) or not formats <= op.kinds:
            continue
        if code == "pdf_merge" and len(kinds) < 2:
            continue
        if op.capability == "office" and not formats <= set(caps.get("office", [])):
            continue
        if op.capability in {"font", "ocr"} and not caps.get(op.capability):
            continue
        yield code, op


def parse_options(text, previous):
    values = dict(previous)
    if len(text) > 900:
        raise ValueError
    enums = {"бумага":("paper", {"a4","a5","letter","original"}),
             "ориентация":("orientation", {"portrait","landscape","auto"}),
             "качество":("quality",set(MODE_NAMES)),
             "язык":("lang",{"rus","eng","rus+eng"}),
             "разделитель":("delimiter",{"comma","semicolon","tab"})}
    integers = {"поворот":("rotation", {90,180,270}), "лист":("sheet", range(65)), "поля":("margin",range(36))}
    for line in text.strip().splitlines():
        command, _, value = line.partition(" ")
        value = value.strip()
        if command in enums and value in enums[command][1]:
            values[enums[command][0]] = value
        elif command in integers and value.isascii() and value.isdecimal() and len(value) <= 3 and int(value) in integers[command][1]:
            values[integers[command][0]] = int(value)
        elif command == "страницы" and 0 < len(value) <= 160 and re.fullmatch(r"[0-9,\- ]+", value):
            values["pages"] = value
        elif command == "диапазон" and re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]{0,4}:[A-Za-z]{1,3}[1-9][0-9]{0,4}", value):
            values["range"] = value.upper()
        elif command == "размер" and re.fullmatch(r"[0-9]{2,4}[xх×][0-9]{2,4}", value):
            width, height = map(int, re.split("[xх×]", value))
            if not (16 <= width <= 4096 and 16 <= height <= 4096):
                raise ValueError
            values.update(width=width, height=height)
        elif command == "кодировка" and value in {"utf8","1251"}:
            values["encoding"] = "cp1251" if value == "1251" else "utf-8-sig"
        elif command == "вписать" and value in {"да","нет"}:
            values["fit"] = value == "да"
        else:
            raise ValueError
    return values


def register(dp):
    slot = asyncio.Semaphore(1)
    cached_retry = None
    cache_timer = None
    seen_albums = OrderedDict()

    def discard_old_albums():
        while seen_albums and (next(iter(seen_albums.values())) <= monotonic() or len(seen_albums) > 256):
            seen_albums.popitem(last=False)

    def seen_album(uid, album):
        discard_old_albums()
        return album and (uid, album) in seen_albums

    def remember_album(uid, album):
        key = (uid, album)
        seen_albums[key] = monotonic() + 60
        seen_albums.move_to_end(key)
        discard_old_albums()

    def discard_retry(nonce=None):
        nonlocal cached_retry, cache_timer
        if cached_retry and (nonce is None or cached_retry[0] == nonce):
            cached_retry = None
            cache_timer.cancel()
            cache_timer = None

    def retain_retry(nonce, files):
        nonlocal cached_retry, cache_timer
        discard_retry()
        cached_retry = nonce, files
        cache_timer = asyncio.get_running_loop().call_later(60, discard_retry, nonce)

    def button(data, title, what):
        return title, f"dc:{data['nonce']}:{what}"

    def menu(data, guard):
        buttons = []
        files = data["files"]
        if files:
            buttons.extend((button(data, "Проверить формат и выбрать действие", "inspect"),
                            button(data, "Порядок страниц", "arrange")))
        return keyboard(*buttons, button(data, "Отмена", "cancel"), ("Главное меню", "menu:main"))

    def presets(data):
        op = data.get("operation")
        keys = []
        if op in {"photo_pdf", "txt_pdf"}:
            keys += ["paper", "orientation"]
        if op == "office_pdf" and data["kinds"] == ["xlsx"]:
            keys.append("orientation")
        if op == "pdf_rotate":
            keys.append("rotation")
        if op and (op.startswith("image_") or op in {"photo_pdf", "pdf_compress", "pdf_jpg"}):
            keys.append("quality")
        if op and op.startswith("ocr_"):
            keys.append("lang")
        if op in {"txt_pdf", "txt_word", "csv_excel"}:
            keys.append("encoding")
        for key in keys:
            for value, label in PRESETS[key].items():
                if key != "lang" or set(value.split("+")) <= set(data["caps"].get("languages", [])):
                    yield f"set.{key}.{value}", label

    async def open_session(message, state, guard, files=(), direct=False):
        data = {"nonce": token_hex(6), "at": monotonic(), "files": list(files)}
        if files and files[0].get("album"):
            data["album_until"] = monotonic() + ALBUM_QUIET_SECONDS
            remember_album(message.from_user.id, files[0]["album"])
        await state.set_state(DocumentFlow.collect)
        await state.set_data(data)
        if direct:
            entries = [button(data, "Работа с файлами", "inspect")]
            hint = data["files"][0]["hint"]
            if guard.features.offers(hint):
                entries.append(button(data, "Складская обработка", "warehouse"))
            await message.answer("Выбери, что сделать с файлом.", reply_markup=keyboard(
                *entries, button(data, "Отмена", "cancel"), ("Главное меню", "menu:main")))
        else:
            await message.answer(TITLE, reply_markup=menu(data, guard))

    @dp.callback_query(F.data == "dc:open")
    async def open_center(query, state, guard):
        if not isinstance(query.message, Message):
            await query.answer()
            return
        if not guard.features.documents or guard.busy(query.from_user.id):
            await query.answer("Раздел недоступен или выполняется операция.")
            return
        uid = query.from_user.id
        guard.service(uid, lambda: open_session(query.message, state, guard))
        await query.answer()

    @dp.message(StateFilter(None), F.document)
    async def direct_document(message, state, guard):
        if not guard.features.documents:
            raise SkipHandler
        uid = message.from_user.id
        if seen_album(uid, message.media_group_id):
            return
        if not guard.busy(uid):
            guard.service(uid, lambda: open_session(message, state, guard, [source(message)], direct=True))

    @dp.message(StateFilter(DocumentFlow.collect, DocumentFlow.options), F.photo | F.document)
    async def add_file(message, state, guard):
        uid = message.from_user.id
        if not guard.features.documents:
            return
        data = await state.get_data()
        if not data.get("nonce"):
            return
        album = message.media_group_id
        if seen_album(uid, album) and not any(item.get("album") == album for item in data["files"]):
            return
        if guard.heavy.ticket(uid):
            if message.media_group_id and data["files"] and data["files"][-1].get("album") == message.media_group_id:
                guard.service(uid, lambda: message.answer(
                    "Часть альбома пришла после начала обработки. Проверь список страниц перед использованием результата."),
                    essential=True)
            return
        try:
            limits = load_limits()
        except (ValueError, OSError):
            guard.service(uid, lambda: message.answer("Настройки обработки файлов недоступны."))
            return
        item = source(message)
        files = [*data["files"], item]
        if len(files) > limits.images or sum(row["size"] for row in files) > limits.input_mib * MIB:
            guard.service(uid, lambda: message.answer("Лимит количества или общего размера файлов."))
            return
        if message.media_group_id:
            # Сортируются только последние части одного альбома, ручной порядок остальных страниц сохраняется.
            indices = [i for i, row in enumerate(files) if row.get("album") == message.media_group_id]
            for index, row in zip(indices, sorted((files[i] for i in indices), key=lambda it: it["msg"])):
                files[index] = row
        new = {"nonce": token_hex(6), "at": data["at"], "files": files}
        # Для частей одного альбома предыдущая кнопка проверки должна сохранять актуальность.
        if message.media_group_id and data["files"] and data["files"][-1].get("album") == message.media_group_id:
            new["nonce"] = data["nonce"]
        if message.media_group_id:
            new["album_until"] = monotonic() + ALBUM_QUIET_SECONDS
            remember_album(uid, message.media_group_id)
        await state.set_state(DocumentFlow.collect)
        await state.set_data(new)
        guard.service(uid, lambda: message.answer(
            f"Файлов в подборке: {len(files)}. Добавь ещё или выбери действие.",
            reply_markup=menu(new, guard)), essential=bool(message.media_group_id))

    @dp.message(StateFilter(DocumentFlow.collect, DocumentFlow.options), F.text & ~F.text.startswith("/"))
    async def update(message, state, guard):
        uid = message.from_user.id
        if guard.busy(uid) or not guard.features.documents:
            return
        data = await state.get_data()
        if not data.get("nonce"):
            return
        try:
            if message.text.startswith(("порядок ", "удалить ")):
                change, numbers = message.text.split(" ", 1)
                if len(numbers) > 70 or not re.fullmatch(r"[0-9, ]+", numbers):
                    raise ValueError
                indices = [int(n) - 1 for n in re.split("[, ]+", numbers.strip())]
                files = data["files"]
                if len(indices) != len(set(indices)) or not set(indices) <= set(range(len(files))):
                    raise ValueError
                if change == "порядок" and len(indices) == len(files):
                    files = [files[i] for i in indices]
                elif change == "удалить":
                    files = [entry for i, entry in enumerate(files) if i not in indices]
                else:
                    raise ValueError
                data = {"nonce": token_hex(6), "at":data["at"], "files": files}
                await state.set_state(DocumentFlow.collect)
                await state.set_data(data)
                guard.service(uid, lambda: message.answer(f"Файлов в подборке: {len(files)}.", reply_markup=menu(data, guard)))
                return
            if "operation" not in data:
                raise ValueError
            opts = parse_options(message.text, data.get("opts", {}))
            data.update(opts=opts, nonce=token_hex(6))
            await state.set_data(data)
            guard.service(uid, lambda: confirm_screen(message, data))
        except ValueError:
            guard.service(uid, lambda: message.answer("Проверь номера, диапазоны и параметры.", reply_markup=keyboard(
                button(data, "Подсказка", "help"), button(data, "Отмена", "cancel"))))

    async def confirm_screen(message, data):
        op = OPERATIONS[data["operation"]]
        lines = [op.name, f"Файлов: {len(data['files'])}."]
        if op.notice:
            lines.append(op.notice)
        if data.get("opts"):
            lines.append("Параметры обновлены.")
        if data["operation"] == "pdf_compress":
            lines.append("В режимах balanced и small PDF становится растровым, без исходного текстового слоя.")
        if data["operation"] == "photo_pdf":
            quality = data.get("opts", {}).get("quality", "balanced")
            lines.append(f"Режим: {MODE_NAMES[quality]}.")
            if quality == "small":
                lines.append("Фото уменьшаются до 1600 px по длинной стороне и сжимаются с потерями.")
        lines.append("Подтверди обработку или открой параметры.")
        await message.answer("\n".join(lines), reply_markup=keyboard(
            button(data, "Подтвердить", "run"), button(data, "Параметры", "help"),
            button(data, "Список операций", "actions"), button(data, "Отмена", "cancel")))

    async def show_actions(message, data, guard):
        rows = [(op.name, f"dc:{data['nonce']}:op.{name}")
                for name, op in choices(guard.features, data["kinds"], data["caps"],
                                        safe_reads_only=data.get("safe_reads_only", False))]
        summary = ", ".join(kind.upper() for kind in data["kinds"])
        excerpt = f"Подтверждённый формат: {summary}.\n" + (
            "Выбери действие." if rows else "Подходящих операций нет. Проверь настройки и доступность движков.")
        if data["caps"].get("languages"):
            excerpt += "\nЯзыки OCR: " + ", ".join(data["caps"]["languages"]) + "."
        if data.get("safe_reads_only"):
            excerpt += "\n" + PDF_LINK_NOTICE
        await message.answer(excerpt, reply_markup=keyboard(
            *rows, button(data, "Добавить ещё / состав", "arrange"), button(data, "Отмена", "cancel")))

    async def warehouse(message, state, guard, data):
        from warehouse_bot import Data
        item = data["files"][0]
        kind = item["hint"]
        actions = guard.features.offers(kind)
        if not actions or len(data["files"]) != 1:
            await message.answer("Для складской обработки пришли один XLSX, DOCX или TXT.")
            return
        nonce = token_hex(6)
        await state.set_state(Data.offer)
        await state.set_data({"source":{"kind":kind,"id":item["id"],"opts":{}}, "nonce":nonce, "at":monotonic()})
        await message.answer("Выбери складскую операцию.", reply_markup=keyboard(
            *((label, f"offer:{nonce}:{mode}") for label, mode in actions),
            ("Отмена", f"offer:{nonce}:cancel")))

    @dp.callback_query(F.data.startswith("dc:"))
    async def action(query, state, guard, repo):
        if not isinstance(query.message, Message):
            await query.answer()
            return
        parts = query.data.split(":")
        uid, message = query.from_user.id, query.message
        data = await state.get_data()
        if (len(parts) != 3 or parts[1] != data.get("nonce") or
                await state.get_state() not in {DocumentFlow.collect.state, DocumentFlow.options.state}):
            await query.answer("Эта кнопка устарела.")
            return
        command = parts[2]
        if command == "cancel":
            discard_retry(parts[1])
            await guard.cancel_operation(uid, state)
            await query.answer("Операция отменена.")
            return
        if not guard.features.documents or guard.busy(uid):
            await query.answer("Раздел недоступен или выполняется операция.")
            return

        if command == "retry_small" and data.get("retry_photo_pdf") and data.get("operation") == "photo_pdf":
            data = {**data, "opts": {**data.get("opts", {}), "quality": "small"}}
            await start_job(query, state, guard, repo, data, "retry_small")
            return
        if command in {"inspect", "run"}:
            await start_job(query, state, guard, repo, data, command)
            return
        if command.startswith("op.") and data.get("kinds"):
            operation = command[3:]
            if operation not in dict(choices(guard.features, data["kinds"], data["caps"],
                                             safe_reads_only=data.get("safe_reads_only", False))):
                await query.answer("Действие недоступно.")
                return
            locale = "+".join(data["caps"].get("languages", []))
            settings = {"lang": locale} if operation.startswith("ocr_") else {}
            data.update(operation=operation, opts=settings, nonce=token_hex(6))
            await state.set_data(data)
            guard.service(uid, lambda: confirm_screen(message, data))
        elif command == "arrange":
            known = data.get("kinds", [])
            listed = ", ".join(str(i + 1) + (f" · {known[i].upper()}" if i < len(known) else "")
                               for i in range(len(data["files"])))
            guard.service(uid, lambda: message.answer(
                f"Состав и порядок файлов: {listed}.\nПришли «порядок 2,1» или «удалить 2». "
                "Для добавления пришли следующий файл.", reply_markup=menu(data, guard)))
        elif command in dict(presets(data)):
            _, key, value = command.split(".", 2)
            data["opts"][key] = int(value) if key == "rotation" else value
            data["nonce"] = token_hex(6)
            await state.set_data(data)
            guard.service(uid, lambda: confirm_screen(message, data))
        elif command == "help":
            guard.service(uid, lambda: message.answer(SETTING_HELP, reply_markup=keyboard(
                *(button(data, label, name) for name, label in presets(data)),
                button(data, "К подтверждению", "confirm"), button(data, "Отмена", "cancel"))))
        elif command == "confirm" and data.get("operation"):
            guard.service(uid, lambda: confirm_screen(message, data))
        elif command == "actions" and data.get("kinds"):
            guard.service(uid, lambda: show_actions(message, data, guard))
        elif command == "warehouse":
            guard.service(uid, lambda: warehouse(message, state, guard, data))
        await query.answer()

    async def start_job(query, state, guard, repo, data, command):
        uid, message = query.from_user.id, query.message
        if not data.get("files"):
            await query.answer("Добавь файл.")
            return
        if data.get("album_until", 0) > monotonic():
            await query.answer("Получаю альбом. Подожди, пока в подборке появятся все страницы.", show_alert=True)
            return
        op = "inspect" if command == "inspect" else data.get("operation")
        if op != "inspect" and (
                not data.get("kinds") or op not in dict(choices(guard.features, data["kinds"], data["caps"],
                                                               safe_reads_only=data.get("safe_reads_only", False)))):
            await query.answer("Действие недоступно.")
            return
        required = {"pdf_extract":"pages", "pdf_remove":"pages", "pdf_order":"pages",
                    "pdf_rotate":"rotation", "image_resize":"width"}
        if op in required and required[op] not in data.get("opts", {}):
            await query.answer("Сначала укажи параметры операции.", show_alert=True)
            return
        current = guard.state(uid)
        if slot.locked() or not current or guard.remaining(current, "heavy"):
            await query.answer("Document Center занят. Попробуй позже.")
            return
        nonce = data["nonce"]
        files = []

        def permitted(features):
            return features.documents and (op == "inspect" or features.enabled(OPERATIONS[op].flag))

        async def check():
            if (not repo.allowed(uid) or not permitted(guard.features) or
                    (await state.get_data()).get("nonce") != nonce):
                raise asyncio.CancelledError

        def expired():
            queued = guard.feature_jobs.get(uid)
            if queued and not guard.heavy.ticket(uid):
                guard.feature_jobs.pop(uid, None)
            guard.service(uid, notify_expired, essential=True)

        async def notify_expired():
            await check()
            label = "Повторить с меньшим размером" if command == "retry_small" else "Повторить"
            await message.answer("Файл не начал обрабатываться до истечения срока ожидания. Можно повторить.",
                                 reply_markup=keyboard(button(data, label, command), button(data, "Отмена", "cancel")))

        async def transfer(limits):
            await check()
            maximum = limits.input_mib * MIB
            if op == "photo_pdf" and cached_retry and cached_retry[0] == nonce:
                files.extend(cached_retry[1])
                discard_retry(nonce)
            else:
                for row in data["files"]:
                    with Download(maximum) as target:
                        await message.bot.download(row["id"], destination=target, timeout=12)
                        buffer = target.getvalue()
                    maximum -= len(buffer)
                    files.append(buffer)
                    await check()
            return await exchange({"op":op, "limits":asdict(limits), "options":data.get("opts", {}),
                                   "hints":[file["hint"] for file in data["files"]]}, files, limits.timeout + 1)

        async def run():
            alive = False
            try:
                async with slot:
                    limits = load_limits()
                    reply = await asyncio.wait_for(transfer(limits), limits.timeout + 12)
                await check()
                if reply.get("code") == "output_limit" and op == "photo_pdf" and data.get("opts", {}).get("quality") != "small":
                    retain_retry(nonce, files)
                    await state.update_data(retry_photo_pdf=True)
                    await message.answer(f"Размер PDF превышает лимит {limits.output_mib} МиБ. "
                                         "Можно повторить с уменьшением до 1600 px и сжатием с потерями.",
                                         reply_markup=keyboard(button(data, "Повторить с меньшим размером", "retry_small"),
                                                               button(data, "Отмена", "cancel")))
                    alive = True
                    return
                if "error" in reply:
                    raise ValueError(reply["error"])
                if op == "inspect":
                    restriction = next((item["restriction"] for item in reply["files"] if item.get("restriction")), None)
                    if restriction:
                        await message.answer(restriction, reply_markup=menu(data, guard))
                        alive = True
                        return
                    data["kinds"] = [item["kind"] for item in reply["files"]]
                    data["safe_reads_only"] = any(item.get("safe_reads_only") for item in reply["files"])
                    data["caps"] = reply["capabilities"]
                    await state.set_state(DocumentFlow.options)
                    await state.set_data(data)
                    await show_actions(message, data, guard)
                    alive = True
                    return
                fmt = reply["format"]
                if fmt not in FORMATS:
                    raise ValueError
                content = b64decode(reply["content"], validate=True)
                if not 0 < len(content) <= limits.output_mib * MIB:
                    raise ValueError(f"Размер результата превышает лимит {limits.output_mib} МиБ." if content else "Получен пустой результат.")
                before, after = reply["input"], len(content)
                status = ("Файл стал больше." if after > before else
                          "Размер уменьшился." if after < before else "Размер не изменился.")
                caption = (f"{before / 1024:.1f} → {after / 1024:.1f} КиБ "
                           f"({(after-before)*100/before:+.1f}%). {status}\n"
                           f"Страниц: {reply.get('pages') or '—'}. Режим: {MODE_NAMES[reply['quality']]}.")
                if op.startswith("ocr_"):
                    caption += "\nOCR может ошибаться. Проверь по оригиналу."
                await check()
                permission = send_permission.set(lambda: permitted(guard.features))
                try:
                    await message.answer_document(BufferedInputFile(content, filename="Cugam-result." + fmt), caption=caption)
                finally:
                    send_permission.reset(permission)
            except (ValueError, KeyError, TypeError, OSError, asyncio.TimeoutError, TelegramAPIError) as error:
                await check()
                if isinstance(error, TelegramAPIError):
                    text = "Telegram не подтвердил операцию. Проверь чат перед повтором."
                elif isinstance(error, asyncio.TimeoutError):
                    text = "Истёк срок обработки."
                else:
                    text = "Не удалось обработать файл. Проверь формат, размер и доступность движка."
                    if isinstance(error, ValueError) and error.args and len(str(error)) <= 180 and reply_error(error):
                        text = str(error)
                try:
                    await message.answer(text)
                except TelegramAPIError:
                    pass
            finally:
                if not alive and (await state.get_data()).get("nonce") == nonce:
                    discard_retry(nonce)
                    await state.clear()

        if guard.submit_feature(uid, run, permitted, long=True, expires=asyncio.get_running_loop().time() + DOCUMENT_QUEUE_TIMEOUT,
                                on_expire=expired):
            guard.limit(current, "heavy", 1 if op == "inspect" else guard.settings.clean_cooldown)
            await query.answer("Проверяю формат." if op == "inspect" else "Обработка поставлена в очередь.")
        else:
            await query.answer("Очередь занята.")


class Download(BytesIO):
    def __init__(self, remaining):
        super().__init__()
        self.remaining = remaining

    def write(self, value):
        if self.tell()+len(value) > self.remaining:
            raise ValueError("Превышен общий размер файлов.")
        return super().write(value)


def reply_error(error):
    return all(char.isprintable() for char in str(error)) and any("А" <= char <= "я" for char in str(error))
