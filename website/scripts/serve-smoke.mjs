// Serve the combined Docusaurus/MkDocs artifact with the real Pages prefix.
import {createReadStream} from 'node:fs';
import {createServer} from 'node:http';
import {readFile, stat} from 'node:fs/promises';
import {resolve, sep, extname} from 'node:path';
import {fileURLToPath} from 'node:url';

const root = process.env.SITE_SMOKE_ROOT ?? fileURLToPath(new URL('../../site/', import.meta.url));
const prefix = '/OptPilot/';
const types = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript',
  '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml',
  '.webp': 'image/webp', '.png': 'image/png', '.jpg': 'image/jpeg',
  '.woff2': 'font/woff2', '.vtt': 'text/vtt', '.mp4': 'video/mp4', '.webm': 'video/webm'};
await stat(resolve(root, 'index.html')); // Fail immediately for a missing build.
createServer(async (request, response) => {
  try {
    const url = new URL(request.url, 'http://127.0.0.1');
    if (!url.pathname.startsWith(prefix)) throw new Error('Outside site');
    const path = resolve(root, decodeURIComponent(url.pathname.slice(prefix.length)));
    if (path !== resolve(root) && !path.startsWith(resolve(root) + sep)) throw new Error('Outside site');
    let file = path;
    const info = await stat(path).catch(() => null);
    if (info?.isDirectory()) {
      if (!url.pathname.endsWith('/')) {
        response.writeHead(302, {Location: url.pathname + '/' + url.search});
        response.end();
        return;
      }
      file = resolve(path, 'index.html');
    } else if (!info && !extname(path)) {
      file = path + '.html';
    }
    const type = types[extname(file)] ?? 'application/octet-stream';
    if (type.startsWith('video/')) {
      // Browser seeking needs byte ranges, including the initial bytes=0- request.
      const {size} = await stat(file);
      const range = /^bytes=(\d+)-(\d*)$/.exec(request.headers.range ?? '');
      const start = range ? Number(range[1]) : 0;
      const end = range?.[2] ? Math.min(Number(range[2]), size - 1) : size - 1;
      if (start > end) {
        response.writeHead(416, {'Content-Range': `bytes */${size}`});
        response.end();
        return;
      }
      if (range) response.setHeader('Content-Range', `bytes ${start}-${end}/${size}`);
      response.writeHead(range ? 206 : 200, {
        'Accept-Ranges': 'bytes', 'Content-Type': type, 'Content-Length': end - start + 1,
      });
      if (request.method === 'HEAD') return response.end();
      const stream = createReadStream(file, {start, end});
      response.once('close', () => stream.destroy());
      stream.on('error', err => response.destroy(err)).pipe(response);
      return;
    }
    const body = await readFile(file);
    response.writeHead(200, {'Content-Type': type});
    response.end(body);
  } catch {
    response.writeHead(404);
    response.end('Not found');
  }
}).listen(Number(process.env.SITE_SMOKE_PORT ?? 4173), '127.0.0.1');
