const assert = require("node:assert/strict");
const elements = new Map();
const qs = selector => {
  if (!elements.has(selector)) elements.set(selector, {textContent:"", innerHTML:"", value:"", hidden:false, addEventListener(){}, selectedOptions:[{textContent:"成本"}], style:{}, parentElement:{}, dataset:{}, scrollTop:0});
  return elements.get(selector);
};
const platform = {window:{location:new URL("http://fixture/sessions?range=all")}, document:{}};
const charts = require("../web/charts.js")({platform, qs, palette:["#2a78d6","#eb6834","#1baf7a","#eda100","#e87ba4"], OTHER_COLOR:"#ccc"});
const ids = ["claude-code", "codex", "grok", "kimi", "agy"];
assert.deepEqual(ids.map(charts.agentLabel), ["Claude Code", "Codex", "Grok", "Kimi Code", "Antigravity CLI"]);
const colors = ids.map(agentId => charts.dataset(agentId, [1], 0, {agentId}).borderColor);
assert.equal(new Set(colors).size, 5);
for (const [index, agentId] of ids.entries()) assert.equal(charts.dataset(agentId, [1], 99, {agentId}).borderColor, colors[index]);
const key = JSON.stringify(["grok", "work", "same-id"]);
assert.equal(charts.accountLabel(key), "Grok · work · same-id");
assert.equal(charts.accountLabel("unknown"), "归属未知");
const escapeHtml = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const sessions = require("../web/sessions.js")({platform, qs, qsa:()=>[], params:()=>new URLSearchParams(),
  ...charts, escapeHtml, formatDate:value=>String(value), dayKey:value=>String(value).slice(0,10),
  codexSessionAccountLabel:()=>"Codex account", replaceCurrentUrl(){}, collectionUrl:()=>"/collection"});
const metadata = {session_id:"empty", agent_id:"agy", title:"Native task", project:"~/work", model:null,
  started_at:"2026-12-28T12:00:00Z", ended_at:"2026-12-28T12:00:00Z", tokens:null, usage_events:null,
  cost_usd:null, estimated:false, usage_available:false, account:{name:"work",account_id:"id"}};
assert.equal(sessions.isValidSessionsPayload([metadata]), true);
assert.equal(sessions.isValidSessionsPayload([{...metadata,tokens:0}]), false);
assert.deepEqual(sessions.optionLabels("agent", ["grok","kimi","agy"]), ["Grok","Kimi Code","Antigravity CLI"]);
assert.equal(sessions.sessionDateGroups([metadata])[0].tokens, null);
const content = {innerHTML:""};
sessions.renderSessionDetail([], content, {}, metadata);
assert.equal(qs("#session-project").textContent, "Native task");
assert.equal(qs("#session-account").textContent, "账号：work · id");
assert.match(content.innerHTML, /费用与 Token 均未知/);
assert.doesNotMatch(content.innerHTML, /\$0|0 tokens|Claude/);
const entry = {timestamp:"2026-12-28T12:00:00Z", agent_id:"grok", session_id:"s", model:"fixture-model",
  project:"~/work", input_tokens:10, output_tokens:2, cache_read_tokens:3, cache_creation_tokens:0,
  usage_event_count:1, cost_usd:null, usage_quality:"observed"};
sessions.renderSessionDetail([entry], content, {expanded:new Set(),technical:new Set()}, {agent_id:"grok",account:{name:"work",account_id:"id"}});
assert.match(content.innerHTML, />Grok</);
assert.match(content.innerHTML, /当前记录均无法计价/);
assert.match(qs("#usage-body").innerHTML, /未知/);
const monitor = {...charts, qs, qsa:()=>[], params:()=>new URLSearchParams(), getRange:()=>"all", chart(){},
  categoryTick(){}, chartOptions:opts=>opts, dataset:charts.dataset, barValueLabels:()=>({}),
  shortText:value=>value, compactNumber:String};
const pivot = require("../web/pivot.js")(monitor);
const data = {dimensions:["day","agent"], rows:[{key:["2026-12-28","kimi"],value:null,cost_coverage:{known:0,unknown:1}}]};
assert.match(Object.values(pivot.chartData(data,"cost").labels)[0].text, /Kimi Code/);
pivot.renderRanking({dimensions:["account"],rows:[{key:[key],value:1,cost_coverage:{known:1,unknown:0}}]},"cost");
assert.match(qs("#group-ranking").innerHTML, /Grok · work · same-id/);
assert.match(qs("#group-ranking").innerHTML, /account=%5B%22grok%22/);
console.log("five agent labels/colors; metadata-only unknown values; account identity and drilldown; native detail rendering: passed");
