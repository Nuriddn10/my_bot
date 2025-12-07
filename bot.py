import os
import re
import asyncio
import logging
import sys
import tempfile
import time
import json
import sqlite3
from datetime import datetime, timedelta
import requests
from urllib.parse import urlparse
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, MessageHandler, 
    CallbackQueryHandler, ContextTypes, filters
)
from telegram.constants import ChatAction
from telegram.error import TelegramError

# Исправление для Windows
if sys.platform.startswith('win'):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Настройка логирования - отключаем лишние сообщения
logging.basicConfig(
    level=logging.ERROR,  # Показываем только ошибки
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Отключаем логирование библиотек
logging.getLogger("telegram").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("httpcore").setLevel(logging.ERROR)
logging.getLogger("urllib3").setLevel(logging.ERROR)

# Конфигурация бота
BOT_TOKEN = "7984182309:AAFrKUlavoB9UA06JT8VSTfaf0XKXaP2T7k"
ADMIN_USERNAME = "@akhmadow_077"
ADMIN_USER_ID = None  # Будет заполнен автоматически
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB лимит Telegram
DATABASE_FILE = "bot_users.db"
BROADCAST_INTERVAL = 10800  # 60 секунд (потом можете изменить на 10800 для 3 часов)

class DatabaseManager:
    def __init__(self, db_file):
        self.db_file = db_file
        self.init_database()
    
    def init_database(self):
        """Инициализация базы данных"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        # Таблица пользователей
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                phone_number TEXT,
                registration_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_activity TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                downloads_count INTEGER DEFAULT 0,
                is_blocked INTEGER DEFAULT 0,
                contact_shared INTEGER DEFAULT 0
            )
        ''')
        
        # Таблица загрузок
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                url TEXT,
                platform TEXT,
                download_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                success INTEGER DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')
        
        # Таблица рассылок
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message TEXT,
                sent_count INTEGER DEFAULT 0,
                failed_count INTEGER DEFAULT 0,
                broadcast_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # Добавляем колонку contact_shared для существующих пользователей
        try:
            cursor.execute('ALTER TABLE users ADD COLUMN contact_shared INTEGER DEFAULT 0')
        except sqlite3.OperationalError:
            pass  # Колонка уже существует
        
        conn.commit()
        conn.close()
    
    def add_user(self, user_id, username=None, first_name=None, last_name=None, phone_number=None):
        """Добавление нового пользователя"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        # Проверяем, существует ли пользователь
        cursor.execute('SELECT contact_shared, phone_number FROM users WHERE user_id = ?', (user_id,))
        result = cursor.fetchone()
        
        if result:
            contact_shared, existing_phone = result
            # Если контакт уже был отправлен и номер есть, не обновляем
            if contact_shared and existing_phone:
                cursor.execute('''
                    UPDATE users SET last_activity = CURRENT_TIMESTAMP 
                    WHERE user_id = ?
                ''', (user_id,))
                conn.commit()
                conn.close()
                
                # Логирование подключения существующего пользователя
                user_info = f"{first_name or 'Неизвестно'} {last_name or ''}".strip()
                print(f"🟢 Пользователь {user_info} (ID: {user_id}) по номеру {existing_phone} подключен")
                return
        
        cursor.execute('''
            INSERT OR REPLACE INTO users 
            (user_id, username, first_name, last_name, phone_number, last_activity, contact_shared)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
        ''', (user_id, username, first_name, last_name, phone_number, 1 if phone_number else 0))
        
        conn.commit()
        conn.close()
        
        # Логирование подключения пользователя
        user_info = f"{first_name or 'Неизвестно'} {last_name or ''}".strip()
        phone_info = phone_number or "не указан"
        if phone_number:
            print(f"🟢 Пользователь {user_info} (ID: {user_id}) по номеру {phone_info} подключен")
        else:
            print(f"🟢 Пользователь {user_info} (ID: {user_id}) подключен без номера")
    
    def update_contact_info(self, user_id, phone_number):
        """Обновление контактной информации пользователя"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE users SET phone_number = ?, contact_shared = 1, last_activity = CURRENT_TIMESTAMP 
            WHERE user_id = ?
        ''', (phone_number, user_id))
        
        conn.commit()
        conn.close()
    
    def check_contact_shared(self, user_id):
        """Проверка, отправлял ли пользователь контакт"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('SELECT contact_shared FROM users WHERE user_id = ?', (user_id,))
        result = cursor.fetchone()
        
        conn.close()
        return result and result[0] == 1
    
    def update_user_activity(self, user_id):
        """Обновление последней активности пользователя"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE users SET last_activity = CURRENT_TIMESTAMP 
            WHERE user_id = ?
        ''', (user_id,))
        
        conn.commit()
        conn.close()
    
    def add_download(self, user_id, url, platform, success=True):
        """Добавление записи о загрузке"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO downloads (user_id, url, platform, success)
            VALUES (?, ?, ?, ?)
        ''', (user_id, url, platform, 1 if success else 0))
        
        # Увеличиваем счетчик загрузок пользователя
        if success:
            cursor.execute('''
                UPDATE users SET downloads_count = downloads_count + 1 
                WHERE user_id = ?
            ''', (user_id,))
        
        conn.commit()
        conn.close()
    
    def get_all_users(self):
        """Получение всех пользователей для рассылки"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT user_id FROM users WHERE is_blocked = 0
        ''')
        
        users = [row[0] for row in cursor.fetchall()]
        conn.close()
        return users
    
    def get_stats(self):
        """Получение статистики"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        # Общая статистика
        cursor.execute('SELECT COUNT(*) FROM users')
        total_users = cursor.fetchone()[0]
        
        cursor.execute('SELECT COUNT(*) FROM users WHERE is_blocked = 0')
        active_users = cursor.fetchone()[0]
        
        cursor.execute('SELECT COUNT(*) FROM downloads WHERE success = 1')
        total_downloads = cursor.fetchone()[0]
        
        cursor.execute('''
            SELECT COUNT(*) FROM users 
            WHERE date(last_activity) = date('now')
        ''')
        today_active = cursor.fetchone()[0]
        
        cursor.execute('''
            SELECT platform, COUNT(*) FROM downloads 
            WHERE success = 1 GROUP BY platform
        ''')
        platform_stats = dict(cursor.fetchall())
        
        conn.close()
        
        return {
            'total_users': total_users,
            'active_users': active_users,
            'total_downloads': total_downloads,
            'today_active': today_active,
            'platform_stats': platform_stats
        }
    
    def block_user(self, user_id):
        """Блокировка пользователя"""
        conn = sqlite3.connect(self.db_file)
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE users SET is_blocked = 1 WHERE user_id = ?
        ''', (user_id,))
        
        conn.commit()
        conn.close()
        
        print(f"🔴 Пользователь {user_id} заблокировал бота")

class PowerfulVideoBot:
    def __init__(self):
        self.db = DatabaseManager(DATABASE_FILE)
        self.broadcast_messages = [
            "🎬 <b>Новая версия бота!</b>\n\n⚡ Теперь скачиваю видео ещё быстрее!\n🔥 Попробуйте прямо сейчас!",
            "📱 <b>Не забывайте про наш бот!</b>\n\n🚀 Скачивайте видео с Instagram и TikTok\n💎 Быстро, бесплатно, без водяных знаков!",
            "🎉 <b>Уже скачали видео сегодня?</b>\n\n⭐ Поделитесь ботом с друзьями\n🔥 Пусть они тоже оценят скорость!",
            "💫 <b>Akhmadov's Video Downloader</b>\n\n📈 Становимся лучше каждый день!\n🎬 Отправьте ссылку и получите видео!"
        ]
        self.current_message_index = 0
        
        self.supported_platforms = {
            'instagram.com': 'Instagram',
            'tiktok.com': 'TikTok',
            'vm.tiktok.com': 'TikTok',
            'vt.tiktok.com': 'TikTok',
            'www.instagram.com': 'Instagram',
            'www.tiktok.com': 'TikTok'
        }
        
        # Улучшенные настройки yt-dlp
        self.base_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'writethumbnail': False,
            'writeinfojson': False,
            'noplaylist': True,
            'ignoreerrors': True,
            'no_check_certificate': True,
            'prefer_insecure': True,
            'http_headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            }
        }
        
    def is_supported_url(self, url: str) -> tuple:
        """Проверка поддержки URL"""
        url_lower = url.lower()
        for platform, name in self.supported_platforms.items():
            if platform in url_lower:
                return True, name
        return False, None

    def clean_url(self, url: str) -> str:
        """Очистка URL от лишних параметров"""
        if 'instagram.com' in url:
            pattern = r'(https?://(?:www\.)?instagram\.com/(?:p|reel)/[A-Za-z0-9_-]+)'
            match = re.search(pattern, url)
            if match:
                return match.group(1) + '/'
        elif 'tiktok.com' in url:
            if 'vm.tiktok.com' in url or 'vt.tiktok.com' in url:
                return url.split('?')[0]
            pattern = r'(https?://(?:www\.)?tiktok\.com/@[^/]+/video/\d+)'
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        
        return url.split('?')[0]

    async def get_multiple_formats(self, url: str):
        """Получение видео с несколькими попытками и форматами"""
        cleaned_url = self.clean_url(url)
        
        format_attempts = [
            {
                **self.base_opts,
                'format': 'best[height<=720]/best[height<=480]/best',
            },
            {
                **self.base_opts,
                'format': 'mp4[height<=720]/mp4/best[ext=mp4]/best',
                'merge_output_format': 'mp4',
            },
            {
                **self.base_opts,
                'format': 'worst[height>=240]/worst',
            },
            {
                **self.base_opts,
                'format': 'best',
                'extractor_args': {
                    'instagram': {
                        'comment_count': 0,
                        'like_count': 0,
                    }
                }
            }
        ]
        
        last_error = None
        
        for i, opts in enumerate(format_attempts, 1):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(cleaned_url, download=False)
                    if info and 'entries' not in info:
                        return opts, info, cleaned_url
                    elif info and 'entries' in info and info['entries']:
                        first_entry = info['entries'][0]
                        if first_entry:
                            return opts, first_entry, cleaned_url
            except Exception as e:
                last_error = e
                continue
        
        if cleaned_url != url:
            for i, opts in enumerate(format_attempts[:2], 1):
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                        if info:
                            return opts, info, url
                except Exception as e:
                    last_error = e
                    continue
        
        raise Exception(f"Не удалось загрузить видео после всех попыток. Последняя ошибка: {str(last_error)[:200]}")

    async def download_video(self, url: str, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Быстрое скачивание видео с множественными попытками"""
        chat_id = update.effective_chat.id
        user_id = update.effective_user.id
        start_time = time.time()
        
        # Обновляем активность пользователя
        self.db.update_user_activity(user_id)
        
        # Определяем платформу
        is_supported, platform = self.is_supported_url(url)
        
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        
        progress_msg = await context.bot.send_message(
            chat_id=chat_id,
            text="⚡ <b>Анализирую ссылку...</b>",
            parse_mode='HTML'
        )
        
        try:
            await progress_msg.edit_text(
                "🔍 <b>Проверяю доступность...</b>\n▓░░░░░░░░░ 15%",
                parse_mode='HTML'
            )
            
            try:
                opts, info, final_url = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: asyncio.run(self.get_multiple_formats(url))
                )
            except Exception as e:
                simple_opts = {
                    **self.base_opts,
                    'format': 'best',
                    'no_check_certificate': True,
                }
                try:
                    with yt_dlp.YoutubeDL(simple_opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                        if not info:
                            raise Exception("Видео недоступно или удалено")
                        opts = simple_opts
                        final_url = url
                except Exception as simple_error:
                    # Записываем неудачную загрузку
                    self.db.add_download(user_id, url, platform or 'Unknown', success=False)
                    raise Exception(f"Видео недоступно. Возможные причины: приватный аккаунт, удаленное видео или блокировка региона")
            
            title = (info.get('title') or info.get('description') or 'video')[:40]
            duration = info.get('duration', 0)
            
            if duration > 600:
                await progress_msg.edit_text(
                    "⏰ <b>Предупреждение!</b>\nВидео очень длинное, загрузка может занять время...",
                    parse_mode='HTML'
                )
                await asyncio.sleep(2)
            
            await progress_msg.edit_text(
                f"📱 <b>{title}</b>\n📥 Загружаю...\n▓▓▓░░░░░░░ 35%",
                parse_mode='HTML'
            )
            
            with tempfile.TemporaryDirectory() as temp_dir:
                download_opts = {
                    **opts,
                    'outtmpl': os.path.join(temp_dir, '%(title).40s.%(ext)s'),
                }
                
                await progress_msg.edit_text(
                    f"📱 <b>{title}</b>\n⬇️ Скачиваю видео...\n▓▓▓▓▓░░░░░ 50%",
                    parse_mode='HTML'
                )
                
                def download_task():
                    with yt_dlp.YoutubeDL(download_opts) as ydl:
                        ydl.download([final_url])
                        return True
                
                success = await asyncio.get_event_loop().run_in_executor(None, download_task)
                
                if not success:
                    raise Exception("Не удалось скачать видео")
                
                await progress_msg.edit_text(
                    f"📱 <b>{title}</b>\n🔄 Обрабатываю файл...\n▓▓▓▓▓▓▓░░░ 70%",
                    parse_mode='HTML'
                )
                
                video_files = []
                for file in os.listdir(temp_dir):
                    if file.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.webm')):
                        video_files.append(file)
                
                if not video_files:
                    raise Exception("Файл не найден после загрузки")
                
                video_path = os.path.join(temp_dir, video_files[0])
                file_size = os.path.getsize(video_path)
                
                if file_size > MAX_FILE_SIZE:
                    size_mb = file_size / (1024 * 1024)
                    await progress_msg.edit_text(
                        f"📦 <b>Файл слишком большой!</b>\n"
                        f"📏 Размер: {size_mb:.1f}MB\n"
                        f"⚠️ Максимум: 50MB\n\n"
                        f"💡 Попробуйте другое видео",
                        parse_mode='HTML'
                    )
                    return
                
                if file_size < 1024:
                    raise Exception("Получен пустой файл")
                
                await progress_msg.edit_text(
                    f"📱 <b>{title}</b>\n📤 Отправляю вам...\n▓▓▓▓▓▓▓▓▓░ 90%",
                    parse_mode='HTML'
                )
                
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
                
                with open(video_path, 'rb') as video_file:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=video_file,
                        caption=f"✅ <b>{title}</b>\n\n⚡ Загружено за {time.time() - start_time:.1f}с\n💫 @Nurkosbot",
                        parse_mode='HTML',
                        supports_streaming=True,
                        read_timeout=180,
                        write_timeout=180
                    )
                
                await progress_msg.delete()
                
                # Записываем успешную загрузку
                self.db.add_download(user_id, url, platform or 'Unknown', success=True)
                
                keyboard = [
                    [InlineKeyboardButton("🔥 Скачать ещё", callback_data="download_more")],
                    [InlineKeyboardButton("⭐ Оценить бота", callback_data="rate_bot")],
                    [InlineKeyboardButton("👨‍💻 Админ", url="https://t.me/akhmadow_077")]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="🎉 <b>Готово!</b>\n\n🔥 Скачать ещё видео? Просто отправьте ссылку!",
                    parse_mode='HTML',
                    reply_markup=reply_markup
                )
                
        except Exception as e:
            # Записываем неудачную загрузку
            self.db.add_download(user_id, url, platform or 'Unknown', success=False)
            
            error_msg = str(e).lower()
            
            if 'private' in error_msg or 'login' in error_msg:
                error_text = "🔒 <b>Аккаунт или видео приватное!</b>\n\n💡 Могу скачать только публичные видео"
            elif 'not found' in error_msg or '404' in error_msg:
                error_text = "❌ <b>Видео не найдено!</b>\n\n💡 Возможно, оно удалено или ссылка неверная"
            elif 'region' in error_msg or 'geo' in error_msg:
                error_text = "🌍 <b>Видео заблокировано в вашем регионе</b>\n\n💡 Попробуйте другое видео"
            elif 'copyright' in error_msg or 'dmca' in error_msg:
                error_text = "⚖️ <b>Видео заблокировано из-за авторских прав</b>\n\n💡 Попробуйте другое видео"
            elif 'rate limit' in error_msg or 'too many' in error_msg:
                error_text = "⏳ <b>Слишком много запросов</b>\n\n💡 Подождите несколько минут и попробуйте снова"
            elif 'format' in error_msg:
                error_text = "🎬 <b>Неподдерживаемый формат видео</b>\n\n💡 Попробуйте другую ссылку"
            else:
                error_text = "⚡ <b>Не удалось загрузить видео</b>\n\n🔧 Возможные причины:\n• Неверная ссылка\n• Приватный аккаунт\n• Временные проблемы с сервисом"
            
            keyboard = [
                [InlineKeyboardButton("🔄 Попробовать снова", callback_data="try_again")],
                [InlineKeyboardButton("📱 Поддерживаемые сайты", callback_data="supported_sites")],
                [InlineKeyboardButton("👨‍💻 Связаться с админом", url="https://t.me/akhmadow_077")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await progress_msg.edit_text(
                error_text,
                parse_mode='HTML',
                reply_markup=reply_markup
            )

    async def broadcast_message(self, context: ContextTypes.DEFAULT_TYPE):
        """Рассылка сообщений всем пользователям"""
        users = self.db.get_all_users()
        if not users:
            return
            
        message = self.broadcast_messages[self.current_message_index]
        self.current_message_index = (self.current_message_index + 1) % len(self.broadcast_messages)
        
        sent_count = 0
        failed_count = 0
        
        current_time = datetime.now().strftime('%H:%M:%S %d.%m.%Y')
        print(f"📢 Сообщение {self.current_message_index}: {current_time} отправлена")
        
        for user_id in users:
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=message,
                    parse_mode='HTML'
                )
                sent_count += 1
                await asyncio.sleep(0.1)  # Небольшая задержка чтобы не попасть в лимиты
            except TelegramError as e:
                failed_count += 1
                if "blocked" in str(e).lower():
                    self.db.block_user(user_id)
            except Exception as e:
                failed_count += 1
        
        # Записываем статистику рассылки
        conn = sqlite3.connect(DATABASE_FILE)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO broadcasts (message, sent_count, failed_count)
            VALUES (?, ?, ?)
        ''', (message, sent_count, failed_count))
        conn.commit()
        conn.close()

# Создаем экземпляр бота
bot = PowerfulVideoBot()

# Обработчики команд
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    user = update.effective_user
    
    # Проверяем, отправлял ли пользователь контакт
    contact_shared = bot.db.check_contact_shared(user.id)
    
    # Регистрируем пользователя в базе данных
    bot.db.add_user(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name
    )
    
    # Если контакт не был отправлен, запрашиваем его
    if not contact_shared:
        contact_keyboard = ReplyKeyboardMarkup([
            [KeyboardButton("📱 Поделиться номером", request_contact=True)]
        ], resize_keyboard=True, one_time_keyboard=True)
        
        await update.message.reply_text(
            "👋 <b>Добро пожаловать!</b>\n\n"
            "🔐 Для полного доступа к боту, поделитесь своим номером телефона:",
            parse_mode='HTML',
            reply_markup=contact_keyboard
        )
        return
    
    keyboard = [
        [InlineKeyboardButton("🚀 Как пользоваться", callback_data="how_to_use")],
        [InlineKeyboardButton("📱 Поддерживаемые сайты", callback_data="supported_sites")],
        [InlineKeyboardButton("👨‍💻 Связаться с админом", url="https://t.me/akhmadow_077")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    welcome_text = (
        "🎬 <b>Akhmadov's Video Downloader Bot 2.0</b>\n\n"
        "⚡ <b>Быстро скачиваю видео с:</b>\n"
        "📸 Instagram (Reels, Posts, Stories)\n"
        "🧑‍💻 TikTok (в разработке)\n"
        "🧑‍💻 Youtube (в разработке)\n\n"
        "🔥 <b>Просто отправьте ссылку!</b>\n\n"
        "💎 Молниеносно  🆓 Бесплатно"
    )
    
    await update.message.reply_text(
        welcome_text,
        parse_mode='HTML',
        reply_markup=reply_markup
    )

async def contact_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка контакта пользователя"""
    contact = update.message.contact
    user = update.effective_user
    
    if contact.user_id == user.id:
        # Обновляем информацию пользователя с номером телефона
        bot.db.update_contact_info(user.id, contact.phone_number)
        
        # Логирование получения контакта
        user_info = f"{user.first_name or 'Неизвестно'} {user.last_name or ''}".strip()
        print(f"📞 Пользователь {user_info} (ID: {user.id}) поделился номером {contact.phone_number}")
        
        # Убираем клавиатуру с кнопкой контакта
        await update.message.reply_text(
            "✅ <b>Спасибо!</b>\n\n"
            "Теперь вы можете полноценно пользоваться ботом.\n"
            "📝 Отправьте ссылку на видео для загрузки!",
            parse_mode='HTML',
            reply_markup=ReplyKeyboardRemove()
        )

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /stats - только для админа"""
    global ADMIN_USER_ID
    user_id = update.effective_user.id
    
    # Определяем админа по username, если ID еще не установлен
    if ADMIN_USER_ID is None and update.effective_user.username == ADMIN_USERNAME.replace('@', ''):
        ADMIN_USER_ID = user_id
    
    if user_id != ADMIN_USER_ID:
        await update.message.reply_text("❌ У вас нет прав для просмотра статистики.")
        return
    
    stats = bot.db.get_stats()
    platform_text = "\n".join([f"• {platform}: {count}" for platform, count in stats['platform_stats'].items()])
    
    stats_text = f"""
📊 <b>Статистика бота</b>

👥 <b>Пользователи:</b>
• Всего: {stats['total_users']}
• Активные: {stats['active_users']}
• Сегодня активны: {stats['today_active']}

📥 <b>Загрузки:</b>
• Всего: {stats['total_downloads']}

🌐 <b>По платформам:</b>
{platform_text or "Загрузок пока нет"}

🕐 <b>Обновлено:</b> {datetime.now().strftime('%d.%m.%Y %H:%M')}
"""
    
    await update.message.reply_text(stats_text, parse_mode='HTML')

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help"""
    help_text = (
        "🆘 <b>Помощь - Video Downloader Bot</b>\n\n"
        "📱 <b>Поддерживаемые платформы:</b>\n"
        "• Instagram (все типы постов)\n"
        "• TikTok (включая короткие ссылки)\n\n"
        "⚡ <b>Как использовать:</b>\n"
        "1. Скопируйте ссылку на видео\n"
        "2. Отправьте её в этот чат\n"
        "3. Получите видео за секунды!\n\n"
        "🔥 <b>Фишки бота:</b>\n"
        "• Молниеносная скорость\n"
        "• HD качество\n"
        "• Без водяных знаков\n"
        "• Работает 24/7"
    )
    
    keyboard = [
        [InlineKeyboardButton("👨‍💻 Админ", url="https://t.me/akhmadow_077")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(help_text, parse_mode='HTML', reply_markup=reply_markup)

async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /broadcast - рассылка сообщения (только для админа)"""
    global ADMIN_USER_ID
    user_id = update.effective_user.id
    
    if ADMIN_USER_ID is None and update.effective_user.username == ADMIN_USERNAME.replace('@', ''):
        ADMIN_USER_ID = user_id
    
    if user_id != ADMIN_USER_ID:
        await update.message.reply_text("❌ У вас нет прав для рассылки.")
        return
    
    if len(context.args) == 0:
        await update.message.reply_text(
            "📢 <b>Использование:</b>\n"
            "/broadcast ваше сообщение\n\n"
            "<b>Пример:</b>\n"
            "/broadcast Привет! Новая версия бота уже доступна!",
            parse_mode='HTML'
        )
        return
    
    message = ' '.join(context.args)
    users = bot.db.get_all_users()
    
    if not users:
        await update.message.reply_text("❌ Нет пользователей для рассылки.")
        return
    
    await update.message.reply_text(f"🚀 Начинаю рассылку {len(users)} пользователям...")
    
    sent_count = 0
    failed_count = 0
    
    current_time = datetime.now().strftime('%H:%M:%S %d.%m.%Y')
    print(f"📢 Админ рассылка: {current_time}")
    
    for user_id_broadcast in users:
        try:
            await context.bot.send_message(
                chat_id=user_id_broadcast,
                text=message,
                parse_mode='HTML'
            )
            sent_count += 1
            await asyncio.sleep(0.1)
        except TelegramError as e:
            failed_count += 1
            if "blocked" in str(e).lower():
                bot.db.block_user(user_id_broadcast)
        except Exception:
            failed_count += 1
    
    await update.message.reply_text(
        f"✅ <b>Рассылка завершена!</b>\n\n"
        f"📤 Отправлено: {sent_count}\n"
        f"❌ Ошибок: {failed_count}",
        parse_mode='HTML'
    )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка сообщений с URL"""
    message_text = update.message.text
    user_id = update.effective_user.id
    
    # Обновляем активность пользователя
    bot.db.update_user_activity(user_id)
    
    # Поиск URL в сообщении
    url_pattern = r'https?://[^\s]+'
    urls = re.findall(url_pattern, message_text)
    
    if not urls:
        keyboard = [
            [InlineKeyboardButton("🚀 Как пользоваться", callback_data="how_to_use")],
            [InlineKeyboardButton("👨‍💻 Админ", url="https://t.me/akhmadow_077")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            "❓ <b>Отправьте ссылку на видео!</b>\n\n"
            "📝 <b>Пример:</b>\n"
            "https://www.instagram.com/p/...\n"
            "https://www.tiktok.com/@user/video/...",
            parse_mode='HTML',
            reply_markup=reply_markup
        )
        return
    
    # Обрабатываем первую найденную ссылку
    url = urls[0]
    is_supported, platform = bot.is_supported_url(url)
    
    if is_supported:
        # Быстрая реакция
        await update.message.reply_text(
            f"⚡ <b>{platform} обнаружен!</b>\n🚀 Начинаю загрузку...",
            parse_mode='HTML'
        )
        await bot.download_video(url, update, context)
    else:
        keyboard = [
            [InlineKeyboardButton("📱 Поддерживаемые сайты", callback_data="supported_sites")],
            [InlineKeyboardButton("👨‍💻 Админ", url="https://t.me/akhmadow_077")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            "❌ <b>Неподдерживаемый сайт!</b>\n\n"
            "✅ Я работаю с:\n• Instagram\n• TikTok",
            parse_mode='HTML',
            reply_markup=reply_markup
        )

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка кнопок"""
    query = update.callback_query
    await query.answer()
    
    # Обновляем активность пользователя
    bot.db.update_user_activity(query.from_user.id)
    
    texts = {
        "how_to_use": (
            "🚀 <b>Как пользоваться:</b>\n\n"
            "1️⃣ Откройте Instagram или TikTok\n"
            "2️⃣ Найдите нужное видео\n"
            "3️⃣ Нажмите 'Поделиться' → 'Копировать ссылку'\n"
            "4️⃣ Отправьте ссылку в этот чат\n"
            "5️⃣ Получите видео за секунды! ⚡\n\n"
            "🔥 Это очень просто!"
        ),
        "supported_sites": (
            "📱 <b>Поддерживаемые сайты:</b>\n\n"
            "📸 <b>Instagram:</b>\n"
            "• Обычные посты\n"
            "• Reels (короткие видео)\n"
            "• Stories (истории)\n"
            "• IGTV видео\n\n"
            "🎵 <b>TikTok:</b>\n"
            "• Любые видео\n"
            "• Короткие ссылки (vm.tiktok.com)\n"
            "• Все форматы и качества\n\n"
            "🔄 <b>Скоро добавлю:</b>\n"
            "• YouTube Shorts\n"
            "• Twitter/X видео"
        ),
        "download_more": (
            "🔥 <b>Готов к новому скачиванию!</b>\n\n"
            "📝 Отправляйте следующую ссылку\n⚡ Я работаю очень быстро!"
        ),
        "try_again": (
            "🔄 <b>Попробуем ещё раз!</b>\n\n"
            "💡 <b>Советы:</b>\n"
            "• Убедитесь, что аккаунт публичный\n"
            "• Проверьте корректность ссылки\n"
            "• Попробуйте скопировать ссылку заново"
        ),
        "rate_bot": (
            "⭐ <b>Спасибо за использование бота!</b>\n\n"
            "🔥 Если бот помог вам:\n"
            "• Расскажите друзьям\n"
            "• Оцените работу\n"
            "• Свяжитесь с админом для предложений\n\n"
            "💫 Ваш отзыв важен для нас!"
        ),
        "main_menu": (
            "🏠 <b>Главное меню</b>\n\n"
            "🎬 Отправьте ссылку на видео для загрузки!\n"
            "⚡ Поддерживаются Instagram и TikTok"
        )
    }
    
    text = texts.get(query.data, "Отправьте ссылку на видео!")
    
    if query.data == "main_menu":
        keyboard = [
            [InlineKeyboardButton("🚀 Как пользоваться", callback_data="how_to_use")],
            [InlineKeyboardButton("📱 Поддерживаемые сайты", callback_data="supported_sites")],
            [InlineKeyboardButton("👨‍💻 Связаться с админом", url="https://t.me/akhmadow_077")]
        ]
    else:
        keyboard = [
            [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")],
            [InlineKeyboardButton("👨‍💻 Админ", url="https://t.me/akhmadow_077")]
        ]
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(text, parse_mode='HTML', reply_markup=reply_markup)

def display_stats():
    """Отображение статистики в консоли"""
    try:
        stats = bot.db.get_stats()
        print("\n" + "="*50)
        print("📊 СТАТИСТИКА БОТА")
        print("="*50)
        print(f"👥 Всего пользователей: {stats['total_users']}")
        print(f"✅ Активных пользователей: {stats['active_users']}")
        print(f"📅 Активны сегодня: {stats['today_active']}")
        print(f"📥 Всего загрузок: {stats['total_downloads']}")
        print("\n🌐 По платформам:")
        for platform, count in stats['platform_stats'].items():
            print(f"  • {platform}: {count}")
        print(f"\n🕐 Время: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}")
        print("="*50)
    except Exception as e:
        print(f"❌ Ошибка получения статистики: {e}")

def setup_console_commands():
    """Настройка команд консоли"""
    import threading
    
    def console_input():
        while True:
            try:
                command = input().strip().lower()
                if command == "stats" or command == "/stats":
                    display_stats()
                elif command == "help" or command == "/help":
                    print("\n📋 Доступные команды:")
                    print("stats - показать статистику")
                    print("help - показать эту помощь")
                    print("exit - завершить работу бота")
                elif command == "exit" or command == "/exit":
                    print("👋 Завершение работы бота...")
                    os._exit(0)
                else:
                    print(f"❓ Неизвестная команда: {command}")
                    print("Введите 'help' для списка команд")
            except EOFError:
                break
            except KeyboardInterrupt:
                print("\n👋 Завершение работы бота...")
                os._exit(0)
    
    console_thread = threading.Thread(target=console_input, daemon=True)
    console_thread.start()

async def periodic_broadcast(application):
    """Периодическая рассылка без JobQueue"""
    while True:
        try:
            await asyncio.sleep(BROADCAST_INTERVAL)
            await bot.broadcast_message(application.bot)
        except Exception as e:
            print(f"❌ Ошибка в периодической рассылке: {e}")
            await asyncio.sleep(30)  # Подождать 30 секунд при ошибке

def main():
    """Запуск бота"""
    print("🚀 Запуск мощного Video Downloader Bot...")
    print("⚡ Версия 3.0 - С автоматической рассылкой и статистикой")
    print("📱 Админ: @akhmadow_077")
    print(f"📊 База данных: {DATABASE_FILE}")
    print(f"⏰ Интервал рассылки: {BROADCAST_INTERVAL} секунд")
    print("✅ Готов к работе!")
    print("\n💡 Команды консоли: stats, help, exit")
    print("="*50)
    
    # Отображаем начальную статистику
    display_stats()
    
    # Настраиваем команды консоли
    setup_console_commands()
    
    try:
        application = Application.builder().token(BOT_TOKEN).build()
        
        # Регистрируем обработчики
        application.add_handler(CommandHandler("start", start))
        application.add_handler(CommandHandler("help", help_command))
        application.add_handler(CommandHandler("stats", stats_command))
        application.add_handler(CommandHandler("broadcast", broadcast_command))
        application.add_handler(MessageHandler(filters.CONTACT, contact_handler))
        application.add_handler(CallbackQueryHandler(button_callback))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
        
        # Проверяем наличие JobQueue
        try:
            job_queue = application.job_queue
            if job_queue is not None:
                # Если JobQueue доступен, используем его
                job_queue.run_repeating(
                    bot.broadcast_message, 
                    interval=BROADCAST_INTERVAL, 
                    first=60
                )
                print("✅ JobQueue найден - используем встроенный планировщик")
            else:
                raise AttributeError("JobQueue недоступен")
        except (AttributeError, ImportError):
            # Если JobQueue недоступен, используем asyncio.create_task
            print("⚠️ JobQueue недоступен - используем альтернативный планировщик")
            
            # Создаем задачу для периодической рассылки
            async def start_periodic_broadcast():
                await asyncio.sleep(60)  # Первая рассылка через минуту
                await periodic_broadcast(application)
            
            # Запускаем задачу в фоне
            asyncio.create_task(start_periodic_broadcast())
        
        print("🔥 Бот запущен и готов качать видео!")
        print("📢 Автоматическая рассылка активирована!")
        
        application.run_polling(drop_pending_updates=True)
        
    except Exception as e:
        print(f"❌ Ошибка: {e}")

if __name__ == '__main__':
    main()