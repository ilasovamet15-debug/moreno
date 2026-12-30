#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram-бот для загрузки и управления товарами MORENO PARFUM.
- Чтение ключей из .env (BOT_TOKEN, GEMINI_API_KEY, GEMINI_PROXY).
- Автоопределение отливант/полноразмер (ddgs + Gemini с контекстом соседних позиций).
- Поддержка тестеров по явной подписи (строка «100 мл тестер - 8500» или заголовок «Тестеры»).
- Расширенное меню /edit: тип объёма (Отливант / Полноразмер / Тестер), наличие, категория.
- Ручная смена цены: /price <id> <объём> <цена>.
"""

from __future__ import annotations

import html as html_lib
import os
import re
from pathlib import Path
import telebot
from telebot import types

import add_perfume as ap

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS: list[int] = [5264949549]

bot = telebot.TeleBot(BOT_TOKEN)

DECANT_HEADERS = {
    "отливант", "отливанты", "отлив", "отл",
    "атомайзер", "атомайзеры", "пробник", "пробники",
    "decant", "decants", "sample", "samples", "да", "отливант да",
}
TESTER_HEADERS = {
    "тестер", "тестеры", "тест", "tester", "testers",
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
CATEGORY_RU = {"men": "Мужской", "women": "Женский", "unisex": "Унисекс", "sets": "Набор", "decants": "Отливанты"}
VOL_UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:мл|ml)\b", re.IGNORECASE)


def esc(text: object) -> str:
    return html_lib.escape(str(text if text is not None else ""), quote=False)


def fmt_rub(val: float | int) -> str:
    return f"{int(round(val)):,}".replace(",", " ")


def is_admin(obj) -> bool:
    if not ADMIN_IDS:
        return True
    user = getattr(obj, "from_user", None)
    return bool(user and user.id in ADMIN_IDS)


def _normalize_header(line: str) -> str:
    return re.sub(r"^[\s\-–—•\*:.,]+|[\s\-–—•\*:.,]+$", "", line.strip().lower())


def _parse_section_header(line: str) -> str | None:
    cleaned = _normalize_header(line)
    if cleaned in TESTER_HEADERS:
        return "tester"
    if cleaned in DECANT_HEADERS:
        return "decant"
    if cleaned in FULLSIZE_HEADERS:
        return "fullsize"
    return None


def _extract_inline_type(text: str) -> str | None:
    low = text.strip().lower()
    if not low:
        return None
    norm = _normalize_header(low)
    if norm in TESTER_HEADERS:
        return "tester"
    if norm in DECANT_HEADERS:
        return "decant"
    if norm in FULLSIZE_HEADERS:
        return "fullsize"
    if re.search(r"(?:тестер\w*|\bтест\b|tester\w*)", low):
        return "tester"
    if re.search(r"(?:не\s*отливант|полноразмер\w*|\bполн\b|флакон\w*|\bфл\b|full[\s-]?size|\bfull\b)", low):
        return "fullsize"
    if re.search(r"(?:отливант\w*|отлив\b|\bотл\b|атомайзер\w*|пробник\w*|decant\w*|sample\w*)", low):
        return "decant"
    return None


def _parse_variant_line(line: str) -> tuple[str, float, str | None] | None:
    m_vol = VOL_UNIT_RE.search(line)
    if not m_vol:
        return None
    volume_raw = f"{m_vol.group(1).replace(',', '.')} мл"
    rest = (line[:m_vol.start()] + " " + line[m_vol.end():]).strip()
    inline_type = _extract_inline_type(rest)
    cleaned = re.sub(
        r"(?:тестер\w*|\bтест\b|tester\w*|"
        r"не\s*отливант|полноразмер\w*|\bполн\b|флакон\w*|\bфл\b|full[\s-]?size|\bfull\b|"
        r"отливант\w*|отлив\b|\bотл\b|атомайзер\w*|пробник\w*|decant\w*|sample\w*|руб\.?|р\.?|₽|\(|\))",
        " ", rest, flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[\-–—:=]+", " ", cleaned).strip()
    m_price = re.search(r"\d+(?:\s+\d{3})*(?:[.,]\d+)?", cleaned)
    if not m_price:
        return None
    base_price = float(m_price.group(0).replace(" ", "").replace(",", "."))
    return (volume_raw, base_price, inline_type) if base_price > 0 else None


def parse_message_payload(text: str) -> dict:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(
            "Слишком короткое сообщение. Пример:\n"
            "Sauvage\n10 мл - 1100\n100 мл тестер - 9500\n100 мл - 14000\nDior\nмуж"
        )
    name: str | None = None
    brand = ap.DEFAULT_BRAND
    category = ""
    current_section: str | None = None
    variants: list[tuple[str, float, str | None]] = []
    other_lines: list[str] = []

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
            variants.append((vol_raw, base_price, inline_type if inline_type is not None else current_section))
            continue
        if name is None:
            name = line
        else:
            other_lines.append(line)

    if not name:
        raise ValueError("Не указано название парфюма.")
    if not variants:
        raise ValueError("Не найдено ни одной строки формата «объём - цена».")
    if other_lines:
        brand = other_lines[0]
    return {"name": name, "brand": brand, "category": category, "variants": variants}


def _build_edit_keyboard(product: dict) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=3)
    p_hash = ap.product_id_hash(product.get("id", ""))
    for idx, v in enumerate(product.get("variants") or []):
        cur_type = ap._variant_type(v)
        next_type = ap._next_available_variant_type(product, idx)
        vol = ap._clean_volume_from_label(v.get("label", ""))
        cur_title = ap.VARIANT_TYPE_TITLE.get(cur_type, cur_type)
        if next_type:
            next_title = ap.VARIANT_TYPE_TITLE.get(next_type, next_type)
            btn_text = f"🔄 {vol}: {cur_title} → {next_title}"
            kb.row(types.InlineKeyboardButton(text=btn_text, callback_data=f"tv:{p_hash}:{idx}"))

    cur_stock = product.get("stock", "ok")
    stock_label = ap.STOCK_STATES.get(cur_stock, "В наличии")
    kb.row(types.InlineKeyboardButton(text=f"📍 Наличие: {stock_label} (сменить)", callback_data=f"st:{p_hash}"))
    kb.row(
        types.InlineKeyboardButton(text="Муж" + (" ✓" if product.get("category") == "men" else ""), callback_data=f"ct:{p_hash}:men"),
        types.InlineKeyboardButton(text="Жен" + (" ✓" if product.get("category") == "women" else ""), callback_data=f"ct:{p_hash}:women"),
        types.InlineKeyboardButton(text="Унисекс" + (" ✓" if product.get("category") == "unisex" else ""), callback_data=f"ct:{p_hash}:unisex"),
    )
    return kb


def _format_card_edit_text(product: dict, note: str = "") -> str:
    all_vars = "\n".join(f" • {esc(v['label'])} — <b>{fmt_rub(v['price'])} ₽</b>" for v in product.get("variants", []))
    cat_ru = CATEGORY_RU.get(product.get("category", ""), product.get("category", ""))
    stock_ru = product.get("stockText") or ap.STOCK_STATES.get(product.get("stock", "ok"), "В наличии")
    note_block = f"{note}\n\n" if note else ""
    return (
        f"{note_block}"
        f"📦 <b>{esc(product.get('name'))}</b> ({esc(product.get('brand'))})\n"
        f"• Категория: {esc(cat_ru)} | Статус: <b>{esc(stock_ru)}</b>\n"
        f"• Объёмы на сайте:\n{all_vars}\n\n"
        f"ID: <code>{esc(product.get('id'))}</code>\n"
        f"<i>Кнопки ниже меняют тип объёма, наличие и категорию. Цена вручную:</i> <code>/price {esc(product.get('id'))} 100 16500</code>"
    )


def _publish_status_line(ok: bool, msg: str) -> str:
    return f"🚀 {esc(msg)}" if ok else f"⚠️ <b>Сбой публикации:</b> {esc(msg)}"


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    if not is_admin(message):
        bot.reply_to(message, "⛔ У вас нет доступа.")
        return
    ai_status = "✅ подключён" if ap.has_gemini_key() else "⚠️ ключ не задан"
    bot.reply_to(
        message,
        "✨ <b>MORENO PARFUM — Загрузчик</b>\n"
        f"🤖 Gemini: {ai_status}\n"
        f"💰 Округление вверх: отливанты/тестеры до <b>{ap.ROUND_TO_DECANT} ₽</b> (наценка 5%), полноразмеры до <b>{ap.ROUND_TO_FULLSIZE} ₽</b> (8%)\n"
        "🧪 Тестеры подписывайте: <code>100 мл тестер - 9500</code> или строкой <code>Тестеры</code> выше.\n\n"
        "<b>Команды:</b>\n"
        "/list — список товаров\n"
        "/edit <code>id</code> — тип объёма, наличие, категория\n"
        "/price <code>id</code> <code>100</code> <code>16500</code> — цена вручную\n"
        "/recalc — пересчитать все цены с бэкапом\n"
        "/fillai — заполнить ноты через ИИ\n"
        "/testai — проверить Gemini API\n"
        "/fixbg — фото в .webp без фона\n"
        "/del <code>id</code> — удалить карточку\n"
        "/delvar <code>id</code> <code>100 тестер</code> — удалить объём\n"
        "/id — ваш Telegram ID",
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
    bot.send_message(message.chat.id, ("✅ " if ok else "❌ ") + esc(msg), parse_mode="HTML")


@bot.message_handler(commands=["recalc"])
def cmd_recalc(message):
    if not is_admin(message):
        return
    bot.reply_to(message, "⏳ Создаю бэкап и пересчитываю цены...")
    cards, variants, pub_ok, pub_msg = ap.recalculate_all_prices(auto_publish=True)
    if variants == 0:
        bot.send_message(message.chat.id, "✅ Все цены уже актуальны.")
    else:
        bot.send_message(
            message.chat.id,
            f"✅ Пересчитано карточек: <b>{cards}</b> (объёмов: <b>{variants}</b>).\n{_publish_status_line(pub_ok, pub_msg)}",
            parse_mode="HTML",
        )


@bot.message_handler(commands=["price"])
def cmd_price(message):
    if not is_admin(message):
        return
    parts = message.text.split()
    if len(parts) < 4:
        bot.reply_to(
            message,
            "Формат: <code>/price id объём цена</code>\n"
            "Пример: <code>/price sauvage 100 16500</code> или <code>/price sauvage 100 тестер 9500</code>",
            parse_mode="HTML",
        )
        return
    try:
        prod_id = parts[1].strip()
        vol_q = " ".join(parts[2:-1]).strip()
        new_p = int(round(float(parts[-1].replace(",", "."))))
        res = ap.set_variant_price_manual(prod_id, vol_q, new_p, auto_publish=True)
    except Exception as err:
        bot.reply_to(message, f"❌ {esc(err)}", parse_mode="HTML")
        return
    bot.reply_to(
        message,
        f"✅ <b>{esc(res['product']['name'])}</b> ({esc(res['label'])}): "
        f"{fmt_rub(res['old_price'])} ₽ → <b>{fmt_rub(res['new_price'])} ₽</b>\n"
        f"{_publish_status_line(res['publish_ok'], res['publish_msg'])}",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["edit"])
def cmd_edit(message):
    if not is_admin(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Укажите ID: <code>/edit sauvage</code>", parse_mode="HTML")
        return
    prod_id = parts[1].strip()
    target = next((p for p in ap.load_products() if p.get("id") == prod_id), None)
    if not target:
        bot.reply_to(message, f"❌ Товар <code>{esc(prod_id)}</code> не найден.", parse_mode="HTML")
        return
    bot.reply_to(message, _format_card_edit_text(target, "✏️ <b>Редактирование карточки</b>"), parse_mode="HTML", reply_markup=_build_edit_keyboard(target))


@bot.message_handler(commands=["fillai"])
def cmd_fillai(message):
    if not is_admin(message):
        return
    if not ap.has_gemini_key():
        bot.reply_to(message, "❌ Ключ <code>GEMINI_API_KEY</code> не задан.", parse_mode="HTML")
        return
    bot.reply_to(message, "⏳ ИИ заполняет ноты и описания...")
    updated, total = ap.enrich_existing_products(force=False)
    err_note = f"\n⚠️ Ошибка ИИ: {esc(ap.LAST_AI_ERROR)}" if ap.LAST_AI_ERROR else ""
    bot.send_message(message.chat.id, f"✅ Обновлено: <b>{updated}</b> из <b>{total}</b>.{err_note}", parse_mode="HTML")


@bot.message_handler(commands=["fixbg"])
def cmd_fixbg(message):
    if not is_admin(message):
        return
    count = ap.fix_existing_backgrounds()
    bot.reply_to(message, f"✅ Обработано фото: <b>{count}</b> (.webp без фона).", parse_mode="HTML")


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
        st = {"low": "⚠️", "out": "⛔"}.get(p.get("stock"), "✅")
        vars_list = ", ".join(f"{esc(v['label'])} ({fmt_rub(v['price'])} ₽)" for v in p.get("variants", []))
        lines.append(f"{i}. {img}{st} <b>{esc(p.get('name'))}</b> [{esc(p.get('brand'))}]\n   {vars_list}\n   <code>/edit {esc(p.get('id'))}</code>")
    text = "\n".join(lines)
    for start in range(0, len(text), 3800):
        bot.send_message(message.chat.id, text[start:start + 3800], parse_mode="HTML")


@bot.message_handler(commands=["del"])
def cmd_del(message):
    if not is_admin(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Укажите ID: <code>/del sauvage</code>", parse_mode="HTML")
        return
    del_id = parts[1].strip()
    with ap.CATALOG_LOCK:
        ap.backup_products_json("del")
        products = ap.load_products()
        new_list = [p for p in products if p.get("id") != del_id]
        if len(new_list) == len(products):
            bot.reply_to(message, f"❌ Товар <code>{esc(del_id)}</code> не найден.", parse_mode="HTML")
        else:
            ok, msg = ap.save_products(new_list, commit_msg=f"bot: delete {del_id}")
            bot.reply_to(message, f"🗑 Карточка <code>{esc(del_id)}</code> удалена.\n{_publish_status_line(ok, msg)}", parse_mode="HTML")


@bot.message_handler(commands=["delvar"])
def cmd_delvar(message):
    if not is_admin(message):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(message, "Формат: <code>/delvar id_товара 10 мл</code> или <code>/delvar id_товара 100 тестер</code>", parse_mode="HTML")
        return
    prod_id, vol_query = parts[1].strip(), parts[2].strip()
    with ap.CATALOG_LOCK:
        ap.backup_products_json("delvar")
        products = ap.load_products()
        target = next((p for p in products if p.get("id") == prod_id), None)
        if not target:
            bot.reply_to(message, f"❌ Товар <code>{esc(prod_id)}</code> не найден.", parse_mode="HTML")
            return
        variants = target.get("variants") or []
        matched = ap._match_variant(variants, vol_query)
        if not matched:
            bot.reply_to(message, f"❌ Объём «{esc(vol_query)}» не найден.", parse_mode="HTML")
            return
        new_variants = [v for v in variants if v is not matched]
        if not new_variants:
            products = [p for p in products if p.get("id") != prod_id]
            ok, msg = ap.save_products(products, commit_msg=f"bot: delete {prod_id}")
            bot.reply_to(message, f"🗑 Удалён последний объём — карточка удалена.\n{_publish_status_line(ok, msg)}", parse_mode="HTML")
            return
        target["variants"] = new_variants
        meta = target.get("_meta") or {}
        meta_vars = dict(meta.get("variants") or {})
        meta_vars.pop(str(matched.get("label") or ""), None)
        if meta_vars:
            target["_meta"] = {"variants": meta_vars}
        ap._sync_card_primary_display(target)
        ok, msg = ap.save_products(products, commit_msg=f"bot: remove variant {prod_id}")
        bot.reply_to(
            message,
            f"✂️ Объём «{esc(matched['label'])}» удалён из <b>{esc(target['name'])}</b>.\n{_publish_status_line(ok, msg)}",
            parse_mode="HTML",
        )


@bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith(("tv:", "st:", "ct:"))))
def on_edit_callback(call):
    if not is_admin(call):
        bot.answer_callback_query(call.id, "⛔ Нет доступа.", show_alert=True)
        return
    parts = call.data.split(":")
    action, p_hash = parts[0], parts[1]
    target = ap.find_product_by_hash(ap.load_products(), p_hash)
    if not target:
        bot.answer_callback_query(call.id, "Товар не найден.", show_alert=True)
        return

    try:
        if action == "tv":
            res = ap.toggle_variant_type(target["id"], int(parts[2]), auto_publish=True)
            kind = ap.VARIANT_TYPE_RU.get(res["new_type"], res["new_type"])
            note = f"✅ {esc(res['old_label'])} → <b>{esc(res['new_label'])}</b> ({kind}, <b>{fmt_rub(res['new_price'])} ₽</b>)\n{_publish_status_line(res['publish_ok'], res['publish_msg'])}"
            toast = f"{kind}: {fmt_rub(res['new_price'])} ₽"
        elif action == "st":
            res = ap.set_product_stock(target["id"], None, auto_publish=True)
            note = f"✅ Статус обновлён: <b>{esc(res['stockText'])}</b>\n{_publish_status_line(res['publish_ok'], res['publish_msg'])}"
            toast = f"Статус: {res['stockText']}"
        else:
            res = ap.set_product_category(target["id"], parts[2], auto_publish=True)
            cat_ru = CATEGORY_RU.get(res["category"], res["category"])
            note = f"✅ Категория: <b>{esc(cat_ru)}</b>\n{_publish_status_line(res['publish_ok'], res['publish_msg'])}"
            toast = f"Категория: {cat_ru}"
    except Exception as err:
        bot.answer_callback_query(call.id, f"❌ {err}", show_alert=True)
        return

    bot.answer_callback_query(call.id, toast)
    try:
        bot.edit_message_text(
            _format_card_edit_text(res["product"], note),
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=_build_edit_keyboard(res["product"]),
        )
    except Exception:
        pass


def handle_add_product(message, text: str, temp_photo_path: str = ""):
    results = []
    was_existing_card = False
    ai_used_any = False
    ai_cls_info = None
    reasons_by_idx: dict[int, str] = {}
    status_msg = None

    try:
        payload = parse_message_payload(text)
        untyped_indices: list[int] = []
        untyped_for_ai: list[tuple[str, float, float]] = []
        known_context: list[tuple[float, float, bool]] = []

        for idx, (vol_raw, base_price, vtype) in enumerate(payload["variants"]):
            ml, _ = ap.parse_volume_ml(vol_raw)
            if vtype is None:
                untyped_indices.append(idx)
                untyped_for_ai.append((vol_raw, ml, base_price))
            elif vtype in ("decant", "fullsize"):
                known_context.append((ml, base_price, vtype == "decant"))

        if untyped_for_ai:
            status_msg = bot.reply_to(message, "⏳ Проверяю объёмы в сети и считаю цены...")
            ai_cls_info = ap.classify_variants_via_ai(payload["name"], payload["brand"], untyped_for_ai, known_context=known_context)
            resolved = list(payload["variants"])
            for local_i, orig_idx in enumerate(untyped_indices):
                dec_flag, reason = ai_cls_info["decisions"][local_i]
                vr, bp, _ = resolved[orig_idx]
                resolved[orig_idx] = (vr, bp, "decant" if dec_flag else "fullsize")
                reasons_by_idx[orig_idx] = reason
            payload["variants"] = resolved

        total_vars = len(payload["variants"])
        for idx, (volume_raw, base_price, vtype) in enumerate(payload["variants"]):
            res = ap.add_perfume(
                name=payload["name"],
                volume_raw=volume_raw,
                base_price=base_price,
                photo_input=temp_photo_path if idx == 0 else "",
                brand=payload["brand"],
                category_override=payload["category"],
                variant_type_override=vtype,
                use_ai=(idx == 0),
                auto_publish=(idx == total_vars - 1),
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
        if status_msg is not None:
            try:
                bot.delete_message(status_msg.chat.id, status_msg.message_id)
            except Exception:
                pass

    last = results[-1]
    product = last["product"]
    header = "🔄 <b>Карточка обновлена!</b>" if was_existing_card else "✅ <b>Новая карточка добавлена!</b>"

    added_lines = [
        f" • <b>{esc(r['variant_label'])}</b> ({ap.VARIANT_TYPE_RU.get(r['variant_type'], r['variant_type'])}"
        f"{f' — <i>{esc(reasons_by_idx[i])}</i>' if i in reasons_by_idx else ''}): "
        f"{fmt_rub(r['calc']['base_price'])} ₽ → <b>{fmt_rub(r['calc']['final_price'])} ₽</b>"
        for i, r in enumerate(results)
    ]
    all_vars = "\n".join(f" • {esc(v['label'])} — <b>{fmt_rub(v['price'])} ₽</b>" for v in product.get("variants", []))

    off_vols = ""
    if ai_cls_info and ai_cls_info.get("official_volumes_ml"):
        vols_str = ", ".join(f"{v} мл" for v in ai_cls_info["official_volumes_ml"])
        off_vols = f"🌐 Заводские флаконы ({'поиск + ИИ' if ai_cls_info.get('used_web') else 'ИИ'}): <b>{esc(vols_str)}</b>\n"

    err_line = f"\n⚠️ <i>ИИ: {esc(ap.LAST_AI_ERROR)}</i>" if (ap.LAST_AI_ERROR and not ai_used_any) else ""
    pub_line = _publish_status_line(last.get("publish_ok", True), last.get("publish_msg", ""))

    bot.reply_to(
        message,
        f"{header}\n\n"
        f"• Парфюм: <b>{esc(product['name'])}</b> ({esc(product['brand'])})\n"
        f"• Категория: {esc(CATEGORY_RU.get(product['category'], product['category']))}\n"
        f"{off_vols}\n"
        f"🧮 <b>Расчёт:</b>\n" + "\n".join(added_lines) + "\n\n"
        f"📦 <b>Все объёмы:</b>\n{all_vars}\n\n"
        f"{pub_line}{err_line}\nID: <code>{esc(product['id'])}</code>",
        parse_mode="HTML",
        reply_markup=_build_edit_keyboard(product),
    )


@bot.message_handler(content_types=["photo"])
def on_photo(message):
    if not is_admin(message):
        return
    if not message.caption:
        bot.reply_to(message, "Добавьте подпись к фото:\n<code>Sauvage\n10 мл - 1100\n100 мл тестер - 9500\n100 мл - 14000\nDior</code>", parse_mode="HTML")
        return
    file_info = bot.get_file(message.photo[-1].file_id)
    ext = Path(file_info.file_path).suffix or ".jpg"
    temp_path = ap.BOT_DIR / f"_tmp_{message.message_id}{ext}"
    temp_path.write_bytes(bot.download_file(file_info.file_path))
    handle_add_product(message, message.caption, str(temp_path))


@bot.message_handler(content_types=["text"])
def on_text(message):
    if not is_admin(message):
        return
    if message.text.startswith("/edit_"):
        prod_id = message.text[len("/edit_"):].strip()
        target = next((p for p in ap.load_products() if p.get("id") == prod_id), None)
        if target:
            bot.reply_to(message, _format_card_edit_text(target, "✏️ <b>Редактирование карточки</b>"), parse_mode="HTML", reply_markup=_build_edit_keyboard(target))
        else:
            bot.reply_to(message, f"❌ Товар <code>{esc(prod_id)}</code> не найден.", parse_mode="HTML")
        return
    if message.text.startswith("/"):
        return
    handle_add_product(message, message.text, "")


if __name__ == "__main__":
    if not BOT_TOKEN:
        raise RuntimeError("Укажите BOT_TOKEN в файле .env или переменных окружения.")
    print("Бот MORENO PARFUM запущен! Нажмите Ctrl+C для остановки.")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)