// 共有リストの保存・読み込み（Vercel Blob の非公開ストアを使う）
import { get, put, BlobPreconditionFailedError } from '@vercel/blob';

export const LIST_ID = /^[A-Za-z0-9]{20,40}$/;   // 共有リストのID（推測できない長さ）
export const PHOTO_ID = /^[A-Za-z0-9]{20,40}$/;  // 写真のID
const ITEM_ID = /^[A-Za-z0-9]{6,40}$/;
const MAX_ITEMS = 2000;

export const json = (obj, status = 200, headers = {}) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', ...headers },
  });

const listKey = (id) => `lists/${id}/data.json`;
export const photoKey = (pid) => `photos/${pid}.jpg`;

// 共有リストを読む。etag を渡すと、変わっていなければ notModified を返す
export async function readList(id, etag) {
  const r = await get(listKey(id), { access: 'private', useCache: false, ifNoneMatch: etag || undefined });
  if (!r) return { data: null, etag: null };
  if (r.statusCode === 304) return { notModified: true, etag: r.blob.etag };
  const text = await new Response(r.stream).text();
  return { data: JSON.parse(text), etag: r.blob.etag };
}

const str = (v, n) => (typeof v === 'string' ? v.slice(0, n) : '');
const num = (v) => (Number.isFinite(v) ? Math.floor(v) : 0);

// 受け取った食品データを、決まった形・長さに整える
export function cleanItem(it) {
  if (!it || typeof it !== 'object' || !ITEM_ID.test(it.id)) return null;
  return {
    id: it.id,
    name: str(it.name, 80),
    exp: /^\d{4}-\d{2}-\d{2}$/.test(it.exp) ? it.exp : '',
    kind: it.kind === '消費期限' ? '消費期限' : '賞味期限',
    cat: str(it.cat, 20),
    qty: Math.max(1, Math.min(999, parseInt(it.qty, 10) || 1)),
    state: ['active', 'eaten', 'tossed'].includes(it.state) ? it.state : 'active',
    createdAt: num(it.createdAt),
    doneAt: num(it.doneAt),
    updatedAt: num(it.updatedAt),
    pid: typeof it.pid === 'string' && PHOTO_ID.test(it.pid) ? it.pid : '',
  };
}

// 変更（追加・更新・削除）をリストに当てはめる。新しい更新だけを採用する
export function applyOps(data, ops) {
  for (const op of ops) {
    if (!op || typeof op !== 'object') continue;
    if (op.t === 'put') {
      const it = cleanItem(op.item);
      if (!it) continue;
      const gone = data.deleted[it.id];
      if (gone && gone >= it.updatedAt) continue; // 削除のあとに届いた古い更新は無視
      const cur = data.items[it.id];
      if (cur && cur.updatedAt > it.updatedAt) continue;
      if (!cur && Object.keys(data.items).length >= MAX_ITEMS) continue;
      data.items[it.id] = it;
    } else if (op.t === 'del' && typeof op.id === 'string' && ITEM_ID.test(op.id)) {
      const at = num(op.at) || Date.now();
      const cur = data.items[op.id];
      if (cur && cur.updatedAt > at) continue;
      delete data.items[op.id];
      data.deleted[op.id] = at;
    }
  }
  // 削除の記録は60日で消す
  const limit = Date.now() - 60 * 864e5;
  for (const [k, at] of Object.entries(data.deleted)) if (at < limit) delete data.deleted[k];
  data.updated = Date.now();
  return data;
}

// 同時に書き込まれても壊れないよう、ETag を確かめてから書く（ぶつかったら読み直してやり直す）
export async function writeOps(id, ops) {
  for (let i = 0; i < 6; i++) {
    const cur = await readList(id);
    const data = applyOps(cur.data || { v: 1, items: {}, deleted: {} }, ops);
    try {
      const res = await put(listKey(id), JSON.stringify(data), {
        access: 'private',
        contentType: 'application/json',
        addRandomSuffix: false,
        cacheControlMaxAge: 60,
        // 既存なら ETag 一致のときだけ上書き、新規なら「まだ無いときだけ」作る
        ...(cur.etag ? { allowOverwrite: true, ifMatch: cur.etag } : { allowOverwrite: false }),
      });
      return { data, etag: res.etag };
    } catch (e) {
      // 競合（他の人が先に書いた / 同時に新規作成された）なら読み直してやり直す
      if (e instanceof BlobPreconditionFailedError || (!cur.etag && i < 5)) {
        await new Promise((r) => setTimeout(r, 40 * 2 ** i + Math.random() * 40));
        continue;
      }
      throw e;
    }
  }
  return null;
}
