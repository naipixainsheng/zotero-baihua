#!/usr/bin/env node
/**
 * 本机 WorkBuddy 桥接（只监听 127.0.0.1）。
 *
 * 白话工具箱的翻译引擎与批注脚本只会说 OpenAI 兼容协议；而 WorkBuddy 的
 * 额度挂在 DSH 插件自己的登录态上，上游只收流式请求。这个小桥负责：
 *   - 直接复用 dsh-connect-workbuddy 的 CredentialStore 读取/续期登录态；
 *   - 把上游流式响应聚合成非流式 JSON（翻译/批注都用非流式）；
 *   - 客户端要流式时原样透传。
 *
 * 密钥只在内存里，不写文件、不打印、不返回给前端；每次启动由
 * 白话工具箱生成一个随机令牌（环境变量 ZB_BRIDGE_TOKEN）来保护聊天接口。
 */
import http from 'node:http';
import crypto from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { randomUUID } from 'node:crypto';

function argValue(name, fallback = '') {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const port = Number(argValue('--port', '0'));
const pluginEntry = argValue('--plugin', process.env.ZB_WB_PLUGIN || '');
const parentPid = Number(argValue('--parent-pid', '0'));
const bridgeToken = process.env.ZB_BRIDGE_TOKEN || '';
const MAX_BODY = 32 * 1024 * 1024;
const REQUEST_TIMEOUT_MS = 25 * 60 * 1000;

if (!port || !pluginEntry) {
  console.error('[wb-bridge] 用法: node wb_bridge.mjs --port <本机端口> --plugin <dsh-connect-workbuddy/lib/index.js>');
  process.exit(2);
}

let plugin;
try {
  plugin = await import(pathToFileURL(pluginEntry).href);
} catch (err) {
  console.error('[wb-bridge] 加载 DSH WorkBuddy 插件失败：', err && err.message ? err.message : err);
  process.exit(2);
}
const { WorkBuddyCredentialStore, WorkBuddyUpstreamClient, prepareChatBody } = plugin;
if (!WorkBuddyCredentialStore || !WorkBuddyUpstreamClient || typeof prepareChatBody !== 'function') {
  console.error('[wb-bridge] DSH WorkBuddy 插件缺少所需接口（版本可能不兼容）');
  process.exit(2);
}

const upstreamClient = new WorkBuddyUpstreamClient();

function makeStore(region) {
  return new WorkBuddyCredentialStore({
    region,
    refresh: (credential) => upstreamClient.refreshToken(credential),
  });
}

const REGIONS = {
  cn: {
    label: 'WorkBuddy 国内版',
    route: '/wb/v1/chat/completions',
    store: makeStore('cn'),
  },
  global: {
    label: 'WorkBuddy 国际版',
    route: '/wbg/v1/chat/completions',
    store: makeStore('global'),
  },
};

let healthCache = { at: 0, value: null };
const HEALTH_TTL_MS = 2500;

async function regionHealth(rec, force) {
  let st = null;
  try {
    st = await rec.store.status();
  } catch (err) {
    st = null;
  }
  const signedIn = !!(st && st.state === 'signed-in');
  return {
    signedIn,
    source: signedIn && st.source ? st.source : '',
  };
}

async function healthPayload(force = false) {
  const now = Date.now();
  if (!force && healthCache.value && now - healthCache.at < HEALTH_TTL_MS) {
    return healthCache.value;
  }
  const [cn, global] = await Promise.all([
    regionHealth(REGIONS.cn, force),
    regionHealth(REGIONS.global, force),
  ]);
  const value = {
    ok: true,
    service: 'zotero-baihua-workbuddy-bridge',
    version: 1,
    pid: process.pid,
    regions: { cn, global },
  };
  healthCache = { at: now, value };
  return value;
}

function tokenMatches(req) {
  if (!bridgeToken) return false;
  const header = String(req.headers.authorization || '');
  const match = /^Bearer\s+(.+)$/i.exec(header);
  if (!match) return false;
  const got = Buffer.from(match[1].trim(), 'utf8');
  const want = Buffer.from(bridgeToken, 'utf8');
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

function sendJson(res, status, payload, headers = {}) {
  const body = Buffer.from(JSON.stringify(payload), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': body.length,
    'Cache-Control': 'no-store',
    ...headers,
  });
  res.end(body);
}

function openAiError(message, type = 'api_error', code = '') {
  return {
    error: {
      message: message || 'WorkBuddy 请求失败',
      type,
      code: code || type,
    },
  };
}

function readRequestBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let tooBig = false;
    req.on('data', (chunk) => {
      if (tooBig) return;
      size += chunk.length;
      if (size > MAX_BODY) {
        tooBig = true;
        chunks.length = 0;
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (tooBig) {
        const err = new Error('请求体太大');
        err.httpStatus = 413;
        reject(err);
        return;
      }
      resolve(Buffer.concat(chunks).toString('utf8'));
    });
    req.on('error', reject);
  });
}

function createAggregator(requestedModel) {
  return {
    id: '',
    created: 0,
    model: requestedModel || '',
    content: '',
    reasoning: '',
    toolCalls: new Map(),
    finish: null,
    usage: null,
    eventError: null,
    sawChunk: false,
  };
}

function consumeSseJson(data, agg) {
  let obj;
  try {
    obj = JSON.parse(data);
  } catch (err) {
    return; // 忽略无法解析的保活数据，不让整段翻译失败
  }
  if (obj && obj.error) {
    agg.eventError = obj.error;
    return;
  }
  if (obj.id) agg.id = obj.id;
  if (obj.created) agg.created = obj.created;
  if (obj.model) agg.model = obj.model;
  if (obj.usage) agg.usage = obj.usage;
  const choice = Array.isArray(obj.choices) ? obj.choices[0] : null;
  if (!choice) return;
  agg.sawChunk = true;
  const delta = choice.delta || choice.message || {};
  if (typeof delta.content === 'string') agg.content += delta.content;
  if (typeof delta.reasoning_content === 'string') agg.reasoning += delta.reasoning_content;
  if (Array.isArray(delta.tool_calls)) {
    for (const tc of delta.tool_calls) {
      const idx = Number.isInteger(tc.index) ? tc.index : 0;
      let slot = agg.toolCalls.get(idx);
      if (!slot) {
        slot = { id: '', type: 'function', function: { name: '', arguments: '' } };
        agg.toolCalls.set(idx, slot);
      }
      if (tc.id) slot.id = tc.id;
      if (tc.type) slot.type = tc.type;
      const fn = tc.function || {};
      if (typeof fn.name === 'string') slot.function.name += fn.name;
      if (typeof fn.arguments === 'string') slot.function.arguments += fn.arguments;
    }
  }
  if (choice.finish_reason) agg.finish = choice.finish_reason;
}

function makeAggregator() {
  return createAggregator('');
}

function toCompletion(agg, requestedModel) {
  const message = { role: 'assistant', content: agg.content };
  if (agg.reasoning) message.reasoning_content = agg.reasoning;
  if (agg.toolCalls.size) {
    const sorted = [...agg.toolCalls.entries()].sort((a, b) => a[0] - b[0]).map(([, slot], i) => ({
      index: i,
      id: slot.id || `call_${randomUUID().replace(/-/g, '').slice(0, 24)}`,
      type: slot.type || 'function',
      function: { name: slot.function.name, arguments: slot.function.arguments },
    }));
    message.tool_calls = sorted;
    if (!message.content) message.content = null;
  }
  return {
    id: agg.id || `chatcmpl-${randomUUID().replace(/-/g, '')}`,
    object: 'chat.completion',
    created: agg.created || Math.floor(Date.now() / 1000),
    model: agg.model || requestedModel || '',
    choices: [{
      index: 0,
      message,
      finish_reason: agg.finish || (agg.toolCalls.size ? 'tool_calls' : 'stop'),
    }],
    usage: agg.usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
  };
}

function upstreamErrorMessage(err, status) {
  if (err && typeof err === 'object') {
    if (typeof err.message === 'string' && err.message) return err.message;
    if (typeof err.error?.message === 'string') return err.error.message;
  }
  if (typeof err === 'string' && err) return err;
  return `WorkBuddy 上游返回 HTTP ${status || '未知'}`;
}

async function collectNonStream(response, requestedModel, signal) {
  const ctype = String(response.headers.get('content-type') || '').toLowerCase();
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  const agg = createAggregator(requestedModel);

  if (!ctype.includes('text/event-stream')) {
    const chunks = [];
    try {
      while (true) {
        if (signal.aborted) throw signal.reason || new Error('请求已取消');
        const { done, value } = await reader.read();
        if (done) break;
        if (value) chunks.push(Buffer.from(value));
      }
    } finally {
      try { reader.releaseLock(); } catch (err) { /* ignore */ }
    }
    const text = Buffer.concat(chunks).toString('utf8');
    let obj;
    try {
      obj = JSON.parse(text);
    } catch (err) {
      const e = new Error('WorkBuddy 上游返回了无法解析的内容');
      e.httpStatus = 502;
      throw e;
    }
    if (obj && obj.error) {
      const e = new Error(upstreamErrorMessage(obj, response.status));
      e.httpStatus = 502;
      e.upstreamCode = obj.error.code || '';
      throw e;
    }
    if (obj && Array.isArray(obj.choices) && obj.choices[0]) {
      const choice = obj.choices[0];
      const msg = choice.message || {};
      agg.id = obj.id || '';
      agg.created = obj.created || 0;
      agg.model = obj.model || requestedModel || '';
      agg.content = typeof msg.content === 'string' ? msg.content : '';
      agg.reasoning = typeof msg.reasoning_content === 'string' ? msg.reasoning_content : '';
      agg.finish = choice.finish_reason || null;
      agg.usage = obj.usage || null;
      if (Array.isArray(msg.tool_calls)) {
        msg.tool_calls.forEach((tc, i) => {
          agg.toolCalls.set(i, {
            id: tc.id || '',
            type: tc.type || 'function',
            function: {
              name: tc.function?.name || '',
              arguments: tc.function?.arguments || '',
            },
          });
        });
      }
      return toCompletion(agg, requestedModel);
    }
    const e = new Error('WorkBuddy 上游没有返回可用的回复');
    e.httpStatus = 502;
    throw e;
  }

  let pending = '';
  let dataLines = [];
  let done = false;

  const dispatch = () => {
    if (!dataLines.length) return;
    const payload = dataLines.join('\n').trim();
    dataLines = [];
    if (!payload || payload === '[DONE]') {
      if (payload === '[DONE]') done = true;
      return;
    }
    consumeSseJson(payload, agg);
  };

  const feedLine = (line) => {
    if (line === '') {
      dispatch();
      return;
    }
    if (line.startsWith(':')) return; // SSE 注释/保活
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''));
    }
  };

  try {
    while (!done) {
      if (signal.aborted) throw signal.reason || new Error('请求已取消');
      const { done: end, value } = await reader.read();
      if (end) break;
      if (!value) continue;
      pending += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = pending.indexOf('\n')) >= 0) {
        let line = pending.slice(0, nl);
        pending = pending.slice(nl + 1);
        if (line.endsWith('\r')) line = line.slice(0, -1);
        feedLine(line);
        if (done) break;
      }
    }
    if (!done) {
      pending += decoder.decode();
      if (pending) {
        for (const line of pending.split(/\r?\n/)) feedLine(line);
      }
      dispatch();
    }
  } finally {
    try { reader.releaseLock(); } catch (err) { /* ignore */ }
  }

  if (agg.eventError) {
    const e = new Error(upstreamErrorMessage(agg, response.status));
    e.httpStatus = 502;
    e.upstreamCode = agg.eventError.code || '';
    throw e;
  }
  if (!agg.sawChunk) {
    const e = new Error('WorkBuddy 上游没有返回可用的回复');
    e.httpStatus = 502;
    throw e;
  }
  return toCompletion(agg, requestedModel);
}

function abortError() {
  const e = new Error('请求已取消');
  e.name = 'AbortError';
  return e;
}

async function handleChat(regionKey, req, res) {
  const rec = REGIONS[regionKey];
  if (!tokenMatches(req)) {
    sendJson(res, 401, openAiError('本机桥接令牌校验失败；请从工具箱重新打开，不要直接调用这个端口。', 'authentication_error', 'bridge_auth'));
    return;
  }

  let body;
  try {
    const text = await readRequestBody(req);
    body = JSON.parse(text);
  } catch (err) {
    const status = err && err.httpStatus === 413 ? 413 : 400;
    sendJson(res, status, openAiError(status === 413 ? '请求体太大，已拒绝。' : '请求不是合法 JSON。', 'invalid_request_error', status === 413 ? 'payload_too_large' : 'invalid_json'));
    return;
  }
  if (!body || typeof body !== 'object' || !Array.isArray(body.messages) || !body.messages.length) {
    sendJson(res, 400, openAiError('请求缺少 messages。', 'invalid_request_error', 'missing_messages'));
    return;
  }

  let statusInfo;
  try {
    statusInfo = await rec.store.status();
  } catch (err) {
    statusInfo = null;
  }
  if (!statusInfo || statusInfo.state !== 'signed-in') {
    sendJson(res, 401, openAiError(`${rec.label}在 DSH 里还没有登录。请先在 DSH 里登录这个账号，再回到工具箱点「重新检测账号」。`, 'authentication_error', 'workbuddy_not_signed_in'));
    return;
  }

  let credential;
  try {
    credential = await rec.store.resolve('selected');
  } catch (err) {
    sendJson(res, 401, openAiError(`${rec.label}的 DSH 登录态读取失败：${err && err.message ? err.message : '未知原因'}。请到 DSH 里重新登录该账号。`, 'authentication_error', 'workbuddy_credential_unavailable'));
    return;
  }

  let prepared;
  try {
    prepared = prepareChatBody(JSON.stringify(body));
  } catch (err) {
    sendJson(res, 400, openAiError(`请求转换失败：${err && err.message ? err.message : '未知原因'}`, 'invalid_request_error', 'prepare_failed'));
    return;
  }

  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(abortError()), REQUEST_TIMEOUT_MS);
  if (typeof timer.unref === 'function') timer.unref();
  let finished = false;
  const onClientClose = () => {
    if (!finished) ac.abort(abortError());
  };
  res.on('close', onClientClose);
  const started = Date.now();
  const modelName = String(body.model || '').slice(0, 80);

  try {
    const result = await upstreamClient.chatStream(credential, prepared, ac.signal);
    if (!result || !result.ok) {
      const status = result && Number.isInteger(result.status) && result.status >= 400 && result.status <= 599 ? result.status : 502;
      const headers = {};
      if (result && result.retryAfter) headers['Retry-After'] = String(result.retryAfter);
      const msg = result && result.message ? result.message : 'WorkBuddy 上游请求失败';
      const code = result && result.kind ? result.kind : 'upstream_error';
      sendJson(res, status, openAiError(msg, 'upstream_error', code), headers);
      console.error(`[wb-bridge] ${regionKey} model=${modelName} ok=0 status=${status} kind=${code} ${Date.now() - started}ms`);
      return;
    }

    const upstream = result.response;
    const wantStream = body.stream === true;
    if (wantStream) {
      res.writeHead(200, {
        'Content-Type': upstream.headers.get('content-type') || 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        'Connection': 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      if (!upstream.body) {
        res.end('data: [DONE]\n\n');
        return;
      }
      const reader = upstream.body.getReader();
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          if (value && value.length) {
            const ok = res.write(Buffer.from(value));
            if (!ok) await new Promise((resolve) => res.once('drain', resolve));
          }
        }
      } catch (err) {
        if (!ac.signal.aborted) {
          console.error(`[wb-bridge] ${regionKey} model=${modelName} stream_error=${err && err.name ? err.name : 'Error'}`);
        }
      } finally {
        try { reader.releaseLock(); } catch (err) { /* ignore */ }
        if (!res.writableEnded) res.end();
      }
      console.error(`[wb-bridge] ${regionKey} model=${modelName} ok=1 stream=1 ${Date.now() - started}ms`);
      return;
    }

    const completion = await collectNonStream(upstream, body.model || '', ac.signal);
    sendJson(res, 200, completion);
    console.error(`[wb-bridge] ${regionKey} model=${modelName} ok=1 stream=0 chars=${completion.choices[0]?.message?.content?.length || 0} ${Date.now() - started}ms`);
  } catch (err) {
    if (res.headersSent) {
      if (!res.writableEnded) res.end();
      if (ac.signal.aborted) return;
      console.error(`[wb-bridge] ${regionKey} model=${modelName} ok=0 midstream_error=${err && err.name ? err.name : 'Error'}`);
      return;
    }
    if (ac.signal.aborted) {
      sendJson(res, 499, openAiError('请求已取消或超时。', 'cancelled', 'request_aborted'));
      return;
    }
    const httpStatus = err && err.httpStatus ? err.httpStatus : 502;
    const code = err && err.upstreamCode ? String(err.upstreamCode) : (err && err.name === 'AbortError' ? 'request_aborted' : 'bridge_error');
    sendJson(res, httpStatus, openAiError(upstreamErrorMessage(err, httpStatus), 'upstream_error', code));
    console.error(`[wb-bridge] ${regionKey} model=${modelName} ok=0 status=${httpStatus} ${Date.now() - started}ms`);
  } finally {
    finished = true;
    clearTimeout(timer);
    res.removeListener('close', onClientClose);
  }
}

const server = http.createServer((req, res) => {
  let url;
  try {
    url = new URL(req.url || '/', 'http://127.0.0.1');
  } catch (err) {
    sendJson(res, 400, openAiError('请求地址不合法', 'invalid_request_error'));
    return;
  }
  if (req.method === 'GET' && url.pathname === '/health') {
    healthPayload(false).then((payload) => sendJson(res, 200, payload)).catch(() => {
      sendJson(res, 200, { ok: true, service: 'zotero-baihua-workbuddy-bridge', version: 1, regions: { cn: { signedIn: false }, global: { signedIn: false } } });
    });
    return;
  }
  if (req.method === 'POST' && url.pathname === REGIONS.cn.route) {
    handleChat('cn', req, res).catch((err) => {
      if (!res.headersSent) sendJson(res, 500, openAiError('桥接内部错误'));
      console.error('[wb-bridge] unhandled cn error', err && err.message ? err.message : err);
    });
    return;
  }
  if (req.method === 'POST' && url.pathname === REGIONS.global.route) {
    handleChat('global', req, res).catch((err) => {
      if (!res.headersSent) sendJson(res, 500, openAiError('桥接内部错误'));
      console.error('[wb-bridge] unhandled global error', err && err.message ? err.message : err);
    });
    return;
  }
  sendJson(res, 404, openAiError('没有这个接口。', 'invalid_request_error', 'not_found'));
});

server.requestTimeout = 0; // 翻译长请求不受 Node 默认 5 分钟限制；我们自己有 25 分钟超时
server.headersTimeout = 0;
server.keepAliveTimeout = 65000;
server.on('error', (err) => {
  console.error('[wb-bridge] 启动监听失败：', err && err.message ? err.message : err);
  process.exit(3);
});
server.listen(port, '127.0.0.1', () => {
  console.error(`[wb-bridge] listening on 127.0.0.1:${port} plugin=${pluginEntry}`);
});

function shutdown() {
  try { server.close(); } catch (err) { /* ignore */ }
  setTimeout(() => process.exit(0), 500).unref();
}
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
process.on('SIGBREAK', shutdown);
process.on('uncaughtException', (err) => {
  console.error('[wb-bridge] uncaught exception：', err && err.message ? err.message : err);
});
process.on('unhandledRejection', (err) => {
  console.error('[wb-bridge] unhandled rejection：', err && err.message ? err.message : err);
});

if (parentPid > 0) {
  const watcher = setInterval(() => {
    try {
      process.kill(parentPid, 0);
    } catch (err) {
      if (err && err.code === 'ESRCH') {
        shutdown();
      }
    }
  }, 4000);
  if (typeof watcher.unref === 'function') watcher.unref();
}
