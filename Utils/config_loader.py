"""
В данном модуле написаны функции для валидации конфигов.
"""
import configparser
from configparser import ConfigParser, SectionProxy
import codecs
import os

from Utils.exceptions import (ParamNotFoundError, EmptyValueError, ValueNotValidError, SectionNotFoundError,
                              ConfigParseError, ProductsFileNotFoundError, NoProductVarError,
                              SubCommandAlreadyExists, DuplicateSectionErrorWrapper)


def check_param(param_name: str, section: SectionProxy, valid_values: list[str | None] | None = None,
                raise_if_not_exists: bool = True) -> str | None:
    """
    Проверяет, существует ли в переданной секции указанный параметр и если да, валидно ли его значение.

    :param param_name: название параметра.
    :param section: объект секции.
    :param valid_values: валидные значения. Если None, любая строка - валидное значение.
    :param raise_if_not_exists: возбуждать ли исключение, если параметр не найден.

    :return: Значение ключа, если ключ найден и его значение валидно. Если ключ не найден и
    raise_ex_if_not_exists == False - возвращает None. В любом другом случае возбуждает исключения.
    """
    if param_name not in list(section.keys()):
        if raise_if_not_exists:
            raise ParamNotFoundError(param_name)
        return None

    value = section[param_name].strip()

    # Если значение пустое ("", оно не может быть None)
    if not value:
        if valid_values and None in valid_values:
            return value
        raise EmptyValueError(param_name)

    if valid_values and valid_values != [None] and value not in valid_values:
        raise ValueNotValidError(param_name, value, valid_values)
    return value


def create_config_obj(config_path: str) -> ConfigParser:
    """
    Создает объект конфига с нужными настройками.

    :param config_path: путь до файла конфига.

    :return: объект конфига.
    """
    config = ConfigParser(delimiters=(":", ), interpolation=None)
    config.optionxform = str
    config.read_file(codecs.open(config_path, "r", "utf8"))
    return config


def load_main_config(config_path: str):
    """
    Парсит и проверяет на правильность основной конфиг.

    :param config_path: путь до основного конфига.

    :return: спарсеный основной конфиг.
    """
    config = create_config_obj(config_path)
    values = {
        "FunPay": {
            "golden_key": "any",
            "user_agent": "any+empty",
            "autoRaise": ["0", "1"],
            "autoResponse": ["0", "1"],
            "autoDelivery": ["0", "1"],
            "multiDelivery": ["0", "1"],
            "autoRestore": ["0", "1"],
            "autoDisable": ["0", "1"],
            "oldMsgGetMode": ["0", "1"],
            "autoDumping": ["0", "1"],
        },

        "Telegram": {
            "enabled": ["0", "1"],
            "token": "any+empty",
            "secretKey": "any",
            "proxy": "any+empty"
        },
        
        "CodesActivator": {
            "enabled": ["0", "1"],
            "baseURL": "any",
            "token": "any",
            "initMessage": "any",
            "invalidMessage": "any",
            "attemptsMessage": "any",
            "errorMessage": "any",
            "successMessage": "any"
        },

        # Фаза 3: интеграция REST API магазина (DPGame) — авто-ресток + порог цены демпера.
        # token — секрет (пользователь заполняет сам), поэтому any+empty (бот стартует с пустым).
        "Shop": {
            "enabled": ["0", "1"],
            "baseURL": "any",
            "token": "any+empty",
            "pollInterval": "any",
            "priceSyncInterval": "any",
            "orderPollStart": "any",
            "orderPollMax": "any",
            "orderStaleAlert": "any"
        },

        "BlockList": {
            "blockDelivery": ["0", "1"],
            "blockResponse": ["0", "1"],
            "blockNewMessageNotification": ["0", "1"],
            "blockNewOrderNotification": ["0", "1"],
            "blockCommandNotification": ["0", "1"]
        },

        "NewMessageView": {
            "includeMyMessages": ["0", "1"],
            "includeFPMessages": ["0", "1"],
            "includeBotMessages": ["0", "1"],
            "notifyOnlyMyMessages": ["0", "1"],
            "notifyOnlyFPMessages": ["0", "1"],
            "notifyOnlyBotMessages": ["0", "1"],
        },

        "Greetings": {
            "cacheInitChats": ["0", "1"],
            "ignoreSystemMessages": ["0", "1"],
            "sendGreetings": ["0", "1"],
            "greetingsText": "any"
        },

        "OrderConfirm": {
            "sendReply": ["0", "1"],
            "replyText": "any"
        },

        "ReviewReply": {
            "star1Reply": ["0", "1"],
            "star2Reply": ["0", "1"],
            "star3Reply": ["0", "1"],
            "star4Reply": ["0", "1"],
            "star5Reply": ["0", "1"],
            "star1ReplyText": "any+empty",
            "star2ReplyText": "any+empty",
            "star3ReplyText": "any+empty",
            "star4ReplyText": "any+empty",
            "star5ReplyText": "any+empty",
        },

        "Proxy": {
            "enable": ["0", "1"],
            "ip": "any+empty",
            "port": "any+empty",
            "login": "any+empty",
            "password": "any+empty",
            "check": ["0", "1"]
        },

        "Other": {
            "watermark": "any+empty",
            "requestsDelay": [str(i) for i in range(1, 101)],
            "language": ["ru", "eng"],
            "dumperInterval": "any",     # пауза демпера между проходами, сек (анти-429)
            "dumperLotDelay": "any",     # пауза демпера между лотами, сек (анти-429)
            "raiseDelay": "any",         # пауза между поднятиями категорий, сек (анти-429)
            "dumperStartDelay": "any",   # пауза демпера перед стартом, сек (анти-429 при запуске)
        }
    }

    # UPDATE Фаза 3: секция [Shop] новая — для старых конфигов досоздаём её с дефолтами ДО валидации,
    # иначе отсутствие секции уронило бы загрузку (SectionNotFoundError) у всех существующих установок.
    # Позиции «под заказ» (DPGame выкупает код у поставщика после оплаты: от секунд до суток либо
    # отказ с возвратом): заказ опрашивается с экспоненциальной паузой orderPollStart × 2^n, но не
    # реже orderPollMax (10 -> 20 -> 40 -> 80 -> 160 -> 320 -> 360 с); orderStaleAlert — через сколько
    # секунд без кодов уведомить владельца (алерт троттлится).
    # priceSyncInterval — как часто читать цену магазина для лотов, привязанных к позиции БЕЗ рестока
    # (у лотов с рестоком себестоимость считается по факту закупки ключей, магазин не опрашивается).
    _shop_defaults = {"enabled": "0", "baseURL": "https://wholesale.dpgame.shop",
                      "token": "", "pollInterval": "480", "priceSyncInterval": "3600",
                      "orderPollStart": "10", "orderPollMax": "360", "orderStaleAlert": "10800"}
    if "Shop" not in config.sections():
        config.add_section("Shop")
    _shop_changed = False
    for _k, _dv in _shop_defaults.items():
        if _k not in config["Shop"]:
            config.set("Shop", _k, _dv)
            _shop_changed = True
    # Темп демпера (анти-429): для старых конфигов досоздаём ключи с дефолтами.
    # Демпер перечитывает [Other] каждый проход — значения можно менять без рестарта.
    if "Other" in config.sections():
        for _k, _dv in (("dumperInterval", "90"), ("dumperLotDelay", "1.0"), ("raiseDelay", "10"),
                        ("dumperStartDelay", "600")):
            if _k not in config["Other"]:
                config.set("Other", _k, _dv)
                _shop_changed = True
    if _shop_changed:
        with open(config_path, "w", encoding="utf-8") as f:
            config.write(f)

    for section_name in values:
        if section_name not in config.sections():
            raise ConfigParseError(config_path, section_name, SectionNotFoundError())

        for param_name in values[section_name]:

            # UPDATE 009
            if section_name == "FunPay" and param_name == "oldMsgGetMode" and param_name not in config[section_name]:
                config.set("FunPay", "oldMsgGetMode", "0")
                with open("configs/_main.cfg", "w", encoding="utf-8") as f:
                    config.write(f)
            elif section_name == "Greetings" and param_name == "ignoreSystemMessages" and param_name not in config[section_name]:
                config.set("Greetings", "ignoreSystemMessages", "0")
                with open("configs/_main.cfg", "w", encoding="utf-8") as f:
                    config.write(f)
            elif section_name == "Other" and param_name == "language" and param_name not in config[section_name]:
                config.set("Other", "language", "ru")
                with open("configs/_main.cfg", "w", encoding="utf-8") as f:
                    config.write(f)
            # END OF UPDATE 009

            try:
                if values[section_name][param_name] == "any":
                    check_param(param_name, config[section_name])
                elif values[section_name][param_name] == "any+empty":
                    check_param(param_name, config[section_name], valid_values=[None])
                else:
                    check_param(param_name, config[section_name], valid_values=values[section_name][param_name])
            except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
                raise ConfigParseError(config_path, section_name, e)

    return config


def load_auto_response_config(config_path: str):
    """
    Парсит и проверяет на правильность конфиг команд.

    :param config_path: путь до конфига команд.

    :return: спарсеный конфиг команд.
    """
    try:
        config = create_config_obj(config_path)
    except configparser.DuplicateSectionError as e:
        raise ConfigParseError(config_path, e.section, DuplicateSectionErrorWrapper())

    command_sets = []
    for command in config.sections():
        try:
            check_param("response", config[command])
            check_param("telegramNotification", config[command], valid_values=["0", "1"], raise_if_not_exists=False)
            check_param("notificationText", config[command], raise_if_not_exists=False)
        except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
            raise ConfigParseError(config_path, command, e)

        if "|" in command:
            command_sets.append(command)

    for command_set in command_sets:
        commands = command_set.split("|")
        parameters = config[command_set]

        for new_command in commands:
            new_command = new_command.strip()
            if not new_command:
                continue
            if new_command in config.sections():
                raise ConfigParseError(config_path, command_set, SubCommandAlreadyExists(new_command))
            config.add_section(new_command)
            for param_name in parameters:
                config.set(new_command, param_name, parameters[param_name])
    return config


def load_raw_auto_response_config(config_path: str):
    """
    Загружает исходный конфиг автоответчика.

    :param config_path: путь до конфига команд.

    :return: спарсеный конфиг команд.
    """
    return create_config_obj(config_path)


def load_auto_delivery_config(config_path: str):
    """
    Парсит и проверяет на правильность конфиг автовыдачи.

    :param config_path: путь до конфига автовыдачи.

    :return: спарсеный конфиг товаров для автовыдачи.
    """
    try:
        config = create_config_obj(config_path)
    except configparser.DuplicateSectionError as e:
        raise ConfigParseError(config_path, e.section, DuplicateSectionErrorWrapper())

    for lot_title in config.sections():
        try:
            lot_response = check_param("response", config[lot_title])
            products_file_name = check_param("productsFileName", config[lot_title], raise_if_not_exists=False)
            check_param("disable", config[lot_title], valid_values=["0", "1"], raise_if_not_exists=False)
            check_param("disableAutoRestore", config[lot_title], valid_values=["0", "1"], raise_if_not_exists=False)
            check_param("disableAutoDisable", config[lot_title], valid_values=["0", "1"], raise_if_not_exists=False)
            check_param("disableAutoDelivery", config[lot_title], valid_values=["0", "1"], raise_if_not_exists=False)
            if products_file_name is None:
                # Если данного параметра нет, то в текущем лоте более нечего проверять -> переход на след. итерацию.
                continue
        except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
            raise ConfigParseError(config_path, lot_title, e)

        # Проверяем, существует ли файл.
        if not os.path.exists(f"storage/products/{products_file_name}"):
            raise ConfigParseError(config_path, lot_title,
                                   ProductsFileNotFoundError(f"storage/products/{products_file_name}"))

        # Проверяем, есть ли хотя бы 1 переменная $product в тексте response.
        if "$product" not in lot_response:
            raise ConfigParseError(config_path, lot_title, NoProductVarError())
    return config


def load_auto_dumping_config(config_path: str):
    """
    Парсит и проверяет на правильность конфиг автодемпинга.

    :param config_path: путь до конфига автодемпинга.

    :return: спарсеный конфиг товаров для автодемпинга.
    """
    try:
        config = create_config_obj(config_path)
    except configparser.DuplicateSectionError as e:
        raise ConfigParseError(config_path, e.section, DuplicateSectionErrorWrapper())

    for lot_id in config.sections():
        try:
            check_param("enabled", config[lot_id], valid_values=["0", "1"])
            check_param("only_online", config[lot_id], valid_values=["0", "1"])
            check_param("only_autodelivery", config[lot_id], valid_values=["0", "1"])
            check_param("dumping_percent", config[lot_id])
            check_param("min_limit", config[lot_id], valid_values=[None])
            check_param("max_limit", config[lot_id], valid_values=[None])
            check_param("lots_filter", config[lot_id], valid_values=[None])
            check_param("markup", config[lot_id], valid_values=[None])
            check_param("product_price", config[lot_id], valid_values=[None])
        except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
            raise ConfigParseError(config_path, lot_id, e)
        
    return config


def load_advanced_greetings_config(config_path: str):
    """
    Парсит и проверяет на правильность конфиг продвинутых приветствий.

    :param config_path: путь до конфига продвинутых приветствий.

    :return: спарсеный конфиг продвинутых приветствий.
    """
    try:
        config = create_config_obj(config_path)
    except configparser.DuplicateSectionError as e:
        raise ConfigParseError(config_path, e.section, DuplicateSectionErrorWrapper())

    for lot_id in config.sections():
        try:
            check_param("enabled", config[lot_id], valid_values=["0", "1"])
            check_param("greetingsText", config[lot_id])
        except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
            raise ConfigParseError(config_path, lot_id, e)
    return config