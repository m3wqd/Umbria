# ESP32-WROVER-E ↔ модули

Для скетча `umbria_rent_esp32_wrover_e.ino`. Обозначения ESP — **номера GPIO**,
а не позиции контактов на разъёме. GPIO16/17 для внешних модулей не используются:
они заняты PSRAM. Камера, LCD и microSD в этой конфигурации не подключены.

| ESP32-WROVER-E / источник | Модуль | Контакт модуля |
| --- | --- | --- |
| GPIO18 | RC522 | SCK |
| GPIO19 | RC522 | MISO |
| GPIO23 | RC522 | MOSI |
| GPIO21 | RC522 | SDA / SS |
| GPIO22 | RC522 | RST |
| 3V3 | RC522 | 3.3V |
| GND | RC522 | GND |
| Не подключать | RC522 | IRQ |
| GPIO26 | Реле замка | IN |
| Внешнее питание по номиналу релейного модуля | Реле замка | VCC |
| GND общий с ESP | Реле замка | GND |
| GPIO32 — RX ESP | DFPlayer Mini | TX |
| GPIO33 — TX ESP, через резистор 1 кОм | DFPlayer Mini | RX |
| Внешние стабилизированные 5 В | DFPlayer Mini | VCC |
| GND общий с ESP | DFPlayer Mini | GND |
| Динамик, первый провод | DFPlayer Mini | SPK1 |
| Динамик, второй провод | DFPlayer Mini | SPK2 |

GPIO26: **LOW — реле включено**, HIGH — выключено. Питание замка не подаётся
с GPIO. Контакты COM/NO/NC выбираются под электрическую схему вашего замка:
команда OPEN должна его разблокировать. Динамик подключается между SPK1 и
SPK2; эти выходы не подключаются к GPIO ESP32.

Сам модуль **ESP32-WROVER-E питается от 3.3 В**. Вход USB/5V/VIN на готовой
отладочной плате используется только согласно её схеме. Не подавайте 5 В
на вывод 3V3 или GPIO. У релейного модуля вход IN должен быть совместим
с логикой ESP32 3.3 В. Все сигнальные земли объединены.

На настоящем ESP-WROVER-KIT некоторые GPIO также идут к разъёмам камеры,
LCD и microSD; эту периферию нельзя одновременно использовать с данной
разводкой без проверки схемы и переназначения выводов.

Источники: [схема модуля WROVER-E](https://documentation.espressif.com/esp32-wrover-e_esp32-wrover-ie_datasheet_en.html),
[подключения ESP-WROVER-KIT](https://docs.espressif.com/projects/esp-dev-kits/en/latest/esp32/esp-wrover-kit/user_guide.html).
