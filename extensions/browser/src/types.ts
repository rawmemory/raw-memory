export type ExtractorKind =
  | 'native_markdown'
  | 'defuddle'
  | 'readability'
  | 'readability_gfm'
  | 'dom_gfm'
  | 'spa_container'
  | 'json_ld'
  | 'dom_markdown'
  | 'dom_fallback';

export type ContentFormat = 'markdown' | 'plain_text';
export type PageAction = 'link_click' | 'button_click' | 'control_click' | 'scroll' | 'submit' | 'foreground';
export type ReadingBoundary = 'checkpoint' | 'hidden' | 'blur' | 'idle' | 'route' | 'pagehide' | 'suspended';
export type Reaction = 'like' | 'unlike' | 'save' | 'unsave' | 'repost' | 'unrepost'
  | 'upvote' | 'unupvote' | 'downvote' | 'undownvote' | 'follow' | 'unfollow';
export type ContentSource = 'dom' | 'native_document' | 'embedded_markdown' | 'alternate_markdown'
  | 'json_ld' | 'metadata' | 'empty' | 'selection' | 'none';

export interface Excerpt {
  text: string;
  kind: 'selection' | 'copy' | 'note';
  captured_at: number;
  context?: string;
}

export interface ArticleEstimate {
  han_chars: number;
  latin_words: number;
  truncated: boolean;
  observed_at_ms: number;
}

export interface BrowserRawEvent {
  source: 'browser';
  kind: 'page_read' | 'excerpt' | 'page_pin' | 'page_activity' | 'reading_progress' | 'content_note'
    | 'feed_view' | 'feed_reaction' | 'link_follow' | 'object_view' | 'object_action' | 'media_progress';
  t_start: number;
  t_end: number;
  device_id?: string;
  actor: 'self';
  attention?: number;
  content: {
    title: string;
    url: string;
    url_norm: string;
    source_url?: string;
    text: string;
    format?: ContentFormat;
    summary?: string;
    author?: string;
    site?: string;
    note?: string;
    excerpts?: Excerpt[];
  };
  context: {
    dwell_ms: number;
    scroll_depth: number;
    curation_tier: 'raw' | 'auto_curated' | 'pinned';
    format?: ContentFormat;
    extractor?: ExtractorKind;
    capture_method?: 'mv3';
    engine?: 'chromium';
    browser?: string;
    browser_source?: 'user_label';
    profile_ref?: string;
    tab_ref?: string;
    window_ref?: string;
    document_ref?: string;
    page_ref?: string;
    visit_id?: string;
    capture_seq?: number;
    boundary?: ReadingBoundary;
    focus_count?: number;
    article_estimate?: ArticleEstimate;
    viewport_coverage?: number;
    item_ref?: string;
    view_seq?: number;
    item_url?: string;
    item_published_at_ms?: number;
    item_visible_ms?: number;
    reaction?: Reaction;
    reaction_evidence?: 'ui_transition' | 'unconfirmed' | 'rolled_back';
    item_type?: 'post' | 'comment' | 'article' | 'product' | 'video' | 'audio';
    object_source?: 'permalink' | 'identifier' | 'local';
    played_ms?: number;
    playback_ms?: number;
    duration_ms?: number;
    clicked_at_ms?: number;
    from_visit?: string;
    from_page?: string;
    from_item?: string;
    navigation_source?: 'same_tab' | 'opener_tab';
    target_match?: 'href' | 'expanded';
    han_chars?: number;
    latin_words?: number;
    content_source?: ContentSource;
    content_observed_at_ms?: number;
    truncated?: boolean;
    original_chars?: number;
    duration_source?: 'foreground' | 'unknown';
    action?: PageAction | 'note';
    note_target?: 'page' | 'selection' | 'post';
    action_source?: 'trusted_event' | 'viewport' | 'focus_gate' | 'extension_command' | 'selection_observed';
    scrollable?: boolean;
    word_count: number;
    markdown_source_url?: string;
    capture_stage?: 'preview';
    capture_trigger?: 'implicit_dwell' | 'implicit_selection' | 'implicit_copy' | 'manual_pin' | 'active_selection';
    parent_source_id?: string;
    interactions?: {
      selection_count: number;
      copy_count: number;
      highlight_count: number;
    };
  };
  provenance: {
    connector: 'browser-mv3';
    source_id: string;
    locator: string;
  };
  privacy?: {
    tier?: 'local_only' | 'redacted' | 'shareable';
    device_bound?: boolean;
    locked?: boolean;
    pii_tags?: string[];
  };
}

export type ClipPrivacySetting = 'auto' | 'shareable' | 'local_only';

export interface ExtensionSettings {
  hubUrl: string;
  ownerToken: string;
  vaultExtensionToken?: string;
  enabled: boolean;
  sidebarEnabled: boolean;
  minDwellMs: number;
  blockedDomains: string[];
  clipPrivacyTier?: ClipPrivacySetting;
  recordActivity?: boolean;
  trackReading?: boolean;
  trackObjects?: boolean;
  trackFeed?: boolean;
  trackLinks?: boolean;
  aiSites?: string[];
  aiImages?: boolean;
  browserLabel?: string;
  readerSession?: string;
  readerDisclosure?: number;
  readerShare?: boolean;
}

export const DEFAULT_SETTINGS: ExtensionSettings = {
  hubUrl: 'http://127.0.0.1:8765',
  ownerToken: '',
  browserLabel: '',
  ...(!__READER_STORE__ && { vaultExtensionToken: '' }),
  enabled: true,
  sidebarEnabled: false,
  trackReading: true,
  trackObjects: false,
  trackFeed: true,
  trackLinks: true,
  aiSites: [],
  aiImages: false,
  recordActivity: false,
  minDwellMs: 30_000,
  blockedDomains: [],
  clipPrivacyTier: 'auto',
};

export const LOCAL_HUB = /^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$/i;

export function isLocalHubUrl(raw: unknown): boolean {
  if (typeof raw !== 'string') return false;
  const trimmed = raw.trim().replace(/\/$/, '');
  if (!LOCAL_HUB.test(trimmed)) return false;
  try {
    const parsed = new URL(trimmed);
    return (
      parsed.protocol === 'http:' &&
      parsed.pathname === '/' &&
      !parsed.search &&
      !parsed.hash &&
      !parsed.username &&
      !parsed.password
    );
  } catch {
    return false;
  }
}

export function isSafeLocalHubPageUrl(raw: unknown): boolean {
  if (typeof raw !== 'string' || !raw.trim()) return false;
  try {
    const parsed = new URL(raw.trim());
    return (
      parsed.protocol === 'http:' &&
      !parsed.username &&
      !parsed.password &&
      LOCAL_HUB.test(parsed.origin)
    );
  } catch {
    return false;
  }
}

// Missing keys are valid on an upgrade. A damaged opt-out or blocked list is
// never an instruction to collect with permissive defaults.
export function parseSettings(value: unknown): ExtensionSettings | null {
  if (value === undefined) return { ...DEFAULT_SETTINGS };
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const next = { ...DEFAULT_SETTINGS, ...value } as ExtensionSettings;
  if (![next.enabled, next.sidebarEnabled, next.recordActivity, next.trackReading, next.trackFeed, next.trackLinks, next.trackObjects, next.aiImages]
          .every(v => typeof v === 'boolean') ||
      !Array.isArray(next.aiSites) || !next.aiSites.every(v => typeof v === 'string') ||
      !Array.isArray(next.blockedDomains) || !next.blockedDomains.every(v => typeof v === 'string') ||
      (!__READER_STORE__ && typeof next.vaultExtensionToken !== 'string') ||
      ![next.ownerToken, next.browserLabel, next.hubUrl].every(v => typeof v === 'string') ||
      !['auto', 'local_only', 'shareable'].includes(next.clipPrivacyTier || '') ||
      !Number.isSafeInteger(next.minDwellMs) || next.minDwellMs < 0) return null;
  next.hubUrl = isLocalHubUrl(next.hubUrl)
    ? next.hubUrl.trim().replace(/\/$/, '')
    : DEFAULT_SETTINGS.hubUrl;
  return next;
}

export interface BatchPostResult {
  ok: boolean;
  eventId?: string;
  status?: string;
  activeHubUrl?: string;
  rejected?: boolean;
}

export interface ClipSelectionResult {
  ok: boolean;
  spooled?: boolean;
  sourceId?: string;
  eventId?: string;
  status?: string;
  activeHubUrl?: string;
  textPreview?: string;
  reason?: string;
  error?: string;
}

export interface RelatedItem {
  id: string;
  kind?: string;
  source?: string;
  title?: string;
  snippet?: string;
  project?: string;
  relation?: string | { reason?: string; anchor?: string };
  t_start?: number;
  episode_id?: string;
}

export interface RelatedResponse {
  items: RelatedItem[];
  hubOnline: boolean;
}

export interface ActiveTabReport {
  origin: string;
  url: string;
  title: string;
  observed_at_ms: number;
}

export interface PageLiveStatus {
  url: string;
  domain: string;
  dwellMs: number;
  scrollDepth: number;
  captured: boolean;
  excerptCount: number;
  blocked: boolean;
  relatedCount: number;
  hasSelection?: boolean;
  selectionPreview?: string;
  lastExtractor?: string;
  lastFormat?: ContentFormat;
  captureStage?: 'preview';
  lastWordCount?: number;
  lastSkipReason?: string;
  contentSource?: ContentSource;
  truncated?: boolean;
  spooled?: boolean;
  scrollable?: boolean;
  operationCount?: number;
  copyCount?: number;
}
