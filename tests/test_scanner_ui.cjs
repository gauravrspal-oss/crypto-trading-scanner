'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/scanner.js'), 'utf8');
const nodes = new Map();
const elements = new Map();
const makeElement = () => ({
  style: {}, children: [],
  insertBefore(node, before) {
    this.children = this.children.filter(item => item !== node);
    const index = this.children.indexOf(before);
    this.children.splice(index < 0 ? this.children.length : index, 0, node);
    node.parentNode = this;
  },
  append(node) { this.insertBefore(node, null); },
});
const ctx = vm.createContext({
  nodes, tape: new Map(), retired: new Set(), filter: 'ready', reply: null, paused: false,
  snapshotHold: false, displayedCycle: null, WATCH_GRACE: 10, active: true, time: 104,
  el(id) {
    if (!elements.has(id)) elements.set(id, makeElement());
    return elements.get(id);
  },
  hms: String, countdown: String, connect() {}, shut() {}, graph() {},
  fmt(n) { return Number.isFinite(n) ? n.toString() : '—'; },
  key(row) { return [row.symbol, row.candle_close, row.direction].join('|'); },
  isReady(row) { return row.status === 'LONG READY' || row.status === 'SHORT READY'; },
  create() {
    const card = Object.fromEntries('a side badge quote age trend links levels entry stop target setup note pressure score volume atr'.split(' ').map(key => [key, makeElement()]));
    card.a.remove = () => {
      if (card.a.parentNode) card.a.parentNode.children = card.a.parentNode.children.filter(node => node !== card.a);
    };
    return card;
  },
});
const section = (from, to) => source.slice(source.indexOf('function ' + from), source.indexOf('function ' + to));
vm.runInContext('function now(){return time}\n' + section('guard', 'metric') + section('keepInReady', 'clearView'), ctx);

const limits = { against: .2, chase: .35, spread: .01, pullback: .5 };
const fresh = {
  symbol: 'BTCUSD', direction: 1, status: 'LONG READY', candle_close: 100, score: 90,
  price: 100, mean: 100, atr: 1, stop: 98, target: 103, checked: 101, quote_time: 101,
  bid: 99.98, ask: 100.02, high: 100.03, low: 99.95, expires: 111, decision_expires: 180,
  trend_15m: 'down', reasons: [],
};
const payload = (bullish, cycle = 1) => ({
  bullish, bearish: [], decision_cycle: cycle, next_decision_at: 180, asof: 104,
  round_trip_cost: .002, limits, running: false, error: null,
});
ctx.render(payload([fresh]));
const card = nodes.get('BTCUSD');
assert.equal(card.a.hidden, false);
assert.equal(card.trend.textContent, '15m trend: Down');
assert.equal(card.badge.textContent, 'READY');
assert.match(card.setup.textContent, /Entry band 99.8 – 100.35 · Est. net R\/R /);
assert.equal(card.levels.hidden, false);
assert.match(ctx.setupDetails({...fresh, direction:-1, stop:102, target:97}, 99.98, limits, .002),
             /Entry band 99.65 – 100.2 · Est. net R\/R /);

ctx.render(payload([{...fresh, status:'WAIT FOR ENTRY'}]));
assert.equal(card.a.hidden, true);
assert.equal(card.setup.textContent, '');
assert.equal(card.levels.hidden, true);
assert.match(ctx.el('empty').textContent, /No READY/);
ctx.filter = 'all';
ctx.display();
assert.equal(card.a.hidden, false);
assert.equal(card.badge.textContent, 'WATCHING');
ctx.render(payload([], 2));
assert.equal(card.badge.textContent, 'LAST SCAN');
assert.equal(card.levels.hidden, true);
ctx.filter = 'ready';
ctx.display();
assert.equal(card.a.hidden, true);
assert.match(ctx.el('empty').textContent, /Checking for fresh/);
console.log('Ready-only home, watch view, trend context, entry band, cost estimate, and stale-card tests passed.');
