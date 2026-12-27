import { observationPrivacy } from './observation_privacy';
import type { EffectiveDwellTracker } from './dwell';
import { captureContext, scrollProgress } from './page_evidence';
import { canonicalizeUrl } from './sanitizer';
import type { ArticleEstimate, BrowserRawEvent, ReadingBoundary } from './types';

// Count the text we actually extracted. Markdown destinations, punctuation and
// formatting are not words. Keep the units distinct for multilingual documents.
export function readingLength(markdown: string) {
  const text = markdown.replace(/\]\([^\n()]*\)/g, ']').replace(/https?:\/\/\S+/gi, '');
  return {
    han_chars: text.match(/\p{Script=Han}/gu)?.length ?? 0,
    latin_words: text.match(/[\p{Script=Latin}\d]+(?:['’-][\p{Script=Latin}\d]+)*/gu)?.length ?? 0,
  };
}

const MIN_VISIT_MS = 1000;
const CHECKPOINT_MS = 60_000;

// Mark bins occupied by a settled viewport, never the gap jumped by a scroll.
// This is a page estimate, not a claim that the reader read these paragraphs.
export class ReadingProgress {
  estimate?: ArticleEstimate;
  private bins = new Uint8Array(100);
  private covered = 0;
  private lastHeight = 0;
  private saved = 0;
  private savedAt = 0;
  private focusCount = 0;
  private since = 0;
  private settledAt = 0;

  resume(at: number) {
    this.since = this.settledAt = at;
    this.focusCount++;
  }

  moved(at: number) { this.settledAt = at; }

  sample(at: number, viewport: number, height: number, top: number) {
    if (at - this.settledAt < 600 || at < this.since ||
        scrollProgress(viewport, height, top) === null) return;
    if (Math.abs(height - this.lastHeight) > this.lastHeight * 0.1) {
      this.bins.fill(0);
      this.covered = 0;
      this.lastHeight = height;
    }
    const first = Math.max(0, Math.floor(100 * top / height));
    const end = Math.min(100, Math.ceil(100 * (top + viewport) / height));
    for (let i = first; i < end; i++) {
      if (!this.bins[i]) {
        this.bins[i] = 1;
        this.covered++;
      }
    }
  }

  checkpointDue(total: number) { return total - this.saved >= CHECKPOINT_MS; }

  observe(params: {
    tracker: EffectiveDwellTracker; url: string; visit: string; nextSeq: () => number;
    at: number; reason: ReadingBoundary; scrollable: boolean;
  }): BrowserRawEvent | null {
    const { tracker, url, visit, at, reason, scrollable } = params;
    const total = Math.round(tracker.getDwellMs(at));
    if (total < MIN_VISIT_MS || total <= this.saved || at < this.savedAt ||
        (reason === 'checkpoint' && !this.checkpointDue(total))) return null;

    this.saved = total;
    this.savedAt = at;
    const parent = 'mv3:' + visit;
    const norm = canonicalizeUrl(url).split('?')[0];
    const { tStart, tEnd } = tracker.getBounds(at);
    return {
      source: 'browser', kind: 'reading_progress', actor: 'self',
      t_start: tStart, t_end: Math.max(tEnd, tStart),
      content: { title: '', text: '', url: norm, url_norm: norm },
      context: {
        ...captureContext(url, visit, params.nextSeq()), boundary: reason,
        parent_source_id: parent, word_count: 0, content_source: 'none', curation_tier: 'raw',
        scrollable, scroll_depth: tracker.getScrollDepth(), dwell_ms: total,
        focus_count: Math.max(1, this.focusCount),
        ...(this.estimate && this.estimate.observed_at_ms <= at ? { article_estimate: this.estimate } : {}),
        ...(scrollable && this.covered ? { viewport_coverage: this.covered / 100 } : {}),
      },
      // One mutable projection, with each observation retained in the append-only log.
      provenance: { connector: 'browser-mv3', locator: norm, source_id: parent + '#reading' },
      privacy: observationPrivacy(),
    };
  }
}
