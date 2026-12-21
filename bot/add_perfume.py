#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Скрипт для добавления и обновления парфюма на сайте MORENO PARFUM.
- Автоматически вырезает фон (через rembg или встроенный flood-fill) и сохраняет лёгкий прозрачный .webp.
- Поддерживает ручное указание типа (отливант / полноразмер) или автоопределение.
- Объединяет разные объёмы одного парфюма в ОДНУ карточку товара (в массив variants).
- Рассчитывает итоговую цену с учётом налога 9% и наценки (5% на отливанты, 8% на полноразмерники).
- Скрывает закупочные цены (_meta) из публичного products.js (хранит их только в products.json).
- Через Gemini API (с поиском в Google) сам определяет пирамиду нот, описание, стойкость, шлейф и теги для Сомелье.

Запуск в интерактивном режиме:
    python add_perfume.py

Проверить работу Gemini API ключа:
    python add_perfume.py --test-ai

Заполнить ноты и описания через ИИ у всех уже добавленных ароматов:
    python add_perfume.py --fill-ai

Перевести все уже загруженные фото в .webp и убрать фон:
    python add_perfume.py --fix-bg
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import subprocess
import math
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

# ==============================================================================
# НАСТРОЙКИ РАСЧЁТА ЦЕН, ИИ (GEMINI API) И ФАЙЛОВ
# ==============================================================================
TAX_RATE = 0.09          # Налог: 9%
DECANT_MARKUP = 0.05     # Наценка на отливанты: 5%
FULLSIZE_MARKUP = 0.08   # Наценка на полноразмерники: 8%

DECANT_MAX_ML = 20       # Автоопределение (если тип не указан вручную): <= 20 мл = отливант
DECANT_KEYWORDS = ("отливант", "отл", "атомайзер", "пробник", "decant", "sample", "тестер 5", "тестер 10")
SET_KEYWORDS = ("набор", "set", "discovery")

# Способ расчёта налога:
#   "sequential" -> закупка * (1 + наценка) * (1 + налог)
#   "additive"   -> закупка * (1 + наценка + налог)
#   "gross"      -> закупка * (1 + наценка) / (1 - налог)
CALC_MODE = "sequential"

# Округление итоговой цены: 1 = до рубля, 10 = до 10 ₽, 50 = до 50 ₽
ROUND_TO = 1

# Автоматически убирать фон у загружаемых фото (сохранять как прозрачный .webp)
AUTO_REMOVE_BG = True

# Настройки сохранения в .webp (1..100; 88 — оптимальный баланс чёткости и малого веса)
WEBP_QUALITY = 88
WEBP_MAX_SIDE = 900

# Настройки Gemini API (Google AI Studio)
# Вставьте ваш ключ вместо "ВСТАВЬТЕ_СЮДА_GEMINI_API_KEY" (скопируйте из Google AI Studio)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
AI_AUTO_ENRICH = True
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen")
AI_USE_GOOGLE_SEARCH = False  # На Free tier поиск Google Search отключён; включите True при платном биллинге
GEMINI_TIMEOUT = 30
# Если VPN работает как локальный прокси (а не системный TUN), укажите например "http://127.0.0.1:10808"
GEMINI_PROXY = os.environ.get("GEMINI_PROXY", "").strip()

VALID_MOODS = {"fresh", "romantic", "evening", "floral", "woody", "amber", "daily", "cozy", "bold"}
PLACEHOLDER_TOP_NOTE = "Уточняйте у консьержа"

DEFAULT_BRAND = "MORENO Selection"
BOT_DIR = Path(__file__).resolve().parent
SITE_DIR = BOT_DIR.parent / "site"
BASE_DIR = SITE_DIR
PRODUCTS_JS_PATH = SITE_DIR / "products.js"
PRODUCTS_JSON_PATH = BOT_DIR / "products.json"
IMAGES_DIR = SITE_DIR / "images"
REPO_DIR = BOT_DIR.parent


def publish_to_site(commit_msg: str = "bot: update catalog") -> tuple[bool, str]:
    def run_git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=str(REPO_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    run_git("add", "site/")
    if run_git("diff", "--cached", "--quiet").returncode == 0:
        return True, "Изменений в site/ нет."

    commit = run_git("commit", "-m", commit_msg)
    if commit.returncode != 0:
        return False, f"Ошибка git commit: {commit.stderr.strip()}"

    push = run_git("push", "origin", "main")
    if push.returncode != 0:
        run_git("pull", "--rebase", "origin", "main")
        push = run_git("push", "origin", "main")
        if push.returncode != 0:
            return False, f"Ошибка git push: {push.stderr.strip()}"

    return True, "Отправлено на GitHub — сайт обновится через ~25 сек."

TRANSLIT_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(text: str) -> str:
    text = text.lower().strip()
    out = []
    for ch in text:
        if ch in TRANSLIT_MAP:
            out.append(TRANSLIT_MAP[ch])
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug or "perfume"


def normalize_name(text: str) -> str:
    """Нормализует название для поиска совпадений карточек (игнорирует регистр и лишние символы)."""
    cleaned = re.sub(r"[^a-zа-яё0-9]+", " ", str(text or "").lower())
    return " ".join(cleaned.split())


def parse_volume_ml(volume_raw: str) -> tuple[float, str]:
    text = str(volume_raw).strip().replace(",", ".")
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not match:
        raise ValueError(f"Не удалось определить объём в мл из строки: '{volume_raw}'")
    ml = float(match.group(1))
    if ml <= 0:
        raise ValueError("Объём должен быть больше 0.")
    ml_str = str(int(ml)) if ml.is_integer() else str(ml)
    return ml, f"{ml_str} мл"


def detect_is_decant(name: str, volume_raw: str, ml: float, is_decant_override: bool | None = None) -> bool:
    """
    Определяет, является ли вариант отливантом.
    Если пользователь явно указал is_decant_override (True/False) — используется именно его выбор.
    """
    if is_decant_override is not None:
        return bool(is_decant_override)
    combined = f"{name} {volume_raw}".lower()
    if any(kw in combined for kw in SET_KEYWORDS) or re.search(r"\d+\s*[xх×]\s*\d+", combined):
        return False
    if any(kw in combined for kw in DECANT_KEYWORDS):
        return True
    return ml <= DECANT_MAX_ML


def calculate_price(base_price: float, is_decant: bool) -> dict:
    if base_price <= 0:
        raise ValueError("Закупочная цена должна быть больше 0.")

    markup_rate = DECANT_MARKUP if is_decant else FULLSIZE_MARKUP

    if CALC_MODE == "additive":
        raw_final = base_price * (1 + markup_rate + TAX_RATE)
        markup_amount = base_price * markup_rate
        tax_amount = base_price * TAX_RATE
    elif CALC_MODE == "gross":
        with_markup = base_price * (1 + markup_rate)
        raw_final = with_markup / (1 - TAX_RATE)
        markup_amount = with_markup - base_price
        tax_amount = raw_final - with_markup
    else:
        with_markup = base_price * (1 + markup_rate)
        raw_final = with_markup * (1 + TAX_RATE)
        markup_amount = with_markup - base_price
        tax_amount = raw_final - with_markup

    if ROUND_TO > 1:
        final_price = int(math.ceil(raw_final / ROUND_TO) * ROUND_TO)
    else:
        final_price = int(math.floor(raw_final + 0.5))

    return {
        "base_price": base_price,
        "markup_rate": markup_rate,
        "markup_amount": round(markup_amount, 2),
        "tax_rate": TAX_RATE,
        "tax_amount": round(tax_amount, 2),
        "final_price": final_price,
    }


# ==============================================================================
# GEMINI AI (ПОИСК ПИРАМИДЫ НОТ И ОПИСАНИЯ В ИНТЕРНЕТЕ)
# ==============================================================================
def has_gemini_key() -> bool:
    key = str(GEMINI_API_KEY or "").strip()
    return bool(key) and "ВСТАВЬТЕ" not in key and len(key) >= 20


def _build_url_opener() -> urllib.request.OpenerDirector:
    if GEMINI_PROXY:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": GEMINI_PROXY, "https": GEMINI_PROXY})
        )
    return urllib.request.build_opener()


def _extract_json_object(raw_text: str) -> dict | None:
    """Извлекает JSON-объект из ответа модели (даже если он обёрнут в ```json ... ```)."""
    if not raw_text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.IGNORECASE | re.DOTALL)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def _sanitize_ai_payload(data: dict) -> dict | None:
    if not isinstance(data, dict):
        return None

    notes_raw = data.get("notes")
    if not isinstance(notes_raw, dict):
        return None

    top = str(notes_raw.get("top") or "").strip()
    heart = str(notes_raw.get("heart") or "").strip()
    base = str(notes_raw.get("base") or "").strip()
    if not (top and heart and base):
        return None

    out: dict = {
        "notes": {"top": top, "heart": heart, "base": base},
    }

    brand = str(data.get("brand") or "").strip()
    if brand:
        out["brand"] = brand[:60]

    cat = str(data.get("category") or "").strip().lower()
    if cat in ("women", "men", "unisex"):
        out["category"] = cat

    conc = str(data.get("concentration") or "").strip()
    if conc:
        out["concentration"] = conc[:40]

    longevity = str(data.get("longevity") or "").strip()
    if longevity:
        out["longevity"] = longevity[:40]

    sillage = str(data.get("sillage") or "").strip()
    if sillage:
        out["sillage"] = sillage[:60]

    desc = str(data.get("description") or "").strip()
    if desc:
        out["description"] = desc[:320]

    moods_raw = data.get("mood")
    if isinstance(moods_raw, list):
        valid_moods = []
        for m in moods_raw:
            mk = str(m or "").strip().lower()
            if mk in VALID_MOODS and mk not in valid_moods:
                valid_moods.append(mk)
        if valid_moods:
            out["mood"] = valid_moods[:4]

    return out


def _call_gemini_rest(model: str, prompt: str, use_search: bool = False) -> tuple[str | None, str]:
    """Выполняет один REST-запрос к Gemini API (без сторонних библиотек)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen_cfg: dict = {
        "temperature": 0.2,
        "maxOutputTokens": 4096,
    }
    if not use_search:
        gen_cfg["responseMimeType"] = "application/json"

    body: dict = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    if use_search:
        body["tools"] = [{"google_search": {}}]

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )

    opener = _build_url_opener()
    try:
        with opener.open(req, timeout=GEMINI_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        return None, f"HTTP {err.code}: {detail}"
    except Exception as err:
        return None, str(err)

    candidates = payload.get("candidates") or []
    if not candidates:
        return None, "Пустой ответ от модели"

    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "\n".join(str(part.get("text", "")) for part in parts if isinstance(part, dict) and part.get("text"))
    return (text.strip() or None), ""


def fetch_perfume_ai_info(name: str, brand: str = "") -> dict | None:
    """
    Запрашивает через Gemini API (+ Google Search Grounding) реальные ноты и описание парфюма.
    Возвращает словарь с полями notes/description/brand/category/longevity/sillage/concentration/mood или None.
    """
    if not has_gemini_key():
        return None

    clean_brand = "" if not brand or brand.strip() == DEFAULT_BRAND else brand.strip()
    query_title = f"{clean_brand} {name}".strip() if clean_brand else name.strip()

    prompt = (
        f"Найди точную официальную информацию о парфюме: «{query_title}».\n"
        "Верни ТОЛЬКО валидный JSON-объект без пояснений и без markdown-разметки, строго со следующими полями:\n"
        "{\n"
        '  "brand": "Официальное название бренда (например, Dior, Tom Ford, Creed)",\n'
        '  "category": "men" или "women" или "unisex",\n'
        '  "concentration": "например, Eau de Parfum, Eau de Toilette или Extrait de Parfum",\n'
        '  "longevity": "стойкость на русском, например: 8–10 часов",\n'
        '  "sillage": "характер шлейфа на русском (2–3 слова), например: Уверенный древесный",\n'
        '  "description": "Лаконичное описание аромата на русском в 1–2 предложения (без цен, объёмов и рекламы)",\n'
        '  "notes": {\n'
        '    "top": "верхние ноты на русском через запятую",\n'
        '    "heart": "ноты сердца на русском через запятую",\n'
        '    "base": "базовые ноты на русском через запятую"\n'
        "  },\n"
        '  "mood": ["выбери 3 подходящих тега строго из списка: fresh, romantic, evening, floral, woody, amber, daily, cozy, bold"]\n'
        "}\n"
        "Все текстовые поля кроме brand, category, concentration и mood пиши грамотно на русском языке."
    )

    errors: list[str] = []
    search_modes = (True, False) if AI_USE_GOOGLE_SEARCH else (False,)

    for model in GEMINI_MODELS:
        for use_search in search_modes:
            raw_text, err = _call_gemini_rest(model, prompt, use_search=use_search)
            if raw_text:
                parsed = _extract_json_object(raw_text)
                sanitized = _sanitize_ai_payload(parsed) if parsed else None
                if sanitized:
                    return sanitized
                errors.append(f"{model}: некорректный JSON ({raw_text[:120]!r})")
            else:
                errors.append(f"{model}: {err}")
                if "User location is not supported" in err or "API_KEY_INVALID" in err:
                    print(f"[AI] Ошибка доступа к Gemini API ({model}): {err}")
                    return None

    if errors:
        print(f"[AI] Не удалось получить ноты для '{query_title}':\n  - " + "\n  - ".join(errors))
    return None


def test_gemini_connection() -> tuple[bool, str]:
    """Быстрая проверка ключа, сети и ответа Gemini API."""
    if not has_gemini_key():
        return False, "Ключ GEMINI_API_KEY не вставлен в add_perfume.py."

    info = fetch_perfume_ai_info("Sauvage", "Dior")
    if info and info.get("notes"):
        n = info["notes"]
        return True, (
            f"Gemini API работает!\n"
            f"Тест (Dior Sauvage):\n"
            f"• Верх: {n['top']}\n"
            f"• Сердце: {n['heart']}\n"
            f"• База: {n['base']}"
        )
    return (
        False,
        "Gemini API не ответил. Проверьте:\n"
        "1) Правильно ли скопирован ключ GEMINI_API_KEY.\n"
        "2) Включён ли VPN (если доступ ограничен по региону — нужен системный VPN или GEMINI_PROXY)."
    )


def _needs_ai_enrichment(product: dict) -> bool:
    notes = product.get("notes") or {}
    top = str(notes.get("top") or "").strip()
    return not top or PLACEHOLDER_TOP_NOTE.lower() in top.lower()


def _apply_ai_info_to_product(
    product: dict,
    ai_info: dict,
    manual_brand: str = "",
    category_override: str = "",
    manual_description: str = "",
) -> None:
    """Аккуратно заполняет карточку данными от ИИ, не затирая то, что пользователь задал вручную."""
    if not ai_info:
        return

    if (not manual_brand or manual_brand.strip() == DEFAULT_BRAND) and product.get("brand") == DEFAULT_BRAND:
        if ai_info.get("brand"):
            product["brand"] = ai_info["brand"]

    if not category_override and ai_info.get("category") in ("women", "men", "unisex"):
        if product.get("category") in ("unisex", "decants", ""):
            product["category"] = ai_info["category"]

    if ai_info.get("notes"):
        product["notes"] = ai_info["notes"]

    if not manual_description.strip() and ai_info.get("description"):
        product["description"] = ai_info["description"]

    if ai_info.get("longevity"):
        product["longevity"] = ai_info["longevity"]

    if ai_info.get("sillage"):
        product["sillage"] = ai_info["sillage"]

    if ai_info.get("concentration"):
        product["concentration"] = ai_info["concentration"]

    if ai_info.get("mood"):
        product["mood"] = ai_info["mood"]


def enrich_existing_products(force: bool = False) -> tuple[int, int]:
    """Заполняет ноты и описания через Gemini API у уже загруженных товаров."""
    if not has_gemini_key():
        print("[!] Ключ GEMINI_API_KEY не указан в add_perfume.py.")
        return 0, 0

    products = load_products()
    targets = products if force else [p for p in products if _needs_ai_enrichment(p)]
    updated = 0

    for idx, p in enumerate(targets, 1):
        print(f"  [{idx}/{len(targets)}] ИИ ищет ноты для: {p.get('brand')} — {p.get('name')}...")
        ai_info = fetch_perfume_ai_info(p.get("name", ""), p.get("brand", ""))
        if ai_info:
            _apply_ai_info_to_product(p, ai_info)
            updated += 1
            print(f"      ✓ {ai_info['notes']['top']} | {ai_info['notes']['heart']} | {ai_info['notes']['base']}")
        if idx < len(targets):
            time.sleep(0.5)

    if updated:
        save_products(products)
    print(f"\nГотово! Обновлено через ИИ: {updated} из {len(targets)}. Обновите сайт (F5).")
    return updated, len(targets)


# ==============================================================================
# ОБРАБОТКА ИЗОБРАЖЕНИЙ (.WEBP БЕЗ ФОНА)
# ==============================================================================
def _crop_and_pad(im, pad_ratio: float = 0.04):
    """Обрезает лишние прозрачные поля вокруг флакона, чтобы он был крупным и по центру."""
    bbox = im.getbbox()
    if not bbox:
        return im
    cropped = im.crop(bbox)
    w, h = cropped.size
    pad = max(4, int(max(w, h) * pad_ratio))
    from PIL import Image
    canvas = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    canvas.paste(cropped, (pad, pad))
    return canvas


def _remove_light_bg_floodfill(im):
    """Убирает однотонный белый/светлый фон от краёв изображения, сохраняя белые этикетки внутри."""
    from PIL import ImageFilter

    im = im.convert("RGBA")
    w, h = im.size
    px = im.load()

    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    bg_r = sum(c[0] for c in corners) / 4
    bg_g = sum(c[1] for c in corners) / 4
    bg_b = sum(c[2] for c in corners) / 4

    def is_bg(r, g, b, a) -> bool:
        if a < 10:
            return True
        dist = abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b)
        is_neutral = (max(r, g, b) - min(r, g, b)) < 32
        is_bright = (r + g + b) / 3 > 205
        return dist < 78 or (is_neutral and is_bright and dist < 115)

    visited = [[False] * h for _ in range(w)]
    queue = deque()

    for x in range(w):
        for y in (0, h - 1):
            if not visited[x][y] and is_bg(*px[x, y]):
                visited[x][y] = True
                queue.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not visited[x][y] and is_bg(*px[x, y]):
                visited[x][y] = True
                queue.append((x, y))

    while queue:
        cx, cy = queue.popleft()
        r, g, b, _ = px[cx, cy]
        px[cx, cy] = (r, g, b, 0)
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny]:
                if is_bg(*px[nx, ny]):
                    visited[nx][ny] = True
                    queue.append((nx, ny))

    r_ch, g_ch, b_ch, a_ch = im.split()
    a_smooth = a_ch.filter(ImageFilter.GaussianBlur(radius=0.6))
    im.putalpha(a_smooth)
    return _crop_and_pad(im)


def _save_as_webp(im, dest_webp: Path) -> None:
    """Сохраняет изображение в оптимизированный .webp с сохранением прозрачности."""
    im = im.convert("RGBA")
    if WEBP_MAX_SIDE > 0:
        im.thumbnail((WEBP_MAX_SIDE, WEBP_MAX_SIDE))
    im.save(dest_webp, format="WEBP", quality=WEBP_QUALITY, method=6)


def process_image_to_webp(src: Path, dest_webp: Path, remove_bg: bool = True) -> bool:
    """
    Обрабатывает фото и сохраняет в .webp.
    Если remove_bg=True: сначала пробует rembg, затем встроенный flood-fill для светлого фона.
    """
    try:
        from PIL import Image
    except ImportError:
        return False

    if remove_bg:
        try:
            from rembg import remove as rembg_remove
            with Image.open(src) as im:
                im = im.convert("RGBA")
                cut = rembg_remove(im)
                cut = _crop_and_pad(cut)
                _save_as_webp(cut, dest_webp)
            return True
        except Exception:
            pass

        try:
            with Image.open(src) as im:
                if WEBP_MAX_SIDE > 0:
                    im.thumbnail((WEBP_MAX_SIDE, WEBP_MAX_SIDE))
                cut = _remove_light_bg_floodfill(im)
                _save_as_webp(cut, dest_webp)
            return True
        except Exception:
            return False

    try:
        with Image.open(src) as im:
            _save_as_webp(im, dest_webp)
        return True
    except Exception:
        return False


def extract_photo_colors(image_rel_path: str) -> tuple[str, str]:
    """Определяет основной цвет парфюма с фото (игнорируя прозрачный и белый/чёрный фон)."""
    default_colors = ("#582338", "#8F3958")
    if not image_rel_path or image_rel_path.startswith(("http://", "https://", "data:image/")):
        return default_colors
    try:
        from PIL import Image
        img_path = BASE_DIR / image_rel_path
        with Image.open(img_path) as im:
            im = im.convert("RGBA").resize((60, 60))
            pixels = [(r, g, b) for r, g, b, a in im.getdata() if a > 128]

        if not pixels:
            return default_colors

        vivid = [
            (r, g, b) for r, g, b in pixels
            if 35 < (r + g + b) / 3 < 225 and (max(r, g, b) - min(r, g, b)) > 18
        ]
        sample = vivid if len(vivid) >= 12 else pixels
        r = int(sum(p[0] for p in sample) / len(sample))
        g = int(sum(p[1] for p in sample) / len(sample))
        b = int(sum(p[2] for p in sample) / len(sample))

        lr = min(255, int(r + (255 - r) * 0.25))
        lg = min(255, int(g + (255 - g) * 0.25))
        lb = min(255, int(b + (255 - b) * 0.25))
        return f"#{r:02X}{g:02X}{b:02X}", f"#{lr:02X}{lg:02X}{lb:02X}"
    except Exception:
        return default_colors


def prepare_photo(photo_input: str, product_id: str) -> str:
    photo = photo_input.strip().strip('"').strip("'")
    if not photo:
        return ""

    if photo.startswith(("http://", "https://", "data:image/")):
        return photo

    src = Path(photo).expanduser()
    if not src.exists() or not src.is_file():
        print(f"[!] Внимание: файл фото не найден по пути '{src}'. Товар будет добавлен без фото.")
        return ""

    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    dest_webp = IMAGES_DIR / f"{product_id}.webp"

    if process_image_to_webp(src, dest_webp, remove_bg=AUTO_REMOVE_BG):
        return f"images/{product_id}.webp"

    ext = src.suffix.lower() or ".jpg"
    dest_name = f"{product_id}{ext}"
    dest = IMAGES_DIR / dest_name
    if src.resolve() != dest.resolve():
        shutil.copy2(src, dest)
    return f"images/{dest_name}"


# ==============================================================================
# ХРАНЕНИЕ КАТАЛОГА И УПРАВЛЕНИЕ КАРТОЧКАМИ
# ==============================================================================
def load_products() -> list:
    if PRODUCTS_JSON_PATH.exists():
        return json.loads(PRODUCTS_JSON_PATH.read_text(encoding="utf-8"))

    if PRODUCTS_JS_PATH.exists():
        raw = PRODUCTS_JS_PATH.read_text(encoding="utf-8")
        match = re.search(r"window\.MORENO_PRODUCTS\s*=\s*(\[.*\])\s*;?", raw, re.DOTALL)
        if match:
            return json.loads(match.group(1))

    return []


import tempfile
from threading import RLock

CATALOG_LOCK = RLock()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def save_products(products: list) -> None:
    """Атомарно сохраняет полные данные в products.json, а в публичный products.js — БЕЗ _meta и пустых variants."""
    with CATALOG_LOCK:
        full_json = json.dumps(products, ensure_ascii=False, indent=2)
        _atomic_write_text(PRODUCTS_JSON_PATH, full_json)

        public_products = [
            {k: v for k, v in p.items() if k != "_meta"}
            for p in products
            if isinstance(p.get("variants"), list) and len(p.get("variants")) > 0
        ]
        public_json = json.dumps(public_products, ensure_ascii=False, indent=2)
        _atomic_write_text(
            PRODUCTS_JS_PATH,
            "// Автоматически обновляется скриптом add_perfume.py\n"
            f"window.MORENO_PRODUCTS = {public_json};\n",
        )
        ok, publish_msg = publish_to_site("bot: update catalog")
        print(publish_msg)
def _variant_sort_key(variant: dict) -> tuple[int, float]:
    """Сортировка вариантов: сначала отливанты (по мл), потом полноразмерники (по мл)."""
    label = str(variant.get("label", "")).lower()
    is_dec = 0 if any(k in label for k in ("отливант", "атомайзер", "пробник", "decant")) else 1
    m = re.search(r"(\d+(?:\.\d+)?)", label.replace(",", "."))
    ml = float(m.group(1)) if m else 9999.0
    return (is_dec, ml)


def _variant_is_decant(variant: dict) -> bool:
    label = str(variant.get("label", "")).lower()
    return any(k in label for k in ("отливант", "атомайзер", "пробник", "decant"))


def _sync_card_primary_display(product: dict) -> None:
    """
    Сортирует варианты внутри карточки и выставляет главную цену/объём карточки:
    - Если есть полноразмерники — на витрине показывается основной (самый крупный) полноразмерник.
    - Если только отливанты — показывается самый крупный отливант.
    """
    variants = product.get("variants") or []
    if not variants:
        return

    variants.sort(key=_variant_sort_key)
    product["variants"] = variants

    fullsizes = [v for v in variants if not _variant_is_decant(v)]
    primary = fullsizes[-1] if fullsizes else variants[-1]

    clean_vol = re.sub(r"\s*\(.*?\)\s*", "", str(primary["label"])).strip()
    product["volume"] = clean_vol or primary["label"]
    product["price"] = primary["price"]


def find_existing_product(products: list, name: str, brand: str = "") -> dict | None:
    """Ищет существующую карточку парфюма по названию (и бренду) для объединения объёмов."""
    norm_in_name = normalize_name(name)
    norm_in_brand = normalize_name(brand) if brand and brand.strip() != DEFAULT_BRAND else ""
    norm_in_full = normalize_name(f"{brand} {name}") if norm_in_brand else norm_in_name

    for p in products:
        p_name = normalize_name(p.get("name", ""))
        p_brand = normalize_name(p.get("brand", ""))
        p_full = normalize_name(f"{p.get('brand', '')} {p.get('name', '')}") if p.get("brand") != DEFAULT_BRAND else p_name

        if p_name == norm_in_name:
            if not norm_in_brand or p_brand == norm_in_brand or p.get("brand") == DEFAULT_BRAND:
                return p
        if p_full == norm_in_name or p_name == norm_in_full or (norm_in_brand and p_full == norm_in_full):
            return p

    return None


def fix_existing_backgrounds() -> int:
    """Переводит все локальные фото каталога в .webp (убирая фон, если включено) и обновляет цвет распыления."""
    products = load_products()
    fixed = 0
    for p in products:
        img = p.get("image") or ""
        if not img or img.startswith(("http://", "https://", "data:image/")):
            continue
        src = BASE_DIR / img
        if not src.exists():
            continue
        pid = p.get("id") or src.stem
        dest_webp = IMAGES_DIR / f"{pid}.webp"
        if process_image_to_webp(src, dest_webp, remove_bg=AUTO_REMOVE_BG):
            p["image"] = f"images/{pid}.webp"
            c_main, c_light = extract_photo_colors(p["image"])
            p["color"] = c_main
            p["colorLight"] = c_light
            if src.resolve() != dest_webp.resolve() and src.exists():
                try:
                    src.unlink()
                except OSError:
                    pass
            fixed += 1
            print(f"  ✓ Конвертировано в .webp: {p['name']} -> {p['image']} (цвет: {c_light})")
    if fixed:
        save_products(products)
    print(f"\nГотово! Обработано фото: {fixed}. Обновите сайт (F5).")
    return fixed


def add_perfume(
    name: str,
    volume_raw: str,
    base_price: float,
    photo_input: str = "",
    brand: str = DEFAULT_BRAND,
    category_override: str = "",
    description: str = "",
    is_decant_override: bool | None = None,
    use_ai: bool = True,
) -> dict:
    """
    Добавляет новый парфюм ИЛИ объединяет новый объём в уже существующую карточку этого парфюма.
    Возвращает словарь с полями: product, merged (bool), calc, variant_label, is_decant, ai_used.
    """
    ml, volume_label = parse_volume_ml(volume_raw)
    is_decant = detect_is_decant(name, volume_raw, ml, is_decant_override=is_decant_override)
    calc = calculate_price(base_price, is_decant)
    variant_label = f"{volume_label} (отливант)" if is_decant else volume_label

    products = load_products()
    existing = find_existing_product(products, name, brand)

    clean_brand = brand.strip() or DEFAULT_BRAND
    ai_used = False

    if existing is not None:
        product_id = existing["id"]
        variants = list(existing.get("variants") or [])

        updated_existing_var = False
        for v in variants:
            if v.get("label") == variant_label:
                v["price"] = calc["final_price"]
                updated_existing_var = True
                break
        if not updated_existing_var:
            variants.append({"label": variant_label, "price": calc["final_price"]})

        existing["variants"] = variants

        if clean_brand != DEFAULT_BRAND and existing.get("brand") == DEFAULT_BRAND:
            existing["brand"] = clean_brand

        if not is_decant:
            if category_override in ("women", "men", "unisex", "sets"):
                existing["category"] = category_override
            elif existing.get("category") == "decants":
                existing["category"] = "unisex"
            if existing.get("concentration") == "Отливант EDP":
                existing["concentration"] = "Eau de Parfum"
                if "в стеклянном атомайзере" in str(existing.get("description", "")):
                    existing["description"] = (
                        f"Оригинальный аромат {existing['name']} (полноразмерные флаконы и отливанты). "
                        "Проверка батч-кода перед отправкой."
                    )
        elif category_override in ("women", "men", "unisex", "sets") and existing.get("category") == "decants":
            existing["category"] = category_override

        if photo_input.strip():
            image_path = prepare_photo(photo_input, product_id)
            if image_path:
                existing["image"] = image_path
                c_main, c_light = extract_photo_colors(image_path)
                existing["color"] = c_main
                existing["colorLight"] = c_light

        if description.strip():
            existing["description"] = description.strip()

        if use_ai and AI_AUTO_ENRICH and _needs_ai_enrichment(existing):
            ai_info = fetch_perfume_ai_info(existing["name"], existing.get("brand", clean_brand))
            if ai_info:
                _apply_ai_info_to_product(
                    existing,
                    ai_info,
                    manual_brand=clean_brand,
                    category_override=category_override,
                    manual_description=description,
                )
                ai_used = True

        _sync_card_primary_display(existing)

        meta = existing.get("_meta") or {}
        meta_vars = dict(meta.get("variants") or {})
        if not meta_vars and "base_price" in meta:
            old_lbl = existing.get("volume") or variant_label
            meta_vars[old_lbl] = {
                "type": meta.get("type", "decant"),
                "base_price": meta.get("base_price"),
                "markup_percent": meta.get("markup_percent", int(calc["markup_rate"] * 100)),
                "tax_percent": meta.get("tax_percent", int(calc["tax_rate"] * 100)),
                "final_price": existing.get("price", calc["final_price"]),
            }
        meta_vars[variant_label] = {
            "type": "decant" if is_decant else "fullsize",
            "base_price": base_price,
            "markup_percent": int(calc["markup_rate"] * 100),
            "tax_percent": int(calc["tax_rate"] * 100),
            "final_price": calc["final_price"],
        }
        existing["_meta"] = {"variants": meta_vars}

        save_products(products)

        kind_ru = "ОТЛИВАНТ" if is_decant else "ПОЛНОРАЗМЕРНИК"
        print("\n" + "=" * 54)
        print(f"  ОБНОВЛЕНА КАРТОЧКА: {existing['name']}")
        print("=" * 54)
        print(f"  ID:              {product_id}")
        print(f"  Добавлен объём:  {variant_label} ({kind_ru})")
        print(f"  Цена варианта:   {calc['final_price']:,} ₽".replace(",", " "))
        print(f"  Все объёмы:      {', '.join(v['label'] for v in existing['variants'])}")
        print("=" * 54 + "\n")

        return {
            "product": existing,
            "merged": True,
            "calc": calc,
            "variant_label": variant_label,
            "is_decant": is_decant,
            "ai_used": ai_used,
        }

    existing_ids = {p.get("id") for p in products}
    base_slug = slugify(name)
    product_id = base_slug
    counter = 2
    while product_id in existing_ids:
        product_id = f"{base_slug}-{counter}"
        counter += 1

    image_path = prepare_photo(photo_input, product_id)
    color_main, color_light = extract_photo_colors(image_path)

    if is_decant:
        category = category_override if category_override in ("women", "men", "unisex", "sets") else "decants"
        concentration = "Отливант EDP"
        default_desc = f"Оригинальный аромат {name} в стеклянном атомайзере {volume_label} с мелкодисперсным распылителем."
    else:
        category = category_override if category_override in ("women", "men", "unisex", "sets") else "unisex"
        concentration = "Eau de Parfum"
        default_desc = f"Оригинальный полноразмерный флакон {name} ({volume_label}). Проверка батч-кода перед отправкой."

    new_product = {
        "id": product_id,
        "brand": clean_brand,
        "name": name.strip(),
        "category": category,
        "volume": volume_label,
        "price": calc["final_price"],
        "stock": "ok",
        "stockText": "В наличии",
        "image": image_path,
        "color": color_main,
        "colorLight": color_light,
        "concentration": concentration,
        "longevity": "8–12 часов",
        "sillage": "Шлейфовый",
        "mood": ["daily", "evening"],
        "description": description.strip() or default_desc,
        "notes": {
            "top": PLACEHOLDER_TOP_NOTE,
            "heart": "Оригинальная композиция",
            "base": "Стойкий шлейф",
        },
        "variants": [
            {"label": variant_label, "price": calc["final_price"]}
        ],
        "_meta": {
            "variants": {
                variant_label: {
                    "type": "decant" if is_decant else "fullsize",
                    "base_price": base_price,
                    "markup_percent": int(calc["markup_rate"] * 100),
                    "tax_percent": int(calc["tax_rate"] * 100),
                    "final_price": calc["final_price"],
                }
            }
        },
    }

    if use_ai and AI_AUTO_ENRICH:
        ai_info = fetch_perfume_ai_info(new_product["name"], clean_brand)
        if ai_info:
            _apply_ai_info_to_product(
                new_product,
                ai_info,
                manual_brand=clean_brand,
                category_override=category_override,
                manual_description=description,
            )
            ai_used = True

    products.insert(0, new_product)
    save_products(products)

    kind_ru = "ОТЛИВАНТ" if is_decant else "ПОЛНОРАЗМЕРНИК"
    print("\n" + "=" * 54)
    print(f"  ТОВАР ДОБАВЛЕН НА САЙТ: {new_product['name']}")
    print("=" * 54)
    print(f"  ID:              {product_id}")
    print(f"  Бренд:           {new_product['brand']}")
    print(f"  Объём:           {variant_label}")
    print(f"  Тип:             {kind_ru} (категория: {new_product['category']})")
    print(f"  Закупочная цена: {base_price:,.2f} ₽")
    print(f"  Наценка ({int(calc['markup_rate'] * 100)}%):   +{calc['markup_amount']:,.2f} ₽")
    print(f"  Налог ({int(calc['tax_rate'] * 100)}%):     +{calc['tax_amount']:,.2f} ₽")
    print(f"  ИТОГОВАЯ ЦЕНА:   {calc['final_price']:,} ₽".replace(",", " "))
    print(f"  Фото:            {image_path or 'нет (используется SVG-флакон)'}")
    print(f"  ИИ-ноты:         {'да' if ai_used else 'нет (заглушка)'}")
    print("=" * 54 + "\n")

    return {
        "product": new_product,
        "merged": False,
        "calc": calc,
        "variant_label": variant_label,
        "is_decant": is_decant,
        "ai_used": ai_used,
    }


def interactive_loop() -> None:
    print("\n=== MORENO PARFUM — Загрузчик товаров на сайт ===")
    while True:
        print("\nВыберите действие:")
        print("  1 — Добавить парфюм / новый объём")
        print("  2 — Показать все товары на сайте")
        print("  3 — Удалить товар по ID")
        print("  4 — Перевести все фото в .webp и убрать фон")
        print("  5 — Заполнить ноты и описания через ИИ (Gemini)")
        print("  6 — Проверить ключ Gemini API")
        print("  0 — Выход")
        choice = input("\nВаш выбор: ").strip()

        if choice == "1":
            name = input("Название парфюма (например, Dior Sauvage): ").strip()
            if not name:
                print("Название не может быть пустым.")
                continue

            brand = input(f"Бренд (Enter = {DEFAULT_BRAND}): ").strip() or DEFAULT_BRAND
            volume_raw = input("Объём (например, 10 мл или 100 мл): ").strip()

            try:
                parse_volume_ml(volume_raw)
            except ValueError as err:
                print(f"Ошибка: {err}")
                continue

            type_in = input("Это отливант? [д=да / н=нет, полноразмер / Enter=авто]: ").strip().lower()
            if type_in in ("д", "да", "y", "yes", "1", "отливант"):
                is_decant_override = True
            elif type_in in ("н", "нет", "n", "no", "0", "полноразмер", "флакон"):
                is_decant_override = False
            else:
                is_decant_override = None

            price_raw = input("Закупочная цена в ₽ (например, 4500): ").strip().replace(" ", "").replace(",", ".")
            try:
                base_price = float(price_raw)
                if base_price <= 0:
                    raise ValueError
            except ValueError:
                print("Ошибка: введите корректное положительное число для цены.")
                continue

            photo_input = input("Фото (перетащите файл сюда или вставьте URL, Enter = без фото): ").strip()

            cat_in = input("Категория [1=Унисекс, 2=Женщинам, 3=Мужчинам, Enter=авто]: ").strip()
            category_override = {"1": "unisex", "2": "women", "3": "men"}.get(cat_in, "")

            add_perfume(
                name=name,
                volume_raw=volume_raw,
                base_price=base_price,
                photo_input=photo_input,
                brand=brand,
                category_override=category_override,
                is_decant_override=is_decant_override,
            )

        elif choice == "2":
            products = load_products()
            print(f"\nВсего товаров на сайте: {len(products)}")
            for idx, p in enumerate(products, 1):
                img_mark = "📷" if p.get("image") else "🎨"
                vars_str = ", ".join(f"{v['label']}={v['price']}₽" for v in p.get("variants", []))
                print(f"  {idx:2d}. [{p.get('id')}] {p.get('brand')} — {p.get('name')} | {vars_str} | {p.get('category')} {img_mark}")

        elif choice == "3":
            del_id = input("Введите ID товара для удаления: ").strip()
            products = load_products()
            new_list = [p for p in products if p.get("id") != del_id]
            if len(new_list) == len(products):
                print(f"Товар с ID '{del_id}' не найден.")
            else:
                save_products(new_list)
                print(f"Товар '{del_id}' удалён из каталога.")

        elif choice == "4":
            fix_existing_backgrounds()

        elif choice == "5":
            enrich_existing_products()

        elif choice == "6":
            ok, msg = test_gemini_connection()
            print(("\n✅ " if ok else "\n❌ ") + msg)

        elif choice == "0":
            print("Готово! Обновите страницу сайта (F5), чтобы увидеть изменения.")
            break
        else:
            print("Неизвестная команда.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Загрузчик парфюма для сайта MORENO PARFUM")
    parser.add_argument("--name", help="Название парфюма")
    parser.add_argument("--brand", default=DEFAULT_BRAND, help="Бренд")
    parser.add_argument("--volume", help="Объём (например, '10 мл' или '100')")
    parser.add_argument("--price", type=float, help="Закупочная цена в рублях")
    parser.add_argument("--photo", default="", help="Путь к фото или URL")
    parser.add_argument("--type", choices=["decant", "fullsize", "auto"], default="auto", help="Тип: decant или fullsize")
    parser.add_argument("--category", default="", choices=["", "women", "men", "unisex", "sets"], help="Категория")
    parser.add_argument("--desc", default="", help="Описание аромата")
    parser.add_argument("--no-ai", action="store_true", help="Не запрашивать ноты через Gemini API")
    parser.add_argument("--fix-bg", action="store_true", help="Перевести все фото в .webp и убрать фон")
    parser.add_argument("--fill-ai", action="store_true", help="Заполнить ноты и описания через ИИ у всех товаров")
    parser.add_argument("--test-ai", action="store_true", help="Проверить подключение к Gemini API")

    args = parser.parse_args()

    if args.test_ai:
        ok, msg = test_gemini_connection()
        print(("✅ " if ok else "❌ ") + msg)
    elif args.fill_ai:
        enrich_existing_products()
    elif args.fix_bg:
        fix_existing_backgrounds()
    elif args.name and args.volume and args.price is not None:
        is_dec = True if args.type == "decant" else (False if args.type == "fullsize" else None)
        add_perfume(
            name=args.name,
            volume_raw=args.volume,
            base_price=args.price,
            photo_input=args.photo,
            brand=args.brand,
            category_override=args.category,
            description=args.desc,
            is_decant_override=is_dec,
            use_ai=not args.no_ai,
        )
    else:
        interactive_loop()


if __name__ == "__main__":
    main()
