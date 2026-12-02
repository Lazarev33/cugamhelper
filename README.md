# Cugam Helper — Помощник 2 смены

Telegram-бот, REST API и веб-панель для склада. В [PR №3](https://github.com/Lazarev33/cugamhelper/pull/3) подготовлен кандидат **v3.2.3 — Reliability & Stabilization** поверх установленной v3.2.2. Стабильная ветка содержит v2.7.6. Приёмка кандидата зависит от инфраструктурного PR №1 и PR безопасности №2.

- [Руководство пользователя](docs/USER_GUIDE.md) — ШК, документы и диалоги Telegram.
- [Работа с файлами](docs/DOCUMENT_CENTER.md) — конвертация, PDF, OCR, системные компоненты и лимиты.
- [Администрирование](docs/ADMIN_GUIDE.md) — роли, диагностика и политика хранения.
- [Развёртывание](docs/DEPLOYMENT.md) — установка, systemd и HTTPS.
- [Цепочка поставки](docs/SUPPLY_CHAIN.md) — ZIP, ключи и обновления.
- [API v1](docs/API.md), [OpenAPI](docs/openapi.json), [интеграция Android](docs/ANDROID_INTEGRATION.md).
- [Модель угроз](docs/THREAT_MODEL.md), [конфиденциальность](docs/PRIVACY.md), [восстановление](docs/DISASTER_RECOVERY.md).
- [Матрица проверки v3.2.3](docs/RELIABILITY-3.2.3.md).

Для первой установки и миграции нужен доверенный ключ, полученный от владельца отдельно от ZIP. Тестовый подписанный пакет предназначен для лаборатории. Работа с документами происходит в оперативной памяти. Доставленные сообщения остаются у Telegram.
