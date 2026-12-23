import assert from 'node:assert/strict';
import {beijingDayKey, beijingHour, nextBeijingHour} from './beijing-time.ts';
import {todayKeyLocal} from './usage-chart.ts';
import {groupExpiriesByDay} from './display-prefs.ts';

const midnight = new Date('2026-11-04T16:30:00Z');
assert.equal(beijingDayKey(midnight), '2026-11-05');
assert.equal(todayKeyLocal(midnight), '2026-11-05');
assert.equal(beijingHour(midnight), 0);
assert.equal(new Date(nextBeijingHour(4, midnight.getTime())).toISOString(), '2026-11-04T20:00:00.000Z');
assert.equal(new Date(nextBeijingHour(4, Date.parse('2026-11-04T20:00:00Z'))).toISOString(), '2026-11-05T20:00:00.000Z');
const rows = groupExpiriesByDay([
  {at: Date.parse('2026-11-04T16:30:00Z') / 1000, amount: 1},
  {at: Date.parse('2026-11-05T15:30:00Z') / 1000, amount: 2},
  {at: Date.parse('2026-11-05T16:00:00Z') / 1000, amount: 4},
]);
assert.deepEqual(rows.map(r => r.amount), [3, 4]);
assert.equal(beijingDayKey(new Date('2026-12-31T16:00:00Z')), '2027-01-01');
console.log(`Beijing calendar checks passed under ${process.env.TZ}`);
