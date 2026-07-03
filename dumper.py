import configparser
import math
import re
from threading import Thread
import multiprocessing as mp
import subprocess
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
import Utils.exceptions as excs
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


def update_configs(vertex: Vertex):
    vertex.MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    vertex.ADUMP_CFG = cfg_loader.load_auto_dumping_config("configs/auto_dumping.cfg")


def round_up(value: float, decimal_places: int) -> float:
    factor = 10 ** decimal_places
    return math.ceil(value * factor) / factor


def dumping_loop(vertex: Vertex):
    """
    Запускает бесконечный цикл авто-демпинга.
    """
    logger.info(f"{Fore.CYAN}Dumping loop started{Style.RESET_ALL}")
    sleep_time = 40
    while True:
        try:
            update_configs(vertex)
            
            paused = getattr(vertex, "paused", False)
            enabled = vertex.MAIN_CFG["FunPay"].getboolean("autoDumping")
            if paused or not enabled:
                time.sleep(sleep_time)
                continue

            vertex.update_lots_and_categories()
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
                    
                    if all(vertex.ADUMP_CFG.getboolean(str(lot_id), "static") for lot_id in lots_in_subcategory):
                        logger.info(f"{Fore.BLUE}All lots in subcategory are static.{Style.RESET_ALL}")
                        continue
                    
                    if all(vertex.ADUMP_CFG.getboolean(str(lot_id), "fakePrice") for lot_id in lots_in_subcategory):
                        logger.info(f"{Fore.BLUE}All lots in subcategory are price faked.{Style.RESET_ALL}")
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
                        
                        if vertex.ADUMP_CFG.getboolean(lot_id, "static"):
                            logger.info(f"{Fore.BLUE}Lot is static.{Style.RESET_ALL}")
                            continue
                        
                        if vertex.ADUMP_CFG.getboolean(lot_id, "fakePrice"):
                            logger.info(f"{Fore.BLUE}Lot is price faked.{Style.RESET_ALL}")
                            continue

                        dumped, note = dump(vertex, lot_id, lots_table)
                        if dumped is True:
                            logger.info(f"{Fore.GREEN}Dumped: {Fore.YELLOW}{note}{Fore.GREEN}.{Style.RESET_ALL}")
                        else:
                            logger.info(f"{Fore.RED}Not dumped: {Fore.YELLOW}{note}{Fore.RED}.{Style.RESET_ALL}")
                        time.sleep(0.4)
                except configparser.NoSectionError:
                    continue
                    
            time.sleep(sleep_time)
                    
        except Exception as exc:
            logger.error("Dumping loop exception: %s", exc)
            logger.debug("TRACEBACK", exc_info=True)


def dump(vertex: Vertex, lot_id: str, lots_table: list[FunPayAPI.types.LotShortcut]) -> tuple[bool, str]:
    """
    Функция автоматическорго демпинга цены лота.
    """
    try:
        max_raw = vertex.ADUMP_CFG.get(lot_id, "max_limit")
        min_raw = vertex.ADUMP_CFG.get(lot_id, "min_limit")
        only_autodelivery = vertex.ADUMP_CFG.getboolean(lot_id, "only_autodelivery")
        only_online = vertex.ADUMP_CFG.getboolean(lot_id, "only_online")
        product_price_raw = vertex.ADUMP_CFG.get(lot_id, "product_price")
        markup_raw = vertex.ADUMP_CFG.get(lot_id, "markup")
        try:
            rate = vertex.MAIN_CFG['FunPay'].getfloat("rate") if vertex.account.currency == "RUB" else 1
        except:
            rate = None if vertex.account.currency == "RUB" else 1
        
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
        lot = vertex.account.get_lot_fields(int(lot_id))
        if lot is None:
            vertex.ADUMP_CFG.remove_section(lot_id)
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            return False, "Lot not found"
        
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
        
        withdraw_comission = 97 if vertex.account.currency == "RUB" else 94
        comission_percent = 100 - ((lot.price / lot.table_price) * 100)
        if min_price_limit is None and all([product_price, markup, rate]):
            min_price_limit = product_price * rate * markup / withdraw_comission * 100 / (100 - comission_percent) * 100
        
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
                not bool(BeautifulSoup(foreign_lot.html, "lxml").find("a", filters)),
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


def startup_fake_price_processes(vertex: Vertex) -> None:
    processes = []
    
    vertex.update_lots_and_categories()
    auto_dumping_lots = vertex.ADUMP_CFG.sections()
    for subcategory, lots in vertex.tg_profile.get_sorted_lots(2).items():
        lots_in_subcategory = list(filter(lambda x: str(x) in auto_dumping_lots, lots))
        if not lots_in_subcategory:
            continue
        
        if any(vertex.ADUMP_CFG.getboolean(str(lot_id), "fakePrice") for lot_id in lots_in_subcategory):
            if os.path.exists(".venv"):
                python_command = ".venv/bin/python3.11" if sys.platform == "linux" else ".venv/Scripts/python.exe"
            else:
                python_command = "python3.11" if sys.platform == "linux" else "python"
                
            print(subcategory.name)
            p = mp.Process(
                target=subprocess.run,
                args=([python_command, "./fake_price.py", str(subcategory.id), str(subcategory.type.value)],),
            )
            p.start()
    
    for p in processes:
        p.join()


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
        vertex.runner = FunPayAPI.Runner(vertex.account, vertex.old_mode_enabled)
        vertex._Vertex__update_profile()
            
        Thread(target=vertex.update_session_loop, daemon=True).start()
        Thread(target=startup_fake_price_processes, args=(vertex,), daemon=True).start()
        dumping_loop(vertex)
        
    except KeyboardInterrupt:
        logger.info("Завершаю программу...")
        sys.exit()
    except Exception:
        logger.critical("При работе Демпера произошла необработанная ошибка.")
        logger.debug("TRACEBACK", exc_info=True)
        logger.critical("Завершаю программу...")
        sys.exit()
