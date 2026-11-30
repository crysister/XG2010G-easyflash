#!/usr/bin/env node
/* =====================================================================
 * XG2010G 刷机工具箱 —— 单文件 Electron 客户端（无第三方依赖）
 *
 *   electron XG2010G_Toolkit.js      图形界面
 *   node     XG2010G_Toolkit.js --selftest   内置自检（不需要硬件）
 *
 * 内含：
 *   - 刷机模式协议客户端（/api/device /storage /task /upload /download，备份租约，xr_restore v2）
 *   - 原厂页面客户端（登录、VENDOR_CFG 上传、重启、证书指纹）
 *   - 免拆引导包生成（tar.gz，纯 Node 实现）
 *   - PC 端备份接收器（TCP）
 *   - 图形界面（内联 HTML/CSS/JS）
 * ===================================================================== */
'use strict';

const http = require('http');
const https = require('https');
const net = require('net');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const zlib = require('zlib');
const { URL } = require('url');

const ERASE = 131072;
const MAX_SEGMENT = 4 * 1024 * 1024;

/* ---------------------------------------------------------------- 工具 */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function sha256File(p) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash('sha256');
    fs.createReadStream(p).on('data', (d) => h.update(d))
      .on('end', () => resolve(h.digest('hex'))).on('error', reject);
  });
}

function human(n) {
  const u = ['B', 'KiB', 'MiB', 'GiB'];
  let i = 0;
  let v = Number(n);
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (i === 0 ? v.toFixed(0) : v.toFixed(1)) + ' ' + u[i];
}

class DeviceError extends Error {}
class ReceiptMissing extends DeviceError {}

/* ------------------------------------------------------- 刷机模式客户端 */
class DeviceClient {
  constructor(base, opts = {}) {
    this.base = String(base || 'http://192.168.255.1').replace(/\/+$/, '');
    this.timeout = opts.timeout || 30000;
    this.poll = opts.poll || 500;
    this.bindIp = opts.bindIp || null;
    this.log = opts.log || (() => {});
  }

  _req(method, p, opts = {}) {
    return new Promise((resolve, reject) => {
      const u = new URL(this.base + p);
      const mod = u.protocol === 'https:' ? https : http;
      const o = {
        hostname: u.hostname,
        port: u.port || (u.protocol === 'https:' ? 443 : 80),
        path: u.pathname + u.search,
        method,
        headers: Object.assign({ 'User-Agent': 'xrflash-js/1.0' }, opts.headers || {}),
        timeout: opts.timeout || this.timeout,
        agent: false,
      };
      if (this.bindIp) o.localAddress = this.bindIp;
      const req = mod.request(o, (res) => resolve({ res, req }));
      req.on('error', reject);
      req.on('timeout', () => req.destroy(new Error('timeout ' + method + ' ' + p)));
      if (opts.stream) return;            // caller writes/ends the request itself
      if (opts.body) req.end(opts.body);
      else req.end();
    });
  }

  /* 流式请求：立刻拿到 req，响应通过 response Promise 交付，避免"等响应才开始发 body"的死锁 */
  _reqStream(method, p, headers, timeout) {
    return new Promise((resolve, reject) => {
      const u = new URL(this.base + p);
      const mod = u.protocol === 'https:' ? https : http;
      const o = {
        hostname: u.hostname,
        port: u.port || (u.protocol === 'https:' ? 443 : 80),
        path: u.pathname + u.search,
        method,
        headers: Object.assign({ 'User-Agent': 'xrflash-js/1.0' }, headers || {}),
        timeout: timeout || this.timeout,
        agent: false,
      };
      if (this.bindIp) o.localAddress = this.bindIp;
      const req = mod.request(o);
      const response = new Promise((res2, rej2) => {
        req.on('response', res2);
        req.on('error', rej2);
        req.on('timeout', () => req.destroy(new Error('timeout ' + method + ' ' + p)));
      });
      response.catch(() => {});
      resolve({ req, response });
    });
  }

  async _json(method, p, obj) {
    const body = obj === undefined ? undefined : Buffer.from(JSON.stringify(obj));
    const { res } = await this._req(method, p, {
      body,
      headers: body ? { 'Content-Type': 'application/json', 'Content-Length': body.length } : {},
    });
    const chunks = [];
    for await (const c of res) chunks.push(c);
    const text = Buffer.concat(chunks).toString('utf8');
    if (res.statusCode >= 400) throw new DeviceError('HTTP ' + res.statusCode + ' ' + method + ' ' + p + ': ' + text.slice(0, 200));
    try { return JSON.parse(text); } catch (e) { throw new DeviceError('非 JSON 响应: ' + text.slice(0, 120)); }
  }

  async probe() {
    const d = await this._json('GET', '/api/device');
    if (!d.model) throw new DeviceError('设备没有返回 model');
    return {
      model: d.model, version: d.version || '', ubi: !!d.ubi, rebuild: !!d.rebuild,
      flashBytes: Number(d.flash_bytes || 0), xrRestore: d.xr_restore || null,
    };
  }

  async storage() {
    const d = await this._json('GET', '/api/storage');
    return (d.targets || []).map((t) => ({
      kind: t.kind, name: t.name, size: Number(t.size), whole: !!t.whole,
    }));
  }

  async task() { return this._json('GET', '/api/task'); }

  _idle(t) {
    if (t.busy || t.code !== 0 || !['idle', 'done'].includes(t.state)) {
      throw new DeviceError('设备忙或上次任务失败: ' + JSON.stringify(t).slice(0, 200));
    }
  }

  async upload(filePath, onProgress) {
    const size = fs.statSync(filePath).size;
    if (!size || size > 256 * 1024 * 1024) throw new DeviceError('上传体积不合法: ' + size);
    const before = await this.task();
    this._idle(before);
    const { req, response } = await this._reqStream('POST', '/api/upload', {
      'Content-Type': 'application/octet-stream', 'Content-Length': size,
    }, Math.max(300000, size / 1024));
    const resPromise = response;
    await new Promise((resolve, reject) => {
      let sent = 0;
      const stream = fs.createReadStream(filePath);
      stream.on('data', (d) => { sent += d.length; if (onProgress) onProgress(sent, size); });
      stream.on('error', reject);
      req.on('error', reject);
      req.on('finish', resolve);
      stream.pipe(req);
    });
    const res = await response;
    await new Promise((resolve, reject) => {
      res.on('end', resolve);
      res.on('error', reject);
      res.resume();
    });
    const raw = await this._json('GET', '/api/task');
    if (raw.code !== 0 || raw.busy || raw.state !== 'idle' || raw.phase !== 'ready' || raw.upload_id <= 0) {
      throw new DeviceError('上传未被正确确认: ' + JSON.stringify(raw).slice(0, 200));
    }
    if (raw.upload_id === before.upload_id) throw new DeviceError('upload_id 没有推进');
    return raw.upload_id;
  }

  async runTask(body, timeoutMs, onState) {
    const op = body.operation;
    const allowed = ['backup', 'flash', 'flash-bl2', 'flash-uboot', 'flash-board-data',
      'ubi-rebuild', 'write', 'reset'];
    if (!allowed.includes(op)) throw new DeviceError('不支持的操作 ' + op);
    const before = await this.task();
    this._idle(before);
    if ((op.startsWith('flash') || op === 'write') && (!body.upload_id || body.upload_id !== before.upload_id)) {
      throw new DeviceError('写任务没有引用当前上传');
    }
    let t = await this._json('POST', '/api/task', body);
    if (!(t.id > 0) || t.id === before.id) throw new DeviceError('任务没有拿到新 id: ' + JSON.stringify(t));
    if (t.code !== 0) throw new DeviceError('设备拒绝任务: code=' + t.code + ' ' + (t.output || ''));
    const expect = t.id;
    const started = Date.now();
    let outage = null;
    for (;;) {
      if (onState) onState(t);
      if (t.id !== expect) throw new DeviceError('任务 id 变化');
      if (t.code !== 0 || t.state === 'error' || t.state === 'failed') {
        throw new DeviceError('任务失败: code=' + t.code + ' ' + String(t.output || '').slice(0, 200));
      }
      if (!t.busy && t.state === 'done') return t;
      if (!t.busy && t.state === 'idle') throw new DeviceError('idle 不能当作完成');
      if (Date.now() - started > timeoutMs) throw new DeviceError('任务超时，状态未知，未重试');
      await sleep(this.poll);
      try { t = await this.task(); outage = null; } catch (e) {
        outage = outage || Date.now();
        if (Date.now() - outage > 180000) throw e;
      }
    }
  }

  async backup(kind, name, offset, size, outPath, onProgress) {
    if (!['mtd', 'ubi'].includes(kind)) throw new DeviceError('kind 只能是 mtd/ubi');
    const targets = await this.storage();
    const hits = targets.filter((t) => t.kind === kind && t.name === name);
    if (hits.length !== 1) throw new DeviceError('目标缺失或有歧义: ' + kind + ':' + name);
    const target = hits[0];
    if (kind === 'ubi' && offset !== 0) throw new DeviceError('ubi 备份必须从 0 开始');
    if (kind === 'mtd' && (offset < 0 || offset > target.size || size > target.size - offset)) {
      throw new DeviceError('备份范围超出分区');
    }
    const expected = size || (target.size - offset);
    if (expected <= 0) throw new DeviceError('空备份无法建立租约');

    const before = await this.task();
    this._idle(before);
    let t = await this._json('POST', '/api/task',
      { operation: 'backup', upload_id: 0, kind, target: name, offset, size });
    if (!(t.id > 0) || t.id === before.id) throw new DeviceError('备份应答的任务 id 不新');
    const taskId = t.id;
    const ready = () => t.state === 'done' && t.busy &&
      ['backup-ready', 'download', 'downloading'].includes(t.phase) &&
      t.download_id === taskId && Number(t.download_size) === expected;
    if (!ready()) throw new DeviceError('没有拿到下载租约: ' + JSON.stringify(t).slice(0, 200));

    const hash = crypto.createHash('sha256');
    const fd = fs.openSync(outPath, 'w');
    let pos = 0;
    try {
      while (pos < expected) {
        const n = Math.min(MAX_SEGMENT, expected - pos);
        const { res } = await this._req('GET', '/api/download/' + taskId + '/' + pos + '/' + n, {
          headers: { Accept: 'application/octet-stream' }, timeout: Math.max(120000, n / 1024),
        });
        const ctype = String(res.headers['content-type'] || '').split(';')[0].trim().toLowerCase();
        const clen = Number(res.headers['content-length']);
        if (ctype !== 'application/octet-stream') throw new DeviceError('段类型不是 octet-stream: ' + ctype);
        if (clen !== n) throw new DeviceError('段长度 ' + clen + ' != ' + n);
        if (res.headers['content-encoding']) throw new DeviceError('段不应有 Content-Encoding');
        let got = 0;
        for await (const chunk of res) {
          got += chunk.length;
          if (got > n) throw new DeviceError('段含多余字节');
          fs.writeSync(fd, chunk);
          hash.update(chunk);
        }
        if (got !== n) throw new DeviceError('段被截断');
        pos += n;
        if (onProgress) onProgress(pos, expected);
        t = await this.task();
        if (t.id !== taskId) throw new DeviceError('下载过程中任务变化');
        if (pos < expected) {
          if (!ready()) throw new DeviceError('租约提前失效');
          continue;
        }
        let closed = false;
        for (let i = 0; i < 10; i++) {
          if (t.state === 'done' && !t.busy && Number(t.download_id) === 0) { closed = true; break; }
          await sleep(this.poll);
          t = await this.task();
        }
        if (!closed) throw new DeviceError('最后一段结束后租约没有被消费');
      }
    } finally {
      fs.closeSync(fd);
    }
    const digest = hash.digest('hex');
    return { taskId, target: kind + ':' + name, offset, length: expected, sha256: digest, file: outPath };
  }

  async flashFile(op, filePath, extra = {}, onProgress) {
    const receipts = {
      'flash': "Firmware written to UBI volume 'fit'; readback CRC ",
      'flash-uboot': 'FIP written and verified (',
      'flash-bl2': 'BL2 written and verified',
      'flash-board-data': 'Wrote and verified ',
    };
    if (!receipts[op]) throw new DeviceError('不支持的刷写操作 ' + op);
    const uid = await this.upload(filePath, onProgress);
    const t = await this.runTask(Object.assign({ operation: op, upload_id: uid }, extra), 2400000);
    const out = String(t.output || '');
    if (!out.includes(receipts[op])) throw new ReceiptMissing(op + ' 缺少回执: ' + out.slice(0, 200));
    return t;
  }

  async writeRaw(offset, filePath) {
    const size = fs.statSync(filePath).size;
    if (offset % ERASE || size % ERASE) throw new DeviceError('裸写必须 128 KiB 对齐');
    const uid = await this.upload(filePath);
    const t = await this.runTask({ operation: 'write', upload_id: uid, kind: 'mtd', target: 'spi-nand0', offset, size }, 900000);
    const out = String(t.output || '');
    if (out.includes('Skipping bad block')) throw new DeviceError('写到了坏块，已中止，不要重发');
    if (!out.includes('Wrote and verified')) throw new DeviceError('裸写没有回读回执');
    return t;
  }

  async reset() {
    try { await this._json('POST', '/api/task', { operation: 'reset', upload_id: 0 }); } catch (e) { /* 重启会断链 */ }
  }

  /* ---- 整片恢复 xr_restore v2 ---- */
  async restoreV2(imagePath, onProgress, allowOdd = false) {
    const dev = await this.probe();
    const adv = dev.xrRestore || {};
    if (Number(adv.version) !== 2) throw new DeviceError('设备不支持 xr_restore v2');
    if (!adv.enabled) throw new DeviceError('设备声明 xr_restore v2 未启用');
    const devB = Number(adv.device_bytes), erase = Number(adv.erase_bytes), page = Number(adv.page_bytes);
    const dataWin = Number(adv.data_max_window), bootWin = Number(adv.boot_window);
    if (!allowOdd && !(devB === 536870912 && erase === 131072 && page === 2048 && dataWin === 1048576 && bootWin === 2097152)) {
      throw new DeviceError('几何不符: ' + [devB, erase, page, dataWin, bootWin].join('/'));
    }
    const size = fs.statSync(imagePath).size;
    if (size !== devB) throw new DeviceError('镜像 ' + size + ' 字节，设备 ' + devB);
    const targets = (await this.storage()).filter((t) => t.kind === 'mtd' && t.whole && t.size === devB);
    if (targets.length !== 1) throw new DeviceError('存储目录里没有唯一的整片 MTD');
    const target = targets[0].name;
    let session = 0;
    while (!session) session = crypto.randomBytes(8).readBigUInt64LE() >> 1n;
    const boot = Buffer.alloc(bootWin);
    const fd = fs.openSync(imagePath, 'r');
    fs.readSync(fd, boot, 0, bootWin, 0);
    const bootSha = crypto.createHash('sha256').update(boot).digest('hex');

    const phys = (o) => {
      const p = o.physical;
      if (!p || Number(p.version) !== 2) throw new DeviceError('回执缺少 physical');
      return {
        session: Number(p.session), state: Number(p.state), offset: Number(p.offset),
        length: Number(p.length), next: Number(p.next_offset), bootDone: !!Number(p.boot_done),
        sha: String(p.sha256), readback: String(p.readback_sha256),
      };
    };
    const waitPhys = async (taskId, uploadId) => {
      const started = Date.now();
      for (;;) {
        const t = await this.task();
        if (Number(t.id) !== taskId || Number(t.upload_id) !== uploadId) throw new DeviceError('physical 任务身份漂移');
        const p = phys(t);
        if (t.code !== 0 || p.session !== Number(session)) throw new DeviceError('physical 任务失败: ' + JSON.stringify(t).slice(0, 200));
        if (p.state === 2 || p.state === 3) throw new DeviceError('physical 事务被拒/不确定 state=' + p.state);
        if (!t.busy) {
          if (t.state !== 'done' || t.phase !== 'done') throw new DeviceError('没有 done/done');
          return p;
        }
        if (Date.now() - started > 3600000) throw new DeviceError('physical 超时，会话作废');
        await sleep(this.poll);
      }
    };

    const t0 = await this.task();
    this._idle(t0);
    const openReply = await this._json('POST', '/api/task', {
      operation: 'physical-open', upload_id: t0.upload_id, session: Number(session),
      target, offset: bootWin, end: devB,
    });
    const p0 = phys(openReply);
    if (Number(openReply.id) !== Number(t0.id) + 1 || openReply.state !== 'queued' ||
        !openReply.busy || openReply.phase !== 'queued' || openReply.code !== 0 || p0.session !== 0) {
      throw new DeviceError('physical-open 没有被排入队列');
    }
    let taskId = Number(openReply.id), uploadId = Number(openReply.upload_id);
    let p = await waitPhys(taskId, uploadId);
    const zero = '0'.repeat(64);
    if (!(p.state === 0 && p.offset === 0 && p.length === 0 && p.next === bootWin &&
          !p.bootDone && p.sha === zero && p.readback === zero)) {
      throw new DeviceError('open 回执不是干净的预检');
    }

    let offset = bootWin, windows = 0;
    const buf = Buffer.alloc(dataWin);
    while (offset < devB) {
      const n = Math.min(dataWin, devB - offset);
      fs.readSync(fd, buf, 0, n, offset);
      const chunk = buf.subarray(0, n);
      const digest = crypto.createHash('sha256').update(chunk).digest('hex');
      const up = await this._uploadBuffer(chunk, '/api/physical-upload?session=' + session);
      if (Number(up.id) !== taskId || Number(up.upload_id) !== uploadId + 1 ||
          up.state !== 'idle' || up.phase !== 'ready' || up.busy || up.code !== 0) {
        throw new DeviceError('窗口上传不是精确的下一次分段上传');
      }
      uploadId = Number(up.upload_id);
      const reply = await this._json('POST', '/api/task', {
        operation: 'physical-window', upload_id: uploadId, session: Number(session),
        target, offset, size: n, sha256: digest,
      });
      const q = phys(reply);
      if (Number(reply.id) !== taskId + 1 || Number(reply.upload_id) !== uploadId ||
          reply.state !== 'queued' || !reply.busy || reply.phase !== 'queued' || reply.code !== 0 ||
          q.offset !== offset || q.length !== n || q.sha !== digest || q.next !== offset || q.bootDone) {
        throw new DeviceError('窗口任务没有暂存这个窗口');
      }
      taskId = Number(reply.id);
      p = await waitPhys(taskId, uploadId);
      if (!(p.state === 4 && p.offset === offset && p.length === n && p.next === offset + n &&
            !p.bootDone && p.sha === digest && p.readback === digest)) {
        throw new DeviceError('窗口回执不是双哈希一致');
      }
      offset = p.next;
      windows++;
      if (onProgress) onProgress(offset, devB);
    }
    if (offset !== devB) throw new DeviceError('数据范围没有落在设备边界');

    const up2 = await this._uploadBuffer(boot, '/api/upload-boot?session=' + session);
    if (Number(up2.id) !== taskId || Number(up2.upload_id) !== uploadId + 1 ||
        up2.state !== 'idle' || up2.phase !== 'ready' || up2.busy || up2.code !== 0) {
      throw new DeviceError('引导窗口上传被拒（覆盖不完整？）');
    }
    uploadId = Number(up2.upload_id);
    const breply = await this._json('POST', '/api/task', {
      operation: 'physical-boot', upload_id: uploadId, session: Number(session),
      target, sha256: bootSha,
    });
    const bq = phys(breply);
    if (Number(breply.id) !== taskId + 1 || Number(breply.upload_id) !== uploadId ||
        breply.state !== 'queued' || !breply.busy || breply.phase !== 'queued' || breply.code !== 0 ||
        bq.offset !== 0 || bq.length !== bootWin || bq.sha !== bootSha || bq.next !== devB) {
      throw new DeviceError('引导任务没有暂存完整窗口');
    }
    taskId = Number(breply.id);
    p = await waitPhys(taskId, uploadId);
    fs.closeSync(fd);
    if (!(p.bootDone && p.state === 4 && p.offset === 0 && p.length === bootWin &&
          p.sha === bootSha && p.readback === bootSha && p.next === devB)) {
      throw new DeviceError('缺少终止 boot_done 回执');
    }
    return { session: String(session), target, windows, bootSha, taskId, uploadId };
  }

  async _uploadBuffer(buf, p) {
    const { req, response } = await this._reqStream('POST', p, {
      'Content-Type': 'application/octet-stream', 'Content-Length': buf.length,
    }, 300000);
    req.end(buf);
    const res = await response;
    const chunks = [];
    for await (const c of res) chunks.push(c);
    const text = Buffer.concat(chunks).toString('utf8');
    if (res.statusCode >= 400) throw new DeviceError('HTTP ' + res.statusCode + ' ' + text.slice(0, 120));
    return JSON.parse(text);
  }
}

/* --------------------------------------------------------- 原厂页面客户端 */
class StockClient {
  constructor(o = {}) {
    this.host = o.host || '192.168.0.1';
    this.port = o.port || 443;
    this.tls = o.tls !== false;
    this.pin = (o.pin || '').toLowerCase() || null;
    this.sourceIp = o.sourceIp || null;
    this.timeout = o.timeout || 60000;
    this.log = o.log || (() => {});
    this.session = null;
    this.fingerprint = null;
  }

  _req(method, p, opts = {}) {
    return new Promise((resolve, reject) => {
      const mod = this.tls ? https : http;
      const headers = Object.assign({
        'User-Agent': 'xrflash-js/1.0',
        'X-Requested-With': 'XMLHttpRequest',
        Connection: 'close',
      }, opts.headers || {});
      if (this.session) headers.Cookie = 'Session-Id=' + this.session;
      const o = {
        hostname: this.host, port: this.port, path: p, method, headers,
        timeout: this.timeout, agent: false,
        rejectUnauthorized: false,
      };
      if (this.sourceIp) o.localAddress = this.sourceIp;
      const req = mod.request(o, (res) => resolve({ res }));
      req.on('error', reject);
      req.on('timeout', () => req.destroy(new Error('timeout ' + p)));
      if (this.tls) {
        req.on('socket', (s) => {
          s.once('secureConnect', () => {
            const cert = s.getPeerCertificate();
            if (cert && cert.raw) {
              this.fingerprint = crypto.createHash('sha256').update(cert.raw).digest('hex');
              if (this.pin && this.fingerprint !== this.pin) {
                req.destroy(new Error('证书指纹不匹配: ' + this.fingerprint));
              }
            }
          });
        });
      }
      if (opts.body) req.end(opts.body); else req.end();
    });
  }

  async _read(res) {
    const chunks = [];
    for await (const c of res) chunks.push(c);
    return { status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) };
  }

  async probe() {
    const r = await this._read((await this._req('GET', '/')).res);
    return { status: r.status, fingerprint: this.fingerprint, bytes: r.body.length };
  }

  async login(password) {
    const body = Buffer.from('username=admin&password=' + password);
    const r = await this._read((await this._req('POST', '/cgi/cgi_action', {
      body, headers: { 'Content-Type': 'text/plain; charset=UTF-8', 'Content-Length': body.length },
    })).res);
    if (r.status === 444) throw new Error('管理员密码错误（HTTP 444）');
    if (![200, 302, 303].includes(r.status)) throw new Error('登录被拒: HTTP ' + r.status);
    const cookie = [].concat(r.headers['set-cookie'] || []).join(',');
    const m = cookie.match(/Session-Id=([A-Za-z0-9_]+)/);
    if (!m) throw new Error('登录没有返回 Session-Id');
    this.session = m[1];
    return this.session;
  }

  async uploadVendorConfig(bundlePath, filename = 'backup.tar.gz') {
    if (!this.session) throw new Error('先登录');
    const boundary = '----xrflash' + Date.now().toString(16);
    const head = Buffer.from(
      '--' + boundary + '\r\n' +
      'Content-Disposition: form-data; name="File"; filename="' + filename + '"\r\n' +
      'Content-Type: application/octet-stream\r\n\r\n');
    const tail = Buffer.from('\r\n--' + boundary + '--\r\n');
    const payload = fs.readFileSync(bundlePath);
    const body = Buffer.concat([head, payload, tail]);
    const p = '/cgi/cgi_set?Object=Device.X_AXON_Upgrade.Upgrade.4.&Operation=Modify' +
      '&State=UPG_REQ&FileType=VENDOR_CFG';
    const r = await this._read((await this._req('POST', p, {
      body, headers: {
        'Content-Type': 'multipart/form-data; boundary=' + boundary,
        'Content-Length': body.length,
      },
    })).res);
    const text = r.body.toString('utf8').trim();
    return { status: r.status, accepted: r.status === 200 && /success/i.test(text), response: text.slice(0, 200) };
  }

  async reboot() {
    const body = Buffer.from('Action=Reboot');
    const r = await this._read((await this._req('POST', '/cgi/cgi_action', {
      body, headers: { 'Content-Type': 'text/plain; charset=UTF-8', 'Content-Length': body.length },
    })).res);
    if (r.status === 444) throw new Error('会话失效，重启没有发出');
    return 'HTTP ' + r.status;
  }
}

/* ------------------------------------------------------- tar.gz 生成（无依赖） */
function tarHeader(name, size, mode, mtime) {
  const b = Buffer.alloc(512, 0);
  b.write(name, 0, 100, 'utf8');
  b.write(mode.toString(8).padStart(7, '0') + '\0', 100, 8, 'ascii');
  b.write('0000000\0', 108, 8, 'ascii');
  b.write('0000000\0', 116, 8, 'ascii');
  b.write(size.toString(8).padStart(11, '0') + '\0', 124, 12, 'ascii');
  b.write(Math.floor(mtime).toString(8).padStart(11, '0') + '\0', 136, 12, 'ascii');
  b.write('        ', 148, 8, 'ascii');
  b.write('0', 156, 1, 'ascii');
  b.write('ustar\0' + '00', 257, 8, 'ascii');
  b.write('root', 265, 4, 'ascii');
  b.write('root', 297, 4, 'ascii');
  let sum = 0;
  for (const x of b) sum += x;
  b.write(sum.toString(8).padStart(6, '0') + '\0 ', 148, 8, 'ascii');
  return b;
}

function tarGz(entries, outPath) {
  const parts = [];
  const now = Math.floor(Date.now() / 1000);
  for (const e of entries) {
    const data = Buffer.isBuffer(e.data) ? e.data : (e.data ? Buffer.from(e.data) : fs.readFileSync(e.file));
    parts.push(tarHeader(e.name, data.length, e.mode || 0o644, now));
    parts.push(data);
    const pad = (512 - (data.length % 512)) % 512;
    if (pad) parts.push(Buffer.alloc(pad, 0));
  }
  parts.push(Buffer.alloc(1024, 0));
  const tar = Buffer.concat(parts);
  fs.writeFileSync(outPath, zlib.gzipSync(tar, { level: 9 }));
}

const RUNNER = `#!/bin/sh
# xrflash bootstrap runner (generated). Runs once, as root, from /etc/init.d/S99xrflash.
BASE=\${XRFLASH_BASE:-/etc/xrflash}
ROOT=\${XRFLASH_ROOT:-}
IMG=$BASE/img
STATE=$BASE/state
LOG=$BASE/log.txt
PC_IP=\${XRFLASH_PC_IP:-__PC_IP__}
PC_PORT=\${XRFLASH_PC_PORT:-__PC_PORT__}
MODE="__MODE__"
RUN_ID="__RUN_ID__"
DO_BACKUP="__DO_BACKUP__"
DO_REBOOT="__DO_REBOOT__"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> $LOG; }

[ -d "$STATE" ] || mkdir -p "$STATE"
[ -f "$STATE/done" ] && [ "$(cat "$STATE/done" 2>/dev/null)" = "$RUN_ID" ] && exit 0
[ -f "$STATE/running" ] && exit 0
touch "$STATE/running"
log "=== xrflash bootstrap start (mode=$MODE), uname: $(uname -a 2>/dev/null) ==="

sha256() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

if [ "$DO_BACKUP" = "1" ]; then
\tlog "backup: streaming mtd partitions to $PC_IP:$PC_PORT"
\tok=1
\tfor mtd in /sys/class/mtd/mtd[0-9]*; do
\t\t[ -r "$mtd/name" ] || continue
\t\tname=$(cat "$mtd/name")
\t\tsize=$(cat "$mtd/size")
\t\tdev=/dev/mtdblock$(basename "$mtd" | sed "s/mtd//"); [ -e "$dev" ] || dev=/dev/$(basename "$mtd")
\t\t[ -b "$dev" ] || [ -c "$dev" ] || continue
\t\tlog "backup: $name ($size bytes) from $dev"
\t\tsum=$(dd if="$dev" bs=65536 2>/dev/null | sha256sum | cut -d' ' -f1)
\t\tif [ -z "$sum" ]; then log "backup: cannot hash $name"; ok=0; break; fi
\t\t{ printf 'XB1 %s %s %s\\n' "$name" "$size" "$sum"; dd if="$dev" bs=65536 2>/dev/null; } | nc -w 120 "$PC_IP" "$PC_PORT" || ok=0
\t\t[ "$ok" = "1" ] || { log "backup: send failed for $name"; break; }
\tdone
\tif [ "$ok" = "1" ]; then
\t\tprintf 'XB1 end 0 %s\\n' "0000000000000000000000000000000000000000000000000000000000000000" | nc -w 10 "$PC_IP" "$PC_PORT" || true
\t\tlog "backup: complete"
\telse
\t\tlog "backup FAILED; refusing to touch flash"
\t\trm -f "$STATE/running"; touch "$STATE/backup-failed"; exit 1
\tfi
fi

verify_one() {
\tfile=$1; want=$2
\t[ -f "$file" ] || { log "missing image $file"; return 1; }
\tgot=$(sha256 "$file")
\t[ "$got" = "$want" ] || { log "hash mismatch for $file: got $got want $want"; return 1; }
\tlog "verified $(basename "$file") ($(wc -c < "$file") bytes)"
\treturn 0
}

IMAGE_COUNT="__IMAGE_COUNT__"
if [ "$IMAGE_COUNT" -gt 0 ]; then
\t. $BASE/plan.sh
\ti=0
\twhile [ "$i" -lt "$IMAGE_COUNT" ]; do
\t\teval "f=\\$IMG_FILE_$i; h=\\$IMG_SHA_$i"
\t\tverify_one "$IMG/$f" "$h" || { log "aborting before any write"; rm -f "$STATE/running"; touch "$STATE/verify-failed"; exit 1; }
\t\ti=$((i + 1))
\tdone
fi

if [ "$MODE" = "probe" ]; then
\t{
\t\techo "xrflash probe ok"
\t\techo "date: $(date)"
\t\techo "uname: $(uname -a)"
\t\techo "mtd:"
\t\tcat /proc/mtd 2>/dev/null
\t} > "$STATE/probe.txt"
\tlog "probe written; no flash was touched"
\tif [ -n "$PC_IP" ]; then
\t\tprintf 'XB1 ping 0 %s\n' "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" | nc -w 5 "$PC_IP" "$PC_PORT" 2>/dev/null || true
\t\tlog "probe ping sent to $PC_IP:$PC_PORT"
\tfi
\tif [ "$DO_REBOOT" = "1" ]; then sync; log "rebooting"; sleep 2; reboot; fi
\techo "$RUN_ID" > "$STATE/done"; rm -f "$STATE/running"; exit 0
fi

. $BASE/plan.sh
i=0
while [ "$i" -lt "$IMAGE_COUNT" ]; do
\teval "f=\\$IMG_FILE_$i; h=\\$IMG_SHA_$i; tgt=\\$IMG_TARGET_$i; off=\\$IMG_OFFSET_$i; mode=\\$IMG_MODE_$i"
\tfile="$IMG/$f"
\tlog "write: $f -> $tgt mode=$mode offset=$off"
\tif [ "$mode" = "file" ]; then
\t\tmkdir -p "$ROOT$(dirname "$tgt")" 2>/dev/null
\t\tcp "$file" "$ROOT$tgt" || { log "copy to $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
\t\tlog "placed $(basename "$file") at $tgt"
\telif [ "$mode" = "partition" ]; then
\t\tidx=""
\t\tfor m in /sys/class/mtd/mtd[0-9]*; do
\t\t\t[ "$(cat "$m/name" 2>/dev/null)" = "$tgt" ] && idx=\${m##*/mtd}
\t\tdone
\t\tblocks=$(dmesg 2>/dev/null | grep -i 'bad' | grep -ioE '0x[0-9a-f]+|[0-9]+' | sort -u)
\t\tsize=$(cat /sys/class/mtd/mtd\${idx}/size 2>/dev/null)
\t\tif [ -n "$blocks" ] && [ -n "$size" ]; then
\t\t\tfor b in $blocks; do
\t\t\t\tcase "$b" in 0x*) v=$((b));; *) v=$b;; esac
\t\t\t\t[ "$v" -gt 1 ] 2>/dev/null || continue
\t\t\t\tif [ "$v" -lt "$size" ]; then
\t\t\t\t\tlog "ABORT: bad block $b inside $tgt"; rm -f "$STATE/running"; touch "$STATE/badblock"; exit 1
\t\t\t\tfi
\t\t\tdone
\t\tfi
\t\tmtd write "$file" "$tgt" || { log "mtd write $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
\t\trdev=/dev/mtdblock\${idx}
\t\tif [ -e "$rdev" ]; then
\t\t\twant=$(sha256 "$file"); n=$(wc -c < "$file")
\t\t\tgot=$(dd if="$rdev" bs=65536 2>/dev/null | head -c "$n" | sha256sum | cut -d' ' -f1)
\t\t\t[ "$got" = "$want" ] || { log "CRITICAL readback mismatch on $tgt"; rm -f "$STATE/running"; touch "$STATE/readback-failed"; exit 1; }
\t\t\tlog "readback ok for $tgt"
\t\tfi
\telse
\t\tstart=$((off / 131072)); n=$(( ( $(wc -c < "$file") + 131071 ) / 131072 ))
\t\tflash_erase "/dev/$tgt" "$start" "$n" || { log "flash_erase FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
\t\tnandwrite -p -s "$off" "/dev/$tgt" "$file" || { log "nandwrite FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
\tfi
\ti=$((i + 1))
done

ENV_COUNT="__ENV_COUNT__"
if [ "$ENV_COUNT" -gt 0 ]; then
\tj=0
\twhile [ "$j" -lt "$ENV_COUNT" ]; do
\t\teval "k=\\$ENV_KEY_$j; v=\\$ENV_VAL_$j"
\t\tlog "env: $k=$v"
\t\tfw_setenv "$k" "$v" || log "fw_setenv $k FAILED"
\t\tj=$((j + 1))
\tdone
fi

sync
log "all writes done"
echo "$RUN_ID" > "$STATE/done"; rm -f "$STATE/running"
if [ "$DO_REBOOT" = "1" ]; then log "rebooting"; sleep 2; reboot; fi
exit 0
`;

const INIT_SCRIPT = `#!/bin/sh /etc/rc.common
# xrflash bootstrap -- generated, safe to delete
START=99

start() {
\t[ -x /etc/xrflash/run.sh ] && /etc/xrflash/run.sh &
}
`;

function buildBundle(o) {
  const mode = o.mode || 'probe';
  const entries = [];
  const images = [];
  if (mode === 'probe') {
    /* 无镜像 */
  } else if (mode === 'vendor') {
    if (!o.uboot) throw new Error('vendor 模式需要 U-Boot 文件');
    entries.push({ image: path.basename(o.uboot), target: '/opt/econet/tcboot.bin', mode: 'file', offset: 0, sha256: o.ubootSha });
    images.push({ name: path.basename(o.uboot), file: o.uboot });
  } else if (mode === 'uboot') {
    if (!o.uboot) throw new Error('uboot 模式需要 U-Boot 文件');
    entries.push({ image: path.basename(o.uboot), target: o.ubootTarget || 'bootloader', mode: 'partition', offset: 0, sha256: o.ubootSha });
    images.push({ name: path.basename(o.uboot), file: o.uboot });
    if (o.firmware && o.firmwareSha) {
      entries.push({ image: path.basename(o.firmware), target: o.firmwareTarget || 'tclinux', mode: 'partition', offset: 0, sha256: o.firmwareSha });
      images.push({ name: path.basename(o.firmware), file: o.firmware });
    }
  } else throw new Error('未知模式 ' + mode);

  const env = (o.env || []).slice();
  if (mode === 'vendor') env.unshift(['version', '0.1']);

  const planLines = [];
  entries.forEach((e, i) => {
    planLines.push('IMG_FILE_' + i + '="' + e.image + '"');
    planLines.push('IMG_SHA_' + i + '="' + e.sha256 + '"');
    planLines.push('IMG_TARGET_' + i + '="' + e.target + '"');
    planLines.push('IMG_MODE_' + i + '="' + e.mode + '"');
    planLines.push('IMG_OFFSET_' + i + '="' + (e.offset || 0) + '"');
  });
  env.forEach((kv, j) => {
    planLines.push('ENV_KEY_' + j + '="' + kv[0] + '"');
    planLines.push('ENV_VAL_' + j + '="' + kv[1] + '"');
  });

  const runner = RUNNER
    .replace('__PC_IP__', o.pcIp || '192.168.0.2')
    .replace('__PC_PORT__', String(o.pcPort || 52010))
    .replace('__MODE__', mode)
    .replace('__RUN_ID__', crypto.randomBytes(8).toString('hex'))
    .replace('__DO_BACKUP__', o.backup ? '1' : '0')
    .replace('__DO_REBOOT__', o.reboot === false ? '0' : '1')
    .replace('__IMAGE_COUNT__', String(entries.length))
    .replace('__ENV_COUNT__', String(env.length));

  const manifest = {
    kind: 'xrflash-bootstrap', format: 1, createdUtc: new Date().toISOString(),
    mode, backup: !!o.backup, pc: (o.pcIp || '192.168.0.2') + ':' + (o.pcPort || 52010),
    entries, env: env.map((kv) => ({ key: kv[0], value: kv[1] })),
    images: images.map((im) => ({ name: im.name, bytes: fs.statSync(im.file).size })),
  };

  const tarEntries = [
    { name: 'etc/xrflash/run.sh', data: Buffer.from(runner, 'utf8'), mode: 0o755 },
    { name: 'etc/xrflash/plan.sh', data: Buffer.from(planLines.join('\n') + '\n', 'utf8'), mode: 0o644 },
    { name: 'etc/xrflash/manifest.json', data: Buffer.from(JSON.stringify(manifest, null, 2), 'utf8'), mode: 0o644 },
    { name: 'etc/init.d/S99xrflash', data: Buffer.from(INIT_SCRIPT, 'utf8'), mode: 0o755 },
  ];
  for (const im of images) tarEntries.push({ name: 'etc/xrflash/img/' + im.name, file: im.file, mode: 0o644 });

  tarGz(tarEntries, o.out);
  const st = fs.statSync(o.out);
  return { bundle: o.out, bytes: st.size, mode, entries, images: manifest.images };
}

/* --------------------------------------------------------- 备份接收（TCP） */
function serveBackup(o) {
  const dir = o.dir;
  fs.mkdirSync(dir, { recursive: true });
  const parts = [];
  let total = 0;
  let doneResolve, doneReject;
  const done = new Promise((res, rej) => { doneResolve = res; doneReject = rej; });
  const server = net.createServer((sock) => {
    if (o.expectIp && sock.remoteAddress !== o.expectIp && sock.remoteAddress !== '::ffff:' + o.expectIp) {
      if (o.log) o.log('忽略来自 ' + sock.remoteAddress + ' 的连接');
      sock.destroy();
      return;
    }
    let buf = Buffer.alloc(0);
    let header = null;
    let need = 0;
    let fd = null;
    let hash = null;
    let got = 0;
    let name = null;
    let expected = null;
    sock.on('data', (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      while (true) {
        if (!header) {
          const nl = buf.indexOf(10);
          if (nl < 0) {
            if (buf.length > 256) { sock.destroy(); }
            return;
          }
          const line = buf.subarray(0, nl).toString('ascii').trim();
          buf = buf.subarray(nl + 1);
          const f = line.split(' ');
          if (f.length !== 4 || f[0] !== 'XB1') { if (o.log) o.log('坏头部 ' + line.slice(0, 60)); sock.destroy(); return; }
          name = f[1]; need = Number(f[2]); expected = f[3];
          if (name === 'ping') { if (o.log) o.log('设备探针已执行（ping）'); doneResolve({ dir, parts, bytes: total, ping: true }); sock.end(); return; }
          if (name === 'end') {
            sock.end();
            doneResolve({ dir, parts, bytes: total });
            return;
          }
          const p = path.join(dir, name + '.bin');
          fd = fs.openSync(p, 'w');
          hash = crypto.createHash('sha256');
          got = 0;
          header = p;
          if (o.log) o.log('接收 ' + name + ' (' + need + ' 字节)');
        }
        const take = Math.min(buf.length, need - got);
        if (take > 0) {
          const slice = buf.subarray(0, take);
          fs.writeSync(fd, slice);
          hash.update(slice);
          got += take;
          buf = buf.subarray(take);
        }
        if (got >= need) {
          fs.closeSync(fd);
          fd = null;
          const digest = hash.digest('hex');
          if (digest !== expected) {
            sock.destroy();
            doneReject(new Error(name + ' 校验失败: 设备 ' + expected + ' 本地 ' + digest));
            return;
          }
          parts.push({ name, bytes: need, sha256: digest, file: header });
          total += need;
          if (o.log) o.log(name + ' 完成 ' + digest.slice(0, 12) + '…');
          header = null; name = null;
        }
        if (buf.length === 0) return;
      }
    });
    sock.on('error', () => {});
  });
  server.listen(o.port || 52010, o.host || '0.0.0.0');
  return {
    port: server.address().port,
    done,
    close: () => server.close(),
  };
}

/* ------------------------------------------------------------- 自检 */
async function selftest() {
  const FLASH = 512 * 1024 * 1024;
  const MTD = { bl2: 0, ubi: 0x20000 };
  const VOLS = { fip: [0x01000000, 2 * 1024 * 1024], factory: [0x03000000, 2 * 1024 * 1024], fit: [0x04000000, 200 * 1024 * 1024] };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'xrflash-js-'));
  const flashPath = path.join(tmp, 'flash.bin');
  fs.writeFileSync(flashPath, Buffer.alloc(0));
  fs.truncateSync(flashPath, FLASH);
  const st = { upload_id: 0, task_id: 0, state: 'idle', busy: false, code: 0, output: '', phase: '', download_id: 0, download_size: 0, lease: null, file: null };
  const rd = (off, n) => { const fd = fs.openSync(flashPath, 'r'); const b = Buffer.alloc(n); fs.readSync(fd, b, 0, n, off); fs.closeSync(fd); return b; };
  const wr = (off, b) => { const fd = fs.openSync(flashPath, 'r+'); fs.writeSync(fd, b, 0, b.length, off); fs.closeSync(fd); };
  const snap = () => ({ upload_id: st.upload_id, state: st.state, busy: st.busy, code: st.code, output: st.output, id: st.task_id, phase: st.phase, download_id: st.download_id, download_size: st.download_size });
  const server = http.createServer((req, res) => {
    const u = new URL('http://x' + req.url);
    const p = u.pathname;
    const send = (o, code = 200) => { const b = Buffer.from(JSON.stringify(o)); res.writeHead(code, { 'Content-Type': 'application/json', 'Content-Length': b.length }); res.end(b); };
    if (p === '/api/device' && req.method === 'GET') return send({ model: 'Gemtek XG2010G', version: 'U-Boot 2026.07-wiro-selftest', ubi: true, rebuild: false, flash_bytes: FLASH });
    if (p === '/api/storage' && req.method === 'GET') {
      const t = [{ kind: 'mtd', name: 'spi-nand0', size: FLASH, whole: true }];
      for (const k of Object.keys(MTD)) t.push({ kind: 'mtd', name: k, size: k === 'bl2' ? 131072 : FLASH - 0x20000 });
      for (const k of Object.keys(VOLS)) t.push({ kind: 'ubi', name: k, size: VOLS[k][1] });
      return send({ targets: t });
    }
    if (p === '/api/task' && req.method === 'GET') return send(snap());
    const m = p.match(/^\/api\/download\/(\d+)\/(\d+)\/(\d+)$/);
    if (m) {
      const tid = Number(m[1]), off = Number(m[2]), n = Number(m[3]);
      if (!st.lease || st.download_id !== tid || st.lease[2] !== off) { res.writeHead(409, { 'Content-Length': 0 }); return res.end(); }
      const data = rd(st.lease[0] + off, n);
      st.lease = [st.lease[0], st.lease[1], off + n];
      if (off + n >= st.lease[1]) { st.busy = false; st.download_id = 0; st.lease = null; st.state = 'done'; }
      res.writeHead(200, { 'Content-Type': 'application/octet-stream', 'Content-Length': data.length });
      return res.end(data);
    }
    if (p === '/api/upload' && req.method === 'POST') {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        st.upload_id += 1;
        st.file = path.join(tmp, 'upload.bin');
        fs.writeFileSync(st.file, Buffer.concat(chunks));
        st.state = 'idle'; st.phase = 'ready'; st.busy = false; st.code = 0;
        send(snap());
      });
      return;
    }
    if (p === '/api/task' && req.method === 'POST') {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        const o = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
        st.task_id += 1; st.code = 0; st.state = 'done'; st.busy = false; st.phase = '';
        if (o.operation === 'backup') {
          let base, total;
          if (o.kind === 'mtd' && o.target === 'spi-nand0') { base = o.offset; total = o.size || (FLASH - o.offset); }
          else if (o.kind === 'ubi' && VOLS[o.target]) { base = VOLS[o.target][0]; total = o.size || VOLS[o.target][1]; }
          else if (o.kind === 'mtd' && MTD[o.target] !== undefined) { base = MTD[o.target] + o.offset; total = o.size || 131072; }
          else { st.code = 2; st.state = 'error'; return send(snap()); }
          st.state = 'done'; st.busy = true; st.phase = 'backup-ready';
          st.download_id = st.task_id; st.download_size = total; st.lease = [base, total, 0];
          return send(snap());
        }
        const data = st.file && fs.existsSync(st.file) ? fs.readFileSync(st.file) : Buffer.alloc(0);
        if (o.operation === 'flash-bl2') { wr(0, data); st.output = 'BL2 written and verified'; }
        else if (o.operation === 'flash-uboot') { wr(VOLS.fip[0], data); st.output = 'FIP written and verified (' + data.length + ' bytes)'; }
        else if (o.operation === 'flash-board-data') { wr(VOLS.factory[0], data); st.output = "Wrote and verified " + data.length + " bytes in UBI volume 'factory'"; }
        else if (o.operation === 'flash') { wr(VOLS.fit[0], data); st.output = "Firmware written to UBI volume 'fit'; readback CRC " + (zlib.crc32 ? zlib.crc32(data).toString(16).padStart(8, '0') : '00000000'); }
        else if (o.operation === 'ubi-rebuild') { st.output = 'UBI rebuilt with empty base volumes'; }
        else if (o.operation === 'reset') { st.state = 'idle'; st.output = 'resetting'; }
        else { st.code = 2; st.state = 'error'; st.output = 'unknown'; }
        send(snap());
      });
      return;
    }
    res.writeHead(404, { 'Content-Length': 0 }); res.end();
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const url = 'http://127.0.0.1:' + server.address().port;
  const fails = [];
  const chk = (c, w) => { console.log((c ? '  ok   ' : '  FAIL ') + w); if (!c) fails.push(w); };
  try {
    const c = new DeviceClient(url, { poll: 10 });
    const d = await c.probe();
    chk(d.model === 'Gemtek XG2010G' && d.flashBytes === FLASH, 'probe 型号/容量');
    chk((await c.storage()).length >= 5, 'storage 目录');
    const pre = path.join(tmp, 'pre.bin');
    fs.writeFileSync(pre, crypto.randomBytes(128 * 1024));
    const t1 = await c.flashFile('flash-bl2', pre);
    chk(/BL2 written and verified/.test(t1.output), '写入 BL2 回执');
    const fw = path.join(tmp, 'fw.itb');
    fs.writeFileSync(fw, Buffer.concat([Buffer.from([0xd0, 0x0d, 0xfe, 0xed]), crypto.randomBytes(1024 * 1024)]));
    const t2 = await c.flashFile('flash', fw);
    chk(/readback CRC/.test(t2.output), '写入固件回执');
    const out = path.join(tmp, 'bk.bin');
    const r = await c.backup('ubi', 'factory', 0, 0, out);
    chk(r.sha256 === crypto.createHash('sha256').update(fs.readFileSync(out)).digest('hex'), '备份 SHA-256');
    const bundle = path.join(tmp, 'probe.tar.gz');
    const ub = path.join(tmp, 'u-boot.bin');
    fs.writeFileSync(ub, crypto.randomBytes(64 * 1024));
    const b = buildBundle({ mode: 'vendor', uboot: ub, ubootSha: crypto.createHash('sha256').update(fs.readFileSync(ub)).digest('hex'), out: bundle, backup: true });
    chk(b.bytes > 0 && fs.existsSync(bundle), '生成 vendor 包');
    chk(fs.existsSync(path.join(__dirname, 'layouts', 'xg2010g-stock.json')), '布局文件随包分发');
    const unzipped = zlib.gunzipSync(fs.readFileSync(bundle));
    chk(unzipped.includes(Buffer.from('etc/init.d/S99xrflash')) && unzipped.includes(Buffer.from('etc/xrflash/run.sh')), '包内含 init 脚本与 runner');
  } finally {
    server.close();
  }
  console.log(fails.length ? '\n自检：' + fails.length + ' 项失败' : '\n自检通过（0 失败）');
  return fails.length ? 1 : 0;
}

/* ------------------------------------------------------------- Electron */
function startElectron() {
  const { app, BrowserWindow, ipcMain, dialog } = require('electron');
  const state = { client: null, win: null };

  const HTML = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<style>
*{box-sizing:border-box} body{margin:0;font:13px/1.5 "Microsoft YaHei UI",system-ui;background:#0f1115;color:#e6e6e6}
header{display:flex;align-items:center;gap:14px;padding:12px 16px;background:#161922;border-bottom:1px solid #262b36}
h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.3px}
.sub{color:#8b93a3;font-size:12px}
.pill{margin-left:auto;padding:4px 10px;border-radius:999px;font-size:12px;background:#3a1d1d;color:#ff9d9d}
.pill.ok{background:#12301b;color:#77e39a}
.bar{display:flex;gap:10px;align-items:center;padding:10px 16px;background:#12151c;border-bottom:1px solid #222733;flex-wrap:wrap}
input,select,textarea{background:#0b0d12;border:1px solid #2a3140;color:#e6e6e6;border-radius:6px;padding:6px 8px;font:inherit}
input:focus,select:focus{outline:1px solid #3b82f6;border-color:#3b82f6}
button{background:#1d2431;color:#dbe3ef;border:1px solid #2f3a4d;border-radius:6px;padding:6px 12px;cursor:pointer;font:inherit}
button:hover{background:#25303f} button:disabled{opacity:.45;cursor:not-allowed}
button.primary{background:#1f6feb;border-color:#2f7ff5;color:#fff}
button.danger{background:#5a1d1d;border-color:#7a2a2a;color:#ffd9d9}
nav{display:flex;gap:4px;padding:8px 16px 0}
nav button{border-radius:8px 8px 0 0;border-bottom:none;background:#141821;color:#9aa4b6}
nav button.on{background:#1b2130;color:#fff}
main{padding:14px 16px;height:calc(100vh - 300px);overflow:auto}
.card{background:#141821;border:1px solid #232a38;border-radius:10px;padding:14px;margin-bottom:12px}
.card h2{font-size:13px;margin:0 0 10px;color:#9db2d3;font-weight:600}
.row{display:flex;gap:10px;align-items:center;margin:6px 0;flex-wrap:wrap}
label{color:#93a0b4;min-width:86px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #212836;font-size:12px}
th{color:#8b93a3;font-weight:500}
.gate{font-size:12px;padding:4px 8px;border-radius:6px;background:#3a1d1d;color:#ff9d9d;display:inline-block}
.gate.ok{background:#12301b;color:#77e39a}
#log{height:150px;overflow:auto;background:#0b0d12;border-top:1px solid #222733;padding:8px 16px;font:12px/1.45 Consolas,monospace;color:#9fb0c7;white-space:pre-wrap}
#pb{height:4px;background:#1b2130} #pbi{height:100%;width:0;background:#2f7ff5;transition:width .15s}
.hint{color:#7d879a;font-size:12px}
</style></head><body>
<header><h1>XG2010G 刷机工具箱</h1><span class="sub">备份 / 刷写 / 整片恢复 / 免拆引导 · 单文件 Electron</span><span id="status" class="pill">未连接</span></header>
<div class="bar">
  <label style="min-width:auto">设备</label><input id="host" value="http://192.168.255.1" size="24">
  <label style="min-width:auto">本机源</label><input id="bind" size="14" placeholder="192.168.255.2">
  <button class="primary" id="btnConnect">连接并探测</button>
  <button id="btnStorage">刷新存储</button>
</div>
<div id="pb"><div id="pbi"></div></div>
<nav>
  <button data-tab="dev" class="on">设备</button><button data-tab="bk">备份</button>
  <button data-tab="fl">刷写</button><button data-tab="bo">免拆引导</button>
</nav>
<main>
  <section id="tab-dev">
    <div class="card"><h2>设备信息</h2><div id="devInfo" class="hint">未连接</div>
      <div class="row"><label>存储</label></div>
      <table><thead><tr><th>类型</th><th>名称</th><th>大小</th><th>整片</th></tr></thead><tbody id="storage"></tbody></table>
    </div>
  </section>
  <section id="tab-bk" hidden>
    <div class="card"><h2>备份 <span id="gate" class="gate">备份门禁：未通过</span></h2>
      <div class="row"><label>目标</label><select id="bkTarget"></select>
        <label>偏移</label><input id="bkOff" value="0" size="10">
        <label>长度</label><input id="bkSize" value="0" size="10" title="0 = 整段"></div>
      <div class="row"><label>保存到</label><button id="bkPick">选择文件…</button><span id="bkOut" class="hint">未选择</span></div>
      <div class="row"><button class="primary" id="bkStart">开始备份</button></div>
    </div>
    <div class="card"><h2>整机备份</h2>
      <div class="row"><button id="bkWhole">整片备份 spi-nand0（约 512 MiB）</button>
      <button id="bkLayout">按原厂布局拼装 restore-fullflash.bin</button>
      <button id="bkIdent">只备份身份数据 2 MiB</button></div>
      <p class="hint">备份走设备的下载租约协议，逐段校验长度与 SHA-256；整片备份完成后才解锁刷写页的引导链/裸写/整片恢复。</p>
    </div>
  </section>
  <section id="tab-fl" hidden>
    <div class="card"><h2>写入分区</h2>
      <div class="row"><label>BL2</label><button data-pick="bl2">选择…</button><span id="p_bl2" class="hint">未选择</span><button data-flash="flash-bl2">写入</button></div>
      <div class="row"><label>U-Boot FIP</label><button data-pick="fip">选择…</button><span id="p_fip" class="hint">未选择</span><button data-flash="flash-uboot">写入</button></div>
      <div class="row"><label>身份 factory</label><button data-pick="factory">选择…</button><span id="p_factory" class="hint">未选择</span><button data-flash="flash-board-data">写入</button></div>
      <div class="row"><label>系统固件</label><button data-pick="fit">选择…</button><span id="p_fit" class="hint">未选择</span><button data-flash="flash">写入</button></div>
    </div>
    <div class="card"><h2>高级（需整片备份）</h2>
      <div class="row"><label>裸写偏移</label><input id="rawOff" value="0x0" size="12">
        <button id="rawPick">选择…</button><span id="rawFile" class="hint">未选择</span><button class="danger" id="rawGo">裸写</button></div>
      <div class="row"><label>恢复镜像</label><button id="rstPick">选择…</button><span id="rstFile" class="hint">未选择</span><button class="danger" id="rstGo">整片恢复</button></div>
      <div class="row"><button id="doReset">重启设备</button></div>
    </div>
  </section>
  <section id="tab-bo" hidden>
    <div class="card"><h2>① 生成 vendor-config 包（离线可用）</h2>
      <div class="row"><label>模式</label><select id="boMode">
        <option value="probe">探针（只写一个 txt，不碰 flash）</option>
        <option value="vendor">引导替换（/opt/econet/tcboot.bin + version=0.1）</option>
        <option value="uboot">直接 mtd write bootloader（进阶）</option></select></div>
      <div class="row"><label>U-Boot</label><button id="boPickUboot">选择…</button><span id="boUboot" class="hint">未选择</span></div>
      <div class="row"><label>固件(可选)</label><button id="boPickFw">选择…</button><span id="boFw" class="hint">未选择</span></div>
      <div class="row"><label>电脑 IP</label><input id="boPc" value="192.168.0.2" size="16">
        <label><input type="checkbox" id="boBackup" checked> 上传前先整片备份到本机</label></div>
      <div class="row"><label>env</label><input id="boEnv" size="30" placeholder="bootdelay=1,foo=bar"></div>
      <div class="row"><button class="primary" id="boBuild">生成压缩包…</button><span id="boOut" class="hint"></span></div>
    </div>
    <div class="card"><h2>② 上传到原厂系统</h2>
      <div class="row"><label>原厂地址</label><input id="stHost" value="192.168.0.1" size="16">
        <label>密码</label><input id="stPwd" type="password" size="18">
        <label>证书指纹</label><input id="stPin" size="26" placeholder="可空"></div>
      <div class="row"><label>压缩包</label><button id="stPick">选择…</button><span id="stBundle" class="hint">未选择</span></div>
      <div class="row"><label>备份目录</label><button id="stPickDir">选择…</button><span id="stDir" class="hint">未选择</span></div>
      <div class="row"><button class="danger" id="stGo">上传并重启</button></div>
      <p class="hint">工具只投递文件；mtd0 的擦写由原厂 /etc/init.d/bootloader 在下次启动完成。只对自己拥有的设备使用。</p>
    </div>
  </section>
</main>
<div id="log"></div>
<script>
const { ipcRenderer } = require('electron');
const $ = (id) => document.getElementById(id);
const logEl = $('log');
function log(m){ logEl.textContent += '[' + new Date().toTimeString().slice(0,8) + '] ' + m + '\\n'; logEl.scrollTop = logEl.scrollHeight; }
function setStatus(t, ok){ const s=$('status'); s.textContent=t; s.className='pill'+(ok?' ok':''); }
function num(v){ v=String(v||'').trim(); if(!v) return 0; return v.toLowerCase().startsWith('0x')?parseInt(v,16):parseInt(v,10); }
const picked = { bl2:null, fip:null, factory:null, fit:null, raw:null, rst:null, uboot:null, fw:null, bundle:null, dir:null, out:null };
let gateOk = false;
function applyGate(){
  document.querySelectorAll('[data-flash="flash-bl2"],[data-flash="flash-uboot"]').forEach(function(b){ b.disabled = !gateOk; });
  ['rawGo','rstGo'].forEach(function(id){ var e = $(id); if (e) e.disabled = !gateOk; });
  var g = $('gate'); if (g) { g.className = 'gate' + (gateOk ? ' ok' : ''); if (!gateOk) g.textContent = '备份门禁：未通过'; }
}
applyGate();

// tabs
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('on',x===b));
  ['dev','bk','fl','bo'].forEach(t=>{ $('tab-'+t).hidden = (t!==b.dataset.tab); });
});

ipcRenderer.on('progress',(e,f)=>{ $('pbi').style.width = Math.max(0,Math.min(100,f*100))+'%'; });
ipcRenderer.on('log',(e,m)=>log(m));

async function call(ch,arg){ try { return await ipcRenderer.invoke(ch,arg); } catch(e){ log('失败: '+e.message); throw e; } }

$('btnConnect').onclick = async()=>{
  setStatus('连接中…',false);
  try{
    const d = await call('device:connect',{host:$('host').value.trim(),bind:$('bind').value.trim()});
    setStatus('已连接 '+d.device.model,true);
    $('devInfo').textContent = [ '型号: '+d.device.model, '引导: '+d.device.version,
      '容量: '+(d.device.flashBytes/1048576).toFixed(0)+' MiB', 'UBI: '+(d.device.ubi?'是':'否'),
      '整片恢复: '+(d.device.xrRestore?('v'+d.device.xrRestore.version):'不支持') ].join('   ');
    fillStorage(d.targets);
  }catch(e){ setStatus('连接失败',false); }
};
$('btnStorage').onclick = async()=>{ fillStorage(await call('device:storage',{})); };
function fillStorage(tg){
  const tb=$('storage'); tb.innerHTML='';
  const sel=$('bkTarget'); sel.innerHTML='';
  (tg||[]).forEach(t=>{
    const tr=document.createElement('tr');
    tr.innerHTML='<td>'+t.kind+'</td><td>'+t.name+'</td><td>'+(t.size/1048576).toFixed(1)+' MiB</td><td>'+(t.whole?'是':'')+'</td>';
    tb.appendChild(tr);
    const o=document.createElement('option'); o.value=t.kind+':'+t.name; o.textContent=t.kind+':'+t.name;
    sel.appendChild(o);
  });
  const w=(tg||[]).find(t=>t.whole); if(w) sel.value=w.kind+':'+w.name;
}

async function pickFile(label){ const p = await call('dialog:open',{}); if(p){ log('选择 '+label+': '+p); } return p; }
document.querySelectorAll('[data-pick]').forEach(b=>b.onclick=async()=>{
  const k=b.dataset.pick; const p=await pickFile(k); if(p){ picked[k]=p; $('p_'+k).textContent=p.split(/[\\\\/]/).pop(); }
});
document.querySelectorAll('[data-flash]').forEach(b=>b.onclick=async()=>{
  const op=b.dataset.flash; const k={ 'flash-bl2':'bl2','flash-uboot':'fip','flash-board-data':'factory','flash':'fit' }[op];
  const f=picked[k]; if(!f) return log('先选择文件');
  if(op==='flash-bl2'||op==='flash-uboot'){ if(!gateOk) return log('需要先在「备份」页完成整片备份'); }
  const ok = await call('confirm',{msg:'将执行 '+op+'\\n文件: '+f});
  if(!ok) return;
  const t = await call('device:flash',{op,file:f,extra: op==='flash-board-data'?{target:'factory'}:null});
  log(op+' 回执: '+String(t.output||'').slice(0,160));
});

$('bkPick').onclick=async()=>{ const p=await call('dialog:save',{name:'backup.bin'}); if(p){ picked.out=p; $('bkOut').textContent=p; } };
$('bkStart').onclick=async()=>{
  const v=$('bkTarget').value.split(':'); if(v.length!==2) return log('先选目标');
  if(!picked.out) return log('先选择保存位置');
  const r = await call('device:backup',{kind:v[0],name:v[1],offset:num($('bkOff').value),size:num($('bkSize').value),out:picked.out});
  log('备份完成 '+r.length+' 字节 '+r.sha256.slice(0,16)+'…');
  if(v[0]==='mtd'&&v[1]==='spi-nand0'&&num($('bkSize').value)===0&&num($('bkOff').value)===0) unlockGate(picked.out, r.sha256);
};
$('bkWhole').onclick=async()=>{
  const d=await call('dialog:dir',{}); if(!d) return;
  const out=d+'/full-'+Date.now()+'.bin';
  const r=await call('device:backup',{kind:'mtd',name:'spi-nand0',offset:0,size:0,out});
  log('整片备份完成 '+r.sha256.slice(0,16)+'…'); unlockGate(out,r.sha256);
};
$('bkLayout').onclick=async()=>{
  const d=await call('dialog:dir',{}); if(!d) return;
  const r=await call('device:backupAll',{outDir:d});
  log('拼装完成 '+r.image); unlockGate(r.image, r.sha256);
};
$('bkIdent').onclick=async()=>{
  const d=await call('dialog:dir',{}); if(!d) return;
  const r=await call('device:identity',{out:d+'/dsd.bin'});
  log('身份数据已保存 '+r.sha256.slice(0,16)+'…（不足以解锁引导写入）');
};
function unlockGate(path,sha){ gateOk=true; applyGate(); const g=$('gate'); g.className='gate ok'; g.textContent='备份门禁：已通过 ('+path.split(/[\\\\/]/).pop()+', '+sha.slice(0,12)+'…)'; }

$('rawPick').onclick=async()=>{ const p=await pickFile('raw'); if(p){ picked.raw=p; $('rawFile').textContent=p; } };
$('rawGo').onclick=async()=>{
  if(!gateOk) return log('需要先整片备份'); if(!picked.raw) return log('先选择文件');
  if(!await call('confirm',{msg:'裸写 '+picked.raw+' @ '+$('rawOff').value})) return;
  const t=await call('device:raw',{offset:num($('rawOff').value),file:picked.raw}); log('裸写回执: '+t.output.slice(0,120));
};
$('rstPick').onclick=async()=>{ const p=await pickFile('restore'); if(p){ picked.rst=p; $('rstFile').textContent=p; } };
$('rstGo').onclick=async()=>{
  if(!gateOk) return log('需要先整片备份'); if(!picked.rst) return log('先选择镜像');
  if(!await call('confirm',{msg:'整片恢复会覆盖全部 flash: '+picked.rst})) return;
  const r=await call('device:restore',{image:picked.rst}); log('整片恢复完成，'+r.windows+' 个窗口');
};
$('doReset').onclick=async()=>{ if(await call('confirm',{msg:'重启设备？'})){ await call('device:reset',{}); log('已发送重启'); } };

$('boPickUboot').onclick=async()=>{ const p=await pickFile('u-boot'); if(p){ picked.uboot=p; $('boUboot').textContent=p; } };
$('boPickFw').onclick=async()=>{ const p=await pickFile('firmware'); if(p){ picked.fw=p; $('boFw').textContent=p; } };
$('boBuild').onclick=async()=>{
  const out=await call('dialog:save',{name:'vendorcfg.tar.gz'}); if(!out) return;
  const env=$('boEnv').value.split(',').filter(s=>s.includes('=')).map(s=>[s.split('=')[0],s.slice(s.indexOf('=')+1)]);
  const r=await call('bootstrap:build',{mode:$('boMode').value,uboot:picked.uboot,firmware:picked.fw,out,backup:$('boBackup').checked,pcIp:$('boPc').value,env});
  $('boOut').textContent=r.bundle; picked.bundle=r.bundle; $('stBundle').textContent=r.bundle;
  log('已生成 '+r.bundle+' ('+r.bytes+' 字节)');
};
$('stPick').onclick=async()=>{ const p=await pickFile('bundle'); if(p){ picked.bundle=p; $('stBundle').textContent=p; } };
$('stPickDir').onclick=async()=>{ const d=await call('dialog:dir',{}); if(d){ picked.dir=d; $('stDir').textContent=d; } };
$('stGo').onclick=async()=>{
  if(!picked.bundle) return log('先选择压缩包'); if(!$('stPwd').value) return log('请输入 Admin Password');
  if($('boBackup').checked && !picked.dir) return log('勾选了先备份，请选择备份目录');
  if(!await call('confirm',{msg:'将登录原厂页面并上传，设备随后重启。确认这是你自己的设备？'})) return;
  const r=await call('bootstrap:push',{bundle:picked.bundle,password:$('stPwd').value,host:$('stHost').value,pin:$('stPin').value||null,backupDir:$('boBackup').checked?picked.dir:null});
  log('上传 HTTP '+r.upload.status+' '+r.upload.response);
  if(r.backup && r.backup.ping) log('探针已执行（收到设备 ping）——原厂通道可用');
  else if(r.backup) log('备份完成: '+r.backup.parts.length+' 个分区 / '+r.backup.bytes+' 字节 / '+r.backup.dir);
};

log('就绪。真机：接 LAN4，电脑设 192.168.255.2/24，连接 → 备份 → 刷写。');
</script></body></html>`;

  ipcMain.handle('dialog:open', async () => {
    const r = await dialog.showOpenDialog(state.win, { properties: ['openFile'] });
    return r.canceled ? null : r.filePaths[0];
  });
  ipcMain.handle('dialog:save', async (e, a) => {
    const r = await dialog.showSaveDialog(state.win, { defaultPath: a && a.name });
    return r.canceled ? null : r.filePath;
  });
  ipcMain.handle('dialog:dir', async () => {
    const r = await dialog.showOpenDialog(state.win, { properties: ['openDirectory', 'createDirectory'] });
    return r.canceled ? null : r.filePaths[0];
  });
  ipcMain.handle('confirm', async (e, a) => {
    const r = await dialog.showMessageBox(state.win, {
      type: 'warning', buttons: ['取消', '继续'], defaultId: 0, cancelId: 0,
      message: (a && a.msg) || '确认？',
    });
    return r.response === 1;
  });

  const client = (host, bind) => new DeviceClient(host, {
    bindIp: bind || null,
    poll: 500,
    log: (m) => send('log', m),
  });
  const send = (ch, m) => { if (state.win) state.win.webContents.send(ch, m); };
  const prog = (a, b) => send('progress', Math.max(0, Math.min(1, b ? a / b : 0)));

  ipcMain.handle('device:connect', async (e, a) => {
    state.client = client(a.host, a.bind);
    const d = await state.client.probe();
    const targets = await state.client.storage();
    send('log', '已连接 ' + d.model + ' / ' + d.version);
    return { device: d, targets };
  });
  ipcMain.handle('device:storage', async () => (state.client || client()).storage());
  ipcMain.handle('device:backup', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    return state.client.backup(a.kind, a.name, a.offset, a.size, a.out, prog);
  });
  ipcMain.handle('device:identity', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    const tg = await state.client.storage();
    const vol = tg.filter((t) => t.kind === 'ubi' && t.name === 'factory');
    if (vol.length === 1 && vol[0].size >= 2097152) return state.client.backup('ubi', 'factory', 0, 2097152, a.out, prog);
    return state.client.backup('mtd', 'spi-nand0', 0x400000, 2097152, a.out, prog);
  });
  ipcMain.handle('device:backupAll', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    const layout = JSON.parse(fs.readFileSync(path.join(__dirname, 'layouts', 'xg2010g-stock.json'), 'utf8'));
    const tg = await state.client.storage();
    const have = new Map(tg.map((t) => [t.kind + ':' + t.name, t]));
    fs.mkdirSync(a.outDir, { recursive: true });
    const image = path.join(a.outDir, 'restore-fullflash.bin');
    const tmp = image + '.partial';
    const fd = fs.openSync(tmp, 'w');
    const h = crypto.createHash('sha256');
    const parts = [];
    let total = 0;
    for (const p of layout.parts) total += p.length;
    let done = 0;
    for (const p of layout.parts) {
      const t = have.get((p.kind || 'mtd') + ':' + (p.name || p.role));
      let buf;
      if (t && t.size >= p.length) {
        const seg = path.join(a.outDir, '.' + p.role + '.bin');
        const r = await state.client.backup(p.kind || 'mtd', p.name || p.role, p.source_offset || 0, p.length, seg, prog);
        buf = fs.readFileSync(seg); fs.unlinkSync(seg);
        parts.push({ role: p.role, offset: p.offset, length: p.length, sha256: r.sha256, captured: true });
      } else {
        buf = Buffer.alloc(p.length, 0xff);
        parts.push({ role: p.role, offset: p.offset, length: p.length, sha256: crypto.createHash('sha256').update(buf).digest('hex'), captured: false });
      }
      fs.writeSync(fd, buf);
      h.update(buf);
      done += p.length;
      prog(done, total);
    }
    fs.closeSync(fd);
    fs.renameSync(tmp, image);
    const digest = h.digest('hex');
    fs.writeFileSync(path.join(a.outDir, 'SHA256.txt'), digest + '  restore-fullflash.bin\n');
    fs.writeFileSync(path.join(a.outDir, 'backup-info.json'), JSON.stringify({ kind: 'xrflash-backup', image: 'restore-fullflash.bin', imageSha256: digest, parts }, null, 2));
    return { image, sha256: digest };
  });
  ipcMain.handle('device:flash', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    const t = await state.client.flashFile(a.op, a.file, a.extra || {}, prog);
    send('log', a.op + ': ' + String(t.output || '').slice(0, 140));
    return t;
  });
  ipcMain.handle('device:raw', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    return state.client.writeRaw(a.offset, a.file);
  });
  ipcMain.handle('device:restore', async (e, a) => {
    if (!state.client) throw new Error('先连接设备');
    return state.client.restoreV2(a.image, prog);
  });
  ipcMain.handle('device:reset', async () => {
    if (state.client) await state.client.reset();
    return true;
  });
  ipcMain.handle('bootstrap:build', async (e, a) => {
    const sha = async (p) => (p ? crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex') : null);
    return buildBundle({
      mode: a.mode, uboot: a.uboot, ubootSha: await sha(a.uboot),
      firmware: a.firmware, firmwareSha: await sha(a.firmware),
      out: a.out, backup: a.backup, pcIp: a.pcIp, env: a.env || [], reboot: true,
    });
  });
  ipcMain.handle('bootstrap:push', async (e, a) => {
    const st = new StockClient({ host: a.host, pin: a.pin, log: (m) => send('log', m) });
    const p = await st.probe();
    send('log', '原厂页面 HTTP ' + p.status + '，证书 ' + p.fingerprint);
    const sid = await st.login(a.password);
    send('log', '已登录 (Session-Id=' + sid.slice(0, 8) + '…)');
    let listener = null;
    if (a.backupDir) listener = serveBackup({ dir: a.backupDir, port: 52010, expectIp: a.host, log: (m) => send('log', m) });
    const up = await st.uploadVendorConfig(a.bundle);
    send('log', '上传 HTTP ' + up.status + ' ' + up.response);
    let reboot = '';
    try { reboot = await st.reboot(); } catch (err) { reboot = '未确认: ' + err.message; }
    let backup = null;
    if (listener) {
      send('log', '等待设备回传整片备份…');
      try { backup = await Promise.race([listener.done, sleep(1800000).then(() => { throw new Error('备份超时'); })]); }
      catch (err) { send('log', '备份未完成: ' + err.message); }
      listener.close();
    }
    return { probe: p, upload: up, reboot, backup };
  });

  app.whenReady().then(() => {
    const win = new BrowserWindow({
      width: 1300, height: 940, backgroundColor: '#0f1115',
      title: 'XG2010G 刷机工具箱',
      webPreferences: { nodeIntegration: true, contextIsolation: false },
    });
    state.win = win;
    const htmlPath = path.join(os.tmpdir(), 'xg2010g-toolkit-' + process.pid + '.html');
    fs.writeFileSync(htmlPath, HTML, 'utf8');

    // --check：启动后自检界面脚本是否跑通，然后退出（自动化用）
    if (process.argv.includes('--check')) {
      win.webContents.once('did-finish-load', async () => {
        await sleep(1200);
        try {
          const r = await win.webContents.executeJavaScript(
            '({tabs:document.querySelectorAll("nav button").length,' +
            ' log:((document.getElementById("log")||{}).textContent||"").slice(-60),' +
            ' bl2Disabled:(document.querySelector("[data-flash=flash-bl2]")||{}).disabled,' +
            ' gate:((document.getElementById("gate")||{}).textContent||"")})');
          console.log('UI-CHECK ' + JSON.stringify(r));
        } catch (e) { console.log('UI-CHECK-ERROR ' + e.message); }
        app.quit();
      });
    }

    // --shot <png>：把窗口自身截图后退出（文档用；无合成的环境可能拿到 0x0）
    const shotIdx = process.argv.indexOf('--shot');
    if (shotIdx > 0 && process.argv[shotIdx + 1]) {
      const target = process.argv[shotIdx + 1];
      win.webContents.once('did-finish-load', async () => {
        await sleep(1500);
        try {
          const img = await win.webContents.capturePage();
          if (img.getSize().width > 0) {
            fs.writeFileSync(target, img.toPNG());
            console.log('screenshot -> ' + target);
          } else console.log('screenshot unavailable (no compositor)');
        } catch (e) { console.log('screenshot failed: ' + e.message); }
        app.quit();
      });
    }

    win.loadFile(htmlPath);
    win.webContents.on('did-finish-load', () => send('log', '界面已就绪'));
    app.on('window-all-closed', () => app.quit());
  });
}

/* --------------------------------------------------------------- 入口 */
if (process.argv.includes('--selftest')) {
  selftest().then((c) => process.exit(c)).catch((e) => { console.error(e); process.exit(2); });
} else if (process.versions.electron) {
  startElectron();
} else if (require.main === module) {
  console.log('用法：');
  console.log('  electron XG2010G_Toolkit.js            图形界面');
  console.log('  node     XG2010G_Toolkit.js --selftest 自检');
}

module.exports = { DeviceClient, StockClient, buildBundle, serveBackup, sha256File, tarGz };
