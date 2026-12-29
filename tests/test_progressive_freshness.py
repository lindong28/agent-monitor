import agent_monitor
from component_fixtures import reset_collection
import json
import subprocess
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor import http_server as server
from agent_monitor.snapshots import sync


class ProgressiveFreshnessTests(unittest.TestCase):
    def test_explore_queries_start_together_after_status_barrier_with_url_filters(self):
        result = self.run_browser(BROWSER_NODES + r'''
const pending = [], requested = [];
qs("#metric").selectedOptions = [{textContent: "成本"}];
qs("#range").selectedOptions = [{textContent: "近 30 天"}];
const params = new URLSearchParams("range=30d&group_by=project&machine=selected");
const status = {machines: [{name: "selected", admitted: true, generation_id: "one"}], syncing: false};
global.AgentMonitor = {
  pageScope: () => () => true, qs, qsa: () => [], params: () => params,
  autoTimeDim: () => "day", getRange: () => qs("#range").value,
  integer: value => String(value),
  costCoverageText: () => "定价覆盖未知",
  chart() {}, dataset: (label, data) => ({label, data}),
  chartOptions: options => options, barValueLabels: () => ({}),
  bindShell() {}, watchPageData() {}, renderSyncStatus() {},
  snapshotFingerprint: s => JSON.stringify(s.machines),
  api: (path, query) => {requested.push({path, query}); return new Promise(resolve => pending.push({path, resolve}));},
};
window.AgentMonitorPivot = require('./web/pivot.js')(global.AgentMonitor || window.AgentMonitor);
(async () => {
  const loading = window.AgentMonitorPivot.init();
  if (requested.length !== 1 || requested[0].path !== "/api/sync-status") throw Error("queries crossed status barrier");
  pending.shift().resolve(status);
  await new Promise(resolve => setImmediate(resolve));
  const first = requested.slice();
  if (first.length !== 3) throw Error("independent requests were serialized");
  for (const call of pending.splice(0)) call.resolve(call.path === "/api/pivot" ? {dimensions: ["project"], rows: []}
    : call.path === "/api/pivot-filters" ? {machine: ["selected"]} : status);
  await new Promise(resolve => setImmediate(resolve));
  for (const call of pending.splice(0)) call.resolve(status);
  await loading;
  process.stdout.write(JSON.stringify({first, selected: qs("#machine-filter").value, ready: qs("#pivot-status").textContent}));
})().catch(e => {console.error(e); process.exit(1);});
''')
        self.assertEqual([item["path"] for item in result["first"]],
                         ["/api/sync-status", "/api/pivot-filters", "/api/pivot"])
        self.assertEqual(result["first"][2]["query"]["machine"], "selected")
        self.assertEqual(result["selected"], "selected")
        self.assertEqual(result["ready"], "当前日期与筛选范围内无记录")

    def test_statistics_polling_ignores_quota_only_but_default_observes_it(self):
        result = self.run_browser(r'''
const fs = require("fs");
global.window = {location: {origin: "http://test"}};
global.document = {readyState: "loading", addEventListener() {}, querySelector() {return null;}};
const schedule = global.setTimeout;
global.setTimeout = (fn, ms) => ms === 2000 ? (fn(), 1) : schedule(fn, ms);
let replies = [];
global.fetch = async url => ({ok: true, json: async () =>
  url.pathname === "/api/runtime-context" ? {statistics_source: "local"} :
  url.pathname === "/api/timezone" ? {timezone: "UTC"} : replies.shift()});
require('./web/app.js')();
function status(quota, gen, syncing) {return {instance_id: "one", syncing,
  machines: [{name: "one", admitted: true, generation_id: gen}], quota_refresh: {requested: quota}};}
(async () => {
  const counts = [];
  for (const includeQuota of [false, true]) {
    replies = [status(2, "old", true), status(2, "new", false)];
    let count = 0;
    await window.AgentMonitor.waitForSyncTerminal(status(1, "old", true), {includeQuota, onProgress: async () => count++});
    counts.push(count);
  }
  process.stdout.write(JSON.stringify(counts));
})().catch(e => {console.error(e); process.exit(1);});
''')
        self.assertEqual(result, [1, 2])

    def run_browser(self, script):
        result = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def setUp(self):
        reset_collection()
        self.addCleanup(reset_collection)

    def test_collector_busy_keeps_contact_without_claiming_a_new_observation(self):
        deferred = agent_monitor.collection.sync_process.Outcome(False, "采集锁正在使用", {"kind": "collector_busy"})
        contacted = "2026-09-28T00:00:00Z"
        finished = "2026-09-28T00:02:59Z"
        later = agent_monitor.collection.sync_process.Outcome(True)

        def collect(*, on_complete, **kwargs):
            on_complete("slow", deferred)
            observed = server.COLLECTION.snapshot()["observations"]["slow"]
            self.assertEqual((observed["contact_status"], observed["last_attempt_outcome"]), ("reachable", "collector_busy"))
            clock.return_value = finished
            on_complete("later", later)
            return {"slow": deferred, "later": later}
        with mock.patch("agent_monitor.collection.sync_process.sync_all", side_effect=collect), \
                mock.patch.object(server.COLLECTION, "remember_accounts"), \
                mock.patch("agent_monitor.http_server.hub.enabled", return_value=True), \
                mock.patch("agent_monitor.collection.utc_timestamp", return_value=contacted) as clock:
            server.COLLECTION.run_round(("slow", "later"))
        observed = server.COLLECTION.snapshot()["observations"]["slow"]
        self.assertEqual((observed["contact_status"], observed["last_attempt_outcome"]), ("reachable", "collector_busy"))
        self.assertEqual(observed["last_attempt_ts"], contacted)
        self.assertEqual(observed["last_successful_contact_ts"], contacted)
        self.assertEqual(server.COLLECTION.snapshot()["observations"]["later"]["last_attempt_ts"], finished)

    def test_sync_stages_follow_the_same_source_in_progress_and_at_completion(self):
        coordinator = server.COLLECTION
        outcome = agent_monitor.collection.sync_process.Outcome
        sources = ("office-7", "field", "local")
        stamp = "2026-09-28T00:00:00Z"
        current = [SimpleNamespace(host=name, db_path=name, meta={"published_at": stamp})
                   for name in sources]
        records = [SimpleNamespace(machine=SimpleNamespace(name=item.host, is_self=item.host == "local"),
                                   current=item, admitted=True, never=False, exclusion_reason=None)
                   for item in current]
        admission = SimpleNamespace(records=records, admitted=current,
                                    config=SimpleNamespace(machines=[item.machine for item in records]))

        def rows():
            status = coordinator.status(admission=admission)
            return {row["name"]: row for row in status["machines"]}

        def run(results):
            progress = {}

            def collect(*, on_complete, quota_refresh, **kwargs):
                self.assertFalse(quota_refresh)
                for name, result in results.items():
                    on_complete(name, result)
                    progress[name] = rows()[name]
                return results

            with mock.patch("agent_monitor.collection.sync_process.sync_all", side_effect=collect):
                coordinator.run_round(sources)
            self.assertEqual(progress, rows())
            return progress

        def failure(stage):
            return outcome(False, "same transport error", {"stage": stage, "returncode": 255,
                                                           "detail": "not for the dashboard"})

        with mock.patch.object(coordinator, "remember_accounts"), \
                mock.patch("agent_monitor.collection.hub.enabled", return_value=True), \
                mock.patch("agent_monitor.snapshots.statistics_snapshot.read_metadata",
                           return_value={"observed_at": stamp, "scan_complete": False}):
            first = run({"office-7": failure("remote_prepare"), "field": failure("transfer"),
                         "local": outcome(True)})
            self.assertEqual(first["office-7"]["failure_stage"], "remote_prepare")
            self.assertEqual(first["field"]["failure_stage"], "transfer")
            self.assertFalse(coordinator.status(admission=admission)["scheduled_sync"])
            coordinator._scheduler = mock.Mock(is_alive=lambda: True)
            self.assertTrue(coordinator.status(admission=admission)["scheduled_sync"])
            self.assertEqual(first["field"]["last_successful_contact_ts"], stamp)
            self.assertNotIn("not for the dashboard", json.dumps(first))
            records.reverse()
            second = run({"local": failure("local_export"), "field": failure("remote_export"),
                          "office-7": outcome(True)})
            self.assertIsNone(second["office-7"].get("failure_stage"))
            self.assertFalse(second["office-7"]["statistics"]["scan_complete"])
            self.assertEqual(second["field"]["failure_stage"], "remote_export")
            self.assertEqual(second["local"]["failure_stage"], "local_export")
            last = run({"field": failure("snapshot_admission"), "local": failure("private-path"),
                        "office-7": outcome(False, "busy", {"stage": "remote_export", "kind": "collector_busy"})})
            self.assertEqual(last["field"]["failure_stage"], "snapshot_admission")
            self.assertIsNone(last["office-7"].get("failure_stage"))
            self.assertIsNone(last["local"].get("failure_stage"))
            self.assertNotIn("private-path", json.dumps(last))
            coordinator.stop()
            self.assertFalse(coordinator.status(admission=admission)["scheduled_sync"])

    def test_hub_interval_is_start_to_start_even_after_a_slow_or_failed_round(self):
        server.COLLECTION._state.update(started_at="2026-09-28T00:00:00Z", completed_at="2026-09-28T00:01:10Z")
        with mock.patch("agent_monitor.http_server.hub.enabled", return_value=True), mock.patch("agent_monitor.http_server.hub.interval", return_value=120):
            for seconds, expected in ((119, False), (120, True), (180, True)):
                now = datetime.fromtimestamp(1790553600 + seconds, timezone.utc)
                self.assertEqual(server.COLLECTION.automatic_due(now), expected)
            server.COLLECTION._state["running"] = True
            self.assertFalse(server.COLLECTION.automatic_due(now))

    def test_sync_reports_fast_machine_before_slow_machine_finishes(self):
        release = threading.Event()
        fast_reported = threading.Event()
        machines = [SimpleNamespace(name="fast"), SimpleNamespace(name="slow")]
        def collect(machine, **kwargs):
            if machine.name == "slow":
                self.assertTrue(release.wait(2))
            return SimpleNamespace(host=machine.name)
        def completed(name, result):
            if name == "fast":
                fast_reported.set()
        with mock.patch("agent_monitor.snapshots.sync.load_machine_config", return_value=SimpleNamespace(machines=machines)), mock.patch("agent_monitor.snapshots.sync.sync_machine", side_effect=collect):
            thread = threading.Thread(target=lambda: sync.sync_all(on_complete=completed))
            thread.start()
            try:
                self.assertTrue(fast_reported.wait(1))
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_statistics_progress_uses_cached_quota_and_request_stays_pending(self):
        events = []
        server.COLLECTION._state.update(running=True, round_quota_refresh=True, round_refresh=1,
                                  refresh_requested=1, pending_machines=("fast", "slow"),
                                  statistics_pending=("fast", "slow"), phase="statistics")
        def collect(*, quota_refresh, progressive, on_complete, on_statistics, collection_max_age):
            events.append(quota_refresh)
            self.assertEqual(collection_max_age, server.hub.interval())
            self.assertFalse(progressive)
            self.assertEqual(server.COLLECTION._state["refresh_completed"], 0)
            self.assertEqual(server.COLLECTION._state["phase"], "statistics")
            result = agent_monitor.collection.sync_process.Outcome(True)
            on_statistics("fast", result)
            self.assertIn("fast", server.COLLECTION._state["pending_machines"])
            self.assertNotIn("fast", server.COLLECTION._state["statistics_pending"])
            on_complete("fast", result)
            self.assertNotIn("fast", server.COLLECTION._state["pending_machines"])
            self.assertIn("slow", server.COLLECTION._state["pending_machines"])
            failed = agent_monitor.collection.sync_process.Outcome(False, "offline")
            on_complete("slow", failed)
            self.assertEqual(server.COLLECTION._state["phase"], "quota")
            self.assertEqual(server.COLLECTION._state["refresh_completed"], 0)
            return {"fast": result, "slow": failed}
        with mock.patch("agent_monitor.collection.sync_process.sync_all", side_effect=collect), mock.patch("agent_monitor.http_server.COLLECTION.remember_accounts"), mock.patch("agent_monitor.http_server.hub.enabled", return_value=True):
            server.COLLECTION.run_round(("fast", "slow"))
        self.assertEqual(events, [False])
        self.assertEqual(server.COLLECTION._state["refresh_completed"], 1)
        self.assertFalse(server.COLLECTION._state["running"])
        self.assertEqual(server.COLLECTION._state["observations"]["fast"]["last_attempt_outcome"], "success")
        self.assertEqual(server.COLLECTION._state["observations"]["slow"]["last_attempt_outcome"], "failure")
        self.assertEqual(server.COLLECTION._state["observations"]["slow"]["reason"], "offline")

    def test_browser_rereads_each_new_generation_before_terminal_and_stops_on_navigation(self):
        script = r'''
const fs = require("fs");
global.window = { location: { origin: "http://test" } };
global.document = { readyState: "loading", addEventListener() {}, querySelector() { return null; } };
const schedule = global.setTimeout;
global.setTimeout = (fn, ms) => ms === 2000 ? (fn(), 1) : schedule(fn, ms);
let replies = [];
global.fetch = async url => ({ok: true, json: async () =>
  url.pathname === "/api/runtime-context" ? {statistics_source: "local"} :
  url.pathname === "/api/timezone" ? {timezone: "UTC"} : replies.shift()});
require('./web/app.js')();
function status(id, running) { return {instance_id: "one", syncing: running,
  refresh_requested: 1, refresh_completed: running ? 0 : 1,
  machines: [{name: "fast", admitted: true, generation_id: id}]}; }
(async () => {
  const seen = [];
  replies = [status("new", true), status("new", true), status("last", false)];
  await window.AgentMonitor.waitForSyncTerminal(status("old", true), {
    onProgress: async s => seen.push([s.machines[0].generation_id, s.syncing]),
  });
  replies = [status("ignored", true)];
  await window.AgentMonitor.waitForSyncTerminal(status("old", true), {
    isCurrent: () => false, onProgress: () => { throw Error("stale page write"); },
  });
  process.stdout.write(JSON.stringify({seen, unread: replies.length}));
})().catch(e => { console.error(e); process.exit(1); });
'''
        result = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"seen": [["new", True], ["last", False]], "unread": 1})

    def test_manual_refresh_rejects_status_failure_without_claiming_completion(self):
        result = self.run_browser(r'''
const fs = require("fs");
global.window = {location: {origin: "http://test"}};
global.document = {readyState: "loading", addEventListener() {}, querySelector() {return null;}};
const schedule = global.setTimeout;
global.setTimeout = (fn, ms) => ms === 2000 ? (fn(), 1) : schedule(fn, ms);
global.fetch = async url => {
  if (url.pathname === "/api/sync-status") throw Error("network failure");
  return {ok: true, json: async () => ({instance_id: "one", syncing: true,
    refresh_requested: 1, refresh_completed: 0, machines: []})};
};
require('./web/app.js')();
window.AgentMonitor.refreshStatistics().then(() => {
  throw Error("incomplete refresh resolved");
}, error => process.stdout.write(JSON.stringify(error.message)));
''')
        self.assertIn("同步状态不可用", result)

    def test_sessions_follow_generations_and_clamp_a_shrinking_page(self):
        result = self.run_browser(BROWSER_NODES + r'''
// Date grouping for time order has its own tests; this checks flat pagination.
qs("#sort").value = "cost";
let timer, count = 101, statusReads = 0;
const timeouts = [], reads = [];
window.setInterval = (fn, ms) => { timer = fn; return 1; };
const schedule = global.setTimeout;
global.setTimeout = (fn, ms) => {
  if (ms !== 2000) return schedule(fn, ms);
  timeouts.push(ms);
  fn();
  return 1;
};
global.fetch = async url => {
  let payload = {};
  if (url.pathname === "/api/sessions") {
    reads.push({query: url.search, statusReads});
    payload = Array.from({length: count}, (_, n) => ({session_id: String(n), agent_id: "codex",
      project: "/repo", model: "model", started_at: "2026-09-28T01:00:00Z",
      tokens: 1, usage_events: 1, cost_usd: 1, estimated: false}));
  }
  if (url.pathname === "/api/sync-status") {
    statusReads++;
    payload = {instance_id: "one", syncing: statusReads < 3, machines: [
      {name: "fast", admitted: true, generation_id: statusReads === 1 ? "old" : "new"}]};
  }
  return {ok: true, json: async () => payload};
};
require('./web/app.js')();
(async () => {
  await window.AgentMonitor.initSessions();
  nodes["#page-next"].listeners.click();
  const before = nodes["#page-status"].textContent;
  count = 1;
  await timer();
  process.stdout.write(JSON.stringify({before, after: nodes["#page-status"].textContent,
    count: nodes["#session-count"].textContent, timeouts,
    progressive: reads.some(r => r.statusReads === 2 && r.query.includes("sync=0"))}));
})().catch(e => {console.error(e); process.exit(1);});
''')
        self.assertEqual(result["timeouts"], [2000, 2000])
        self.assertTrue(result["progressive"])
        self.assertEqual(result["before"], "第 101–101 条，共 101 条")
        self.assertEqual(result["after"], "第 1–1 条，共 1 条")
        self.assertEqual(result["count"], "1 个会话")






BROWSER_NODES = r'''
const fs = require("fs");
function node() {
  const n = {children: [], listeners: {}, value: "", textContent: "", className: "", dataset: {},
    style: {}, parentElement: {},
    options: [{textContent: "All", cloneNode: node}],
    addEventListener(k, fn) {this.listeners[k] = fn;}, setAttribute() {},
    appendChild(child) {this.children.push(child);},
    removeChild(child) {this.children.splice(this.children.indexOf(child), 1);},
    cloneNode: node, querySelector() {return null;}, get firstChild() {return this.children[0];}};
  let html = "";
  Object.defineProperty(n, "innerHTML", {get() {return html;}, set(v) {html = v; this.children = [];}});
  return n;
}
const nodes = {};
function qs(selector) {return nodes[selector] ||= node();}
qs("#range").value = "30d";
qs("#sort").value = "time";
global.window = {location: {origin: "http://test", pathname: "/sessions", search: ""},
  history: {replaceState() {}}, addEventListener() {}};
global.document = {readyState: "loading", hidden: false, addEventListener() {},
  querySelector: qs, querySelectorAll() {return [];}, createElement: node,
  createTextNode(text) {return {textContent: text};}};
'''
