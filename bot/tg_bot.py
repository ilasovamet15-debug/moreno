#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram-бот для загрузки товаров на сайт MORENO PARFUM.
- Поддерживает секционный формат ("отливант" / "полноразмер", ниже "объём - цена").
- При добавлении нового парфюма автоматически запрашивает через Gemini API пирамиду нот,
  описание, стойкость, шлейф и теги для Сомелье.
- Команды: /list, /del, /delvar, /fixbg, /fillai, /testai, /id.
"""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
import telebot

import add_perfume as ap

# ==============================================================================
# НАСТРОЙКИ БОТА
# ==============================================================================
import os
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Укажите ваш цифровой Telegram ID (например: [123456789]), чтобы только вы управляли сайтом.
ADMIN_IDS: list[int] = [5264949549]

bot = telebot.TeleBot(BOT_TOKEN)

DECANT_HEADERS = {
    "отливант", "отливанты", "отлив", "отл",
    "атомайзер", "атомайзеры", "пробник", "пробники",
    "decant", "decants", "sample", "samples", "да", "отливант да",
}
FULLSIZE_HEADERS = {
    "полноразмер", "полноразмеры", "полноразмерник", "полноразмерники",
    "полноразмерный", "полноразмерные", "полн",
    "флакон", "флаконы", "фл", "полный", "полные",
    "full", "fullsize", "full-size", "нет", "не отливант",
}
CATEGORY_MAP = {
    "women": "women", "жен": "women", "женский": "women", "женщинам": "women", "ж": "women",
    "men": "men", "муж": "men", "мужской": "men", "мужчинам": "men", "м": "men",
    "unisex": "unisex", "унисекс": "unisex", "у": "unisex",
    "sets": "sets", "набор": "sets", "наборы": "sets",
}

VOL_UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:мл|ml)\b", re.IGNORECASE)


def esc(text: object) -> str:
    """Безопасное экранирование текста для Telegram parse_mode='HTML'."""
    return html_lib.escape(str(text if text is not None else ""), quote=False)


def is_admin(message) -> bool:
    if not ADMIN_IDS:
        return True
    user = getattr(message, "from_user", None)
    return bool(user and user.id in ADMIN_IDS)


def _normalize_header(line: str) -> str:
    return re.sub(r"^[\s\-–—•*:.,]+|[\s\-–—•*:.,]+$", "", line.strip().lower())


def _parse_section_header(line: str) -> bool | None:
    cleaned = _normalize_header(line)
    if not cleaned:
        return None
    if cleaned in DECANT_HEADERS:
        return True
    if cleaned in FULLSIZE_HEADERS:
        return False
    return None


def _extract_inline_type(text: str) -> bool | None:
    low = text.strip().lower()
    if not low:
        return None
    if _normalize_header(low) in DECANT_HEADERS:
        return True
    if _normalize_header(low) in FULLSIZE_HEADERS:
        return False
    if re.search(r"(?:не\s*отливант|полноразмер\w*|\bполн\b|флакон\w*|\bфл\b|full[\s-]?size|\bfull\b)", low):
        return False
    if re.search(r"(?:отливант\w*|отлив\b|\bотл\b|атомайзер\w*|пробник\w*|decant\w*|sample\w*)", low):
        return True
    return None


def _parse_variant_line(line: str) -> tuple[str, float, bool | None] | None:
    m_vol = VOL_UNIT_RE.search(line)
    if not m_vol:
        return None

    vol_num = m_vol.group(1).replace(",", ".")
    volume_raw = f"{vol_num} мл"

    rest = (line[:m_vol.start()] + " " + line[m_vol.end():]).strip()
    inline_type = _extract_inline_type(rest)

    cleaned = re.sub(
        r"(?:не\s*отливант|полноразмер\w*|\bполн\b|флакон\w*|\bфл\b|full[\s-]?size|\bfull\b|"
        r"отливант\w*|отлив\b|\bотл\b|атомайзер\w*|пробник\w*|decant\w*|sample\w*|"
        r"руб\.?|р\.?|₽|\(|\))",
        " ",
        rest,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[\-–—:=]+", " ", cleaned).strip()

    m_price = re.search(r"\d+(?:\s+\d{3})*(?:[.,]\d+)?", cleaned)
    if not m_price:
        return None

    price_str = m_price.group(0).replace(" ", "").replace(",", ".")
    base_price = float(price_str)
    if base_price <= 0:
        return None

    return volume_raw, base_price, inline_type


def parse_message_payload(text: str) -> dict:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(
            "Слишком короткое сообщение. Пример:\n"
            "Sauvage\n"
            "отливант\n"
            "10 мл - 1100\n"
            "20 мл - 2200\n"
            "полноразмер\n"
            "60 мл - 12000\n"
            "100 мл - 14000\n"
            "Dior\n"
            "муж"
        )

    name: str | None = None
    brand = ap.DEFAULT_BRAND
    category = ""
    current_section: bool | None = None
    variants: list[tuple[str, float, bool]] = []
    other_lines: list[str] = []
    untyped_lines: list[str] = []

    for line in lines:
        sec = _parse_section_header(line)
        if sec is not None:
            current_section = sec
            continue

        low_clean = _normalize_header(line)
        if low_clean in CATEGORY_MAP:
            category = CATEGORY_MAP[low_clean]
            continue

        parsed_var = _parse_variant_line(line)
        if parsed_var is not None:
            vol_raw, base_price, inline_type = parsed_var
            resolved_type = inline_type if inline_type is not None else current_section
            if resolved_type is None:
                untyped_lines.append(line)
            else:
                variants.append((vol_raw, base_price, resolved_type))
            continue

        if name is None:
            name = line
        else:
            other_lines.append(line)

    if not name:
        raise ValueError("Не указано название парфюма (например, Sauvage).")

    if untyped_lines:
        bad = "\n".join(f"• {x}" for x in untyped_lines)
        raise ValueError(
            "Не указан тип (отливант или полноразмер) перед строками:\n"
            f"{bad}\n\n"
            "Напишите сначала строку «отливант» или «полноразмер», а ниже объёмы и цены."
        )

    if not variants:
        raise ValueError("Не найдено ни одной строки формата «объём - цена».")

    if other_lines:
        brand = other_lines[0]

    return {
        "name": name,
        "brand": brand,
        "category": category,
        "variants": variants,
    }


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    if not is_admin(message):
        bot.reply_to(message, "⛔ У вас нет доступа к этому боту.")
        return

    ai_status = "✅ подключён" if ap.has_gemini_key() else "⚠️ ключ не вставлен в add_perfume.py"
    bot.reply_to(
        message,
        "✨ <b>MORENO PARFUM — Загрузчик товаров</b>\n"
        f"🤖 ИИ (Gemini): {ai_status}\n\n"
        "<b>Отправьте фото парфюма с подписью:</b>\n\n"
        "<code>Sauvage\n"
        "отливант\n"
        "10 мл - 1100\n"
        "20 мл - 2200\n"
        "полноразмер\n"
        "60 мл - 12000\n"
        "100 мл - 14000\n"
        "Dior\n"
        "муж</code>\n\n"
        "• ИИ сам найдёт в сети пирамиду нот, описание, стойкость, шлейф и теги для Сомелье.\n\n"
        "<b>Команды:</b>\n"
        "/list — список товаров\n"
        "/fillai — заполнить ноты через ИИ у всех старых товаров\n"
        "/testai — проверить работу ключа Gemini API\n"
        "/fixbg — перевести все фото в .webp и убрать фон\n"
        "/del <code>id</code> — удалить карточку\n"
        "/delvar <code>id</code> <code>10 мл</code> — удалить один объём\n"
        "/id — узнать ваш Telegram ID",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["id"])
def cmd_id(message):
    bot.reply_to(message, f"Ваш Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@bot.message_handler(commands=["testai"])
def cmd_testai(message):
    if not is_admin(message):
        return
    bot.reply_to(message, "⏳ Проверяю Gemini API...")
    ok, msg = ap.test_gemini_connection()
    prefix = "✅ " if ok else "❌ "
    bot.send_message(message.chat.id, prefix + esc(msg), parse_mode="HTML")


@bot.message_handler(commands=["fillai"])
def cmd_fillai(message):
    if not is_admin(message):
        return
    if not ap.has_gemini_key():
        bot.reply_to(message, "❌ Сначала вставьте ключ <code>GEMINI_API_KEY</code> в файл <code>add_perfume.py</code>.", parse_mode="HTML")
        return
    bot.reply_to(message, "⏳ ИИ заполняет ноты и описания для товаров без пирамиды...")
    with ap.CATALOG_LOCK:
        updated, total = ap.enrich_existing_products(force=False)
    bot.send_message(
        message.chat.id,
        f"✅ Готово! ИИ обновил <b>{updated}</b> из <b>{total}</b> товаров. Обновите сайт (F5).",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["fixbg"])
def cmd_fixbg(message):
    if not is_admin(message):
        return
    with ap.CATALOG_LOCK:
        count = ap.fix_existing_backgrounds()
    bot.reply_to(message, f"✅ Обработано фото: <b>{count}</b> (.webp без фона). Обновите сайт (F5).", parse_mode="HTML")


@bot.message_handler(commands=["list"])
def cmd_list(message):
    if not is_admin(message):
        return

    products = ap.load_products()
    if not products:
        bot.reply_to(message, "Каталог пуст.")
        return

    lines = [f"<b>Товары на сайте ({len(products)} шт.):</b>\n"]
    for i, p in enumerate(products, 1):
        img = "📷" if p.get("image") else "🎨"
        vars_list = ", ".join(f"{esc(v['label'])} ({v['price']} ₽)" for v in p.get("variants", []))
        lines.append(
            f"{i}. {img} <b>{esc(p.get('name'))}</b> [{esc(p.get('brand'))}]\n"
            f"   Объёмы: {vars_list}\n"
            f"   ID: <code>{esc(p.get('id'))}</code>"
        )

    text = "\n".join(lines)
    for chunk_start in range(0, len(text), 3800):
        bot.send_message(message.chat.id, text[chunk_start:chunk_start + 3800], parse_mode="HTML")


@bot.message_handler(commands=["del"])
def cmd_del(message):
    if not is_admin(message):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Укажите ID товара: <code>/del sauvage</code>", parse_mode="HTML")
        return

    del_id = parts[1].strip()
    with ap.CATALOG_LOCK:
        products = ap.load_products()
        new_list = [p for p in products if p.get("id") != del_id]
        if len(new_list) == len(products):
            bot.reply_to(message, f"❌ Товар с ID <code>{esc(del_id)}</code> не найден.", parse_mode="HTML")
        else:
            ap.save_products(new_list)
            bot.reply_to(message, f"🗑 Карточка <code>{esc(del_id)}</code> удалена с сайта.", parse_mode="HTML")


@bot.message_handler(commands=["delvar"])
def cmd_delvar(message):
    if not is_admin(message):
        return

    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(
            message,
            "Формат: <code>/delvar id_товара объём</code>\nПример: <code>/delvar sauvage 10 мл</code>",
            parse_mode="HTML",
        )
        return

    prod_id, vol_query = parts[1].strip(), parts[2].strip().lower()
    with ap.CATALOG_LOCK:
        products = ap.load_products()
        target = next((p for p in products if p.get("id") == prod_id), None)
        if not target:
            bot.reply_to(message, f"❌ Товар <code>{esc(prod_id)}</code> не найден.", parse_mode="HTML")
            return

        variants = target.get("variants") or []
        new_variants = [v for v in variants if vol_query not in v.get("label", "").lower()]
        if len(new_variants) == len(variants):
            bot.reply_to(message, f"❌ Объём «{esc(parts[2])}» не найден в карточке {esc(target['name'])}.", parse_mode="HTML")
            return

        if not new_variants:
            products = [p for p in products if p.get("id") != prod_id]
            ap.save_products(products)
            bot.reply_to(message, f"🗑 Это был последний объём — карточка <code>{esc(prod_id)}</code> удалена.", parse_mode="HTML")
            return

        target["variants"] = new_variants
        ap._sync_card_primary_display(target)
        ap.save_products(products)
    vars_str = ", ".join(f"{esc(v['label'])} — {v['price']} ₽" for v in target["variants"])
    bot.reply_to(
        message,
        f"✂️ Объём удалён из <b>{esc(target['name'])}</b>.\nОставшиеся объёмы: {vars_str}",
        parse_mode="HTML",
    )


def handle_add_product(message, text: str, temp_photo_path: str = ""):
    results = []
    was_existing_card = False
    ai_used_any = False

    try:
        payload = parse_message_payload(text)
        for idx, (volume_raw, base_price, is_decant) in enumerate(payload["variants"]):
            res = ap.add_perfume(
                name=payload["name"],
                volume_raw=volume_raw,
                base_price=base_price,
                photo_input=temp_photo_path if idx == 0 else "",
                brand=payload["brand"],
                category_override=payload["category"],
                is_decant_override=is_decant,
                use_ai=(idx == 0),
            )
            if idx == 0:
                was_existing_card = res["merged"]
            if res.get("ai_used"):
                ai_used_any = True
            results.append(res)
    except Exception as err:
        bot.reply_to(message, f"❌ Ошибка:\n{esc(err)}", parse_mode="HTML")
        return
    finally:
        if temp_photo_path and Path(temp_photo_path).exists():
            try:
                Path(temp_photo_path).unlink()
            except OSError:
                pass

    product = results[-1]["product"]
    header = "🔄 <b>Карточка обновлена!</b>" if was_existing_card else "✅ <b>Новая карточка добавлена на сайт!</b>"

    added_lines = []
    for r in results:
        c = r["calc"]
        kind_ru = "отливант" if r["is_decant"] else "полноразмер"
        base_str = f"{c['base_price']:,.0f}".replace(",", " ")
        final_str = f"{c['final_price']:,}".replace(",", " ")
        added_lines.append(
            f"   • <b>{esc(r['variant_label'])}</b> ({kind_ru}): "
            f"{base_str} ₽ → +{int(c['markup_rate'] * 100)}% и +9% = <b>{final_str} ₽</b>"
        )

    all_vars_lines = "\n".join(
        f"   • {esc(v['label'])} — <b>{v['price']:,} ₽</b>".replace(",", " ")
        for v in product.get("variants", [])
    )

    notes = product.get("notes") or {}
    ai_block = ""
    if ai_used_any:
        ai_block = (
            f"\n🤖 <b>ИИ определил пирамиду:</b>\n"
            f"   • Верх: {esc(notes.get('top', '—'))}\n"
            f"   • Сердце: {esc(notes.get('heart', '—'))}\n"
            f"   • База: {esc(notes.get('base', '—'))}\n"
        )

    bot.reply_to(
        message,
        f"{header}\n\n"
        f"• Парфюм: <b>{esc(product['name'])}</b> ({esc(product['brand'])})\n"
        f"• Категория: {esc(product['category'])}\n"
        f"{ai_block}\n"
        f"🧮 <b>Расчёт добавленных объёмов:</b>\n" + "\n".join(added_lines) + "\n\n"
        f"📦 <b>Все объёмы в карточке на сайте:</b>\n{all_vars_lines}\n\n"
        f"ID: <code>{esc(product['id'])}</code>",
        parse_mode="HTML",
    )


@bot.message_handler(content_types=["photo"])
def on_photo(message):
    if not is_admin(message):
        return

    if not message.caption:
        bot.reply_to(
            message,
            "Добавьте подпись к фото:\n\n"
            "<code>Sauvage\n"
            "отливант\n"
            "10 мл - 1100\n"
            "20 мл - 2200\n"
            "полноразмер\n"
            "60 мл - 12000\n"
            "100 мл - 14000\n"
            "Dior</code>",
            parse_mode="HTML",
        )
        return

    file_info = bot.get_file(message.photo[-1].file_id)
    downloaded = bot.download_file(file_info.file_path)

    ext = Path(file_info.file_path).suffix or ".jpg"
    temp_path = ap.BASE_DIR / f"_tmp_{message.message_id}{ext}"
    temp_path.write_bytes(downloaded)

    handle_add_product(message, message.caption, str(temp_path))


@bot.message_handler(content_types=["text"])
def on_text(message):
    if not is_admin(message):
        return

    if message.text.startswith("/"):
        return

    handle_add_product(message, message.text, "")


if __name__ == "__main__":
    if not BOT_TOKEN:
        raise RuntimeError("Укажите BOT_TOKEN в переменных окружения (BOT_TOKEN).")
    print("Бот MORENO PARFUM запущен! Нажмите Ctrl+C для остановки.")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
