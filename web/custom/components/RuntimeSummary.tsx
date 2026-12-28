'use client';

import {useT} from '@/lib/i18n/provider';
import {fmtLatency, fmtNumber} from '@/lib/format';
import {http} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';

type Bucket = {
  count: number;
  first_token_p95: number | null;
  first_frame_p95: number | null;
  measured: number;
  hit_rate: number | null;
};
type Runtime = {
  long: Bucket;
  short: Bucket;
  missing: number;
  holds: number;
  maximum: number | null;
  outcomes: Record<string, number>;
  capped: boolean;
  audit: null | {day: string; checked: number; incomplete: number; mismatches: number};
  go: null | {
    gateway401: number;
    tasks429: number;
    source: string | null;
    wait: number;
    pause: number;
    cooled: number;
    coordination: boolean;
    schedule: Record<string, boolean>;
  };
};

export function RuntimeSummary() {
  const t = useT();
  const {values, errors, reload} = useAsyncAll(
    {runtime: async () => (await http.get<Runtime>('/api/logs/runtime')).data}, [],
  );
  useHeartbeat(() => void reload(), 60000);
  const d = values.runtime;
  if (errors.runtime) return (
    <button className="self-start text-xs text-amber-700 dark:text-amber-400" onClick={() => void reload()}>
      {t('keys.runtimeTitle')} · {t('state.partialFailed')}
    </button>
  );
  if (!d) return null;
  const {go, audit} = d;
  const flag = (v?: boolean) => v == null ? '—' : t(v ? 'keys.runtimeOn' : 'keys.runtimeOff');
  const alert = 'font-medium text-amber-700 dark:text-amber-400';
  const gap = audit && (audit.incomplete > 0 || audit.mismatches > 0);
  const latency = (v: number | null) => v == null ? '—' : fmtLatency(v);

  return (
    <section className="rounded-xl border px-4 py-3 text-xs tabular-nums">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <h2 className="text-sm font-semibold">{t('keys.runtimeTitle')}</h2>
        <span className="text-muted-foreground">{t('keys.runtimeRange')}</span>
        <span>{t('keys.runtimeHeld')} {d.holds}</span>
        <span className={d.missing ? alert : ''}>{t('keys.runtimeMissing')} {d.missing}</span>
        <span className={gap ? alert : ''}>
          {t('keys.runtimeAudit')} {audit?.day} {gap
            ? t('keys.runtimeMismatch') + ' ' + audit.mismatches + ' · ' + t('keys.runtimeGap') + ' ' + audit.incomplete
            : t(audit?.checked ? 'keys.runtimeMatch' : 'keys.runtimeNoData')}
        </span>
      </div>
      <div className="mt-3 grid min-w-0 gap-5 xl:grid-cols-[1.3fr_1fr]">
        <div className="min-w-0">
          <div className="mb-2 grid grid-cols-2 gap-4 sm:hidden">
            {[d.long, d.short].map((b, i) => (
              <div key={i} className="min-w-0 space-y-1">
                <p className="font-medium">{t(i ? 'keys.runtimeShort' : 'keys.runtimeLong')}</p>
                {[
                  ['runtimeCount', fmtNumber(b.count)],
                  ['runtimeHits', b.hit_rate == null ? '—' : b.hit_rate + '%'],
                  ['runtimeFrame', latency(b.first_frame_p95)],
                  ['runtimeTTFT', latency(b.first_token_p95)],
                  ['runtimeSamples', fmtNumber(b.measured)],
                ].map(([key, value]) => (
                  <div key={key} className="flex flex-wrap items-baseline justify-between gap-x-1">
                    <span className="text-muted-foreground">{t(`keys.${key}`)}</span>
                    <span>{value}</span>
                  </div>
                ))}
              </div>
            ))}
          </div>
          <div className="hidden overflow-x-auto sm:block">
          <table className="w-full whitespace-nowrap text-right [&_td]:py-1 [&_td]:pl-3 [&_th]:pl-3 [&_th]:font-normal">
            <thead className="text-muted-foreground">
              <tr>
                <th className="!pl-0 text-left">{t('keys.runtimeContext')}</th>
                <th>{t('keys.runtimeCount')}</th><th>{t('keys.runtimeHits')}</th>
                <th>{t('keys.runtimeFrame')}</th><th>{t('keys.runtimeTTFT')}</th>
                <th>{t('keys.runtimeSamples')}</th>
              </tr>
            </thead>
            <tbody>
              {[d.long, d.short].map((b, i) => (
                <tr key={i}>
                  <td className="!pl-0 text-left">{t(i ? 'keys.runtimeShort' : 'keys.runtimeLong')}</td>
                  <td>{fmtNumber(b.count)}</td><td>{b.hit_rate == null ? '—' : b.hit_rate + '%'}</td>
                  <td>{latency(b.first_frame_p95)}</td><td>{latency(b.first_token_p95)}</td>
                  <td>{fmtNumber(b.measured)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          </div>
          <p className="mt-1 text-muted-foreground">
            {t('keys.runtimeMax')} {d.maximum == null ? '—' : fmtNumber(d.maximum)} Token · HTTP 2xx
            {d.capped && ' · ' + t('keys.runtimeCapped')}
          </p>
        </div>
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap gap-x-3 gap-y-1">
            <strong>{t('keys.runtimeGateway')}</strong>
            {go ? <>
              <span className="font-mono">Go {go.source ?? '—'}</span>
              <span>401 v{go.gateway401 ?? '—'} · 429 v{go.tasks429 ?? '—'}</span>
              <span className={!go.coordination ? alert : ''}>{t('keys.runtimeSync')} {flag(go.coordination)}</span>
            </> : <span className={alert}>{t('keys.runtimeUnknown')}</span>}
          </div>
          {go && <>
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-muted-foreground">
              <span>{t('keys.runtimeCheckin')} {flag(go.schedule.checkin)}</span>
              <span>{t('keys.runtimeKeepalive')} {flag(go.schedule.keepalive)}</span>
              <span className={go.schedule.activity ? alert : ''}>{t('keys.runtimeActivity')} {flag(go.schedule.activity)}</span>
              <span>{t('keys.runtimeTravel')} {flag(go.schedule.travel)}</span>
            </div>
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              <span className={go.pause ? alert : ''}>{t('keys.runtimeChatPause')} {go.pause ?? '—'}s</span>
              <span className={go.wait ? alert : ''}>{t('keys.runtimeTaskPause')} {go.wait ?? '—'}s</span>
              <span>{t('keys.runtimeCooled')} {go.cooled ?? '—'}</span>
            </div>
          </>}
        </div>
      </div>
      <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 border-t pt-2">
        <strong>{t('keys.runtimeStream')}</strong>
        {Object.entries(d.outcomes).map(([name, count]) => (
          <span key={name} className={['complete', 'unknown'].includes(name) ? '' : alert}>
            {t(`keys.outcome_${name}`)} {fmtNumber(count)}
          </span>
        ))}
      </div>
    </section>
  );
}
