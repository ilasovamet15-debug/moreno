/**
 * MORENO PARFUM — Cloudflare Worker для приёма и Telegram-модерации отзывов.
 *
 * Привязки (wrangler.jsonc):
 *   - env.ASSETS      — статика из ./site
 *   - env.REVIEWS_KV  — KV Namespace MORENO_REVIEWS
 *
 * Секреты (Cloudflare -> moreno -> Settings -> Variables and secrets):
 *   - env.REVIEWS_BOT_TOKEN — токен Telegram-бота для отзывов
 *   - env.ADMIN_CHAT_ID     — Telegram ID администратора (5264949549)
 *   - env.WEBHOOK_SECRET    — случайная строка для проверки webhook Telegram
 */

const APPROVED_KEY = 'approved_reviews';
const PENDING_PREFIX = 'pending:';
const PHOTO_PREFIX = 'photo:';
const RATE_PREFIX = 'rl:';
const MAX_PHOTO_BYTES = 600 * 1024;
const PENDING_TTL_SEC = 14 * 24 * 3600; // 14 дней

function jsonResponse(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...extraHeaders,
    },
  });
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function cleanText(str, maxLen) {
  return String(str ?? '')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\u200B-\u200D\uFEFF]/g, '')
    .replace(/\r\n?/g, '\n')
    .trim()
    .slice(0, maxLen);
}

function decodeBase64ToBytes(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  return bytes;
}

function parseDataUrl(dataUrl) {
  if (typeof dataUrl !== 'string' || !dataUrl) return null;
  const m = dataUrl.match(/^data:(image\/(?:webp|jpeg|png));base64,([A-Za-z0-9+/=]+)$/);
  if (!m) return null;
  const contentType = m[1];
  const bytes = decodeBase64ToBytes(m[2]);
  if (!bytes.byteLength || bytes.byteLength > MAX_PHOTO_BYTES) return null;
  return { contentType, bytes };
}

function formatReviewTgHtml(rev, statusLine = '') {
  const r = Math.min(5, Math.max(1, Number(rev.rating) || 5));
  const stars = '★'.repeat(r) + '☆'.repeat(5 - r);
  const prodPart = rev.productName
    ? `• Аромат: <b>${escapeHtml(rev.productName)}</b>${rev.volume ? ` (${escapeHtml(rev.volume)})` : ''}\n`
    : (rev.volume ? `• Формат: ${escapeHtml(rev.volume)}\n` : '');
  const body =
    `⭐ <b>Отзыв с сайта MORENO PARFUM</b>\n\n` +
    `• Имя: <b>${escapeHtml(rev.author)}</b>\n` +
    `• Оценка: ${stars} (${r}/5)\n` +
    `${prodPart}` +
    `• Текст: ${escapeHtml(rev.text)}\n` +
    `• ID: <code>${escapeHtml(rev.id)}</code>` +
    (statusLine ? `\n\n${statusLine}` : '');
  return body.slice(0, 1000);
}

async function tgApi(env, method, payload, isFormData = false) {
  const url = `https://api.telegram.org/bot${env.REVIEWS_BOT_TOKEN}/${method}`;
  const init = isFormData
    ? { method: 'POST', body: payload }
    : {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      };
  const res = await fetch(url, init);
  const data = await res.json().catch(() => ({ ok: false }));
  if (!res.ok || !data.ok) {
    throw new Error(`Telegram ${method} failed: ${data.description || res.status}`);
  }
  return data.result;
}

async function getApprovedReviews(env) {
  const raw = await env.REVIEWS_KV.get(APPROVED_KEY, 'json');
  return Array.isArray(raw) ? raw : [];
}

async function saveApprovedReviews(env, list) {
  await env.REVIEWS_KV.put(APPROVED_KEY, JSON.stringify(list));
}

async function handleGetReviews(env) {
  const reviews = await getApprovedReviews(env);
  return jsonResponse({ reviews });
}

async function handleGetPhoto(env, photoId) {
  if (!/^[a-z0-9_-]{4,64}$/i.test(photoId)) {
    return new Response('Not found', { status: 404 });
  }
  const { value, metadata } = await env.REVIEWS_KV.getWithMetadata(
    `${PHOTO_PREFIX}${photoId}`,
    { type: 'arrayBuffer' }
  );
  if (!value) {
    return new Response('Not found', { status: 404 });
  }
  return new Response(value, {
    status: 200,
    headers: {
      'Content-Type': (metadata && metadata.contentType) || 'image/webp',
      'Cache-Control': 'public, max-age=31536000, immutable',
    },
  });
}

async function handlePostReview(request, env) {
  if (!env.REVIEWS_KV || !env.REVIEWS_BOT_TOKEN || !env.ADMIN_CHAT_ID) {
    return jsonResponse(
      { ok: false, error: 'Сервис отзывов ещё настраивается. Попробуйте чуть позже.' },
      503
    );
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return jsonResponse({ ok: false, error: 'Некорректный формат запроса.' }, 400);
  }

  // Скрытое поле-ловушка от спам-ботов
  if (body && typeof body.website === 'string' && body.website.trim()) {
    return jsonResponse({ ok: true, id: 'ok' }, 201);
  }

  const author = cleanText(body?.author, 60);
  const text = cleanText(body?.text, 800);
  const rating = Math.min(5, Math.max(1, Math.round(Number(body?.rating) || 5)));
  const productId = cleanText(body?.productId, 80).replace(/[^a-z0-9_-]/gi, '');
  const productName = cleanText(body?.productName, 120);
  const volume = cleanText(body?.volume, 40);

  if (author.length < 2) {
    return jsonResponse({ ok: false, error: 'Введите имя (минимум 2 символа).' }, 400);
  }
  if (text.length < 5) {
    return jsonResponse({ ok: false, error: 'Напишите отзыв (минимум 5 символов).' }, 400);
  }

  // Простой антиспам по IP: не чаще 1 отзыва в 60 секунд
  const ip = request.headers.get('CF-Connecting-IP') || 'unknown';
  const rlKey = `${RATE_PREFIX}${ip}`;
  if (await env.REVIEWS_KV.get(rlKey)) {
    return jsonResponse(
      { ok: false, error: 'Вы недавно уже отправили отзыв. Подождите минуту.' },
      429
    );
  }

  const photoObj = body?.photoDataUrl ? parseDataUrl(body.photoDataUrl) : null;
  if (body?.photoDataUrl && !photoObj) {
    return jsonResponse(
      { ok: false, error: 'Фото слишком большое или неподдерживаемый формат (JPG/PNG/WebP).' },
      400
    );
  }

  const rand = Math.random().toString(36).slice(2, 7);
  const reviewId = `rev-${Date.now()}-${rand}`;
  const mskNow = new Date(Date.now() + 3 * 3600 * 1000);
  const dateStr = mskNow.toISOString().slice(0, 10);

  const review = {
    id: reviewId,
    author,
    rating,
    date: dateStr,
    productId,
    productName,
    volume,
    text,
    photo: photoObj ? `/api/review-photo/${reviewId}` : '',
    verified: true,
  };

  if (photoObj) {
    await env.REVIEWS_KV.put(`${PHOTO_PREFIX}${reviewId}`, photoObj.bytes, {
      expirationTtl: PENDING_TTL_SEC,
      metadata: { contentType: photoObj.contentType },
    });
  }
  await env.REVIEWS_KV.put(`${PENDING_PREFIX}${reviewId}`, JSON.stringify(review), {
    expirationTtl: PENDING_TTL_SEC,
  });
  await env.REVIEWS_KV.put(rlKey, '1', { expirationTtl: 60 });

  const keyboard = {
    inline_keyboard: [
      [
        { text: '✅ Одобрить', callback_data: `approve:${reviewId}` },
        { text: '❌ Отклонить', callback_data: `reject:${reviewId}` },
      ],
    ],
  };

  try {
    const captionHtml = formatReviewTgHtml(review, '⏳ <i>Ожидает модерации</i>');
    if (photoObj) {
      const ext = photoObj.contentType === 'image/png' ? 'png' : (photoObj.contentType === 'image/webp' ? 'webp' : 'jpg');
      const fd = new FormData();
      fd.append('chat_id', String(env.ADMIN_CHAT_ID));
      fd.append('photo', new Blob([photoObj.bytes], { type: photoObj.contentType }), `${reviewId}.${ext}`);
      fd.append('caption', captionHtml);
      fd.append('parse_mode', 'HTML');
      fd.append('reply_markup', JSON.stringify(keyboard));
      await tgApi(env, 'sendPhoto', fd, true);
    } else {
      await tgApi(env, 'sendMessage', {
        chat_id: String(env.ADMIN_CHAT_ID),
        text: captionHtml,
        parse_mode: 'HTML',
        reply_markup: keyboard,
      });
    }
  } catch (err) {
    return jsonResponse(
      { ok: false, error: 'Не удалось доставить отзыв модератору. Попробуйте позже.' },
      502
    );
  }

  return jsonResponse({ ok: true, id: reviewId }, 201);
}

async function editModerationMsg(env, msg, htmlText, replyMarkup = { inline_keyboard: [] }) {
  const hasPhoto = Array.isArray(msg?.photo) && msg.photo.length > 0;
  if (hasPhoto) {
    await tgApi(env, 'editMessageCaption', {
      chat_id: msg.chat.id,
      message_id: msg.message_id,
      caption: htmlText,
      parse_mode: 'HTML',
      reply_markup: replyMarkup,
    }).catch(() => {});
  } else {
    await tgApi(env, 'editMessageText', {
      chat_id: msg.chat.id,
      message_id: msg.message_id,
      text: htmlText,
      parse_mode: 'HTML',
      reply_markup: replyMarkup,
    }).catch(() => {});
  }
}

async function handleTgWebhook(request, env) {
  if (env.WEBHOOK_SECRET) {
    const headerSecret = request.headers.get('X-Telegram-Bot-Api-Secret-Token') || '';
    if (headerSecret !== env.WEBHOOK_SECRET) {
      return new Response('Forbidden', { status: 403 });
    }
  }

  const update = await request.json().catch(() => null);
  if (!update) return new Response('OK', { status: 200 });

  const adminId = String(env.ADMIN_CHAT_ID || '');

  // Обработка нажатий кнопок Одобрить / Отклонить / Удалить
  if (update.callback_query) {
    const cb = update.callback_query;
    if (adminId && String(cb.from?.id) !== adminId) {
      await tgApi(env, 'answerCallbackQuery', {
        callback_query_id: cb.id,
        text: '⛔ Нет доступа',
        show_alert: true,
      }).catch(() => {});
      return new Response('OK', { status: 200 });
    }

    const [action, reviewId] = String(cb.data || '').split(':');
    if (!reviewId) return new Response('OK', { status: 200 });

    if (action === 'approve') {
      const pending = await env.REVIEWS_KV.get(`${PENDING_PREFIX}${reviewId}`, 'json');
      const approved = await getApprovedReviews(env);
      let targetRev = pending || approved.find((r) => r.id === reviewId);

      if (!targetRev) {
        await tgApi(env, 'answerCallbackQuery', {
          callback_query_id: cb.id,
          text: 'Отзыв уже удалён или устарел',
          show_alert: true,
        }).catch(() => {});
        return new Response('OK', { status: 200 });
      }

      if (pending) {
        // Сохраняем фото на постоянной основе (убираем TTL)
        if (pending.photo) {
          const ph = await env.REVIEWS_KV.getWithMetadata(`${PHOTO_PREFIX}${reviewId}`, { type: 'arrayBuffer' });
          if (ph && ph.value) {
            await env.REVIEWS_KV.put(`${PHOTO_PREFIX}${reviewId}`, ph.value, {
              metadata: ph.metadata || { contentType: 'image/webp' },
            });
          }
        }
        const nextList = [pending, ...approved.filter((r) => r.id !== reviewId)];
        await saveApprovedReviews(env, nextList);
        await env.REVIEWS_KV.delete(`${PENDING_PREFIX}${reviewId}`);
      }

      await tgApi(env, 'answerCallbackQuery', {
        callback_query_id: cb.id,
        text: '✅ Опубликовано на сайте!',
      }).catch(() => {});

      await editModerationMsg(
        env,
        cb.message,
        formatReviewTgHtml(targetRev, '✅ <b>ОДОБРЕНО и опубликовано на сайте</b>'),
        {
          inline_keyboard: [[{ text: '🗑 Удалить с сайта', callback_data: `delete:${reviewId}` }]],
        }
      );
      return new Response('OK', { status: 200 });
    }

    if (action === 'reject') {
      const pending = await env.REVIEWS_KV.get(`${PENDING_PREFIX}${reviewId}`, 'json');
      await env.REVIEWS_KV.delete(`${PENDING_PREFIX}${reviewId}`);
      await env.REVIEWS_KV.delete(`${PHOTO_PREFIX}${reviewId}`);

      await tgApi(env, 'answerCallbackQuery', {
        callback_query_id: cb.id,
        text: '❌ Отзыв отклонён',
      }).catch(() => {});

      const txt = pending
        ? formatReviewTgHtml(pending, '❌ <b>ОТКЛОНЕНО</b>')
        : `❌ Отзыв <code>${escapeHtml(reviewId)}</code> отклонён.`;
      await editModerationMsg(env, cb.message, txt);
      return new Response('OK', { status: 200 });
    }

    if (action === 'delete') {
      const approved = await getApprovedReviews(env);
      const removed = approved.find((r) => r.id === reviewId);
      const nextList = approved.filter((r) => r.id !== reviewId);
      if (nextList.length !== approved.length) {
        await saveApprovedReviews(env, nextList);
      }
      await env.REVIEWS_KV.delete(`${PHOTO_PREFIX}${reviewId}`);

      await tgApi(env, 'answerCallbackQuery', {
        callback_query_id: cb.id,
        text: '🗑 Удалено с сайта',
      }).catch(() => {});

      const txt = removed
        ? formatReviewTgHtml(removed, '🗑 <b>УДАЛЕНО С САЙТА</b>')
        : `🗑 Отзыв <code>${escapeHtml(reviewId)}</code> удалён с сайта.`;
      await editModerationMsg(env, cb.message, txt);
      return new Response('OK', { status: 200 });
    }
  }

  // Простые команды администратора в боте модерации
  if (update.message && update.message.text && (!adminId || String(update.message.from?.id) === adminId)) {
    const text = update.message.text.trim();
    const chatId = update.message.chat.id;

    if (text.startsWith('/start') || text.startsWith('/help')) {
      await tgApi(env, 'sendMessage', {
        chat_id: chatId,
        parse_mode: 'HTML',
        text:
          '✨ <b>Бот модерации отзывов MORENO PARFUM</b>\n\n' +
          'Новые отзывы с сайта будут приходить сюда с кнопками <b>✅ Одобрить</b> и <b>❌ Отклонить</b>.\n\n' +
          '<b>Команды:</b>\n' +
          '/reviews — опубликованные отзывы на сайте\n' +
          '/delreview <code>id</code> — удалить отзыв с сайта',
      }).catch(() => {});
    } else if (text.startsWith('/reviews')) {
      const approved = await getApprovedReviews(env);
      if (!approved.length) {
        await tgApi(env, 'sendMessage', { chat_id: chatId, text: 'На сайте пока нет опубликованных отзывов.' }).catch(() => {});
      } else {
        const lines = [`<b>Опубликованные отзывы (${approved.length} шт.):</b>\n`];
        approved.slice(0, 25).forEach((r, i) => {
          const stars = '★'.repeat(Math.min(5, Math.max(1, Number(r.rating) || 5)));
          const prod = r.productName ? ` • ${escapeHtml(r.productName)}` : '';
          lines.push(
            `${i + 1}. ${r.photo ? '📷 ' : ''}<b>${escapeHtml(r.author)}</b> ${stars}${prod}\n` +
            `   «${escapeHtml(String(r.text || '').slice(0, 90))}»\n` +
            `   <code>/delreview ${escapeHtml(r.id)}</code>`
          );
        });
        await tgApi(env, 'sendMessage', {
          chat_id: chatId,
          parse_mode: 'HTML',
          text: lines.join('\n').slice(0, 3900),
        }).catch(() => {});
      }
    } else if (text.startsWith('/delreview')) {
      const rid = text.split(/\s+/, 2)[1]?.trim();
      if (!rid) {
        await tgApi(env, 'sendMessage', {
          chat_id: chatId,
          parse_mode: 'HTML',
          text: 'Укажите ID: <code>/delreview rev-...</code>',
        }).catch(() => {});
      } else {
        const approved = await getApprovedReviews(env);
        const nextList = approved.filter((r) => r.id !== rid);
        if (nextList.length === approved.length) {
          await tgApi(env, 'sendMessage', {
            chat_id: chatId,
            parse_mode: 'HTML',
            text: `❌ Отзыв <code>${escapeHtml(rid)}</code> не найден.`,
          }).catch(() => {});
        } else {
          await saveApprovedReviews(env, nextList);
          await env.REVIEWS_KV.delete(`${PHOTO_PREFIX}${rid}`);
          await tgApi(env, 'sendMessage', {
            chat_id: chatId,
            parse_mode: 'HTML',
            text: `🗑 Отзыв <code>${escapeHtml(rid)}</code> удалён с сайта.`,
          }).catch(() => {});
        }
      }
    }
  }

  return new Response('OK', { status: 200 });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (path === '/api/reviews') {
      if (request.method === 'GET') return handleGetReviews(env);
      if (request.method === 'POST') return handlePostReview(request, env);
      return new Response('Method Not Allowed', { status: 405 });
    }

    if (path.startsWith('/api/review-photo/') && request.method === 'GET') {
      const photoId = decodeURIComponent(path.slice('/api/review-photo/'.length));
      return handleGetPhoto(env, photoId);
    }

    if (path === '/api/tg-webhook' && request.method === 'POST') {
      return handleTgWebhook(request, env);
    }

    return env.ASSETS.fetch(request);
  },
};
