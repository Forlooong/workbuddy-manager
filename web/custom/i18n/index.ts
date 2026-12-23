import type {Locale} from '@/lib/i18n/config';
import zhCN from './zh-CN.json';
import zhTW from './zh-TW.json';
import en from './en.json';
import ja from './ja.json';
import ko from './ko.json';

const labels: Record<Locale, typeof zhCN> = {'zh-CN': zhCN, 'zh-TW': zhTW, en, ja, ko};

export function withCreditLabels<T extends {keys: object}>(locale: Locale, base: T) {
  return {...base, keys: {...base.keys, ...labels[locale]}};
}
