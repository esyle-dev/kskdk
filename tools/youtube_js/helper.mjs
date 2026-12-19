import readline from 'node:readline';
import { Innertube } from 'youtubei.js';

function textOf(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (typeof node.simpleText === 'string') return node.simpleText;
  if (Array.isArray(node.runs)) return node.runs.map((r) => r && r.text ? r.text : '').join('');
  if (typeof node.text === 'string') return node.text;
  if (typeof node.content === 'string') return node.content;
  return '';
}

function parseDuration(node) {
  if (typeof node === 'number' && Number.isFinite(node)) return Math.max(0, Math.floor(node));
  const text = textOf(node).trim();
  if (!text) return 0;
  if (/^\d+$/.test(text)) return parseInt(text, 10);
  const parts = text.split(':').map((p) => parseInt(p, 10));
  if (!parts.length || parts.some((n) => Number.isNaN(n))) return 0;
  return parts.reduce((acc, value) => acc * 60 + value, 0);
}

function pickThumb(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (typeof node.url === 'string') return node.url;
  if (Array.isArray(node.thumbnails) && node.thumbnails.length) {
    return node.thumbnails[node.thumbnails.length - 1].url || '';
  }
  return '';
}

function collect(node, out, seen) {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const value of node) collect(value, out, seen);
    return;
  }
  for (const key of ['videoRenderer', 'compactVideoRenderer', 'gridVideoRenderer']) {
    const vr = node[key];
    if (!vr || typeof vr !== 'object') continue;
    const id = typeof vr.videoId === 'string' ? vr.videoId : '';
    if (!/^[A-Za-z0-9_-]{11}$/.test(id) || seen.has(id)) continue;
    seen.add(id);
    const uploader = textOf(vr.ownerText) || textOf(vr.longBylineText)
      || textOf(vr.shortBylineText) || textOf(vr.channelThumbnailSupportedRenderers);
    out.push({
      id,
      title: textOf(vr.title),
      uploader,
      duration: parseDuration(vr.lengthText || vr.lengthSeconds),
      thumbnail: pickThumb(vr.thumbnail),
    });
    if (out.length > 100) return;
  }
  for (const value of Object.values(node)) {
    if (value && typeof value === 'object') collect(value, out, seen);
    if (out.length > 100) return;
  }
}

let yt;
try {
  yt = await Innertube.create({
    retrieve_player: false,
    generate_session_locally: true,
    retrieve_innertube_config: false,
    lang: 'ru',
    location: 'RU',
  });
  try {
    await yt.actions.execute('/search', { query: 'music' });
  } catch {}
  process.stdout.write(JSON.stringify({ ready: true }) + '\n');
} catch (error) {
  process.stdout.write(JSON.stringify({ error: String(error && error.message || error), items: [] }) + '\n');
  process.exit(1);
}

async function runSearch(query, limit) {
  try {
    const response = await yt.actions.execute('/search', { query });
    const data = response && response.data ? response.data : response;
    const items = [];
    collect(data, items, new Set());
    return { items: items.slice(0, Math.max(1, Math.min(limit || 20, 50))) };
  } catch (error) {
    return { error: String(error && error.message || error), items: [] };
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const rawLine of rl) {
  const line = rawLine.trim();
  if (!line) continue;
  if (line === '--quit') break;
  let query = '';
  let limit = 20;
  try {
    const [encoded, lim] = line.split('\t');
    query = Buffer.from(encoded, 'base64').toString('utf8');
    if (lim) limit = parseInt(lim, 10) || 20;
  } catch {
    process.stdout.write(JSON.stringify({ error: 'bad request', items: [] }) + '\n');
    continue;
  }
  if (!query.trim()) {
    process.stdout.write(JSON.stringify({ items: [] }) + '\n');
    continue;
  }
  const result = await runSearch(query, limit);
  process.stdout.write(JSON.stringify(result) + '\n');
}
process.exit(0);
