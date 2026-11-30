'use strict';
// The production entrypoint runs its normal IPC, Chromium resolver and bridge.
// Only system proxy discovery is replaced by a private loopback fixture.
const {app, session} = require('electron');
const assert = require('node:assert/strict');
const port = Number(process.env.FIXTURE_RECOVERY_PROXY_PORT);
assert.ok(Number.isInteger(port) && port > 0 && port < 65536);
app.commandLine.appendSwitch('disable-background-networking');
app.on('ready', () => {
  const resolver = session.fromPartition('agent-monitor-system');
  const configure = resolver.setProxy.bind(resolver);
  resolver.setProxy = async value => {
    assert.deepEqual(value, {mode: 'system'});
    await configure({mode: 'fixed_servers', proxyRules: `127.0.0.1:${port}`, proxyBypassRules: '127.0.0.1;localhost'});
  };
});
require('../../proxy_runtime/main.cjs');
