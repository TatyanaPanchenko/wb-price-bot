#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WB Price Bot — облачная версия для GitHub Actions.

Следит за ценами товаров на Wildberries и присылает уведомление в Telegram,
когда цена достигает цели, падает на заданный процент или обновляет минимум.

Зависимостей нет: только стандартная библиотека Python 3.8+.
Заказ товара не оформляется — в сообщении приходит ссылка на товар.

Настройки берутся из config.json (рядом со скриптом) и переменных окружения.
Переменные окружения важнее config.json:
    TELEGRAM_BOT_TOKEN  токен бота
    TELEGRAM_CHAT_ID    id чата
    WB_COOKIE           cookie с сайта wildberries.ru (если API отдаёт 403)
    WB_PROXY            прокси, например http://user:pass@host:port
    WB_MODE             run | test
    WB_CONFIG           путь к config.json
    WB_STATE            путь к state.json

Запуск:
    python wb_price_bot.py            обычная проверка
    python wb_price_bot.py --test     тестовое сообщение + проверка первого товара
    python wb_price_bot.py --doctor   диагностика: какой эндпоинт WB отвечает и как
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("WB_CONFIG") or os.path.join(ROOT, "config.json")
STATE_PATH = os.environ.get("WB_STATE") or os.path.join(ROOT, "state.json")
HISTORY_DIR = os.path.join(ROOT, "history")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ENDPOINT_TEMPLATES = [
    "https://card.wb.ru/cards/v4/detail?appType=1&curr=rub&dest={dest}&spp={spp}&lang=ru&nm={nm}",
    "https://u-card.wb.ru/cards/v4/detail?appType=1&curr=rub&dest={dest}&spp={spp}&lang=ru&nm={nm}",
    "https://card.wb.ru/cards/v2/detail?appType=1&curr=rub&dest={dest}&spp={spp}&lang=ru&nm={nm}",
    "https://card.wb.ru/cards/detail?appType=1&curr=rub&dest={dest}&spp={spp}&lang=ru&nm={nm}",
]

RUB = "\u20bd"
NBSP = "\u00a0"


# --------------------------------------------------------------------------
# Логирование
# --------------------------------------------------------------------------
def log(message: str, level: str = "INFO") -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} [{level}] {message}", flush=True)
    if level == "WARN":
        print(f"::warning::{message}", flush=True)
    elif level == "ERROR":
        print(f"::error::{message}", flush=True)


# --------------------------------------------------------------------------
# Форматирование
# --------------------------------------------------------------------------
def money(value: float) -> str:
    """1999.0 -> '1 999 ₽', 1299.5 -> '1 299,50 ₽'."""
    normalized = round(float(value), 2)
    if abs(normalized - round(normalized)) < 0.005:
        text = f"{int(round(normalized)):,}".replace(",", NBSP)
    else:
        text = f"{normalized:,.2f}".replace(",", NBSP).replace(".", ",")
    return f"{text}{NBSP}{RUB}"


def escape_html(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def build_opener() -> urllib.request.OpenerDirector:
    handlers = []
    proxy = (os.environ.get("WB_PROXY") or "").strip()
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


OPENER = build_opener()


def request_headers(cookie: str) -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": "https://www.wildberries.ru",
        "Referer": "https://www.wildberries.ru/",
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------
def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit(f"Не найден config.json: {CONFIG_PATH}")
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
        config = json.load(fh)

    telegram = config.get("telegram") or {}
    settings = config.get("settings") or {}

    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or telegram.get("botToken") or "").strip()
    chat_id = str(os.environ.get("TELEGRAM_CHAT_ID") or telegram.get("chatId") or "").strip()
    cookie = (os.environ.get("WB_COOKIE") or settings.get("cookie") or "").strip()

    settings["_token"] = token
    settings["_chat_id"] = chat_id
    settings["_cookie"] = cookie
    settings.setdefault("dest", -1257786)
    settings.setdefault("spp", 30)
    settings.setdefault("dropAlertPercent", 5)
    settings.setdefault("notifyNewMinimum", True)
    settings.setdefault("notifyCooldownMinutes", 180)
    settings.setdefault("priceUrlTemplate", "")

    items = [i for i in (config.get("items") or []) if isinstance(i, dict)]
    config["items"] = items
    config["settings"] = settings
    return config


def endpoints_for(nm: int, settings: dict) -> list:
    templates = []
    custom = (settings.get("priceUrlTemplate") or "").strip()
    if custom:
        templates.append(custom)
    templates.extend(ENDPOINT_TEMPLATES)

    urls = []
    for template in templates:
        urls.append(
            template.replace("{dest}", str(settings["dest"]))
            .replace("{spp}", str(settings["spp"]))
            .replace("{nm}", str(nm))
        )
    return urls


# --------------------------------------------------------------------------
# Wildberries
# --------------------------------------------------------------------------
def first_product(payload):
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        products = data.get("products")
        if isinstance(products, list) and products:
            return products[0]
    products = payload.get("products")
    if isinstance(products, list) and products:
        return products[0]
    return None


def extract_price(product: dict):
    product_kop = 0
    basic_kop = 0
    for size in product.get("sizes") or []:
        price = size.get("price") or {}
        value = int(price.get("product") or 0)
        if value > 0:
            product_kop = value
            basic_kop = int(price.get("basic") or 0)
            break
        total = int(price.get("total") or 0)
        if total > 0:
            product_kop = total
            break
    if product_kop <= 0:
        product_kop = int(product.get("salePriceU") or 0)
    if product_kop <= 0:
        product_kop = int(product.get("priceU") or 0)
    if basic_kop <= 0:
        basic_kop = int(product.get("priceU") or 0)
    return product_kop, basic_kop


def get_product(nm: int, settings: dict) -> dict:
    errors = []
    for url in endpoints_for(nm, settings):
        try:
            request = urllib.request.Request(url, headers=request_headers(settings["_cookie"]))
            with OPENER.open(request, timeout=25) as response:
                raw = response.read()
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            hint = ""
            if exc.code == 403:
                hint = " (доступ запрещён: нужен российский IP или WB_COOKIE)"
            errors.append(f"HTTP {exc.code}{hint}")
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
            continue

        product = first_product(payload)
        if not product:
            errors.append("товар не найден в ответе API (проверьте артикул)")
            continue

        product_kop, basic_kop = extract_price(product)
        if product_kop <= 0:
            errors.append("в ответе нет цены (возможно, товар распродан)")
            continue

        return {
            "nm": nm,
            "name": (product.get("name") or "").strip(),
            "brand": (product.get("brand") or "").strip(),
            "price": float(Decimal(product_kop) / Decimal(100)),
            "basic": float(Decimal(basic_kop) / Decimal(100)),
            "url": f"https://www.wildberries.ru/catalog/{nm}/detail.aspx",
            "endpoint": url.split("?")[0],
        }

    unique = list(dict.fromkeys(errors))
    raise RuntimeError("; ".join(unique))


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
def send_telegram(text: str, settings: dict) -> bool:
    token = settings["_token"]
    chat_id = settings["_chat_id"]
    if not token or not chat_id:
        log("Telegram не настроен: нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID", "WARN")
        log("Текст сообщения:\n" + strip_html(text))
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with OPENER.open(request, timeout=25) as response:
            answer = json.loads(response.read().decode("utf-8", errors="replace"))
        if answer.get("ok"):
            log("Сообщение отправлено в Telegram", "OK")
            return True
        log(f"Telegram ответил без ok: {answer}", "WARN")
        return False
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        log(f"Ошибка отправки в Telegram: HTTP {exc.code} {body}", "ERROR")
        return False
    except Exception as exc:  # noqa: BLE001
        log(f"Ошибка отправки в Telegram: {exc}", "ERROR")
        return False


# --------------------------------------------------------------------------
# Состояние
# --------------------------------------------------------------------------
def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        log(f"Не удалось прочитать state.json, начинаю заново: {exc}", "WARN")
        return {}


def save_state(state: dict) -> None:
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception as exc:  # noqa: BLE001
        log(f"Не удалось сохранить state.json: {exc}", "ERROR")


def append_history(nm: int, price: float) -> None:
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        path = os.path.join(HISTORY_DIR, f"{nm}.csv")
        new_file = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as fh:
            if new_file:
                fh.write("timestamp;price\n")
            fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')};{price:.2f}\n")
    except Exception as exc:  # noqa: BLE001
        log(f"Не удалось записать историю цен: {exc}", "WARN")


# --------------------------------------------------------------------------
# Уведомление
# --------------------------------------------------------------------------
def build_message(reason: str, product: dict, last_price: float, target: float, new_min: float) -> str:
    emoji = {
        "target": "\U0001F3AF",
        "drop": "\U0001F4C9",
        "min": "\U0001F3C6",
    }.get(reason, "\U0001F514")
    title = {
        "target": "Цена достигла цели!",
        "drop": "Цена снизилась!",
        "min": "Новая минимальная цена!",
    }.get(reason, "Изменение цены")

    price = product["price"]
    lines = [f"<b>{emoji} {title}</b>", ""]
    lines.append(escape_html(product["name"] or f"Товар {product['nm']}"))
    if product["brand"]:
        lines.append(escape_html("Бренд: " + product["brand"]))
    lines.append("")

    price_line = f"Цена: <b>{money(price)}</b>"
    if last_price > 0 and abs(last_price - price) >= 0.01:
        delta = price - last_price
        delta_pct = round(delta / last_price * 100, 1)
        sign = "" if delta < 0 else "+"
        price_line += f" (было {money(last_price)}, {sign}{str(delta_pct).replace('.', ',')}%)"
    lines.append(price_line)

    if product["basic"] > price:
        discount = round((1 - price / product["basic"]) * 100)
        lines.append(f"Без скидки: {money(product['basic'])} (-{discount}%)")
    if target > 0:
        lines.append(f"Ваша цель: {money(target)}")
    if new_min > 0:
        lines.append(f"Минимум за всё время: {money(new_min)}")

    lines.extend(["", f'<a href="{product["url"]}">Открыть на Wildberries</a>'])
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Основная проверка
# --------------------------------------------------------------------------
def check_items(config: dict, state: dict):
    settings = config["settings"]
    drop_percent = float(settings["dropAlertPercent"])
    notify_new_min = bool(settings["notifyNewMinimum"])
    cooldown = float(settings["notifyCooldownMinutes"])
    now = time.time()

    rows = []
    enabled = 0
    failed = 0

    for item in config["items"]:
        try:
            nm = int(item.get("nm") or 0)
        except (TypeError, ValueError):
            log(f"Пропущен товар с некорректным nm: {item.get('nm')!r}", "WARN")
            continue
        if nm <= 0:
            log(f"Пропущен товар с некорректным nm: {item.get('nm')!r}", "WARN")
            continue
        if item.get("enabled") is False:
            log(f"Товар {nm} отключён (enabled = false)")
            continue

        enabled += 1
        display_name = str(item.get("name") or f"Товар {nm}")
        target = float(item.get("targetPrice") or 0)

        prev = state.get(str(nm)) or {}
        last_price = float(prev.get("lastPrice") or 0)
        min_price = float(prev.get("minPrice") or 0)
        last_notify_unix = int(prev.get("lastNotifyUnix") or 0)
        last_notify_price = float(prev.get("lastNotifyPrice") or 0)

        log(f"Проверяю {nm} ({display_name})...")
        try:
            product = get_product(nm, settings)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log(f"{nm}: ошибка получения цены — {exc}", "ERROR")
            rows.append({"nm": nm, "price": "—", "target": "—", "status": "ошибка"})
            continue

        price = product["price"]
        if product["name"]:
            display_name = product["name"]
        append_history(nm, price)
        log(f"{nm}: цена {money(price)}")

        reasons = []
        if target > 0 and price <= target:
            reasons.append("target")
        if drop_percent > 0 and last_price > 0 and price <= last_price * (1 - drop_percent / 100):
            reasons.append("drop")
        if notify_new_min and min_price > 0 and price < min_price:
            reasons.append("min")

        new_min = price if (min_price <= 0 or price < min_price) else min_price

        should_notify = bool(reasons)
        status = "уведомление" if should_notify else "без изменений"

        if should_notify and cooldown > 0 and last_notify_unix > 0:
            minutes_since = (now - last_notify_unix) / 60
            if minutes_since < cooldown and price >= last_notify_price:
                should_notify = False
                status = "пауза (недавно уведомляли)"

        state[str(nm)] = {
            "title": display_name,
            "lastPrice": price,
            "minPrice": new_min,
            "lastCheckUnix": int(now),
            "lastNotifyUnix": int(now) if should_notify else last_notify_unix,
            "lastNotifyPrice": price if should_notify else last_notify_price,
            "lastEndpoint": product["endpoint"],
        }
        save_state(state)

        if should_notify:
            message = build_message(reasons[0], product, last_price, target, new_min)
            send_telegram(message, settings)

        rows.append(
            {
                "nm": nm,
                "price": money(price),
                "target": money(target) if target > 0 else "—",
                "status": status,
            }
        )

    save_state(state)
    return rows, enabled, failed


def write_step_summary(rows) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or not rows:
        return
    lines = ["| Артикул | Цена | Цель | Статус |", "|---|---|---|---|"]
    for row in rows:
        lines.append(f"| {row['nm']} | {row['price']} | {row['target']} | {row['status']} |")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# Диагностика
# --------------------------------------------------------------------------
def doctor(config: dict) -> int:
    settings = config["settings"]
    nm = 0
    for item in config["items"]:
        try:
            candidate = int(item.get("nm") or 0)
        except (TypeError, ValueError):
            continue
        if candidate > 0 and item.get("enabled") is not False:
            nm = candidate
            break
    if not nm:
        env_nm = os.environ.get("WB_NM")
        nm = int(env_nm) if env_nm and env_nm.isdigit() else 0

    print(f"Python: {sys.version.split()[0]}")
    print(f"Конфиг: {CONFIG_PATH}")
    print(f"Прокси: {'да' if os.environ.get('WB_PROXY') else 'нет'}")
    print(f"Cookie: {'да' if settings['_cookie'] else 'нет'}")
    print(f"Telegram token: {'задан' if settings['_token'] else 'НЕ задан'}")
    print("")

    if not nm:
        print("Нет товара с заполненным nm — диагностика эндпоинтов пропущена.")
        return 0

    print(f"Проверяю артикул {nm}\n")
    for url in endpoints_for(nm, settings):
        host = url.split("?")[0]
        try:
            request = urllib.request.Request(url, headers=request_headers(settings["_cookie"]))
            with OPENER.open(request, timeout=20) as response:
                raw = response.read()
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            product = first_product(payload)
            if product:
                product_kop, _ = extract_price(product)
                print(f"  OK   {host}: {product_kop / 100:.2f} RUB, {product.get('name', '')}")
            else:
                print(f"  OK   {host}: ответ получен, но товара нет в ответе")
        except urllib.error.HTTPError as exc:
            print(f"  FAIL {host}: HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL {host}: {type(exc).__name__}: {exc}")
    return 0


# --------------------------------------------------------------------------
# Точка входа
# --------------------------------------------------------------------------
def main(argv) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

    config = load_config()
    mode = (os.environ.get("WB_MODE") or "run").strip().lower()
    if "--doctor" in argv:
        mode = "doctor"
    elif "--test" in argv:
        mode = "test"

    if mode == "doctor":
        return doctor(config)

    state = load_state()

    if mode == "test":
        log("Режим test: проверка Telegram и настроек", "INFO")
        send_telegram("<b>WB Price Bot</b>\nТестовое сообщение: уведомления настроены.", config["settings"])

    rows, enabled, failed = check_items(config, state)
    write_step_summary(rows)

    if rows:
        print("")
        for row in rows:
            print(f"  {row['nm']:<12} {row['price']:<12} цель: {row['target']:<12} {row['status']}")

    if enabled > 0 and failed == enabled:
        log(f"Все товары ({enabled}) не удалось проверить — смотрите ошибки выше.", "ERROR")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
