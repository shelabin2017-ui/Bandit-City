import base64
import hashlib
import hmac
import html
import logging
import secrets
import os
import random
import threading
import time
from pathlib import Path

import requests
import vk_api
from dotenv import load_dotenv
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.longpoll import VkLongPoll, VkEventType

from db import Database
from game import Game
from v5 import bridge as v5
from admin_panel import AdminPanel
from roles import RoleManager
from role_ui import RoleUI
from release import announce_new_release
from memorial import scheduled_memorial_worker
from keyboard_layout import normalize_rows, paginate_rows
from progression_system import Progression, DAILY_TASKS, WEEKLY_TASKS, parse_contract_code
from duel_system import DuelSystem

load_dotenv()
TOKEN = os.getenv("VK_TOKEN", "").strip()
GROUP_ID = int(os.getenv("GROUP_ID", "0") or 0)
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
BANDIT_LINK_SECRET = (os.getenv("BANDIT_LINK_SECRET") or "").strip()
if not TOKEN or not GROUP_ID:
    raise SystemExit("Заполни VK_TOKEN и GROUP_ID в .env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
db = Database(os.getenv("DB_PATH", "bandit.db"))
CAR_PROMO_INITIAL_STATE = db.ensure_car_promo_started()
if CAR_PROMO_INITIAL_STATE["active"]:
    logging.info(
        "Car promotion active: discount=%s%% ends_at=%s",
        CAR_PROMO_INITIAL_STATE["discount_percent"],
        CAR_PROMO_INITIAL_STATE["end_at"],
    )
roles = RoleManager(db)
roles.bootstrap_from_env()
for _legacy_uid in ADMIN_IDS:
    roles.ensure_player(_legacy_uid)
role_ui = RoleUI(roles)
game = Game(db, ADMIN_IDS)
progression = Progression(db)
duels = DuelSystem(db)
admin = AdminPanel(db, game, ADMIN_IDS, roles=roles, role_ui=role_ui)
session = vk_api.VkApi(token=TOKEN)
vk = session.get_api()
longpoll = VkLongPoll(session)

CARD_CACHE = {}
DONATION_ADMIN_SELECTED = {}
DONATION_TEMPLATE_PREVIEW = {}
KEYBOARD_PAGES = {}
TUTORIAL_ACTIVE = set()
CARD_DIR = Path(__file__).resolve().parent / "assets" / "cards"
INPUT_STATE = {}
MAINTENANCE_KEY = "maintenance_mode"
BROADCAST_COOLDOWN = 60
BROADCAST_LAST = {}
CAR_SHOWROOM_STATE = {}




def make_orbita_link(vk_id, nickname):
    """Create a short-lived Telegram deep link bound to VK ID and exact game nickname."""
    if len(BANDIT_LINK_SECRET) < 32:
        return None
    normalized = " ".join(str(nickname or "").split()).casefold()
    if not 3 <= len(normalized) <= 20:
        return None
    expires = int(time.time()) + 900
    nonce = secrets.token_hex(8)
    message = "bc1|{}|{}|{}|{}".format(int(vk_id), expires, nonce, normalized).encode("utf-8")
    signature = base64.urlsafe_b64encode(
        hmac.new(BANDIT_LINK_SECRET.encode("utf-8"), message, hashlib.sha256).digest()[:9]
    ).decode("ascii").rstrip("=")
    payload = "bc1_{}_{}_{}_{}".format(int(vk_id), expires, nonce, signature)
    if len(payload) > 64:
        return None
    return "https://t.me/venusjupiter_bot?start=" + payload

def money(n):
    return f"${int(n):,}".replace(",", " ")


def set_state(uid, mode, **data):
    INPUT_STATE[uid] = {"mode": mode, **data}


def clear_state(uid):
    INPUT_STATE.pop(uid, None)


def maintenance_enabled():
    try:
        return str(db.get_setting(MAINTENANCE_KEY) or "0") == "1"
    except Exception:
        return False


def build_keyboard(rows):
    k = VkKeyboard(one_time=False)
    clean = normalize_rows(rows)
    if len(clean) > 10:
        # Defensive fallback for any caller bypassing send() pagination.
        logging.error("Keyboard passed directly with %s rows; rendering first safe page", len(clean))
        clean = paginate_rows(clean)[0]
    for ri, row in enumerate(clean):
        for label in row:
            low = label.lower()
            if "назад" in low or "главное меню" in low:
                color = VkKeyboardColor.SECONDARY
            elif any(x in low for x in ("купить", "бонус", "подтверд", "положить", "снять", "перевод")):
                color = VkKeyboardColor.POSITIVE
            elif any(x in low for x in ("казино", "удалить", "заблок", "сброс")):
                color = VkKeyboardColor.NEGATIVE
            else:
                color = VkKeyboardColor.PRIMARY
            k.add_button(label, color)
        if ri < len(clean) - 1:
            k.add_line()
    return k


def _send_raw(user_id, text, rows=None, attachment=None):
    payload = {"user_id": user_id, "random_id": random.randint(1, 2_147_483_647), "message": str(text)}
    if rows:
        payload["keyboard"] = rows.get_keyboard() if isinstance(rows, VkKeyboard) else build_keyboard(rows).get_keyboard()
    if attachment:
        payload["attachment"] = attachment
    try:
        vk.messages.send(**payload)
    except Exception:
        logging.exception("VK messages.send failed (user_id=%s, keyboard=%s)", user_id, bool(payload.get("keyboard")))
        raise


def send(user_id, text, rows=None, attachment=None):
    """Send a VK-safe keyboard; long menus get real pages instead of lost buttons."""
    uid = int(user_id)
    if not rows or isinstance(rows, VkKeyboard):
        KEYBOARD_PAGES.pop(uid, None)
        _send_raw(uid, text, rows, attachment)
        return

    pages = paginate_rows(rows)
    if len(pages) <= 1:
        KEYBOARD_PAGES.pop(uid, None)
        _send_raw(uid, text, pages[0] if pages else None, attachment)
        return

    KEYBOARD_PAGES[uid] = {
        "text": str(text),
        "pages": pages,
        "attachment": attachment,
        "page": 0,
    }
    _send_keyboard_page(uid, 0)


def _send_keyboard_page(user_id, page_index):
    state = KEYBOARD_PAGES.get(int(user_id))
    if not state:
        send(user_id, "🏙️ Вернулись в главное меню.", main_kb(user_id))
        return
    pages = state["pages"]
    index = max(0, min(int(page_index), len(pages) - 1))
    state["page"] = index
    page_text = "{}\n\n📄 Страница меню: {}/{}".format(state["text"], index + 1, len(pages))
    _send_raw(user_id, page_text, pages[index], state["attachment"])


def handle_keyboard_paging(user_id, text):
    """Return True when a pagination control was handled."""
    if text not in ("➡️ Далее меню", "⬅️ Назад меню"):
        return False
    state = KEYBOARD_PAGES.get(int(user_id))
    if not state:
        send(user_id, "⌨️ Это меню уже закрыто. Открой нужный раздел заново.", main_kb(user_id))
        return True
    step = 1 if text == "➡️ Далее меню" else -1
    _send_keyboard_page(user_id, state["page"] + step)
    return True

def card_key(text):
    t = str(text).lower()
    if any(x in t for x in ("админ", "admin", "статист", "управлен")):
        return "admin"
    if any(x in t for x in ("магазин", "оруж", "одежд", "предмет", "снаряж")):
        return "shop"
    if any(x in t for x in ("профил", "создател", "личное дело")):
        return "profile"
    if any(x in t for x in ("авто", "гараж", "машин", "автосалон")):
        return "garage"
    if any(x in t for x in ("промокод", "promo")):
        return "promo"
    if any(x in t for x in ("ивент", "midnight", "событ", "задани", "награда")):
        return "event"
    if any(x in t for x in ("работ", "професси", "карьер")):
        return "work"
    if any(x in t for x in ("бизнес", "предприят", "склад")):
        return "business"
    if any(x in t for x in ("казино", "рулет", "слот", "кости")):
        return "casino"
    if any(x in t for x in ("бонус", "ежеднев")):
        return "bonus"
    if any(x in t for x in ("рейтинг", "топ игрок")):
        return "rating"
    if any(x in t for x in ("игрок", "друз", "перевод", "телефон")):
        return "players"
    if any(x in t for x in ("настрой", "уведомлен")):
        return "settings"
    return "main"

def upload_card(user_id, key):
    """Upload SVG cards when possible; fall back to bundled PNG/JPEG assets."""
    try:
        cache_key = str(key)
        source = None
        svg = CARD_DIR / (cache_key + ".svg")

        if key == "profile":
            player = db.get_or_create_user(user_id)
            profile_template = CARD_DIR / "profile.svg"
            if player and profile_template.exists():
                appearance = db.appearance(player["id"])
                cache_key = "profile-player-{}-{}".format(user_id, int(appearance["updated_at"]))
                svg = CARD_DIR / (cache_key + ".svg")
                if (not svg.exists()) or svg.stat().st_mtime < profile_template.stat().st_mtime:
                    base = profile_template.read_text(encoding="utf-8")
                    slots = [
                        ("ГОЛОВА", appearance["head"]), ("ВЕРХ", appearance["clothes"]),
                        ("АКСЕССУАР", appearance["accessory"]), ("БРЮКИ", appearance["pants"]),
                        ("ОБУВЬ", appearance["shoes"]), ("ВОЛОСЫ", appearance["hair"]),
                    ]
                    lines = [
                        '<g font-family="Arial,sans-serif" font-weight="700">',
                        '<rect x="720" y="360" width="410" height="205" rx="20" fill="#05090e" fill-opacity=".86" stroke="#78bfff" stroke-opacity=".9"/>',
                        '<text x="750" y="395" font-size="19" letter-spacing="2" fill="#78bfff">ЭКИПИРОВКА ПЕРСОНАЖА</text>',
                    ]
                    y = 430
                    for label, value in slots:
                        value = html.escape(str(value or "не надето"))[:30]
                        lines.append('<text x="750" y="{}" font-size="16" fill="#d8e2e8">{}:</text>'.format(y, label))
                        lines.append('<text x="900" y="{}" font-size="16" fill="#ffffff">{}</text>'.format(y, value))
                        y += 23
                    lines.append("</g>")
                    svg.write_text(base.replace("</svg>", "".join(lines) + "</svg>"), encoding="utf-8")

        # SVG remains preferred so dynamic profile equipment and the existing design are retained.
        png = CARD_DIR / (cache_key + ".png")
        if svg.exists():
            try:
                import cairosvg
                if not png.exists() or png.stat().st_mtime < svg.stat().st_mtime:
                    cairosvg.svg2png(url=str(svg), write_to=str(png), output_width=1200, output_height=630)
                source = png
            except Exception:
                logging.exception("SVG card rendering failed for %s; trying static asset", key)

        if source is None:
            candidates = {
                "profile": ["profile-source.jpeg", "profile-source.jpg", "profile.png", "profile.jpg", "main.png"],
                "garage": ["garage-source.jpeg", "garage-source.jpg", "garage.png", "garage.jpg"],
                "main": ["main.png", "main.jpg", "main.jpeg"],
                "shop": ["shop.png", "shop.jpg", "shop.jpeg"],
                "admin": ["admin.png", "admin.jpg", "admin.jpeg"],
            }.get(str(key), [str(key) + ".png", str(key) + ".jpg", str(key) + ".jpeg"])
            source = next((CARD_DIR / name for name in candidates if (CARD_DIR / name).is_file()), None)
        if source is None or not source.is_file():
            logging.warning("No usable card asset found for key=%s in %s", key, CARD_DIR)
            return None

        stat = source.stat()
        cache_key = "{}-{}-{}".format(key, source.name, int(stat.st_mtime))
        if cache_key in CARD_CACHE:
            return CARD_CACHE[cache_key]

        upload = vk.photos.getMessagesUploadServer(peer_id=user_id)
        with source.open("rb") as fh:
            response = requests.post(upload["upload_url"], files={"photo": fh}, timeout=(5, 15)).json()
        saved = vk.photos.saveMessagesPhoto(server=response["server"], photo=response["photo"], hash=response["hash"])
        photo = saved[0]
        attachment = "photo{}_{}".format(photo["owner_id"], photo["id"])
        CARD_CACHE[cache_key] = attachment
        return attachment
    except Exception:
        logging.exception("Не удалось сформировать карточку %s", key)
        return None

def release_card_attachment():
    """Upload the cinematic release card once and reuse its VK attachment in the broadcast."""
    try:
        with db.connect() as conn:
            row = conn.execute("SELECT vk_id FROM users WHERE banned=0 ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        return upload_card(int(row["vk_id"]), "release")
    except Exception:
        logging.exception("Не удалось подготовить карточку анонса")
        return None


def send_card(user_id, text, rows=None, key=None):
    # Для служебных экранов оставляем обычный текст; игровые разделы
    # могут явно указать ключ карточки, чтобы короткий ответ не выбрал main.svg.
    t = str(text).lower()
    if key is None and ("админ" in t or "настройки" in t or "технический режим" in t):
        send(user_id, text, rows)
        return
    send(user_id, text, rows, upload_card(user_id, key or card_key(text)))


def kb_main(is_admin=False, panel_label="👑 Админ-панель"):
    # Главный экран: максимум 10 рядов VK, пары сгруппированы по смыслу.
    # Дополнительные функции вынесены в «📚 Ещё», длинные меню листаются.
    return [
        ["👤 Профиль", "📊 Мой статус"],
        ["💼 Работа", "🏢 Бизнес"],
        ["🚗 Авто", "🛒 Магазин"],
        ["🏦 Банк", "🎰 Казино"],
        ["👥 Игроки", "📱 Телефон"],
        ["⚔️ Дуэли"],
        ["🏆 Рейтинг", "🏆 Достижения"],
        ["🎯 Миссии", "🎁 Бонус"],
        ["🌆 События города", "🎒 Инвентарь"],
        ["🍔 Потребности", "📩 СМС"],
        ["📚 Ещё", panel_label] if is_admin else ["📚 Ещё"],
        ["🤝 ORBITA × BANDIT CITY"],
    ]


def kb_gang():
    return [
        ["➕ Создать банду", "🔑 Вступить по коду"],
        ["💰 Внести в казну", "👑 Передать лидерство"],
        ["🚪 Выйти из банды"],
        ["🏙️ Главное меню"],
    ]


def kb_more(uid=None):
    rows = [
        ["📖 Сюжет"],
        ["📅 Контракты", "🏴 Банды"],
        ["🏆 Ачивки", "🎟 Промокод"],
        ["⚙️ Настройки", "❓ Помощь"],
        ["👑 О создателе", "💎 Поддержать проект"],
        ["🌌 ORBITA · партнёр проекта"],
        ["🏙️ Главное меню"],
    ]
    # Показываем пролог только игрокам, которые ещё не завершили его.
    if uid is not None:
        player = db.get_or_create_user(int(uid))
        if not db.tutorial(player["id"])["completed"]:
            rows[0].append("📖 Сюжетный пролог")
    return rows


def donation_admin_ids():
    """Return legacy admins plus staff accounts with economy-management access."""
    recipients = set(ADMIN_IDS)
    try:
        recipients.update(
            int(staff.vk_id)
            for staff in roles.staff()
            if int(staff.role) >= 20
        )
    except Exception:
        logging.exception("Не удалось получить список сотрудников для уведомлений о донате")
    return recipients


def has_admin_access(uid):
    return int(uid) in ADMIN_IDS or roles.has(uid, "economy.manage")


def main_kb(uid):
    label = role_ui.main_button(uid)
    if label:
        return kb_main(True, label)
    if has_admin_access(uid):
        return kb_main(True)
    return kb_main(False)


TUTORIAL_BUTTONS = {
    0: ["👤 Профиль", "📊 Мой статус"],
    1: ["💼 Работа"],
    2: ["👤 Профиль", "📊 Мой статус"],
    3: ["💼 Работа", "🏢 Бизнес"],
    4: ["🚗 Авто", "🛒 Магазин"],
    5: ["🏦 Банк", "🎰 Казино"],
    6: ["👥 Игроки", "📱 Телефон"],
    7: ["🎯 Миссии", "🌆 События города"],
    8: ["🎒 Инвентарь", "🍔 Потребности", "📩 СМС"],
    9: ["🏆 Рейтинг", "🏆 Достижения", "🎁 Бонус"],
    10: ["📚 Ещё"],
    11: ["📖 Сюжет", "🎟 Промокод", "⚙️ Настройки", "❓ Помощь"],
    12: ["👑 О создателе"],
    13: [],
}


def tutorial_keyboard(user_id):
    progress = db.tutorial(user_id)
    step = min(int(progress["step"]), len(game.TUTORIAL) - 1)
    rows = [[label] for label in TUTORIAL_BUTTONS.get(step, [])]
    if step < len(game.TUTORIAL) - 1:
        rows.append(["➡️ Далее экскурсии"])
    else:
        rows.append(["🏁 Завершить экскурсию"])
    rows.append(["🏙️ Главное меню"])
    return rows


def has_staff_access(uid):
    return bool(role_ui.main_button(uid)) or has_admin_access(uid)


def kb_bank():
    return [["💵 Положить $10k", "💸 Снять $10k"], ["💵 Внести сумму", "💸 Снять сумму"], ["🏙️ Главное меню"]]


def kb_business():
    return [
        ["🏭 Купить аэропорт", "🏢 Мои бизнесы"],
        ["🏪 Купить киоск", "🚿 Купить автомойку"],
        ["☕ Купить кафе", "🔧 Купить СТО"],
        ["🚚 Купить логистику", "🏨 Купить отель"],
        ["💰 Снять доход", "📦 Склад"],
        ["📦 Пополнить склад", "ℹ️ Инфо"],
        ["🏙️ Главное меню"],
    ]


def kb_work(uid=None):
    rows = [
        ["🚕 Таксист", "🕵️ Федерал"],
        ["📦 Блок", "🔗 Рефка"],
        ["🛵 Курьер", "👷 Строитель"],
        ["🔧 Автомеханик", "🚑 Медик"],
        ["👨‍🍳 Повар", "⛏ Шахтёр"],
        ["🛡 Охранник", "💻 Разработчик"],
    ]
    # После завершения пролога кнопка не возвращается.
    if uid is not None:
        player = db.get_or_create_user(int(uid))
        if not db.tutorial(player["id"])["completed"]:
            rows.append(["📖 Сюжетный пролог"])
    rows.append(["🏙️ Главное меню"])
    return rows


def kb_auto():
    return [["🚙 Обычные", "🏎 Спорт"], ["🔥 Суперкары", "💿 Лоурайдеры"], ["🚘 Спецтранспорт", "🚘 Гараж"], ["🏙️ Главное меню"]]


def show_car_card(user_id, category, index, notice=None):
    """Render one car per message; navigation reuses the existing cached garage card."""
    cars = game.CARS.get(category, [])
    if not cars:
        send(user_id, "❌ В этой категории пока нет автомобилей.", kb_auto())
        return
    index = int(index) % len(cars)
    CAR_SHOWROOM_STATE[int(user_id)] = {"category": category, "index": index}
    model, speed, base_price = cars[index]
    promo = db.car_promo_status()
    price = (
        int(base_price) * (100 - promo["discount_percent"]) // 100
        if promo["active"] else int(base_price)
    )
    title = {
        "common": "🚙 ОБЫЧНЫЕ АВТО",
        "sport": "🏎 СПОРТИВНЫЕ АВТО",
        "super": "🔥 СУПЕРКАРЫ",
        "lowrider": "💿 ЛОУРАЙДЕРЫ",
        "special": "🚘 СПЕЦТРАНСПОРТ",
    }.get(category, "🚗 АВТОСАЛОН LOS SANTOS")
    lines = [title, "Автомобиль {} из {}".format(index + 1, len(cars)), "", "🚘 {}".format(model),
             "⚡ Скорость: {} км/мин".format(speed)]
    if promo["active"]:
        lines.extend([
            "💵 Обычная цена: {}".format(money(base_price)),
            "🔥 Акция −{}%: {}".format(promo["discount_percent"], money(price)),
            "⏳ Акция действует до: {}".format(time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(promo["end_at"]))),
        ])
    else:
        lines.append("💵 Цена: {}".format(money(base_price)))
    if notice:
        lines.extend(["", str(notice)])
    rows = []
    if len(cars) > 1:
        rows.append(["⬅️ Предыдущий автомобиль", "➡️ Следующий автомобиль"])
    rows.append(["🚗 Купить: " + model])
    rows.append(["🚘 К категориям", "🚘 Гараж"])
    rows.append(["🏙️ Главное меню"])
    send_card(user_id, "\n".join(lines), rows, key="garage")


def kb_casino():
    return [["🎲 Кости", "🎰 Слоты"], ["🎯 Рулетка", "🃏 Blackjack"], ["📊 Статистика казино"], ["🏙️ Главное меню"]]

def kb_phone():
    return [["👥 Контакты", "➕ Добавить контакт"], ["➖ Удалить контакт"], ["🤝 NPC города"], ["🏙️ Главное меню"]]

NPC_ACTION_BUTTONS = {
    "dealer": "💰 Сделка дилера",
    "fixer": "📜 Заказ фиксера",
    "mechanic": "🔧 Тюнинг авто",
    "informant": "🕵️ Слух информатора",
}


def kb_npc(code=None):
    if code in NPC_ACTION_BUTTONS:
        return [[NPC_ACTION_BUTTONS[code]], ["📱 Телефон"], ["🏙️ Главное меню"]]
    return [["💰 Дилер", "🕴️ Фиксер"], ["🔧 Механик", "🕵️ Информатор"], ["📱 Телефон"], ["🏙️ Главное меню"]]


def kb_settings():
    return [
        ["🎭 Изменить ник"],
        ["🏙️ Главное меню"],
    ]


def help_text():
    return (
        "❓ BANDIT CITY • БЫСТРАЯ ПОМОЩЬ\n\n"
        "🏙️ Добро пожаловать в Los Santos — город больших ставок, короткой памяти и длинных историй. Здесь можно начать с нуля, "
        "заработать имя, открыть бизнес и собрать собственный автопарк. "
        "Не знаешь, с чего начать? Выбирай раздел кнопками — город подскажет путь.\n\n"
        "💼 **Работа** — выбирай профессию, выходи на смены, зарабатывай деньги и опыт. Каждая смена расходует силы.\n"
        "🏢 **Бизнес** — открывай предприятия, пополняй склад и забирай накопленный доход. Без сырья дело остановится.\n"
        "🚗 **Авто** — выбирай машины и пополняй гараж.\n"
        "🛒 **Магазин** — покупай предметы и полезные вещи.\n"
        "🏦 **Банк** — храни часть капитала отдельно от наличных.\n"
        "🎰 **Казино** — испытывай удачу, помня о риске.\n"
        "👥 **Игроки** — знакомься, взаимодействуй и используй доступные действия.\n"
        "🎒 **Инвентарь** — используй еду и напитки, открывай подарочные боксы и управляй вещами кнопками под предметами.\n"
        "🎯 **Миссии и события** — выполняй цели и забирай награды.\n"
        "⚔️ **Дуэли** — вызови игрока или прими вызов через кнопки; ставка 1 000 $ с каждого.\n"
        "🤝 **ORBITA × BANDIT CITY** — открой партнёрский раздел кнопкой в главном меню; перейди в ORBITA и привяжи аккаунты ради одноразового бонуса +50 Орбит.\n"
        "📖 **Сюжет** — возвращайся к истории города, когда захочешь.\n"
        "🤝 **ORBITA × BANDIT CITY** — открой партнёрский раздел кнопкой в главном меню; перейди в ORBITA и привяжи аккаунты ради одноразового бонуса +50 Орбит.\n\n"
        "💬 В Los Santos даже простая сделка может иметь последствия. Если действие не сработало, открой нужный раздел и прочитай подсказку: "
        "бот объяснит, чего не хватает и что делать дальше.\n\n"
        "⌨️ Для опытных игроков доступны команды: /bank in SUM, /bank out SUM, "
        "/pay VK_ID SUM, /stock SUM, /top, /daily, /achievements, /ref."
    )


def creator_text():
    return (
        "👑 𝐀𝐍𝐃𝐑𝐄𝐘 𝐒𝐇𝐄𝐋𝐀𝐁𝐈𝐍 • СОЗДАТЕЛЬ BANDIT CITY\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🏙️ BANDIT CITY — город, который я создаю с нуля: мир, где работа становится капиталом, связи открывают двери, а решения формируют твою репутацию.\n"
        "🎮 Здесь работа превращается в капитал, капитал — в бизнес, "
        "а каждое решение становится частью твоей истории.\n\n"
        "👤 **Автор проекта:** Андрей Шелабин\n"
        "🛠️ **Роль:** идея, разработка и развитие игрового мира\n\n"
        "💬 BANDIT CITY задуман как живой криминальный город, а не набор кнопок: у действий есть цена, у решений — последствия, у игроков — собственная история. Я развиваю проект, добавляю механики, "
        "события и возможности, исправляю ошибки и прислушиваюсь к тому, "
        "чего не хватает игрокам. Город растёт шаг за шагом — вместе с вами.\n\n"
        "🖤 Спасибо каждому, кто заходит в игру, предлагает идеи и помогает "
        "делать проект лучше. Увидимся на улицах Los Santos!\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🔗 **Я В СОЦСЕТЯХ**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🌐 **VK** — новости, общение и обновления: "
        "[https://vk.ru/zeromer_offical|zeromer_offical]\n"
        "▶️ **YouTube** — видео и контент: @zeromertv\n"
        "🎵 **TikTok** — короткие ролики и моменты: @zeroshkayt\n"
        "✈️ **Telegram** — связь и сообщения: @zeroshka_greshnika\n"
        "📢 **Telegram-канал** — анонсы и новости проекта: "
        "[https://t.me/zeroshkaoff|zeroshkaoff]\n\n"
        "🏙️ BANDIT CITY — не просто игра. Это город, который мы развиваем."
    )


def process_input(uid, text):
    st = INPUT_STATE.get(uid)
    if not st:
        return False
    low = text.lower().strip()
    if low in ("отмена", "❌ отмена", "/cancel"):
        if st.get("mode") == "nickname_onboarding":
            send(uid, "🎭 Чтобы начать сюжетный пролог, сначала установи игровой ник. Введи ник от 3 до 20 символов.", [["❌ Отмена"]])
            return True
        clear_state(uid)
        send_card(uid, "❌ Операция отменена.", main_kb(uid))
        return True
    try:
        if st["mode"] == "bank_in":
            amount = int(text.replace(" ", ""))
            clear_state(uid)
            send(uid, game.bank(db.get_or_create_user(uid)["id"], "deposit", amount), kb_bank())
            return True
        if st["mode"] == "bank_out":
            amount = int(text.replace(" ", ""))
            clear_state(uid)
            send(uid, game.bank(db.get_or_create_user(uid)["id"], "withdraw", amount), kb_bank())
            return True
        if st["mode"] == "pay":
            p = text.split()
            target, amount = int(p[0]), int(p[1])
            clear_state(uid)
            send(uid, game.transfer(db.get_or_create_user(uid)["id"], target, amount), main_kb(uid))
            return True
        if st["mode"] in ("nickname", "nickname_onboarding"):
            import re

            nickname = " ".join(text.strip().split())

            if len(nickname) < 3 or len(nickname) > 20:
                send(uid, "❌ Ник должен содержать от 3 до 20 символов.\n\nПопробуй ещё раз.", [["❌ Отмена"]])
                return True

            if not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_ -]+", nickname):
                send(uid, "❌ В нике разрешены только буквы, цифры, пробел, _ и -.\n\nПопробуй ещё раз.", [["❌ Отмена"]])
                return True

            ok, message = db.set_nickname(db.get_or_create_user(uid)["id"], nickname)
            if ok:
                was_onboarding = st.get("mode") == "nickname_onboarding"
                clear_state(uid)
                if was_onboarding:
                    TUTORIAL_ACTIVE.add(int(uid))
                    send(uid, message + "\n\n📖 Начинается сюжетный пролог: ты освоишься в Los Santos, выполнишь первое дело и откроешь основные возможности города. Пролог проходится один раз.", [["📖 Начать пролог"]])
                else:
                    send_card(uid, message, kb_settings())
            else:
                send(uid, message, [["❌ Отмена"]])
            return True

        if st["mode"] == "phone_add":
            msg=game.phone_add(db.get_or_create_user(uid)["id"], int(text.replace(" ","")))
            clear_state(uid); send(uid,msg,kb_phone()); return True
        if st["mode"] == "phone_remove":
            msg=game.phone_remove(db.get_or_create_user(uid)["id"], int(text.replace(" ","")))
            clear_state(uid); send(uid,msg,kb_phone()); return True
        if st["mode"] == "stock":
            amount = int(text.replace(" ", ""))
            clear_state(uid)
            send(uid, game.refill_stock(db.get_or_create_user(uid)["id"], amount), kb_business())
            return True
        if st["mode"] in ("gang_create", "gang_join", "gang_donate", "gang_transfer"):
            value = " ".join(text.strip().split())
            mode = st["mode"]
            if mode == "gang_create":
                if not 3 <= len(value) <= 24:
                    send(uid, "Название банды должно содержать 3–24 символа. Попробуй ещё раз.", [["❌ Отмена"]])
                    return True
                command = "/gang create " + value
            elif mode == "gang_join":
                if not value or len(value) > 32:
                    send(uid, "Введи действующий код приглашения.", [["❌ Отмена"]])
                    return True
                command = "/gang join " + value
            elif mode == "gang_donate":
                try:
                    amount = int(value.replace(" ", ""))
                except ValueError:
                    send(uid, "Введи целую сумму для взноса в казну.", [["❌ Отмена"]])
                    return True
                if amount <= 0:
                    send(uid, "Сумма должна быть больше нуля.", [["❌ Отмена"]])
                    return True
                command = "/gang donate " + str(amount)
            else:
                if not value.isdigit():
                    send(uid, "Введи VK ID участника, которому передаёшь лидерство.", [["❌ Отмена"]])
                    return True
                command = "/gang transfer " + value
            clear_state(uid)
            user_id = db.get_or_create_user(uid)["id"]
            result = progression.gang_command(user_id, command)
            send(uid, result + "\n\n" + progression.gang_status(user_id), kb_gang())
            return True
        if st["mode"] in ("duel_challenge", "duel_accept"):
            value = text.strip()
            if not value.isdigit():
                send(uid, "Введи числовой VK ID игрока или ID вызова.", [["❌ Отмена"]])
                return True
            mode = st["mode"]
            clear_state(uid)
            if mode == "duel_challenge":
                result = duels.challenge(uid, int(value))
            else:
                result = duels.accept(uid, int(value))
            send(uid, result, [["⚔️ Дуэли"], ["🏙️ Главное меню"]])
            return True
        if st["mode"] == "donation_custom_details":
            from donation import create_request, get_request, public_request_code
            details = " ".join(text.strip().split())
            if len(details) < 5 or len(details) > 1000:
                send(uid, "Опиши заказ подробнее — от 5 до 1000 символов. Или нажми «❌ Отмена».", [["❌ Отмена"]])
                return True
            clear_state(uid)
            rid, msg = create_request(db, db.get_or_create_user(uid), st["service_label"], details=details)
            if not rid:
                send(uid, msg, [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
                return True
            send(uid, msg, [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
            for aid in donation_admin_ids():
                try:
                    send(aid, "📝 ИНДИВИДУАЛЬНЫЙ ЗАКАЗ {}\nИгрок VK {}\nОписание: {}\n\nНазначь цену после проверки заказа.".format(public_request_code(get_request(db, rid)), uid, details), [[f"💎 Заявка #{rid}"], ["💎 Донат-заявки"]])
                except Exception:
                    logging.exception("Custom donation admin notification failed")
            return True
        if st["mode"] == "donation_set_price":
            from donation import set_price, get_request, PAYMENT_DETAILS
            try:
                price = int(text.replace(" ", "").replace("₽", ""))
            except ValueError:
                send(uid, "Введи цену целым числом в рублях, например 299.", [["❌ Отмена"]])
                return True
            rid = int(st["request_id"])
            clear_state(uid)
            if not set_price(db, rid, price, uid):
                send(uid, "Не удалось назначить цену. Цена должна быть от 1 до 100000 ₽, заявка — новый индивидуальный заказ.", [[f"💎 Заявка #{rid}"], ["💎 Донат-заявки"]])
                return True
            r = get_request(db, rid)
            send(r["vk_id"], "💎 По индивидуальному заказу №{} предложена цена: {} ₽.\n\nСначала подтверди, что согласен с суммой. Реквизиты появятся только после согласия. Пока не переводи деньги.".format(rid, price), [[f"✅ Согласен с ценой по заказу №{rid}"], [f"❌ Не согласен с ценой по заказу №{rid}"], ["💎 Поддержать проект"]])
            send(uid, "Цена {} ₽ предложена по заявке №{}. Реквизиты будут отправлены игроку только после его согласия.".format(price, rid), [[f"💎 Заявка #{rid}"], ["💎 Донат-заявки"]])
            return True
    except (ValueError, IndexError):
        send(uid, "❌ Неверный формат. Введи число и попробуй снова.\nИли нажми «❌ Отмена».", [["❌ Отмена"]])
        return True
    return False


def execute_broadcast(uid, message):
    last = BROADCAST_LAST.get(uid, 0)
    remaining = BROADCAST_COOLDOWN - (time.time() - last)
    if remaining > 0:
        send(uid, "⏳ Повтори рассылку через {} сек.".format(int(remaining) + 1), [[role_ui.main_button(uid) or "👑 Админ-панель"]])
        return

    BROADCAST_LAST[uid] = time.time()
    with db.connect() as c:
        targets = [int(r["vk_id"]) for r in c.execute(
            "SELECT vk_id FROM users WHERE banned=0 ORDER BY id"
        ).fetchall()]

    logging.info("Broadcast start: admin=%s total=%s", uid, len(targets))
    sent = 0
    skipped = 0
    failed = 0

    for target in targets:
        try:
            allowed = True
            try:
                check = vk.messages.isMessagesFromGroupAllowed(
                    group_id=GROUP_ID,
                    user_id=target,
                )
                allowed = bool(check.get("is_allowed", 0))
            except Exception:
                # Older/limited VK API wrappers may not expose the check.
                # In that case try the actual send and log the VK response/error.
                logging.warning("Broadcast permission check unavailable for %s", target)

            if not allowed:
                skipped += 1
                logging.warning("Broadcast skipped for %s: messages from group are not allowed", target)
                continue

            result = vk.messages.send(
                user_id=target,
                random_id=random.randint(1, 2_147_483_647),
                message="📢 BANDIT CITY\n\n" + str(message),
            )
            sent += 1
            logging.info("Broadcast sent: target=%s message_id=%s", target, result)
            time.sleep(0.35)
        except Exception as exc:
            failed += 1
            logging.exception("Broadcast failed for %s: %s", target, exc)

    logging.info(
        "Broadcast finished: admin=%s sent=%s skipped=%s failed=%s total=%s",
        uid, sent, skipped, failed, len(targets)
    )
    send(
        uid,
        "📢 Результат рассылки\n\n"
        "✅ Отправлено: {}\n"
        "⏭️ Пропущено: {}\n"
        "❌ Ошибок: {}\n"
        "👥 Всего игроков: {}".format(sent, skipped, failed, len(targets)),
        [[role_ui.main_button(uid) or "👑 Админ-панель"]],
    )
def _incoming_photo_attachments(attachments):
    """Extract VK photo attachment IDs from vk_api Long Poll payload variants."""
    photos = []
    seen = set()

    def add(value, access_key=None):
        if not isinstance(value, str) or not value.startswith("photo"):
            return
        attachment = value
        if access_key and not attachment.endswith("_" + str(access_key)):
            attachment += "_" + str(access_key)
        if attachment not in seen:
            seen.add(attachment)
            photos.append(attachment)

    def walk(value, depth=0):
        if depth > 8:
            return
        if isinstance(value, str):
            add(value)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item, depth + 1)
            return
        if not isinstance(value, dict):
            return

        # Raw VK Long Poll metadata: attachN_type=photo, attachN=photoOWNER_ID.
        for key, kind in value.items():
            if isinstance(key, str) and key.endswith("_type") and kind == "photo":
                prefix = key[:-5]
                add(value.get(prefix), value.get(prefix + "_access_key"))

        # Normalized API shape: {"type":"photo","photo":{"owner_id":..,"id":..}}.
        if value.get("type") == "photo":
            photo = value.get("photo") or {}
            if isinstance(photo, dict):
                owner_id, photo_id = photo.get("owner_id"), photo.get("id")
                if owner_id is not None and photo_id is not None:
                    add("photo{}_{}".format(owner_id, photo_id), photo.get("access_key"))
            elif isinstance(photo, str):
                add(photo, value.get("access_key"))

        # Some vk_api versions expose the message object, raw update, or an
        # attachments list instead of the flat attachN keys.
        for key in ("attachments", "items", "object", "raw", "message", "data", "extra"):
            if key in value:
                walk(value[key], depth + 1)

    walk(attachments)
    return photos


def process(uid, text, attachments=None):
    text = text.strip()
    low = text.lower()
    try:
        activity_user = db.get_or_create_user(uid)
        db.touch_player_activity(activity_user["id"])
    except Exception:
        logging.exception("Не удалось обновить активность игрока")
    if handle_keyboard_paging(uid, text):
        return
    # Any ordinary action closes the previous paginated keyboard context.
    KEYBOARD_PAGES.pop(int(uid), None)
    user = db.get_or_create_user(uid)

    # Payment screenshots sent as photos are forwarded privately to every donation admin.
    photo_attachments = _incoming_photo_attachments(attachments)
    if photo_attachments:
        from donation import ensure_schema, get_request, public_request_code
        ensure_schema(db)
        with db.connect() as c:
            payment_request = c.execute(
                "SELECT * FROM donation_requests WHERE vk_id=? "
                "AND status IN ('new','awaiting') "
                "AND (service_code!='custom' OR price_rub>0) ORDER BY id DESC LIMIT 1",
                (int(uid),),
            ).fetchone()
        if payment_request:
            request_code = public_request_code(payment_request)
            sent = 0
            for aid in donation_admin_ids():
                for photo_attachment in photo_attachments:
                    try:
                        send(
                            aid,
                            "🧾 СКРИНШОТ ОПЛАТЫ\n"
                            "Заявка: {} (внутренний ID {})\n"
                            "Игрок VK: {}\nУслуга: {}\nСумма: {} ₽\n"
                            "Проверь чек и статус перевода вручную.".format(
                                request_code, payment_request["id"], uid,
                                payment_request["service_title"],
                                payment_request["price_rub"] or "договорная",
                            ),
                            [["💎 Донат-заявки"], ["👑 Админ-панель"]],
                            attachment=photo_attachment,
                        )
                    except Exception:
                        logging.exception(
                            "Failed to forward payment screenshot (admin=%s, request=%s)",
                            aid, payment_request["id"],
                        )
                    else:
                        sent += 1
            if sent:
                send(uid, "📨 Скриншот оплаты передан администрации по заявке {}. Это ещё не подтверждение платежа.".format(request_code),
                     [["💳 Я оплатил"], ["💎 Поддержать проект"], ["🏙️ Главное меню"]])
            else:
                send(uid, "⚠️ Не удалось передать скриншот администрации. Попробуй отправить его ещё раз позже.")
            return

    # Handle photos before any text-input state; VK photo messages often have empty text.
    if process_input(uid, text):
        return

    if maintenance_enabled() and not has_staff_access(uid):
        send_card(uid, "🏙️ BANDIT CITY\n\n🚧 ТЕХНИЧЕСКИЕ РАБОТЫ\n\nГород временно закрыт на обслуживание.\n\n🛠️ Мы обновляем систему, исправляем ошибки\nи готовим новые возможности.\n\n⏳ Совсем скоро город снова откроется.\n\n🖤 Спасибо за ожидание.")
        return
    if db.is_banned(uid):
        send(uid, "⛔ Твой аккаунт заблокирован.")
        return

    if low == "/orbita" or text in ("🤝 ORBITA × BANDIT CITY", "🌌 ORBITA · партнёр проекта"):
        nickname = str(user["nickname"] or "").strip()
        link = make_orbita_link(uid, nickname)
        promo = (
            "🌌 <b>ORBITA × BANDIT CITY</b>\n\n"
            "Два проекта — одна большая игровая вселенная.\n\n"
            "🏙️ <b>Bandit City</b> — городская RPG: работа, бизнесы, машины, банды, дуэли, задания и экономика.\n"
            "🌌 <b>ORBITA</b> — знакомства, общение, Premium, игры и собственная экономика в Telegram.\n\n"
            "Открой ORBITA: https://t.me/venusjupiter_bot\n\n"
        )
        if link:
            promo += "🎁 <b>Бонус за связь аккаунтов: +50 Орбит.</b>\nНажми персональную ссылку, затем подтверди игровой ник в Telegram. Ссылка действует 15 минут и используется один раз.\n\n" + link
        elif len(BANDIT_LINK_SECRET) < 32:
            promo += "🎁 Бонус +50 Орбит за привязку аккаунтов будет включён к запуску 01.01.2027. Сейчас ссылка привязки ещё не активирована."
        else:
            promo += "🎭 Для получения бонуса сначала установи игровой ник длиной 3–20 символов в настройках."
        rows = [["🔗 Получить +50 Орбит"]] if link else []
        rows.append(["🏙️ Главное меню"])
        send(uid, promo, rows)
        return
    if text == "🔗 Получить +50 Орбит":
        nickname = str(user["nickname"] or "").strip()
        link = make_orbita_link(uid, nickname)
        if link:
            send(uid, "🎁 ТВОЯ ПЕРСОНАЛЬНАЯ ССЫЛКА ORBITA\n\nПодтверди свой ник в Telegram, чтобы получить +50 Орбит один раз. Ссылка действует 15 минут.\n\n" + link, [["🤝 ORBITA × BANDIT CITY"], ["🏙️ Главное меню"]])
        else:
            send(uid, "Ссылка пока недоступна. Проверь игровой ник и настройки интеграции.", [["🏙️ Главное меню"]])
        return

    # Guided tutorial is view-only apart from the required first work shift.
    if db.needs_onboarding(user["id"]):
        TUTORIAL_ACTIVE.add(int(uid))
    if text == "📖 Начать пролог":
        if db.tutorial(user["id"])["completed"]:
            send(uid, "✅ Пролог уже пройден. Продолжай историю в разделе «📖 Сюжет».", [["📖 Сюжет"], ["🏙️ Главное меню"]])
            return
        TUTORIAL_ACTIVE.add(int(uid))
        send(uid, game.tutorial(user["id"]), tutorial_keyboard(user["id"]))
        return
    if text == "📖 Сюжетный пролог":
        progress = db.tutorial(user["id"])
        if progress["completed"]:
            send(uid, "✅ Сюжетный пролог уже пройден и больше не повторяется. Продолжай историю в разделе «📖 Сюжет».", [["📖 Сюжет"], ["🏙️ Главное меню"]])
            return
        TUTORIAL_ACTIVE.add(int(uid))
        send(uid, game.tutorial(user["id"]), tutorial_keyboard(user["id"]))
        return
    if text in ("➡️ Далее экскурсии", "▶️ Далее"):
        TUTORIAL_ACTIVE.add(int(uid))
        message = game.tutorial_next(user["id"])
        if "ЗАВЕРШЕНО" in message:
            TUTORIAL_ACTIVE.discard(int(uid))
            send_card(uid, message, main_kb(uid))
        else:
            send(uid, message, tutorial_keyboard(user["id"]))
        return
    if text == "🏁 Завершить экскурсию":
        message = game.tutorial_next(user["id"])
        if "ЗАВЕРШЕНО" in message:
            TUTORIAL_ACTIVE.discard(int(uid))
            send_card(uid, message, main_kb(uid))
        else:
            send(uid, message, tutorial_keyboard(user["id"]))
        return
    if text == "↩️ К экскурсии":
        TUTORIAL_ACTIVE.add(int(uid))
        send(uid, game.tutorial(user["id"]), tutorial_keyboard(user["id"]))
        return
    if text == "🏙️ Главное меню" and not db.needs_onboarding(user["id"]):
        TUTORIAL_ACTIVE.discard(int(uid))
    tutorial_progress = db.tutorial(user["id"])
    first_job_step = db.needs_onboarding(user["id"]) and int(tutorial_progress["step"]) == 1
    if int(uid) in TUTORIAL_ACTIVE and text in game.TUTORIAL_VIEWS and not (first_job_step and text == "💼 Работа"):
        send(uid, game.tutorial_view(user["id"], text), [["↩️ К экскурсии"], ["➡️ Далее экскурсии"]])
        return

    if db.needs_onboarding(user["id"]):
        # Let the required first-job action run while onboarding is still active.
        if text == "💼 Работа":
            send_card(uid, "📖 ПРОЛОГ • ПЕРВОЕ ДЕЛО\n\n📱 Телефон вибрирует: «Хватит стоять на остановке. Выбирай работу и докажи, что умеешь держать слово». Выбери профессию и заверши смену — получишь первые деньги и опыт.", kb_work(uid), key="work")
            return
        onboarding_work_map = {
            "🚕 Таксист": "taxi", "🕵️ Федерал": "federal",
            "📦 Блок": "block", "🔗 Рефка": "refwork",
            "🛵 Курьер": "courier", "👷 Строитель": "builder",
            "🔧 Автомеханик": "mechanic", "🚑 Медик": "medic",
            "👨‍🍳 Повар": "cook", "⛏ Шахтёр": "miner",
            "🛡 Охранник": "security", "💻 Разработчик": "programmer",
        }
        if text in onboarding_work_map:
            result = game.work(user["id"], onboarding_work_map[text])
            if result.startswith("✅"):
                progression.record(user["id"], "work", 1)
                progression.record(user["id"], "city", 1)
                progression.record(user["id"], "earn", Game.JOBS[onboarding_work_map[text]][1])
            send_card(uid, result + "\n\n📩 Первая смена позади. Возвращайся к сюжетному прологу — проводник уже приготовил для тебя следующий шаг.", kb_work(), key="work")
            return
        referral_bonus = False
        if low.startswith("/start"):
            parts = text.split(maxsplit=1)
            if len(parts) == 2:
                referral_bonus = bool(game.apply_referral(user["id"], parts[1]))
        TUTORIAL_ACTIVE.add(int(uid))
        send_card(uid, game.welcome(user["id"], referral_bonus), [["🎭 Установить ник"]])
        set_state(uid, "nickname_onboarding")
        send(uid, "🎭 ПЕРЕД НАЧАЛОМ ИГРЫ\n\nНу что, будущая легенда Los Santos, сначала выбери себе имя. Его увидят другие игроки, оно появится в рейтингах и будет сопровождать тебя по всему городу.\n\n📏 От 3 до 20 символов; буквы, цифры, пробел, _ и -. Ник можно будет изменить позже в ⚙️ Настройки.", [["❌ Отмена"]])
        return

    if low.startswith("/start") or low in ("/menu", "меню", "🏙️ главное меню"):
        send_card(uid, "🏙 Главное меню", main_kb(uid))
        return
    if low in ("/info", "инфо", "👤 профиль"):
        send_card(uid, game.profile(user["id"]), main_kb(uid))
        return
    if text == "📅 Контракты" or low.startswith("/contracts"):
        kind = "weekly" if "week" in low or "недел" in low else "daily"
        tasks = WEEKLY_TASKS if kind == "weekly" else DAILY_TASKS
        send(uid, progression.view(user["id"], kind) + "\n\nНажми кнопку «🎁 Забрать …» после выполнения цели",
             [["🎁 Забрать " + code for code in tasks], ["🗓️ Еженедельные" if kind == "daily" else "📅 Ежедневные"], ["🏙️ Главное меню"]])
        return
    if text == "🗓️ Еженедельные":
        send(uid, progression.view(user["id"], "weekly") + "\n\nНажми кнопку «🎁 Забрать …» после выполнения цели", [["🎁 Забрать " + code for code in WEEKLY_TASKS], ["📅 Ежедневные"], ["🏙️ Главное меню"]])
        return
    if text == "📅 Ежедневные":
        send(uid, progression.view(user["id"], "daily") + "\n\nНажми кнопку «🎁 Забрать …» после выполнения цели", [["🎁 Забрать " + code for code in DAILY_TASKS], ["🗓️ Еженедельные"], ["🏙️ Главное меню"]])
        return
    if low.startswith("/contract ") or low.startswith("🎁 забрать "):
        code = parse_contract_code(text)
        if not code:
            send(uid, "❌ Не удалось определить код контракта. Открой «📅 Контракты» и нажми кнопку нужного задания ещё раз.", [["📅 Контракты"], ["🏙️ Главное меню"]])
            return
        kind = "weekly" if code in WEEKLY_TASKS else "daily"
        send(uid, progression.claim(user["id"], code, kind) + "\n\n" + progression.view(user["id"], kind), [["📅 Контракты"], ["🏙️ Главное меню"]])
        return
    if text == "🏴 Банды" or low == "/gang":
        send(uid, progression.gang_status(user["id"]) + "\\n\\nВыбери действие кнопкой ниже. Команды оставлены как дополнительные быстрые сокращения.", kb_gang())
        return
    if text == "➕ Создать банду":
        set_state(uid, "gang_create")
        send(uid, "🏴 СОЗДАНИЕ БАНДЫ\\n\\nВведи название от 3 до 24 символов.", [["❌ Отмена"]])
        return
    if text == "🔑 Вступить по коду":
        set_state(uid, "gang_join")
        send(uid, "🔑 ВСТУПЛЕНИЕ В БАНДУ\\n\\nВведи код приглашения.", [["❌ Отмена"]])
        return
    if text == "💰 Внести в казну":
        set_state(uid, "gang_donate")
        send(uid, "💰 ВЗНОС В КАЗНУ\\n\\nВведи целую сумму, которую хочешь внести.", [["❌ Отмена"]])
        return
    if text == "👑 Передать лидерство":
        set_state(uid, "gang_transfer")
        send(uid, "👑 ПЕРЕДАЧА ЛИДЕРСТВА\\n\\nВведи VK ID участника своей банды.", [["❌ Отмена"]])
        return
    if text == "🚪 Выйти из банды":
        send(uid, "⚠️ Подтверди выход из банды. Если ты лидер, сначала передай лидерство другому участнику.", [
            ["✅ Да, выйти из банды"],
            ["↩️ Назад к банде"],
        ])
        return
    if text == "↩️ Назад к банде":
        send(uid, progression.gang_status(user["id"]), kb_gang())
        return
    if text == "✅ Да, выйти из банды":
        result = progression.gang_command(user["id"], "/gang leave")
        send(uid, result + "\\n\\n" + progression.gang_status(user["id"]), kb_gang())
        return
    if low.startswith("/gang "):
        send(uid, progression.gang_command(user["id"], text) + "\n\n" + progression.gang_status(user["id"]), [["🏴 Банды"], ["🏙️ Главное меню"]])
        return
    if text == "📚 Ещё":
        send_card(uid, "📚 ДОПОЛНИТЕЛЬНО\n\nВыбери нужный раздел:", kb_more(uid))
        return

    if text == "⚙️ Настройки":
        if has_admin_access(uid):
            handled, admin_text, admin_rows = admin.handle(uid, text)
            if handled:
                send(uid, admin_text, admin_rows)
                return

        send_card(uid, "⚙️ НАСТРОЙКИ\n\nЗдесь можно изменить данные твоего игрового профиля.", kb_settings())
        return

    if text == "🎭 Изменить ник":
        set_state(uid, "nickname")
        send(uid, "🎭 ИЗМЕНЕНИЕ НИКА\n\nВведи новый игровой ник.\n\n📏 От 3 до 20 символов.\n🔤 Можно использовать буквы, цифры, пробел, _ и -.", [["❌ Отмена"]])
        return

    if text == "❓ Помощь":
        send_card(uid, help_text(), main_kb(uid))
        return
    if text == "👑 О создателе":
        send_card(uid, creator_text(), [["🏙️ Главное меню"]])
        return

    from donation import SERVICES, create_request, ensure_schema, list_requests, set_status, get_request, set_price, PAYMENT_DETAILS, STATUS, TEMPLATES, resolve_service_label, public_request_code
    matched_service = resolve_service_label(text)
    if matched_service:
        text = matched_service
    if text == "💎 Поддержать проект":
        rows = [[label] for label in SERVICES] + [["🏙️ Главное меню"]]
        send(uid, "💎 ПОДДЕРЖКА BANDIT CITY\nВыбери услугу. Оплата проверяется вручную.", rows)
        return
    if text in SERVICES and SERVICES[text][0] == "custom":
        set_state(uid, "donation_custom_details", service_label=text)
        send(uid, "📝 ИНДИВИДУАЛЬНЫЙ ЗАКАЗ\n\nОпиши, что именно хочешь получить. Администратор проверит возможность выполнения и назначит цену. Не переводи деньги до согласования цены.\n\nОт 5 до 1000 символов.", [["❌ Отмена"]])
        return
    if text in SERVICES:
        rid, msg = create_request(db, user, text)
        if rid:
            send(uid, msg + "\n\n⚠️ ВАЖНО ПРИ ОПЛАТЕ\n1. В назначении платежа обязательно укажи, за какую услугу Bandit City платишь: «" + SERVICES[text][1] + "» (заявка №" + str(rid) + ").\n2. После перевода обязательно пришли в этот чат скриншот или чек успешной оплаты. На скриншоте должны быть видны сумма, дата и статус платежа; можешь закрыть лишние личные данные.\n3. Затем нажми «💳 Я оплатил». Администрация вручную проверит перевод и чек. Одного нажатия кнопки недостаточно для подтверждения оплаты.", [["💳 Я оплатил"], ["💎 Поддержать проект"], ["🏙️ Главное меню"]])
            for aid in donation_admin_ids():
                try: send(aid, f"💎 Заявка {public_request_code(get_request(db, rid))}\nИгрок VK {uid}: {SERVICES[text][1]}\nСумма: {SERVICES[text][2] or 'договорная'} ₽", [["💎 Донат-заявки"], ["👑 Админ-панель"]])
                except Exception: logging.exception("Donation admin notification failed")
        return
    if text.startswith("✅ Согласен с ценой по заказу №"):
        try:
            rid = int(text.rsplit("№", 1)[1])
        except ValueError:
            send(uid, "Не удалось определить номер заказа.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        r = get_request(db, rid)
        if not r or int(r["vk_id"]) != int(uid) or r["service_code"] != "custom" or r["status"] != "quoted" or int(r["price_rub"] or 0) < 1:
            send(uid, "Предложение не найдено или уже неактуально. Обратись к администрации.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        if not set_status(db, rid, "new", 0):
            send(uid, "Не удалось подтвердить цену. Обратись к администрации.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        from donation import PAYMENT_DETAILS
        send(uid, f"✅ Цена по заказу №{rid} принята: {r['price_rub']} ₽.\\n\\n{PAYMENT_DETAILS}\\n\\n⚠️ ВАЖНО ПРИ ОПЛАТЕ\\n1. В назначении платежа обязательно укажи: «Индивидуальный заказ Bandit City №{rid}».\\n2. После перевода обязательно пришли в этот чат скриншот или чек успешной оплаты. На нём должны быть видны сумма, дата и статус платежа; лишние личные данные можешь закрыть.\\n3. Затем нажми «💳 Я оплатил». Администрация вручную проверит перевод и чек. Одного нажатия кнопки недостаточно для подтверждения оплаты.", [["💳 Я оплатил"], ["💎 Поддержать проект"], ["🏙️ Главное меню"]])
        for aid in donation_admin_ids():
            send(aid, f"✅ Игрок VK {uid} согласился с ценой {r['price_rub']} ₽ по заказу №{rid}. Ожидается оплата.", [["💎 Донат-заявки"], ["👑 Админ-панель"]])
        return
    if text.startswith("❌ Не согласен с ценой по заказу №"):
        try:
            rid = int(text.rsplit("№", 1)[1])
        except ValueError:
            send(uid, "Не удалось определить номер заказа.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        r = get_request(db, rid)
        if not r or int(r["vk_id"]) != int(uid) or r["status"] != "quoted":
            send(uid, "Предложение не найдено или уже неактуально.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        if not set_status(db, rid, "cancelled", 0):
            send(uid, "Не удалось отменить заказ. Обратись к администрации.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        send(uid, f"Заказ №{rid} отменён. Переводить деньги не нужно.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
        for aid in donation_admin_ids():
            send(aid, f"❌ Игрок VK {uid} отклонил цену по индивидуальному заказу №{rid}.", [["💎 Донат-заявки"], ["👑 Админ-панель"]])
        return
    if text.startswith("✅ Подтверждаю получение заказа №"):
        try:
            rid = int(text.rsplit("№", 1)[1])
        except ValueError:
            send(uid, "Не удалось определить номер заказа.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        r = get_request(db, rid)
        if not r or int(r["vk_id"]) != int(uid) or r["status"] != "granted":
            send(uid, "Этот заказ не найден или ещё не ожидает подтверждения получения.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        if not set_status(db, rid, "completed", 0):
            send(uid, "Не удалось завершить заказ. Напиши администрации.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        send(uid, f"✅ Получение по заказу №{rid} подтверждено. Спасибо за поддержку Bandit City!", [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
        for aid in donation_admin_ids():
            send(aid, f"✅ Игрок VK {uid} подтвердил получение по заявке №{rid}. Заявка завершена.", [["💎 Донат-заявки"], ["👑 Админ-панель"]])
        return
    if text.startswith("❗ Не получил заказ №"):
        try:
            rid = int(text.rsplit("№", 1)[1])
        except ValueError:
            send(uid, "Не удалось определить номер заказа.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        r = get_request(db, rid)
        if not r or int(r["vk_id"]) != int(uid) or r["status"] != "granted":
            send(uid, "Этот заказ не найден или не ожидает подтверждения получения.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        send(uid, f"⚠️ Сообщил администрации, что заказ №{rid} не получен. Статус не изменён.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
        for aid in donation_admin_ids():
            send(aid, f"⚠️ Игрок VK {uid} сообщил, что не получил заказ №{rid}. Проверь выдачу.", [[f"💎 Заявка #{rid}"], ["💎 Донат-заявки"]])
        return
    if text == "💳 Я оплатил":
        ensure_schema(db)
        with db.connect() as c:
            r = c.execute("SELECT * FROM donation_requests WHERE vk_id=? AND status IN ('new','awaiting') AND (service_code!='custom' OR price_rub>0) ORDER BY id DESC LIMIT 1", (int(uid),)).fetchone()
        if not r:
            send(uid, "Активная заявка к оплате не найдена. Индивидуальный заказ сначала должен получить цену от администратора.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        if r["status"] == "new" and not set_status(db, r["id"], "awaiting", 0):
            send(uid, "Не удалось обновить заявку. Обратись к администрации.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]]); return
        send(uid, f"🕒 Заявка {public_request_code(r)} отмечена для проверки. Это не подтверждение оплаты.", [["💎 Поддержать проект"], ["🏙️ Главное меню"]])
        for aid in donation_admin_ids(): send(aid, f"💳 Игрок VK {uid} сообщил об оплате заявки {public_request_code(r)}. Проверь перевод вручную.", [["💎 Донат-заявки"], ["👑 Админ-панель"]])
        return
    if text == "💎 Донат-заявки" and has_admin_access(uid):
        requests = list_requests(db)
        rows = [[f"💎 Заявка #{r['id']}"] for r in requests] + [["👑 Админ-панель"]]
        body = ["💎 ДОНАТ-ЗАЯВКИ"] + [f"{public_request_code(r)} • VK {r['vk_id']} • {r['service_title']} • {STATUS.get(r['status'],r['status'])}" for r in requests]
        send(uid, "\n".join(body) if requests else "Заявок пока нет.", rows); return
    if text.startswith("💎 Заявка #") and has_admin_access(uid):
        try: rid = int(text.split("#",1)[1])
        except ValueError: send(uid,"Неверный номер.",[["💎 Донат-заявки"]]); return
        r = get_request(db,rid)
        if not r: send(uid,"Заявка не найдена.",[["💎 Донат-заявки"]]); return
        DONATION_ADMIN_SELECTED[uid] = rid
        rows = []
        if r["status"] == "new":
            rows.append(["🕒 Ожидает оплаты"])
        if r["status"] == "awaiting":
            rows.append(["💳 Подтвердить оплату"])
        if r["status"] == "paid":
            rows.append(["📦 Отметить ручную выдачу"])
        if r["status"] not in ("completed", "cancelled"):
            rows.append(["❌ Отменить заявку"])
        if r["service_code"] == "custom" and r["status"] == "new" and not r["price_rub"]:
            rows.append(["💰 Назначить цену"])
        if r["status"] not in ("completed", "cancelled"):
            rows += [["💬 Шаблон: заявка","💬 Шаблон: ожидание"],["💬 Шаблон: оплачено","💬 Шаблон: выдано"],["💬 Шаблон: отмена"]]
        rows.append(["💎 Донат-заявки"])
        details = "\nОписание: {}".format(r["details"]) if r["service_code"] == "custom" else ""
        send(uid,"ЗАЯВКА {}\nВнутренний ID: {}\nVK {} • {}\n{} • {} ₽{}\nСтатус: {}".format(public_request_code(r),rid,r["vk_id"],r["nickname"],r["service_title"],r["price_rub"] or "договорная",details,STATUS.get(r["status"],r["status"])),rows); return
    if text == "💰 Назначить цену" and has_admin_access(uid):
        rid = DONATION_ADMIN_SELECTED.get(uid)
        r = get_request(db, rid) if rid else None
        if not r or r["service_code"] != "custom" or r["status"] != "new":
            send(uid, "Открой новый индивидуальный заказ без назначенной цены.", [["💎 Донат-заявки"]]); return
        set_state(uid, "donation_set_price", request_id=rid)
        send(uid, "💰 Введи согласованную цену в рублях для заявки №{} (от 1 до 100000). После этого игрок получит реквизиты.".format(rid), [["❌ Отмена"]])
        return
    status_actions = {"🕒 Ожидает оплаты":"awaiting","💳 Подтвердить оплату":"paid","📦 Отметить ручную выдачу":"granted","❌ Отменить заявку":"cancelled"}
    if text in status_actions and has_admin_access(uid):
        rid = DONATION_ADMIN_SELECTED.get(uid)
        r = get_request(db,rid) if rid else None
        if not r: send(uid,"Сначала открой заявку.",[["💎 Донат-заявки"]]); return
        st = status_actions[text]
        if st == "awaiting" and r["status"] != "new":
            send(uid,"Перевести в ожидание оплаты можно только новую заявку.",[[f"💎 Заявка #{rid}"]]); return
        if st == "paid" and r["status"] != "awaiting":
            send(uid,"Подтвердить оплату можно только у заявки в статусе «ожидает оплаты».",[[f"💎 Заявка #{rid}"]]); return
        if st == "granted" and r["status"] != "paid":
            send(uid,"Сначала проверь перевод и подтверди оплату.",[[f"💎 Заявка #{rid}"]]); return
        if st == "cancelled" and r["status"] in ("completed", "cancelled"):
            send(uid,"Эту заявку уже нельзя отменить.",[[f"💎 Заявка #{rid}"]]); return
        if not set_status(db,rid,st,uid):
            send(uid,"Недопустимый переход статуса. Обнови заявку и проверь её состояние.",[[f"💎 Заявка #{rid}"]]); return
        if st == "paid":
            send(r["vk_id"],TEMPLATES["💳 Оплата подтверждена"].format(id=rid,service=r["service_title"]))
        elif st == "granted":
            send(r["vk_id"], TEMPLATES["🎁 Покупка выдана"].format(id=rid,service=r["service_title"]), [[f"✅ Подтверждаю получение заказа №{rid}"], [f"❗ Не получил заказ №{rid}"]])
        elif st == "cancelled":
            send(r["vk_id"],TEMPLATES["❌ Заявка отменена"].format(id=rid,service=r["service_title"]))
        send(uid, f"Статус заявки №{rid}: {STATUS[st]}", [[f"💎 Заявка #{rid}"],["💎 Донат-заявки"]]); return
    if text.startswith("💬 Шаблон:") and has_admin_access(uid):
        rid = DONATION_ADMIN_SELECTED.get(uid); r = get_request(db,rid) if rid else None
        if not r: send(uid,"Сначала открой заявку.",[["💎 Донат-заявки"]]); return
        tm = {"💬 Шаблон: заявка":"📨 Заявка принята","💬 Шаблон: ожидание":"🕒 Ожидаем оплату","💬 Шаблон: оплачено":"💳 Оплата подтверждена","💬 Шаблон: выдано":"🎁 Покупка выдана","💬 Шаблон: отмена":"❌ Заявка отменена"}
        if text not in tm:
            send(uid,"Неизвестный шаблон.",[[f"💎 Заявка #{rid}"]]); return
        DONATION_TEMPLATE_PREVIEW[uid] = (rid, tm[text])
        preview = TEMPLATES[tm[text]].format(id=rid,service=r["service_title"])
        send(uid, "👀 ПРЕДПРОСМОТР — игроку пока не отправлено:\n\n" + preview, [["📨 ОТПРАВИТЬ ЭТОТ ТЕКСТ ИГРОКУ"], ["❌ Отменить отправку"], [f"💎 Заявка #{rid}"]]); return
    if text == "📨 ОТПРАВИТЬ ЭТОТ ТЕКСТ ИГРОКУ" and has_admin_access(uid):
        pending = DONATION_TEMPLATE_PREVIEW.get(uid)
        if not pending:
            send(uid,"Нет подготовленного шаблона. Выбери шаблон в карточке заявки.",[["💎 Донат-заявки"]]); return
        rid, template_key = pending
        r = get_request(db, rid)
        if not r or r["status"] in ("completed", "cancelled"):
            DONATION_TEMPLATE_PREVIEW.pop(uid, None)
            send(uid,"Заявка закрыта или не найдена. Шаблон не отправлен.",[["💎 Донат-заявки"]]); return
        send(r["vk_id"], TEMPLATES[template_key].format(id=rid,service=r["service_title"]))
        DONATION_TEMPLATE_PREVIEW.pop(uid, None)
        send(uid,f"Шаблон по заявке №{rid} отправлен игроку.",[[f"💎 Заявка #{rid}"],["💎 Донат-заявки"]]); return
    if text == "❌ Отменить отправку" and has_admin_access(uid):
        DONATION_TEMPLATE_PREVIEW.pop(uid, None)
        send(uid,"Отправка шаблона отменена. Игрок ничего не получил.",[["💎 Донат-заявки"]]); return

    if text in ("📊 Мой статус", "🍔 Потребности"):
        send(uid, game.status(user["id"]), [["🎒 Инвентарь"],["🛒 Магазин"],["🌆 События города"],["🏙️ Главное меню"]]); return
    if text == "🌆 События города":
        send(uid, game.city_events(user["id"]), [["🤝 Помочь городу"],["📊 Мой статус"],["🏙️ Главное меню"]]); return
    if text == "🤝 Помочь городу":
        msg, buttons = game.city_incident_action(user["id"])
        send(uid, msg, buttons); return
    if text == "💼 Работа":
        send_card(uid, "💼 ВЫБЕРИ РАБОТУ", kb_work(), key="work")
        return
    work_map = {
        "🚕 Таксист": "taxi", "🕵️ Федерал": "federal",
        "📦 Блок": "block", "🔗 Рефка": "refwork",
        "🛵 Курьер": "courier", "👷 Строитель": "builder",
        "🔧 Автомеханик": "mechanic", "🚑 Медик": "medic",
        "👨‍🍳 Повар": "cook", "⛏ Шахтёр": "miner",
        "🛡 Охранник": "security", "💻 Разработчик": "programmer",
    }
    if text in work_map:
        result = game.work(user["id"], work_map[text])
        if result.startswith("✅"):
            progression.record(user["id"], "work", 1)
            progression.record(user["id"], "city", 1)
            progression.record(user["id"], "earn", Game.JOBS[work_map[text]][1])
        send_card(uid, result, kb_work(), key="work")
        return

    if text == "🏢 Бизнес":
        from business_expansion import portfolio_text
        send_card(uid, game.business_info(user["id"]) + "\n\n" + portfolio_text(db, user["id"]), kb_business(), key="business")
        return
    if text == "🏭 Купить аэропорт":
        send_card(uid, game.buy_business(user["id"]), kb_business(), key="business")
        return
    business_buy_map = {
        "🏪 Купить киоск": "kiosk",
        "🚿 Купить автомойку": "car_wash",
        "☕ Купить кафе": "cafe",
        "🔧 Купить СТО": "workshop",
        "🚚 Купить логистику": "logistics",
        "🏨 Купить отель": "hotel",
    }
    if text in business_buy_map:
        from business_expansion import buy_business, portfolio_text
        result = buy_business(db, user["id"], business_buy_map[text])
        if result.startswith("✅ Куплено:"):
            game.record_event_action(user["id"], "buy_business", 1)
            if not db.sms_task_rows(user["id"], ["first_business"]).get("first_business", {}).get("completed", 0):
                db.sms_task_complete(user["id"], "first_business")
                db.sms_add(
                    user["id"], "🕴️ Фиксер",
                    "Теперь у тебя есть своё дело. Деньги любят тех, кто умеет ими управлять.",
                    "first_business", 100000, 50
                )
        send_card(uid, result + "\n\n" + portfolio_text(db, user["id"]), kb_business(), key="business")
        return
    if text == "🏢 Мои бизнесы":
        from business_expansion import portfolio_text
        send_card(uid, portfolio_text(db, user["id"]), kb_business(), key="business")
        return
    if text == "💰 Снять доход":
        from business_expansion import withdraw_income, portfolio_text
        result = withdraw_income(db, user["id"])
        send_card(uid, result + "\n\n" + portfolio_text(db, user["id"]), kb_business(), key="business")
        return
    if text in ("📦 Склад", "ℹ️ Инфо"):
        from business_expansion import portfolio_text
        send_card(uid, game.business_info(user["id"]) + "\n\n" + portfolio_text(db, user["id"]), kb_business(), key="business")
        return
    if text == "💰 Снять деньги":
        send_card(uid, game.withdraw_business(user["id"]), kb_business(), key="business")
        return
    if text == "📦 Пополнить склад":
        set_state(uid, "stock")
        send(uid, "📦 Введи количество сырья для пополнения склада:\n\nПример: 250", [["❌ Отмена"]])
        return
    if low.startswith("/stock "):
        try:
            send_card(uid, game.refill_stock(user["id"], int(text.split()[1])), kb_business(), key="business")
        except (ValueError, IndexError):
            send(uid, "Использование: /stock КОЛИЧЕСТВО", kb_business())
        return

    if text == "🚗 Авто":
        promo = db.car_promo_status()
        intro = "🚗 АВТОСАЛОН LOS SANTOS"
        if promo["active"]:
            intro += "\n\n🔥 АКЦИЯ −{}% НА ВСЕ АВТО\n⏳ До {} UTC".format(
                promo["discount_percent"],
                time.strftime("%d.%m.%Y %H:%M", time.gmtime(promo["end_at"])),
            )
        send_card(uid, intro, kb_auto(), key="garage")
        return
    cats = {"🚙 Обычные": "common", "🏎 Спорт": "sport", "🔥 Суперкары": "super", "💿 Лоурайдеры": "lowrider", "🚘 Спецтранспорт": "special"}
    if text in cats:
        show_car_card(uid, cats[text], 0)
        return
    if text in ("⬅️ Предыдущий автомобиль", "➡️ Следующий автомобиль"):
        state = CAR_SHOWROOM_STATE.get(int(uid))
        if not state:
            send(uid, "🚗 Сначала выбери категорию автосалона.", kb_auto())
            return
        step = -1 if text == "⬅️ Предыдущий автомобиль" else 1
        cars = game.CARS.get(state["category"], [])
        show_car_card(uid, state["category"], (state["index"] + step) % max(1, len(cars)))
        return
    if text == "🚘 К категориям":
        CAR_SHOWROOM_STATE.pop(int(uid), None)
        send_card(uid, "🚗 АВТОСАЛОН LOS SANTOS", kb_auto(), key="garage")
        return
    if text.startswith("🚗 Купить: "):
        model = text.split(": ", 1)[1].strip()
        known = {car[0] for category in game.CARS.values() for car in category}
        if model not in known:
            send(uid, "❌ Не удалось определить автомобиль.", kb_auto())
        else:
            result = game.buy_car(user["id"], model)
            state = CAR_SHOWROOM_STATE.get(int(uid))
            if state:
                cars = game.CARS.get(state["category"], [])
                if 0 <= state["index"] < len(cars) and cars[state["index"]][0] == model:
                    show_car_card(uid, state["category"], state["index"], notice=result)
                else:
                    send(uid, result, kb_auto())
            else:
                send(uid, result, kb_auto())
        return
    if text == "🚘 Гараж" or low == "/garage":
        CAR_SHOWROOM_STATE.pop(int(uid), None)
        send_card(uid, game.garage(user["id"]), kb_auto(), key="garage")
        return
    if low.startswith("/buycar "):
        try:
            model = text.split(maxsplit=1)[1].strip()
            if not model:
                raise ValueError
            send(uid, game.buy_car(user["id"], model), kb_auto())
        except (ValueError, IndexError):
            send(uid, "Использование: /buycar МОДЕЛЬ", kb_auto())
        return
    if low.startswith("/sellcar "):
        try:
            send(uid, game.sell_car(user["id"], int(text.split()[1])), kb_auto())
        except (ValueError, IndexError):
            send(uid, "Использование: /sellcar ID", kb_auto())
        return

    if text == "🛒 Магазин":
        msg, buttons = v5.shop_hub(); send_card(uid, msg, buttons, key="shop"); return
    if text == "🛍️ Предметы":
        msg, buttons = v5.item_shop(); send_card(uid, msg, buttons, key="shop"); return
    if text in v5.ITEM_CATEGORIES or text == "📦 Все предметы":
        msg, buttons = v5.item_shop(text); send_card(uid, msg, buttons, key="shop"); return
    if text == "↩️ К категориям":
        msg, buttons = v5.item_shop(); send_card(uid, msg, buttons, key="shop"); return
    if text.startswith("🛒 x"):
        try:
            parts = text.split(maxsplit=2)
            quantity = int(parts[1][1:])
            item_name = parts[2]
            if not any(name == item_name for name, price in v5.ITEMS):
                raise ValueError("unknown shop item")
            msg, buttons = v5.buy_item_quantity(db, uid, item_name, quantity)
            send(uid, msg, buttons)
        except (ValueError, IndexError):
            send(uid, "❌ Не удалось распознать товар или количество.", [["🛍️ Предметы"], ["🛒 Магазин"]])
        return
    if text == "🎒 Инвентарь" or low == "/items":
        msg, buttons = v5.inventory(db, uid); send_card(uid, msg, buttons, key="shop"); return
    if text in ("🎁 Открыть подарочный бокс", "🎁 Открыть бокс"):
        msg, buttons = v5.open_gift_box(db, uid)
        send_card(uid, msg, buttons, key="shop")
        return
    if text.startswith("🍽 Использовать: "):
        item_name = text.split(": ", 1)[1].strip()
        owned = next((row for row in db.items(user["id"]) if str(row["name"]) == item_name), None)
        if not owned:
            send(uid, "❌ Такого предмета больше нет в инвентаре.", [["🎒 Инвентарь"], ["🏙️ Главное меню"]])
        else:
            send(uid, game.eat_item(user["id"], int(owned["id"])), [["🎒 Инвентарь"], ["🍔 Потребности"], ["🏙️ Главное меню"]])
        return
    if text in ("🧥 Одежда", "👕 Одежда"):
        msg, buttons = v5.clothing_menu(); send_card(uid, msg, buttons, key="shop"); return
    character_category_map = {
        "🧢 Головной убор": "🧢 Головные уборы",
        "💇 Волосы": "💇 Волосы",
        "💍 Аксессуары": "💍 Аксессуары",
        "👖 Брюки": "👖 Брюки",
        "🥾 Обувь": "🥾 Обувь",
    }
    if text in character_category_map:
        msg, buttons = v5.clothing_catalog(db, uid, character_category_map[text]); send_card(uid, msg, buttons, key="shop"); return
    if text == "🎪 Ивент-дропы":
        msg, buttons = v5.event_catalog(db, uid); send_card(uid, msg, buttons, key="event"); return
    if text in v5.CLOTHING:
        msg, buttons = v5.clothing_catalog(db, uid, text); send_card(uid, msg, buttons, key="shop"); return
    if text == "🔫 Оружие":
        msg, buttons = v5.weapon_shop(); send_card(uid, msg, buttons, key="shop"); return
    if text == "💎 Премиум":
        msg, buttons = v5.premium_shop(); send_card(uid, msg, buttons, key="shop"); return
    if text == "👤 Персонаж":
        msg, buttons = v5.character(db, uid); send(uid, msg, buttons); return
    if text in ("↩️ В магазин", "🛒 В магазин"):
        msg, buttons = v5.shop_hub(); send(uid, msg, buttons); return
    if text == "↩️ К одежде":
        msg, buttons = v5.clothing_menu(); send(uid, msg, buttons); return
    item_choice = next((name for name, _ in v5.ITEMS if text.startswith(name + " — ")), None)
    if item_choice:
        msg, buttons = v5.buy_item(db, uid, item_choice); send(uid, msg, buttons); return
    if low.startswith("/sellitem "):
        try:
            parts = text.split()
            if len(parts) != 2:
                raise ValueError
            msg, buttons = v5.sell_item(db, uid, int(parts[1]))
            send(uid, msg, buttons)
        except (ValueError, IndexError):
            send(uid, "Использование: /sellitem ID", [["🎒 Инвентарь"], ["🏙️ Главное меню"]])
        return
    if text.startswith("🗑 Продать: "):
        item_name = text.split(": ", 1)[1].strip()
        owned = next((row for row in db.items(user["id"]) if str(row["name"]) == item_name), None)
        if not owned:
            send(uid, "❌ Такого предмета больше нет в инвентаре.", [["🎒 Инвентарь"], ["🏙️ Главное меню"]])
        else:
            msg, buttons = v5.sell_item(db, uid, int(owned["id"]))
            send(uid, msg, buttons)
        return
    if text.startswith("🎪 "):
        title = text[3:].strip()
        for key, event in v5.EVENTS.items():
            if event["title"] == title and key in __import__("event_announcer").active_events(db):
                msg, buttons = v5.participate_event(db, uid, key)
                send_card(uid, msg, buttons)
                return

    clothing_choice = None
    for category, rows in list(v5.CLOTHING.items()) + list(v5.EVENT_CLOTHING.items()):
        for name, _, _ in rows:
            if text.endswith(name) or text.startswith("🛒 " + name) or text.startswith("✅ " + name):
                clothing_choice = (category, name); break
        if clothing_choice: break
    if clothing_choice:
        msg, buttons = v5.buy_wardrobe(db, uid, *clothing_choice); send(uid, msg, buttons); return
    weapon_choice = next((name for name, _, _ in v5.WEAPONS if text.startswith(name)), None)
    if weapon_choice:
        msg, buttons = v5.buy_weapon(db, uid, weapon_choice); send(uid, msg, buttons); return
    premium_choice = next((name for name, _, _ in v5.PREMIUM if text.startswith(name)), None)
    if premium_choice:
        msg, buttons = v5.buy_premium(db, uid, premium_choice); send(uid, msg, buttons); return

    if text == "🎟 Промокод":
        send(uid, "🎟 UNDERGROUND PASS\n\nИспользование: /promo КОД\n\nСекретные дропы появляются во время событий.", [["🏙️ Главное меню"]])
        return
    if low.startswith("/promo "):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            send(uid, "Использование: /promo КОД", [["🎟 Промокод"], ["🏙️ Главное меню"]])
            return
        ok, msg = db.redeem_promo(user["id"], parts[1].strip())
        send(uid, msg, [["🎟 Промокод"], ["🏙️ Главное меню"]])
        return

    if text == "🎰 Казино":
        send_card(uid, "🎰 КАЗИНО\n\nМинимальная ставка $10 000.", kb_casino(), key="casino"); return
    if text == "📊 Статистика казино":
        send_card(uid, game.casino_info(user["id"]), kb_casino(), key="casino"); return
    if text == "🎯 Миссии":
        send(uid, game.missions(user["id"]), [["💼 Рабочая смена"], ["💵 Заработок"], ["🎰 Азарт"], ["🍀 Удача"], ["💰 Капитал"], ["🤝 Связи"], ["🏙️ Главное меню"]]); return
    mission_map={"💼 Рабочая смена":"work_3","💵 Заработок":"earn_100k","🎰 Азарт":"casino_3","🍀 Удача":"casino_win","💰 Капитал":"rich","🤝 Связи":"ref_1"}
    if text in mission_map:
        send(uid, game.claim_mission(user["id"],mission_map[text]), [["🎯 Миссии"], ["🏙️ Главное меню"]]); return
    if text == "📩 СМС":
        send(uid, game.sms(user["id"]), [["💼 Первое дело","🚗 Первая машина"],["🏢 Свой бизнес"],["🏙️ Главное меню"]]); return
    sms_task_map={"💼 Первое дело":"first_job","🚗 Первая машина":"first_car","🏢 Свой бизнес":"first_business"}
    if text in sms_task_map:
        send(uid, game.complete_sms_task(user["id"],sms_task_map[text]), [["📩 СМС"],["🏙️ Главное меню"]]); return
    if text == "📖 Сюжет":
        send(uid, game.story(user["id"]), [["📖 Следующая глава"], ["🏙️ Главное меню"]]); return
    if text == "📖 Следующая глава":
        r = db.story(user["id"])
        chapter = int(r["chapter"])
        if chapter == 1 and not db.sms_task_rows(user["id"], ["first_job"]).get("first_job", {}).get("completed", 0):
            send(uid, "📖 ГЛАВА ЗАКРЫТА\n\nСначала выполни первую рабочую смену — сюжет не продвигается без реального действия.", [["💼 Работа"], ["📖 Сюжет"], ["🏙️ Главное меню"]])
            return
        if chapter == 2:
            tasks = db.sms_task_rows(user["id"], ["first_car", "first_business"])
            missing = [label for code, label in (("first_car", "купи первую машину"), ("first_business", "открой первый бизнес")) if not tasks.get(code, {}).get("completed", 0)]
            if missing:
                send(uid, "📖 ГЛАВА ЗАКРЫТА\n\nЧтобы открыть следующую главу, нужно: " + " и ".join(missing) + ".", [["🚗 Авто"], ["🏢 Бизнес"], ["📖 Сюжет"], ["🏙️ Главное меню"]])
                return
        if chapter >= len(game.STORY):
            send(uid, "📖 СЮЖЕТ\n\n🏆 Все доступные главы пройдены. Новые главы появятся в следующих обновлениях.", [["🏙️ Главное меню"]])
            return
        db.story_set(user["id"], chapter + 1, 0)
        send(uid, game.story(user["id"]), [["📖 Следующая глава"], ["🏙️ Главное меню"]]); return
    if text == "🏆 Ачивки":
        send(uid, game.achievements_full(user["id"]), [["🏙️ Главное меню"]]); return
    if text == "📱 Телефон":
        send(uid, game.phone(user["id"]), kb_phone()); return
    if text == "👥 Контакты":
        send(uid, game.phone(user["id"]), kb_phone()); return
    if text == "➕ Добавить контакт":
        set_state(uid, "phone_add")
        send(uid, "➕ Введи VK ID игрока, которого хочешь добавить в телефон.", [["❌ Отмена"]]); return
    if text == "➖ Удалить контакт":
        set_state(uid, "phone_remove")
        send(uid, "➖ Введи VK ID контакта для удаления.", [["❌ Отмена"]]); return
    if text == "🤝 NPC города":
        send(uid, game.npc_menu(user["id"]), kb_npc()); return
    npc_map={"💰 Дилер":"dealer","🕴️ Фиксер":"fixer","🔧 Механик":"mechanic","🕵️ Информатор":"informant"}
    if text in npc_map:
        code = npc_map[text]
        send(uid, game.npc(user["id"], code), kb_npc(code)); return
    npc_action_map = {label: code for code, label in NPC_ACTION_BUTTONS.items()}
    if text in npc_action_map:
        code = npc_action_map[text]
        send(uid, game.npc_action(user["id"], code), kb_npc(code)); return
    if text in ("🎲 Кости", "🎰 Слоты", "🎯 Рулетка", "🃏 Blackjack"):
        send_card(uid, game.casino(user["id"], text), kb_casino(), key="casino"); return

    if text == "🏦 Банк":
        u = db.user(user["id"])
        send(uid, f"🏦 БАНК\n\n💵 Наличные: {money(u['balance'])}\n🏦 На счёте: {money(u['bank'])}\n\nВыбери операцию:", kb_bank()); return
    if text == "💵 Положить $10k": send(uid, game.bank(user["id"], "deposit", 10_000), kb_bank()); return
    if text == "💸 Снять $10k": send(uid, game.bank(user["id"], "withdraw", 10_000), kb_bank()); return
    if text == "💵 Внести сумму": set_state(uid, "bank_in"); send(uid, "💵 Введи сумму для пополнения банка:\n\nПример: 37500", [["❌ Отмена"]]); return
    if text == "💸 Снять сумму": set_state(uid, "bank_out"); send(uid, "💸 Введи сумму для снятия из банка:\n\nПример: 37500", [["❌ Отмена"]]); return
    if low.startswith("/bank "):
        try:
            p = text.split()
            if len(p) != 3 or p[1] not in ("in", "deposit", "out", "withdraw"):
                raise ValueError
            action = "deposit" if p[1] in ("in", "deposit") else "withdraw"
            amount = int(p[2].replace(" ", ""))
            if amount <= 0:
                raise ValueError
            send(uid, game.bank(user["id"], action, amount), kb_bank())
        except (ValueError, IndexError):
            send(uid, "Использование: /bank in SUM или /bank out SUM", kb_bank())
        return
    if text == "🎁 Бонус" or low == "/daily": send_card(uid, game.daily(user["id"]), main_kb(uid), key="bonus"); return
    if text == "🏆 Достижения" or low == "/achievements": send(uid, game.achievements(user["id"]), main_kb(uid)); return

    if text == "👥 Игроки":
        send(uid, "👥 ИГРОКИ\n\n💸 Перевод — отправь VK ID и сумму\n/scam VK_ID — скам\n/rob VK_ID — ограбление\n/ref — реферальная ссылка\n/top — рейтинг", [["💸 Перевод", "/ref"], ["🏆 Рейтинг", "🏙️ Главное меню"]]); return
    if text == "💸 Перевод": set_state(uid, "pay"); send(uid, "💸 Введи двумя числами: VK_ID СУММА\n\nПример: 123456789 37500", [["❌ Отмена"]]); return
    if low == "/ref": send(uid, game.ref_link(user["id"]), main_kb(uid)); return
    if low == "/top" or text == "🏆 Рейтинг":
        send_card(uid, "🏆 РЕЙТИНГИ ГОРОДА\n\nВыбери категорию и сравни результаты игроков:", [["💰 Богатейшие", "⭐ Уровень"], ["✨ Опыт", "🚗 Автопарк"], ["🏢 Бизнесы", "🤝 Рефералы"], ["🏆 Достижения"], ["🏙️ Главное меню"]], key="rating"); return
    rating_categories = {
        "💰 Богатейшие": "wealth", "⭐ Уровень": "level", "✨ Опыт": "xp",
        "🚗 Автопарк": "cars", "🏢 Бизнесы": "business",
        "🤝 Рефералы": "referrals", "🏆 Достижения": "achievements",
    }
    if text in rating_categories:
        send_card(uid, db.top_category(rating_categories[text]), [["💰 Богатейшие", "⭐ Уровень"], ["✨ Опыт", "🚗 Автопарк"], ["🏢 Бизнесы", "🤝 Рефералы"], ["🏆 Достижения"], ["🏆 Рейтинг", "🏙️ Главное меню"]], key="rating")
        return
    if low.startswith("/pay "):
        try:
            p = text.split(); send(uid, game.transfer(user["id"], int(p[1]), int(p[2])), main_kb(uid))
        except (ValueError, IndexError): send(uid, "Использование: /pay VK_ID SUM", main_kb(uid))
        return
    if text == "⚔️ Дуэли" or low == "/duel":
        send(uid, "⚔️ ДУЭЛИ\n\nСтавка — 1 000 игровой валюты с каждого. Вызов действует 5 минут. Выбери действие:", [
            ["⚔️ Вызвать игрока", "🛡 Принять вызов"],
            ["🏙️ Главное меню"],
        ])
        return
    if text == "⚔️ Вызвать игрока":
        set_state(uid, "duel_challenge")
        send(uid, "⚔️ ВЫЗОВ НА ДУЭЛЬ\n\nВведи VK ID игрока. У обоих участников должно быть не менее 1 000 $.", [["❌ Отмена"]])
        return
    if text == "🛡 Принять вызов":
        set_state(uid, "duel_accept")
        send(uid, "🛡 ПРИНЯТЬ ВЫЗОВ\n\nВведи ID дуэли, который прислал соперник. Вызов действует 5 минут.", [["❌ Отмена"]])
        return
    if low.startswith("/duel accept "):
        try:
            duel_id = int(text.split()[2])
            send(uid, duels.accept(uid, duel_id), [["⚔️ Дуэль"], ["🏙️ Главное меню"]])
        except (ValueError, IndexError):
            send(uid, "Использование: /duel accept ID", main_kb(uid))
        return
    if low.startswith("/duel "):
        try:
            target_vk = int(text.split()[1])
            send(uid, duels.challenge(uid, target_vk), [["⚔️ Дуэль"], ["🏙️ Главное меню"]])
        except (ValueError, IndexError):
            send(uid, "Использование: /duel VK_ID", main_kb(uid))
        return
    if low.startswith("/scam ") or low.startswith("/rob "):
        try:
            p = text.split(); send(uid, game.attack(user["id"], int(p[1]), "scam" if low.startswith("/scam") else "rob"), main_kb(uid))
        except (ValueError, IndexError): send(uid, "Использование: /scam VK_ID или /rob VK_ID", main_kb(uid))
        return

    if role_ui.main_button(uid):
        if text in ("👑 Центр владельца", "⚙️ Панель администратора", "🛡 Панель модератора"):
            handled, response, rows = admin.handle(uid, text)
            if handled:
                if response.startswith("__BROADCAST_EXEC__|"):
                    execute_broadcast(uid, response.split("|", 1)[1]); return
                if response == "__MAIN__":
                    send_card(uid, "🏙 Главное меню", main_kb(uid)); return
                send_card(uid, response, rows); return

        handled, response, rows = admin.handle(uid, text)
        if handled:
            # Internal broadcast marker must be executed, never shown as a chat message.
            if response.startswith("__BROADCAST_EXEC__|"):
                execute_broadcast(uid, response.split("|", 1)[1]); return
            if response == "__MAIN__":
                send_card(uid, "🏙 Главное меню", main_kb(uid)); return
            send_card(uid, response, rows); return

    if has_admin_access(uid):
        if low.startswith("/broadcast "):
            payload = text.split(maxsplit=1)[1].strip()
            if payload:
                last = BROADCAST_LAST.get(uid, 0)
                remaining = BROADCAST_COOLDOWN - (time.time() - last)
                if remaining > 0:
                    send(uid, f"⏳ Повтори рассылку через {int(remaining) + 1} сек.", [[role_ui.main_button(uid) or "👑 Админ-панель"]])
                    return
                admin.state[uid] = ("broadcast", payload)
                send(uid, f"📢 ПРЕДПРОСМОТР РАССЫЛКИ\n\n{payload}\n\nОтправить всем игрокам?", [["✅ Отправить", "❌ Отмена"]])
            return
        if admin.state.get(uid) and isinstance(admin.state.get(uid), tuple) and admin.state[uid][0] == "broadcast":
            state = admin.state.pop(uid)
            if text == "❌ Отмена":
                send(uid, "Рассылка отменена.", [[role_ui.main_button(uid) or "👑 Админ-панель"]]); return
            if text == "✅ Отправить":
                last = BROADCAST_LAST.get(uid, 0)
                remaining = BROADCAST_COOLDOWN - (time.time() - last)
                if remaining > 0:
                    send(uid, f"⏳ Повтори рассылку через {int(remaining) + 1} сек.", [[role_ui.main_button(uid) or "👑 Админ-панель"]]); return
                execute_broadcast(uid, state[1])
                return
            admin.state[uid] = state
        handled, response, rows = admin.handle(uid, text)
        if handled:
            if response.startswith("__BROADCAST_EXEC__|"):
                execute_broadcast(uid, response.split("|", 1)[1]); return
            if response == "__MAIN__":
                send_card(uid, "🏙 Главное меню", kb_main(True)); return
            send_card(uid, response, rows); return
        if low.startswith("/admin"):
            send_card(uid, game.admin_command(user["id"], text), [["👑 Админ-панель"], ["🏙️ Главное меню"]]); return

    if text in ("◀️ Назад", "🏙️ Главное меню"):
        send_card(uid, "🏙 Главное меню", main_kb(uid)); return
    send(uid, "🤔 Неизвестная команда. Нажми «❓ Помощь» или /menu.", main_kb(uid))


def business_worker():
    while True:
        try:
            db.tick_all_businesses()
            from business_expansion import tick_all_portfolios
            tick_all_portfolios(db)
        except Exception:
            logging.exception("Ошибка фонового тика бизнеса")
        time.sleep(60)


def player_reminder_worker():
    """Send sparse, state-aware reminders; every reminder has its own persistent cooldown."""
    from vk_api.keyboard import VkKeyboard, VkKeyboardColor

    profile_name_cache = {}

    def display_name(vk_id, nickname):
        # Prefer a custom in-game nickname; otherwise use the VK profile name.
        nickname = str(nickname or "").strip()
        if nickname and not nickname.startswith("Игрок"):
            return nickname
        vk_id = int(vk_id)
        if vk_id not in profile_name_cache:
            try:
                profiles = vk.users.get(user_ids=[vk_id], fields="first_name,last_name")
                profile = profiles[0] if profiles else {}
                full_name = " ".join(
                    part.strip() for part in
                    (str(profile.get("first_name", "")), str(profile.get("last_name", "")))
                    if part and part.strip()
                )
                profile_name_cache[vk_id] = full_name or nickname or "бандит"
            except Exception:
                logging.warning("Не удалось получить имя VK для vk_id=%s; использую игровой ник", vk_id)
                profile_name_cache[vk_id] = nickname or "бандит"
        return profile_name_cache[vk_id]

    inactive_after = 24 * 60 * 60
    business_idle_after = 2 * 60 * 60
    inactivity_cooldown = 72 * 60 * 60
    business_cooldown = 24 * 60 * 60

    while True:
        try:
            now = int(time.time())
            with db.connect() as c:
                players = c.execute(
                    "SELECT u.id,u.vk_id,u.nickname,u.onboarding_done,a.last_seen "
                    "FROM users u JOIN player_activity a ON a.user_id=u.id "
                    "WHERE u.banned=0"
                ).fetchall()
                businesses = {
                    int(row["user_id"]): row
                    for row in c.execute("SELECT user_id,stock,balance FROM businesses").fetchall()
                }

            for player in players:
                user_id = int(player["id"])
                vk_id = int(player["vk_id"])
                name = display_name(vk_id, player["nickname"])
                last_seen = int(player["last_seen"])
                idle = now - last_seen
                if idle < business_idle_after:
                    continue

                message = None
                button = "🏙️ Главное меню"
                reminder_key = None
                cooldown = business_cooldown

                business = businesses.get(user_id)
                if business and int(business["stock"]) <= 60 and idle >= business_idle_after:
                    reminder_key = "low_stock"
                    if db.reminder_due(user_id, reminder_key, cooldown, now):
                        message = (
                            "📦 СКЛАД НА ИСХОДЕ\n\n"
                            f"{name}, запасы сырья почти закончились. Пополни склад, "
                            "пока бизнес не остановился и прибыль не просела."
                        )
                        button = "💼 Бизнес"
                elif business and int(business["balance"]) > 0 and idle >= business_idle_after:
                    reminder_key = "business_profit"
                    if db.reminder_due(user_id, reminder_key, cooldown, now):
                        message = (
                            "💰 ПРИБЫЛЬ ЖДЁТ!\n\n"
                            f"{name}, твой бизнес накопил деньги. Загляни в город, проверь кассу "
                            "и забери заработанное."
                        )
                        button = "💼 Бизнес"
                elif idle >= inactive_after and int(player["onboarding_done"]):
                    reminder_key = "city_return"
                    cooldown = inactivity_cooldown
                    if db.reminder_due(user_id, reminder_key, cooldown, now):
                        message = (
                            "🏙️ ГОРОД ЗАЖДАЛСЯ!\n\n"
                            f"{name}, давно тебя не было в городе. Проверь бизнес, загляни в события "
                            "и посмотри, что изменилось в Bandit City."
                        )
                        button = "🏙️ Главное меню"

                if not message or not reminder_key:
                    continue
                keyboard = VkKeyboard(one_time=False)
                keyboard.add_button(button, color=VkKeyboardColor.PRIMARY)
                try:
                    vk.messages.send(
                        user_id=vk_id,
                        random_id=random.randint(1, 2_147_483_647),
                        message=message,
                        keyboard=keyboard.get_keyboard(),
                    )
                    db.mark_reminder_sent(user_id, reminder_key, now)
                    time.sleep(0.15)
                except Exception:
                    # Do not advance cooldown on a failed send; retry on a later worker pass.
                    logging.exception("Не удалось отправить напоминание (vk_id=%s, key=%s)", vk_id, reminder_key)
        except Exception:
            logging.exception("Ошибка службы персональных напоминаний")
        time.sleep(900)


def main():
    # Все фоновые службы изолированы от Long Poll: их сбой не останавливает игру.
    from diagnostics import diagnostics_worker
    from event_announcer import event_announcer_worker

    workers = [
        (lambda: scheduled_memorial_worker(db, vk, GROUP_ID), "stas-memorial-scheduled"),
        (lambda: announce_new_release(db, vk, GROUP_ID, attachment=release_card_attachment()), "release-announcement"),
        (business_worker, "business-worker"),
        (player_reminder_worker, "player-reminders"),
        (lambda: event_announcer_worker(db, vk, GROUP_ID, admin_ids=ADMIN_IDS), "event-announcer"),
        (lambda: diagnostics_worker(db), "auto-diagnostics"),
    ]
    for target, name in workers:
        threading.Thread(target=target, name=name, daemon=True).start()

    logging.info("Bandit City запущен. Фоновые службы: %s", ", ".join(name for _, name in workers))
    while True:
        try:
            for event in longpoll.listen():
                try:
                    if event.type == VkEventType.MESSAGE_NEW and event.to_me:
                        process(
                            event.user_id,
                            event.text or "",
                            {
                                "attachments": getattr(event, "attachments", None),
                                "object": getattr(event, "object", None),
                                "raw": getattr(event, "raw", None),
                                "data": getattr(event, "data", None),
                                "extra": getattr(event, "extra", None),
                            },
                        )
                except Exception:
                    logging.exception("Ошибка обработки сообщения")
        except Exception:
            # Автоматически переподключаем Long Poll после временной ошибки сети/API.
            logging.exception("Long Poll завершился с ошибкой; повтор через 5 секунд")
            time.sleep(5)


if __name__ == "__main__": main()