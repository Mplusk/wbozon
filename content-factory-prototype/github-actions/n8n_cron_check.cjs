'use strict';
// Resolves the cron dependency from the actual n8n-nodes-base package.
const assert = require('node:assert/strict');
const {createRequire} = require('node:module');
const fromN8n = createRequire('/usr/local/lib/node_modules/n8n/node_modules/n8n-nodes-base/package.json');
const {CronTime} = fromN8n('cron');
const nightly = new CronTime('0 0 3 * * *', 'Europe/Moscow');
const next = nightly.getNextDateFrom(new Date('2026-11-28T23:59:00.000Z'), 'Europe/Moscow');
assert.equal(next.toUTC().toISO(), '2026-11-29T00:00:00.000Z');
console.log('PASS n8n cron library: 03:00 Europe/Moscow equals 00:00 UTC on fixture date');
