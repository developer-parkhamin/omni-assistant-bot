from __future__ import annotations

import logging
from typing import Awaitable, Callable, Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.adapters.base import MessengerAdapter, UnifiedMessage, UnifiedReply, clean_plain_text
from app.config import get_settings

logger = logging.getLogger(__name__)


class TelegramAdapter(MessengerAdapter):
    platform = "telegram"

    def __init__(self, message_handler: Callable[[UnifiedMessage], Awaitable[UnifiedReply]]) -> None:
        self.settings = get_settings()
        self.message_handler = message_handler
        self.app: Optional[Application] = None

    def build_application(self) -> Optional[Application]:
        if not self.settings.telegram_bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN not set; Telegram adapter disabled.")
            return None

        self.app = Application.builder().token(self.settings.telegram_bot_token).build()
        self.app.add_handler(MessageHandler(filters.TEXT, self._on_text))
        self.app.add_handler(MessageHandler(filters.PHOTO, self._on_photo))
        self.app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self._on_audio))
        self.app.add_handler(MessageHandler(filters.Document.ALL, self._on_document))
        self.app.add_handler(CallbackQueryHandler(self._on_callback))
        return self.app

    async def start(self) -> None:
        if not self.app:
            self.build_application()
        if not self.app:
            return
        await self.app.initialize()
        await self.app.start()
        if self.settings.telegram_mode == "polling" and self.app.updater:
            await self.app.updater.start_polling(drop_pending_updates=True)
            logger.info("Telegram adapter started in LONG POLLING mode.")
        elif self.settings.telegram_mode == "webhook":
            webhook_url = f"{self.settings.base_url.rstrip('/')}/webhook/telegram"
            await self.app.bot.set_webhook(
                url=webhook_url,
                secret_token=self.settings.webhook_secret_token,
            )
            logger.info("Telegram webhook registered at %s", webhook_url)

    async def stop(self) -> None:
        if not self.app:
            return
        if self.app.updater and self.app.updater.running:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()

    async def process_webhook_update(self, payload: dict) -> None:
        if not self.app:
            return
        update = Update.de_json(payload, self.app.bot)
        await self.app.process_update(update)

    async def send_reply(
        self,
        chat_id: str,
        reply: UnifiedReply,
        *,
        reply_token: Optional[str] = None,
    ) -> None:
        if not self.app:
            return
        markup = None
        if reply.buttons:
            # Clean 2-column grid; full-width row for navigation/cancel buttons
            rows: list[list[InlineKeyboardButton]] = []
            current_row: list[InlineKeyboardButton] = []
            for btn in reply.buttons:
                tg_btn = InlineKeyboardButton(btn.label, callback_data=btn.callback_data)
                is_full_width = btn.callback_data in ("menu:home", "wiz:cancel") or len(btn.label) > 16
                if is_full_width:
                    if current_row:
                        rows.append(current_row)
                        current_row = []
                    rows.append([tg_btn])
                else:
                    current_row.append(tg_btn)
                    if len(current_row) == 2:
                        rows.append(current_row)
                        current_row = []
            if current_row:
                rows.append(current_row)
            markup = InlineKeyboardMarkup(rows)
        else:
            # Remove any previously shown bottom keyboard for clean natural-language chat
            markup = ReplyKeyboardRemove()

        clean_text = clean_plain_text(reply.text)

        if reply.photo_path:
            try:
                with open(reply.photo_path, "rb") as f:
                    await self.app.bot.send_photo(
                        chat_id=int(chat_id),
                        photo=f,
                        caption=clean_text[:1000],
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("send_photo failed (%s); falling back to text.", exc)
                await self.app.bot.send_message(chat_id=int(chat_id), text=clean_text[:4096])
        elif reply.audio_path:
            try:
                with open(reply.audio_path, "rb") as f:
                    await self.app.bot.send_audio(
                        chat_id=int(chat_id),
                        audio=f,
                        caption=clean_text[:1000],
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("send_audio failed (%s); falling back to text.", exc)
                await self.app.bot.send_message(chat_id=int(chat_id), text=clean_text[:4096])
        elif reply.file_path:
            with open(reply.file_path, "rb") as f:
                await self.app.bot.send_document(
                    chat_id=int(chat_id),
                    document=f,
                    caption=clean_text[:1000],
                    reply_markup=markup,
                )
        else:
            await self.app.bot.send_message(
                chat_id=int(chat_id),
                text=clean_text[:4096],
                reply_markup=markup,
            )

        # Start 240s interactive usage countdown message if a coupon was dispensed
        if reply.coupon_timer_id:
            from app.core.coupons import build_coupon_check_text, start_coupon_countdown_timer

            title = reply.coupon_timer_title or "쿠폰"
            timer_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ 사용 완료 (썼어요!)", callback_data=f"cp:used:{reply.coupon_timer_id}"),
                        InlineKeyboardButton("❌ 안 썼어요 (보관)", callback_data=f"cp:keep:{reply.coupon_timer_id}"),
                    ]
                ]
            )
            sent_msg = await self.app.bot.send_message(
                chat_id=int(chat_id),
                text=build_coupon_check_text(title, 240, 240),
                reply_markup=timer_markup,
            )
            await start_coupon_countdown_timer(
                bot=self.app.bot,
                chat_id=int(chat_id),
                message_id=sent_msg.message_id,
                coupon_id=reply.coupon_timer_id,
                title=title,
                total_seconds=240,
                step_seconds=5,
            )

    async def _dispatch(self, msg: UnifiedMessage) -> None:
        reply = await self.message_handler(msg)
        await self.send_reply(msg.chat_id, reply)

    async def _on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_user:
            return
        msg = UnifiedMessage(
            platform="telegram",
            user_id=str(update.effective_user.id),
            chat_id=str(update.effective_chat.id),
            text=update.effective_message.text or "",
        )
        await self._dispatch(msg)

    async def _on_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_message.photo:
            return
        # Immediate visual feedback so the user never sees silence during Vision analysis
        try:
            await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="🔍 박하민 AI 비서가 사진을 분석 중입니다... (잠시만 기다려 주세요)",
            )
        except Exception:  # noqa: BLE001
            pass
        photo = update.effective_message.photo[-1]
        tg_file = await context.bot.get_file(photo.file_id)
        data = bytes(await tg_file.download_as_bytearray())
        msg = UnifiedMessage(
            platform="telegram",
            user_id=str(update.effective_user.id),
            chat_id=str(update.effective_chat.id),
            text=update.effective_message.caption or "",
            media_type="image",
            media_bytes=data,
            mime_type="image/jpeg",
        )
        await self._dispatch(msg)

    async def _on_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        voice = update.effective_message.voice or update.effective_message.audio
        if not voice:
            return
        tg_file = await context.bot.get_file(voice.file_id)
        data = bytes(await tg_file.download_as_bytearray())
        msg = UnifiedMessage(
            platform="telegram",
            user_id=str(update.effective_user.id),
            chat_id=str(update.effective_chat.id),
            text=update.effective_message.caption or "",
            media_type="audio",
            media_bytes=data,
            mime_type=getattr(voice, "mime_type", None) or "audio/ogg",
        )
        await self._dispatch(msg)

    async def _on_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_message.document:
            return
        doc = update.effective_message.document
        tg_file = await context.bot.get_file(doc.file_id)
        data = bytes(await tg_file.download_as_bytearray())
        msg = UnifiedMessage(
            platform="telegram",
            user_id=str(update.effective_user.id),
            chat_id=str(update.effective_chat.id),
            text=update.effective_message.caption or "",
            media_type="document",
            media_bytes=data,
            mime_type=doc.mime_type or "application/pdf",
        )
        await self._dispatch(msg)

    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        await query.answer()
        msg = UnifiedMessage(
            platform="telegram",
            user_id=str(update.effective_user.id),
            chat_id=str(update.effective_chat.id),
            callback_data=query.data or "",
        )
        await self._dispatch(msg)
