/** Active history is deliberately narrower than passive page recognition.
 * Build destinations from a known origin and a validated thread path only. */
import { aiSession, aiSite, AI_HOSTS } from './ai_routes';

export const BACKFILL = {
  kimi: {label:'Kimi', home:/^\/(?:chat\/(?:new|history)?)?$/, path:/^\/chat\/[\w-]+$/},
  qwen: {label:'千问', home:/^\/(?:chat\/?)?$/, path:/^\/chat\/[\w-]+$/},
  yuanbao: {label:'腾讯元宝', home:/^\/(?:chat\/[\w-]{1,120})?$/, path:/^\/chat\/[\w-]{1,120}\/[\w-]+$/},
  doubao: {label:'豆包', home:/^\/(?:chat(?:\/new|\/)?)?$/, path:/^\/chat\/[\w-]+$/},
  'gemini-web': {label:'Gemini', home:/^\/app\/?$/, path:/^\/(?:app\/|(?:app\/)?gem\/[\w-]{1,120}\/)[\w-]+$/},
  'deepseek-web': {label:'DeepSeek', home:/^\/(?:a\/chat\/?)?$/, path:/^\/a\/chat\/s\/[\w-]+$/},
  'claude-web': {label:'Claude', home:/^\/(?:new|recents)?$/, path:/^\/chat\/[\w-]+$/},
};
export type OtherSite = keyof typeof BACKFILL;
export type HistorySite = OtherSite | 'chatgpt';
export const ALL_SITES: HistorySite[] = [
  'chatgpt', 'kimi', 'qwen', 'yuanbao', 'doubao', 'gemini-web', 'deepseek-web', 'claude-web',
];

export const siteHome = (site:HistorySite) => 'https://' + AI_HOSTS[site][0] + '/';
const reserved=/(?:^|\/)(?:share|shared|public|private|anonymous|temporary|temp|incognito|guest|settings|login|workbench)(?:\/|$)/i;
export function ordinaryQuery(site:OtherSite,u:URL) {
  return !u.search || (site==='kimi' && /^\?chat_enter_method=[a-z_]{1,30}$/i.test(u.search));
}
export function backfillPath(site:OtherSite, path:string) {
  if (typeof path !== 'string' || !BACKFILL[site].path.test(path)) return null;
  if (reserved.test(path)) return null;
  const id = aiSession(new URL(path,siteHome(site)).href);
  return id && id.length >= 8 && path.endsWith('/'+id) ? path : null;
}
export function backfillSite(raw:string):OtherSite|null {
  const key = aiSite(raw);
  if (!key || !Object.hasOwn(BACKFILL,key)) return null;
  const site = key as OtherSite;
  const u = new URL(raw);
  if (u.origin+'/' !== siteHome(site) || u.username || u.password || !ordinaryQuery(site,u) || u.hash) return null;
  if (reserved.test(u.pathname)) return null;
  return BACKFILL[site].home.test(u.pathname) || backfillPath(site,u.pathname) ? site : null;
}
