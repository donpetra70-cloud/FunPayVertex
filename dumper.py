import configparser
import math
import re
from threading import Thread
import multiprocessing as mp
import time

from bs4 import BeautifulSoup
import FunPayAPI
import Utils.config_loader as cfg_loader
from first_setup import first_setup 
import tg_bot
from configparser import ConfigParser
from Utils.logger import LOGGER_CONFIG
from colorama import Fore, Style, Back
import logging.config
import colorama
import sys
import os
from vertex import Vertex
from Utils.db import Database
import Utils.exceptions as excs
from Utils import vertex_tools
from Utils import lot_cache
from cachetools import TTLCache


if getattr(sys, 'frozen', False):
    os.chdir(os.path.dirname(sys.executable))
else:
    os.chdir(os.path.dirname(__file__))

folders = ["configs", "logs"]
for i in folders:
    if not os.path.exists(i):
        os.makedirs(i)


colorama.init()


logging.config.dictConfig(LOGGER_CONFIG)
logging.raiseExceptions = False
logger = logging.getLogger("dumper")

# Момент старта процесса: запрос перезапуска (/restart в TG) считается актуальным, только если
# он сделан ПОСЛЕ старта — старая метка от прошлого /restart не должна гонять демпер по кругу.
DUMPER_START_TS = time.time()
RESTART_META_KEY = "dumper_restart_requested"
logger.info(f"{Fore.WHITE}{'*'*30}{Fore.CYAN} Dumper {Fore.WHITE}{'*'*30}{Style.RESET_ALL}")


if not os.path.exists("configs/_main.cfg"):
    first_setup()
    sys.exit()


try:
    logger.info("$MAGENTAЗагружаю конфиг _main.cfg...")
    MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    
    logger.info("$MAGENTAЗагружаю конфиг auto_dumping.cfg...")
    ADUMP_CFG = cfg_loader.load_auto_dumping_config("configs/auto_dumping.cfg")
except excs.ConfigParseError as e:
    logger.error(e)
    logger.error("Завершаю программу...")
    sys.exit()
except UnicodeDecodeError:
    logger.error("Произошла ошибка при расшифровке UTF-8. Убедитесь, что кодировка файла = UTF-8, "
                 "а формат конца строк = LF.")
    logger.error("Завершаю программу...")
    sys.exit()
except:
    logger.critical("Произошла непредвиденная ошибка.")
    logger.debug("TRACEBACK", exc_info=True)
    logger.error("Завершаю программу...")
    sys.exit()


ERRORED_LOTS_CACHE: TTLCache[str, bool] = TTLCache(maxsize=1000, ttl=60 * 10)

# --- Защита от необратимого удаления настроек демпинга (см. _resolve_missing_lots) ---
# get_lot_fields() возвращает None по наличию <p class="lead"> на странице лота — но этот элемент
# может появиться и НЕ из-за реального удаления лота (баннер/редизайн/временный сбой вёрстки).
# Раньше демпер удалял настройки лота при ПЕРВОМ же None, что при регрессе парсера могло разом
# снести конфиг у всех лотов. Теперь удаляем только после стрика, а массовое исчезновение считаем
# поломкой парсера и удаления подавляем.
NOT_FOUND_NOTE = "Lot not found"
NOT_FOUND_STREAK: dict[str, int] = {}   # lot_id -> сколько проходов подряд «не найден»
DELETE_AFTER_STREAK = 3                 # удаляем настройки лота только после стольких проходов подряд
MASS_VANISH_MIN = 5                     # массовым исчезновением считаем от стольких лотов за проход
MASS_VANISH_FRACTION = 0.5             # ...и не меньше этой доли от проверенных за проход
_DUMPER_ALERT_TS: dict[str, float] = {}


def _dumper_alert(vertex: Vertex, key: str, text: str) -> None:
    """Троттлящийся (раз в 6ч по key) критический алерт владельцу из процесса демпера.
    Демпер инициализирует свой telegram при старте (см. __main__), поэтому шлём напрямую.
    Никогда не роняет цикл демпинга."""
    now = time.time()
    if now - _DUMPER_ALERT_TS.get(key, 0) < 6 * 3600:
        return
    _DUMPER_ALERT_TS[key] = now
    tg = getattr(vertex, "telegram", None)
    if not tg:
        return
    try:
        tg.send_notification(f"⚠️ <b>Демпер</b>\n\n{text}",
                             notification_type=tg_bot.utils.NotificationTypes.critical)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _resolve_missing_lots(vertex: Vertex, not_found: set[str], checked: set[str]) -> None:
    """Решает судьбу лотов, которые get_lot_fields() вернул как «не найдены» в этом проходе.

    Две защиты вместо прежнего немедленного remove_section:
      • стрик — удаляем настройки лота только после DELETE_AFTER_STREAK проходов подряд «не найден»
        (гасит разовый p.lead из-за баннера/сбоя вёрстки);
      • предохранитель — если за один проход «исчезло» сразу много лотов (>= MASS_VANISH_MIN и
        >= MASS_VANISH_FRACTION от проверенных), это почти наверняка сломанный парсер, а не реальные
        удаления: НИЧЕГО не удаляем и шлём критический алерт.
    """
    # Сбрасываем стрик лотам, которые в этом проходе распарсились нормально.
    for lot_id in list(NOT_FOUND_STREAK):
        if lot_id in checked and lot_id not in not_found:
            NOT_FOUND_STREAK.pop(lot_id, None)

    if not not_found:
        return

    if len(not_found) >= MASS_VANISH_MIN and len(not_found) >= max(1, len(checked)) * MASS_VANISH_FRACTION:
        logger.error(f"{Fore.WHITE + Back.RED}!!! Массовое исчезновение лотов: {len(not_found)} из "
                     f"{len(checked)} — удаление настроек ПОДАВЛЕНО (вероятно, сломан парсер) !!!{Style.RESET_ALL}")
        for lot_id in not_found:            # не копим стрик во время явной поломки
            NOT_FOUND_STREAK.pop(lot_id, None)
        _dumper_alert(vertex, "mass_vanish",
                      f"За один проход «исчезло» {len(not_found)} из {len(checked)} лотов. Это похоже на "
                      "сломанный парсер страницы лота, а не на реальные удаления. Автоудаление настроек "
                      "демпинга ПОДАВЛЕНО, чтобы не потерять конфиг. Проверьте FunPay и логи.")
        return

    for lot_id in not_found:
        NOT_FOUND_STREAK[lot_id] = NOT_FOUND_STREAK.get(lot_id, 0) + 1
        if NOT_FOUND_STREAK[lot_id] >= DELETE_AFTER_STREAK:
            vertex.ADUMP_CFG.remove_section(lot_id)
            NOT_FOUND_STREAK.pop(lot_id, None)
            logger.warning(f"{Fore.YELLOW}Лот {lot_id}: не найден {DELETE_AFTER_STREAK} проходов подряд — "
                           f"настройки демпинга удалены.{Style.RESET_ALL}")
            _dumper_alert(vertex, f"lot_removed_{lot_id}",
                          f"Лот <code>{lot_id}</code> не найден {DELETE_AFTER_STREAK} проходов подряд — его "
                          "настройки демпинга удалены из БД. Если лот жив, добавьте его в демпинг заново.")


def restart_if_requested(vertex: Vertex) -> None:
    """
    Отложенный перезапуск демпера. /restart в TG-панели перезапускает только процесс бота
    (os.execl), а демпер живёт отдельным процессом (PM2/bat) и его кэш категорий FunPay иначе
    не обновляется. Бот кладёт в meta метку времени, демпер проверяет её перед каждым проходом
    и во время паузы старта; метка новее своего старта — гасим её и перезапускаемся.
    """
    db = getattr(vertex, "db", None)
    if not db:
        return
    try:
        raw = db.get_meta(RESTART_META_KEY)
        requested_at = float(raw) if raw else 0.0
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return
    if requested_at <= DUMPER_START_TS:
        return
    try:
        db.set_meta(RESTART_META_KEY, "0")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
    logger.info(f"{Fore.CYAN}Получен запрос перезапуска из TG-панели (/restart) — перезапускаю демпер."
                f"{Style.RESET_ALL}")
    vertex_tools.restart_program()


def update_configs(vertex: Vertex):
    vertex.MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    # ADUMP_CFG больше НЕ перечитываем из файла: настройки демпинга теперь в БД (шим DumpingSettings
    # читает их живьём каждый цикл). Перезапись затёрла бы шим обычным ConfigParser.


def round_up(value: float, decimal_places: int) -> float:
    factor = 10 ** decimal_places
    return math.ceil(value * factor) / factor


def dumping_loop(vertex: Vertex):
    """
    Запускает бесконечный цикл авто-демпинга.
    """
    logger.info(f"{Fore.CYAN}Dumping loop started{Style.RESET_ALL}")

    # Отложенный старт ([Other] dumperStartDelay, дефолт 600с): при одновременном запуске с
    # основным ботом оба процесса бомбят FunPay (профиль, категории, поднятия) и ловят шторм 429 —
    # демпер уступает старт боту. Heartbeat пишем сразу и каждые ~60с, чтобы мониторинг здоровья
    # не счёл демпер мёртвым во время паузы. Применяется и при рестарте демпера (в т.ч. после
    # падения) — это осознанная цена за спокойный старт.
    try:
        start_delay = max(0, int(float(vertex.MAIN_CFG["Other"].get("dumperStartDelay", 600))))
    except (TypeError, ValueError):
        start_delay = 600
    if start_delay:
        logger.info(f"{Fore.CYAN}Пауза перед стартом демпинга: {start_delay} сек "
                    f"(анти-429 при одновременном старте с ботом){Style.RESET_ALL}")
        waited = 0
        while waited < start_delay:
            restart_if_requested(vertex)
            if getattr(vertex, "db", None):
                try:
                    vertex.db.set_meta("dumper_heartbeat_ts", str(int(time.time())))
                except Exception:
                    logger.debug("TRACEBACK", exc_info=True)
            step = min(60, start_delay - waited)
            time.sleep(step)
            waited += step

    sleep_time, lot_delay = 90, 1.0
    while True:
        try:
            restart_if_requested(vertex)
            update_configs(vertex)

            # Темп демпера — из _main.cfg [Other], перечитывается каждый проход (правится без
            # рестарта). Демпер — главный источник запросов к FunPay: медленнее темп = меньше 429.
            try:
                sleep_time = max(10, int(float(vertex.MAIN_CFG["Other"].get("dumperInterval", 90))))
            except (TypeError, ValueError):
                sleep_time = 90
            try:
                lot_delay = max(0.0, float(vertex.MAIN_CFG["Other"].get("dumperLotDelay", 1.0)))
            except (TypeError, ValueError):
                lot_delay = 1.0

            # Heartbeat: основной бот читает его из meta и алертит, если демпер молчит (см. Utils/health.py).
            # Пишем каждый проход, до проверки paused/enabled — сигнал «процесс демпера жив», а не «демпит».
            if getattr(vertex, "db", None):
                try:
                    vertex.db.set_meta("dumper_heartbeat_ts", str(int(time.time())))
                except Exception:
                    logger.debug("TRACEBACK", exc_info=True)

            paused = getattr(vertex, "paused", False)
            enabled = vertex.MAIN_CFG["FunPay"].getboolean("autoDumping")
            if paused or not enabled:
                time.sleep(sleep_time)
                continue

            vertex.update_lots_and_categories()
            # Авто-регистрация новых лотов FunPay в настройки демпинга с enabled=0: новый лот
            # появляется в панели без перезапуска, но цены НЕ трогаются, пока пользователь сам не
            # включит тумблер. Отключается флагом meta 'dumping_autoregister'='0'.
            if getattr(vertex, "db", None) and vertex.db.get_meta("dumping_autoregister") != "0":
                try:
                    vertex.db.register_missing_dumping_lots(
                        [(l.id, getattr(l, "description", "") or "") for l in vertex.tg_profile.get_lots()],
                        enabled=0)
                except Exception:
                    logger.debug("TRACEBACK", exc_info=True)

            # За проход собираем лоты, которые get_lot_fields() вернул как «не найдены», и все реально
            # проверенные — чтобы _resolve_missing_lots решил их судьбу (стрик + защита от массового исчезновения).
            not_found_this_cycle: set[str] = set()
            checked_this_cycle: set[str] = set()

            auto_dumping_lots = vertex.ADUMP_CFG.sections()
            for subcategory, lots in vertex.tg_profile.get_sorted_lots(2).items():
                try:
                    lots_in_subcategory = list(filter(lambda x: str(x) in auto_dumping_lots, lots))
                    if not lots_in_subcategory:
                        continue
                    
                    subcategory_name = f"{subcategory.category.name}, {subcategory.name}"
                    logger.info(
                        f"{Fore.MAGENTA}Dumping subcategory: {Fore.YELLOW}{subcategory_name}{Fore.MAGENTA} ({Fore.YELLOW}{subcategory.id}{Fore.MAGENTA}){Style.RESET_ALL}"
                    )
                    if all(not vertex.ADUMP_CFG.getboolean(str(lot_id), "enabled") for lot_id in lots_in_subcategory):
                        logger.info(f"{Fore.BLUE}All lots in subcategory are disabled.{Style.RESET_ALL}")
                        continue
                    
                    lots_table = vertex.account.get_subcategory_public_lots(subcategory.type, subcategory.id)
                    lots_table = sorted(lots_table, key=lambda x: x.price)
                    
                    for lot_id in lots_in_subcategory:
                        lot_name = vertex.tg_profile.get_lot(lot_id).title
                        logger.info(f"{Fore.MAGENTA}Dumping lot: {Fore.YELLOW}{lot_name}{Fore.MAGENTA} ({Fore.YELLOW}{lot_id}{Fore.MAGENTA}){Style.RESET_ALL}")
                        lot_id = str(lot_id)
                        if ERRORED_LOTS_CACHE.get(lot_id, False) is True:
                            logger.info(f"{Fore.WHITE + Back.RED}!!! Lot is in errored cache !!!{Style.RESET_ALL}")
                            continue
                        
                        if not vertex.ADUMP_CFG.getboolean(lot_id, "enabled"):
                            logger.info(f"{Fore.BLUE}Lot is disabled.{Style.RESET_ALL}")
                            continue
                        
                        dumped, note = dump(vertex, lot_id, lots_table)
                        checked_this_cycle.add(lot_id)
                        if note == NOT_FOUND_NOTE:
                            not_found_this_cycle.add(lot_id)
                        if dumped is True:
                            logger.info(f"{Fore.GREEN}Dumped: {Fore.YELLOW}{note}{Fore.GREEN}.{Style.RESET_ALL}")
                        else:
                            logger.info(f"{Fore.RED}Not dumped: {Fore.YELLOW}{note}{Fore.RED}.{Style.RESET_ALL}")
                        time.sleep(lot_delay)
                except configparser.NoSectionError:
                    continue

            # Судьба «не найденных» лотов решается ПОСЛЕ всего прохода: стрик + предохранитель от
            # массового исчезновения (см. _resolve_missing_lots).
            _resolve_missing_lots(vertex, not_found_this_cycle, checked_this_cycle)

            time.sleep(sleep_time)
                    
        except Exception as exc:
            logger.error("Dumping loop exception: %s", exc)
            logger.debug("TRACEBACK", exc_info=True)
            # Пауза перед повтором: без неё при устойчивом сбое (например, 429 из get_user /
            # get_subcategory_public_lots) цикл крутится вплотную и усиливает нагрузку на FunPay.
            time.sleep(sleep_time)


def dump(vertex: Vertex, lot_id: str, lots_table: list[FunPayAPI.types.LotShortcut]) -> tuple[bool, str]:
    """
    Функция автоматическорго демпинга цены лота. Обёртка с межпроцессным замком лота:
    save_lot постит ВСЕ поля (включая secrets), и без замка репрайс демпера мог бы сохранить
    старый слепок поверх ключей, которые ресток основного бота дописал в этот же лот.
    """
    db = getattr(vertex, "db", None)
    if not db:
        return _dump_locked(vertex, lot_id, lots_table)
    if not db.acquire_lot_lock(lot_id, "dumper", ttl=120):
        return False, "Lot is busy (restock)"
    try:
        return _dump_locked(vertex, lot_id, lots_table)
    finally:
        try:
            db.release_lot_lock(lot_id, "dumper")
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def _dump_locked(vertex: Vertex, lot_id: str, lots_table: list[FunPayAPI.types.LotShortcut]) -> tuple[bool, str]:
    """Тело демпинга одного лота (замок лота уже взят вызывающим)."""
    try:
        max_raw = vertex.ADUMP_CFG.get(lot_id, "max_limit")
        min_raw = vertex.ADUMP_CFG.get(lot_id, "min_limit")
        only_autodelivery = vertex.ADUMP_CFG.getboolean(lot_id, "only_autodelivery")
        only_online = vertex.ADUMP_CFG.getboolean(lot_id, "only_online")
        product_price_raw = vertex.ADUMP_CFG.get(lot_id, "product_price")
        markup_raw = vertex.ADUMP_CFG.get(lot_id, "markup")

        # Получение и проверка занчений из конфига
        try:
            max_price_limit = float(max_raw) if max_raw else None
            min_price_limit = float(min_raw) if min_raw else None
            dumping_percent = float(vertex.ADUMP_CFG.get(lot_id, "dumping_percent"))
            product_price = float(product_price_raw) if product_price_raw else None
            markup = 1 + (float(markup_raw) / 100) if markup_raw else None
        except ValueError:
            vertex.ADUMP_CFG.set(lot_id, "enabled", "0")
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            return False, f"{Fore.WHITE + Back.RED}!!! Error in config !!!{Style.RESET_ALL}"
        
        if max_price_limit and min_price_limit and max_price_limit <= min_price_limit:
            vertex.ADUMP_CFG.set(lot_id, "enabled", "0")
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            return False, f"{Fore.WHITE + Back.RED}!!! Incorrect limits !!!{Style.RESET_ALL}"
        
        filters = {}
        # Для решения «менять ли цену» хватает общего снимка лота (его мог только что прочитать
        # ресток основного бота). Перед сохранением лот ниже перечитывается с FunPay.
        lot = lot_cache.get(vertex, lot_id)
        if lot is None:
            # НЕ удаляем настройки сразу: get_lot_fields() возвращает None по наличию <p class="lead">,
            # который может появиться и не из-за реального удаления лота. Решение об удалении принимает
            # dumping_loop -> _resolve_missing_lots после всего прохода (стрик + защита от массового
            # исчезновения). Здесь только сообщаем.
            return False, NOT_FOUND_NOTE
        
        if lot.active is False:
            return False, "Lot is not active"
        
        for field, value in list(lot.fields.items())[::-1]:
            if field in ("secrets", "fields[desc][en]", "fields[payment_msg][en]"):
                break

            if field == "server_id":
                filters["data-server"] = value
                continue

            filter_name = field.split("[")[1].rstrip("]")
            filters[f"data-f-{filter_name}"] = value.lower()
        
        withdraw_comission = 94
        comission_percent = 100 - ((lot.price / lot.table_price) * 100)
        if min_price_limit is None and all([product_price, markup]):
            min_price_limit = product_price * markup / withdraw_comission * 100 / (100 - comission_percent) * 100
        
        re_filter = vertex.ADUMP_CFG.get(lot_id, "lots_filter")
        def re_filter_func(text: str) -> bool:
            if re_filter != "":
                return bool(re.match(re_filter, text, re.IGNORECASE))
            return True
        
        for foreign_lot in lots_table:
            
            if any([
                foreign_lot.price < min_price_limit if min_price_limit else False,
                foreign_lot.price > max_price_limit if max_price_limit else False,
                foreign_lot.seller.username == vertex.account.username,
                not foreign_lot.auto_delivery if only_autodelivery else False,
                not foreign_lot.seller.seller_online if only_online else False,
                not re_filter_func(foreign_lot.title),
                not bool(BeautifulSoup(foreign_lot.html, "html.parser").find("a", filters)),
            ]):
                continue
            
            break
        else:
            return False, "Target not found"
        
        # Вычисление новой цены и её обновление в лоте
        new_table_price = foreign_lot.price * (1 - dumping_percent / 100)
        note = None
        if min_price_limit and new_table_price < min_price_limit:
            note = "Minimum limit reached"
            new_table_price = min_price_limit
        elif max_price_limit and new_table_price > max_price_limit:
            note = "Maximum limit reached"
            new_table_price = max_price_limit
        
        old_price = lot.price
        new_lot_price = round_up(new_table_price * (1 - (comission_percent / 100)), 2)

        if lot.price == new_lot_price:
            return False, note or "Price not changed"
        elif new_lot_price <= 0:
            return False, "Price is less or equals 0"

        # СВЕЖИЙ слепок прямо перед сохранением: save_lot постит все поля, включая secrets —
        # пока считали цену, Авто-выдача могла продать ключ (строка secrets исчезает на FunPay),
        # и сохранение старого слепка воскресило бы уже проданный ключ (двойная продажа).
        lot = vertex.account.get_lot_fields(int(lot_id))
        if lot is None:
            return False, NOT_FOUND_NOTE
        if lot.active is False:
            return False, "Lot is not active"
        if lot.price == new_lot_price:
            return False, note or "Price not changed"

        lot.price = new_lot_price
        try:
            vertex.account.save_lot(lot)
            return True, f"Price: {old_price}{lot.currency} -> {new_lot_price}{lot.currency} | Target: {foreign_lot.seller.username}"
        except FunPayAPI.exceptions.LotSavingError as exc:
            ERRORED_LOTS_CACHE[lot_id] = True
            return False, f"Error on save: {exc.error_message}"
        
    except Exception as exc:
        logger.debug(str(exc), exc_info=True)
        return False, f"Unknown error: {exc.__class__.__name__}"


if __name__ == "__main__":
    mp.freeze_support()
    
    try:
        _empty_config = ConfigParser()
        vertex = Vertex(
            main_config=MAIN_CFG,
            auto_delivery_config = _empty_config,
            auto_response_config = _empty_config,
            raw_auto_response_config = _empty_config,
            auto_dumping_config = ADUMP_CFG,
            advanced_greetings_config = _empty_config,
            version="dumper"
        )
        # Настройки демпинга — из общей БД (а не из файла): даём демперу свой Database и
        # подменяем ADUMP_CFG на шим. Так уходит гонка записи конфига с основным ботом.
        try:
            vertex.db = Database("storage/vertex.db")
        except Exception:
            vertex.db = None
            logger.error("Демпер: не удалось открыть БД настроек демпинга.")
            logger.debug("TRACEBACK", exc_info=True)
        vertex._migrate_dumping()   # файл -> БД (разово, под флагом) + подмена ADUMP_CFG на шим

        paused_exists = getattr(vertex, "paused", None)
        if paused_exists is not None:
            vertex.paused = MAIN_CFG['FunPay'].getboolean('paused')
        
        if vertex.MAIN_CFG["Telegram"].getboolean("enabled"):
            vertex._Vertex__init_telegram()
            vertex.telegram.send_notification(
                text="<b>⚡ Демпер запущен!</b>",
                notification_type=tg_bot.utils.NotificationTypes.bot_start
            )
            
        vertex._Vertex__init_account()
        lot_cache.install(vertex)   # сохранение лота сбрасывает его общий снимок
        vertex.runner = FunPayAPI.Runner(vertex.account, vertex.old_mode_enabled)
        vertex._Vertex__update_profile()
            
        Thread(target=vertex.update_session_loop, daemon=True).start()
        dumping_loop(vertex)
        
    except KeyboardInterrupt:
        logger.info("Завершаю программу...")
        sys.exit()
    except Exception:
        logger.critical("При работе Демпера произошла необработанная ошибка.")
        logger.debug("TRACEBACK", exc_info=True)
        logger.critical("Завершаю программу...")
        sys.exit()
