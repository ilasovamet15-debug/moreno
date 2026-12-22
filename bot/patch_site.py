#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Безопасный одноразовый патчер для site/index.html и site/styles.css:
- Добавляет meta description + Open Graph-теги для превью ссылок в Telegram.
- Поддерживает статус наличия stock: "out" (кнопка «Уточнить в @dopyst1mm»).
- Добавляет цену «от ... ₽» и бейдж «Отливант» на карточках, где есть распив.
- Включает прямые ссылки на ароматы (#sauvage) при открытии/закрытии карточки.
Запуск из D:\moreno\ilasovamet15-debug:
    python bot\patch_site.py
"""

from pathlib import Path
import re

SITE_DIR = Path(__file__).resolve().parent.parent / "site"
INDEX_PATH = SITE_DIR / "index.html"
CSS_PATH = SITE_DIR / "styles.css"

OG_TAGS = """  <meta name="description" content="MORENO PARFUM — оригинальная нишевая и люксовая парфюмерия, отливанты от 10 мл и подарочные наборы. Проверка батч-кода, доставка СДЭК по России." />
  <meta property="og:type" content="website" />
  <meta property="og:title" content="MORENO PARFUM — Оригинал, который чувствуется" />
  <meta property="og:description" content="Оригинальная парфюмерия и отливанты от 10 мл с проверкой батч-кода и доставкой СДЭК по РФ." />
  <meta property="og:image" content="images/logo.webp" />"""

CSS_ADDON = """
/* === MORENO UPGRADE: stock=out & price-from === */
.card-stock.out { color: var(--danger); }
.card-stock.out .stock-dot { background: var(--danger); }
.card-price-wrap { display: flex; flex-direction: column; gap: 1px; }
.card-price-from { font-size: 0.67rem; font-weight: 600; color: var(--text-muted); line-height: 1.1; }
.btn-out-of-stock {
  background: transparent;
  color: var(--text-secondary);
  border: 1px solid var(--border-strong);
  padding: 9px 14px;
  border-radius: var(--radius-pill);
  font-size: 0.77rem;
  font-weight: 600;
  white-space: nowrap;
  transition: border-color 0.2s ease, color 0.2s ease;
}
.btn-out-of-stock:hover { border-color: var(--accent); color: var(--accent); }
"""

def patch_css():
    if not CSS_PATH.exists():
        print("styles.css не найден")
        return
    raw = CSS_PATH.read_text(encoding="utf-8")
    if "MORENO UPGRADE: stock=out" not in raw:
        CSS_PATH.write_text(raw + CSS_ADDON, encoding="utf-8")
        print("✓ styles.css обновлён")
    else:
        print("• styles.css уже обновлён")

def patch_html():
    if not INDEX_PATH.exists():
        print("index.html не найден")
        return
    raw = INDEX_PATH.read_text(encoding="utf-8")
    changed = False

    if 'property="og:title"' not in raw and '<title>' in raw:
        raw = raw.replace('</title>', '</title>\n' + OG_TAGS, 1)
        changed = True

    if 'card-price-from' not in raw:
        old_stock = "const stockClass = p.stock === 'low' ? 'low' : 'ok';"
        new_stock = (
            "const stockClass = p.stock === 'out' ? 'out' : (p.stock === 'low' ? 'low' : 'ok');\n"
            "          const variantsList = getProductVariants(p);\n"
            "          const minPrice = variantsList.length ? Math.min(...variantsList.map(v => v.price)) : offer.price;\n"
            "          const showFrom = variantsList.length > 1 && minPrice < offer.price;"
        )
        if old_stock in raw:
            raw = raw.replace(old_stock, new_stock, 1)
            changed = True

        old_footer = """                <div class="card-footer">
                  <div class="card-price">${formatPrice(offer.price)}</div>
                  <button type="button" class="btn-primary" data-add-cart="${escapeHTML(p.id)}">В корзину</button>
                </div>"""
        new_footer = """                <div class="card-footer">
                  <div class="card-price-wrap">
                    <div class="card-price">${formatPrice(offer.price)}</div>
                    ${showFrom ? `<span class="card-price-from">от ${formatPrice(minPrice)}</span>` : ''}
                  </div>
                  ${p.stock === 'out'
                    ? `<button type="button" class="btn-out-of-stock" data-open-product="${escapeHTML(p.id)}">Уточнить</button>`
                    : `<button type="button" class="btn-primary" data-add-cart="${escapeHTML(p.id)}">В корзину</button>`}
                </div>"""
        if old_footer in raw:
            raw = raw.replace(old_footer, new_footer, 1)
            changed = True

    if 'history.replaceState' not in raw and "openOverlay('product-modal');" in raw:
        raw = raw.replace(
            "renderProductModal(openProd.dataset.openProduct);\n            openOverlay('product-modal');",
            "renderProductModal(openProd.dataset.openProduct);\n            history.replaceState(null, '', '#' + encodeURIComponent(openProd.dataset.openProduct));\n            openOverlay('product-modal');",
            1,
        )
        boot_anchor = "initEvents();"
        hash_loader = (
            "initEvents();\n"
            "        const initHash = decodeURIComponent((location.hash || '').slice(1));\n"
            "        if (initHash && getProductById(initHash)) { renderProductModal(initHash); openOverlay('product-modal'); }"
        )
        if boot_anchor in raw:
            raw = raw.replace(boot_anchor, hash_loader, 1)
            changed = True

    if changed:
        INDEX_PATH.write_text(raw, encoding="utf-8")
        print("✓ index.html обновлён")
    else:
        print("• index.html уже обновлён или структура отличается")

if __name__ == "__main__":
    patch_css()
    patch_html()
