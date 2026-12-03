import asyncio
import html
import logging
import os
import secrets
from decimal import Decimal, InvalidOperation

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("escrow-max")

# Only BOT_TOKEN is required. Everything else is optional.
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
FEE_PERCENT = Decimal(os.environ.get("FEE_PERCENT", "2.5"))
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "@your_support_username")
CURRENCY = os.environ.get("CURRENCY", "USD")
DB_PATH = os.environ.get("DB_PATH", "escrow.db")

router = Router()
db: aiosqlite.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    id          TEXT PRIMARY KEY,
    seller_id   INTEGER NOT NULL,
    buyer_id    INTEGER,
    description TEXT NOT NULL,
    amount      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'created',
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

STATUS_LABELS = {
    "created": "Waiting for the other party",
    "joined": "Waiting for payment",
    "funded": "Funded, seller to deliver",
    "delivered": "Delivered, buyer to confirm",
    "confirmed": "Confirmed, payout pending",
    "released": "Completed, funds released",
    "refunded": "Refunded to buyer",
    "disputed": "In dispute",
}


class NewDeal(StatesGroup):
    description = State()
    amount = State()


# ---------- helpers ----------

def fee_for(amount: Decimal) -> Decimal:
    return (amount * FEE_PERCENT / Decimal(100)).quantize(Decimal("0.01"))


def new_deal_id() -> str:
    return secrets.token_hex(4).upper()


async def get_deal(deal_id: str):
    async with db.execute("SELECT * FROM deals WHERE id = ?", (deal_id.upper(),)) as cur:
        return await cur.fetchone()


async def set_status(deal_id: str, status: str):
    await db.execute("UPDATE deals SET status = ? WHERE id = ?", (status, deal_id))
    await db.commit()


def deal_text(deal) -> str:
    amount = Decimal(deal["amount"])
    return (
        f"<b>Deal #{deal['id']}</b>\n"
        f"Item/service: {html.escape(deal['description'])}\n"
        f"Amount: {amount} {CURRENCY}\n"
        f"Service fee ({FEE_PERCENT}%): {fee_for(amount)} {CURRENCY}\n"
        f"Status: {STATUS_LABELS.get(deal['status'], deal['status'])}"
    )


def deal_keyboard(deal, user_id: int):
    rows = []
    status = deal["status"]
    if status == "funded" and user_id == deal["seller_id"]:
        rows.append([InlineKeyboardButton(text="Mark as delivered", callback_data=f"deliver:{deal['id']}")])
    if status == "delivered" and user_id == deal["buyer_id"]:
        rows.append([InlineKeyboardButton(text="Confirm received", callback_data=f"confirm:{deal['id']}")])
    if status in ("funded", "delivered") and user_id in (deal["seller_id"], deal["buyer_id"]):
        rows.append([InlineKeyboardButton(text="Open a dispute", callback_data=f"dispute:{deal['id']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def notify(bot: Bot, user_id, text: str):
    if not user_id:
        return
    try:
        await bot.send_message(user_id, text)
    except Exception as exc:
        log.warning("Could not notify %s: %s", user_id, exc)


def is_admin(message: Message) -> bool:
    return ADMIN_ID != 0 and message.from_user.id == ADMIN_ID


# ---------- user commands ----------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot):
    args = command.args or ""
    if args.startswith("deal_"):
        deal = await get_deal(args[5:])
        if not deal:
            await message.answer("This deal link is not valid.")
            return
        if deal["seller_id"] == message.from_user.id:
            await message.answer("This is your own deal. Share the link with the other party.\n\n" + deal_text(deal))
            return
        if deal["status"] == "created":
            await db.execute(
                "UPDATE deals SET buyer_id = ?, status = 'joined' WHERE id = ?",
                (message.from_user.id, deal["id"]),
            )
            await db.commit()
            deal = await get_deal(deal["id"])
            await message.answer(
                deal_text(deal)
                + "\n\nYou joined this deal as the buyer. Please review the terms with /terms. "
                f"Payment instructions will follow from support ({html.escape(SUPPORT_CONTACT)})."
            )
            await notify(bot, deal["seller_id"], f"A buyer joined deal #{deal['id']}.")
            await notify(
                bot,
                ADMIN_ID,
                f"Deal #{deal['id']} has a buyer. Once payment is received, run /fund {deal['id']}",
            )
        else:
            await message.answer("This deal already has a buyer.")
        return

    await message.answer(
        "Welcome to <b>Escrow Max</b>.\n\n"
        "Payment is held until both sides confirm an online deal.\n\n"
        "/newdeal - create a deal\n"
        "/mydeals - list your deals\n"
        "/fees - pricing\n"
        "/terms - rules\n"
        "/support - get help"
    )


@router.message(Command("fees"))
async def cmd_fees(message: Message):
    await message.answer(
        f"Service fee: {FEE_PERCENT}% of the deal amount. "
        "The fee is always shown on the deal before you proceed."
    )


@router.message(Command("terms"))
async def cmd_terms(message: Message):
    await message.answer(
        "<b>Terms of use (summary)</b>\n"
        "1. Escrow Max acts as a neutral third party for deals you agree on.\n"
        "2. Funds are released only after the buyer confirms receipt, or after a dispute is resolved.\n"
        "3. Either party can open a dispute while a deal is funded or delivered.\n"
        "4. Illegal goods and services are not allowed.\n"
        f"5. Service fee: {FEE_PERCENT}%.\n"
        f"Questions: {html.escape(SUPPORT_CONTACT)}\n\n"
        "Replace this text with your full Terms of Service and Privacy Policy links."
    )


@router.message(Command("support"))
async def cmd_support(message: Message):
    await message.answer(f"Need help? Contact {html.escape(SUPPORT_CONTACT)}.")


@router.message(Command("newdeal"))
async def cmd_newdeal(message: Message, state: FSMContext):
    await state.set_state(NewDeal.description)
    await message.answer("What is being sold? Describe the item or service in one message. Send /cancel to stop.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Cancelled.")


@router.message(NewDeal.description, F.text)
async def deal_description(message: Message, state: FSMContext):
    text = message.text.strip()
    if len(text) < 5 or len(text) > 500:
        await message.answer("Please send a description between 5 and 500 characters.")
        return
    await state.update_data(description=text)
    await state.set_state(NewDeal.amount)
    await message.answer(f"What is the agreed amount in {CURRENCY}? Example: 150")


@router.message(NewDeal.amount, F.text)
async def deal_amount(message: Message, state: FSMContext, bot: Bot):
    try:
        amount = Decimal(message.text.strip().replace(",", ".")).quantize(Decimal("0.01"))
    except InvalidOperation:
        await message.answer("Please send a number, for example 150 or 99.50.")
        return
    if amount <= 0 or amount > Decimal("1000000"):
        await message.answer("Please send an amount greater than 0.")
        return

    data = await state.get_data()
    await state.clear()
    deal_id = new_deal_id()
    await db.execute(
        "INSERT INTO deals (id, seller_id, description, amount) VALUES (?, ?, ?, ?)",
        (deal_id, message.from_user.id, data["description"], str(amount)),
    )
    await db.commit()
    me = await bot.get_me()
    deal = await get_deal(deal_id)
    await message.answer(
        deal_text(deal)
        + f"\n\nSend this link to the other party:\nhttps://t.me/{me.username}?start=deal_{deal_id}"
    )


@router.message(Command("mydeals"))
async def cmd_mydeals(message: Message):
    uid = message.from_user.id
    async with db.execute(
        "SELECT * FROM deals WHERE seller_id = ? OR buyer_id = ? ORDER BY created_at DESC LIMIT 10",
        (uid, uid),
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        await message.answer("You have no deals yet. Use /newdeal.")
        return
    for deal in rows:
        await message.answer(deal_text(deal), reply_markup=deal_keyboard(deal, uid))


# ---------- deal buttons ----------

@router.callback_query(F.data.startswith("deliver:"))
async def cb_deliver(call: CallbackQuery, bot: Bot):
    deal = await get_deal(call.data.split(":")[1])
    if not deal or deal["seller_id"] != call.from_user.id or deal["status"] != "funded":
        await call.answer("Not available.", show_alert=True)
        return
    await set_status(deal["id"], "delivered")
    await call.message.edit_text(deal_text(await get_deal(deal["id"])))
    await notify(bot, deal["buyer_id"], f"Seller marked deal #{deal['id']} as delivered. Please check and confirm in /mydeals.")
    await call.answer("Marked as delivered.")


@router.callback_query(F.data.startswith("confirm:"))
async def cb_confirm(call: CallbackQuery, bot: Bot):
    deal = await get_deal(call.data.split(":")[1])
    if not deal or deal["buyer_id"] != call.from_user.id or deal["status"] != "delivered":
        await call.answer("Not available.", show_alert=True)
        return
    await set_status(deal["id"], "confirmed")
    await call.message.edit_text(deal_text(await get_deal(deal["id"])))
    await notify(bot, deal["seller_id"], f"Buyer confirmed deal #{deal['id']}. Payout is being processed.")
    await notify(bot, ADMIN_ID, f"Deal #{deal['id']} confirmed. Pay the seller, then run /release {deal['id']}")
    await call.answer("Confirmed.")


@router.callback_query(F.data.startswith("dispute:"))
async def cb_dispute(call: CallbackQuery, bot: Bot):
    deal = await get_deal(call.data.split(":")[1])
    if (
        not deal
        or call.from_user.id not in (deal["seller_id"], deal["buyer_id"])
        or deal["status"] not in ("funded", "delivered")
    ):
        await call.answer("Not available.", show_alert=True)
        return
    await set_status(deal["id"], "disputed")
    await call.message.edit_text(deal_text(await get_deal(deal["id"])))
    other = deal["buyer_id"] if call.from_user.id == deal["seller_id"] else deal["seller_id"]
    await notify(bot, other, f"A dispute was opened on deal #{deal['id']}. Support will contact you.")
    await notify(bot, ADMIN_ID, f"Dispute opened on deal #{deal['id']}. Use /release or /refund after review.")
    await call.answer("Dispute opened. Support will contact you.", show_alert=True)


# ---------- admin commands ----------

async def admin_transition(message: Message, command: CommandObject, bot: Bot, allowed: tuple, new_status: str, notice: str):
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Usage: /command DEAL_ID")
        return
    deal = await get_deal(command.args.strip())
    if not deal:
        await message.answer("Deal not found.")
        return
    if deal["status"] not in allowed:
        await message.answer(f"Cannot do this while status is '{deal['status']}'.")
        return
    await set_status(deal["id"], new_status)
    await message.answer(f"Deal #{deal['id']} is now: {new_status}")
    await notify(bot, deal["seller_id"], notice.format(id=deal["id"]))
    await notify(bot, deal["buyer_id"], notice.format(id=deal["id"]))


@router.message(Command("fund"))
async def cmd_fund(message: Message, command: CommandObject, bot: Bot):
    await admin_transition(message, command, bot, ("joined",), "funded", "Deal #{id} is funded. Seller can now deliver.")


@router.message(Command("release"))
async def cmd_release(message: Message, command: CommandObject, bot: Bot):
    await admin_transition(message, command, bot, ("confirmed", "disputed"), "released", "Deal #{id} is complete. Funds were released to the seller.")


@router.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, bot: Bot):
    await admin_transition(message, command, bot, ("disputed", "funded"), "refunded", "Deal #{id} was refunded to the buyer.")


# ---------- startup ----------

async def main():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute(SCHEMA)
    await db.commit()

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    log.info("Escrow Max bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
