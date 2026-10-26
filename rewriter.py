import requests
import json
import re
import html
import logging

logger = logging.getLogger('scheduler')

# Загружаем конфиг
with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

OPENROUTER_KEY = config['openrouter_key']
# Бесплатные модели OpenRouter периодически пропадают или упираются в лимиты,
# поэтому пробуем их по очереди, пока одна не ответит.
MODEL_NAMES = config.get('model_names') or [config['model_name']]
REQUEST_TIMEOUT = 90


ALLOWED_HTML_PATTERNS = (
    re.compile(r'</?(?:b|i|blockquote)>', flags=re.IGNORECASE),
    re.compile(r"<a\s+href=(['\"])[^'\"]+\1>", flags=re.IGNORECASE),
    re.compile(r'</a>', flags=re.IGNORECASE),
)

# Теги, которые модели пишут вместо разрешённых: кириллические <б>/<и>, <strong>/<em>
TAG_ALIASES = (
    (re.compile(r'<(/?)\s*(?:[бБжЖ]|strong)\s*>', flags=re.IGNORECASE), r'<\1b>'),
    (re.compile(r'<(/?)\s*(?:[иИкК]|em)\s*>', flags=re.IGNORECASE), r'<\1i>'),
)
# Обычные HTML-теги, которые Telegram не поймёт: убираем сам тег, текст оставляем.
# Список закрытый, чтобы не съесть слова в угловых скобках из исходника вроде <Рашиэль>.
UNSUPPORTED_HTML_TAG = re.compile(
    r'</?(?:p|div|span|u|s|del|ins|mark|small|sup|sub|code|pre|h[1-6]|ul|ol|li|q|cite)(?:\s[^<>]*)?>',
    flags=re.IGNORECASE
)


def normalize_tags(text):
    """Привести теги из ответа модели к тем, что понимает Telegram."""
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    for pattern, replacement in TAG_ALIASES:
        text = pattern.sub(replacement, text)
    return UNSUPPORTED_HTML_TAG.sub('', text)


def markdown_to_html(text):
    """Конвертировать markdown-разметку в HTML для Telegram."""
    if not text:
        return ""

    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('```', '').replace('`', '')
    text = re.sub(r'!\[([^\]]*)\]\((https?://[^)\s]+)\)', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', r'\1', text)
    text = re.sub(r'\*\*([^\n*][^*\n]*?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'__([^\n_][^_\n]*?)__', r'<b>\1</b>', text)
    text = re.sub(r'(?<!\*)\*([^\n*][^*\n]*?)\*(?!\*)', r'<i>\1</i>', text)
    text = re.sub(r'(?<![\w_])_([^\n_][^_\n]*?)_(?![\w_])', r'<i>\1</i>', text)
    return text


def _protect_allowed_html(text):
    placeholders = {}
    counter = 0

    def replacer(match):
        nonlocal counter
        token = f"@@HTML_TAG_{counter}@@"
        placeholders[token] = match.group(0)
        counter += 1
        return token

    for pattern in ALLOWED_HTML_PATTERNS:
        text = pattern.sub(replacer, text)

    return text, placeholders


def cleanup_markup_artifacts(text):
    """Убрать остатки markdown и подчистить текст перед отправкой в Telegram."""
    if not text:
        return ""

    text = text.replace('**', '')
    text = text.replace('__', '')
    text = re.sub(r'\[\s*([^\]]+?)\s*\]', r'\1', text)
    text = re.sub(r'\(\s*\)', '', text)
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r' {2,}', ' ', text)
    text = re.sub(r'<(b|i)>\s*</\1>', '', text, flags=re.IGNORECASE)
    return text.strip()


def prepare_telegram_text(text):
    """Подготовить безопасный HTML-текст для caption/message в Telegram."""
    if not text:
        return ""

    text = normalize_tags(markdown_to_html(text))
    protected_text, placeholders = _protect_allowed_html(text)
    protected_text = re.sub(r'https?://\S+', '', protected_text)
    protected_text = cleanup_markup_artifacts(protected_text)
    protected_text = html.escape(protected_text, quote=False)

    for token, original_tag in placeholders.items():
        protected_text = protected_text.replace(token, original_tag)

    return protected_text.strip()


def to_plain_text(text):
    """Снять разметку и получить безопасный plain-text fallback."""
    if not text:
        return ""

    text = normalize_tags(markdown_to_html(text))
    text = cleanup_markup_artifacts(text)
    text = re.sub(r"<a\s+href=(['\"])[^'\"]+\1>", '', text, flags=re.IGNORECASE)
    text = re.sub(r'</a>', '', text, flags=re.IGNORECASE)
    text = re.sub(r'</?(?:b|i|blockquote)>', '', text, flags=re.IGNORECASE)
    text = re.sub(r'https?://\S+', '', text)
    text = html.unescape(text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def normalize_hashtags(text):
    """Telegram обрывает хештег на точке, дефисе, № и т.п.: #J.C.Staff → #JCStaff, #Кайдзю№8 → #Кайдзю8."""
    return re.sub(r'#([^\s<#]+)', lambda m: '#' + re.sub(r'[^\w]', '', m.group(1)), text)


def drop_repeated_output(text):
    """Модели иногда начинают ответ заново посреди текста — оставляем последнюю, полную копию."""
    text = text.strip()
    first_line = text.split('\n', 1)[0].strip()
    if len(first_line) >= 10:
        last = text.rfind(first_line)
        if last > 0:
            return text[last:]
    return text


def rewrite_text(original_text):
    """
    Рерайт текста через OpenRouter, перебирая модели из MODEL_NAMES.
    Возвращает None, если ни одна модель не справилась.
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
НЕ ДОБАВЛЯЙ фактов, подробностей, оценок и догадок, которых нет в исходном тексте.
Короткая новость должна остаться короткой — не раздувай её.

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
   - Используй ТОЛЬКО HTML-разметку: <b>жирный</b>, <i>курсив</i>, <blockquote>цитата</blockquote>.
   - Теги пиши строго латиницей: <b>, <i>, <blockquote>. Никаких других тегов.
   - ЗАПРЕЩЕНО использовать markdown (**звёздочки**, __подчёркивания__). Только HTML-теги!

5. ТЕГИ:
   - В самом конце текста — ПУСТАЯ СТРОКА, затем ровно 5 хештегов по теме поста.
   - Хештеги на русском, через пробел, в одну строку.
   - Каждый хештег — одно слово из букв и цифр, без пробелов, точек, дефисов и символов вроде №.
   - Пример: #Аниме #НовыйСезон #Манга #Экранизация #Премьера

6. УДАЛИ: любую рекламу, ссылки, цены, призывы подписаться, упоминания других каналов.

7. Выдай ТОЛЬКО готовый текст. Без вступлений, комментариев, пояснений."""
    
    messages = [
        {
            "role": "system",
            "content": system_prompt
        },
        {
            "role": "user",
            "content": f"Перепиши этот текст:\n\n{original_text}"
        }
    ]

    # Ответ без хештегов берём только если ни одна модель не выдала полный формат
    without_tags = None
    for model_name in MODEL_NAMES:
        try:
            response = requests.post(
                url, headers=headers,
                json={"model": model_name, "messages": messages},
                timeout=REQUEST_TIMEOUT
            )
            if response.status_code != 200:
                logger.warning(f"⚠️ Рерайт: {model_name} ответил {response.status_code}: {response.text[:200]}")
                continue

            result = response.json()
            content = (result['choices'][0]['message'].get('content') or '')
            content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL)
            content = normalize_hashtags(drop_repeated_output(content))
            # Возвращаем текст до HTML-экранирования: его ещё раз готовят превью и публикация
            clean_text = prepare_telegram_text(content)
        except Exception as e:
            logger.warning(f"⚠️ Рерайт: {model_name} не ответил: {e}")
            continue

        if not clean_text:
            logger.warning(f"⚠️ Рерайт: {model_name} вернул пустой текст")
            continue
        if '#' not in clean_text:
            logger.warning(f"⚠️ Рерайт: {model_name} вернул текст без хештегов")
            without_tags = without_tags or content
            continue

        logger.info(f"🤖 Рерайт выполнен моделью {model_name}")
        return content

    if without_tags:
        return without_tags
    logger.error("❌ Рерайт не удался ни на одной модели")
    return None


# Тест при запуске файла
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(rewrite_text("Срочная новость! Вышла новая серия Наруто. Смотреть по ссылке."))
