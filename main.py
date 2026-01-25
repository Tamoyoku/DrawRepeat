import asyncio
from aiogram import Bot, Dispatcher, types
from aiogram.types import LabeledPrice
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

BOT_TOKEN = "8379227321:AAHNnh6jHmAkIn81Y_UtAewe1L9O1_JggTs"
LINK_AFTER_PAYMENT = "https://t.me/+eoMRD4W1thI2Zjdi"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# FSM для доната
class DonateState(StatesGroup):
    waiting_amount = State()

# /start
@dp.message(Command("start"))
async def start(message: types.Message):
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text="💎 Купить доступ (250⭐)",
                    callback_data="buy"
                )
            ],
            [
                types.InlineKeyboardButton(
                    text="💖 Донат (любая сумма ⭐)",
                    callback_data="donate"
                )
            ]
        ]
    )

    await message.answer(
        "🔥 Доступ к VIP-контенту\n\n"
        "Выберите вариант оплаты:",
        reply_markup=keyboard
    )

# Купить VIP
@dp.callback_query(lambda c: c.data == "buy")
async def buy(callback: types.CallbackQuery):
    prices = [LabeledPrice(label="VIP доступ", amount=250)]

    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title="VIP доступ",
        description="Полный доступ к закрытому контенту",
        payload="vip_access",
        currency="XTR",
        prices=prices
    )
    await callback.answer()

# Донат — запрос суммы
@dp.callback_query(lambda c: c.data == "donate")
async def donate(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer(
        "💖 Введите сумму доната в ⭐\n\n"
        "Например: 50"
    )
    await state.set_state(DonateState.waiting_amount)
    await callback.answer()

# Получаем сумму доната
@dp.message(DonateState.waiting_amount)
async def process_donate_amount(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("❌ Введите число, например: 100")
        return

    stars = int(message.text)

    if stars < 1:
        await message.answer("❌ Минимум 1 ⭐")
        return

    # Переводим в минимальные единицы Stars (1⭐ = 100 единиц)
    amount = stars * 1

    prices = [LabeledPrice(label=f"Донат {stars}⭐", amount=amount)]

    await bot.send_invoice(
        chat_id=message.from_user.id,
        title="Донат",
        description=f"Поддержка на {stars} ⭐",
        payload=f"donate_{stars}",
        currency="XTR",
        prices=prices
    )

    await state.clear()


# Подтверждение оплаты
@dp.pre_checkout_query()
async def pre_checkout(pre_checkout_query: types.PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

# Успешная оплата
@dp.message(lambda m: m.successful_payment is not None)
async def successful_payment(message: types.Message):
    await message.answer(
        "✅ Спасибо за оплату!\n\n"
        f"🔗 Ваша ссылка:\n{LINK_AFTER_PAYMENT}\n\n"
        "💎 Добро пожаловать!"
    )

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
