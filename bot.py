"""
Bybit OTO Bot (One-Triggers-Other)
Продаёт по SELL_PRICE, затем автоматически покупает по BUY_PRICE

Установка:
    pip install pybit python-dotenv requests

Запуск:
    python bot.py
"""

import os
import math
import time
import uuid
import logging
import requests
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv
from pybit.unified_trading import HTTP

# ─── Загрузка конфига ─────────────────────────────────────────────────────────
load_dotenv()

API_KEY    = os.getenv("BYBIT_API_KEY")
API_SECRET = os.getenv("BYBIT_API_SECRET")
SYMBOL     = os.getenv("SYMBOL", "TONUSDT")
TG_TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Числовые параметры парсим с защитой — если в .env опечатка,
# validate_config() даст понятную ошибку вместо некрасивого краша
def _parse_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float("nan")  # validate_config поймает это

SELL_PRICE = _parse_float("SELL_PRICE", 1.325)
BUY_PRICE  = _parse_float("BUY_PRICE",  1.310)
QUANTITY   = _parse_float("QUANTITY",   100.0)

# ─── Логирование ──────────────────────────────────────────────────────────────
log = logging.getLogger("oto_bot")
log.setLevel(logging.INFO)
fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s")
_fh = RotatingFileHandler("bot.log", maxBytes=5*1024*1024, backupCount=3, encoding="utf-8")
_fh.setFormatter(fmt)
_sh = logging.StreamHandler()
_sh.setFormatter(fmt)
log.addHandler(_fh)
log.addHandler(_sh)


# ─── Утилиты ──────────────────────────────────────────────────────────────────
def notify(msg: str):
    """Логирует + шлёт в Telegram если настроен."""
    log.info(msg)
    if TG_TOKEN and TG_CHAT_ID:
        try:
            url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
            requests.post(
                url,
                json={"chat_id": TG_CHAT_ID, "text": f"🤖 {msg}"},
                timeout=5
            )
        except Exception as e:
            log.warning(f"Telegram недоступен: {e}")


# ─── Классификация ошибок Bybit ───────────────────────────────────────────────
FATAL_CODES = {
    10003,  # Неверный API ключ
    10004,  # Неверная подпись
    10005,  # Нет прав доступа
    10006,  # Превышен лимит IP
    110007, # Недостаточно баланса
    110013, # Неверный символ
    110017, # Неверное количество
    110018, # Неверная цена
    170140, # Сумма ордера ниже минимально допустимой
}


def safe_api_call(func, *args, retries: int = 3, delay: int = 5, **kwargs):
    """
    Вызывает API с повторными попытками при сетевых ошибках.
    При фатальных ошибках Bybit (неверный ключ, нет баланса) — падает сразу.
    """
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            resp = func(*args, **kwargs)
            ret_code = resp.get("retCode", 0)
            if ret_code != 0:
                ret_msg = resp.get("retMsg", "Unknown error")
                err = ValueError(f"Bybit ошибка {ret_code}: {ret_msg}")
                if ret_code in FATAL_CODES:
                    raise RuntimeError(f"[FATAL] Bybit ошибка {ret_code}: {ret_msg}") from err
                raise err  # повторяем ниже

            return resp

        except RuntimeError:
            raise  # фатальные пробрасываем сразу
        except Exception as e:
            last_error = e
            log.warning(f"Попытка {attempt}/{retries} не удалась: {e}")
            if attempt < retries:
                time.sleep(delay * attempt)  # 5с, 10с, 15с

    raise RuntimeError(f"API вызов провалился после {retries} попыток. Последняя ошибка: {last_error}")


def _fmt_qty(qty: float) -> str:
    """
    Форматирует количество для Bybit.
    100.0 → "100", 0.00123 → "0.00123"
    Избегаем "100.0" или "1e-05" которые биржа может отклонить.
    """
    return f"{qty:g}"


def _fmt_price(price: float) -> str:
    """
    Форматирует цену для Bybit без потери точности.
    1.325 → "1.325", 88888.1 → "88888.1"
    str(float) иногда даёт "1.3249999999" из-за IEEE754 — этот метод надёжнее.
    """
    formatted = f"{price:.10f}".rstrip("0").rstrip(".")
    return formatted
def validate_config():
    errors = []
    if not API_KEY or "вставь" in API_KEY:
        errors.append("BYBIT_API_KEY не задан в .env")
    if not API_SECRET or "вставь" in API_SECRET:
        errors.append("BYBIT_API_SECRET не задан в .env")

    # Проверяем что числа распарсились нормально (не nan от кривого .env)
    if math.isnan(SELL_PRICE):
        errors.append("SELL_PRICE в .env не является числом")
    if math.isnan(BUY_PRICE):
        errors.append("BUY_PRICE в .env не является числом")
    if math.isnan(QUANTITY):
        errors.append("QUANTITY в .env не является числом")

    # Логические проверки только если числа валидны
    if not any("не является числом" in e for e in errors):
        if SELL_PRICE <= BUY_PRICE:
            errors.append(f"SELL_PRICE ({SELL_PRICE}) должна быть ВЫШЕ BUY_PRICE ({BUY_PRICE})")
        if QUANTITY <= 0:
            errors.append("QUANTITY должно быть > 0")

    if errors:
        for e in errors:
            log.error(f"❌  {e}")
        raise SystemExit("Исправь .env и перезапусти бота.")


# ─── Проверка баланса ─────────────────────────────────────────────────────────
def check_balance(session: HTTP):
    """Проверяет что на балансе достаточно монет для продажи."""
    log.info("Проверяю баланс...")

    resp = safe_api_call(session.get_wallet_balance, accountType="UNIFIED")
    coins = resp.get("result", {}).get("list", [{}])[0].get("coin", [])

    # Определяем базовую монету: TONUSDT → TON, BTCUSDT → BTC
    base_coin = SYMBOL.replace("USDT", "").replace("USDC", "")

    balance = 0.0
    for c in coins:
        if c.get("coin") == base_coin:
            # Пробуем поля в порядке приоритета:
            # availableToWithdraw — свободный баланс (обычный аккаунт)
            # walletBalance — полный баланс (маржинальный/unified аккаунт)
            raw = (
                c.get("availableToWithdraw")
                or c.get("availableToBorrow")
                or c.get("walletBalance")
                or 0
            )
            balance = float(raw)
            log.info(f"Поля баланса {base_coin}: "
                     f"availableToWithdraw={c.get('availableToWithdraw')}, "
                     f"walletBalance={c.get('walletBalance')}")
            break

    log.info(f"Баланс {base_coin}: {balance:.6f} | Нужно: {QUANTITY:.6f}")

    if balance < QUANTITY:
        raise RuntimeError(
            f"Недостаточно {base_coin}! Есть: {balance:.6f}, нужно: {QUANTITY:.6f}"
        )

    log.info("✅ Баланс достаточен.")


# ─── Создание ордера ──────────────────────────────────────────────────────────
def place_order(session: HTTP, side: str, price: float) -> str:
    """
    Создаёт лимитный ордер. Возвращает orderId.

    Использует orderLinkId (UUID) — уникальный клиентский ID.
    Если сеть упала ПОСЛЕ того как Bybit принял ордер, но ДО того как мы
    получили ответ, повторный вызов вернёт тот же ордер вместо дубликата.
    """
    label = "ПРОДАЖУ" if side == "Sell" else "ПОКУПКУ"
    client_order_id = str(uuid.uuid4())[:36]  # уникальный ID для этого ордера

    log.info(f"Создаю ордер на {label}: {QUANTITY} {SYMBOL} по {price} (linkId: {client_order_id})")

    resp = safe_api_call(
        session.place_order,
        category="spot",
        symbol=SYMBOL,
        side=side,
        orderType="Limit",
        qty=_fmt_qty(QUANTITY),       # "100" вместо "100.0"
        price=_fmt_price(price),      # "1.325" без IEEE754 мусора
        timeInForce="GTC",
        orderLinkId=client_order_id
    )

    result = resp.get("result")
    if not result or not result.get("orderId"):
        raise RuntimeError(f"Bybit не вернул orderId. Ответ: {resp}")

    order_id = result["orderId"]
    notify(
        f"✅ Ордер на {label} создан\n"
        f"Символ: {SYMBOL} | Цена: {price} | Объём: {QUANTITY}\n"
        f"ID: {order_id}"
    )
    return order_id


# ─── Статус ордера ────────────────────────────────────────────────────────────
def get_order_status(session: HTTP, order_id: str) -> str:
    """
    Возвращает статус ордера.
    Активные ордера → get_open_orders
    Завершённые/отменённые → get_order_history
    """
    # 1. Смотрим среди открытых (пока ждём исполнения — ордер здесь)
    resp = safe_api_call(
        session.get_open_orders,
        category="spot",
        orderId=order_id
    )
    orders = resp.get("result", {}).get("list", [])
    if orders:
        return orders[0]["orderStatus"]

    # 2. Не нашли среди открытых → исполнен или отменён, смотрим историю
    resp = safe_api_call(
        session.get_order_history,
        category="spot",
        orderId=order_id
    )
    orders = resp.get("result", {}).get("list", [])
    if orders:
        return orders[0]["orderStatus"]

    # 3. Нигде не найден — реальная проблема
    raise RuntimeError(f"Ордер {order_id} не найден ни в открытых, ни в истории")


# ─── Ожидание исполнения ──────────────────────────────────────────────────────
def wait_for_fill(session: HTTP, order_id: str, check_interval: int = 10) -> bool:
    """
    Ждёт пока ордер исполнится (Filled) или будет отменён.
    Возвращает True если исполнен, False если отменён.
    """
    log.info(f"Жду исполнения ордера {order_id}...")
    last_status = None

    while True:
        try:
            status = get_order_status(session, order_id)

            # Логируем только при изменении статуса (не спамим)
            if status != last_status:
                log.info(f"Статус [{order_id}]: {status}")
                last_status = status

            if status == "Filled":
                return True

            if status in ("Cancelled", "Rejected", "Deactivated"):
                notify(f"⚠️ Ордер {order_id} остановлен (статус: {status})")
                return False

            # PartiallyFilled и New — продолжаем ждать

        except RuntimeError:
            # Фатальная ошибка API — пробрасываем наверх
            raise
        except Exception as e:
            # Временная сетевая ошибка — логируем и продолжаем
            log.warning(f"Ошибка проверки статуса: {e}. Повтор через {check_interval}с...")

        time.sleep(check_interval)


# ─── Главная логика ───────────────────────────────────────────────────────────
def run():
    validate_config()

    # Расчёт ожидаемой прибыли с комиссиями
    fee_rate   = 0.001  # 0.1% стандартная комиссия Bybit
    sell_total = SELL_PRICE * QUANTITY
    buy_total  = BUY_PRICE  * QUANTITY
    net_profit = (sell_total * (1 - fee_rate)) - (buy_total * (1 + fee_rate))

    notify(
        f"🚀 Бот запущен\n"
        f"Пара: {SYMBOL} | Объём: {QUANTITY}\n"
        f"Продажа: {SELL_PRICE} = {sell_total:.2f} USDT\n"
        f"Покупка: {BUY_PRICE}  = {buy_total:.2f} USDT\n"
        f"Прибыль (с учётом комиссий 0.1%): ~{net_profit:.3f} USDT"
    )

    session = HTTP(
        api_key=API_KEY,
        api_secret=API_SECRET,
        recv_window=10000  # допуск рассинхрона часов: 10 сек
    )

    # Шаг 0: Проверяем баланс ДО создания ордеров
    check_balance(session)

    # Шаг 1: Ордер на продажу
    sell_id = place_order(session, "Sell", SELL_PRICE)

    # Шаг 2: Ждём продажи
    if not wait_for_fill(session, sell_id):
        notify("🛑 Бот остановлен: ордер на продажу был отменён.")
        return

    notify(f"💰 ПРОДАЖА исполнена по {SELL_PRICE}!")

    # Шаг 3: USDT теперь на балансе — ставим покупку
    buy_id = place_order(session, "Buy", BUY_PRICE)

    # Шаг 4: Ждём покупки
    if wait_for_fill(session, buy_id):
        notify(
            f"🎯 Цикл завершён!\n"
            f"Продал: {SELL_PRICE} | Купил: {BUY_PRICE}\n"
            f"Прибыль: ~{net_profit:.3f} USDT"
        )
    else:
        notify("⚠️ Ордер на покупку был отменён. Проверь баланс USDT вручную.")

    log.info("Бот завершил работу.")


# ─── Точка входа ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        notify("⛔ Бот остановлен вручную (Ctrl+C)")
    except SystemExit:
        pass  # Ошибки конфига уже залогированы в validate_config
    except Exception as e:
        notify(f"💥 Критическая ошибка: {e}")
        log.exception("Полный стек ошибки:")
        raise