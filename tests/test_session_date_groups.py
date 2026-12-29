"""Date totals use complete filtered results; disclosures survive rerenders."""
import subprocess
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]

class SessionDateGroupsTests(unittest.TestCase):
    def test_date_totals_and_state(self):
        script = r'''
const fs=require('fs'), assert=require('assert');
function node() {return {children:[],dataset:{},attrs:{},listeners:{},_html:'',
set innerHTML(v){this._html=v;this.children=[];},get innerHTML(){return this._html;},
appendChild(v){this.children.push(v);return v;},setAttribute(k,v){this.attrs[k]=v;},
addEventListener(k,v){this.listeners[k]=v;},focus(){},querySelector(){return this.children[0]?.children[0];},querySelectorAll(){return this.children.filter(c=>c.className==='date-group');}};}
const ids=['#sessions-body','#session-list-panel','#clear-session-filters','#sort','#session-count','#page-status','#page-status-top','#page-prev','#page-next','#page-prev-top','#page-next-top'];
const nodes=Object.fromEntries(ids.map(id=>[id,node()]));nodes['#sort'].value='time';
global.document={readyState:'loading',addEventListener(){},querySelectorAll(){return [];},querySelector(s){return nodes[s]||null;},createElement(){return node();}};
global.window={location:{origin:'http://fixture.test',pathname:'/sessions',search:'?range=30d&page=9'},history:{replaceState(a,b,next){window.location.search=new URL(next,window.location.origin).search;}}};
require("./web/app.js")();
const ui=window.AgentMonitor, state=ui.sessionsView;
const row=(id,day,cost=1)=>({session_id:id,agent_id:'codex',machine:'fixture',project:'/fixture',started_at:'2026-10-01T01:00:00Z',ended_at:day+'T12:00:00Z',cost_usd:cost,tokens:10});
const rows=Array.from({length:105},(_,i)=>row(String(i),'2026-10-20'));
rows.push({...row('partial','2026-10-20',2),unpriced_records:1},row('unknown','2026-10-20',null),row('zero','2026-10-19',0),row('all-unknown','2026-10-18',null));
let groups=ui.sessionDateGroups(rows);
assert.equal(groups.length,3);assert.equal(groups[0].rows.length,107);assert.equal(groups[0].cost,107);assert.equal(groups[0].tokens,1070);assert.equal(groups[0].partial,true);
assert.equal(groups[1].cost,0);assert.equal(groups[1].partial,false);assert.equal(groups[2].cost,null);
assert.equal(ui.sessionDateGroups(rows.slice(0,2))[0].cost,2);
state.rows=rows;state.page=9;ui.renderSessions();
assert.equal(state.page,0);assert.equal(new URLSearchParams(window.location.search).get('page'),'0');
const heads=()=>nodes['#sessions-body'].children.filter(c=>c.className==='date-group'),visible=()=>nodes['#sessions-body'].children.filter(c=>c.className==='session-row');
assert(nodes['#session-count'].textContent.includes('3 个日期'));assert.equal(heads().length,3);assert.equal(visible().length,100);
assert.equal(nodes['#session-list-panel'].dataset.paginated,'false');assert.equal(nodes['#clear-session-filters'].hidden,true);
const more=nodes['#sessions-body'].children.find(c=>c.className==='session-day-more');more.children[0].children[0].listeners.click();assert.equal(visible().length,107);
assert(heads()[0].children[0].children[0].innerHTML.includes('部分未计价'));assert(heads()[2].children[0].children[0].innerHTML.includes('未知'));
heads()[0].children[0].children[0].listeners.click();assert.equal(visible().length,0);
ui.renderSessions();assert.equal(visible().length,0);
for(const sort of ['cost','tokens']) {nodes['#sort'].value=sort;state.rows=[...rows].reverse();ui.renderSessions();assert.equal(heads().length,0);assert.equal(nodes['#session-list-panel'].dataset.paginated,'true');assert.equal(visible().length,100);assert.equal(visible()[0].dataset.sessionId,'all-unknown');}
nodes['#sort'].value='time';state.rows=rows;ui.renderSessions();assert.equal(visible().length,0);
heads()[1].children[0].children[0].listeners.click();assert.equal(visible().length,1);assert(visible()[0].innerHTML.includes('sort=time'));assert(visible()[0].innerHTML.includes('session=zero'));
nodes['#sessions-body']=node();ui.renderSessions();assert.equal(visible().length,1);
state.filters.agent='codex';state.rows=rows.slice(0,2);ui.renderSessions();assert(heads()[0].children[0].children[0].innerHTML.includes('2 个会话'));assert.equal(nodes['#session-count'].textContent,'找到 2 个匹配会话');
assert.equal(nodes['#clear-session-filters'].hidden,false);
const table=nodes['#session-list-panel'];
nodes['#sort'].value='cost';state.rows=rows;ui.renderSessions();
assert.equal(table.dataset.paginated,'true');assert.equal(nodes['#page-next-top'].disabled,false);
state.page=1;ui.renderSessions();assert.equal(visible().length,9);assert.equal(nodes['#page-prev'].disabled,false);
state.page=0;state.filters.project='/fixture';
const identityCell = i => visible()[i].innerHTML.split('class="project-cell">')[1].split('</td>')[0];
state.rows = [
  {...rows[0], title: 'Same'},
  {...rows[1], title: 'Same', project: '/other', ended_at: '2026-10-19T12:00:00Z'},
  {...rows[2], title: ''},
];
window.location.search='?range=custom&start=2026-10-20&end=2026-10-20';
ui.renderSessions();
assert.equal(table.dataset.paginated,'false');
assert(!identityCell(0).includes('<small>fixture</small>'));
assert(identityCell(1).includes('<small>other</small>'));
assert(visible()[2].innerHTML.includes('>无标题会话</a>'));
const recentUsage = i => visible()[i].innerHTML.match(/<td data-label="最近用量"[^>]*>([^<]*)</)[1];
assert(!recentUsage(0).includes('2026'));
assert(recentUsage(1).includes('2026'), 'keep the date if the record differs from the selected day');
state.filters.project='';window.location.search='?range=30d';ui.renderSessions();
assert(identityCell(0).includes('<small>fixture</small>'));
assert(recentUsage(0).includes('2026'));
// The visible filter supplies only its dimension. A uniform first page is not a filter.
state.rows = rows.slice(0, 2);
const sourceHeading = nodes['#session-source-heading'] = node();
const agent = nodes['#filter-agent'] = node(), machine = nodes['#filter-machine'] = node();
function checkSource(agentValue, machineValue, label, fragments) {
  agent.value = state.filters.agent = agentValue;
  machine.value = state.filters.machine = machineValue;
  ui.renderSessions();
  assert.equal(sourceHeading.hidden, !label, 'visibility of the source column');
  if (label) assert.equal(sourceHeading.textContent, label);
  const rowHtml = visible()[0].innerHTML;
  const beforeTitle = rowHtml.slice(0, rowHtml.indexOf('<td class="project-cell">'));
  assert.equal(beforeTitle.includes('<td'), !!label);
  if (label) assert(beforeTitle.includes('data-label="' + label + '"'));
  assert.equal(beforeTitle.includes('>codex<'), fragments.includes('agent'));
  assert.equal(beforeTitle.includes('>fixture<'), fragments.includes('machine'));
  assert(rowHtml.includes('session_agent=codex') && rowHtml.includes('session_machine=' + state.rows[0].machine));
}
checkSource('codex', 'fixture', '', []);
checkSource('codex', '', '机器', ['machine']);
checkSource('', 'fixture', 'Agent', ['agent']);
checkSource('', '', 'Agent · 机器', ['agent', 'machine']);
state.rows = [{...rows[0], machine:'other'}];
checkSource('codex', 'fixture', '机器', []);
assert(visible()[0].innerHTML.includes('>other<'));
nodes['#sort'].value = 'time'; state.rows = rows;
agent.value = state.filters.agent = 'codex'; machine.value = state.filters.machine = 'fixture';
ui.renderSessions();
assert.equal(heads()[0].children[0].colSpan, 4);

// A Grok fork and a Codex subagent share the same parent/child grouping.
nodes['#sort'].value = 'tokens';
for (const id of ['session-project','session-account','session-times','usage-model','usage-count',
                  'usage-clear','usage-status','usage-body','usage-prev','usage-next']) nodes['#'+id]=node();
for (const [provider, label] of [['grok','子会话'], ['codex','子代理'], ['kimi','子代理']]) {
  state.filters.agent = agent.value = provider;
  const root = {...rows[0], agent_id: provider, subagent_count: 1};
  state.rows = [root];
  ui.renderSessions();
  assert(identityCell(0).includes('含 1 个'+label), provider+' session list');
  const child = {...root, session_id: 'fork', parent_session_id: root.session_id};
  const content = node();
  ui.renderSessionDetail([{...child, timestamp: child.ended_at, input_tokens: 10}], content,
    undefined, {...root, executions: [{...root, is_main: true}, child]});
  assert(content.innerHTML.includes('<summary>主会话与'+label+'用量</summary>'), provider+' session detail');
  assert(content.innerHTML.includes('<td>'+label+'<details'), provider+' untitled child');
  assert(content.innerHTML.includes('父 ID：<code>'+root.session_id+'</code>'));
}
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
