import {BEIJING_TIME_ZONE, beijingDayKey} from '../custom/time/calendar.js';

export {BEIJING_TIME_ZONE, beijingDayKey};

export function beijingHour(date: Date = new Date()): number {
  return Number(new Intl.DateTimeFormat('en-GB', {
    timeZone: BEIJING_TIME_ZONE, hour: '2-digit', hourCycle: 'h23',
  }).format(date));
}

export function nextBeijingHour(hour: number, now: number = Date.now()): number {
  let target = Date.parse(`${beijingDayKey(new Date(now))}T${String(hour).padStart(2, '0')}:00:00+08:00`);
  if (target <= now) target += 86400000;
  return target;
}
