import requests
import json
import os
import re

# Загружаем конфиг
with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

OPENROUTER_KEY = config['openrouter_key']
MODEL_NAME = config['model_name']


def markdown_to_html(text):
    """Конвертировать markdown-разметку в HTML для Telegram."""
    # **жирный** → <b>жирный</b>  (сначала двойные звёздочки)
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
    # __жирный__ → <b>жирный</b>
    text = re.sub(r'__(.+?)__', r'<b>\1</b>', text)
    # *курсив* → <i>курсив</i>  (одинарные звёздочки, НЕ внутри тегов)
    text = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<i>\1</i>', text)
    # _курсив_ → <i>курсив</i>
    text = re.sub(r'(?<!_)_(?!_)(.+?)(?<!_)_(?!_)', r'<i>\1</i>', text)
    # ``` блоки кода — убираем
    text = text.replace('```', '')
    return text


def rewrite_text(original_text):
    """
    Рерайт текста через Nvidia Nemotron (OpenRouter) с использованием requests.
    """
    if not original_text or len(original_text) < 2:
        return ""

    url = "https://openrouter.ai/api/v1/chat/completions"
    
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        # Для корректной маршрутизации OpenRouter
        "HTTP-Referer": "https://telegram.bot", 
        "X-Title": "AnimeReposter"
    }

    system_prompt = """Ты редактор Telegram-канала про аниме и японскую культуру.
Твоя задача: переписать текст, сохраняя смысл и факты.

СТРОГИЕ ПРАВИЛА ФОРМАТИРОВАНИЯ:

1. ЗАГОЛОВОК:
   - Первая строка: один тематический эмодзи + пробел + заголовок жирным (<b>).
   - Эмодзи подбирай под тему (🎌 аниме, ⚔️ бои, 🌸 романтика, 🎬 экранизация, 📺 сериал, 🎮 игра, 📰 новость, 🏆 награда, 🎵 музыка, 💀 тёмная тема, ⚡ экшен).
   - Пример: 🎬 <b>Новый трейлер Chainsaw Man — часть 2</b>

2. ТЕЛО ТЕКСТА:
   - После заголовка — ПУСТАЯ СТРОКА.
   - Разбивай текст на логические блоки, разделяя пустыми строками.
   - Если есть перечисление — оформляй списком, каждый пункт с новой строки с маркером (• или ◆).
   - Подзаголовки разделов выделяй жирным (<b>) с эмодзи-маркером.

3. ЭМОДЗИ:
   - Один тематический эмодзи ТОЛЬКО перед заголовком.
   - Допустимо ставить эмодзи перед подзаголовками разделов (как маркер).
   - ЗАПРЕЩЕНО ставить эмодзи в конце предложений и в конце текста!
   - ЗАПРЕЩЕНО засорять текст эмодзи. Минимум эмодзи, максимум смысла.

4. СТИЛЬ:
   - Живой, информативный, для анимешников.
   - Текст должен читаться легко и приятно.
   - Используй ТОЛЬКО HTML-разметку: <b>жирный</b>, <i>курсив</i>.
   - ЗАПРЕЩЕНО использовать markdown (**звёздочки**, __подчёркивания__). Только HTML-теги!

5. ТЕГИ:
   - В самом конце текста — ПУСТАЯ СТРОКА, затем ровно 5 хештегов по теме поста.
   - Хештеги на русском, через пробел, в одну строку.
   - Пример: #Аниме #НовыйСезон #Манга #Экранизация #Премьера

6. УДАЛИ: любую рекламу, ссылки, цены, призывы подписаться, упоминания других каналов.

7. Выдай ТОЛЬКО готовый текст. Без вступлений, комментариев, пояснений."""
    
    data = {
        "model": MODEL_NAME,
        "messages": [
            {
                "role": "system",
                "content": system_prompt
            },
            {
                "role": "user",
                "content": f"Перепиши этот текст:\n\n{original_text}"
            }
        ]
    }

    try:
        response = requests.post(url, headers=headers, json=data, timeout=15)
        response.raise_for_status()
        
        result = response.json()
        clean_text = result['choices'][0]['message']['content']
        # Конвертируем markdown → HTML на случай если AI всё равно вставит звёздочки
        clean_text = markdown_to_html(clean_text)
        return clean_text.strip()

    except Exception as e:
        print(f"Ошибка при рерайте (Nvidia): {e}")
        return original_text


# Тест при запуске файла
if __name__ == "__main__":
    print(rewrite_text("Срочная новость! Вышла новая серия Наруто. Смотреть по ссылке."))