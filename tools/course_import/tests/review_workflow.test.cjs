const test = require('node:test');
const assert = require('node:assert/strict');
const W = require('../src/course_import/review_static_v2/workflow.js');

const makePage = (number, complete=false, needs_follow_up=false) => ({number, priority:100, categories:['empty'], review:{complete,needs_follow_up}});
const index = pages => ({documents:[{id:'d001',source:'course.pdf',pages}]});
const all = {status:'all',high:false,category:''};

test('element-completed pages leave the pending queue without a page-level technical label', () => {
  const data=index([makePage(1,true,true),makePage(2)]);
  assert.deepEqual(W.queue(data,{...all,status:'pending'}).map(W.key),['d001/p2']);
  assert.deepEqual(W.queue(data,{...all,status:'follow_up'}).map(W.key),['d001/p1']);
});
test('saving last item selects the old successor even after queue removal', () => {
  const before=W.queue(index([makePage(1),makePage(2),makePage(3)]),all);
  const after=W.queue(index([makePage(1,true),makePage(2),makePage(3)]),{...all,status:'pending'});
  assert.equal(W.nextKey(before,after,'d001/p1'),'d001/p2');
});
test('finishing final pending page produces no stale page selection', () => {
  const before=W.queue(index([makePage(1)]),all);
  assert.equal(W.nextKey(before,[],'d001/p1'),null);
});
test('all and follow-up lists end without cycling through reviewed pages', () => {
  const pages=W.queue(index([makePage(1,true,true),makePage(2,true,true)]),all);
  assert.equal(W.nextKey(pages,pages,'d001/p2'),null);
});
test('pending list can return to an earlier skipped page', () => {
  const before=W.queue(index([makePage(1),makePage(2)]),all);
  const after=W.queue(index([makePage(1),makePage(2,true)]),{...all,status:'pending'});
  assert.equal(W.nextKey(before,after,'d001/p2',true),'d001/p1');
});
test('totals use actual review state and remain numeric without legacy count fields', () => {
  assert.deepEqual(W.totals(index([makePage(1,true,true),makePage(2,true),makePage(3)])),{pages:3,checked:2,followUp:1});
  assert.deepEqual(W.totals({documents:[{pages:[{number:1}]}]}),{pages:1,checked:0,followUp:0});
});
test('scope filters never imply completion or automatically approve unflagged pages', () => {
  const data=index([{number:1,priority:0,categories:['no_rule_flags'],review:{complete:false}},makePage(2)]);
  assert.equal(W.queue(data,{...all,high:true}).length,1);
  assert.equal(W.queue(data,{...all,status:'pending'}).length,2);
  assert.equal(W.totals(data).checked,0);
});
