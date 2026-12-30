#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Скрипт для добавления и обновления парфюма на сайте MORENO PARFUM.
- Автоматически читает ключи из .env (без сторонних библиотек).
- Автоматически вырезает фон (через rembg или встроенный flood-fill) и сохраняет лёгкий прозрачный .webp.
- Определяет отливант/полноразмер через поиск в сети (ddgs с GEMINI_PROXY) + Gemini API.
- Поддерживает тестеры (явная подпись в сообщении): наценка 5%, налог 9%, округление вверх до 100 ₽.
- Округляет цены вверх в пользу магазина (100 ₽ для отливантов и тестеров, 200 ₽ для полноразмеров).
- Потокобезопасное обновление каталога (CATALOG_LOCK) и бэкапы bot/products.json перед правками.
- Автоматический cache-busting (products.js?v=... и styles.css?v=...) в site/index.html при публикации.
"""

from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime
import hashlib
import html as html_lib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from threading import RLock
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent
SITE_DIR = BOT_DIR.parent / "site"
BASE_DIR = SITE_DIR
REPO_DIR = BOT_DIR.parent
PRODUCTS_JS_PATH = SITE_DIR / "products.js"
PRODUCTS_JSON_PATH = BOT_DIR / "products.json"
INDEX_HTML_PATH = SITE_DIR / "index.html"
IMAGES_DIR = SITE_DIR / "images"
BACKUPS_DIR = BOT_DIR / "backups"

CATALOG_LOCK = RLock()


# ==============================================================================
# ЗАГРУЗКА .env БЕЗ СТОРОННИХ БИБЛИОТЕК
# ==============================================================================
def _load_dotenv_file(path: Path) -> None:
    if not path.exists() or not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


_load_dotenv_file(REPO_DIR / ".env")
_load_dotenv_file(BOT_DIR / ".env")

# ==============================================================================
# НАСТРОЙКИ РАСЧЁТА ЦЕН, ИИ (GEMINI API) И ФАЙЛОВ
# ==============================================================================
TAX_RATE = 0.09          # Налог: 9%
DECANT_MARKUP = 0.05     # Наценка на отливанты: 5%
TESTER_MARKUP = 0.05     # Наценка на тестеры: 5% (как на отливанты)
FULLSIZE_MARKUP = 0.08   # Наценка на полноразмерники: 8%

DECANT_MAX_ML = 20       # Запасное правило (если нет интернета/ключа): <= 20 мл = отливант
DECANT_KEYWORDS = ("отливант", "отл", "атомайзер", "пробник", "decant", "sample")
TESTER_KEYWORDS = ("тестер", "тест", "tester")
SET_KEYWORDS = ("набор", "set", "discovery")

VARIANT_TYPE_CYCLE = ("decant", "fullsize", "tester")
VARIANT_TYPE_RU = {
    "decant": "отливант",
    "tester": "тестер",
    "fullsize": "полноразмер",
}
VARIANT_TYPE_TITLE = {
    "decant": "Отливант",
    "tester": "Тестер",
    "fullsize": "Полноразмер",
}

CALC_MODE = "sequential"  # "sequential" | "additive" | "gross"

ROUND_TO_DECANT = 100
ROUND_TO_TESTER = 100
ROUND_TO_FULLSIZE = 200

AUTO_REMOVE_BG = True
WEBP_QUALITY = 88
WEBP_MAX_SIDE = 900

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
AI_AUTO_ENRICH = True
AI_AUTO_DETECT_TYPE = True
WEB_SEARCH_FOR_TYPE = True
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen")
AI_USE_GOOGLE_SEARCH = False
GEMINI_TIMEOUT = 30
WEB_SEARCH_TIMEOUT = 7
GEMINI_PROXY = os.environ.get("GEMINI_PROXY", "").strip()

VALID_MOODS = {"fresh", "romantic", "evening", "floral", "woody", "amber", "daily", "cozy", "bold"}
STOCK_STATES = {
    "ok": "В наличии",
    "low": "Осталось мало",
    "out": "Нет в наличии",
}
STOCK_ORDER = ("ok", "low", "out")
PLACEHOLDER_TOP_NOTE = "Уточняйте у консьержа"
DEFAULT_BRAND = "MORENO Selection"

LAST_PUBLISH_RESULT: tuple[bool, str] = (True, "")
LAST_AI_ERROR: str = ""

TRANSLIT_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


# ==============================================================================
# БЭКАПЫ, CACHE-BUSTING И АВТОПУБЛИКАЦИЯ В GITHUB
# ==============================================================================
def backup_products_json(reason: str = "manual", keep: int = 15) -> Path | None:
    if not PRODUCTS_JSON_PATH.exists():
        return None
    try:
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        safe_reason = re.sub(r"[^a-z0-9_-]+", "-", reason.lower()).strip("-") or "backup"
        dest = BACKUPS_DIR / f"products_{ts}_{safe_reason}.json"
        shutil.copy2(PRODUCTS_JSON_PATH, dest)
        existing = sorted(BACKUPS_DIR.glob("products_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest
    except OSError:
        return None


def bump_asset_versions(version: str | None = None) -> bool:
    """Обновляет метку ?v=... у styles.css и products.js в site/index.html для сброса кэша браузеров."""
    if not INDEX_HTML_PATH.exists():
        return False
    ver = version or datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        raw = INDEX_HTML_PATH.read_text(encoding="utf-8")
        updated = re.sub(
            r'(href="styles\.css)(?:\?v=[^"]*)?(")',
            rf'\1?v={ver}\2',
            raw,
        )
        updated = re.sub(
            r'(src="products\.js)(?:\?v=[^"]*)?(")',
            rf'\1?v={ver}\2',
            updated,
        )
        if updated != raw:
            _atomic_write_text(INDEX_HTML_PATH, updated)
            return True
    except OSError:
        pass
    return False


def publish_to_site(commit_msg: str = "bot: update catalog") -> tuple[bool, str]:
    global LAST_PUBLISH_RESULT

    def run_git(*args: str):
        return subprocess.run(
            ["git", *args],
            cwd=str(REPO_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    bump_asset_versions()
    run_git("add", "site/")
    if run_git("diff", "--cached", "--quiet").returncode == 0:
        LAST_PUBLISH_RESULT = (True, "Изменений в site/ нет.")
        return LAST_PUBLISH_RESULT

    commit = run_git("commit", "-m", commit_msg)
    if commit.returncode != 0:
        msg = f"Ошибка git commit: {commit.stderr.strip() or commit.stdout.strip()}"
        LAST_PUBLISH_RESULT = (False, msg)
        return LAST_PUBLISH_RESULT

    push = run_git("push", "origin", "main")
    if push.returncode != 0:
        run_git("pull", "--rebase", "origin", "main")
        push = run_git("push", "origin", "main")
        if push.returncode != 0:
            msg = f"Ошибка git push: {push.stderr.strip() or push.stdout.strip()}"
            LAST_PUBLISH_RESULT = (False, msg)
            return LAST_PUBLISH_RESULT

    LAST_PUBLISH_RESULT = (True, "Отправлено на GitHub — сайт обновится через ~25 сек.")
    return LAST_PUBLISH_RESULT


# ==============================================================================
# БАЗОВЫЕ УТИЛИТЫ И РАСЧЁТ ЦЕН
# ==============================================================================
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


def product_id_hash(product_id: str) -> str:
    return hashlib.md5(str(product_id).encode("utf-8")).hexdigest()[:12]


def normalize_name(text: str) -> str:
    cleaned = re.sub(r"[^a-zа-яё0-9]+", " ", str(text or "").lower())
    return " ".join(cleaned.split())


def _normalize_variant_type(value: str | bool | None) -> str | None:
    if isinstance(value, bool):
        return "decant" if value else "fullsize"
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("decant", "tester", "fullsize"):
            return v
    return None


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


def detect_variant_type(
    name: str,
    volume_raw: str,
    ml: float,
    type_override: str | bool | None = None,
) -> str:
    override = _normalize_variant_type(type_override)
    if override is not None:
        return override
    combined = f"{name} {volume_raw}".lower()
    if any(kw in combined for kw in SET_KEYWORDS) or re.search(r"\d+\s*[xх×]\s*\d+", combined):
        return "fullsize"
    if re.search(r"(?:тестер\w*|\bтест\b|tester\w*)", combined):
        return "tester"
    if any(kw in combined for kw in DECANT_KEYWORDS):
        return "decant"
    return "decant" if ml <= DECANT_MAX_ML else "fullsize"


def detect_is_decant(name: str, volume_raw: str, ml: float, is_decant_override: bool | None = None) -> bool:
    return detect_variant_type(name, volume_raw, ml, type_override=is_decant_override) == "decant"


def _round_step_for_type(variant_type: str | bool) -> int:
    vtype = _normalize_variant_type(variant_type) or "fullsize"
    if vtype == "decant":
        return ROUND_TO_DECANT
    if vtype == "tester":
        return ROUND_TO_TESTER
    return ROUND_TO_FULLSIZE


def _markup_for_type(variant_type: str | bool) -> float:
    vtype = _normalize_variant_type(variant_type) or "fullsize"
    if vtype == "decant":
        return DECANT_MARKUP
    if vtype == "tester":
        return TESTER_MARKUP
    return FULLSIZE_MARKUP


def round_price_up(raw_price: float, variant_type: str | bool) -> int:
    step = _round_step_for_type(variant_type)
    clean = round(float(raw_price), 2)
    if step and step > 1:
        return int(math.ceil(clean / step) * step)
    return int(math.ceil(clean))


def calculate_price(base_price: float, variant_type: str | bool) -> dict:
    if base_price <= 0:
        raise ValueError("Закупочная цена должна быть больше 0.")

    vtype = _normalize_variant_type(variant_type) or "fullsize"
    markup_rate = _markup_for_type(vtype)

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

    raw_rounded_rub = int(math.floor(raw_final + 0.5))
    final_price = round_price_up(raw_final, vtype)
    round_step = _round_step_for_type(vtype)

    return {
        "variant_type": vtype,
        "base_price": base_price,
        "markup_rate": markup_rate,
        "markup_amount": round(markup_amount, 2),
        "tax_rate": TAX_RATE,
        "tax_amount": round(tax_amount, 2),
        "raw_final": raw_rounded_rub,
        "round_step": round_step,
        "final_price": final_price,
    }


# ==============================================================================
# ПОИСК В ИНТЕРНЕТЕ + GEMINI AI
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


def _web_search_snippets(query: str, max_items: int = 5) -> str:
    """Поиск в интернете об официальных объёмах флакона (с поддержкой GEMINI_PROXY и html.unescape)."""
    if not WEB_SEARCH_FOR_TYPE or not query.strip():
        return ""

    ddgs_kwargs: dict = {"timeout": WEB_SEARCH_TIMEOUT}
    if GEMINI_PROXY:
        ddgs_kwargs["proxy"] = GEMINI_PROXY

    for mod_name, cls_name in (("ddgs", "DDGS"), ("duckduckgo_search", "DDGS")):
        try:
            mod = __import__(mod_name, fromlist=[cls_name])
            ddgs_cls = getattr(mod, cls_name)
            with ddgs_cls(**ddgs_kwargs) as ddgs:
                rows = list(ddgs.text(query, max_results=max_items))
            snippets = []
            for r in rows:
                title = str(r.get("title") or "").strip()
                body = str(r.get("body") or r.get("snippet") or "").strip()
                if title or body:
                    snippets.append(f"- {title}: {body}")
            if snippets:
                return "\n".join(snippets)[:1500]
        except Exception:
            pass

    try:
        params = urllib.parse.urlencode({"q": query})
        url = f"https://html.duckduckgo.com/html/?{params}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            },
            method="GET",
        )
        opener = _build_url_opener()
        with opener.open(req, timeout=WEB_SEARCH_TIMEOUT) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")

        blocks = re.findall(r'class="result__snippet"[^>]*>(.*?)</(?:a|div)>', raw_html, flags=re.IGNORECASE | re.DOTALL)
        snippets = []
        for b in blocks[:max_items]:
            clean = html_lib.unescape(re.sub(r"<[^>]+>", " ", b))
            clean = re.sub(r"\s+", " ", clean).strip()
            if clean:
                snippets.append(f"- {clean}")
        return "\n".join(snippets)[:1500]
    except Exception:
        return ""


def _extract_json_object(raw_text: str) -> dict | None:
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

    out: dict = {"notes": {"top": top, "heart": heart, "base": base}}
    for key, max_len in (("brand", 60), ("concentration", 40), ("longevity", 40), ("sillage", 60), ("description", 320)):
        val = str(data.get(key) or "").strip()
        if val:
            out[key] = val[:max_len]

    cat = str(data.get("category") or "").strip().lower()
    if cat in ("women", "men", "unisex"):
        out["category"] = cat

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
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen_cfg: dict = {"temperature": 0.15, "maxOutputTokens": 4096}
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
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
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


def classify_variants_via_ai(
    name: str,
    brand: str,
    variants_input: list[tuple[str, float, float]],
    known_context: list[tuple[float, float, bool]] | None = None,
) -> dict:
    """
    Определяет тип для [(volume_raw, ml, base_price), ...].
    known_context: [(ml, base_price, is_decant), ...] — соседние уже размеченные объёмы для точного сравнения ₽/мл.
    """
    global LAST_AI_ERROR
    fallback_decisions = {
        idx: (detect_is_decant(name, vol_raw, ml, None), "локальное правило по мл")
        for idx, (vol_raw, ml, _bp) in enumerate(variants_input)
    }

    if not variants_input or not AI_AUTO_DETECT_TYPE or not has_gemini_key():
        return {"decisions": fallback_decisions, "official_volumes_ml": [], "used_ai": False, "used_web": False}

    clean_brand = "" if not brand or brand.strip() == DEFAULT_BRAND else brand.strip()
    query_title = f"{clean_brand} {name}".strip() if clean_brand else name.strip()

    snippets = _web_search_snippets(f"{query_title} perfume official bottle sizes ml")
    web_block = f"\nРезультаты поиска в интернете об официальных объёмах флакона:\n{snippets}\n" if snippets else ""

    ctx_block = ""
    if known_context:
        ctx_lines = [
            f"  - {ml:g} мл, закупка {bp:g} ₽ (~{bp / ml:.0f} ₽/мл) — уже указано как {'ОТЛИВАНТ' if is_d else 'ПОЛНОРАЗМЕР'}"
            for ml, bp, is_d in known_context if ml > 0
        ]
        if ctx_lines:
            ctx_block = "\nСоседние позиции этого же аромата для сравнения цены за мл:\n" + "\n".join(ctx_lines) + "\n"

    items_desc = "\n".join(
        f"  {idx}: объём = {ml:g} мл, закупочная цена = {bp:g} ₽ (~{bp / ml:.0f} ₽/мл)"
        for idx, (_vol_raw, ml, bp) in enumerate(variants_input)
    )

    prompt = (
        f"Ты парфюмерный эксперт интернет-магазина MORENO PARFUM.\n"
        f"Парфюм: «{query_title}».\n"
        f"{web_block}{ctx_block}\n"
        f"Определи для каждой позиции: это ОТЛИВАНТ (is_decant = true) или ЗАВОДСКОЙ ПОЛНОРАЗМЕРНЫЙ ФЛАКОН (is_decant = false).\n"
        f"Позиции:\n{items_desc}\n\n"
        "Правила:\n"
        "1. Учти официальные заводские объёмы (Dior Sauvage: 30, 60, 100, 200; MFK BR540: 35, 70, 200; Nasomatto: 30; Tom Ford: 30, 50, 100).\n"
        "2. Если объёма нет среди заводских — это ОТЛИВАНТ (true).\n"
        "3. Для спорных 30–50 мл сравни цену за мл с соседними позициями и рыночной ценой флакона.\n"
        "4. Наборы (5x5 мл) — это НЕ отливант (false).\n\n"
        "Верни ТОЛЬКО валидный JSON:\n"
        '{"official_volumes_ml": [30, 60, 100], "items": [{"index": 0, "is_decant": true, "reason": "кратко 3-5 слов"}]}'
    )

    search_modes = (True, False) if AI_USE_GOOGLE_SEARCH else (False,)
    for model in GEMINI_MODELS:
        for use_search in search_modes:
            raw_text, err = _call_gemini_rest(model, prompt, use_search=use_search)
            if not raw_text:
                LAST_AI_ERROR = f"{model}: {err}"
                if "User location is not supported" in err or "API_KEY_INVALID" in err:
                    return {"decisions": fallback_decisions, "official_volumes_ml": [], "used_ai": False, "used_web": bool(snippets)}
                continue
            parsed = _extract_json_object(raw_text)
            if not parsed or not isinstance(parsed.get("items"), list):
                continue

            decisions = dict(fallback_decisions)
            matched_any = False
            for row in parsed["items"]:
                if not isinstance(row, dict):
                    continue
                idx_val = row.get("index")
                if not isinstance(idx_val, int) or idx_val < 0 or idx_val >= len(variants_input):
                    continue
                is_dec = row.get("is_decant")
                if isinstance(is_dec, bool):
                    decisions[idx_val] = (is_dec, str(row.get("reason") or "определено ИИ").strip()[:80])
                    matched_any = True

            if matched_any:
                LAST_AI_ERROR = ""
                off_vols = []
                for v in (parsed.get("official_volumes_ml") or []):
                    try:
                        num = float(v)
                        if num > 0:
                            off_vols.append(int(num) if num.is_integer() else num)
                    except (TypeError, ValueError):
                        pass
                return {"decisions": decisions, "official_volumes_ml": off_vols[:8], "used_ai": True, "used_web": bool(snippets) or use_search}

    return {"decisions": fallback_decisions, "official_volumes_ml": [], "used_ai": False, "used_web": bool(snippets)}


def fetch_perfume_ai_info(name: str, brand: str = "") -> dict | None:
    global LAST_AI_ERROR
    if not has_gemini_key():
        return None

    clean_brand = "" if not brand or brand.strip() == DEFAULT_BRAND else brand.strip()
    query_title = f"{clean_brand} {name}".strip() if clean_brand else name.strip()

    prompt = (
        f"Найди точную официальную информацию о парфюме: «{query_title}».\n"
        "Верни ТОЛЬКО валидный JSON-объект без markdown-разметки:\n"
        "{\n"
        '  "brand": "Официальное название бренда",\n'
        '  "category": "men" или "women" или "unisex",\n'
        '  "concentration": "Eau de Parfum / Eau de Toilette / Extrait de Parfum",\n'
        '  "longevity": "например: 8–10 часов",\n'
        '  "sillage": "2–3 слова на русском",\n'
        '  "description": "1–2 предложения на русском без цен",\n'
        '  "notes": {"top": "...", "heart": "...", "base": "..."},\n'
        '  "mood": ["3 тега из: fresh, romantic, evening, floral, woody, amber, daily, cozy, bold"]\n'
        "}"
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
                    LAST_AI_ERROR = ""
                    return sanitized
                errors.append(f"{model}: некорректный JSON")
            else:
                errors.append(f"{model}: {err}")
                if "User location is not supported" in err or "API_KEY_INVALID" in err:
                    LAST_AI_ERROR = f"{model}: {err}"
                    return None

    LAST_AI_ERROR = "; ".join(errors[:2])
    return None


def test_gemini_connection() -> tuple[bool, str]:
    if not has_gemini_key():
        return False, "Ключ GEMINI_API_KEY не указан (добавьте в .env или переменные окружения)."
    info = fetch_perfume_ai_info("Sauvage", "Dior")
    if info and info.get("notes"):
        n = info["notes"]
        return True, (
            f"Gemini API работает!\n"
            f"Тест (Dior Sauvage):\n"
            f"• Верх: {n['top']}\n• Сердце: {n['heart']}\n• База: {n['base']}"
        )
    return False, f"Gemini API не ответил. Детали: {LAST_AI_ERROR or 'проверьте ключ и VPN/прокси.'}"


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
    if not ai_info:
        return
    if (not manual_brand or manual_brand.strip() == DEFAULT_BRAND) and product.get("brand") == DEFAULT_BRAND and ai_info.get("brand"):
        product["brand"] = ai_info["brand"]
    if not category_override and ai_info.get("category") in ("women", "men", "unisex") and product.get("category") in ("unisex", "decants", ""):
        product["category"] = ai_info["category"]
    for field in ("notes", "longevity", "sillage", "concentration", "mood"):
        if ai_info.get(field):
            product[field] = ai_info[field]
    if not manual_description.strip() and ai_info.get("description"):
        product["description"] = ai_info["description"]


def enrich_existing_products(force: bool = False) -> tuple[int, int]:
    if not has_gemini_key():
        return 0, 0
    with CATALOG_LOCK:
        products = load_products()
        targets = products if force else [p for p in products if _needs_ai_enrichment(p)]
        updated = 0
        for idx, p in enumerate(targets, 1):
            ai_info = fetch_perfume_ai_info(p.get("name", ""), p.get("brand", ""))
            if ai_info:
                _apply_ai_info_to_product(p, ai_info)
                updated += 1
            if idx < len(targets):
                time.sleep(0.5)
        if updated:
            save_products(products, commit_msg="bot: enrich notes via ai")
        return updated, len(targets)


# ==============================================================================
# ОБРАБОТКА ИЗОБРАЖЕНИЙ (.WEBP БЕЗ ФОНА)
# ==============================================================================
def _crop_and_pad(im, pad_ratio: float = 0.04):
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
            if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny] and is_bg(*px[nx, ny]):
                visited[nx][ny] = True
                queue.append((nx, ny))

    r_ch, g_ch, b_ch, a_ch = im.split()
    im.putalpha(a_ch.filter(ImageFilter.GaussianBlur(radius=0.6)))
    return _crop_and_pad(im)


def _save_as_webp(im, dest_webp: Path) -> None:
    im = im.convert("RGBA")
    if WEBP_MAX_SIDE > 0:
        im.thumbnail((WEBP_MAX_SIDE, WEBP_MAX_SIDE))
    im.save(dest_webp, format="WEBP", quality=WEBP_QUALITY, method=6)


def process_image_to_webp(src: Path, dest_webp: Path, remove_bg: bool = True) -> bool:
    try:
        from PIL import Image
    except ImportError:
        return False

    if remove_bg:
        try:
            from rembg import remove as rembg_remove
            with Image.open(src) as im:
                cut = _crop_and_pad(rembg_remove(im.convert("RGBA")))
                _save_as_webp(cut, dest_webp)
            return True
        except Exception:
            pass
        try:
            with Image.open(src) as im:
                if WEBP_MAX_SIDE > 0:
                    im.thumbnail((WEBP_MAX_SIDE, WEBP_MAX_SIDE))
                _save_as_webp(_remove_light_bg_floodfill(im), dest_webp)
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
    default_colors = ("#582338", "#8F3958")
    if not image_rel_path or image_rel_path.startswith(("http://", "https://", "data:image/")):
        return default_colors
    try:
        from PIL import Image
        with Image.open(SITE_DIR / image_rel_path) as im:
            im = im.convert("RGBA").resize((60, 60))
            pixels = [(r, g, b) for r, g, b, a in im.getdata() if a > 128]
        if not pixels:
            return default_colors
        vivid = [(r, g, b) for r, g, b in pixels if 35 < (r + g + b) / 3 < 225 and (max(r, g, b) - min(r, g, b)) > 18]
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
        return ""
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    dest_webp = IMAGES_DIR / f"{product_id}.webp"
    if process_image_to_webp(src, dest_webp, remove_bg=AUTO_REMOVE_BG):
        return f"images/{product_id}.webp"
    ext = src.suffix.lower() or ".jpg"
    dest = IMAGES_DIR / f"{product_id}{ext}"
    if src.resolve() != dest.resolve():
        shutil.copy2(src, dest)
    return f"images/{product_id}{ext}"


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


def save_products(products: list, auto_publish: bool = True, commit_msg: str = "bot: update catalog") -> tuple[bool, str]:
    with CATALOG_LOCK:
        _atomic_write_text(PRODUCTS_JSON_PATH, json.dumps(products, ensure_ascii=False, indent=2))
        public_products = [
            {k: v for k, v in p.items() if k != "_meta"}
            for p in products
            if isinstance(p.get("variants"), list) and len(p.get("variants")) > 0
        ]
        _atomic_write_text(
            PRODUCTS_JS_PATH,
            "// Автоматически обновляется скриптом add_perfume.py\n"
            f"window.MORENO_PRODUCTS = {json.dumps(public_products, ensure_ascii=False, indent=2)};\n",
        )
        if auto_publish:
            ok, publish_msg = publish_to_site(commit_msg)
            print(publish_msg)
            return ok, publish_msg
        return True, "Сохранено локально."


def _variant_type(variant: dict) -> str:
    label = str(variant.get("label", "")).lower()
    if any(k in label for k in ("тестер", "tester")):
        return "tester"
    if any(k in label for k in ("отливант", "атомайзер", "пробник", "decant")):
        return "decant"
    return "fullsize"


def _variant_is_decant(variant: dict) -> bool:
    return _variant_type(variant) == "decant"


def _variant_is_tester(variant: dict) -> bool:
    return _variant_type(variant) == "tester"


def _format_variant_label(base_vol: str, variant_type: str) -> str:
    if variant_type == "decant":
        return f"{base_vol} (отливант)"
    if variant_type == "tester":
        return f"{base_vol} (тестер)"
    return base_vol


def _variant_sort_key(variant: dict) -> tuple[int, float]:
    vtype = _variant_type(variant)
    rank = 0 if vtype == "decant" else (1 if vtype == "tester" else 2)
    label = str(variant.get("label", "")).lower()
    m = re.search(r"(\d+(?:\.\d+)?)", label.replace(",", "."))
    return (rank, float(m.group(1)) if m else 9999.0)


def _clean_volume_from_label(label: str) -> str:
    return re.sub(r"\s*\(.*?\)\s*", "", str(label or "")).strip() or str(label or "")


def _next_available_variant_type(product: dict, variant_index: int) -> str | None:
    variants = product.get("variants") or []
    if variant_index < 0 or variant_index >= len(variants):
        return None
    cur_var = variants[variant_index]
    cur_type = _variant_type(cur_var)
    base_vol = _clean_volume_from_label(cur_var.get("label", ""))
    other_labels = {
        str(v.get("label") or "")
        for idx, v in enumerate(variants)
        if idx != variant_index
    }
    start = VARIANT_TYPE_CYCLE.index(cur_type) if cur_type in VARIANT_TYPE_CYCLE else 0
    for offset in (1, 2):
        cand = VARIANT_TYPE_CYCLE[(start + offset) % len(VARIANT_TYPE_CYCLE)]
        if _format_variant_label(base_vol, cand) not in other_labels:
            return cand
    return None


def _match_variant(variants: list[dict], vol_query: str) -> dict | None:
    q = vol_query.strip().lower()
    if not q:
        return None
    q_clean = re.sub(r"[()]", " ", q)
    q_tokens = [t for t in q_clean.split() if t]

    if re.search(r"(?:тестер\w*|\bтест\b|tester\w*)", q_clean):
        pools = [[v for v in variants if _variant_type(v) == "tester"]]
    elif re.search(r"(?:отливант\w*|отлив\b|\bотл\b|атомайзер\w*|пробник\w*|decant\w*)", q_clean):
        pools = [[v for v in variants if _variant_type(v) == "decant"]]
    else:
        pools = [
            [v for v in variants if _variant_type(v) == "fullsize"],
            [v for v in variants if _variant_type(v) == "tester"],
            [v for v in variants if _variant_type(v) == "decant"],
        ]

    for pool in pools:
        for v in pool:
            lbl = str(v.get("label", "")).lower()
            lbl_clean = re.sub(r"[()]", " ", lbl)
            if q in lbl or (q_tokens and all(tok in lbl_clean for tok in q_tokens)):
                return v
    return None


def _sync_card_primary_display(product: dict) -> None:
    variants = product.get("variants") or []
    if not variants:
        return
    variants.sort(key=_variant_sort_key)
    product["variants"] = variants
    fullsizes = [v for v in variants if _variant_type(v) == "fullsize"]
    testers = [v for v in variants if _variant_type(v) == "tester"]
    if fullsizes:
        primary = fullsizes[-1]
        product["volume"] = _clean_volume_from_label(primary["label"])
    elif testers:
        primary = testers[-1]
        product["volume"] = primary["label"]
    else:
        primary = variants[-1]
        product["volume"] = _clean_volume_from_label(primary["label"])
    product["price"] = primary["price"]


def find_existing_product(products: list, name: str, brand: str = "") -> dict | None:
    norm_in_name = normalize_name(name)
    norm_in_brand = normalize_name(brand) if brand and brand.strip() != DEFAULT_BRAND else ""
    norm_in_full = normalize_name(f"{brand} {name}") if norm_in_brand else norm_in_name
    for p in products:
        p_name = normalize_name(p.get("name", ""))
        p_brand = normalize_name(p.get("brand", ""))
        p_full = normalize_name(f"{p.get('brand', '')} {p.get('name', '')}") if p.get("brand") != DEFAULT_BRAND else p_name
        if p_name == norm_in_name and (not norm_in_brand or p_brand == norm_in_brand or p.get("brand") == DEFAULT_BRAND):
            return p
        if p_full == norm_in_name or p_name == norm_in_full or (norm_in_brand and p_full == norm_in_full):
            return p
    return None


def find_product_by_hash(products: list, id_hash: str) -> dict | None:
    return next((p for p in products if product_id_hash(p.get("id", "")) == id_hash), None)


def set_product_stock(product_id: str, new_stock: str | None = None, auto_publish: bool = True) -> dict:
    """Устанавливает или циклически переключает статус наличия (ok -> low -> out)."""
    with CATALOG_LOCK:
        products = load_products()
        target = next((p for p in products if p.get("id") == product_id), None)
        if not target:
            raise ValueError(f"Товар '{product_id}' не найден.")
        if new_stock is None:
            cur = target.get("stock", "ok")
            idx = STOCK_ORDER.index(cur) if cur in STOCK_ORDER else 0
            new_stock = STOCK_ORDER[(idx + 1) % len(STOCK_ORDER)]
        if new_stock not in STOCK_STATES:
            raise ValueError(f"Неизвестный статус: {new_stock}")
        target["stock"] = new_stock
        target["stockText"] = STOCK_STATES[new_stock]
        pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: stock {product_id}={new_stock}")
        return {"product": target, "stock": new_stock, "stockText": target["stockText"], "publish_ok": pub_ok, "publish_msg": pub_msg}


def set_product_category(product_id: str, category: str, auto_publish: bool = True) -> dict:
    if category not in ("women", "men", "unisex", "sets"):
        raise ValueError(f"Некорректная категория: {category}")
    with CATALOG_LOCK:
        products = load_products()
        target = next((p for p in products if p.get("id") == product_id), None)
        if not target:
            raise ValueError(f"Товар '{product_id}' не найден.")
        target["category"] = category
        pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: category {product_id}={category}")
        return {"product": target, "category": category, "publish_ok": pub_ok, "publish_msg": pub_msg}


def set_variant_price_manual(product_id: str, vol_query: str, new_price: int, auto_publish: bool = True) -> dict:
    if new_price <= 0:
        raise ValueError("Цена должна быть больше 0.")
    with CATALOG_LOCK:
        products = load_products()
        target = next((p for p in products if p.get("id") == product_id), None)
        if not target:
            raise ValueError(f"Товар '{product_id}' не найден.")
        matched = _match_variant(target.get("variants") or [], vol_query)
        if not matched:
            raise ValueError(f"Объём «{vol_query}» не найден.")
        old_price = int(matched.get("price") or 0)
        matched["price"] = int(new_price)
        meta = target.get("_meta") or {}
        meta_vars = dict(meta.get("variants") or {})
        lbl = str(matched["label"])
        vm = dict(meta_vars.get(lbl) or {})
        vm["type"] = _variant_type(matched)
        vm["final_price"] = int(new_price)
        vm["manual_override"] = True
        meta_vars[lbl] = vm
        target["_meta"] = {"variants": meta_vars}
        _sync_card_primary_display(target)
        pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: price {product_id}")
        return {"product": target, "label": lbl, "old_price": old_price, "new_price": int(new_price), "publish_ok": pub_ok, "publish_msg": pub_msg}


def toggle_variant_type(
    product_id: str,
    variant_index: int,
    auto_publish: bool = True,
    target_type: str | None = None,
) -> dict:
    with CATALOG_LOCK:
        products = load_products()
        target = next((p for p in products if p.get("id") == product_id), None)
        if not target:
            raise ValueError(f"Товар '{product_id}' не найден.")
        variants = target.get("variants") or []
        if variant_index < 0 or variant_index >= len(variants):
            raise ValueError("Указанный объём уже изменился — откройте карточку заново через /edit.")

        var = variants[variant_index]
        old_label = str(var.get("label") or "")
        old_price = int(var.get("price") or 0)
        base_vol = _clean_volume_from_label(old_label)

        new_type = _normalize_variant_type(target_type) or _next_available_variant_type(target, variant_index)
        if new_type is None:
            raise ValueError(f"Все типы для объёма «{base_vol}» уже есть в этой карточке.")
        new_label = _format_variant_label(base_vol, new_type)

        for idx, other in enumerate(variants):
            if idx != variant_index and str(other.get("label") or "") == new_label:
                raise ValueError(f"Вариант «{new_label}» уже есть в этой карточке.")

        meta = target.get("_meta") or {}
        meta_vars = dict(meta.get("variants") or {})
        old_meta = meta_vars.pop(old_label, None)
        base_price = None
        if isinstance(old_meta, dict) and old_meta.get("base_price"):
            try:
                bp = float(old_meta["base_price"])
                if bp > 0:
                    base_price = bp
            except (TypeError, ValueError):
                pass

        if base_price is not None:
            calc = calculate_price(base_price, new_type)
            new_price = calc["final_price"]
            meta_vars[new_label] = {
                "type": new_type,
                "base_price": base_price,
                "markup_percent": int(calc["markup_rate"] * 100),
                "tax_percent": int(calc["tax_rate"] * 100),
                "final_price": new_price,
            }
        else:
            new_price = round_price_up(old_price, new_type)
            meta_vars[new_label] = {"type": new_type, "final_price": new_price}

        var["label"] = new_label
        var["price"] = new_price
        target["_meta"] = {"variants": meta_vars}

        if new_type != "decant":
            if target.get("category") == "decants":
                target["category"] = "unisex"
            if target.get("concentration") == "Отливант EDP":
                target["concentration"] = "Eau de Parfum"

        _sync_card_primary_display(target)
        pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: toggle {product_id} {new_label}")
        return {
            "product": target,
            "old_label": old_label,
            "new_label": new_label,
            "old_price": old_price,
            "new_price": new_price,
            "new_type": new_type,
            "new_is_decant": new_type == "decant",
            "publish_ok": pub_ok,
            "publish_msg": pub_msg,
        }


def recalculate_all_prices(auto_publish: bool = True) -> tuple[int, int, bool, str]:
    with CATALOG_LOCK:
        backup_products_json("recalc")
        products = load_products()
        changed_cards = 0
        changed_variants = 0
        for p in products:
            card_changed = False
            meta = p.get("_meta") or {}
            meta_vars = dict(meta.get("variants") or {})
            for v in (p.get("variants") or []):
                lbl = str(v.get("label") or "")
                old_price = int(v.get("price") or 0)
                vtype = _variant_type(v)
                vm = meta_vars.get(lbl)
                if isinstance(vm, dict) and vm.get("manual_override"):
                    continue
                base_price = None
                if isinstance(vm, dict) and vm.get("base_price"):
                    try:
                        bp = float(vm["base_price"])
                        if bp > 0:
                            base_price = bp
                    except (TypeError, ValueError):
                        pass
                if base_price is not None:
                    calc = calculate_price(base_price, vtype)
                    new_price = calc["final_price"]
                    meta_vars[lbl] = {
                        "type": vtype,
                        "base_price": base_price,
                        "markup_percent": int(calc["markup_rate"] * 100),
                        "tax_percent": int(calc["tax_rate"] * 100),
                        "final_price": new_price,
                    }
                else:
                    new_price = round_price_up(old_price, vtype)
                if new_price != old_price:
                    v["price"] = new_price
                    changed_variants += 1
                    card_changed = True
            if meta_vars:
                p["_meta"] = {"variants": meta_vars}
            if card_changed:
                _sync_card_primary_display(p)
                changed_cards += 1
        pub_ok, pub_msg = True, "Изменений нет."
        if changed_variants > 0:
            pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg="bot: recalc rounded prices")
        return changed_cards, changed_variants, pub_ok, pub_msg


def fix_existing_backgrounds() -> int:
    with CATALOG_LOCK:
        products = load_products()
        fixed = 0
        for p in products:
            img = p.get("image") or ""
            if not img or img.startswith(("http://", "https://", "data:image/")):
                continue
            src = SITE_DIR / img
            if not src.exists():
                continue
            pid = p.get("id") or src.stem
            dest_webp = IMAGES_DIR / f"{pid}.webp"
            if process_image_to_webp(src, dest_webp, remove_bg=AUTO_REMOVE_BG):
                p["image"] = f"images/{pid}.webp"
                p["color"], p["colorLight"] = extract_photo_colors(p["image"])
                if src.resolve() != dest_webp.resolve() and src.exists():
                    try:
                        src.unlink()
                    except OSError:
                        pass
                fixed += 1
        if fixed:
            save_products(products, commit_msg="bot: optimize images to webp")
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
    variant_type_override: str | None = None,
    use_ai: bool = True,
    auto_publish: bool = True,
) -> dict:
    ml, volume_label = parse_volume_ml(volume_raw)

    explicit_type = _normalize_variant_type(variant_type_override)
    if explicit_type is None:
        explicit_type = _normalize_variant_type(is_decant_override)

    if explicit_type is not None:
        vtype = explicit_type
    elif re.search(r"(?:тестер\w*|\bтест\b|tester\w*)", f"{name} {volume_raw}".lower()):
        vtype = "tester"
    elif use_ai and AI_AUTO_DETECT_TYPE and has_gemini_key():
        ai_cls = classify_variants_via_ai(name, brand, [(volume_raw, ml, base_price)])
        vtype = "decant" if ai_cls["decisions"][0][0] else "fullsize"
    else:
        vtype = detect_variant_type(name, volume_raw, ml)

    is_decant = vtype == "decant"
    calc = calculate_price(base_price, vtype)
    variant_label = _format_variant_label(volume_label, vtype)
    clean_brand = brand.strip() or DEFAULT_BRAND
    ai_used = False

    with CATALOG_LOCK:
        products = load_products()
        existing = find_existing_product(products, name, brand)

        if existing is not None:
            product_id = existing["id"]
            variants = list(existing.get("variants") or [])
            for v in variants:
                if v.get("label") == variant_label:
                    v["price"] = calc["final_price"]
                    break
            else:
                variants.append({"label": variant_label, "price": calc["final_price"]})
            existing["variants"] = variants

            if clean_brand != DEFAULT_BRAND and existing.get("brand") == DEFAULT_BRAND:
                existing["brand"] = clean_brand
            if vtype != "decant":
                if category_override in ("women", "men", "unisex", "sets"):
                    existing["category"] = category_override
                elif existing.get("category") == "decants":
                    existing["category"] = "unisex"
                if existing.get("concentration") == "Отливант EDP":
                    existing["concentration"] = "Eau de Parfum"
            elif category_override in ("women", "men", "unisex", "sets") and existing.get("category") == "decants":
                existing["category"] = category_override

            if photo_input.strip():
                image_path = prepare_photo(photo_input, product_id)
                if image_path:
                    existing["image"] = image_path
                    existing["color"], existing["colorLight"] = extract_photo_colors(image_path)
            if description.strip():
                existing["description"] = description.strip()

            if use_ai and AI_AUTO_ENRICH and _needs_ai_enrichment(existing):
                ai_info = fetch_perfume_ai_info(existing["name"], existing.get("brand", clean_brand))
                if ai_info:
                    _apply_ai_info_to_product(existing, ai_info, manual_brand=clean_brand, category_override=category_override, manual_description=description)
                    ai_used = True

            _sync_card_primary_display(existing)

            meta = existing.get("_meta") or {}
            meta_vars = dict(meta.get("variants") or {})
            meta_vars[variant_label] = {
                "type": vtype,
                "base_price": base_price,
                "markup_percent": int(calc["markup_rate"] * 100),
                "tax_percent": int(calc["tax_rate"] * 100),
                "final_price": calc["final_price"],
            }
            existing["_meta"] = {"variants": meta_vars}

            pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: update {product_id}")
            return {
                "product": existing, "merged": True, "calc": calc,
                "variant_label": variant_label, "variant_type": vtype,
                "is_decant": is_decant, "is_tester": vtype == "tester",
                "ai_used": ai_used, "publish_ok": pub_ok, "publish_msg": pub_msg,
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

        if vtype == "decant":
            category = category_override if category_override in ("women", "men", "unisex", "sets") else "decants"
            concentration = "Отливант EDP"
            default_desc = f"Оригинальный аромат {name} в стеклянном атомайзере {volume_label}."
            display_vol = volume_label
        elif vtype == "tester":
            category = category_override if category_override in ("women", "men", "unisex", "sets") else "unisex"
            concentration = "Eau de Parfum"
            default_desc = f"Оригинальный тестер {name} ({volume_label}). Проверка батч-кода перед отправкой."
            display_vol = variant_label
        else:
            category = category_override if category_override in ("women", "men", "unisex", "sets") else "unisex"
            concentration = "Eau de Parfum"
            default_desc = f"Оригинальный полноразмерный флакон {name} ({volume_label}). Проверка батч-кода перед отправкой."
            display_vol = volume_label

        new_product = {
            "id": product_id,
            "brand": clean_brand,
            "name": name.strip(),
            "category": category,
            "volume": display_vol,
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
            "notes": {"top": PLACEHOLDER_TOP_NOTE, "heart": "Оригинальная композиция", "base": "Стойкий шлейф"},
            "variants": [{"label": variant_label, "price": calc["final_price"]}],
            "_meta": {
                "variants": {
                    variant_label: {
                        "type": vtype,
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
                _apply_ai_info_to_product(new_product, ai_info, manual_brand=clean_brand, category_override=category_override, manual_description=description)
                ai_used = True

        products.insert(0, new_product)
        pub_ok, pub_msg = save_products(products, auto_publish=auto_publish, commit_msg=f"bot: add {product_id}")
        return {
            "product": new_product, "merged": False, "calc": calc,
            "variant_label": variant_label, "variant_type": vtype,
            "is_decant": is_decant, "is_tester": vtype == "tester",
            "ai_used": ai_used, "publish_ok": pub_ok, "publish_msg": pub_msg,
        }


def interactive_loop() -> None:
    print("\n=== MORENO PARFUM — Загрузчик товаров ===")
    while True:
        print("\n1 — Добавить  2 — Список  3 — Удалить  4 — Фото .webp  5 — ИИ-ноты  6 — Тест ИИ  7 — Пересчёт цен  0 — Выход")
        choice = input("Выбор: ").strip()
        if choice == "1":
            name = input("Название: ").strip()
            if not name:
                continue
            brand = input(f"Бренд ({DEFAULT_BRAND}): ").strip() or DEFAULT_BRAND
            volume_raw = input("Объём (мл): ").strip()
            try:
                parse_volume_ml(volume_raw)
                base_price = float(input("Закупка (₽): ").strip().replace(" ", "").replace(",", "."))
            except ValueError as err:
                print(f"Ошибка: {err}")
                continue
            t_in = input("Тип? [о=отливант / т=тестер / п=полноразмер / Enter=авто]: ").strip().lower()
            vtype = {"о": "decant", "д": "decant", "т": "tester", "п": "fullsize", "н": "fullsize"}.get(t_in)
            photo = input("Фото (путь/URL): ").strip()
            res = add_perfume(name, volume_raw, base_price, photo, brand, variant_type_override=vtype)
            print(f"Готово: {res['product']['name']} — {res['calc']['final_price']} ₽ ({res['publish_msg']})")
        elif choice == "2":
            for i, p in enumerate(load_products(), 1):
                vars_s = ", ".join(f"{v['label']}={v['price']}₽" for v in p.get("variants", []))
                print(f"{i:2d}. [{p['id']}] {p['brand']} — {p['name']} | {vars_s} | {p.get('stock', 'ok')}")
        elif choice == "3":
            del_id = input("ID для удаления: ").strip()
            with CATALOG_LOCK:
                backup_products_json("del")
                prods = load_products()
                new_list = [p for p in prods if p.get("id") != del_id]
                if len(new_list) != len(prods):
                    save_products(new_list, commit_msg=f"bot: delete {del_id}")
                    print("Удалено.")
                else:
                    print("Не найдено.")
        elif choice == "4":
            print(f"Обработано: {fix_existing_backgrounds()}")
        elif choice == "5":
            u, t = enrich_existing_products()
            print(f"Обновлено: {u}/{t}")
        elif choice == "6":
            ok, msg = test_gemini_connection()
            print(("✅ " if ok else "❌ ") + msg)
        elif choice == "7":
            c, v, ok, msg = recalculate_all_prices()
            print(f"Карточек: {c}, объёмов: {v} | {msg}")
        elif choice == "0":
            break


def main() -> None:
    parser = argparse.ArgumentParser(description="Загрузчик парфюма MORENO PARFUM")
    parser.add_argument("--fix-bg", action="store_true")
    parser.add_argument("--fill-ai", action="store_true")
    parser.add_argument("--recalc", action="store_true")
    parser.add_argument("--test-ai", action="store_true")
    args = parser.parse_args()
    if args.test_ai:
        print(test_gemini_connection()[1])
    elif args.fill_ai:
        print(enrich_existing_products())
    elif args.fix_bg:
        print(fix_existing_backgrounds())
    elif args.recalc:
        print(recalculate_all_prices())
    else:
        interactive_loop()


if __name__ == "__main__":
    main()