// Shared by Next.js and the standalone Node calendar tests.
export const BEIJING_TIME_ZONE = 'Asia/Shanghai';

/** @param {Date} [date] */
export function beijingDayKey(date = new Date()) {
  return date.toLocaleDateString('sv-SE', {timeZone: BEIJING_TIME_ZONE});
}
