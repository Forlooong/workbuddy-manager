'use client';

import type {ApiKey} from '@/lib/types';
import {fmtDateTime} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';

type Credit = Pick<ApiKey, 'daily_quota_credit' | 'daily_used_credit' | 'daily_reset_at'>;

export function dailyCreditExhausted(k: Credit) {
  return !!k.daily_quota_credit && (k.daily_used_credit ?? 0) >= k.daily_quota_credit;
}

export function DailyCreditUsage({item: k}: {item: Credit}) {
  const t = useT();
  if (!k.daily_quota_credit) return null;
  return (
    <span
      className={`text-[10px] ${dailyCreditExhausted(k) ? 'text-red-600 dark:text-red-400' : 'text-muted-foreground'}`}
      title={t('keys.dailyCreditReset', {at: fmtDateTime(k.daily_reset_at)})}
    >
      {t('keys.dailyCreditUsed', {used: String(k.daily_used_credit ?? 0), quota: String(k.daily_quota_credit)})}
    </span>
  );
}

export function DailyCreditEditor({editing, value, onChange}: {
  editing: Credit | null;
  value: string;
  onChange: (value: string) => void;
}) {
  const t = useT();
  return (
    <div className="space-y-1.5 rounded-md border border-border/50 p-3">
      <Label htmlFor="daily-credit-quota" className="text-[11px] text-muted-foreground">{t('keys.dailyQuotaCredit')}</Label>
      <Input
        id="daily-credit-quota"
        type="number"
        min={0}
        step="any"
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      <p className="text-[11px] leading-4 text-muted-foreground">{t('keys.dailyQuotaCreditHint')}</p>
      {editing && !!editing.daily_quota_credit && (
        <p className="text-[11px] text-muted-foreground">
          {t('keys.dailyCreditUsed', {used: String(editing.daily_used_credit ?? 0), quota: String(editing.daily_quota_credit)})}
          {' · '}{t('keys.dailyCreditReset', {at: fmtDateTime(editing.daily_reset_at)})}
        </p>
      )}
    </div>
  );
}
