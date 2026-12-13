// GET  /api/list?l=ID          共有リストを読む（If-None-Match で変更がなければ 304）
// POST /api/list?l=ID {ops:[]} 変更を書き込み、最新のリストを返す
import { LIST_ID, json, readList, writeOps } from './_lib.js';

const pub = (d) => ({ items: d?.items || {}, deleted: d?.deleted || {}, updated: d?.updated || 0 });

export async function GET(request) {
  const id = new URL(request.url).searchParams.get('l') || '';
  if (!LIST_ID.test(id)) return json({ error: 'bad list id' }, 400);
  try {
    const r = await readList(id, request.headers.get('if-none-match'));
    if (r.notModified) return new Response(null, { status: 304, headers: { etag: r.etag, 'cache-control': 'no-store' } });
    return json(pub(r.data), 200, r.etag ? { etag: r.etag } : {});
  } catch (e) {
    console.error(e);
    return json({ error: 'read failed' }, 500);
  }
}

export async function POST(request) {
  const id = new URL(request.url).searchParams.get('l') || '';
  if (!LIST_ID.test(id)) return json({ error: 'bad list id' }, 400);
  const text = await request.text();
  if (text.length > 300_000) return json({ error: 'too large' }, 413);
  let body;
  try { body = JSON.parse(text); } catch { return json({ error: 'bad json' }, 400); }
  const ops = Array.isArray(body?.ops) ? body.ops.slice(0, 500) : [];
  try {
    const r = await writeOps(id, ops);
    if (!r) return json({ error: 'busy' }, 503);
    return json(pub(r.data), 200, { etag: r.etag });
  } catch (e) {
    console.error(e);
    return json({ error: 'write failed' }, 500);
  }
}
