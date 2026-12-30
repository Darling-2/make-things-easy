'use strict';

const http = require('node:http');
const https = require('node:https');

const MAX_RESPONSE_BYTES = 8 * 1024 * 1024;
const DEFAULT_TIMEOUT_MS = 30000;

function request({ baseUrl, token, method = 'GET', path: reqPath, body, timeoutMs = DEFAULT_TIMEOUT_MS }) {
  return new Promise((resolve) => {
    let url;
    try {
      if (typeof reqPath !== 'string' || !/^\/api\/[A-Za-z0-9_./?=&%-]*$/.test(reqPath)) {
        resolve({ ok: false, status: 0, data: null, error: '非法接口路径' });
        return;
      }
      if (reqPath.includes('..')) {
        resolve({ ok: false, status: 0, data: null, error: '非法接口路径' });
        return;
      }
      url = new URL(reqPath, baseUrl);
      if (token) url.searchParams.set('t', token);
    } catch (err) {
      resolve({ ok: false, status: 0, data: null, error: err.message });
      return;
    }

    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const headers = { Accept: 'application/json' };
    if (payload) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = payload.length;
    }
    const transport = url.protocol === 'https:' ? https : http;
    const req = transport.request(
      {
        protocol: url.protocol,
        hostname: url.hostname,
        port: url.port,
        path: `${url.pathname}${url.search}`,
        method,
        headers,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        let total = 0;
        res.on('data', (chunk) => {
          total += chunk.length;
          if (total <= MAX_RESPONSE_BYTES) chunks.push(chunk);
        });
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          let data = null;
          if (text) {
            try {
              data = JSON.parse(text);
            } catch {
              data = { raw: text.slice(0, 4000) };
            }
          }
          const ok = res.statusCode >= 200 && res.statusCode < 300;
          const why = data && (data.why || data.error);
          resolve({
            ok,
            status: res.statusCode,
            data,
            error: ok ? '' : String(why || `HTTP ${res.statusCode}`),
          });
        });
      },
    );
    req.on('timeout', () => req.destroy(new Error('请求超时')));
    req.on('error', (err) => resolve({ ok: false, status: 0, data: null, error: err.message }));
    if (payload) req.write(payload);
    req.end();
  });
}

module.exports = { request };
