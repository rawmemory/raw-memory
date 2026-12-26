import { observationPrivacy } from './observation_privacy';
import { captureContext, pageRef } from './page_evidence';
import { canonicalizeUrl, isDomainBlocked } from './sanitizer';
import type { BrowserRawEvent } from './types';

interface Click {
  visit: string; page: string; item?: string; viewSeq?: number; url: string; tab: number;
  target: string; expanded?: string; at: number;
}

// Neither proximity nor matching URLs alone justify joining two visits. Keep
// the lead in volatile worker memory only. Missing or ambiguous evidence expires.
export class NavigationLeads {
  private leads: Click[] = [];

  add(lead: Click) {
    this.leads = this.leads.filter(c => lead.at - c.at < 12_000).slice(-31);
    this.leads.push(lead);
  }

  clear(tabId?: number) {
    this.leads = tabId === undefined ? [] : this.leads.filter(c => c.tab !== tabId);
  }

  take(tab: Pick<chrome.tabs.Tab, 'id' | 'openerTabId' | 'incognito'>, visit: string,
       url: string, blocked: string[], now: number): BrowserRawEvent | undefined {
    if (tab.incognito || tab.id === undefined || isDomainBlocked(url, blocked)) return;
    const ref = pageRef(url);
    this.leads = this.leads.filter(c => now >= c.at && now - c.at <= 12_000 && !isDomainBlocked(c.url, blocked));
    const matches = this.leads.filter(c => (tab.id === c.tab || tab.openerTabId === c.tab)
      && c.visit !== visit && (c.target === ref || c.expanded === ref));
    // Never consume an old lead later just because the same tab revisited a URL.
    this.leads = this.leads.filter(c => tab.id !== c.tab && !matches.includes(c));
    if (matches.length !== 1) return;
    const c = matches[0];
    const norm = canonicalizeUrl(url).split('?')[0];
    return {
      source: 'browser', kind: 'link_follow', actor: 'self', t_start: now, t_end: now,
      content: { url: norm, url_norm: norm, text: '', title: '', source_url: c.url },
      context: {
        ...captureContext(url, visit, 1), duration_source: 'unknown',
        parent_source_id: 'mv3:' + visit, word_count: 0, curation_tier: 'raw',
        content_source: 'none', dwell_ms: 0, scroll_depth: 0,
        clicked_at_ms: c.at, from_visit: c.visit, from_page: c.page,
        ...(c.item ? { from_item: c.item, view_seq: c.viewSeq } : {}),
        navigation_source: c.tab === tab.id ? 'same_tab' : 'opener_tab',
        target_match: c.target === ref ? 'href' : 'expanded',
      },
      provenance: { connector: 'browser-mv3', locator: norm, source_id: 'mv3:' + visit + '#follow' },
      privacy: observationPrivacy(),
    };
  }
}

/** Chromium may drain microtasks between trusted event listeners. Wait for
 * dispatch to finish before using the default action as a navigation lead.
 * The page can disappear before timers fire, so pagehide also flushes. */
export class PendingNavigation {
  private pending = new Set<() => void>();

  observe(event: MouseEvent, send: () => void) {
    if (event.defaultPrevented) return;
    const finish = () => {
      if (!this.pending.delete(finish)) return;
      clearTimeout(timer);
      if (!event.defaultPrevented && event.eventPhase === 0) send();
    };
    const timer = setTimeout(finish, 0);
    this.pending.add(finish);
  }

  flush() {
    for (const finish of this.pending) finish();
  }
}
