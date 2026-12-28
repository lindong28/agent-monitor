'use strict';

// Chromium owns resolution; this bridge owns sockets, without decrypting TLS.
const http = require('node:http');
const net = require('node:net');
const tls = require('node:tls');
const dns = require('node:dns').promises;
const crypto = require('node:crypto');

class RouteError extends Error {
  constructor(kind, fallback = false) { super(kind); this.kind = kind; this.fallback = fallback; }
}

function boundedLookup(host, signal, timeout) {
  return new Promise((resolve, reject) => {
    const finish = (error, value) => {
      clearTimeout(timer); signal.removeEventListener('abort', abort);
      if (error) reject(error); else resolve(value);
    };
    const abort = () => finish(new RouteError('client_cancelled'));
    const timer = setTimeout(() => finish(new RouteError('target_dns_timeout', true)), timeout);
    if (signal.aborted) return abort();
    signal.addEventListener('abort', abort, {once: true});
    dns.lookup(host, {family: 4}).then(value => finish(null, value.address),
      () => finish(new RouteError('target_dns_failed', true)));
  });
}

function candidates(value) {
  if (typeof value !== 'string' || !value.trim()) throw new RouteError('proxy_resolution_failed');
  return value.split(';').map(part => {
    const fields = part.trim().split(/\s+/);
    if (fields.length === 1 && fields[0] === 'DIRECT') return {kind: 'DIRECT', key: 'DIRECT'};
    if (fields.length !== 2 || !['PROXY', 'HTTPS', 'SOCKS', 'SOCKS4', 'SOCKS5'].includes(fields[0])) {
      throw new RouteError('proxy_type_unsupported');
    }
    let address;
    try { address = new URL(`http://${fields[1]}`); } catch { throw new RouteError('proxy_resolution_invalid'); }
    if (!address.hostname || address.username || address.password || address.pathname !== '/' || address.search || address.hash) {
      throw new RouteError('proxy_resolution_invalid');
    }
    return {kind: fields[0], host: address.hostname.replace(/^\[|\]$/g, ''),
      port: Number(address.port || (fields[0] === 'HTTPS' ? 443 : fields[0].startsWith('SOCKS') ? 1080 : 80)), key: `${fields[0]} ${address.host}`};
  });
}

function destination(raw, tunnel) {
  let url;
  try { url = new URL(tunnel ? `https://${raw}/` : raw); } catch { throw new RouteError('invalid_target'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || !url.hostname) {
    throw new RouteError('invalid_target');
  }
  if (tunnel && (url.pathname !== '/' || url.search || url.hash)) throw new RouteError('invalid_target');
  return {url, host: url.hostname.replace(/^\[|\]$/g, ''), port: Number(url.port || (url.protocol === 'https:' ? 443 : 80))};
}

function connected(route, target, signal, timeout) {
  return new Promise((resolve, reject) => {
    const direct = route.kind === 'DIRECT';
    const secure = route.kind === 'HTTPS';
    const host = direct ? target.host : route.host;
    const socket = secure ? tls.connect({host, port: route.port, servername: net.isIP(host) ? undefined : host,
      rejectUnauthorized: true, ALPNProtocols: ['http/1.1']}) : net.connect({host, port: direct ? target.port : route.port});
    const abort = () => socket.destroy(new RouteError('client_cancelled'));
    if (signal.aborted) abort(); else signal.addEventListener('abort', abort, {once: true});
    const timer = setTimeout(() => socket.destroy(new RouteError('proxy_connect_timeout', true)), timeout);
    const failed = error => {
      cleanup();
      // Only pre-application connection errors reach this mapping. Proxy TLS
      // certificate/protocol failure is fallover-eligible in Chromium 156.
      if (error instanceof RouteError) return reject(error);
      const codes = ['ENOTFOUND', 'EAI_AGAIN', 'ECONNREFUSED', 'ECONNRESET', 'ECONNABORTED',
        'ENETUNREACH', 'EHOSTUNREACH', 'ETIMEDOUT', 'ENETDOWN', 'EPIPE'];
      // Node folds TLS 1.2 client-certificate rejection into handshake_failure;
      // unlike Chromium it exposes no certificate-request callback. Keep
      // ambiguous handshake failures terminal instead of changing exit routes.
      const clientAuth = ['ERR_SSL_TLSV13_ALERT_CERTIFICATE_REQUIRED',
        'ERR_SSL_SSLV3_ALERT_BAD_CERTIFICATE', 'ERR_SSL_SSLV3_ALERT_UNSUPPORTED_CERTIFICATE',
        'ERR_SSL_SSLV3_ALERT_CERTIFICATE_UNKNOWN'].includes(error.code);
      if (secure && clientAuth) return reject(new RouteError('proxy_auth_required'));
      const certificates = ['CERT_HAS_EXPIRED', 'CERT_NOT_YET_VALID', 'DEPTH_ZERO_SELF_SIGNED_CERT',
        'SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'UNABLE_TO_GET_ISSUER_CERT',
        'UNABLE_TO_GET_ISSUER_CERT_LOCALLY', 'CERT_REVOKED', 'ERR_TLS_CERT_ALTNAME_INVALID'];
      const protocols = ['ERR_SSL_WRONG_VERSION_NUMBER', 'ERR_SSL_TLSV1_ALERT_PROTOCOL_VERSION',
        'ERR_SSL_UNSUPPORTED_PROTOCOL', 'ERR_SSL_VERSION_TOO_LOW', 'ERR_SSL_VERSION_TOO_HIGH'];
      const proxyTls = secure && (certificates.includes(error.code) || protocols.includes(error.code));
      reject(new RouteError(secure ? 'proxy_tls_failed' : 'proxy_connect_failed', proxyTls || codes.includes(error.code)));
    };
    const cleanup = () => { clearTimeout(timer); signal.removeEventListener('abort', abort); socket.removeListener('error', failed); };
    socket.once('error', failed);
    socket.once(secure ? 'secureConnect' : 'connect', () => { cleanup(); socket.on('error', () => {}); resolve(socket); });
  });
}

class Reader {
  constructor(socket, signal, timeout) {
    this.socket = socket; this.buffer = Buffer.alloc(0); this.pending = null; this.error = null;
    this.data = chunk => { this.buffer = Buffer.concat([this.buffer, chunk]); this.drain(); };
    this.fail = error => {
      this.error = error instanceof RouteError ? error : new RouteError('proxy_connection_closed', true);
      this.drain();
    };
    this.end = () => this.fail(new RouteError('proxy_connection_closed', true));
    this.abort = () => this.fail(new RouteError('client_cancelled'));
    this.timer = setTimeout(() => this.fail(new RouteError('proxy_handshake_timeout', true)), timeout);
    this.signal = signal;
    socket.on('data', this.data); socket.on('error', this.fail); socket.on('end', this.end);
    signal.addEventListener('abort', this.abort, {once: true});
  }
  drain() {
    if (!this.pending) return;
    const {count, resolve, reject} = this.pending;
    if (this.error) { this.pending = null; reject(this.error); }
    else if (this.buffer.length >= count) {
      const data = this.buffer.subarray(0, count); this.buffer = this.buffer.subarray(count);
      this.pending = null; resolve(data);
    }
  }
  read(count) { return new Promise((resolve, reject) => { this.pending = {count, resolve, reject}; this.drain(); }); }
  async headers() {
    const bytes = [];
    for (let n = 0; n < 16384; n++) {
      bytes.push((await this.read(1))[0]);
      if (bytes.length >= 4 && Buffer.from(bytes.slice(-4)).equals(Buffer.from('\r\n\r\n'))) return Buffer.from(bytes).toString('latin1');
    }
    throw new RouteError('proxy_response_invalid');
  }
  release() {
    clearTimeout(this.timer); this.signal.removeEventListener('abort', this.abort);
    this.socket.pause(); this.socket.removeListener('data', this.data);
    this.socket.removeListener('error', this.fail); this.socket.removeListener('end', this.end);
    if (this.buffer.length) this.socket.unshift(this.buffer);
  }
}

async function handshake(socket, route, target, tunnel, signal, timeout) {
  if (route.kind === 'DIRECT' || (!tunnel && ['PROXY', 'HTTPS'].includes(route.kind))) return socket;
  const reader = new Reader(socket, signal, timeout);
  try {
    if (['PROXY', 'HTTPS'].includes(route.kind)) {
      const authority = `${net.isIP(target.host) === 6 ? `[${target.host}]` : target.host}:${target.port}`;
      socket.write(`CONNECT ${authority} HTTP/1.1\r\nHost: ${authority}\r\n\r\n`);
      const headers = await reader.headers();
      const match = /^HTTP\/1\.[01] ([0-9]{3})(?: |\r)/.exec(headers);
      if (!match) throw new RouteError('proxy_response_invalid');
      if (match[1] === '407') throw new RouteError('proxy_auth_required');
      if (match[1] !== '200') throw new RouteError('proxy_tunnel_refused');
    } else if (route.kind === 'SOCKS5') {
      socket.write(Buffer.from([5, 1, 0]));
      const greeting = await reader.read(2);
      if (greeting[0] !== 5) throw new RouteError('socks_protocol_failed', true);
      if (greeting[1] !== 0) throw new RouteError('proxy_auth_required');
      // Chrome SOCKS5 resolves the target at the proxy, including ordinary DNS.
      let address;
      if (net.isIP(target.host) === 4) {
        address = Buffer.from([1, ...target.host.split('.').map(Number)]);
      } else if (net.isIP(target.host) === 6) {
        let host = target.host;
        if (host.includes('.')) {
          const at = host.lastIndexOf(':');
          const bytes = host.slice(at + 1).split('.').map(Number);
          host = host.slice(0, at + 1) + ((bytes[0] << 8) | bytes[1]).toString(16) + ':' + ((bytes[2] << 8) | bytes[3]).toString(16);
        }
        const halves = host.split('::').map(half => half ? half.split(':') : []);
        const groups = halves.length === 2 ? [...halves[0], ...Array(8 - halves[0].length - halves[1].length).fill('0'), ...halves[1]] : halves[0];
        address = Buffer.alloc(17); address[0] = 4;
        groups.forEach((group, index) => address.writeUInt16BE(parseInt(group, 16), 1 + index * 2));
      } else {
        const host = Buffer.from(target.host);
        if (!host.length || host.length > 255) throw new RouteError('invalid_target');
        address = Buffer.concat([Buffer.from([3, host.length]), host]);
      }
      socket.write(Buffer.concat([Buffer.from([5, 1, 0]), address,
        Buffer.from([target.port >> 8, target.port & 255])]));
      const reply = await reader.read(4);
      if (reply[0] !== 5 || reply[2] !== 0) throw new RouteError('socks_protocol_failed', true);
      if (reply[1] === 4) throw new RouteError('socks_target_unreachable');
      if (reply[1] !== 0) throw new RouteError('socks_connect_failed', true);
      const length = reply[3] === 1 ? 4 : reply[3] === 4 ? 16 : reply[3] === 3 ? (await reader.read(1))[0] : 0;
      if (!length) throw new RouteError('socks_protocol_failed', true);
      await reader.read(length + 2);
    } else {
      // SOCKS / SOCKS4 means SOCKS4 with local IPv4 DNS, never SOCKS4a.
      const address = await boundedLookup(target.host, signal, timeout);
      socket.write(Buffer.from([4, 1, target.port >> 8, target.port & 255, ...address.split('.').map(Number), 0]));
      const reply = await reader.read(8);
      if (reply[0] !== 0 || reply[1] !== 90) throw new RouteError('socks_connect_failed', true);
    }
    return socket;
  } finally { reader.release(); }
}

const quotaOrigins = ['https://auth.openai.com', 'https://chatgpt.com'];
const recoveryActions = new Set(['quota-recovery', 'quota-auth-recovery', 'quota-login-recovery']);
function validOrigins(routes) {
  return routes && Object.keys(routes).sort().join(',') === quotaOrigins.join(',')
    && Object.values(routes).every(key => typeof key === 'string' && key.length > 0 && key.length <= 512);
}
function validServiceOrigins(origins) {
  return Array.isArray(origins) && origins.length > 0 && origins.length <= 16
    && new Set(origins).size === origins.length && origins.every(origin => {
      if (typeof origin !== 'string' || origin.length > 253) return false;
      let url;
      try { url = new URL(origin); } catch { return false; }
      const host = url.hostname;
      return origin === 'https://' + host && /^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/.test(host)
        && host.includes('.') && /^[a-z]+$/.test(host.split('.').at(-1))
        && host.split('.').every(label => label && label.length <= 63 && !label.startsWith('-') && !label.endsWith('-'))
        && !/\.(localhost|local|internal|localdomain)$/.test(host);
    });
}
function validServiceRoutes(routes) {
  return routes && typeof routes === 'object' && !Array.isArray(routes)
    && validServiceOrigins(Object.keys(routes))
    && Object.values(routes).every(key => typeof key === 'string' && key.length > 0 && key.length <= 512);
}

class Router {
  constructor(resolve, {timeout = 10000, now = Date.now, monotonic = () => performance.now(), recoveryDebug = false} = {}) {
    this.resolve = resolve; this.timeout = timeout; this.now = now;
    this.bad = new Map(); this.generation = 0; this.sockets = new Set(); this.events = [];
    this.monotonic = monotonic;
    this.generationStarted = this.monotonic();
    this.automatic = new Map();
    this.transportReaders = new Map();
    this.confirmedSockets = new Map();
    this.recoveryGeneration = recoveryDebug === true ? 0 : null;
    this.recoveryRoutes = null;
    this.recoveryCheck = null;
  }
  closeConfirmed(socket, reason) {
    const entry = this.confirmedSockets.get(socket);
    if (!entry) return;
    if (!socket.destroyed) this.record(entry.target, entry.route, reason, entry.scope);
    socket.destroy();
    this.confirmedSockets.delete(socket);
  }
  revokeRecovery(reason) {
    if (this.recoveryGeneration === null) return;
    this.recoveryGeneration++;
    this.recoveryRoutes = null;
    for (const [socket, entry] of this.confirmedSockets) {
      if (entry.confirmation.recovery_action) this.closeConfirmed(socket, reason);
    }
  }
  invalidate(debugOnly = false, reload = Promise.resolve(), category) {
    const previous = this.recoveryRoutes;
    const verify = debugOnly === true && previous !== null && this.recoveryCheck === null
      && ![...this.confirmedSockets.values()].some(({confirmation, target, route, client}) =>
        confirmation.recovery_action && (!client || previous[target.url.origin] !== route.key));
    this.bad.clear(); this.generation++;
    this.generationStarted = this.monotonic();
    this.lastChange = ['dns', 'proxy', 'address', 'link', 'mdns_debug', 'other', 'mixed', 'routing', 'settings']
      .includes(category) ? category : 'unknown';
    for (const scope of this.automatic.keys()) this.deny(scope, 'automatic_route_changed');
    if (!verify) this.revokeRecovery('confirmed_generation_changed');
    const paused = [];
    for (const [socket, {confirmation, client}] of this.confirmedSockets) {
      if (verify && confirmation.recovery_action && client) {
        // pause() alone leaves pipe's drain handlers able to resume either
        // source before the routes have been checked.
        client.unpipe(socket); socket.unpipe(client);
        client.pause(); socket.pause();
        paused.push([socket, client]);
      } else this.closeConfirmed(socket, 'confirmed_generation_changed');
    }
    if (!verify) return;
    const generation = this.generation;
    const checking = this.readOrigins(reload).then(({routes}) => {
      if (generation !== this.generation) return;
      if (quotaOrigins.some(origin => routes[origin] !== previous[origin])) {
        this.revokeRecovery('confirmed_route_changed');
        return;
      }
      for (const [socket, client] of paused) {
        if (!client.destroyed && !socket.destroyed && this.confirmedSockets.has(socket)) {
          client.pipe(socket); socket.pipe(client);
        }
      }
    }).catch(() => {
      if (generation === this.generation) this.revokeRecovery('confirmed_generation_changed');
    }).finally(() => { if (this.recoveryCheck === checking) this.recoveryCheck = null; });
    this.recoveryCheck = checking;
  }
  checkNewScope(scope, entries) {
    // Automatic scope names remain fail-closed even after their record expires.
    for (const collection of [this.automatic, this.transportReaders]) {
      for (const [key, value] of collection) {
        if (value.until + 60000 < this.now()) { clearTimeout(value.timer); collection.delete(key); }
      }
    }
    if (!/^auto-[a-f0-9]{32}$/.test(scope) || this.scopeRecord(scope) || entries.size >= 256) {
      throw new RouteError('automatic_admission_invalid');
    }
  }
  admit(scope, generation, routes, seconds, origins = null, strictOrigins = false) {
    this.checkNewScope(scope, this.automatic);
    if (generation !== this.generation || !Array.isArray(routes) || !routes.length || routes.length > 2
        || routes.some(key => typeof key !== 'string' || key.length > 512)
        || (strictOrigins !== false && strictOrigins !== true)
        || (strictOrigins && (!validServiceRoutes(origins) || routes.includes('DIRECT')))
        || (origins && (!(strictOrigins ? validServiceRoutes(origins) : validOrigins(origins)) || !Object.values(origins).every(key => routes.includes(key))))
        || !Number.isFinite(seconds) || seconds <= 0 || seconds > 120) {
      throw new RouteError('automatic_admission_invalid');
    }
    const value = {generation, origins, strictOrigins, routes: new Set(routes), until: this.now() + seconds * 1000,
      rejection: null, sockets: new Set()};
    value.timer = setTimeout(() => this.deny(scope, 'automatic_admission_expired'), seconds * 1000);
    value.timer.unref(); this.automatic.set(scope, value);
  }
  narrow(scope, quotaOnly = false) {
    const parent = this.automatic.get(scope);
    if (!parent?.origins || parent.parent || parent.strictOrigins || this.rejection(scope)) throw new RouteError('automatic_admission_invalid');
    if (quotaOnly || !parent.child) {
      const child = 'auto-' + crypto.randomBytes(16).toString('hex');
      this.admit(child, parent.generation, [...parent.routes], (parent.until - this.now()) / 1000, parent.origins);
      const value = this.automatic.get(child);
      value.until = parent.until;
      value.parent = scope;
      if (quotaOnly) {
        value.origins = {'https://chatgpt.com': parent.origins['https://chatgpt.com']};
        value.quotaConnected = false;
        value.transport = {pending: 0, connected: false, disqualified: false};
        (parent.quotaChildren ||= new Set()).add(child);
        return child;
      }
      parent.child = child;
    }
    if (this.rejection(parent.child)) throw new RouteError('automatic_admission_invalid');
    return parent.child;
  }
  transportReader(scope) {
    const parent = this.automatic.get(scope);
    if (!parent || parent.strictOrigins || !validOrigins(parent.origins) || this.rejection(scope)) {
      throw new RouteError('automatic_admission_invalid');
    }
    const child = 'auto-' + crypto.randomBytes(16).toString('hex');
    this.checkNewScope(child, this.transportReaders);
    // This names one reader's observations. Its original batch or renewal
    // capability continues to own the routes, deadline, denial and sockets.
    this.transportReaders.set(child, {readerOf: scope, until: parent.until, origins: parent.origins,
      transport: {pending: 0, connected: false, disqualified: false}});
    return child;
  }
  scopeRecord(scope) {
    return this.transportReaders.get(scope) || this.automatic.get(scope);
  }
  async renewalReady(scope) {
    scope = this.transportReaders.get(scope)?.readerOf || scope;
    const admission = this.automatic.get(scope);
    if (!admission?.parent || this.rejection(scope)) return false;
    try {
      const {routes} = await this.resolveOrigins();
      if (Object.keys(admission.origins).every(origin => routes[origin] === admission.origins[origin]) && !this.rejection(scope)) return true;
    } catch {}
    this.deny(scope, 'automatic_route_unobserved');
    return false;
  }
  async readOrigins(ready = Promise.resolve(), origins = quotaOrigins) {
    const generation = this.generation;
    const routes = {};
    let timer;
    try {
      await Promise.race([
        ready.then(() => Promise.all(origins.map(async origin => { routes[origin] = (await this.routes(origin + '/'))[0].key; }))),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new RouteError('proxy_resolution_timeout')), this.timeout); }),
      ]);
    } finally { clearTimeout(timer); }
    if (generation !== this.generation) throw new RouteError('confirmed_generation_changed');
    return {generation, routes};
  }
  async resolveOrigins(origins = null) {
    if (origins !== null) {
      if (!validServiceOrigins(origins)) throw new RouteError('invalid_target');
      return {...await this.readOrigins(Promise.resolve(), origins), strict_origins: true};
    }
    if (this.recoveryCheck) await this.recoveryCheck;
    const result = await this.readOrigins();
    if (this.recoveryGeneration !== null) {
      if (this.recoveryRoutes && quotaOrigins.some(origin => result.routes[origin] !== this.recoveryRoutes[origin])) {
        this.revokeRecovery('confirmed_route_changed');
      }
      this.recoveryRoutes = result.routes;
      result.recovery_generation = this.recoveryGeneration;
    }
    return result;
  }
  deny(scope, reason) {
    const value = this.automatic.get(scope);
    if (value) {
      if (!value.rejection && reason === 'automatic_route_changed') value.change = this.lastChange;
      value.rejection ||= reason;
      if (value.child) this.deny(value.child, reason);
      for (const child of value.quotaChildren || []) this.deny(child, reason);
      for (const socket of value.sockets) socket.destroy();
    }
  }
  rejection(scope) {
    if (!scope.startsWith('auto-')) return null;
    scope = this.transportReaders.get(scope)?.readerOf || scope;
    const value = this.automatic.get(scope);
    if (!value) return 'automatic_admission_missing';
    if (value.generation !== this.generation) this.deny(scope, 'automatic_route_changed');
    if (value.until <= this.now()) this.deny(scope, 'automatic_admission_expired');
    return value.rejection;
  }
  require(scope, target, route) {
    if (!scope.startsWith('auto-')) return;
    let reason = this.rejection(scope);
    if (!reason) {
      const value = this.automatic.get(scope);
      if (!value.routes.has(route.key) || ((value.parent || value.strictOrigins) && value.origins[target.url.origin] !== route.key)) {
        reason = 'automatic_route_unobserved';
      }
    }
    if (reason) { this.deny(scope, reason); throw new RouteError(reason); }
  }
  async routes(url) {
    for (const [key, until] of this.bad) if (until <= this.now()) this.bad.delete(key);
    const list = candidates(await this.resolve(url));
    const bad = route => (this.bad.get(route.key) || 0) > this.now();
    return [...list.filter(route => !bad(route)), ...list.filter(bad)];
  }
  requireConfirmation(confirmation, target, route) {
    if (!confirmation) return;
    const key = confirmation.routes[target.url.origin];
    if (confirmation.strict_origins && !Object.hasOwn(confirmation.routes, target.url.origin)) {
      throw new RouteError('confirmed_origin_not_admitted');
    }
    const recovery = recoveryActions.has(confirmation.recovery_action);
    if ((!recovery || !key) && confirmation.generation !== this.generation) {
      throw new RouteError('confirmed_generation_changed');
    }
    if (recovery && (!this.recoveryRoutes || confirmation.recovery_generation !== this.recoveryGeneration
        || quotaOrigins.some(origin => confirmation.routes[origin] !== this.recoveryRoutes[origin]))) {
      throw new RouteError('confirmed_generation_changed');
    }
    if (route && key && route.key !== key) {
      if (confirmation.recovery_action) this.revokeRecovery('confirmed_route_changed');
      throw new RouteError('confirmed_route_changed');
    }
  }
  async connect(target, tunnel, signal, scope = 'shared', confirmation = null, client = null) {
    const value = this.scopeRecord(scope);
    const evidence = value?.transport;
    if (evidence) {
      evidence.pending++;
      if (target.url.origin !== 'https://chatgpt.com') evidence.disqualified = true;
    }
    try {
      return await this.connectUsing(target, tunnel, signal, scope, value?.readerOf || scope, confirmation, client);
    } catch (error) {
      if (evidence) evidence.disqualified = true;
      throw error;
    } finally {
      if (evidence) evidence.pending--;
    }
  }
  async connectUsing(target, tunnel, signal, scope, policyScope, confirmation, client) {
    const admission = this.automatic.get(policyScope);
    if ((admission?.parent || admission?.strictOrigins) && !Object.hasOwn(admission.origins, target.url.origin)) {
      // An auxiliary client request is outside this capability. Refuse it
      // before resolution without revoking the two independently pinned origins.
      const reason = this.rejection(scope) || 'automatic_origin_not_admitted';
      this.record(target, {key: null}, reason, scope);
      throw new RouteError(reason);
    }
    let list;
    if (confirmation?.recovery_action && this.recoveryCheck) await this.recoveryCheck;
    const generation = this.generation;
    const check = route => {
      // An unsettled resolution/dial/handshake has no fully pinned socket.
      if (confirmation && generation !== this.generation) throw new RouteError('confirmed_generation_changed');
      this.requireConfirmation(confirmation, target, route);
    };
    try {
      check();
      list = await this.routes(target.url.href);
      check(list[0]);
    }
    catch (error) {
      if (confirmation?.recovery_action && confirmation.recovery_generation === this.recoveryGeneration
          && error.kind !== 'confirmed_generation_changed') {
        this.revokeRecovery('confirmed_generation_changed');
      }
      this.deny(policyScope, 'automatic_route_unobserved');
      this.record(target, {key:null}, error instanceof RouteError ? error.kind : 'proxy_resolution_failed', scope); throw error;
    }
    let last = new RouteError('proxy_connect_failed');
    for (const route of list) {
      if (signal.aborted) throw new RouteError('client_cancelled');
      let socket;
      try {
        this.require(policyScope, target, route);
        check(route);
        socket = await connected(route, target, signal, this.timeout);
        this.require(policyScope, target, route);
        check(route);
        this.sockets.add(socket); socket.once('close', () => this.sockets.delete(socket));
        await handshake(socket, route, target, tunnel, signal, this.timeout);
        this.require(policyScope, target, route);
        check(route);
        if (confirmation) {
          this.confirmedSockets.set(socket, {target, route, scope, confirmation, client}); socket.once('close', () => this.confirmedSockets.delete(socket));
        }
        const active = this.automatic.get(policyScope);
        if (active) {
          active.sockets.add(socket); socket.once('close', () => active.sockets.delete(socket));
        }
        this.record(target, route, 'connected', scope);
        return {socket, route};
      } catch (error) {
        if (socket) socket.destroy();
        last = error instanceof RouteError ? error : new RouteError('proxy_connect_failed');
        this.record(target, route, last.kind, scope);
        if (!last.fallback || signal.aborted) throw last;
        if (generation === this.generation && route.kind !== 'DIRECT') this.bad.set(route.key, this.now() + 300000);
      }
    }
    throw last;
  }
  record(target, route, result, scope) {
    const admission = this.scopeRecord(scope);
    if (admission?.quotaConnected === false && result === 'connected') admission.quotaConnected = true;
    if (admission?.transport) {
      if (target.url.origin === 'https://chatgpt.com' && route.key === admission.origins[target.url.origin] && result === 'connected') {
        admission.transport.connected = true;
      } else {
        admission.transport.disqualified = true;
      }
    }
    this.events.push({scope, readerOf: admission?.readerOf, target: target.url.origin, route: route.key, result,
      at: new Date().toISOString(), generation: this.generation});
    if (this.events.length > 64) this.events.shift();
  }
  transportError(scope) {
    const evidence = this.scopeRecord(scope)?.transport;
    if (evidence) evidence.disqualified = true;
  }
  close() {
    for (const value of this.automatic.values()) clearTimeout(value.timer);
    this.automatic.clear();
    this.transportReaders.clear();
    for (const socket of this.sockets) socket.destroy(); this.sockets.clear();
  }
}

function authorizedScope(req, expected) {
  const header = req.headers['proxy-authorization'] || '';
  if (!header.startsWith('Basic ')) return null;
  const decoded = Buffer.from(header.slice(6), 'base64').toString();
  const separator = decoded.indexOf(':');
  const user = decoded.slice(0, separator);
  const actual = Buffer.from(decoded.slice(separator + 1));
  // Product protocol: optional generated operation UUID hex, never identity.
  if (!/^agent-monitor(?:\.(?:auto-)?[a-f0-9]{32})?$/.test(user)) return null;
  if (actual.length !== expected.length || !crypto.timingSafeEqual(actual, expected)) return null;
  return user.includes('.') ? user.split('.')[1] : 'shared';
}

function cleanHeaders(input) {
  const headers = {...input};
  for (const name of (headers.connection || '').split(',')) delete headers[name.trim().toLowerCase()];
  for (const name of ['proxy-authorization', 'proxy-authenticate', 'proxy-connection', 'connection', 'keep-alive', 'upgrade']) delete headers[name];
  for (const name of Object.keys(headers)) if (name.startsWith('x-agent-monitor-')) delete headers[name];
  return headers;
}

function confirmedRoute(req) {
  const encoded = req.headers['x-agent-monitor-confirmation'];
  if (encoded === undefined) return null;
  try {
    if (typeof encoded !== 'string' || encoded.length > 4096 || !/^[A-Za-z0-9_-]+$/.test(encoded)) throw new Error();
    const value = JSON.parse(Buffer.from(encoded, 'base64url').toString());
    if (!Number.isSafeInteger(value.generation) || value.generation < 0 || !value.routes
        || !(value.strict_origins === true ? validServiceRoutes(value.routes) : validOrigins(value.routes))) throw new Error();
    if (Object.hasOwn(value, 'strict_origins') && value.strict_origins !== true) throw new Error();
    if (Object.hasOwn(value, 'recovery_action') || Object.hasOwn(value, 'recovery_generation')) {
      if (value.strict_origins) throw new Error();
      if (!recoveryActions.has(value.recovery_action) || !Number.isSafeInteger(value.recovery_generation)
          || value.recovery_generation < 0) throw new Error();
    }
    return value;
  } catch { throw new RouteError('confirmed_route_invalid'); }
}

function createBridge(resolve, token, options) {
  const router = new Router(resolve, options);
  const expected = Buffer.from(token);
  const clients = new Set();
  const server = http.createServer(async (req, res) => {
    const scope = authorizedScope(req, expected);
    if (scope === null) { res.writeHead(407, {'Proxy-Authenticate': 'Basic realm="agent-monitor"'}); res.end(); req.resume(); return; }
    if (req.url === '/status' && req.method === 'GET') {
      res.setHeader('content-type', 'application/json');
      const events = router.events.filter(row => scope === 'shared' || row.scope === scope || row.readerOf === scope)
        .map(({scope, readerOf, ...row}) => row);
      const rejection = router.rejection(scope);
      const evidence = router.scopeRecord(scope)?.transport;
      res.end(JSON.stringify({policy: 'chromium-system', generation: router.generation,
        ...(router.recoveryGeneration === null ? {} : {recovery_generation: router.recoveryGeneration}),
        generation_age_seconds: Math.floor((router.monotonic() - router.generationStarted) / 1000),
        coverage: 'recent_connections_only', automatic_rejection: rejection,
        network_change: rejection === 'automatic_route_changed'
          ? router.automatic.get(router.transportReaders.get(scope)?.readerOf || scope)?.change : router.lastChange,
        transport_quota_only_observed: evidence && !rejection && !evidence.pending && evidence.connected && !evidence.disqualified,
        quota_connected: router.automatic.get(scope)?.quotaConnected, events})); return;
    }
    if (req.url === '/automatic-egress' && req.method === 'POST' && scope === 'shared') {
      try {
        let body = '';
        for await (const chunk of req) {
          body += chunk;
          if (body.length > 4096) throw new RouteError('automatic_admission_invalid');
        }
        const value = JSON.parse(body);
        router.admit(value.scope, value.generation, value.routes, value.seconds, value.origins, value.strict_origins);
        res.writeHead(201, {'content-type': 'application/json'}); res.end('{"admitted":true}');
      } catch {
        res.writeHead(409); res.end();
      }
      return;
    }
    if (['/automatic-renewal', '/automatic-quota-only', '/automatic-transport-reader'].includes(req.url) && req.method === 'POST') {
      req.resume();
      try {
        const child = req.url === '/automatic-transport-reader' ? router.transportReader(scope) : router.narrow(scope, req.url === '/automatic-quota-only');
        res.writeHead(201, {'content-type': 'application/json'}); res.end(JSON.stringify({scope: child}));
      } catch { res.writeHead(409); res.end(); }
      return;
    }
    if (req.url === '/automatic-renewal-ready' && req.method === 'GET') {
      const ready = await router.renewalReady(scope);
      res.writeHead(200, {'content-type': 'application/json'}); res.end(JSON.stringify({ready}));
      return;
    }
    if (req.url === '/resolve' && req.method === 'POST' && scope === 'shared') {
      try {
        let body = '';
        for await (const chunk of req) {
          body += chunk;
          if (body.length > 4096) throw new RouteError('invalid_target');
        }
        const {targets, strict_origins: strictOrigins} = JSON.parse(body);
        if (strictOrigins !== undefined && strictOrigins !== true) throw new RouteError('invalid_target');
        if (strictOrigins ? !validServiceOrigins(targets) : (!Array.isArray(targets) || targets.length !== 2
            || [...targets].sort().join(',') !== quotaOrigins.join(','))) throw new RouteError('invalid_target');
        const result = await router.resolveOrigins(strictOrigins ? targets : null);
        res.writeHead(200, {'content-type': 'application/json'}); res.end(JSON.stringify(result));
      } catch { res.writeHead(409); res.end(); }
      return;
    }
    const controller = new AbortController();
    res.on('close', () => controller.abort());
    let upstream;
    try {
      const target = destination(req.url, false);
      if (target.url.protocol !== 'http:') throw new RouteError('use_connect_for_https');
      const {socket, route} = await router.connect(target, false, controller.signal, scope, confirmedRoute(req));
      controller.signal.addEventListener('abort', () => socket.destroy(), {once: true});
      if (controller.signal.aborted) { socket.destroy(); return; }
      const headers = cleanHeaders(req.headers); headers.host = target.url.host; headers.connection = 'close';
      const agent = new http.Agent({keepAlive: false});
      agent.createConnection = () => socket;
      upstream = http.request({method: req.method, host: target.host, port: target.port,
        path: ['PROXY', 'HTTPS'].includes(route.kind) ? target.url.href : target.url.pathname + target.url.search,
        headers, agent}, response => {
        const responseHeaders = cleanHeaders(response.headers);
        responseHeaders['x-agent-monitor-route'] = route.key;
        res.writeHead(response.statusCode, responseHeaders); response.pipe(res);
      });
      upstream.on('error', () => { if (!res.headersSent) res.writeHead(502, {'x-agent-monitor-error': 'upstream_transport_failed'}); res.end(); });
      req.on('aborted', () => upstream.destroy()); req.pipe(upstream);
    } catch (error) {
      router.transportError(scope);
      if (!res.headersSent) res.writeHead(502, {'x-agent-monitor-error': error instanceof RouteError ? error.kind : 'proxy_internal_error'});
      res.end(); req.resume();
    }
  });
  server.on('connect', async (req, client, head) => {
    const scope = authorizedScope(req, expected);
    if (scope === null) { client.end('HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="agent-monitor"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'); return; }
    const controller = new AbortController();
    client.on('close', () => controller.abort()); client.on('error', () => controller.abort());
    try {
      const target = destination(req.url, true);
      // Authenticated product connectors may tunnel the hub's HTTP control
      // protocol. Resolve its actual scheme instead of applying HTTPS PAC rules.
      const scheme = req.headers['x-agent-monitor-target-scheme'];
      if (scheme && !['http', 'https'].includes(scheme)) throw new RouteError('invalid_target');
      if (scheme) target.url = new URL(`${scheme}://${req.url}/`);
      const {socket} = await router.connect(target, true, controller.signal, scope, confirmedRoute(req), client);
      controller.signal.addEventListener('abort', () => socket.destroy(), {once: true});
      if (controller.signal.aborted) { socket.destroy(); return; }
      socket.on('error', () => client.destroy()); socket.on('close', () => client.destroy());
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      if (head.length) socket.write(head);
      client.pipe(socket); socket.pipe(client);
    } catch (error) {
      router.transportError(scope);
      const kind = error instanceof RouteError ? error.kind : 'proxy_internal_error';
      client.end(`HTTP/1.1 502 Bad Gateway\r\nX-Agent-Monitor-Error: ${kind}\r\nContent-Length: 0\r\n\r\n`);
    }
  });
  server.on('connection', socket => { clients.add(socket); socket.once('close', () => clients.delete(socket)); socket.on('error', () => {}); });
  server.on('clientError', (_error, socket) => socket.destroy());
  return {server, router, close() { router.close(); for (const socket of clients) socket.destroy(); server.close(); }};
}

module.exports = {RouteError, candidates, destination, Router, createBridge};
