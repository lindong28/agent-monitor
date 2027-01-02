"""Release verifier tests. The explicit browser exercises a synthetic loopback dashboard."""
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts import verify_overview_release as verifier


CLIENTS = '''<script>
// These reads run alongside the main page, and the dashboard tolerates
// unavailable receipts. The verifier must still notice a late failure.
const suffix = location.pathname === "/accounts" ? "" : "/receipts";
for (const prefix of ["client-accounts", "local-client-accounts"]) {
  fetch("/api/" + prefix + suffix, {headers: {"X-Agent-Monitor": "action"}})
    .then(r => r.json()).catch(() => {});
}
if (MODE === "client-query") fetch("/api/client-accounts/receipts?other=1").catch(() => {});
</script>'''


PAGE = '''<meta charset=utf-8><select id=range><option value=7d>7</option><option value=30d>30</option></select>
<p id=range-label></p><details id=daily-cost-data><summary>Trend</summary><table><tbody></tbody></table></details>
<script>
const selector = document.querySelector('#range');
async function update() {
  const range = selector.value;
  history.replaceState(null, '', '/?range=' + range);
  document.querySelector('#range-label').textContent = '近 ' + parseInt(range) + ' 天成本';
  const disclosure = document.querySelector('#daily-cost-data');
  disclosure.hidden = true;
  const data = await (await fetch('/api/overview?range=' + range)).json();
  disclosure.hidden = false;
  if (range === '30d' && data.tryRefresh) await fetch('/api/refresh', {method:'POST'});
  if (range === '30d' && data.keepOldRows) return;
  document.querySelector('tbody').innerHTML = data.tokens_over_time.rows.map(row =>
    '<tr><th>' + row.x + '</th><td>' + row.values.codex + ' tokens</td></tr>').join('');
}
selector.onchange = update; update();
</script>'''.encode()


# Keep the source target a block like web/styles.css. An inline label wrapped
# around a line break can put the click point outside either part of the link.
QUOTA_PAGE = '''<meta charset=utf-8><script src="/web/quota.js"></script>
<style>.quota-history-note {display: block}</style>
<main></main><script>
(async () => {
  const output = document.querySelector("main");
  const mode = MODE;
  const read = async path => (await fetch("/api/" + path)).json();
  const key = (p, a) => JSON.stringify([p, a.account_id, a.account_label, "known", null]);
  if (location.pathname === "/") {
    if (mode === "write") await fetch("/api/refresh", {method:"POST"}).catch(() => {});
    if (mode === "force") await read("overview?force=1").catch(() => {});
    if (mode === "hidden") Object.defineProperty(document, "hidden", {value:true});
    const data = await read("overview");
    const table = document.createElement("table");
    table.id = "quota-accounts";
    const history = [];
    for (const provider of ["claude", "codex"]) {
      const a = data.rate_limits[provider].accounts[0];
      if (a.presence === "remembered" || a.operator_disabled) {
        history.push({provider, account:a});
        continue;
      }
      const row = table.insertRow();
      Object.assign(row.dataset, {provider, accountId:a.account_id, accountLabel:JSON.stringify(a.account_label)});
      const name = provider === "claude" ? "Claude" : "Codex";
      row.insertCell().innerHTML = '<div class="quota-provider-cell"><span class="pill">'
        + (mode === "provider" ? "Other" : name) + '</span></div>';
      row.insertCell().innerHTML = '<span class="quota-account-label" ' + (mode === "invisible" ? "hidden" : "")
        + '>' + (mode === "label" ? "different" : a.account_label) + '</span>';
      row.insertCell().innerHTML = '<details class="quota-observation-details"><summary>更多</summary>'
        + '<a class="quota-history-note quota-source-link">查看机器采集详情</a></details>';
      row.querySelector("details").dataset.observationKey = key(provider, a);
      const target = key(mode === "other" ? "codex" : provider, a);
      row.querySelector("a").href = "/collection#quota-source=" + encodeURIComponent(target);
    }
    output.innerHTML = '<a data-collection-link href="/collection#quota-diagnostics">诊断</a>';
    output.append(table);
    const ui = window.AgentMonitor = window.AgentMonitorModules.quota({
      platform:{window,document}, qs:s=>document.querySelector(s), formatDate:t=>t,
      collectionUrl:hash=>"/collection"+hash, updateSyncOverviewLink:()=>{}
    });
    const profiles = read("codex-accounts");
    if (mode !== "late-action") ui.updateCodexQuotaReadings((await profiles).accounts);
    if (history.length) {
      for (const entry of history) entry.provider = ui.QUOTA_PROVIDERS.find(p=>p.key === entry.provider);
      ui.appendRememberedAccounts(table, history, false);
      const first = table.querySelector("#quota-past-accounts .quota-observation-details span");
      if (mode === "wrong-kind") first.textContent = first.textContent.replace("状态栏", "主动查询");
      if (mode === "no-kind") first.textContent = "未取得观测时间";
      if (mode === "late-action") {
        const saved = await profiles;
        // Show the old history before the page consumes the account response.
        await new Promise(resolve => setTimeout(resolve, 1000));
        ui.updateCodexQuotaReadings(saved.accounts);
        table.querySelector(".quota-past-summary").remove();
        table.querySelector("#quota-past-accounts").remove();
        ui.appendRememberedAccounts(table, history, false);
        table.querySelector("#quota-past-accounts .quota-observation-details span").textContent = "错源";
      }
      if (mode === "wrong-source")
        table.querySelector(".quota-observation-details span").textContent = "来源机器：wrong";
      if (mode === "hidden-history") table.querySelector(".quota-past-toggle").hidden = true;
    }
    if (mode === "redraw") {
      // The quota table can sit below the overview charts on a real dashboard.
      table.style.marginTop = "200vh";
      const observer = new MutationObserver(() => {
        if (!table.querySelector("[data-release-link]")) return;
        observer.disconnect();
        const copy = table.cloneNode(true);
        copy.querySelector("[data-release-link]").removeAttribute("data-release-link");
        copy.querySelectorAll("details").forEach(el => { el.open = false; });
        table.replaceWith(copy);
      });
      observer.observe(table, {attributes:true, subtree:true, attributeFilter:["data-release-link"]});
    }
  } else if (location.pathname === "/collection") {
    const data = await read("collection");
    const requested = new URLSearchParams(location.hash.slice(1)).get("quota-source");
    output.innerHTML = '<a id="collection-return" href="/">返回总览</a><a data-nav href="/accounts">账号</a>';
    if (requested) {
      const [p, id, label] = JSON.parse(requested);
      const provider = p === "codex" ? "Codex" : "Claude";
      const detail = document.createElement("section");
      detail.id = "quota-source-details";
      detail.dataset.request = requested;
      detail.innerHTML = "<h3>" + provider + " · " + label + " · 机器采集详情</h3><p>时间 · 主动查询 · fixture</p>";
      output.append(detail);
    } else {
      output.insertAdjacentHTML("beforeend", '<section id="quota-diagnostics"><table id="quota-diagnostic-table"><tr><td>采集记录</td></tr></table></section>');
    }
  } else {
    const data = await read("codex-accounts");
    output.innerHTML = '<span id="codex-account-count">1 / 1 启用</span><section id="codex-account-list"></section>';
    const a = data.accounts[0];
    if (a) document.querySelector("section").innerHTML = '<article class="codex-account-card" data-id="'
      + (mode === "wrong" ? "stale" : a.id) + '"><span class="account-name">' + a.email
      + '<span class="account-flags">状态</span></span><label class="codex-select-account"><input type=checkbox aria-label="选择 ' + a.email + '（workspace）"></label></article>';
  }
})();
</script>'''


class ReaderTests(unittest.TestCase):
    def test_visible_trend_follows_requested_statistics_including_late_reads(self):
        probe = (verifier.PROJECT / "scripts/overview_release_probe.js").read_text()
        test = r'''
const assert = require('node:assert/strict');
const origin = 'http://127.0.0.1:39001';
global.addEventListener = () => {};
global.window = {};
global.location = new URL(origin);
const pending = [];
installReleaseOverview(origin, () => ({ready: () => true,
  fetch: () => new Promise(resolve => pending.push(body => resolve(Response.json(body))))}));
const next = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  for (const [range, dates, columns] of [
      ['7d', ['2026-11-25', '2026-11-29'], ['a', 'b']],
      ['30d', ['2026-11-04', '2026-11-19', '2026-11-29'], ['b', 'a']]]) {
    location.search = '?range=' + range;
    const table = {rows: [], getBoundingClientRect: () => ({height: 30})};
    const nodes = {'#range': {value: range}, '#daily-cost-data': {open: true},
      '#range-label': {textContent: '近 ' + parseInt(range) + ' 天成本'},
      '#daily-cost-data table': {tBodies: [table]}};
    global.document = {querySelector: key => nodes[key]};
    const body = delta => ({
      rollup_coverage: {range_start: dates[0]}, attribution_windows: {week: {end: dates.at(-1)}},
      daily_cost_30d: dates.map(date => ({date})),
      tokens_over_time: {columns, rows: dates.map((x, i) => ({x, values: {a: 5 + i + delta, b: 8 + i}}))},
    });
    function display(delta) {
      table.rows = body(delta).tokens_over_time.rows.map(({x, values}) => ({
        cells: [x, ...columns.map(c => values[c] + ' tokens')].map(textContent => ({textContent})),
      }));
    }
    const read = () => window.fetch(origin + '/api/overview?scope=statistics&range=' + range);
    const result = () => window.releaseOverview.result(range, true);
    const first = read(), second = read();
    display(0);
    assert.equal(result(), null);
    pending[1](body(1));
    await second;
    pending[0](body(0));
    await first;
    pending.length = 0;
    const quota = window.fetch(origin + '/api/overview?scope=quota');
    pending.shift()({rate_limits: {}});
    await quota;
    await next();
    assert.equal(result(), null, 'old rows must not match a late superseded reference');
    display(1);
    for (let i = 0; i < 10 && !result(); i++) await next();
    assert.deepEqual(result().dates, dates);
    nodes['#daily-cost-data'].hidden = true;
    assert.equal(window.releaseOverview.result(range), null, 'a hidden table is not ready to open');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", probe + test], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_request_guard_for_both_readers(self):
        # The default suite runs without Chrome. Exercise the same guard the
        # two public verifier modes install before dashboard navigation.
        reader = (verifier.PROJECT / "scripts/release_reads.js").read_text()
        test = r'''
const assert = require("node:assert/strict");
const origin = "http://127.0.0.1:39001";
global.location = new URL(origin);
global.document = {querySelector: () => null};
(async function() {
  for (const pages of [new Set(["/"]), new Set(["/", "/collection", "/accounts"])]) {
    const sent = [], failures = [];
    const group = {id: "client", accounts: [{id:"native",name:"原生默认",unregistered:true,setup_only:true}]};
    global.window = {fetch: async (url, options) => {
      assert.equal(options.redirect, "error");
      sent.push(url.pathname + url.search);
      return Response.json({management_machine: "host", providers: [group]});
    }};
    const guard = installReleaseReads(origin, pages, error => failures.push(error));
    const panel = {};
    const nodes = {"#client-quota-accounts": panel, "#quota-accounts tbody": {}};
    global.document.querySelector = key => nodes[key] || null;
    const rows = [], empty = [];
    global.document.querySelectorAll = key => key.startsWith("#quota-accounts ") ? rows : empty;
    assert.equal(guard.ready(), false);
    const observe = () => guard.fetch(new Request(new URL("/api/client-accounts", origin)));
    await observe();
    panel.groups = [group];
    assert.equal(guard.ready(), false);
    empty.push({dataset:{provider:"client",machine:"host"},textContent: "Client · host 登记"});
    assert.ok(guard.ready());
    const slot = group.accounts[0];
    for (const change of [{unregistered:undefined},{unregistered:false},{name:"Ada"},
                          {expected_identity:"restored"},{quota_notice:"missing"},{setup_only:false}]) {
      group.accounts = [{...slot,...change}];
      await observe();
      assert.equal(guard.ready(),false);
    }
    group.accounts = [slot];
    await observe();
    rows.push({dataset:{provider:"client",profile:"native"}});
    assert.equal(guard.ready(), false);
    rows.pop();
    group.accounts = [{id:"real",name: "Ada", disabled: true}];
    await observe();
    sent.length = 0;
    empty.pop();
    assert.equal(guard.ready(), false);
    const row = {dataset: {provider: "client",profile:"real"}, cells: [{textContent:"Ada"}, {}, {textContent: "host"}],
      querySelector: () => ({textContent: "Ada"}), closest: () => null};
    rows.push(row);
    assert.equal(guard.ready(), false);
    row.closest = () => ({});
    assert.ok(guard.ready());
    row.cells[0].textContent = "Ada internal id";
    row.querySelector = () => row.cells[0];
    assert.equal(guard.ready(), false);
    row.querySelector = () => ({textContent:"Ada"});
    assert.equal(guard.ready(), false);
    row.cells[0].textContent = "Ada";
    row.cells[2].textContent = "other";
    assert.equal(guard.ready(), false);
    panel.groups = [];
    assert.equal(guard.ready(), false);
    delete nodes["#client-quota-accounts"];
    nodes["#client-account-records"] = {querySelector: () => null};
    assert.ok(!guard.ready());
    nodes["#client-account-records"].querySelector = key => key === ".client-passive-group";
    assert.ok(guard.ready());
    const read = (path, method) => guard.fetch(new Request(new URL(path, origin), {method}));
    await read("/api/overview?range=7d");
    await read("/api/codex-accounts");
    await read("/api/quota-recovery?machine=self&summary=1");
    await read("/api/client-accounts/receipts");
    await read("/api/local-client-accounts");
    await read("/api/overview?scope=statistics&range=30d");
    await read("/api/overview?scope=quota");
    assert.deepEqual(sent, ["/api/overview/observed?range=7d&sync=0", "/api/codex-accounts/observed",
      "/api/quota-recovery/incident?machine=self", "/api/client-accounts/observed", "/api/local-client-accounts/observed",
      "/api/overview/observed?scope=statistics&range=30d&sync=0", "/api/overview/observed?scope=quota&sync=0"]);
    assert.equal(failures.length, 0);
    for (const path of ["/api/client-accounts/send", "/api/local-client-accounts/receipts?extra=1",
        "/api/overview?force=1", "/api/refresh", "http://127.0.0.1:39002/api/client-accounts"]) {
      await assert.rejects(read(path));
    }
    await assert.rejects(read("/api/client-accounts", "POST"));
    assert.equal(sent.length, 7);
    assert.equal(failures.length, 6);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", reader + test], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_readers_follow_native_identity_without_accepting_stale_labels(self):
        reader = (verifier.PROJECT / "scripts/release_reads.js").read_text()
        test = r'''
const assert = require("node:assert/strict");
const origin = "http://127.0.0.1:39001";
global.location = new URL(origin);
function row(id, label) {
  return {dataset: {provider: "grok", profile: id}, cells: [{textContent: label}, {}, {textContent: "desk"}],
    querySelector() { return this.cells[0]; }, closest: () => null};
}
(async function() {
  for (const pages of [new Set(["/"]), new Set(["/", "/collection", "/accounts"])]) {
    const seen = {source: "Grok 终端", account_id: "one", workspace: "team", observed_at: "2027-01-01T00:01:00Z"};
    const native = {id: "native", name: "原生默认", unregistered: true, observed_identity: seen};
    const group = {id: "grok", accounts: [native]};
    const rows = [row("native", "Grok 原生账号")];
    global.document = {querySelector: key => key === "#client-quota-accounts" ? {} : null,
      querySelectorAll: key => key.startsWith("#quota-accounts ") ? rows : []};
    global.window = {fetch: async () => Response.json({management_machine: "desk", providers: [group]})};
    const guard = installReleaseReads(origin, pages, assert.fail);
    const observe = () => guard.fetch(new Request(new URL("/api/client-accounts/receipts", origin)));
    await observe();
    assert.ok(guard.ready(), "an observed native account without quota is not an empty setup slot");
    native.setup_only = true;
    await observe();
    assert.equal(guard.ready(), false);
    delete native.setup_only;
    seen.email = "first@example.test";
    seen.source = "Grok 登录记录";
    native.quota = {observed_identity: seen, source: "Grok 原生查询", observed_at: seen.observed_at,
      windows: [{label: "每周套餐额度", unit: "percent", remaining: 64, reset_at: "2027-01-08T00:01:00Z"}]};
    await observe();
    assert.equal(guard.ready(), false, "a stale generic label cannot cover the email");
    rows[0] = row("native", seen.email);
    assert.ok(guard.ready());
    seen.email = "next@example.test";
    await observe();
    assert.equal(guard.ready(), false, "the previous observation no longer matches");
    assert.equal(window.releaseClientRowsMismatch(), true);
    rows[0] = row("native", native.name);
    assert.equal(guard.ready(), false, "the registration is not the observed identity");
    rows[0] = row("native", seen.email);
    assert.ok(guard.ready());
    assert.equal(window.releaseClientRowsMismatch(), false);
    // An independent registration can have the same visible name.
    const other = {id: "fc65048f82de44c1bbc830bce5456789", name: seen.email};
    group.accounts.unshift(other);
    await observe();
    rows.push(row(other.id, "next@example.test · 456789"));
    assert.equal(guard.ready(), false);
    rows[0] = row("native", "next@example.test · native");
    assert.ok(guard.ready());
    rows.reverse();
    assert.ok(guard.ready());
    rows[0].dataset.profile = "native";
    assert.equal(guard.ready(), false);
    rows[0].dataset.profile = other.id;
    rows[0].cells[2].textContent = "other";
    assert.equal(guard.ready(), false);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", reader + test], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class RangeTests(unittest.TestCase):
    def test_sparse_window_and_invalid_calendar(self):
        end = date(2026, 11, 27)
        observed = {"dates": ["2026-11-22", "2026-11-26"], "start": "2026-11-21", "end": end.isoformat()}
        self.assertEqual(verifier.report_range("7d", observed, end, end)["rows"], 2)
        for invalid in ({"dates": []}, {"dates": ["2026-11-20"]},
                        {"dates": ["2026-11-22"] * 2}, {"start": "2026-10-29"}, {"end": "2026-11-23"}):
            with self.subTest(invalid=invalid), self.assertRaises(verifier.CheckError):
                verifier.report_range("7d", {**observed, **invalid}, end, end)

    def test_only_numeric_loopback_dashboard_origin(self):
        self.assertEqual(verifier.local_origin("http://[::1]:39001/"), "http://[::1]:39001")
        self.assertEqual(verifier.local_origin("http://127.0.0.1:039001"), "http://127.0.0.1:39001")
        self.assertEqual(verifier.local_origin("http://[::1]:080"), "http://[::1]")
        self.assertEqual(verifier.local_origin("http://127.0.0.1:80"), "http://127.0.0.1")
        for invalid in ("http://device:39001", "http://127.0.0.1", "http://127.0.0.1:39001/api/refresh",
                        "http://user@127.0.0.1:39001", "http://127.0.0.1:39001/?force=1"):
            with self.subTest(url=invalid), self.assertRaises(ValueError):
                verifier.local_origin(invalid)


    def test_snapshot_check_compares_every_machine_without_account_or_order_assumptions(self):
        stamp = "2026-11-22T12:00:00Z"
        later = "2026-11-22T20:03:00+08:00"
        def row(name, at, local=False):
            return dict(name=name, this_machine=local, admitted=True, stale=False, availability="reachable",
                        last_attempt_outcome="success", last_attempt_ts=at, last_successful_contact_ts=at,
                        last_sync_ts=at, statistics={"observed_at": at, "scan_complete": False})

        class Dashboard(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(state).encode())

        with tempfile.TemporaryDirectory() as directory:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
            self.addCleanup(server.server_close)
            runner = threading.Thread(target=server.serve_forever, daemon=True)
            runner.start()
            self.addCleanup(runner.join, 2)
            self.addCleanup(server.shutdown)
            requests = []
            url = "http://127.0.0.1:%d" % server.server_port
            cli = [sys.executable, verifier.__file__, "--url", url, "--sync"]
            baseline = Path(directory) / "previous.json"

            def check(*args, code=0):
                result = subprocess.run([*cli, *args], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertNotIn("private value", result.stdout + result.stderr)
                return json.loads(result.stdout)

            for owner, source in (("hub-a", "compile"), ("home", "cloud-06")):
                state = dict(machines=[row(owner, stamp, True), row(source, stamp)], terminal=True,
                             coverage={"declared": 2, "admitted": 2})
                self.assertEqual(check()["status"], "observed")
                state["machines"][1].update(last_attempt_outcome="failure", availability="unreachable",
                                            reason="private value", failure_stage="remote_prepare")
                first = check(code=1)
                self.assertEqual(first["status"], "unverified")
                baseline.write_text(json.dumps(first))
                state["machines"] = [row(source, later), row(owner, later, True)]
                args = ("--baseline", str(baseline))
                self.assertEqual(check(*args)["status"], "passed")
                # An older exporter had no observation time. The first value
                # we see after reconnecting may be cached from before the outage.
                state["machines"] = [row(owner, stamp, True), {**row(source, stamp), "statistics": {}}]
                baseline.write_text(json.dumps(check(code=1)))
                old = {"observed_at": "2026-11-22T11:59:00Z"}
                state["machines"] = [{**row(source, later), "statistics": old}, row(owner, later, True)]
                recovered = check(*args, code=1)
                self.assertEqual(recovered["status"], "unverified")
                self.assertIn("observed baseline missing", recovered["machines"][source]["issues"])
                baseline.write_text(json.dumps(recovered))
                next_time = "2026-11-22T12:06:00Z"
                state["machines"] = [row(source, next_time), row(owner, next_time, True)]
                self.assertEqual(check(*args)["status"], "passed")
                baseline.write_text(json.dumps(first))
                state["machines"] = [row(source, later), row(owner, later, True)]
                for change in (dict(statistics={"observed_at": "2026-11-22T20:00:00+08:00"}),
                               dict(last_successful_contact_ts=stamp), dict(last_sync_ts=stamp),
                               dict(statistics={}), dict(last_attempt_ts=stamp),
                               dict(last_attempt_outcome="failure"), dict(stale=True), dict(admitted=False),
                               dict(name="replacement")):
                    with self.subTest(source=source, change=change):
                        state["machines"][0] = {**row(source, later), **change}
                        state["coverage"]["admitted"] = 1 + int(state["machines"][0]["admitted"])
                        self.assertEqual(check(*args, code=1)["status"], "unverified")
                state["machines"].pop(0)
                state["coverage"] = {"declared": 1, "admitted": 1}
                self.assertIn(source, check(*args, code=1)["missing"])
            for invalid in (None, {}, {**first, "collector": "elsewhere"}, {**first, "url": url + "/other"}):
                baseline.write_text(json.dumps(invalid))
                result = subprocess.run([*cli, *args], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stderr)["status"], "failed")
                self.assertEqual(result.stdout, "")
            for invalid in (["--baseline", str(baseline)], ["--sync", "--quota"], ["--sync", "--browser", "unused"]):
                result = subprocess.run([*cli[:-1], *invalid], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
            self.assertEqual(set(requests), {"/api/sync-status"})

    def test_receipt_uses_digest_checked_by_browser(self):
        with patch.object(verifier, "quota_renderer", return_value="after-check"):
            result = verifier.quota_check(lambda *args: None, lambda expr: {"count": 1},
                                          float(10**11), "loaded")
        self.assertEqual(result["renderer_sha256"], "loaded")

    def test_do_not_stop_a_reused_pid(self):
        with patch.object(verifier, "process_identity", return_value=b"other process"), \
                patch.object(os, "kill") as kill:
            verifier.reap_owned(4567, b"our process")
            kill.assert_not_called()

    def test_cancel_during_start_still_accounts_for_the_launcher(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def interrupt(*args, **kwargs):
                (root / "chrome.pid").write_text("4567")
                verifier.cancel(None, None)
            with patch.object(verifier, "process_identity", return_value=b"start chrome"), \
                    patch.object(subprocess, "run", side_effect=interrupt), \
                    patch.object(verifier, "reap_owned") as reap, \
                    self.assertRaisesRegex(verifier.CheckError, "cancelled"):
                verifier.run_check("http://127.0.0.1:39001", "agent-browser", "chrome", root, root, quota=True)
            reap.assert_called_once_with(4567, b"start chrome")

    def test_invalid_daemon_pid_still_reaps_private_chrome(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def invoke(argv, **kwargs):
                if "get" in argv:
                    session = argv[argv.index("--session") + 1]
                    (root / (session + ".pid")).write_text("")
                    (root / "chrome.pid").write_text("4567")
                return subprocess.CompletedProcess(argv, 0, stdout=b'{"success":true,"data":{}}')

            with patch.object(verifier, "process_identity", return_value=b"start chrome"), \
                    patch.object(subprocess, "run", side_effect=invoke), \
                    patch.object(verifier, "reap_owned") as reap, \
                    self.assertRaisesRegex(verifier.CheckError, "process identity unavailable"):
                verifier.run_check("http://127.0.0.1:39001", "agent-browser", "chrome", root, root)
            reap.assert_called_once_with(4567, b"start chrome")


@unittest.skipUnless(os.environ.get("AGENT_MONITOR_TEST_RELEASE_BROWSER") == "1",
                     "explicit isolated browser acceptance")
class BrowserTests(unittest.TestCase):
    def run_dashboard(self, mode, *, quota=False):
        requests = []
        clients = []
        ready = threading.Event()

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append(("POST", self.path))
                self.send_error(405)

            def do_GET(self):
                requests.append(("GET", self.path))
                url = urlsplit(self.path)
                if quota and url.path == "/api/overview/observed":
                    ready.set()
                if mode == "foreign" and url.path == "/" and self.server is server:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{other.server_port}/")
                    self.end_headers()
                    return
                if quota and url.path in ("/", "/collection", "/accounts"):
                    body, kind = QUOTA_PAGE.replace("MODE", json.dumps(mode)).encode(), "text/html"
                elif url.path == "/web/quota.js":
                    body, kind = (verifier.PROJECT / "web/quota.js").read_bytes(), "text/javascript"
                elif url.path in ("/api/client-accounts/observed", "/api/local-client-accounts/observed"):
                    clients.append((url.path, self.headers.get("X-Agent-Monitor"), urlsplit(self.headers.get("Referer", "")).path))
                    if "local-" in url.path and mode in ("client-old", "client-invalid"):
                        time.sleep(0.5)
                        if mode == "client-old":
                            self.send_error(404)
                            return
                        body, kind = b"{}", "application/json"
                    else:
                        body = json.dumps({"management_machine": "fixture", "providers": [{"id": "test", "accounts": []}]}).encode()
                        kind = "application/json"
                elif quota and url.path in ("/api/overview/observed", "/api/collection/observed"):
                    if mode == "old":
                        self.send_error(404)
                        return
                    row = dict(account_id="workspace", account_label="fixture@example.test",
                               account_state="known", quota_observation={"source": "active_query"},
                               reading_from="fixture")
                    limits = {p: {"accounts": [row]} for p in ("codex", "claude")}
                    if mode in ("history", "retained", "wrong-source", "action", "mixed", "hidden-history",
                                "all-history", "disabled", "expanded-disabled", "wrong-kind", "no-kind", "late-action"):
                        saved = dict(row, machines=[], presence="remembered",
                                     reading_from="fixture" if mode in ("retained", "wrong-source", "wrong-kind") else None)
                        if mode in ("wrong-kind", "no-kind"):
                            saved["quota_observation"] = {"source": "claude_statusline"}
                        if mode not in ("action", "late-action", "disabled"):
                            limits["claude"]["accounts"] = [saved]
                        if mode in ("action", "late-action", "all-history"):
                            limits["codex"]["accounts"] = [saved]
                        if mode in ("disabled", "expanded-disabled"):
                            limits["codex"]["accounts"] = [dict(row, presence="in_use", machines=["fixture"],
                                                                 operator_disabled=True)]
                        if mode == "mixed":
                            limits["claude"]["accounts"].append(dict(account_state="unknown"))
                    body, kind = json.dumps({"rate_limits": limits}).encode(), "application/json"
                elif quota and url.path == "/api/codex-accounts/observed":
                    card = dict(id="fixture", email="fixture@example.test", account_id="workspace")
                    if mode in ("disabled", "expanded-disabled"):
                        card["disabled"] = True
                    if mode in ("action", "late-action"):
                        card["last_quota"] = {"observed_at": "2026-10-08T10:00:00Z"}
                    body = json.dumps({"accounts": [] if mode == "empty" else [card]}).encode()
                    kind = "application/json"
                elif url.path == "/" and mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/other?range=7d")
                    self.end_headers()
                    return
                elif url.path in ("/", "/other"):
                    body, kind = PAGE, "text/html"
                    if url.path == "/other":
                        body = body.replace(b"'/?range='", b"'/other?range='")
                elif url.path == "/api/overview/observed":
                    window = int(parse_qs(url.query)["range"][0][:-1])
                    if window == 30 and mode == "slowTrend":
                        time.sleep(1.2)
                    end = datetime.now(verifier.BUCKET_ZONE).date()
                    start = end - timedelta(days=window - 1)
                    days = [(end - timedelta(days=n)).isoformat() for n in (29, 14, 1, 0)]
                    rows = [{"x": day, "values": {"codex": i + 3}} for i, day in enumerate(days)
                            if day >= start.isoformat()]
                    payload = {"tokens_over_time": {"rows": rows, "columns": ["codex"]},
                               "daily_cost_30d": [{"date": day} for day in days],
                               "rollup_coverage": {"range_start": start.isoformat()},
                               "attribution_windows": {"week": {"end": end.isoformat()}}, mode: True}
                    body, kind = json.dumps(payload).encode(), "application/json"
                else:
                    self.send_error(404)
                    return
                if kind == "text/html" and mode == "client-rows" and url.path == "/":
                    # The receipt has a client but the rendered directory omits its setup entry.
                    body += b'<div id="client-quota-accounts"></div>'
                if kind == "text/html":
                    body += CLIENTS.replace("MODE", json.dumps(mode)).encode()
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                if mode == "foreign":
                    other = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
                    foreign = threading.Thread(target=other.serve_forever)
                    foreign.start()
                if mode == "redraw":
                    url = f"http://127.0.0.1:0{server.server_port}"
                args = [sys.executable, verifier.__file__, "--url", url, *(["--quota"] if quota else [])]
                if mode == "cancel":
                    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                        try:
                            self.assertTrue(ready.wait(45))
                            child.terminate()
                            stdout, stderr = child.communicate(timeout=55)
                            result = subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
                        finally:
                            if child.poll() is None:
                                child.kill()
                                child.wait(timeout=5)
                else:
                    result = subprocess.run(args, capture_output=True, text=True, timeout=145)
            finally:
                if mode == "foreign":
                    other.shutdown()
                    foreign.join()
                    other.server_close()
                server.shutdown()
                thread.join()
        self.assertFalse(any(method == "POST" for method, _ in requests), requests)
        for _, path in requests:
            url = urlsplit(path)
            self.assertNotIn("force=", path)
            if path.startswith("/api/"):
                self.assertTrue(url.path.endswith("/observed"), path)
            if url.path == "/api/overview/observed":
                self.assertEqual(parse_qs(url.query).get("sync"), ["0"])
            if "client-accounts" in url.path:
                self.assertFalse(url.query)
        if mode == "normal":
            pages = ("/", "/collection", "/accounts") if quota else ("/",)
            self.assertEqual(set(clients), {(f"/api/{prefix}client-accounts/observed", "action", page)
                                            for page in pages for prefix in ("", "local-")})
        if not quota and mode not in ("redirect", "client-old", "client-invalid", "client-query", "client-rows"):
            self.assertTrue(any("range=30d" in path for _, path in requests), result.stderr)
        return result

    def test_both_readers_identify_incomplete_client_rows(self):
        for quota in (False, True):
            with self.subTest(quota=quota):
                result = self.run_dashboard("client-rows", quota=quota)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(result.stdout)
                error = json.loads(result.stderr)
                self.assertEqual(error["status"], "failed")
                self.assertIn("client account rows", error["reason"])
                self.assertNotIn("fixture", result.stderr)
                self.assertNotIn("claude", result.stderr)

    def test_both_readers_refuse_missing_invalid_and_unexpected_client_reads(self):
        for quota in (False, True):
            for mode in ("client-old", "client-invalid", "client-query"):
                with self.subTest(quota=quota, mode=mode):
                    result = self.run_dashboard(mode, quota=quota)
                    self.assertNotEqual(result.returncode, 0)
                    expected = ("non-reader request" if quota else "outside the dashboard reads") if mode == "client-query" else "observed endpoint unavailable"
                    self.assertIn(expected, result.stderr)
                    self.assertNotIn("fixture", result.stderr)

    def test_quota_reader(self):
        result = self.run_dashboard("normal", quota=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["member_details"], {"claude": 1, "codex": 1})
        self.assertEqual(data["history_only"], [])
        self.assertEqual(data["account_cards"], 1)
        self.assertNotIn("fixture@", result.stdout)

    def test_history_is_not_a_machine_detail(self):
        for mode, saved in (("history", "claude"), ("retained", "claude"), ("action", "codex")):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode, quota=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data["history_only"], [saved])
                self.assertEqual(data["member_details"][saved], 0)
                self.assertEqual(sum(data["member_details"].values()), 1)
                self.assertEqual(data["account_cards"], 1)
                self.assertNotIn("fixture", result.stdout)

    def test_history_cannot_cover_a_missing_detail(self):
        for mode, reason in (("wrong-source", "saved account history"), ("mixed", "no visible member"),
                             ("hidden-history", "saved account history"), ("all-history", "no current machine"),
                             ("disabled", "no visible member")):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode, quota=True)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("fixture", result.stderr)
                self.assertIn(reason, json.loads(result.stderr)["reason"])

    def test_history_uses_the_displayed_source_after_profile_merge(self):
        for mode, reason in (("wrong-kind", "saved account history"), ("no-kind", "saved account history"),
                             ("late-action", "saved account history"), ("expanded-disabled", "no visible member")):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode, quota=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, json.loads(result.stderr)["reason"])

    def test_quota_reader_after_table_replacement(self):
        result = self.run_dashboard("redraw", quota=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["renderer_sha256"], verifier.quota_renderer())

    def test_quota_visible_member_must_match(self):
        for mode in ("label", "invisible", "provider"):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode, quota=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("disagree", result.stderr)

    def test_quota_reader_handles_interruption(self):
        result = self.run_dashboard("cancel", quota=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stderr)["reason"], "verification cancelled")

    def test_quota_reader_rejects_incomplete_or_unsafe_results(self):
        for mode, why in (("other", "disagree"), ("empty", "incomplete"), ("wrong", "mismatch"),
                          ("hidden", "hidden"), ("write", "request"), ("force", "request"),
                          ("old", "unavailable"), ("foreign", "unexpected quota page")):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode, quota=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(why, result.stderr)
                self.assertNotIn("fixture@", result.stderr)

    def test_sparse_success(self):
        for mode in ("normal", "slowTrend"):
            with self.subTest(mode=mode):
                result = self.run_dashboard(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                ranges = json.loads(result.stdout)["ranges"]
                self.assertEqual([ranges[name]["rows"] for name in ("30d", "7d")], [4, 2])

    def test_stale_rows_under_new_heading_fail(self):
        result = self.run_dashboard("keepOldRows")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("30d: did not render", result.stderr)

    def test_redirect_to_another_page_fails(self):
        result = self.run_dashboard("redirect")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected dashboard location", result.stderr)

    def test_write_attempt_blocked_before_dispatch(self):
        result = self.run_dashboard("tryRefresh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the dashboard reads", result.stderr)
