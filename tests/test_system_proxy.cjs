'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const tls = require('node:tls');
const https = require('node:https');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const {once} = require('node:events');
const {createBridge, candidates} = require('../proxy_runtime/bridge.cjs');

const token = 'synthetic-bridge-capability-12345';
const authorization = 'Basic ' + Buffer.from('agent-monitor:' + token).toString('base64');
async function listen(server, port = 0) { server.listen(port, '127.0.0.1'); await once(server, 'listening'); return server.address().port; }
function dispose(t, server) { t.after(() => { server.closeAllConnections?.(); server.close(); }); }
async function bridge(t, resolver, options) {
  const value = createBridge(resolver, token, options);
  const port = await listen(value.server);
  t.after(() => value.close());
  return {...value, port};
}
function get(port, url, auth = authorization) {
  return new Promise((resolve, reject) => {
    const request = http.get({host: '127.0.0.1', port, path: url, headers: {'proxy-authorization': auth}}, response => {
      let body = ''; response.on('data', chunk => body += chunk);
      response.on('end', () => resolve({status: response.statusCode, headers: response.headers, body}));
    });
    request.on('error', reject); request.setTimeout(3000, () => request.destroy(new Error('test timeout')));
  });
}
async function tunnel(port, target, scheme, confirmation, auth = authorization) {
  const socket = net.connect(port, '127.0.0.1');
  await once(socket, 'connect');
  socket.write(`CONNECT ${target} HTTP/1.1\r\nHost: ${target}\r\nProxy-Authorization: ${auth}\r\n${scheme ? `X-Agent-Monitor-Target-Scheme: ${scheme}\r\n` : ''}${confirmation ? `X-Agent-Monitor-Confirmation: ${Buffer.from(JSON.stringify(confirmation)).toString('base64url')}\r\n` : ''}\r\n`);
  const [data] = await once(socket, 'data');
  return {socket, response: data.toString()};
}

test('empty/malformed/unsupported results never become DIRECT', async t => {
  for (const value of ['', ' ', 'OTHER host:80', 'PROXY user:password@host:80']) assert.throws(() => candidates(value));
  assert.deepEqual(candidates('DIRECT'), [{kind: 'DIRECT', key: 'DIRECT'}]);
  const source = http.createServer((_req, res) => res.end('should-not-arrive'));
  const sourcePort = await listen(source); dispose(t, source);
  let seen = 0; source.on('request', () => seen++);
  const proxy = await bridge(t, async () => '');
  const response = await get(proxy.port, `http://127.0.0.1:${sourcePort}/`);
  assert.equal(response.status, 502); assert.equal(seen, 0);
  assert.equal(response.headers['x-agent-monitor-error'], 'proxy_resolution_failed');
});

test('statistics clients can distinguish a bridge connect timeout from a Hub HTTP error', async t => {
  let requests = 0;
  const hub = http.createServer((_req, res) => {
    requests++;
    res.writeHead(502, {'x-agent-monitor-error': 'proxy_connect_timeout'});
    res.end();
  });
  const hubPort = await listen(hub); dispose(t, hub);
  const proxy = await bridge(t, async () => 'DIRECT', {timeout: 100});
  const url = `http://127.0.0.1:${hubPort}/api/overview?sync=0`;

  // Leave only the outbound connection pending. The bridge's own timer and
  // both HTTP handlers run normally, without depending on a blackholed IP.
  const connect = net.connect;
  const stalled = t.mock.method(net, 'connect', function (...args) {
    if (args[0]?.port === hubPort) return new net.Socket();
    return connect.apply(this, args);
  });
  const timeout = await get(proxy.port, url);
  assert.equal(timeout.status, 502);
  assert.equal(timeout.headers['x-agent-monitor-error'], 'proxy_connect_timeout');
  assert.equal(requests, 0);

  stalled.mock.restore();
  const response = await get(proxy.port, url);
  assert.equal(requests, 1);
  assert.equal(response.status, 502);
  assert.equal(response.headers['x-agent-monitor-error'], undefined);
});

test('confirmed routes reject same-generation changes and never fall back to an unconfirmed proxy', async t => {
  const unused = net.createServer(); const dead = await listen(unused); await new Promise(resolve => unused.close(resolve));
  let reached = 0;
  const upstream = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(upstream); dispose(t, upstream);
  const first = `PROXY 127.0.0.1:${dead}`, second = `PROXY 127.0.0.1:${port}`;
  let resolution = `${first}; ${second}`;
  const proxy = await bridge(t, async () => resolution);
  const confirmation = {generation: 0, routes: {'https://chatgpt.com': first, 'https://auth.openai.com': first}};
  const refused = await tunnel(proxy.port, 'chatgpt.com:443', undefined, confirmation);
  assert.match(refused.response, /^HTTP\/1.1 502/); refused.socket.destroy(); assert.equal(reached, 0);
  resolution = second;
  const changed = await tunnel(proxy.port, 'chatgpt.com:443', undefined, confirmation);
  assert.match(changed.response, /confirmed_route_changed/); changed.socket.destroy(); assert.equal(reached, 0);
  const ordinary = await tunnel(proxy.port, 'chatgpt.com:443');
  assert.match(ordinary.response, /^HTTP\/1.1 200/); ordinary.socket.destroy(); assert.equal(reached, 1);
});

test('confirmed generation applies to dynamic auth origins without a 120-second expiry', async t => {
  let reached = 0, now = 1000;
  const upstream = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(upstream); dispose(t, upstream);
  const key = `PROXY 127.0.0.1:${port}`;
  const proxy = await bridge(t, async () => key, {now: () => now});
  const confirmation = {generation: 0, routes: {'https://chatgpt.com': key, 'https://auth.openai.com': key}};
  now += 600000;
  const dynamic = await tunnel(proxy.port, 'login.openai.com:443', undefined, confirmation);
  assert.match(dynamic.response, /^HTTP\/1.1 200/); dynamic.socket.destroy();
  proxy.router.invalidate();
  const changed = await tunnel(proxy.port, 'login.openai.com:443', undefined, confirmation);
  assert.match(changed.response, /confirmed_generation_changed/); changed.socket.destroy(); assert.equal(reached, 1);
});

test('strict service confirmation rejects unlisted origins, ports and route fallback before dialing', async t => {
  let reached = 0, resolutions = 0;
  const upstream = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(upstream); dispose(t, upstream);
  let key = `PROXY 127.0.0.1:${port}`;
  const proxy = await bridge(t, async () => { resolutions++; return key; });
  const origins = ['https://service.example', 'https://login.service.example'];
  const confirmed = await proxy.router.resolveOrigins(origins);
  assert.equal(confirmed.strict_origins, true);
  assert.deepEqual(Object.keys(confirmed.routes).sort(), [...origins].sort());
  assert.equal(reached, 0);
  for (const target of ['service.example:443', 'login.service.example:443']) {
    const result = await tunnel(proxy.port, target, undefined, confirmed);
    assert.match(result.response, /^HTTP\/1.1 200/); result.socket.destroy();
  }
  const before = resolutions;
  for (const target of ['other.example:443', 'service.example:8443', '127.0.0.1:443']) {
    const result = await tunnel(proxy.port, target, undefined, confirmed);
    assert.match(result.response, /confirmed_origin_not_admitted/); result.socket.destroy();
  }
  assert.equal(resolutions, before, 'out-of-scope targets must be refused before resolution');
  key = `PROXY 127.0.0.1:1; PROXY 127.0.0.1:${port}`;
  const changed = await tunnel(proxy.port, 'service.example:443', undefined, confirmed);
  assert.match(changed.response, /confirmed_route_changed/); changed.socket.destroy();
  assert.equal(reached, 2, 'another candidate must not silently replace the confirmed route');
  for (const origin of ['http://service.example', 'https://127.0.0.1', 'https://service.example:443',
                        'https://service.example/path', 'https://name.local', 'https://name.localhost']) {
    await assert.rejects(proxy.router.resolveOrigins([origin]), /invalid_target/);
  }
});

test('automatic service admission pins each origin and cannot acquire Codex renewal permissions', async t => {
  let reached = 0;
  const upstream = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(upstream); dispose(t, upstream);
  const key = `PROXY 127.0.0.1:${port}`;
  let resolved = key;
  const proxy = await bridge(t, async () => resolved);
  const scope = 'auto-' + 'c'.repeat(32);
  const auth = 'Basic ' + Buffer.from(`agent-monitor.${scope}:${token}`).toString('base64');
  proxy.router.admit(scope, 0, [key], 120, {'https://service.example': key}, true);
  const allowed = await tunnel(proxy.port, 'service.example:443', undefined, undefined, auth);
  assert.match(allowed.response, /^HTTP\/1.1 200/); allowed.socket.destroy();
  const refused = await tunnel(proxy.port, 'other.example:443', undefined, undefined, auth);
  assert.match(refused.response, /automatic_origin_not_admitted/); refused.socket.destroy();
  assert.throws(() => proxy.router.narrow(scope), /automatic_admission_invalid/);
  assert.throws(() => proxy.router.transportReader(scope), /automatic_admission_invalid/);
  assert.throws(() => proxy.router.admit('auto-' + 'd'.repeat(32), 0, ['DIRECT'], 120,
    {'https://service.example': 'DIRECT'}, true), /automatic_admission_invalid/);
  resolved = 'PROXY 127.0.0.1:1';
  const changed = await tunnel(proxy.port, 'service.example:443', undefined, undefined, auth);
  assert.match(changed.response, /automatic_route_unobserved/); changed.socket.destroy();
  assert.equal(reached, 1);
});

test('recovery keeps only the confirmed path across a debug notification', async t => {
  let reached = 0;
  const peer = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(peer); dispose(t, peer);
  const first = `PROXY 127.0.0.1:${port}`;
  let route = first;
  const proxy = await bridge(t, async () => route, {recoveryDebug: true});
  await proxy.router.resolveOrigins();
  const pinned = {generation: 0, recovery_generation: 0, recovery_action: 'quota-login-recovery',
    routes: {'https://auth.openai.com': first, 'https://chatgpt.com': first}};
  proxy.router.invalidate(true);
  const allowed = await tunnel(proxy.port, 'auth.openai.com:443', undefined, pinned);
  assert.match(allowed.response, /^HTTP\/1.1 200/);
  const dynamic = await tunnel(proxy.port, 'login.openai.com:443', undefined, pinned);
  assert.match(dynamic.response, /confirmed_generation_changed/);
  const closed = once(allowed.socket, 'close');
  route = 'PROXY 127.0.0.1:1';
  const changed = await tunnel(proxy.port, 'auth.openai.com:443', undefined, pinned);
  assert.match(changed.response, /confirmed_route_changed/);
  const rejected = await tunnel(proxy.port, 'auth.openai.com:443', undefined, {...pinned, recovery_action: 'batch-start'});
  assert.match(rejected.response, /confirmed_route_invalid/);
  proxy.router.invalidate(); await closed;
  const stale = await tunnel(proxy.port, 'auth.openai.com:443', undefined, pinned);
  assert.match(stale.response, /confirmed_generation_changed/);
  assert.equal(reached, 1);
});

test('dynamic auth connections require a live recovery receipt in the same global generation', async t => {
  let reached = 0;
  const peer = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(peer); dispose(t, peer);
  const key = `PROXY 127.0.0.1:${port}`;
  let authRoute = key;
  const proxy = await bridge(t, async url => new URL(url).origin === 'https://auth.openai.com'
    ? authRoute : key, {recoveryDebug: true});
  const receipt = {...await proxy.router.resolveOrigins(), recovery_action: 'quota-auth-recovery'};
  const before = await tunnel(proxy.port, 'login.openai.com:443', undefined, receipt);
  assert.match(before.response, /^HTTP\/1.1 200/); before.socket.destroy();
  authRoute = 'PROXY 127.0.0.1:1';
  const updated = await proxy.router.resolveOrigins();
  assert.equal(updated.generation, receipt.generation);
  assert.notEqual(updated.recovery_generation, receipt.recovery_generation);
  const after = await tunnel(proxy.port, 'login.openai.com:443', undefined, receipt);
  assert.match(after.response, /confirmed_generation_changed/); after.socket.destroy();
  assert.equal(reached, 1);
});

test('confirmed CONNECT rejects generation changes during resolution and handshake before application bytes', async t => {
  let finishHandshake, started;
  const pending = new Promise(resolve => { started = resolve; });
  let reached = 0, bytes = 0;
  const upstream = net.createServer(socket => {
    reached++;
    socket.once('data', () => {
      socket.on('data', data => { bytes += data.length; });
      finishHandshake = () => socket.write('HTTP/1.1 200 OK\r\n\r\n'); started();
    });
  });
  const port = await listen(upstream); dispose(t, upstream);
  const key = `PROXY 127.0.0.1:${port}`;
  let changeDuringResolve = true;
  const proxy = await bridge(t, async () => { if (changeDuringResolve) proxy.router.invalidate(); return key; });
  const confirmation = {generation: 0, routes: {'https://chatgpt.com': key, 'https://auth.openai.com': key}};
  const denied = await tunnel(proxy.port, 'chatgpt.com:443', undefined, confirmation);
  assert.match(denied.response, /confirmed_generation_changed/); denied.socket.destroy(); assert.equal(reached, 0);
  changeDuringResolve = false; confirmation.generation = proxy.router.generation;
  const client = net.connect(proxy.port, '127.0.0.1'); t.after(() => client.destroy());
  await once(client, 'connect');
  const encoded = Buffer.from(JSON.stringify(confirmation)).toString('base64url');
  client.write(`CONNECT chatgpt.com:443 HTTP/1.1\r\nHost: chatgpt.com\r\nProxy-Authorization: ${authorization}\r\nX-Agent-Monitor-Confirmation: ${encoded}\r\n\r\nSECRET`);
  const response = once(client, 'data');
  await pending; proxy.router.invalidate(); finishHandshake();
  assert.match((await response)[0].toString(), /confirmed_generation_changed/); assert.equal(bytes, 0);
});

test('debug reload holds live bytes and revokes the receipt when the other pinned origin changes', async t => {
  const bytes = [];
  const peer = net.createServer(socket => socket.once('data', () => {
    socket.write('HTTP/1.1 200 OK\r\n\r\n');
    socket.on('data', chunk => bytes.push(chunk));
  }));
  const port = await listen(peer); dispose(t, peer);
  const selected = `PROXY 127.0.0.1:${port}`, alternate = 'PROXY 127.0.0.1:1';
  const proxy = await bridge(t, async url => url.startsWith('https://auth.openai.com')
    ? `${alternate}; ${selected}` : selected, {recoveryDebug: true});
  // The failed first candidate is demoted at preview time. Invalidation
  // clears the bad-proxy cache even when the OS published only a log flag.
  proxy.router.bad.set(alternate, Date.now() + 60000);
  const snapshot = await proxy.router.resolveOrigins();
  assert.deepEqual(Object.values(snapshot.routes), [selected, selected]);
  const pinned = {...snapshot, recovery_action: 'quota-auth-recovery'};
  const open = await tunnel(proxy.port, 'chatgpt.com:443', undefined, pinned);
  assert.match(open.response, /^HTTP\/1.1 200/);
  open.socket.on('error', error => assert.equal(error.code, 'ECONNRESET'));
  const closed = new Promise(resolve => open.socket.once('close', resolve));
  let finish;
  proxy.router.invalidate(true, new Promise(resolve => { finish = resolve; }));
  open.socket.write('private');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(bytes.length, 0);
  finish(); await closed;
  assert.equal(bytes.length, 0);
  assert.notEqual(proxy.router.recoveryGeneration, pinned.recovery_generation);
});

test('drain in either direction cannot resume an established recovery during revalidation', async t => {
  let peerSocket;
  const upstream = [], downstream = [];
  const peer = net.createServer(socket => socket.once('data', () => {
    peerSocket = socket; socket.on('data', data => upstream.push(data.toString()));
    socket.write('HTTP/1.1 200 OK\r\n\r\n');
  }));
  const port = await listen(peer); dispose(t, peer);
  const proxy = await bridge(t, async () => `PROXY 127.0.0.1:${port}`, {recoveryDebug: true});
  const confirmed = {...await proxy.router.resolveOrigins(), recovery_action: 'quota-login-recovery'};
  const open = await tunnel(proxy.port, 'chatgpt.com:443', undefined, confirmed);
  assert.match(open.response, /^HTTP\/1.1 200/);
  open.socket.on('data', data => downstream.push(data.toString()));
  const [[remote, {client}]] = proxy.router.confirmedSockets;
  const blocked = [remote, client].map(s => new Promise(resolve => {
    const write = s.write;
    s.write = function(...args) {
      this.write = write; write.apply(this, args); resolve();
      return false; // Force a real pipe's backpressure/drain path.
    };
  }));
  open.socket.write('A'); peerSocket.write('B'); await Promise.all(blocked);
  let release;
  proxy.router.invalidate(true, new Promise(resolve => { release = resolve; }));
  open.socket.write('C'); peerSocket.write('D');
  remote.emit('drain'); client.emit('drain');
  await new Promise(resolve => setTimeout(resolve, 30));
  assert.equal(upstream.join(''), 'A'); assert.equal(downstream.join(''), 'B');
  const received = Promise.all([once(peerSocket, 'data'), once(open.socket, 'data')]);
  release(); await received;
  assert.equal(upstream.join(''), 'AC'); assert.equal(downstream.join(''), 'BD');
  open.socket.destroy();
});

test('configuration age measures the current generation without resolving a target', async t => {
  let elapsed = 100;
  const proxy = await bridge(t, async () => { throw Error('unexpected resolution'); }, {monotonic: () => elapsed});
  const status = async () => JSON.parse((await get(proxy.port, '/status')).body);
  assert.equal((await status()).generation_age_seconds, 0);
  elapsed += 600050;
  assert.equal((await status()).generation_age_seconds, 600);
  proxy.router.invalidate();
  assert.equal((await status()).generation_age_seconds, 0);
  assert.equal((await status()).generation, 1);
});

test('confirmed active tunnels close on generation changes; malformed constraints fail closed', async t => {
  let reached = 0;
  const upstream = net.createServer(socket => {
    reached++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
  });
  const port = await listen(upstream); dispose(t, upstream);
  const key = `PROXY 127.0.0.1:${port}`;
  const proxy = await bridge(t, async () => key);
  const malformed = await tunnel(proxy.port, 'chatgpt.com:443', undefined, {generation: 0, routes: {}});
  assert.match(malformed.response, /confirmed_route_invalid/); malformed.socket.destroy(); assert.equal(reached, 0);
  const confirmation = {generation: 0, routes: {'https://chatgpt.com': key, 'https://auth.openai.com': key}};
  const result = await tunnel(proxy.port, 'chatgpt.com:443', undefined, confirmation);
  assert.match(result.response, /^HTTP\/1.1 200/);
  const closed = once(result.socket, 'close'); proxy.router.invalidate(); await closed;
  const {events} = JSON.parse((await get(proxy.port, '/status')).body);
  assert.deepEqual(events.map(row => [row.target, row.result, row.generation]), [
    ['https://chatgpt.com', 'connected', 0],
    ['https://chatgpt.com', 'confirmed_generation_changed', 1],
  ]);
  proxy.router.invalidate();
  assert.equal(JSON.parse((await get(proxy.port, '/status')).body).events.length, 2);
  assert.equal(reached, 1);
});

test('DIRECT forwards HTTP bytes without local proxy credentials', async t => {
  let headers;
  const source = http.createServer((req, res) => { headers = req.headers; res.end(req.url); });
  const port = await listen(source); dispose(t, source);
  const urls = [];
  const proxy = await bridge(t, async url => { urls.push(url); return 'DIRECT'; });
  const response = await get(proxy.port, `http://127.0.0.1:${port}/a?b=1`);
  assert.equal(response.status, 200); assert.equal(response.body, '/a?b=1');
  assert.equal(headers['proxy-authorization'], undefined);
  assert.equal(urls[0], `http://127.0.0.1:${port}/a?b=1`);
  assert.equal((await get(proxy.port, `http://127.0.0.1:${port}/`, 'invalid')).status, 407);
});

test('HTTP and CONNECT challenge unauthenticated clients before resolving routes', async t => {
  let resolved = 0;
  const proxy = await bridge(t, async () => { resolved++; return 'DIRECT'; });
  const response = await get(proxy.port, 'http://example.invalid/', 'invalid');
  assert.equal(response.status, 407);
  assert.equal(response.headers['proxy-authenticate'], 'Basic realm="agent-monitor"');
  const socket = net.connect(proxy.port, '127.0.0.1');
  t.after(() => socket.destroy());
  await once(socket, 'connect');
  socket.write('CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n');
  const [data] = await once(socket, 'data');
  assert.match(data.toString(), /^HTTP\/1.1 407 /);
  assert.match(data.toString(), /\r\nProxy-Authenticate: Basic realm="agent-monitor"\r\n/i);
  assert.match(data.toString(), /\r\nConnection: close\r\n/i);
  assert.equal(resolved, 0);
});

test('operation diagnostics exclude other operations and URL secrets', async t => {
  const source = http.createServer((_req, res) => res.end('ok'));
  const port = await listen(source); dispose(t, source);
  const proxy = await bridge(t, async () => 'DIRECT');
  const auth = scope => 'Basic ' + Buffer.from(`agent-monitor.${scope}:${token}`).toString('base64');
  const first = 'a'.repeat(32), second = 'b'.repeat(32);
  await get(proxy.port, `http://127.0.0.1:${port}/private?token=SECRET`, auth(first));
  await get(proxy.port, `http://127.0.0.1:${port}/other`, auth(second));
  const report = JSON.parse((await get(proxy.port, '/status', auth(first))).body);
  assert.equal(report.events.length, 1);
  assert.equal(report.coverage, 'recent_connections_only');
  assert.equal(report.events[0].target, `http://127.0.0.1:${port}`);
  assert.ok(!JSON.stringify(report).includes('SECRET'));
  assert.equal((await get(proxy.port, '/status', auth('x'.repeat(32)))).status, 407);
});

test('SOCKS4 uses local IPv4, SOCKS5 preserves literal IPv6', async t => {
  for (const kind of ['SOCKS4', 'SOCKS5']) {
    const socks = net.createServer(socket => {
      let phase = 0;
      socket.on('data', data => {
        if (kind === 'SOCKS4') {
          assert.deepEqual([...data.subarray(0, 9)], [4, 1, 1, 187, 127, 0, 0, 1, 0]);
          socket.write(Buffer.from([0, 90, 0, 0, 0, 0, 0, 0]));
        } else if (phase++ === 0) socket.write(Buffer.from([5, 0]));
        else {
          assert.equal(data[3], 4);
          assert.deepEqual([...data.subarray(4, 20)], [...Array(15).fill(0), 1]);
          socket.write(Buffer.from([5, 0, 0, 1, 127, 0, 0, 1, 0, 80]));
        }
      });
    });
    const port = await listen(socks); dispose(t, socks);
    const proxy = await bridge(t, async () => `${kind} 127.0.0.1:${port}`);
    const result = await tunnel(proxy.port, kind === 'SOCKS4' ? '127.0.0.1:443' : '[::1]:443');
    assert.match(result.response, /200/); result.socket.destroy();
  }
});

test('ordered fallback, bad-proxy demotion, same-list generation change and expiry', async t => {
  const unused = net.createServer(); const first = await listen(unused); await new Promise(resolve => unused.close(resolve));
  const received = [];
  const secondServer = http.createServer((req, res) => { received.push(['second', req.url, req.headers]); res.end('second'); });
  const second = await listen(secondServer); dispose(t, secondServer);
  let now = 1000;
  const proxy = await bridge(t, async () => `PROXY 127.0.0.1:${first}; PROXY 127.0.0.1:${second}`, {now: () => now});
  assert.equal((await get(proxy.port, 'http://unresolvable.invalid/first')).body, 'second');
  const firstServer = http.createServer((req, res) => { received.push(['first', req.url, req.headers]); res.end('first'); });
  await listen(firstServer, first); dispose(t, firstServer);
  assert.equal((await get(proxy.port, 'http://unresolvable.invalid/second')).body, 'second');
  proxy.router.invalidate();
  assert.equal((await get(proxy.port, 'http://unresolvable.invalid/third')).body, 'first');
  proxy.router.bad.set(`PROXY 127.0.0.1:${first}`, now + 300000);
  now += 300001;
  assert.equal((await get(proxy.port, 'http://unresolvable.invalid/fourth')).body, 'first');
  assert.equal(received[0][1], 'http://unresolvable.invalid/first');
  assert.ok(received.every(row => row[2]['proxy-authorization'] === undefined));
});

test('CONNECT authentication or refusal does not try another proxy or DIRECT', async t => {
  for (const code of [403, 407]) {
    let next = 0;
    let credentials;
    const rejecting = http.createServer();
    rejecting.on('connect', (req, socket) => { credentials = req.headers['proxy-authorization']; socket.end(`HTTP/1.1 ${code} Rejected\r\nContent-Length: 0\r\n\r\n`); });
    const first = await listen(rejecting); dispose(t, rejecting);
    const other = http.createServer(); other.on('connect', (_req, socket) => { next++; socket.destroy(); });
    const second = await listen(other); dispose(t, other);
    const proxy = await bridge(t, async () => `PROXY 127.0.0.1:${first}; PROXY 127.0.0.1:${second}; DIRECT`);
    const result = await tunnel(proxy.port, 'example.invalid:443');
    result.socket.destroy();
    assert.match(result.response, /502/); assert.equal(next, 0); assert.equal(credentials, undefined);
    assert.match(result.response, code === 407 ? /proxy_auth_required/ : /proxy_tunnel_refused/);
  }
});

test('CONNECT passes opaque bytes and an existing tunnel survives invalidation', async t => {
  const source = net.createServer(socket => socket.pipe(socket));
  const port = await listen(source); dispose(t, source);
  const urls = [];
  const proxy = await bridge(t, async url => { urls.push(url); return 'DIRECT'; });
  const result = await tunnel(proxy.port, `127.0.0.1:${port}`);
  t.after(() => result.socket.destroy());
  assert.match(result.response, /200 Connection Established/);
  proxy.router.invalidate();
  const payload = Buffer.from([0x16, 0x03, 0x01, 0, 0, 255, 12]);
  result.socket.write(payload);
  assert.deepEqual((await once(result.socket, 'data'))[0], payload);
  assert.equal(urls[0], `https://127.0.0.1:${port}/`);
});

test('connector control tunnels resolve their actual HTTP or HTTPS scheme', async t => {
  const urls = [];
  const proxy = await bridge(t, async url => { urls.push(url); throw new Error('fixture resolution stops before dial'); });
  for (const scheme of ['http', 'https']) {
    const result = await tunnel(proxy.port, 'hub.invalid:443', scheme);
    assert.match(result.response, /502/); result.socket.destroy();
  }
  assert.deepEqual(urls, ['http://hub.invalid:443/', 'https://hub.invalid/']);
});

test('SOCKS5 sends the unresolved destination to the proxy', async t => {
  let name;
  const socks = net.createServer(socket => {
    let phase = 0;
    socket.on('data', data => {
      if (phase === 0) { assert.deepEqual([...data], [5, 1, 0]); phase++; socket.write(Buffer.from([5, 0])); }
      else if (phase === 1) {
        assert.equal(data[3], 3); name = data.subarray(5, 5 + data[4]).toString(); phase++;
        socket.write(Buffer.from([5, 0, 0, 1, 127, 0, 0, 1, 0, 80]));
      } else socket.write(data);
    });
  });
  const port = await listen(socks); dispose(t, socks);
  const proxy = await bridge(t, async () => `SOCKS5 127.0.0.1:${port}`);
  const result = await tunnel(proxy.port, 'never-resolve-locally.invalid:443');
  assert.match(result.response, /200/); assert.equal(name, 'never-resolve-locally.invalid');
  result.socket.write('opaque');
  assert.equal((await once(result.socket, 'data'))[0].toString(), 'opaque'); result.socket.destroy();
});

test('SOCKS target unreachable stops, and bridge shutdown closes active clients', async t => {
  let later = 0;
  const socks = net.createServer(socket => {
    let phase = 0;
    socket.on('data', () => socket.write(Buffer.from(phase++ === 0 ? [5, 0] : [5, 4, 0, 1])));
  });
  const port = await listen(socks); dispose(t, socks);
  const other = http.createServer(); other.on('connect', (_req, socket) => { later++; socket.destroy(); });
  const second = await listen(other); dispose(t, other);
  const proxy = await bridge(t, async () => `SOCKS5 127.0.0.1:${port}; PROXY 127.0.0.1:${second}`);
  const result = await tunnel(proxy.port, 'example.invalid:443'); result.socket.destroy();
  assert.match(result.response, /socks_target_unreachable/); assert.equal(later, 0);
  const client = net.connect(proxy.port, '127.0.0.1'); await once(client, 'connect');
  client.on('error', () => {});
  const closed = new Promise(resolve => client.once('close', resolve)); proxy.close(); await closed;
});

test('HTTPS proxy verifies its certificate and can fall over before sending HTTP', async t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-monitor-proxy-cert-'));
  t.after(() => fs.rmSync(directory, {recursive: true, force: true}));
  const key = path.join(directory, 'key.pem'), certificate = path.join(directory, 'cert.pem');
  execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-out', certificate,
    '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost'], {stdio: 'ignore', timeout: 10000});
  let secureRequests = 0;
  const secure = https.createServer({key: fs.readFileSync(key), cert: fs.readFileSync(certificate)}, (_req, res) => {
    secureRequests++; res.end('secure-proxy');
  });
  const first = await listen(secure); dispose(t, secure);
  const fallback = http.createServer((_req, res) => res.end('fallback'));
  const second = await listen(fallback); dispose(t, fallback);
  const proxy = await bridge(t, async () => `HTTPS 127.0.0.1:${first}; PROXY 127.0.0.1:${second}`);
  assert.equal((await get(proxy.port, 'http://example.invalid/certificate-rejected')).body, 'fallback');
  assert.equal(secureRequests, 0);
  assert.equal(proxy.router.events[0].result, 'proxy_tls_failed');
  const original = tls.getCACertificates('default');
  t.after(() => tls.setDefaultCACertificates(original));
  tls.setDefaultCACertificates([...original, fs.readFileSync(certificate)]);
  proxy.router.invalidate();
  assert.equal((await get(proxy.port, 'http://example.invalid/certificate-trusted')).body, 'secure-proxy');
  assert.equal(secureRequests, 1);
});

const automaticAuth = scope => 'Basic ' + Buffer.from(`agent-monitor.${scope}:${token}`).toString('base64');
async function admit(proxy, scope, routes = ['DIRECT'], seconds = 60, generation = proxy.router.generation) {
  return new Promise((resolve, reject) => {
    const req = http.request({host: '127.0.0.1', port: proxy.port, path: '/automatic-egress', method: 'POST',
      headers: {'proxy-authorization': authorization, 'content-type': 'application/json'}}, response => {
      response.resume(); response.on('end', () => resolve(response.statusCode));
    });
    req.on('error', reject); req.end(JSON.stringify({scope, routes, seconds, generation}));
  });
}

test('automatic scopes fail closed without admission, on expiry and generation changes; manual traffic continues', async t => {
  let received = 0, now = 1000;
  const source = http.createServer((_req, res) => { received++; res.end('business'); });
  const port = await listen(source); dispose(t, source);
  const proxy = await bridge(t, async () => 'DIRECT', {now: () => now});
  const url = `http://127.0.0.1:${port}/`;
  const scope = 'auto-' + 'a'.repeat(32), auth = automaticAuth(scope);
  assert.equal((await get(proxy.port, url, auth)).status, 502); assert.equal(received, 0);
  assert.equal(await admit(proxy, scope), 201);
  assert.equal((await get(proxy.port, url, auth)).status, 200); assert.equal(received, 1);
  now += 60001;
  assert.equal((await get(proxy.port, url, auth)).status, 502); assert.equal(received, 1);
  const next = 'auto-' + 'b'.repeat(32);
  assert.equal(await admit(proxy, next), 201);
  proxy.router.invalidate(false, Promise.resolve(), 'dns');
  proxy.router.invalidate(false, Promise.resolve(), 'private-setting');
  assert.equal((await get(proxy.port, url, automaticAuth(next))).status, 502); assert.equal(received, 1);
  const status = JSON.parse((await get(proxy.port, '/status', automaticAuth(next))).body);
  assert.equal(status.automatic_rejection, 'automatic_route_changed');
  assert.equal(status.network_change, 'dns');
  assert.equal(JSON.parse((await get(proxy.port, '/status')).body).network_change, 'unknown');
  assert.equal((await get(proxy.port, url)).status, 200); assert.equal(received, 2);
  assert.equal(await admit(proxy, 'auto-' + 'c'.repeat(32), ['DIRECT'], 60, 0), 409);
});

test('renewal scopes pin each origin, reject fallback and expire with the original quota batch', async t => {
  const counts = [0, 0], keys = [];
  for (let i = 0; i < 2; i++) {
    const upstream = net.createServer(socket => {
      counts[i]++; socket.once('data', () => socket.write('HTTP/1.1 200 OK\r\n\r\n'));
    });
    keys.push('PROXY 127.0.0.1:' + await listen(upstream)); dispose(t, upstream);
  }
  let now = 1000;
  const origins = {'https://chatgpt.com': keys[0], 'https://auth.openai.com': keys[1]};
  const current = {...origins};
  const resolved = [];
  const proxy = await bridge(t, async url => {
    const origin = new URL(url).origin;
    resolved.push(origin);
    return current[origin] || keys[0];
  }, {now: () => now});
  const parent = 'auto-' + 'a'.repeat(32);
  proxy.router.admit(parent, 0, keys, 60, origins);
  now += 50000;
  const child = proxy.router.narrow(parent), auth = automaticAuth(child);
  assert.equal(proxy.router.narrow(parent), child);
  assert.deepEqual(JSON.parse((await get(proxy.port, '/automatic-renewal-ready', auth)).body), {ready: true});
  const extra = 'attachment.example.test';
  const denied = await tunnel(proxy.port, extra + ':443', undefined, undefined, auth);
  assert.match(denied.response, /^HTTP\/1.1 502/);
  denied.socket.destroy();
  const status = JSON.parse((await get(proxy.port, '/status', auth)).body);
  assert.equal(status.automatic_rejection, null);
  assert.equal(status.events.at(-1).target, 'https://' + extra);
  assert.equal(status.events.at(-1).result, 'automatic_origin_not_admitted');
  assert.equal(resolved.includes('https://' + extra), false);
  assert.deepEqual(counts, [0, 0]);
  for (const origin of Object.keys(origins)) {
    const connected = await tunnel(proxy.port, new URL(origin).host + ':443', undefined, undefined, auth);
    assert.match(connected.response, /^HTTP\/1.1 200/); connected.socket.destroy();
  }
  assert.deepEqual(counts, [1, 1]);
  current['https://auth.openai.com'] = keys[0]; // Same allowed set and generation, wrong origin.
  const refused = await tunnel(proxy.port, 'auth.openai.com:443', undefined, undefined, auth);
  assert.match(refused.response, /automatic_route_unobserved/); refused.socket.destroy();
  assert.deepEqual(counts, [1, 1]);
  assert.deepEqual(JSON.parse((await get(proxy.port, '/automatic-renewal-ready', auth)).body), {ready: false});
  const ordinary = await tunnel(proxy.port, 'auth.openai.com:443', undefined, undefined, automaticAuth(parent));
  assert.match(ordinary.response, /^HTTP\/1.1 200/); ordinary.socket.destroy();
  assert.deepEqual(counts, [2, 1]);

  const next = 'auto-' + 'b'.repeat(32);
  proxy.router.admit(next, 0, keys, 60, origins);
  const oneOrigin = proxy.router.narrow(next, true);
  const quotaOnlyAuth = automaticAuth(oneOrigin);
  assert.notEqual(oneOrigin, proxy.router.narrow(next));
  for (const target of ['auth.openai.com:443', 'other.example:443']) {
    const denied = await tunnel(proxy.port, target, undefined, undefined, quotaOnlyAuth);
    assert.match(denied.response, /automatic_origin_not_admitted/);
    denied.socket.destroy();
  }
  assert.deepEqual(counts, [2, 1]);
  const unchecked = proxy.router.narrow(next);
  assert.equal(await proxy.router.renewalReady(unchecked), false); // Local resolution detects the swap before any CONNECT.
  assert.deepEqual(counts, [2, 1]);
  current['https://auth.openai.com'] = keys[1];
  const last = 'auto-' + 'c'.repeat(32);
  proxy.router.admit(last, 0, keys, 60, origins);
  now += 59000;
  const expiring = proxy.router.narrow(last);
  assert.equal(await proxy.router.renewalReady(expiring), true);
  now += 1001;
  assert.equal(await proxy.router.renewalReady(expiring), false);
  assert.throws(() => proxy.router.narrow(last));
  const failed = net.createServer();
  const failedKey = 'PROXY 127.0.0.1:' + await listen(failed);
  await new Promise(resolve => failed.close(resolve));
  const fallback = 'auto-' + 'e'.repeat(32);
  proxy.router.admit(fallback, 0, [keys[0], failedKey], 60, {...origins, 'https://auth.openai.com': failedKey});
  const fallbackScope = proxy.router.narrow(fallback);
  current['https://auth.openai.com'] = failedKey + '; ' + keys[0];
  assert.equal(await proxy.router.renewalReady(fallbackScope), true);
  const blocked = await tunnel(proxy.port, 'auth.openai.com:443', undefined, undefined, automaticAuth(fallbackScope));
  assert.match(blocked.response, /automatic_route_unobserved/); blocked.socket.destroy();
  assert.deepEqual(counts, [2, 1]);

  const changed = 'auto-' + 'f'.repeat(32);
  current['https://auth.openai.com'] = keys[1];
  proxy.router.admit(changed, 0, keys, 60, origins);
  const isolated = automaticAuth(proxy.router.narrow(changed, true));
  assert.equal(JSON.parse((await get(proxy.port, '/status', isolated)).body).quota_connected, false);
  const quota = await tunnel(proxy.port, 'chatgpt.com:443', undefined, undefined, isolated);
  assert.match(quota.response, /^HTTP\/1\.1 200/);
  quota.socket.destroy();
  assert.equal(JSON.parse((await get(proxy.port, '/status', isolated)).body).quota_connected, true);
  assert.deepEqual(counts, [3, 1]);
  const another = automaticAuth(proxy.router.narrow(changed, true));
  assert.notEqual(another, isolated);
  assert.equal(JSON.parse((await get(proxy.port, '/status', another)).body).quota_connected, false);
  const changedScope = proxy.router.narrow(changed);
  proxy.router.invalidate();
  assert.equal(await proxy.router.renewalReady(changedScope), false);
  const partial = 'auto-' + 'd'.repeat(32);
  proxy.router.admit(partial, proxy.router.generation, [keys[0]], 60);
  assert.throws(() => proxy.router.narrow(partial));
  assert.equal(await proxy.router.renewalReady(partial), false);
});

test('each transport reader retains its own evidence and the original admission', async t => {
  const routes = [];
  let refuse = false;
  for (let i = 0; i < 2; i++) {
    const upstream = net.createServer(socket => socket.once('data', () =>
      socket.write(refuse ? 'HTTP/1.1 407 Refused\r\n\r\n' : 'HTTP/1.1 200 OK\r\n\r\n')));
    routes.push('PROXY 127.0.0.1:' + await listen(upstream));
    dispose(t, upstream);
  }
  let now = 1000;
  let quotaRoute = routes[0];
  let pauseResolution;
  const proxy = await bridge(t, async url => {
    if (pauseResolution) await pauseResolution();
    return new URL(url).host === 'auth.openai.com' ? routes[1] : quotaRoute;
  }, {now: () => now});
  const origins = {'https://chatgpt.com': routes[0], 'https://auth.openai.com': routes[1]};
  const parent = 'auto-' + '5'.repeat(32);
  proxy.router.admit(parent, 0, routes, 60, origins);
  const openReader = async (source, expected = 201) => {
    const response = await new Promise((resolve, reject) => {
      const req = http.request({host: '127.0.0.1', port: proxy.port, method: 'POST',
        path: '/automatic-transport-reader', headers: {'proxy-authorization': automaticAuth(source)}}, res => {
        let body = '';
        res.on('data', chunk => body += chunk);
        res.on('end', () => resolve({status: res.statusCode, body}));
      });
      req.on('error', reject); req.end();
    });
    assert.equal(response.status, expected);
    if (expected === 201) return JSON.parse(response.body).scope;
  };
  const status = async scope => JSON.parse((await get(proxy.port, '/status', automaticAuth(scope))).body);
  const connect = async (scope, host, expected = 200) => {
    const result = await tunnel(proxy.port, host + ':443', undefined, undefined, automaticAuth(scope));
    result.socket.destroy();
    assert.match(result.response, new RegExp('^HTTP/1.1 ' + expected));
  };
  const first = await openReader(parent), sibling = await openReader(parent);
  assert.notEqual(first, sibling);
  await openReader(first, 409);
  assert.equal((await status(first)).transport_quota_only_observed, false);
  await connect(first, 'chatgpt.com');
  assert.equal((await status(first)).transport_quota_only_observed, true);
  assert.equal((await status(sibling)).transport_quota_only_observed, false);
  assert.equal((await status(sibling)).events.length, 0);
  const parentEvents = (await status(parent)).events;
  assert.equal(parentEvents.at(-1).target, 'https://chatgpt.com');
  assert.ok(!JSON.stringify(parentEvents).includes(first));
  let release, started;
  const pending = new Promise(resolve => { release = resolve; });
  const entered = new Promise(resolve => { started = resolve; });
  pauseResolution = () => { started(); return pending; };
  const busy = connect(first, 'chatgpt.com');
  await entered;
  assert.equal((await status(first)).transport_quota_only_observed, false);
  pauseResolution = null;
  release(); await busy;
  assert.equal((await status(first)).transport_quota_only_observed, true);
  await connect(first, 'auth.openai.com');
  for (let i = 0; i < 65; i++) await connect(first, 'chatgpt.com');
  const afterEviction = await status(first);
  assert.equal(afterEviction.events.length, 64);
  assert.ok(afterEviction.events.every(event => event.target === 'https://chatgpt.com' && event.result === 'connected'));
  assert.equal(afterEviction.transport_quota_only_observed, false);
  await connect(sibling, 'chatgpt.com');
  assert.equal((await status(sibling)).transport_quota_only_observed, true);
  // Plain automatic collection can use other origins on an admitted route.
  await connect(sibling, 'aux.example.test');
  assert.equal((await status(sibling)).transport_quota_only_observed, false);
  const renewal = proxy.router.narrow(parent);
  const strict = await openReader(renewal);
  await connect(strict, 'chatgpt.com');
  await connect(strict, 'aux.example.test', 502);
  await connect(strict, 'chatgpt.com');
  assert.equal((await status(strict)).transport_quota_only_observed, false);
  const delayed = proxy.router.narrow(parent, true);
  await openReader(delayed, 409);
  await connect(delayed, 'chatgpt.com');
  assert.equal((await status(delayed)).transport_quota_only_observed, true);
  await connect(delayed, 'auth.openai.com', 502);
  assert.equal((await status(delayed)).transport_quota_only_observed, false);
  const mismatch = await openReader(parent);
  quotaRoute = routes[1]; // Allowed by the batch, different from the quota-origin observation.
  await connect(mismatch, 'chatgpt.com');
  assert.equal((await status(mismatch)).transport_quota_only_observed, false);
  quotaRoute = routes[0];
  const failed = await openReader(parent);
  refuse = true;
  await connect(failed, 'chatgpt.com', 502);
  refuse = false;
  await connect(failed, 'chatgpt.com');
  assert.equal((await status(failed)).transport_quota_only_observed, false);
  const partial = 'auto-' + '7'.repeat(32);
  proxy.router.admit(partial, 0, routes, 60);
  await openReader(partial, 409);
  now += 59000;
  const expiring = await openReader(renewal);
  await connect(expiring, 'chatgpt.com');
  now += 1001;
  const expired = await status(expiring);
  assert.equal(expired.automatic_rejection, 'automatic_admission_expired');
  assert.equal(expired.transport_quota_only_observed, false);
  await openReader(renewal, 409);
  const next = 'auto-' + '9'.repeat(32);
  proxy.router.admit(next, 0, routes, 60, origins);
  const pinned = proxy.router.narrow(next), pinnedReader = await openReader(pinned);
  quotaRoute = routes[1];
  await connect(pinnedReader, 'chatgpt.com', 502);
  assert.equal((await status(pinned)).automatic_rejection, 'automatic_route_unobserved');
  assert.equal((await status(next)).automatic_rejection, null);
  quotaRoute = routes[0];
  const live = await openReader(next);
  await connect(live, 'chatgpt.com');
  proxy.router.invalidate();
  assert.equal((await status(live)).automatic_rejection, 'automatic_route_changed');
  assert.equal((await status(live)).transport_quota_only_observed, false);
});

test('transport observations cannot fill ordinary batch admission slots', async t => {
  let now = 1000;
  const proxy = await bridge(t, async () => 'DIRECT', {now: () => now});
  const origins = {'https://chatgpt.com': 'DIRECT', 'https://auth.openai.com': 'DIRECT'};
  const parent = 'auto-' + '3'.repeat(32), next = 'auto-' + '4'.repeat(32);
  proxy.router.admit(parent, 0, ['DIRECT'], 60, origins);
  for (let i = 0; i < 256; i++) proxy.router.transportReader(parent);
  assert.throws(() => proxy.router.transportReader(parent));
  proxy.router.admit(next, 0, ['DIRECT'], 60, origins);
  assert.equal(proxy.router.rejection(next), null);
  now += 121000;
  proxy.router.admit(next, 0, ['DIRECT'], 60, origins);
  assert.ok(proxy.router.transportReader(next));
});

test('automatic fallback cannot reach an unobserved proxy; ordinary scope retains fallback', async t => {
  const unused = net.createServer(); const dead = await listen(unused); await new Promise(resolve => unused.close(resolve));
  let received = 0;
  const source = http.createServer((_req, res) => { received++; res.end('fallback'); });
  const port = await listen(source); dispose(t, source);
  const first = `PROXY 127.0.0.1:${dead}`, second = `PROXY 127.0.0.1:${port}`;
  const proxy = await bridge(t, async () => `${first}; ${second}`);
  const scope = 'auto-' + 'd'.repeat(32);
  assert.equal(await admit(proxy, scope, [first]), 201);
  const denied = await get(proxy.port, 'http://provider.invalid/', automaticAuth(scope));
  assert.equal(denied.headers['x-agent-monitor-error'], 'automatic_route_unobserved'); assert.equal(received, 0);
  assert.equal((await get(proxy.port, 'http://provider.invalid/')).status, 200); assert.equal(received, 1);
});

test('automatic CONNECT checks after proxy handshake before releasing provider bytes', async t => {
  let finishHandshake, started;
  const pending = new Promise(resolve => { started = resolve; });
  let bytes = 0;
  const upstream = net.createServer(socket => {
    socket.once('data', () => {
      socket.on('data', data => { bytes += data.length; });
      finishHandshake = () => socket.write('HTTP/1.1 200 OK\r\n\r\n'); started();
    });
  });
  const port = await listen(upstream); dispose(t, upstream);
  const route = `PROXY 127.0.0.1:${port}`;
  const proxy = await bridge(t, async () => route);
  const scope = 'auto-' + 'e'.repeat(32); await admit(proxy, scope, [route]);
  const client = net.connect(proxy.port, '127.0.0.1'); t.after(() => client.destroy());
  await once(client, 'connect');
  client.write(`CONNECT provider.invalid:443 HTTP/1.1\r\nHost: provider.invalid\r\nProxy-Authorization: ${automaticAuth(scope)}\r\n\r\nSECRET`);
  const response = once(client, 'data');
  await pending; proxy.router.invalidate(); finishHandshake();
  assert.match((await response)[0].toString(), /^HTTP\/1.1 502/);
  assert.equal(bytes, 0);
});
