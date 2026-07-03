import re
from threading import Thread
import time
import sys

from bs4 import BeautifulSoup
import FunPayAPI
import Utils.config_loader as cfg_loader
from first_setup import first_setup 
from configparser import ConfigParser
from Utils.logger import LOGGER_CONFIG
from colorama import Fore, Style
import logging.config
import colorama
import sys
import os
from vertex import Vertex
import Utils.exceptions as excs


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
logger.info(f"[fakePrice] {Fore.WHITE}{'*'*30}{Fore.CYAN} Dumper {Fore.WHITE}{'*'*30}{Style.RESET_ALL}")


if not os.path.exists("configs/_main.cfg"):
    first_setup()
    sys.exit()


try:
    logger.info("[fakePrice] $MAGENTAЗагружаю конфиг _main.cfg...")
    MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    
    logger.info("[fakePrice] $MAGENTAЗагружаю конфиг auto_dumping.cfg...")
    ADUMP_CFG = cfg_loader.load_auto_dumping_config("configs/auto_dumping.cfg")
except excs.ConfigParseError as e:
    logger.error(e)
    logger.error("[fakePrice] Завершаю программу...")
    sys.exit()
except UnicodeDecodeError:
    logger.error("[fakePrice] Произошла ошибка при расшифровке UTF-8. Убедитесь, что кодировка файла = UTF-8, "
                 "а формат конца строк = LF.")
    logger.error("[fakePrice] Завершаю программу...")
    sys.exit()
except:
    logger.critical("[fakePrice] Произошла непредвиденная ошибка.")
    logger.debug("[fakePrice] TRACEBACK", exc_info=True)
    logger.error("[fakePrice] Завершаю программу...")
    sys.exit()


subcategory_id = int(sys.argv[1])
subcategory_type = FunPayAPI.enums.SubCategoryTypes(int(sys.argv[2]))

lots_cache = {}

class TimeoutError(Exception):
    pass

class NoLotsError(Exception):
    pass


def update_configs(vertex: Vertex):
    vertex.MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    vertex.ADUMP_CFG = cfg_loader.load_auto_dumping_config("configs/auto_dumping.cfg")


def wait_untill_table_updated(vertex: Vertex, timeout: int | float | None = None) -> list[FunPayAPI.types.LotShortcut]:
    logger.info("[fakePrice] Waiting for table update")
    last_table = None
    start_time = time.time()
    while True:
        try:
            lots = vertex.account.get_subcategory_public_lots(subcategory_type, subcategory_id)
        except Exception:
            continue
            
        table_finerprint = tuple((lot.id, lot.price, lot.description, lot.seller.username) for lot in lots if not lot.promo)
        if last_table and last_table != table_finerprint:
            logger.info("[fakePrice] Table updated")
            return lots
        
        if timeout and time.time() - start_time > timeout:
            logger.warning("[fakePrice] Таблица не обновлена. Прошло больше времени, чем ожидалось")
            raise TimeoutError()
        
        last_table = table_finerprint
        time.sleep(0.2)
        
        
def dump_lot(vertex: Vertex, lot_id: str, lots_table: list[FunPayAPI.types.LotShortcut]) -> tuple[bool, str]:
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
        
        try:
            max_price_limit = float(max_raw) if max_raw else None
            min_price_limit = float(min_raw) if min_raw else None
            dumping_percent = float(vertex.ADUMP_CFG.get(lot_id, "dumping_percent"))
            product_price = float(product_price_raw) if product_price_raw else None
            markup = 1 + (float(markup_raw) / 100) if markup_raw else None
        except ValueError:
            vertex.ADUMP_CFG.set(lot_id, "enabled", "0")
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            logger.info(f"[fakePrice] {Fore.RED}Error in config{Style.RESET_ALL}")
            return
        
        if max_price_limit and min_price_limit and max_price_limit <= min_price_limit:
            vertex.ADUMP_CFG.set(lot_id, "enabled", "0")
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            logger.info(f"[fakePrice] {Fore.RED}Incorrect limits{Style.RESET_ALL}")
            return
        
        filters = {}
        lot = vertex.account.get_lot_fields(int(lot_id))
        if lot is None:
            vertex.ADUMP_CFG.remove_section(lot_id)
            vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
            logger.info(f"[fakePrice] {Fore.RED}Lot not found{Style.RESET_ALL}")
            return
        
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
        
        withdraw_comission = 1.03 if vertex.account.currency == "RUB" else 1.06
        comission_percent = (lot.table_price / lot.price * 100) - 100
        if min_price_limit is None and all([product_price, markup, rate]):
            min_price_limit = product_price * rate * markup * withdraw_comission * (1 + (comission_percent / 100))
        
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
            logger.info(f"[fakePrice] {Fore.BLUE}Target not found{Style.RESET_ALL}")
            return
        
        new_table_price = foreign_lot.price * (1 - dumping_percent / 100)
        note = None
        if min_price_limit and new_table_price < min_price_limit:
            note = "Minimum limit reached"
            new_table_price = min_price_limit
        elif max_price_limit and new_table_price > max_price_limit:
            note = "Maximum limit reached"
            new_table_price = max_price_limit
        
        old_price = lot.price
        new_lot_price = round(new_table_price / (1 + (comission_percent / 100)), 3)
        
        if lot.price == new_lot_price:
            logger.info(f"[fakePrice] {Fore.BLUE}{note or 'Price not changed'}{Style.RESET_ALL}")
            return
        elif new_lot_price <= 0:
            logger.info(f"[fakePrice] {Fore.RED}Price is less or equals 0{Style.RESET_ALL}")
            return
        
        lots_cache[lot_id] = FunPayAPI.types.LotFields(
            lot_id=lot.lot_id,
            prices=lot.prices,
            table_price=lot.table_price,
            commission_percent=lot.commission_percent,
            currency=lot.currency,
            fields=lot.fields
        )
        
        lot.price = new_lot_price
        try:
            vertex.account.save_lot(lot)
            logger.info(f"[fakePrice] {Fore.GREEN}Dumped: {Fore.YELLOW}Price: {old_price}{lot.currency} -> {new_lot_price}{lot.currency} | Target: {foreign_lot.seller.username}{Fore.GREEN}.{Style.RESET_ALL}")
        except FunPayAPI.exceptions.LotSavingError as exc:
            del lots_cache[lot_id]
            logger.info(f"[fakePrice] {Fore.RED}Not dumped: {Fore.YELLOW}Error on save: {exc.error_message}{Fore.RED}.{Style.RESET_ALL}")
        
    except Exception as exc:
        logger.debug(f"[fakePrice] {exc}", exc_info=True)
        logger.error(f"[fakePrice] {Fore.RED}Unknown error: {exc.__class__.__name__}.{Style.RESET_ALL}")


def update_configs(vertex: Vertex):
    vertex.MAIN_CFG = cfg_loader.load_main_config("configs/_main.cfg")
    vertex.ADUMP_CFG = cfg_loader.load_auto_dumping_config("configs/auto_dumping.cfg")


def dump_lots(vertex: Vertex, lots_table: list[FunPayAPI.types.LotShortcut]):
    vertex.update_lots_and_categories()
    
    subcategory_lots = None
    profile_lots = vertex.tg_profile.get_sorted_lots(2).items()
    for subcategory, lots in profile_lots:
        if subcategory_id == subcategory.id:
            subcategory_lots = lots
            break
        
    subcategory_lots = list(filter(lambda x: str(x) in vertex.ADUMP_CFG.sections(), lots))
    if not subcategory_lots:
        raise NoLotsError()
    
    for lot in subcategory_lots:
        lot_id = str(lot)
        
        if not vertex.ADUMP_CFG.getboolean(lot_id, "enabled"):
            logger.info(f"[fakePrice] {Fore.BLUE}Lot is disabled.{Style.RESET_ALL}")
            continue
            
        if not vertex.ADUMP_CFG.getboolean(lot_id, "fakePrice"):
            logger.info(f"[fakePrice] {Fore.BLUE}Fake price is disabled.{Style.RESET_ALL}")
            continue
        
        if vertex.ADUMP_CFG.getboolean(lot_id, "static"):
            logger.info(f"[fakePrice] {Fore.BLUE}Static price is enabled.{Style.RESET_ALL}")
            continue
        
        Thread(
            target=dump_lot,
            args=(vertex, lot_id, lots_table)
        ).start()
        
    

def rollback_lot(vertex: Vertex, lot_id: int):
    try:
        lot = lots_cache[lot_id]
        
        if "realPrice" in vertex.ADUMP_CFG.options(str(lot_id)):
            lot.price = vertex.ADUMP_CFG.getfloat(str(lot_id), "realPrice")
        
        vertex.account.save_lot(lot)
        logger.info(f"[fakePrice] {Fore.GREEN}Lot rollbacked: {Fore.YELLOW}{lot_id}{Fore.GREEN}. Price: {lot.price}.{Style.RESET_ALL}")
    except Exception as exc:
        logger.debug(f"[fakePrice] {exc}", exc_info=True)
        logger.error(f"[fakePrice] {Fore.RED}Unknown error while rollbacking lot: {exc.__class__.__name__}.{Style.RESET_ALL}")


def rollback_lots(vertex: Vertex):
    for lot_id in lots_cache:
        Thread(
            target=rollback_lot,
            args=(vertex, lot_id)
        ).start()
    
    lots_cache.clear()
    

def get_table_update_time(vertex: Vertex) -> tuple[float, list[FunPayAPI.types.LotShortcut]]:
    wait_untill_table_updated(vertex)
    start_time = time.time()
    lots_table = wait_untill_table_updated(vertex)
    end_time = time.time()
    
    return end_time - start_time, lots_table


def main_loop(vertex: Vertex):
    delay = 30
    first_run = True
    table_update_time = 120
    
    while True:
        try:
            update_configs(vertex)
            
            paused = getattr(vertex, "paused", False)
            enabled = vertex.MAIN_CFG["FunPay"].getboolean("autoDumping")
            if paused or not enabled:
                time.sleep(30)
                continue
            
            logger.info("[fakePrice] Starting main loop iteration")
            
            if first_run:
                table_update_time, lots_table = get_table_update_time(vertex)
                first_run = False
            else:
                lots_table = wait_untill_table_updated(vertex)
                
            logger.info("[fakePrice] Rollbacking lots")
            rollback_lots(vertex)
            
            logger.info("[fakePrice] Waiting %ss. for table update", table_update_time - delay)
            print(f"[fakePrice] Waiting {table_update_time - delay}s. for table update")
            time.sleep(table_update_time - delay)
            
            logger.info("[fakePrice] Dumping lots")
            Thread(target=dump_lots, args=(vertex, lots_table)).start()
            
        except TimeoutError:
            logger.info("[fakePrice] Timeout error")
            rollback_lots(vertex)
            
        except NoLotsError:
            logger.info("[fakePrice] No lots error")
            time.sleep(120)
            
        except Exception as exc:
            logger.debug(f"[fakePrice] {exc}", exc_info=True)
            logger.error(f"[fakePrice] {Fore.RED}Unknown error in main loop: {exc.__class__.__name__}.{Style.RESET_ALL}")
            rollback_lots(vertex)
            time.sleep(10)
        

if __name__ == "__main__":
    try:
        _empty_config = ConfigParser()
        vertex = Vertex(
            main_config=MAIN_CFG,
            auto_delivery_config = _empty_config,
            auto_response_config = _empty_config,
            raw_auto_response_config = _empty_config,
            auto_dumping_config = ADUMP_CFG,
            advanced_greetings_config = _empty_config,
            version="table_trick"
        )
        paused_exists = getattr(vertex, "paused", None)
        if paused_exists is not None:
            vertex.paused = MAIN_CFG['FunPay'].getboolean('paused')
            
        vertex._Vertex__init_account()
        vertex.runner = FunPayAPI.Runner(vertex.account, vertex.old_mode_enabled)
        vertex._Vertex__update_profile()
            
        Thread(target=vertex.update_session_loop, daemon=True).start()
        main_loop(vertex)
        
    except KeyboardInterrupt:
        logger.info("[fakePrice] Завершаю программу...")
        sys.exit()
    except Exception:
        logger.critical("[fakePrice] При работе Демпера произошла необработанная ошибка.")
        logger.debug("[fakePrice] TRACEBACK", exc_info=True)
        logger.critical("[fakePrice] Завершаю программу...")
        sys.exit()
