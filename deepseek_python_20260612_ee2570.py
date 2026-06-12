import asyncio
import aiosqlite
import re
import logging

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ParseMode
from aiogram.utils.markdown import escape_md

# ---------- настройки ----------
BOT_TOKEN = "8819743454:AAE61RNRf4lMiwjc2r1IVpeTLCIuh6EWHPo"
ADMIN_ID = 8644165935

dp = Dispatcher(storage=MemoryStorage())
DB_PATH = "bot.db"
pending_timers = {}  # number_id -> asyncio.Task для тайм-аута кода

# ===================== База данных =====================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance REAL DEFAULT 0.0,
                total_submitted INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS numbers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                number TEXT,
                status TEXT DEFAULT 'awaiting_operator',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_status (
                id INTEGER PRIMARY KEY CHECK (id=1),
                is_working INTEGER NOT NULL DEFAULT 1
            )
        """)
        await db.execute("INSERT OR IGNORE INTO bot_status(id, is_working) VALUES(1,1)")
        # Сброс зависших номеров (после перезапуска)
        await db.execute("UPDATE numbers SET status='awaiting_operator' WHERE status IN ('taken', 'waiting_code')")
        await db.commit()

async def get_bot_status():
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT is_working FROM bot_status WHERE id=1")
        row = await cursor.fetchone()
        return bool(row[0]) if row else True

async def set_bot_status(working: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE bot_status SET is_working=? WHERE id=1", (int(working),))
        await db.commit()

async def get_user(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
        await db.commit()
        cursor = await db.execute("SELECT balance, total_submitted FROM users WHERE user_id=?", (user_id,))
        return await cursor.fetchone()

async def update_balance(user_id, amount):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (amount, user_id))
        await db.commit()

async def increment_submitted(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET total_submitted = total_submitted + 1 WHERE user_id=?", (user_id,))
        await db.commit()

async def add_number(user_id, number):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("INSERT INTO numbers(user_id, number) VALUES(?,?)", (user_id, number))
        await db.commit()
        return cursor.lastrowid

async def get_number_by_id(number_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT * FROM numbers WHERE id=?", (number_id,))
        return await cursor.fetchone()

async def update_number_status(number_id, status):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE numbers SET status=? WHERE id=?", (status, number_id))
        await db.commit()

async def delete_number(number_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM numbers WHERE id=?", (number_id,))
        await db.commit()

async def get_pending_numbers():
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT id, user_id, number FROM numbers WHERE status='awaiting_operator' ORDER BY created_at")
        return await cursor.fetchall()

async def create_withdrawal(user_id, amount):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO withdrawals(user_id, amount) VALUES(?,?)", (user_id, amount))
        await db.commit()

async def set_balance_to_zero(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET balance=0 WHERE user_id=?", (user_id,))
        await db.commit()

# ===================== Форматирование номера =====================
def format_phone(raw: str) -> str | None:
    digits = re.sub(r'\D', '', raw)
    if len(digits) == 11 and (digits.startswith('7') or digits.startswith('8')):
        return '+7' + digits[1:]
    elif len(digits) == 10 and digits.startswith('9'):
        return '+7' + digits
    else:
        return None

# ===================== Состояния FSM =====================
class SellMaxStates(StatesGroup):
    waiting_for_numbers = State()
    waiting_for_code = State()

# ===================== Клавиатуры =====================
def main_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Сдать MAX", callback_data="sell_max")],
        [InlineKeyboardButton(text="🔴 Баланс", callback_data="balance")],
        [InlineKeyboardButton(text="🔴 Вывести средства", callback_data="withdraw")]
    ])

def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Назад", callback_data="back_to_start")]
    ])

# ===================== Вспомогательные функции =====================
async def get_status_text():
    working = await get_bot_status()
    return "✅ работает" if working else "❌ не работает"

async def show_main_menu_custom(message: types.Message):
    status = await get_status_text()
    text = (
        f"*Добро пожаловать в РЦК\\!*\n"
        f"Мы скупаем аккаунты в MAX по актуальному прайсу: 6$ = 1 аккаунт\\.\n"
        f"Просьба не пропускать коды и ждать кода от оператора\\.\n\n"
        f"На данный момент бот: {status}"
    )
    await message.answer(text, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)

async def show_main_menu_edit(call: types.CallbackQuery):
    status = await get_status_text()
    text = (
        f"*Добро пожаловать в РЦК\\!*\n"
        f"Мы скупаем аккаунты в MAX по актуальному прайсу: 6$ = 1 аккаунт\\.\n"
        f"Просьба не пропускать коды и ждать кода от оператора\\.\n\n"
        f"На данный момент бот: {status}"
    )
    await call.message.edit_text(text, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)

# ===================== Тайм-аут кода =====================
async def code_timeout(number_id: int, user_id: int, bot: Bot):
    try:
        await asyncio.sleep(90)
        number = await get_number_by_id(number_id)
        if number and number[3] == 'waiting_code':
            # Время истекло – возвращаем номер в очередь
            await update_number_status(number_id, 'awaiting_operator')
            state_user = FSMContext(storage=dp.storage, key=StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id))
            await state_user.clear()
            try:
                await bot.send_message(user_id,
                    "*⏰ Время ожидания истекло\\. Пожалуйста, попробуйте сдать номер заново\\.*",
                    parse_mode=ParseMode.MARKDOWN_V2, reply_markup=main_menu_kb())
            except:
                pass
    except asyncio.CancelledError:
        pass
    finally:
        pending_timers.pop(number_id, None)

# ===================== Команды =====================
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    await show_main_menu_custom(message)

@dp.message(Command("adminownerorkssss17732"))
async def cmd_admin(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    status = await get_status_text()
    text = f"*Админ\\-панель*\nСтатус бота: {status}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Номера", callback_data="admin_numbers")],
        [InlineKeyboardButton(text="🔴 Переключить статус", callback_data="toggle_status")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)

# ===================== Callback-обработчики =====================
@dp.callback_query(F.data == "back_to_start")
async def back_to_start(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await show_main_menu_edit(call)
    await call.answer()

@dp.callback_query(F.data == "sell_max")
async def sell_max(call: types.CallbackQuery, state: FSMContext):
    if not await get_bot_status():
        await call.answer("❌ Бот временно не работает.", show_alert=True)
        return
    text = (
        "*📱 ВВОД НОМЕРА*\n\n"
        "Вы можете отправить несколько номеров сразу \\(максимум 5 за раз\\), каждый с новой строки\\!\n\n"
        "Формат:\n"
        "`8 (999) 123\\-45\\-67`\n"
        "`\\+7 999 123 45 67`\n"
        "`9991234567`\n\n"
        "⚠️ Бот автоматически отформатирует любой российский номер\\!"
    )
    await call.message.edit_text(text, parse_mode=ParseMode.MARKDOWN_V2)
    await state.set_state(SellMaxStates.waiting_for_numbers)
    await call.answer()

@dp.callback_query(F.data == "balance")
async def show_balance(call: types.CallbackQuery):
    user_id = call.from_user.id
    user = await get_user(user_id)
    balance, submitted = user
    text = f"*Ваш текущий баланс:* {balance}$\n*Сдано номеров:* {submitted}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Назад", callback_data="back_to_start")]
    ])
    await call.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

@dp.callback_query(F.data == "withdraw")
async def withdraw_request(call: types.CallbackQuery):
    if not await get_bot_status():
        await call.answer("❌ Бот временно не работает.", show_alert=True)
        return
    user_id = call.from_user.id
    user = await get_user(user_id)
    balance, _ = user
    if balance <= 0:
        await call.answer("❌ Ваш баланс пуст", show_alert=True)
        return
    text = "*Вы действительно хотите вывести ваш баланс?*"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Подтвердить", callback_data="confirm_withdraw"),
         InlineKeyboardButton(text="🔴 Нет", callback_data="cancel_withdraw")]
    ])
    await call.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

@dp.callback_query(F.data == "cancel_withdraw")
async def cancel_withdraw(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await show_main_menu_edit(call)
    await call.answer()

@dp.callback_query(F.data == "confirm_withdraw")
async def confirm_withdraw(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    user_id = call.from_user.id
    user = await get_user(user_id)
    balance, _ = user
    if balance <= 0:
        await call.answer("❌ Баланс пуст", show_alert=True)
        return
    await create_withdrawal(user_id, balance)
    await set_balance_to_zero(user_id)
    text = "*Успешно\\! Ожидайте выплату, среднее ожидание 10\\-100 часов\\.*"
    await call.message.edit_text(text, reply_markup=main_menu_kb(), parse_mode=ParseMode.MARKDOWN_V2)
    user_mention = f"tg://user?id={user_id}"
    admin_msg = f"*Запрос на вывод*\nПользователь: [{user_id}]({user_mention})\nСумма: {balance}$"
    await bot.send_message(ADMIN_ID, admin_msg, parse_mode=ParseMode.MARKDOWN_V2)
    await state.clear()
    await call.answer()

@dp.callback_query(F.data == "admin_numbers")
async def admin_numbers(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    numbers = await get_pending_numbers()
    if not numbers:
        text = "*Нет ожидающих номеров\\.*"
        await call.message.edit_text(text, parse_mode=ParseMode.MARKDOWN_V2)
    else:
        text = "*Ожидающие номера:*"
        kb = InlineKeyboardMarkup(inline_keyboard=[])
        for num_id, uid, number in numbers:
            kb.inline_keyboard.append(
                [InlineKeyboardButton(text=f"🔴 {number} (ID{num_id})", callback_data=f"take_number_{num_id}")]
            )
        kb.inline_keyboard.append([InlineKeyboardButton(text="🔴 Обновить", callback_data="admin_numbers")])
        await call.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

@dp.callback_query(F.data == "toggle_status")
async def toggle_status(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    current = await get_bot_status()
    new_status = not current
    await set_bot_status(new_status)
    status_text = await get_status_text()
    text = f"*Админ\\-панель*\nСтатус бота: {status_text}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Номера", callback_data="admin_numbers")],
        [InlineKeyboardButton(text="🔴 Переключить статус", callback_data="toggle_status")]
    ])
    await call.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer("Статус обновлён", show_alert=True)

@dp.callback_query(F.data.startswith("take_number_"))
async def take_number(call: types.CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    num_id = int(call.data.split("_")[-1])
    number = await get_number_by_id(num_id)
    if not number:
        await call.answer("Номер не найден", show_alert=True)
        return
    await update_number_status(num_id, 'taken')
    user_id = number[1]
    phone = number[2]
    user_text = "*Здравствуйте, оператор сейчас вам вышлет код, ожидайте 2\\-20 минут, мы стараемся как можно быстрее\\.*"
    try:
        await bot.send_message(user_id, user_text, parse_mode=ParseMode.MARKDOWN_V2)
    except:
        await call.answer("Не удалось отправить пользователю", show_alert=True)
        await update_number_status(num_id, 'awaiting_operator')
        return
    text = f"*Взят номер* {phone}\nНажмите готово, когда отправите код\\."
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Готово", callback_data=f"ready_{num_id}")],
        [InlineKeyboardButton(text="🔴 Назад к списку", callback_data="admin_numbers")]
    ])
    await call.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

@dp.callback_query(F.data.startswith("ready_"))
async def ready_to_send_code(call: types.CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    num_id = int(call.data.split("_")[-1])
    number = await get_number_by_id(num_id)
    if not number or number[3] != 'taken':
        await call.answer("Статус номера изменился", show_alert=True)
        return
    user_id = number[1]
    phone = number[2]
    state_user = FSMContext(storage=dp.storage, key=StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id))
    await state_user.set_state(SellMaxStates.waiting_for_code)
    await state_user.update_data(number_id=num_id)
    code_text = (
        "*Укажите код из смс, у вас есть 1 минута 30 секунд\\.*\n"
        "*Если на аккаунте есть пароль, напишите так:* `Код + пароль` \\(без знака \\+\\)"
    )
    try:
        await bot.send_message(user_id, code_text, parse_mode=ParseMode.MARKDOWN_V2)
    except Exception as e:
        await call.answer(f"Ошибка отправки: {e}", show_alert=True)
        # Откатываем статус обратно в очередь, а не в taken
        await update_number_status(num_id, 'awaiting_operator')
        # Очищаем состояние, если успели установить
        try:
            await state_user.clear()
        except:
            pass
        return

    # Меняем статус на waiting_code и запускаем таймер
    await update_number_status(num_id, 'waiting_code')
    timer_task = asyncio.create_task(code_timeout(num_id, user_id, bot))
    pending_timers[num_id] = timer_task

    text = f"*Ожидайте код от пользователя для номера* {phone}\\.\\.\\."
    await call.message.edit_text(text, parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

# ============ Приём кода от пользователя ============
@dp.message(SellMaxStates.waiting_for_code)
async def process_code_input(message: types.Message, state: FSMContext, bot: Bot):
    user_id = message.from_user.id
    data = await state.get_data()
    number_id = data.get("number_id")
    if not number_id:
        await message.answer("Ошибка, начните заново", reply_markup=main_menu_kb())
        await state.clear()
        return
    number = await get_number_by_id(number_id)
    if not number or number[3] != 'waiting_code':
        await message.answer("Время ожидания истекло или статус изменился.", reply_markup=main_menu_kb())
        await state.clear()
        return
    # Экранируем ввод пользователя, чтобы не сломать разметку
    code_text = message.text
    safe_code = escape_md(code_text)
    admin_msg = (
        f"*Код для номера* `{number[2]}`\n"
        f"От пользователя: `{user_id}`\n"
        f"Сообщение: {safe_code}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Подошло", callback_data=f"code_ok_{number_id}"),
         InlineKeyboardButton(text="🔴 Код неверный", callback_data=f"code_bad_{number_id}")]
    ])
    await bot.send_message(ADMIN_ID, admin_msg, reply_markup=kb, parse_mode=ParseMode.MARKDOWN_V2)
    await message.answer("*Код отправлен оператору, ожидайте проверки\\.*", parse_mode=ParseMode.MARKDOWN_V2)

@dp.callback_query(F.data.startswith("code_ok_"))
async def code_correct(call: types.CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    num_id = int(call.data.split("_")[-1])
    number = await get_number_by_id(num_id)
    if not number or number[3] != 'waiting_code':
        await call.answer("Номер уже обработан", show_alert=True)
        await call.message.edit_reply_markup()
        return
    # Отменяем таймер
    timer = pending_timers.pop(num_id, None)
    if timer:
        timer.cancel()
    user_id = number[1]
    phone = number[2]
    await update_balance(user_id, 6.0)
    await increment_submitted(user_id)
    await delete_number(num_id)
    state_user = FSMContext(storage=dp.storage, key=StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id))
    await state_user.clear()
    text = "*Номер успешно подтверждён\\! Ваш баланс пополнен на 6\\$*"
    try:
        await bot.send_message(user_id, text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=main_menu_kb())
    except:
        pass
    await call.message.edit_text(f"*✅ Код для {phone} подтверждён, средства зачислены\\.*", parse_mode=ParseMode.MARKDOWN_V2)
    await call.answer()

@dp.callback_query(F.data.startswith("code_bad_"))
async def code_incorrect(call: types.CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    num_id = int(call.data.split("_")[-1])
    number = await get_number_by_id(num_id)
    if not number or number[3] != 'waiting_code':
        await call.answer("Номер уже обработан", show_alert=True)
        await call.message.edit_reply_markup()
        return
    # Отменяем таймер и удаляем номер (или не удаляем? Оставляем ожидание нового кода)
    # Оставляем номер в waiting_code, чтобы пользователь мог повторно ввести код
    # Но убираем клавиатуру, чтобы админ не нажимал повторно
    await call.message.edit_reply_markup()
    user_id = number[1]
    text = "*❌ Вы ввели не верный код, попробуйте заново\\.*"
    try:
        await bot.send_message(user_id, text, parse_mode=ParseMode.MARKDOWN_V2)
    except:
        pass
    await call.answer()

# ===================== Обработка номеров от пользователя =====================
@dp.message(SellMaxStates.waiting_for_numbers)
async def process_numbers(message: types.Message, state: FSMContext):
    if not await get_bot_status():
        await message.answer("*❌ Бот временно не работает, попробуйте позже\\.*", parse_mode=ParseMode.MARKDOWN_V2)
        await state.clear()
        return
    lines = message.text.strip().split('\n')
    lines = lines[:5]
    phone_numbers = []
    invalid = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        formatted = format_phone(line)
        if formatted:
            phone_numbers.append(formatted)
        else:
            invalid.append(line)
    if not phone_numbers:
        await message.answer("*❌ Не удалось распознать ни одного российского номера\\. Попробуйте снова\\.*", parse_mode=ParseMode.MARKDOWN_V2)
        return
    user_id = message.from_user.id
    saved = []
    for num in phone_numbers:
        await add_number(user_id, num)
        saved.append(num)
    await state.clear()
    nums_str = ", ".join(f"`{num}`" for num in saved)
    text = f"*Здравствуйте, вы успешно указали номер\\(а\\):* {nums_str}\n*Ожидайте оператора, который вышлет код\\.*"
    await message.answer(text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=main_menu_kb())
    if invalid:
        await message.answer(f"*Некоторые номера не распознаны:* {', '.join(invalid)}", parse_mode=ParseMode.MARKDOWN_V2)

# ===================== Точка входа =====================
async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())