import { readFileSync } from 'node:fs';
import { delimiter } from 'node:path';

// Compile only local declarative recipes. Keep selector lists small and flat:
// no combinators, :has(), arbitrary attribute reads or executable expressions.
const selector = /^(?:(?:[a-z][a-z0-9-]*)(?:\.[\w-]+)?|\.[\w-]+)?(?:\[(?:data-testid|role|slot|itemprop)=[A-Za-z_][\w-]*\])?$/;
const route = /^\/(?:(?:[a-zA-Z0-9_-]+|:user|:id|:hex24|:key|:slug)(?:\/(?:[a-zA-Z0-9_-]+|:user|:id|:hex24|:key|:slug))*)?$/;
const keys = ['schema', 'name', 'hosts', 'routes', 'exclude', 'permalink', 'controls',
  'root', 'card', 'text', 'author', 'link', 'detailCard', 'detailIdAttribute', 'icons', 'semantic'];
const plain = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const selectors = s => typeof s === 'string' && s.length <= 160 &&
  s.split(',').length <= 6 && s.split(',').every(t => !!t && selector.test(t));
const action = key => ['like', 'save', 'repost', 'upvote'].includes(key);

function validIcon(triple) {
  if (!Array.isArray(triple) || triple.length !== 3 || !selectors(triple[0])) return false;
  const seen = new Set();
  for (const state of triple.slice(1)) {
    const ids = Array.isArray(state) ? state : [state];
    if (!ids.length || ids.length > 4) return false;
    for (const id of ids) {
      if (typeof id !== 'string' || !/^[\w-]{1,40}$/.test(id) || seen.has(id)) return false;
      seen.add(id);
    }
  }
  return true;
}

export function validateProfiles(profiles) {
  const hosts = new Set();
  if (profiles.length > 16) throw new Error('Too many feed profiles');
  for (const p of profiles) {
    if (!plain(p) || Object.keys(p).some(k => !keys.includes(k)) ||
        p.schema !== 1 || typeof p.name !== 'string' || p.name.length > 96 ||
        !Array.isArray(p.hosts) || !p.hosts.length || !Array.isArray(p.routes) || !p.routes.length ||
        !Array.isArray(p.exclude) || !plain(p.controls) ||
        !p.hosts.every(x => typeof x === 'string' && /^[a-z0-9.-]+\.[a-z]+$/.test(x)) ||
        !p.exclude.every(x => typeof x === 'string' && /^[\w-]+$/.test(x)) ||
        ![...p.routes, p.permalink].every(x => typeof x === 'string' && x.length <= 150 && route.test(x)) ||
        !p.permalink.split('/').some(t => [':id', ':hex24', ':key'].includes(t)) ||
        !Object.entries(p.controls).every(([key, pair]) =>
          action(key) && Array.isArray(pair) && pair.length === 2 && pair[0] !== pair[1] && pair.every(selectors)) ||
        ('semantic' in p && (!Array.isArray(p.semantic) || !p.semantic.every(action))) ||
        ('icons' in p && (!plain(p.icons) || !Object.entries(p.icons).every(([key, triple]) =>
          action(key) && validIcon(triple)))) ||
        ![p.root, p.card, p.text, p.author].every(selectors) ||
        ('link' in p && !selectors(p.link)) ||
        ('detailIdAttribute' in p && (!p.detailCard || typeof p.detailIdAttribute !== 'string' ||
          !/^[a-z][a-z0-9-]{0,26}-id$/.test(p.detailIdAttribute) ||
          !/\/:(?:id|hex24|key)$/.test(p.permalink))) ||
        ('detailCard' in p && (!selectors(p.detailCard) || !p.card.split(',').includes(p.detailCard)))) {
      throw new Error('Invalid browser observer profile');
    }
    for (const host of p.hosts) {
      if (hosts.has(host)) throw new Error('Overlapping browser observer hosts');
      hosts.add(host);
    }
  }
  return profiles;
}

export function loadProfiles(env) {
  const files = [env.RAW_MEMORY_FEED_PROFILE, ...(env.RAW_MEMORY_FEED_PROFILES || '').split(delimiter)].filter(Boolean);
  return validateProfiles(files.map(file => JSON.parse(readFileSync(file, 'utf8'))));
}
