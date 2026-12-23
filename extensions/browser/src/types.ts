export type ExtractorKind =
  | 'native_markdown'
  | 'defuddle'
  | 'readability'
  | 'spa_container'
  | 'json_ld'
  | 'dom_markdown'
  | 'dom_fallback';

export type ContentFormat = 'markdown' | 'plain_text';
export type PageAction = 'link_click' | 'button_click' | 'control_click' | 'scroll' | 'submit' | 'foreground';
export type ContentSource = 'dom' | 'native_document' | 'embedded_markdown' | 'alternate_markdown'
  | 'json_ld' | 'metadata' | 'empty' | 'selection' | 'none';

export interface Excerpt {
  text: string;
  kind: 'selection' | 'copy' | 'note';
  captured_at: number;
  context?: string;
}

export interface BrowserRawEvent {
  source: 'browser';
  kind: 'page_read' | 'excerpt' | 'page_pin' | 'page_activity';
  t_start: number;
  t_end: number;
  device_id?: string;
  actor: 'self';
  attention?: number;
  content: {
    title: string;
    url: string;
    url_norm: string;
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
    content_source?: ContentSource;
    content_observed_at_ms?: number;
    truncated?: boolean;
    original_chars?: number;
    duration_source?: 'foreground' | 'unknown';
    action?: PageAction;
    action_source?: 'trusted_event' | 'viewport' | 'focus_gate' | 'extension_command' | 'selection_observed';
    scrollable?: boolean;
    word_count: number;
    markdown_source_url?: string;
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
  browserLabel?: string;
}

export const DEFAULT_SETTINGS: ExtensionSettings = {
  hubUrl: 'http://127.0.0.1:8765',
  ownerToken: '',
  vaultExtensionToken: '',
  enabled: true,
  sidebarEnabled: true,
  recordActivity: false,
  minDwellMs: 30_000,
  blockedDomains: [],
  clipPrivacyTier: 'auto',
};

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
  lastWordCount?: number;
  lastSkipReason?: string;
  contentSource?: ContentSource;
  truncated?: boolean;
  spooled?: boolean;
  scrollable?: boolean;
  operationCount?: number;
  copyCount?: number;
}
