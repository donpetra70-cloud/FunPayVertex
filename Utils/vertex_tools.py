from __future__ import annotations
import logging
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from vertex import Vertex

from FunPayAPI.common.enums import OrderStatuses
import FunPayAPI.types

from datetime import datetime, timedelta, timezone
import Utils.exceptions
import itertools
import time
import psutil
import json
import sys
import os
import re
from gspread import Spreadsheet, Worksheet


PHOTO_RE = re.compile(r'\$photo=[\d]+')
ENTITY_RE = re.compile(r"\$photo=\d+|\$new|(\$sleep=(\d+\.\d+|\d+))")


logger = logging.getLogger("handlers")

# FunPay и покупатели — по московскому времени. Считаем «сейчас» в UTC+3, чтобы $time/$date
# в сообщениях были верными независимо от часов сервера (напр. сервер в Германии).
MOSCOW_TZ = timezone(timedelta(hours=3))


def moscow_now() -> datetime:
    """Текущее московское время (UTC+3) как naive datetime."""
    return datetime.now(MOSCOW_TZ).replace(tzinfo=None)


def count_products(path: str) -> int:
    """
    Считает кол-во товара в указанном файле.

    :param path: путь до файла с товарами.

    :return: кол-во товара в указанном файле.
    """
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8") as f:
        products = f.read()
    products = products.split("\n")
    products = list(itertools.filterfalse(lambda el: not el, products))
    return len(products)


def cache_blacklist(blacklist: list[str]) -> None:
    """
    Кэширует черный список.

    :param blacklist: черный список.
    """
    if not os.path.exists("storage/cache"):
        os.makedirs("storage/cache")

    with open("storage/cache/blacklist.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(blacklist, indent=4))


def load_blacklist() -> list[str]:
    """
    Загружает черный список.

    :return: черный список.
    """
    if not os.path.exists("storage/cache/blacklist.json"):
        return []

    with open("storage/cache/blacklist.json", "r", encoding="utf-8") as f:
        blacklist = f.read()

        try:
            blacklist = json.loads(blacklist)
        except json.decoder.JSONDecodeError:
            return []
        return blacklist


#def cache_disabled_plugins(disabled_plugins: list[str]) -> None:
#    """
#    Кэширует UUID отключенных плагинов.
#
#    :param disabled_plugins: список UUID отключенных плагинов.
#    """
#    if not os.path.exists("storage/cache"):
#        os.makedirs("storage/cache")
#
#    with open("storage/cache/disabled_plugins.json", "w", encoding="utf-8") as f:
#        f.write(json.dumps(disabled_plugins))


#def load_disabled_plugins() -> list[str]:
#    """
#    Загружает список UUID отключенных плагинов из кэша.
#
#    :return: список UUID отключенных плагинов.
#    """
#    if not os.path.exists("storage/cache/disabled_plugins.json"):
#        return []
#
#    with open("storage/cache/disabled_plugins.json", "r", encoding="utf-8") as f:
#        try:
#            return json.loads(f.read())
#        except json.decoder.JSONDecodeError:
#            return []


def cache_old_users(old_users: list[int]):
    """
    Сохраняет в кэш список пользователей, которые уже писали на аккаунт.
    """
    if not os.path.exists("storage/cache"):
        os.makedirs("storage/cache")
    with open(f"storage/cache/old_users.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(old_users, ensure_ascii=False))


def load_old_users() -> list[int]:
    """
    Загружает из кэша список пользователей, которые уже писали на аккаунт.

    :return: список ID чатов.
    """
    if not os.path.exists(f"storage/cache/old_users.json"):
        return []
    with open(f"storage/cache/old_users.json", "r", encoding="utf-8") as f:
        users = f.read()
    return json.loads(users)


def create_greeting_text(vertex: Vertex):
    """
    Генерирует приветствие для вывода в консоль после загрузки данных о пользователе.
    """
    account = vertex.account
    balance = vertex.balance
    current_time = datetime.now()
    if current_time.hour < 4:
        greetings = "Какая прекрасная ночь"
    elif current_time.hour < 12:
        greetings = "Доброе утро"
    elif current_time.hour < 17:
        greetings = "Добрый день"
    else:
        greetings = "Добрый вечер"

    lines = [
        f"* {greetings}, $CYAN{account.username}.",
        f"* Ваш ID: $YELLOW{account.id}.",
        f"* Ваш текущий баланс: $CYAN{balance.total_rub} RUB $RESET| $MAGENTA{balance.total_usd} USD $RESET| $YELLOW{balance.total_eur} EUR",
        f"* Текущие незавершенные сделки: $YELLOW{account.active_sales}.",
        f"* Удачной торговли!"
    ]

    length = 60
    greetings_text = f"\n{'-'*length}\n"
    for line in lines:
        greetings_text += line + " "*(length - len(line.replace("$CYAN", "").replace("$YELLOW", "").replace("$MAGENTA", "").replace("$RESET", "")) - 1) + "$RESET*\n"
    greetings_text += f"{'-'*length}\n"
    return greetings_text


def time_to_str(time_: int):
    """
    Конвертирует число в строку формата "Хд Хч Хмин Хсек"

    :param time_: число для конвертации.

    :return: строку-время.
    """
    days = time_ // 86400
    hours = (time_ - days * 86400) // 3600
    minutes = (time_ - days * 86400 - hours * 3600) // 60
    seconds = time_ - days * 86400 - hours * 3600 - minutes * 60

    if not any([days, hours, minutes, seconds]):
        return "0 сек"
    time_str = ""
    if days:
        time_str += f"{days}д"
    if hours:
        time_str += f" {hours}ч"
    if minutes:
        time_str += f" {minutes}мин"
    if seconds:
        time_str += f" {seconds}сек"
    return time_str.strip()


def get_month_name(month_number: int) -> str:
    """
    Возвращает название месяца в родительном падеже.

    :param month_number: номер месяца.

    :return: название месяца в родительном падеже.
    """
    months = [
        "Января", "Февраля", "Марта",
        "Апреля", "Мая", "Июня",
        "Июля", "Августа", "Сентября",
        "Октября", "Ноября", "Декабря"
    ]
    if month_number > len(months):
        return months[0]
    return months[month_number-1]


def get_products(path: str, amount: int = 1) -> list[list[str] | int] | None:
    """
    Берет из товарного файла товар/-ы, удаляет их из товарного файла.

    :param path: путь до файла с товарами.
    :param amount: кол-во товара.

    :return: [[Товар/-ы], оставшееся кол-во товара]
    """
    with open(path, "r", encoding="utf-8") as f:
        products = f.read()

    products = products.split("\n")

    # Убираем пустые элементы
    products = list(itertools.filterfalse(lambda el: not el, products))

    if not products:
        raise Utils.exceptions.NoProductsError(path)

    elif len(products) < amount:
        raise Utils.exceptions.NotEnoughProductsError(path, len(products), amount)

    got_products = products[:amount]
    save_products = products[amount:]
    amount = len(save_products)

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(save_products))

    return [got_products, amount]


def add_products(path: str, products: list[str], at_zero_position=False):
    """
    Добавляет товары в файл с товарами.

    :param path: путь до файла с товарами.
    :param products: товары.
    :param at_zero_position: добавить товары в начало товарного файла.
    """
    if not at_zero_position:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n"+"\n".join(products))
    else:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(products) + "\n" + text)


def format_msg_text(text: str, obj: FunPayAPI.types.Message | FunPayAPI.types.ChatShortcut) -> str:
    """
    Форматирует текст, подставляя значения переменных, доступных для MessageEvent.

    :param text: текст для форматирования.
    :param obj: экземпляр types.Message или types.ChatShortcut.

    :return: форматированый текст.
    """
    date_obj = moscow_now()   # московское время для $time/$date в сообщениях покупателю
    month_name = get_month_name(date_obj.month)
    date = date_obj.strftime("%d.%m.%Y")
    str_date = f"{date_obj.day} {month_name}"
    str_full_date = str_date + f" {date_obj.year} года"

    time_ = date_obj.strftime("%H:%M")
    time_full = date_obj.strftime("%H:%M:%S")

    username = obj.author if isinstance(obj, FunPayAPI.types.Message) else obj.name
    chat_id = str(obj.chat_id) if isinstance(obj, FunPayAPI.types.Message) else str(obj.id)

    variables = {
        "$full_date_text": str_full_date,
        "$date_text": str_date,
        "$date": date,
        "$time": time_,
        "$full_time": time_full,
        "$username": username,
        "$message_text": str(obj),
        "$chat_id": chat_id
    }

    for var in variables:
        text = text.replace(var, variables[var])
    return text


def format_order_text(text: str, order: FunPayAPI.types.OrderShortcut | FunPayAPI.types.Order) -> str:
    """
    Форматирует текст, подставляя значения переменных, доступных для Order.

    :param text: текст для форматирования.
    :param order: экземпляр Order.

    :return: форматированый текст.
    """
    date_obj = moscow_now()   # московское время для $time/$date в сообщениях покупателю
    month_name = get_month_name(date_obj.month)
    date = date_obj.strftime("%d.%m.%Y")
    str_date = f"{date_obj.day} {month_name}"
    str_full_date = str_date + f" {date_obj.year} года"

    time_ = date_obj.strftime("%H:%M")
    time_full = date_obj.strftime("%H:%M:%S")

    variables = {
        "$full_date_text": str_full_date,
        "$date_text": str_date,
        "$date": date,
        "$time": time_,
        "$full_time": time_full,
        "$username": order.buyer_username,
        "$order_desc": order.description if isinstance(order, FunPayAPI.types.OrderShortcut) else order.short_description if order.short_description else "",
        "$order_title": order.description if isinstance(order, FunPayAPI.types.OrderShortcut) else order.short_description if order.short_description else "",
        "$order_id": order.id
    }

    for var in variables:
        text = text.replace(var, variables[var])
    return text


def restart_program():
    """
    Полный перезапуск FPV.
    """
    python = sys.executable
    os.execl(python, python, *sys.argv)
    try:
        process = psutil.Process()
        for handler in process.open_files():
            os.close(handler.fd)
        for handler in process.connections():
            os.close(handler.fd)
    except:
        pass


def shut_down():
    """
    Полное отключение FPV.
    """
    try:
        process = psutil.Process()
        process.terminate()
    except:
        pass


# Кэш валидированного листа по id(spreadsheet). get_worksheet(0) и чтение шапки — это
# сетевые READ-запросы; раньше они выполнялись на КАЖДУЮ запись заказа и быстро упирались
# в квоту Google Sheets ("Read requests per minute per user"). Объект таблицы живёт весь
# сеанс, так что id() стабилен.
_WORKSHEET_CACHE: dict = {}


def get_worksheet(spreadsheet: Spreadsheet) -> Worksheet:
    if not spreadsheet:
        return None

    cached = _WORKSHEET_CACHE.get(id(spreadsheet))
    if cached is not None:
        return cached

    columns = [
        "ID Заказа",
        "Товар",
        "ID Лота",
        "Сумма",
        "Количество",
        "Статус",
        "Дата",
        "Время"
    ]

    worksheet = spreadsheet.get_worksheet(0)
    first_row = worksheet.get("A1:H1")

    if first_row and first_row[0] == columns:
        _WORKSHEET_CACHE[id(spreadsheet)] = worksheet
        return worksheet

    worksheet.clear()
    worksheet.update(range_name="A1:H1", values=[columns])

    sheet_id = worksheet._properties["sheetId"]

    col_widths = [260, 380, 260, 120, 220, 110, 100]
    width_requests = []
    for idx, px in enumerate(col_widths):
        width_requests.append({
            "updateDimensionProperties": {
                "range": {
                    "sheetId": sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": idx,
                    "endIndex": idx + 1
                },
                "properties": { "pixelSize": px },
                "fields": "pixelSize"
            }
        })

    header_request = {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 0,
                "endRowIndex": 1,
                "startColumnIndex": 0,
                "endColumnIndex": 8
            },
            "cell": {
                "userEnteredFormat": {
                    "backgroundColor": { "red": 0.2, "green": 0.2, "blue": 0.2 },
                    "horizontalAlignment": "CENTER",
                    "verticalAlignment": "MIDDLE",
                    "textFormat": {
                        "foregroundColor": { "red": 1.0, "green": 1.0, "blue": 1.0 },
                        "fontSize": 12,
                        "bold": True
                    }
                }
            },
            "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,verticalAlignment)"
        }
    }

    padding_request = {
        "repeatCell": {
            "range": { "sheetId": sheet_id },  # на весь лист
            "cell": {
                "userEnteredFormat": {
                    "padding": {
                        "top": 4, "bottom": 4, "left": 8, "right": 8
                    }
                }
            },
            "fields": "userEnteredFormat.padding"
        }
    }

    init_requests = [header_request, padding_request] + width_requests
    spreadsheet.batch_update({ "requests": init_requests })

    _WORKSHEET_CACHE[id(spreadsheet)] = worksheet
    return worksheet


def append_date_row(spreadsheet: Spreadsheet) -> None:
    if not spreadsheet:
        return

    try:
        ws = get_worksheet(spreadsheet)

        current_date = datetime.now().strftime("%d.%m.%Y")
        ws.append_row([current_date] * 7)

        last_row = len(ws.get_all_values())
        sheet_id = ws._properties["sheetId"]

        requests = [
            {
                "mergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": last_row - 1,
                        "endRowIndex": last_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": 6
                    },
                    "mergeType": "MERGE_ALL"
                }
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": last_row - 1,
                        "endRowIndex": last_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": 8
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 0.0, "green": 0.6, "blue": 0.2},
                            "horizontalAlignment": "CENTER",
                            "verticalAlignment": "MIDDLE",
                            "textFormat": {
                                "bold": True,
                                "fontSize": 12,
                                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}
                            }
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,verticalAlignment)"
                }
            },
            {
                "updateBorders": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": last_row - 1,
                        "endRowIndex": last_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": 6
                    },
                    "top":  {"style": "SOLID", "width": 1, "color": {"red": 0.0, "green": 0.4, "blue": 0.15}},
                    "bottom":{"style": "SOLID", "width": 1, "color": {"red": 0.0, "green": 0.4, "blue": 0.15}}
                }
            }
        ]

        spreadsheet.batch_update({"requests": requests})
        logger.info("Date row added to google sheet")
    except Exception as exc:
        logger.error("Error while appending date row: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)


def update_order_status(
    spreadsheet: Spreadsheet,
    order: FunPayAPI.types.OrderShortcut | FunPayAPI.types.Order,
) -> None:
    """
    Обновляет статус заказа в таблице и окрашивает строку:
    - зеленый, если заказ закрыт;
    - красный, если заказ возвращен;
    - белый (сброс), для остальных статусов.
    """
    if not spreadsheet:
        return

    try:
        worksheet = get_worksheet(spreadsheet)

        order_id_str = str(order.id)
        col_ids = worksheet.col_values(1)
        try:
            row_index = col_ids.index(order_id_str) + 1
        except ValueError:
            logger.warning("Order %s not found in sheet, cannot update status", order_id_str)
            return

        status_text = {
            OrderStatuses.PAID: "Оплачен",
            OrderStatuses.REFUNDED: "Возвращен",
            OrderStatuses.CLOSED: "Закрыт",
        }.get(order.status, "Неизвестно")

        worksheet.update_cell(row_index, 6, status_text)

        row_start = row_index - 1
        row_end = row_start + 1

        green_bg = {"red": 0.85, "green": 0.94, "blue": 0.84}
        red_bg = {"red": 0.98, "green": 0.80, "blue": 0.80}
        white_bg = {"red": 1.0, "green": 1.0, "blue": 1.0}

        if order.status == OrderStatuses.CLOSED:
            bg_color = green_bg
        elif order.status == OrderStatuses.REFUNDED:
            bg_color = red_bg
        else:
            bg_color = white_bg

        sheet_id = worksheet._properties["sheetId"]

        format_request = {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": row_start,
                    "endRowIndex": row_end,
                    "startColumnIndex": 0,
                    "endColumnIndex": 8,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": bg_color
                    }
                },
                "fields": "userEnteredFormat.backgroundColor",
            }
        }

        spreadsheet.batch_update({"requests": [format_request]})

    except Exception as exc:
        logger.error("Error while updating order status in google sheet: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)


def get_paid_orders(spreadsheet: Spreadsheet) -> list[str]:
    """
    Возвращает список order_id, у которых статус = 'Оплачен'
    из текущего рабочего листа.
    """
    if not spreadsheet:
        return []

    try:
        ws = get_worksheet(spreadsheet)

        ids = ws.col_values(1)
        statuses = ws.col_values(6)

        result = []

        for order_id, status in zip(ids[1:], statuses[1:]):
            if str(status).strip().lower() == "оплачен":
                result.append(str(order_id).strip())

        return result

    except Exception as exc:
        logger.error("Error reading paid orders: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)
        return []


PAID_CHECK_PAUSE = 2   # сек между заказами при сверке оплаченных


def check_paid_orders(v: Vertex) -> None:
    """
    Проверяет оплаченные заказы в таблице и закрывает их в FunPay.
    """
    logger.info("Checking paid orders in Google Sheets...")
    
    spreadsheet = getattr(v, "spreadsheet", None)
    if not spreadsheet:
        logger.warning("Google Spreadsheet не настроен, пропуск проверки оплаченных заказов.")
        return

    paid_orders = get_paid_orders(spreadsheet)
    for n, order_id in enumerate(paid_orders):
        if n:
            time.sleep(PAID_CHECK_PAUSE)   # фоновая сверка: не забирать лимит запросов FunPay у чатов
        try:
            order = v.account.get_order(order_id)
            if order.status != OrderStatuses.PAID:
                update_order_status(spreadsheet, order)
                logger.info(f"Order {order_id} status updated in sheet to {order.status.name}")
        except Exception as exc:
            logger.error(f"Error while closing order {order_id}: {exc}")
            logger.debug("TRACEBACK", exc_info=True)
    
    logger.info("Paid orders check completed.")


def _color_row_by_status(worksheet: Worksheet, spreadsheet: Spreadsheet, row_index: int, status_text: str | None) -> None:
    """Окрашивает строку заказа по русскому тексту статуса (зелёный/красный/белый)."""
    green_bg = {"red": 0.85, "green": 0.94, "blue": 0.84}
    red_bg = {"red": 0.98, "green": 0.80, "blue": 0.80}
    white_bg = {"red": 1.0, "green": 1.0, "blue": 1.0}
    s = (status_text or "").strip().lower()
    if s == "закрыт":
        bg = green_bg
    elif s == "возвращен":
        bg = red_bg
    else:
        bg = white_bg
    sheet_id = worksheet._properties["sheetId"]
    spreadsheet.batch_update({"requests": [{
        "repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": row_index - 1, "endRowIndex": row_index,
                      "startColumnIndex": 0, "endColumnIndex": 8},
            "cell": {"userEnteredFormat": {"backgroundColor": bg}},
            "fields": "userEnteredFormat.backgroundColor",
        }
    }]})


def upsert_order_row(spreadsheet: Spreadsheet, row: dict, worksheet: Worksheet = None,
                     col_ids: list = None) -> None:
    """
    Идемпотентно записывает заказ в таблицу:
    - если строки с таким ID заказа нет — добавляет новую (с ID лота и цветом по статусу);
    - если строка есть — обновляет статус и цвет, а при известном lot_id также «Товар»/«ID Лота»
      (самолечение реестра дозаполняет лот у старых заказов — иначе он не доезжал до таблицы).

    worksheet/col_ids можно передать заранее (при пакетной синхронизации), чтобы не читать
    лист и колонку A на КАЖДЫЙ заказ — иначе быстро упираемся в квоту Google Sheets.
    При добавлении строки переданный col_ids дополняется, чтобы индексы оставались верными.
    """
    if not spreadsheet:
        return
    if worksheet is None:
        worksheet = get_worksheet(spreadsheet)
    order_id_str = str(row.get("order_id"))
    if col_ids is None:
        col_ids = worksheet.col_values(1)

    try:
        row_index = col_ids.index(order_id_str) + 1
    except ValueError:
        row_index = None

    if row_index is None:
        row_values = [
            order_id_str,
            row.get("lot_title") or row.get("description") or "",
            row.get("lot_id"),
            row.get("unit_price"),
            row.get("amount") or 1,
            row.get("status") or "",
            row.get("order_date") or "",
            row.get("order_time") or "",
        ]
        worksheet.append_row(row_values)
        col_ids.append(order_id_str)  # держим локальный список актуальным для след. заказов пакета
        _color_row_by_status(worksheet, spreadsheet, len(col_ids), row.get("status"))
    else:
        # Статус + (при известном лоте) «Товар»/«ID Лота» одним batch-вызовом — бережём квоту Sheets.
        updates = []
        if row.get("lot_id") is not None:
            updates.append({"range": f"B{row_index}:C{row_index}",
                            "values": [[row.get("lot_title") or row.get("description") or "",
                                        row.get("lot_id")]]})
        updates.append({"range": f"F{row_index}", "values": [[row.get("status") or ""]]})
        worksheet.batch_update(updates)
        _color_row_by_status(worksheet, spreadsheet, row_index, row.get("status"))


def get_sheet_order_ids(spreadsheet: Spreadsheet) -> list[str]:
    """Возвращает список ID заказов, уже присутствующих в таблице (без строки заголовка)."""
    if not spreadsheet:
        return []
    worksheet = get_worksheet(spreadsheet)
    ids = worksheet.col_values(1)
    return [str(i).strip() for i in ids[1:] if str(i).strip()]


def is_spam(message_text: str) -> bool:
    SPAM_LIST = [
        "Приглашаем вас в наш закрытый Telegram 😎",
        "Мало кто знает, но на FunPay — самое выгодное пополнение Steam за рубли во всём интернете. Например, если вы тратите 1014 рублей, то на баланс Steam поступает 1000 рублей (речь о лучших предложениях). Расскажите об этом друзьям и знакомым при случае!"
    ]
    
    return message_text in SPAM_LIST