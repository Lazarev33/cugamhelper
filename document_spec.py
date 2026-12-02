"""Операции и безопасные пределы Document Center. Импортируется и системным CLI."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path

SOCKET = "/run/cugam-convert.sock"
LIMITS_PATH = Path("/etc/tg-number-cleaner/document-limits.json")
IMAGE_KINDS = frozenset({"jpeg", "png", "webp", "tiff", "bmp"})
OFFICE_KINDS = frozenset({"docx", "xlsx", "pptx", "odt", "odp"})
KINDS = IMAGE_KINDS | OFFICE_KINDS | {"pdf", "txt", "csv"}
MAX_FRAME = 13 * 1024**2
MAX_RESPONSE = 12 * 1024**2

FEATURES = (
    ("doc_create_pdf", "Создание PDF"),
    ("doc_create_word", "Создание Word"),
    ("doc_office_pdf", "Office → PDF"),
    ("doc_pdf_pages", "Страницы PDF"),
    ("doc_pdf_merge", "Объединение PDF"),
    ("doc_pdf_split", "Разделение PDF"),
    ("doc_pdf_compress", "Сжатие PDF"),
    ("doc_images", "Преобразование изображений"),
    ("doc_ocr", "OCR"),
    ("doc_text", "Экспорт текста и таблиц"),
    ("doc_pdf_word", "PDF → редактируемый Word · эксперимент"),
)
DOC_KEYS = frozenset(key for key, _ in FEATURES)
DOC_DEFAULT_OFF = frozenset({"doc_pdf_word"})


@dataclass(frozen=True)
class Limits:
    input_mib: int = 6
    output_mib: int = 7
    pages: int = 18
    images: int = 8
    megapixels: int = 12
    total_megapixels: int = 26
    expanded_mib: int = 24
    timeout: int = 38
    profile_mib: int = 24
    ocr_pages: int = 4


HARD_MAX = Limits(8, 8, 32, 12, 16, 32, 32, 42, 32, 8)


def limits_from(value):
    maximum = asdict(HARD_MAX)
    if (type(value) is not dict or set(value) - maximum.keys() or any(
            type(n) is not int or not 1 <= n <= maximum[key] for key, n in value.items())):
        raise ValueError("Некорректные ограничения Document Center.")
    return Limits(**value)


def load_limits(path=LIMITS_PATH):
    try:
        with path.open("rb") as source:
            data = source.read(4097)
    except FileNotFoundError:
        return Limits()
    if len(data) > 4096:
        raise ValueError("Некорректные ограничения Document Center.")
    return limits_from(json.loads(data))


@dataclass(frozen=True)
class Operation:
    name: str
    flag: str
    kinds: frozenset[str]
    capability: str = ""
    multiple: bool = False
    notice: str = ""


PDF = frozenset({"pdf"})
TEXT_NOTICE = "Текстовый формат теряет оформление, изображения и формулы."
OCR_NOTICE = "OCR может перепутать символы и номера. Проверь текст по оригиналу."
SIGN_NOTICE = "Преобразование может сделать цифровую подпись PDF недействительной."


def operation(name, flag, kinds, capability="", multiple=False, notice=""):
    return Operation(name, "doc_" + flag, frozenset(kinds), capability, multiple, notice)


OPERATIONS = {
    "photo_pdf": operation("Создать PDF", "create_pdf", IMAGE_KINDS, multiple=True,
                           notice="Если встроенный цветовой профиль меняет цвета, изображение преобразуется в sRGB."
                                  " Режим «Баланс» при этом перекодирует JPEG."),
    "photo_word": operation("Создать Word с изображениями", "create_word", IMAGE_KINDS, multiple=True),
    "txt_pdf": operation("Создать PDF", "create_pdf", {"txt", "csv"}, "font"),
    "txt_word": operation("Создать Word", "create_word", {"txt", "csv"}),
    "office_pdf": operation("Конвертировать в PDF", "office_pdf", OFFICE_KINDS, "office",
                            notice="Без исходных шрифтов разметка может отличаться."),
    "slides_png": operation("Экспортировать слайды PNG", "office_pdf", {"pptx", "odp"}, "office",
                            notice="В PNG остаются статические слайды."),
    "office_text": operation("Извлечь текст TXT", "text", {"docx", "xlsx"}, notice=TEXT_NOTICE +
                             " В Word извлекаются абзацы, таблицы и колонтитулы; текст в рисунках и полях не гарантируется."
                             " В Excel включаются и скрытые листы, если выбран экспорт всей книги."),
    "excel_csv": operation("Экспортировать в CSV", "text", {"xlsx"}, notice=TEXT_NOTICE),
    "csv_excel": operation("Создать Excel", "text", {"csv", "txt"}),
    "pdf_text": operation("Извлечь текст TXT", "text", PDF, notice=TEXT_NOTICE),
    "pdf_word": operation("В Word · только текст", "pdf_word", PDF,
                          notice="Эксперимент: текст без восстановления исходной разметки."),
    "pdf_merge": operation("Объединить PDF", "pdf_merge", PDF, multiple=True, notice=SIGN_NOTICE),
    "pdf_split": operation("Разделить PDF по страницам", "pdf_split", PDF, notice=SIGN_NOTICE),
    "pdf_extract": operation("Извлечь страницы", "pdf_pages", PDF, notice=SIGN_NOTICE),
    "pdf_remove": operation("Удалить страницы", "pdf_pages", PDF, notice=SIGN_NOTICE),
    "pdf_order": operation("Изменить порядок страниц", "pdf_pages", PDF, notice=SIGN_NOTICE),
    "pdf_rotate": operation("Повернуть страницы", "pdf_pages", PDF, notice=SIGN_NOTICE),
    "pdf_png": operation("Экспортировать страницы PNG", "pdf_pages", PDF),
    "pdf_jpg": operation("Экспортировать страницы JPG", "pdf_pages", PDF),
    "pdf_compress": operation("Сжать PDF", "pdf_compress", PDF, notice=SIGN_NOTICE),
    "image_jpg": operation("Преобразовать в JPG", "images", IMAGE_KINDS),
    "image_png": operation("Преобразовать в PNG", "images", IMAGE_KINDS),
    "image_webp": operation("Преобразовать в WebP", "images", IMAGE_KINDS),
    "image_resize": operation("Изменить размер изображения", "images", IMAGE_KINDS,
                              notice="Формат сохраняется. Прозрачность PNG и WebP сохраняется."),
    "image_compress": operation("Сжать изображение", "images", IMAGE_KINDS),
    "ocr_txt": operation("Распознать текст в TXT", "ocr", IMAGE_KINDS | PDF, "ocr", notice=OCR_NOTICE),
    "ocr_word": operation("Распознать текст в Word", "ocr", IMAGE_KINDS | PDF, "ocr", notice=OCR_NOTICE),
    "ocr_pdf": operation("Создать PDF с поиском", "ocr", IMAGE_KINDS | PDF, "ocr", notice=OCR_NOTICE),
}

PDF_LINK_READS = frozenset({"pdf_text", "pdf_word", "pdf_png", "pdf_jpg", "ocr_txt", "ocr_word"})
PDF_LINK_NOTICE = "PDF содержит обычные HTTPS-ссылки. Доступно чтение и экспорт изображений без открытия ссылок."
