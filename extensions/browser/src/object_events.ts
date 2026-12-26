import { observationPrivacy } from './observation_privacy';
import type { Session } from './feed';
import type { SemanticObject } from './object_semantics';
import { captureContext } from './page_evidence';
import { readingLength } from './reading';
import { canonicalizeUrl } from './sanitizer';
import type { BrowserRawEvent, Reaction } from './types';

export interface View {
  item: SemanticObject;
  seq: number;
  start: number;
  sampled: number;
  last?: number;
}

export type Evidence = NonNullable<BrowserRawEvent['context']['reaction_evidence']>;
type Kind = 'object_view' | 'object_action' | 'media_progress';

export class ObjectEvents {
  constructor(private session: Session) {}

  private event(kind: Kind, v: View, start: number, end: number): BrowserRawEvent {
    const { visit, url, seq, dwell } = this.session;
    const parent = 'mv3:' + visit;
    const norm = canonicalizeUrl(url).split('?')[0];
    const n = seq();
    const suffix = kind === 'object_view' ? '#object-' + v.seq :
      kind === 'object_action' ? '#interaction-' + n : '#media-' + n;
    const { item } = v;
    return {
      kind, source: 'browser', actor: 'self', t_start: start, t_end: end,
      content: { title: '', text: '', url: norm, url_norm: norm },
      context: {
        ...captureContext(url, visit, n), parent_source_id: parent, item_ref: item.ref,
        item_type: item.type, object_source: item.source, ...(item.url ? { item_url: item.url } : {}),
        ...(kind === 'object_view' ? {} : { view_seq: v.seq }),
        dwell_ms: Math.round(dwell()), scroll_depth: 0, word_count: 0,
        curation_tier: 'raw', content_source: 'none',
      },
      privacy: observationPrivacy(),
      provenance: { connector: 'browser-mv3', locator: norm, source_id: parent + suffix },
    };
  }

  view(v: View, now: number) {
    if (now < v.sampled || (v.last != null && now <= v.last)) return;
    const event = this.event('object_view', v, v.start, now);
    const { title, text, author, published, truncated } = v.item;
    const size = readingLength(text);
    Object.assign(event.context, {
      item_visible_ms: now - v.start, ...size, word_count: size.han_chars + size.latin_words,
      ...(published ? { item_published_at_ms: published } : {}),
      content_observed_at_ms: v.sampled, content_source: text ? 'dom' : 'none', truncated,
    });
    Object.assign(event.content, { title, text, author });
    this.session.emit(event);
    v.last = now;
  }

  action(view: View, at: number, now: number, action: Reaction, evidence: Evidence) {
    if (now < at || now - at > 10_000) return;
    const event = this.event('object_action', view, at, now);
    event.context.reaction = action;
    event.context.reaction_evidence = evidence;
    this.session.emit(event);
  }

  media(view: View, at: number, now: number, wall: number, played: number, duration: number) {
    const event = this.event('media_progress', view, at, now);
    const playback = Math.min(Math.round(wall), event.context.dwell_ms, now - at);
    if (playback <= 0 || Math.round(played) <= 0) return;
    event.context.playback_ms = playback;
    event.context.played_ms = Math.round(played);
    if (Number.isSafeInteger(duration) && duration > 0) event.context.duration_ms = duration;
    this.session.emit(event);
  }
}
