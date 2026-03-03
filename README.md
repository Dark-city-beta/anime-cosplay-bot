# Фотостудия MUZA 🤖 Telegram-бот «Anime Cosplay»

Telegram-бот для аниме-косплей-сообщества **@MUZA_animeclub**.

Бот автоматизирует приём заявок от косплееров, модерацию контента администраторами, ежедневные публикации в канал и голосования за лучших косплееров недели/месяца.

## ✨ Возможности

- 📸 **Приём заявок** — косплееры отправляют фото с описанием персонажа
- 🛡️ **Модерация** — администраторы одобряют или отклоняют заявки
- 📅 **Авто-публикации** — ежедневные посты в канал по расписанию
- 🗳️ **Голосования** — еженедельные и ежемесячные голосования за лучший косплей
- 📊 **Статистика** — подсчёт заявок, голосов и активности

## 🛠 Технологии

- **Python 3.10+**
- [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) (с JobQueue / APScheduler)
- **aiosqlite** — асинхронная работа с SQLite

## 🚀 Установка

```bash
# 1. Клонировать репозиторий
git clone https://github.com/<YOUR_USERNAME>/anime-cosplay-bot.git
cd anime-cosplay-bot

# 2. Создать виртуальное окружение
python -m venv bot/venv
source bot/venv/bin/activate   # Linux/macOS
# bot\venv\Scripts\activate    # Windows

# 3. Установить зависимости
pip install -r bot/requirements.txt

# 4. Настроить конфигурацию
cp bot/config.example.json bot/config.json
# Отредактировать bot/config.json — вставить токен от @BotFather
```

## ▶️ Запуск

```bash
python bot/bot.py
```

## 📁 Структура проекта

```
anime-cosplay-bot/
├── bot/
│   ├── bot.py              # Точка входа
│   ├── config.json          # Конфигурация (не в репо!)
│   ├── config.example.json  # Шаблон конфигурации
│   ├── database.py          # Работа с БД (SQLite)
│   ├── scheduler.py         # Планировщик публикаций и голосований
│   ├── templates.py         # Шаблоны сообщений
│   ├── requirements.txt     # Зависимости
│   └── handlers/
│       ├── __init__.py
│       ├── admin.py         # Админ-команды
│       └── user.py          # Пользовательские команды
├── bot_logic.md             # Логика бота (документация)
├── .gitignore
└── README.md
```

## 📄 Лицензия

MIT

---

> 🤖 Разработано для **Фотостудия MUZA**
