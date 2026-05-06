"""
FunPay Telegram Bot - Админка + Система продавцов
Поддерживает: админские команды, управление продавцами, статистику
"""

import requests
import time
import json
import logging
import sqlite3
import os
from datetime import datetime
from typing import Dict, List, Optional
from threading import Thread

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler, 
    MessageHandler, filters, ContextTypes
)

# ========== НАСТРОЙКИ (ЧЕРЕЗ ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ) ==========
GOLDEN_KEY = os.environ.get("FUNPAY_GOLDEN_KEY", "ваш_golden_key_сюда")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "ваш_токен_от_BotFather")
ADMIN_IDS = os.environ.get("ADMIN_IDS", "")  # ID админов через запятую, например: "123456789,987654321"

# ========== НАСТРОЙКИ АВТОВЫДАЧИ ==========
AUTO_DELIVERY = {}  # Заполните при необходимости

# ========== ЛОГИРОВАНИЕ ==========
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ========== БАЗА ДАННЫХ ==========
def init_db():
    conn = sqlite3.connect('funpay_bot.db')
    cursor = conn.cursor()
    
    # Таблица продавцов
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sellers (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            role TEXT DEFAULT 'seller',  -- 'admin' или 'seller'
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Таблица чатов FunPay
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS funpay_chats (
            chat_id TEXT PRIMARY KEY,
            funpay_username TEXT,
            lot_id TEXT,
            product TEXT,
            assigned_to INTEGER,  -- Telegram ID продавца
            order_status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP,
            FOREIGN KEY (assigned_to) REFERENCES sellers(telegram_id)
        )
    ''')
    
    # Таблица сообщений
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS messages_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT,
            sender TEXT,
            message TEXT,
            direction TEXT,  -- 'incoming' или 'outgoing'
            seller_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Таблица соответствия TG Chat ID → FunPay Chat ID
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tg_to_funpay (
            tg_chat_id INTEGER PRIMARY KEY,
            funpay_chat_id TEXT,
            funpay_username TEXT,
            lot_id TEXT,
            seller_id INTEGER
        )
    ''')
    
    # Таблица действий (логирование)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_id INTEGER,
            action TEXT,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    conn.commit()
    return conn

conn = init_db()

# ========== FUNPAY API ==========
class FunPayAPI:
    def __init__(self, golden_key: str):
        self.session = requests.Session()
        self.session.cookies.set("golden_key", golden_key, domain="funpay.com")
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "X-Requested-With": "XMLHttpRequest"
        })
        self.base_url = "https://funpay.com"
        
    def get_chats(self) -> List[Dict]:
        """Получение списка активных чатов"""
        try:
            response = self.session.get(f"{self.base_url}/messages/?ajax=1", timeout=10)
            if response.status_code == 200:
                return response.json()
            return []
        except Exception as e:
            logger.error(f"Ошибка получения чатов: {e}")
            return []
    
    def get_messages(self, chat_id: str, last_msg_id: int = 0) -> List[Dict]:
        """Получение сообщений из чата"""
        try:
            params = {"chat_id": chat_id, "last_msg_id": last_msg_id}
            response = self.session.get(f"{self.base_url}/messages/history/", params=params, timeout=10)
            if response.status_code == 200:
                return response.json()
            return []
        except Exception as e:
            logger.error(f"Ошибка получения сообщений: {e}")
            return []
    
    def send_message(self, chat_id: str, text: str) -> bool:
        """Отправка сообщения в FunPay"""
        try:
            data = {"chat_id": chat_id, "text": text}
            response = self.session.post(f"{self.base_url}/messages/send/", data=data, timeout=10)
            logger.info(f"Сообщение отправлено в чат {chat_id}: {text[:50]}...")
            return response.status_code == 200
        except Exception as e:
            logger.error(f"Ошибка отправки сообщения: {e}")
            return False
    
    def close_order(self, chat_id: str) -> bool:
        """Закрытие заказа"""
        try:
            data = {"chat_id": chat_id, "status": "closed"}
            response = self.session.post(f"{self.base_url}/orders/close/", data=data, timeout=10)
            logger.info(f"Заказ {chat_id} закрыт")
            return response.status_code == 200
        except Exception as e:
            logger.error(f"Ошибка закрытия заказа: {e}")
            return False
    
    def get_user_info(self, chat_id: str) -> Dict:
        """Получение информации о пользователе"""
        try:
            response = self.session.get(f"{self.base_url}/user/{chat_id}/info/", timeout=10)
            if response.status_code == 200:
                return response.json()
            return {}
        except Exception as e:
            logger.error(f"Ошибка получения информации: {e}")
            return {}

# ========== ОСНОВНОЙ БОТ ==========
class FunPayTelegramBot:
    def __init__(self, token: str, funpay_api: FunPayAPI):
        self.token = token
        self.funpay = funpay_api
        self.admin_ids = [int(x.strip()) for x in ADMIN_IDS.split(",") if x.strip()]
        
    def is_admin(self, user_id: int) -> bool:
        """Проверка, является ли пользователь админом"""
        return user_id in self.admin_ids
    
    def is_seller(self, user_id: int) -> bool:
        """Проверка, является ли пользователь продавцом"""
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM sellers WHERE telegram_id = ? AND is_active = 1", (user_id,))
        return cursor.fetchone() is not None
    
    def log_activity(self, seller_id: int, action: str, details: str = ""):
        """Логирование действий"""
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO activity_log (seller_id, action, details) VALUES (?, ?, ?)",
            (seller_id, action, details)
        )
        conn.commit()
    
    # ========== АДМИНСКИЕ КОМАНДЫ ==========
    async def admin_add_seller(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Добавление продавца (только для админов)"""
        user_id = update.effective_user.id
        
        if not self.is_admin(user_id):
            await update.message.reply_text("❌ У вас нет прав администратора!")
            return
        
        args = context.args
        if len(args) < 1:
            await update.message.reply_text(
                "❌ Использование: `/add_seller <telegram_id> [username]`\n\n"
                "Пример: `/add_seller 123456789`\n"
                "Или: `/add_seller 123456789 Иванов`",
                parse_mode="Markdown"
            )
            return
        
        seller_id = int(args[0])
        username = args[1] if len(args) > 1 else f"seller_{seller_id}"
        
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO sellers (telegram_id, username, role, is_active) VALUES (?, ?, 'seller', 1)",
            (seller_id, username)
        )
        conn.commit()
        
        self.log_activity(user_id, "add_seller", f"Добавлен продавец {seller_id} ({username})")
        await update.message.reply_text(f"✅ Продавец {username} (ID: {seller_id}) добавлен!")
        
        # Пробуем уведомить продавца
        try:
            await context.bot.send_message(
                chat_id=seller_id,
                text="🎉 Вас добавили в качестве продавца FunPay Бота!\nИспользуйте /help для списка команд."
            )
        except:
            pass
    
    async def admin_remove_seller(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Удаление продавца (только для админов)"""
        user_id = update.effective_user.id
        
        if not self.is_admin(user_id):
            await update.message.reply_text("❌ У вас нет прав администратора!")
            return
        
        args = context.args
        if len(args) < 1:
            await update.message.reply_text("❌ Использование: `/remove_seller <telegram_id>`", parse_mode="Markdown")
            return
        
        seller_id = int(args[0])
        
        cursor = conn.cursor()
        cursor.execute("UPDATE sellers SET is_active = 0 WHERE telegram_id = ?", (seller_id,))
        conn.commit()
        
        self.log_activity(user_id, "remove_seller", f"Удален продавец {seller_id}")
        await update.message.reply_text(f"✅ Продавец {seller_id} удален!")
    
    async def admin_list_sellers(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Список всех продавцов"""
        user_id = update.effective_user.id
        
        if not self.is_admin(user_id):
            await update.message.reply_text("❌ У вас нет прав администратора!")
            return
        
        cursor = conn.cursor()
        cursor.execute("SELECT telegram_id, username, role, is_active, created_at FROM sellers")
        sellers = cursor.fetchall()
        
        if not sellers:
            await update.message.reply_text("📭 Нет зарегистрированных продавцов")
            return
        
        message = "👥 *Список продавцов:*\n\n"
        for seller_id, username, role, is_active, created_at in sellers:
            status = "🟢 Активен" if is_active else "🔴 Неактивен"
            role_icon = "👑" if role == "admin" else "👤"
            message += f"{role_icon} *{username}* (ID: `{seller_id}`)\n"
            message += f"   Статус: {status}\n"
            message += f"   Роль: {role}\n"
            message += f"   Создан: {created_at[:10]}\n\n"
        
        await update.message.reply_text(message, parse_mode="Markdown")
    
    async def admin_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Статистика по продавцам"""
        user_id = update.effective_user.id
        
        if not self.is_admin(user_id):
            await update.message.reply_text("❌ У вас нет прав администратора!")
            return
        
        cursor = conn.cursor()
        
        # Общая статистика
        cursor.execute("SELECT COUNT(*) FROM sellers WHERE is_active = 1")
        total_sellers = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM funpay_chats WHERE order_status = 'active'")
        active_orders = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM funpay_chats")
        total_orders = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM messages_log")
        total_messages = cursor.fetchone()[0]
        
        message = "📊 *Общая статистика:*\n\n"
        message += f"👥 Активных продавцов: {total_sellers}\n"
        message += f"📦 Активных заказов: {active_orders}\n"
        message += f"📋 Всего заказов: {total_orders}\n"
        message += f"💬 Всего сообщений: {total_messages}\n\n"
        
        # Статистика по каждому продавцу
        cursor.execute("""
            SELECT s.username, s.telegram_id, 
                   COUNT(DISTINCT f.chat_id) as orders_count,
                   COUNT(m.id) as messages_count
            FROM sellers s
            LEFT JOIN funpay_chats f ON f.assigned_to = s.telegram_id
            LEFT JOIN messages_log m ON m.seller_id = s.telegram_id
            WHERE s.is_active = 1
            GROUP BY s.telegram_id
        """)
        
        seller_stats = cursor.fetchall()
        if seller_stats:
            message += "*Статистика по продавцам:*\n"
            for username, seller_id, orders, messages in seller_stats:
                message += f"\n👤 {username}:\n"
                message += f"   📦 Заказов: {orders}\n"
                message += f"   💬 Сообщений: {messages}\n"
        
        await update.message.reply_text(message, parse_mode="Markdown")
    
    async def admin_broadcast(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Рассылка всем продавцам"""
        user_id = update.effective_user.id
        
        if not self.is_admin(user_id):
            await update.message.reply_text("❌ У вас нет прав администратора!")
            return
        
        message_text = " ".join(context.args)
        if not message_text:
            await update.message.reply_text("❌ Введите текст для рассылки!\nПример: `/broadcast Всем продавцам!`", parse_mode="Markdown")
            return
        
        cursor = conn.cursor()
        cursor.execute("SELECT telegram_id FROM sellers WHERE is_active = 1")
        sellers = cursor.fetchall()
        
        sent = 0
        failed = 0
        
        for (seller_id,) in sellers:
            try:
                await context.bot.send_message(
                    chat_id=seller_id,
                    text=f"📢 *Объявление от администрации:*\n\n{message_text}",
                    parse_mode="Markdown"
                )
                sent += 1
            except:
                failed += 1
            time.sleep(0.1)  # Чтобы не флудить
        
        self.log_activity(user_id, "broadcast", f"Отправлено {sent} продавцам")
        await update.message.reply_text(f"✅ Рассылка завершена!\nОтправлено: {sent}\nНе доставлено: {failed}")
    
    # ========== КОМАНДЫ ДЛЯ ПРОДАВЦОВ ==========
    async def seller_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Помощь по командам"""
        user_id = update.effective_user.id
        
        if not self.is_seller(user_id) and not self.is_admin(user_id):
            await update.message.reply_text("❌ Вы не зарегистрированы как продавец!")
            return
        
        message = """
🤖 *Команды FunPay Бота*

*Основные команды:*
/start - Запустить бота
/status - Показать мои активные чаты
/my_stats - Моя статистика
/help - Это сообщение

*Работа с заказами:*
/close <chat_id> - Закрыть заказ
/transfer <chat_id> <seller_id> - Передать заказ другому продавцу

*Административные команды (только для админов):*
/add_seller <id> [имя] - Добавить продавца
/remove_seller <id> - Удалить продавца
/list_sellers - Список продавцов
/admin_stats - Общая статистика
/broadcast <текст> - Рассылка продавцам

*Как работать:*
1. Все новые сообщения из FunPay приходят в этот чат
2. Ответьте на сообщение - ответ уйдёт в FunPay
3. Используйте кнопки под сообщениями для закрытия заказа
"""
        await update.message.reply_text(message, parse_mode="Markdown")
    
    async def seller_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Показать активные чаты продавца"""
        user_id = update.effective_user.id
        
        if not self.is_seller(user_id) and not self.is_admin(user_id):
            await update.message.reply_text("❌ Вы не зарегистрированы как продавец!")
            return
        
        cursor = conn.cursor()
        cursor.execute(
            "SELECT chat_id, funpay_username, lot_id, created_at FROM funpay_chats WHERE assigned_to = ? AND order_status = 'active'",
            (user_id,)
        )
        chats = cursor.fetchall()
        
        if not chats:
            await update.message.reply_text("📭 У вас нет активных чатов")
            return
        
        message = f"📋 *Ваши активные чаты ({len(chats)})*:\n\n"
        for chat_id, username, lot_id, created_at in chats:
            message += f"• Чат: `{chat_id}`\n  👤 {username}\n  📦 Лот: {lot_id}\n  🕐 Создан: {created_at[:16]}\n\n"
        
        await update.message.reply_text(message, parse_mode="Markdown")
    
    async def seller_my_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Личная статистика продавца"""
        user_id = update.effective_user.id
        
        if not self.is_seller(user_id) and not self.is_admin(user_id):
            await update.message.reply_text("❌ Вы не зарегистрированы как продавец!")
            return
        
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(*) FROM funpay_chats WHERE assigned_to = ?", (user_id,))
        total_orders = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM funpay_chats WHERE assigned_to = ? AND order_status = 'active'", (user_id,))
        active_orders = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM funpay_chats WHERE assigned_to = ? AND order_status = 'closed'", (user_id,))
        closed_orders = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM messages_log WHERE seller_id = ?", (user_id,))
        total_messages = cursor.fetchone()[0]
        
        cursor.execute("SELECT username FROM sellers WHERE telegram_id = ?", (user_id,))
        username = cursor.fetchone()
        username = username[0] if username else str(user_id)
        
        message = f"📊 *Статистика продавца {username}*\n\n"
        message += f"📦 Всего заказов: {total_orders}\n"
        message += f"🟢 Активных: {active_orders}\n"
        message += f"✅ Закрытых: {closed_orders}\n"
        message += f"💬 Отправлено сообщений: {total_messages}\n"
        
        await update.message.reply_text(message, parse_mode="Markdown")
    
    async def seller_transfer(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Передать заказ другому продавцу"""
        user_id = update.effective_user.id
        
        if not self.is_seller(user_id) and not self.is_admin(user_id):
            await update.message.reply_text("❌ Вы не зарегистрированы как продавец!")
            return
        
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("❌ Использование: `/transfer <chat_id> <seller_id>`\nПример: `/transfer 123456789 987654321`", parse_mode="Markdown")
            return
        
        chat_id = args[0]
        new_seller_id = int(args[1])
        
        # Проверяем, существует ли новый продавец
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM sellers WHERE telegram_id = ? AND is_active = 1", (new_seller_id,))
        if not cursor.fetchone():
            await update.message.reply_text(f"❌ Продавец с ID {new_seller_id} не найден или неактивен!")
            return
        
        # Передаём заказ
        cursor.execute(
            "UPDATE funpay_chats SET assigned_to = ? WHERE chat_id = ?",
            (new_seller_id, chat_id)
        )
        cursor.execute(
            "UPDATE tg_to_funpay SET seller_id = ? WHERE funpay_chat_id = ?",
            (new_seller_id, chat_id)
        )
        conn.commit()
        
        self.log_activity(user_id, "transfer_order", f"Чат {chat_id} передан продавцу {new_seller_id}")
        
        await update.message.reply_text(f"✅ Заказ {chat_id} передан продавцу {new_seller_id}")
        
        # Уведомляем нового продавца
        try:
            await context.bot.send_message(
                chat_id=new_seller_id,
                text=f"📦 Вам передан новый заказ!\nChat ID: `{chat_id}`\nИспользуйте /status для просмотра",
                parse_mode="Markdown"
            )
        except:
            pass
    
    # ========== ОСНОВНЫЕ ОБРАБОТЧИКИ ==========
    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Обработка команды /start"""
        user_id = update.effective_user.id
        
        if self.is_admin(user_id):
            role = "администратора"
        elif self.is_seller(user_id):
            role = "продавца"
        else:
            await update.message.reply_text(
                "❌ Доступ запрещён! Вы не зарегистрированы как продавец.\n\n"
                "Обратитесь к администратору для получения доступа."
            )
            return
        
        await update.message.reply_text(
            f"🤖 *FunPay Бот*\n\n"
            f"Вы вошли как {role}\n\n"
            f"Доступные команды: /help\n\n"
            f"Все сообщения из FunPay будут приходить сюда.\n"
            f"Просто ответьте на сообщение - оно уйдёт покупателю!",
            parse_mode="Markdown"
        )
    
    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Пересылка сообщения из Telegram в FunPay"""
        tg_chat_id = update.effective_chat.id
        text = update.message.text
        
        # Проверяем права
        if not self.is_seller(tg_chat_id) and not self.is_admin(tg_chat_id):
            await update.message.reply_text("❌ Вы не авторизованы как продавец!")
            return
        
        # Ищем соответствие с FunPay чатом
        cursor = conn.cursor()
        cursor.execute(
            "SELECT funpay_chat_id FROM tg_to_funpay WHERE tg_chat_id = ?",
            (tg_chat_id,)
        )
        result = cursor.fetchone()
        
        if result:
            funpay_chat_id = result[0]
            if self.funpay.send_message(funpay_chat_id, text):
                # Логируем
                cursor.execute(
                    "INSERT INTO messages_log (chat_id, sender, message, direction, seller_id) VALUES (?, ?, ?, ?, ?)",
                    (funpay_chat_id, f"tg_{tg_chat_id}", text, "outgoing", tg_chat_id)
                )
                conn.commit()
                self.log_activity(tg_chat_id, "send_message", f"В чат {funpay_chat_id}: {text[:50]}")
                await update.message.reply_text("✅ Сообщение отправлено в FunPay")
            else:
                await update.message.reply_text("❌ Ошибка отправки")
        else:
            await update.message.reply_text("⚠️ Нет активного диалога. Ожидайте новое сообщение из FunPay.")
    
    async def close_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Закрыть заказ"""
        user_id = update.effective_user.id
        
        if not self.is_seller(user_id) and not self.is_admin(user_id):
            await update.message.reply_text("❌ Вы не авторизованы!")
            return
        
        args = context.args
        if not args:
            await update.message.reply_text("❌ Укажите ID чата: `/close <chat_id>`", parse_mode="Markdown")
            return
        
        chat_id = args[0]
        
        # Проверяем, принадлежит ли заказ этому продавцу
        cursor = conn.cursor()
        cursor.execute(
            "SELECT assigned_to FROM funpay_chats WHERE chat_id = ?",
            (chat_id,)
        )
        result = cursor.fetchone()
        
        if result and result[0] != user_id and not self.is_admin(user_id):
            await update.message.reply_text("❌ Этот заказ не принадлежит вам!")
            return
        
        if self.funpay.close_order(chat_id):
            cursor.execute(
                "UPDATE funpay_chats SET order_status = 'closed', closed_at = CURRENT_TIMESTAMP WHERE chat_id = ?",
                (chat_id,)
            )
            conn.commit()
            self.log_activity(user_id, "close_order", f"Закрыт заказ {chat_id}")
            await update.message.reply_text(f"✅ Заказ {chat_id} закрыт")
        else:
            await update.message.reply_text(f"❌ Не удалось закрыть заказ {chat_id}")
    
    async def button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Обработка кнопок"""
        query = update.callback_query
        await query.answer()
        
        data = query.data
        user_id = query.from_user.id
        
        if data.startswith("close_"):
            chat_id = data.replace("close_", "")
            
            # Проверяем права
            cursor = conn.cursor()
            cursor.execute("SELECT assigned_to FROM funpay_chats WHERE chat_id = ?", (chat_id,))
            result = cursor.fetchone()
            
            if result and result[0] != user_id and not self.is_admin(user_id):
                await query.edit_message_text("❌ У вас нет прав для закрытия этого заказа!")
                return
            
            if self.funpay.close_order(chat_id):
                cursor.execute(
                    "UPDATE funpay_chats SET order_status = 'closed', closed_at = CURRENT_TIMESTAMP WHERE chat_id = ?",
                    (chat_id,)
                )
                conn.commit()
                self.log_activity(user_id, "close_order", f"Закрыт заказ {chat_id} через кнопку")
                await query.edit_message_text(f"✅ Заказ {chat_id} закрыт")
            else:
                await query.edit_message_text(f"❌ Не удалось закрыть заказ {chat_id}")
    
    # ========== POLLING FUNPAY ==========
    def poll_funpay_messages(self):
        """Фоновый поток для проверки новых сообщений из FunPay"""
        logger.info("Запущен polling FunPay сообщений...")
        
        while True:
            try:
                chats = self.funpay.get_chats()
                
                for chat in chats:
                    chat_id = chat.get("chat_id")
                    username = chat.get("username", "Неизвестный")
                    last_message_id = chat.get("last_msg_id", 0)
                    lot_id = str(chat.get("lot_id", ""))
                    
                    messages = self.funpay.get_messages(chat_id, 0)
                    
                    for msg in messages:
                        msg_id = msg.get("msg_id")
                        sender = msg.get("sender")
                        text = msg.get("text", "")
                        is_operator = msg.get("is_operator", False)
                        
                        if is_operator:
                            continue
                        
                        # Проверяем, есть ли уже назначенный продавец
                        cursor = conn.cursor()
                        cursor.execute(
                            "SELECT assigned_to FROM funpay_chats WHERE chat_id = ?",
                            (chat_id,)
                        )
                        result = cursor.fetchone()
                        
                        if result and result[0]:
                            seller_id = result[0]
                        else:
                            # Назначаем случайного активного продавца
                            cursor.execute("SELECT telegram_id FROM sellers WHERE is_active = 1 ORDER BY RANDOM() LIMIT 1")
                            seller = cursor.fetchone()
                            if seller:
                                seller_id = seller[0]
                                cursor.execute(
                                    "UPDATE funpay_chats SET assigned_to = ? WHERE chat_id = ?",
                                    (seller_id, chat_id)
                                )
                                conn.commit()
                            else:
                                logger.warning("Нет активных продавцов!")
                                continue
                        
                        # Сохраняем сообщение
                        cursor.execute(
                            "INSERT INTO messages_log (chat_id, sender, message, direction, seller_id) VALUES (?, ?, ?, ?, ?)",
                            (chat_id, sender, text, "incoming", seller_id)
                        )
                        conn.commit()
                        
                        # Сохраняем информацию о чате
                        cursor.execute(
                            """
                            INSERT OR REPLACE INTO funpay_chats (chat_id, funpay_username, lot_id, assigned_to, order_status) 
                            VALUES (?, ?, ?, ?, 'active')
                            """,
                            (chat_id, username, lot_id, seller_id)
                        )
                        conn.commit()
                        
                        # Ищем связь с Telegram
                        cursor.execute(
                            "SELECT tg_chat_id FROM tg_to_funpay WHERE funpay_chat_id = ?",
                            (chat_id,)
                        )
                        tg_link = cursor.fetchone()
                        
                        buttons = [[InlineKeyboardButton("❌ Закрыть заказ", callback_data=f"close_{chat_id}")]]
                        reply_markup = InlineKeyboardMarkup(buttons)
                        
                        tg_message = (
                            f"📩 *Новое сообщение из FunPay*\n\n"
                            f"👤 *Пользователь:* {username}\n"
                            f"🆔 *Chat ID:* `{chat_id}`\n"
                            f"📦 *Лот:* {lot_id}\n"
                            f"💬 *Сообщение:*\n{text}\n\n"
                            f"✏️ *Ответьте на это сообщение, чтобы отправить ответ в FunPay*"
                        )
                        
                        if tg_link:
                            tg_chat_id = tg_link[0]
                            try:
                                await self.application.bot.send_message(
                                    chat_id=tg_chat_id,
                                    text=tg_message,
                                    parse_mode="Markdown",
                                    reply_markup=reply_markup
                                )
                            except Exception as e:
                                logger.error(f"Ошибка отправки в Telegram: {e}")
                        else:
                            # Сохраняем соответствие
                            cursor.execute(
                                "INSERT INTO tg_to_funpay (tg_chat_id, funpay_chat_id, funpay_username, lot_id, seller_id) VALUES (?, ?, ?, ?, ?)",
                                (seller_id, chat_id, username, lot_id, seller_id)
                            )
                            conn.commit()
                            
                            try:
                                await self.application.bot.send_message(
                                    chat_id=seller_id,
                                    text=tg_message,
                                    parse_mode="Markdown",
                                    reply_markup=reply_markup
                                )
                            except Exception as e:
                                logger.error(f"Ошибка отправки новому продавцу: {e}")
                    
                    time.sleep(0.5)
                
                time.sleep(3)
                
            except Exception as e:
                logger.error(f"Ошибка в polling: {e}")
                time.sleep(10)
    
    def run(self):
        """Запуск бота"""
        self.application = ApplicationBuilder().token(self.token).build()
        
        # Админские команды
        self.application.add_handler(CommandHandler("add_seller", self.admin_add_seller))
        self.application.add_handler(CommandHandler("remove_seller", self.admin_remove_seller))
        self.application.add_handler(CommandHandler("list_sellers", self.admin_list_sellers))
        self.application.add_handler(CommandHandler("admin_stats", self.admin_stats))
        self.application.add_handler(CommandHandler("broadcast", self.admin_broadcast))
        
        # Команды продавцов
        self.application.add_handler(CommandHandler("start", self.start_command))
        self.application.add_handler(CommandHandler("help", self.seller_help))
        self.application.add_handler(CommandHandler("status", self.seller_status))
        self.application.add_handler(CommandHandler("my_stats", self.seller_my_stats))
        self.application.add_handler(CommandHandler("transfer", self.seller_transfer))
        self.application.add_handler(CommandHandler("close", self.close_command))
        
        # Обработчики сообщений и кнопок
        self.application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_message))
        self.application.add_handler(CallbackQueryHandler(self.button_callback))
        
        # Запускаем polling для FunPay
        poll_thread = Thread(target=self.poll_funpay_messages, daemon=True)
        poll_thread.start()
        
        logger.info("Telegram бот запущен!")
        self.application.run_polling()

# ========== ЗАПУСК ==========
if __name__ == "__main__":
    if TELEGRAM_BOT_TOKEN == "ваш_токен_от_BotFather":
        print("❌ ОШИБКА: Укажите TELEGRAM_BOT_TOKEN в переменных окружения!")
        exit(1)
    
    if not ADMIN_IDS:
        print("⚠️ ВНИМАНИЕ: ADMIN_IDS не указан! Добавьте ID администраторов через запятую.")
    
    funpay_api = FunPayAPI(GOLDEN_KEY)
    bot = FunPayTelegramBot(TELEGRAM_BOT_TOKEN, funpay_api)
    bot.run()