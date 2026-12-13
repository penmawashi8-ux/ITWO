// POST /api/photo        JPEG を保存して写真IDを返す
// GET  /api/photo?p=PID  写真を返す（中身は変わらないので長くキャッシュする）
import { get, put } from '@vercel/blob';
import { PHOTO_ID, json, photoKey } from './_lib.js';

export async function POST(request) {
  const buf = new Uint8Array(await request.arrayBuffer());
  if (buf.length < 100 || buf.length > 400_000) return json({ error: 'bad size' }, 413);
  if (buf[0] !== 0xff || buf[1] !== 0xd8) return json({ error: 'jpeg only' }, 415);
  const pid = crypto.randomUUID().replace(/-/g, '') + crypto.randomUUID().replace(/-/g, '').slice(0, 8);
  try {
    await put(photoKey(pid), buf, { access: 'private', contentType: 'image/jpeg', addRandomSuffix: false });
    return json({ pid });
  } catch (e) {
    console.error(e);
    return json({ error: 'upload failed' }, 500);
  }
}

export async function GET(request) {
  const pid = new URL(request.url).searchParams.get('p') || '';
  if (!PHOTO_ID.test(pid)) return json({ error: 'bad photo id' }, 400);
  try {
    const r = await get(photoKey(pid), { access: 'private', ifNoneMatch: request.headers.get('if-none-match') || undefined });
    if (!r) return json({ error: 'not found' }, 404);
    const headers = { etag: r.blob.etag, 'cache-control': 'private, max-age=31536000, immutable' };
    if (r.statusCode === 304) return new Response(null, { status: 304, headers });
    return new Response(r.stream, { headers: { ...headers, 'content-type': 'image/jpeg', 'x-content-type-options': 'nosniff' } });
  } catch (e) {
    console.error(e);
    return json({ error: 'read failed' }, 500);
  }
}
