import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  buildFallbackActiveClipEvent,
  handleReportActiveTabMessage,
  postBatchToHub,
  reportActiveTabToHub,
  resetActiveTabStateForTest,
  revokeEventFromHub,
} from '../src/background';
import { fillFieldsInDocument } from '../src/blind_fill';
import {
  buildActiveClipEvent,
  buildExcerptEvent,
  clipActiveSelection,
  recordClipUndo,
  isSameDocumentAnchorOnlyChange,
  shouldEmitMarkdownUpgrade,
  SpaSettlementWatcher,
} from '../src/content';
import { EffectiveDwellTracker } from '../src/dwell';
import {
  extractCleanMarkdownFromRoot,
  extractPageArticle,
  extractPageArticleAsync,
  findSameOriginMarkdownAlternates,
} from '../src/extractor';
import {
  canonicalizeUrl,
  containsInlineSecret,
  extractDomain,
  isDomainBlocked,
  redactInlineSecrets,
  sanitizeActiveTabPayload,
  stableShortHash,
} from '../src/sanitizer';
import { EventSpool, type KeyValueStorage } from '../src/spool';
import { DEFAULT_SETTINGS, type BrowserRawEvent } from '../src/types';
import { VaultPairingStore } from '../src/vault_pairing';

function memoryStorage(): KeyValueStorage {
  const map = new Map<string, unknown>();
  return {
    async get(key) {
      return map.get(key);
    },
    async set(key, value) {
      map.set(key, value);
    },
  };
}

describe('URL sanitizer & domain firewall (Python anchors.py parity)', () => {
  it('strips www., normalizes http->https, strips tracking/auth tokens, and sorts params', () => {
    const norm = canonicalizeUrl(
      'http://www.GitHub.com/kepano//defuddle/?utm_source=x&b=2&token=secret123&a=1&fbclid=999&spm_id_from=333',
    );
    expect(norm).toBe('https://github.com/kepano/defuddle?a=1&b=2');
    expect(extractDomain('https://www.docs.python.org/3/')).toBe('docs.python.org');
  });

  it('blocks banking, SSO, password managers, localhost, and user-blocked domains', () => {
    expect(isDomainBlocked('http://127.0.0.1:8741/#/timeline')).toBe(true);
    expect(isDomainBlocked('https://accounts.google.com/signin')).toBe(true);
    expect(isDomainBlocked('https://my.1password.com/vault')).toBe(true);
    expect(isDomainBlocked('https://ebank.example.com/transfer')).toBe(true);
    expect(isDomainBlocked('https://internal.corp.io/doc', ['corp.io'])).toBe(true);
    expect(isDomainBlocked('https://github.com/BENZEMA216/context-instrumentality-project')).toBe(
      false,
    );
  });

  it('redacts inline API keys and private keys', () => {
    const cleaned = redactInlineSecrets('Use token sk-proj-abcdefghijklmnopqrstuvwxyz123456 safely');
    expect(cleaned).toContain('[REDACTED_SECRET]');
    expect(cleaned).not.toContain('sk-proj-abcdefghijklmnopqrstuvwxyz');
  });
});

describe('3-layer effective dwell tracker', () => {
  it('counts time only when visible AND focused AND userActive are simultaneously true', () => {
    const tracker = new EffectiveDwellTracker(
      { pageVisible: true, windowFocused: true, userActive: true },
      1000,
    );
    expect(tracker.update({ windowFocused: false }, 11_000)).toBe(10_000);
    expect(tracker.update({ windowFocused: true }, 51_000)).toBe(10_000);
    expect(tracker.update({ userActive: false }, 56_000)).toBe(15_000);
    expect(tracker.update({ userActive: true }, 116_000)).toBe(15_000);
    expect(tracker.update({ pageVisible: false }, 136_000)).toBe(35_000);
    expect(tracker.getDwellMs(200_000)).toBe(35_000);

    tracker.recordScrollDepth(0.8);
    expect(tracker.computeAttention(200_000, true)).toBeGreaterThan(0.5);
  });
});

describe('Append-only excerpt events (L0 immutability safe)', () => {
  it('emits unique deterministic excerpt source_ids linked to parent page_read', () => {
    const ev1 = buildExcerptEvent({
      url: 'http://www.example.com/guide/?utm_source=test',
      title: 'Guide',
      sessionKey: 'sess-1',
      excerpt: {
        text: 'Raw Memory keeps L0 append-only logs immutable.',
        kind: 'selection',
        captured_at: 1764200000000,
        context: 'Full paragraph context around immutable L0 logs.',
      },
      dwellMs: 42_000,
      scrollDepth: 0.65,
      attention: 0.72,
    });
    const ev2 = buildExcerptEvent({
      url: 'https://example.com/guide',
      title: 'Guide',
      sessionKey: 'sess-1',
      excerpt: {
        text: 'Second highlight copied later in the same session.',
        kind: 'copy',
        captured_at: 1764200050000,
      },
      dwellMs: 90_000,
      scrollDepth: 0.9,
      attention: 0.85,
    });
    expect(ev1.kind).toBe('excerpt');
    expect(ev1.content.url_norm).toBe('https://example.com/guide');
    expect(ev1.context.parent_source_id).toBe('mv3:sess-1');
    expect(ev1.provenance.source_id).not.toBe(ev1.context.parent_source_id);
    expect(ev1.provenance.source_id).not.toBe(ev2.provenance.source_id);
    expect(ev1.context.curation_tier).toBe('auto_curated');
    expect(stableShortHash('abc')).toBe(stableShortHash('abc'));
  });
});

describe('Offline event spool', () => {
  const sampleEvent = (id: string): BrowserRawEvent => ({
    source: 'browser',
    kind: 'page_read',
    t_start: 1000,
    t_end: 35_000,
    actor: 'self',
    content: {
      title: `Page ${id}`,
      url: `https://example.com/${id}`,
      url_norm: `https://example.com/${id}`,
      text: 'Sample markdown body',
    },
    context: {
      dwell_ms: 34_000,
      scroll_depth: 0.7,
      curation_tier: 'raw',
      extractor: 'defuddle',
      word_count: 3,
    },
    provenance: {
      connector: 'browser-mv3',
      source_id: `src-${id}`,
      locator: `https://example.com/${id}`,
    },
  });

  it('deduplicates by source_id, caps capacity, and retries flush on recovery', async () => {
    const spool = new EventSpool(memoryStorage(), 3);
    await spool.enqueue(sampleEvent('a'));
    await spool.enqueue(sampleEvent('a'));
    await spool.enqueue(sampleEvent('b'));
    await spool.enqueue(sampleEvent('c'));
    await spool.enqueue(sampleEvent('d'));

    const queued = await spool.list();
    expect(queued.map((e) => e.provenance.source_id)).toEqual(['src-b', 'src-c', 'src-d']);

    const failed = await spool.flush(async () => false);
    expect(failed).toEqual({ sent: 0, remaining: 3 });

    const received: string[] = [];
    const ok = await spool.flush(async (batch) => {
      received.push(...batch.map((b) => b.provenance.source_id));
      return true;
    }, 2);
    expect(ok).toEqual({ sent: 3, remaining: 0 });
    expect(received).toEqual(['src-b', 'src-c', 'src-d']);
  });
});

describe('Article Markdown extractor', () => {
  it('extracts clean article content preserving code blocks and strips secrets', () => {
    document.title = 'Context Hub Architecture Note';
    document.body.innerHTML = `
      <nav><a href="/">Home</a><a href="/pricing">Pricing</a></nav>
      <main>
        <article>
          <h1>Context Hub Architecture Note</h1>
          <p>Context Hub v2 separates raw append-only event logs from curated Markdown memory artifacts so agents can reason over verified evidence.</p>
          <p>Run the local server with the command below and connect your MCP client cleanly without sharing secret key sk-1234567890abcdefghijklmnop.</p>
          <pre><code class="language-bash">uv run context-hub serve --port 8741</code></pre>
        </article>
      </main>
      <footer>Copyright 2026</footer>
    `;
    const extracted = extractPageArticle(document, 'https://docs.example.com/context-hub');
    expect(extracted.title).toContain('Context Hub');
    expect(extracted.markdown).toContain('uv run context-hub serve --port 8741');
    expect(extracted.markdown).toContain('[REDACTED_SECRET]');
    expect(extracted.markdown).not.toContain('sk-1234567890');
    expect(extracted.wordCount).toBeGreaterThan(20);
  });

  it('never leaks <script>, <style>, __NEXT_DATA__, hidden nodes, or extension overlays in dom_fallback', () => {
    document.title = 'Short SPA Card';
    document.body.innerHTML = `
      <style>.hero { display: flex; background: #fff; }</style>
      <script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"secret":"bundle_blob"}}}</script>
      <script>window.__INITIAL_STATE__ = { big: function() { return 42; } };</script>
      <div id="context-hub-contextual-sidebar-host">Raw Memory 关联侧边栏噪声</div>
      <div style="display:none">Hidden trap paragraph that must not be extracted</div>
      <div aria-hidden="true">Screen-reader hidden noise</div>
      <div class="card">
        <p>本地优先记忆系统确保原始事件不可变，并支持跨工具检索。</p>
      </div>
    `;
    const extracted = extractPageArticle(document, 'https://spa.example.com/card');
    expect(extracted.markdown).toContain('本地优先记忆系统确保原始事件不可变');
    expect(extracted.markdown).not.toContain('__NEXT_DATA__');
    expect(extracted.markdown).not.toContain('window.__INITIAL_STATE__');
    expect(extracted.markdown).not.toContain('display: flex');
    expect(extracted.markdown).not.toContain('Hidden trap paragraph');
    expect(extracted.markdown).not.toContain('关联侧边栏噪声');
  });

  it('extracts article body inside open Shadow DOM components (Web Components / Reddit style)', () => {
    document.title = 'Shadow DOM Discussion';
    document.body.innerHTML = `<div id="app"></div>`;
    const app = document.getElementById('app')!;
    const post = document.createElement('shreddit-post');
    const sr = post.attachShadow({ mode: 'open' });
    sr.innerHTML = `
      <style>.inner { color: red; }</style>
      <article>
        <h2>Why Local-First Memory Matters</h2>
        <p>Shadow DOM hosts are dropped by cloneNode(true), so live DOM traversal is essential to extract real post text reliably across modern web components.</p>
      </article>
    `;
    app.appendChild(post);
    const extracted = extractPageArticle(document, 'https://forum.example.com/r/localfirst/1');
    expect(extracted.extractor).toBe('spa_container');
    expect(extracted.markdown).toContain('Shadow DOM hosts are dropped by cloneNode(true)');
    expect(extracted.markdown).not.toContain('color: red');
  });

  it('extracts multi-post social threads and AI conversation turns cleanly', () => {
    document.title = 'Design Thread';
    document.body.innerHTML = `
      <nav>Explore Notifications Messages</nav>
      <section>
        <div data-testid="tweetText">1/ We moved browser extraction to a tiered live-DOM pipeline so SPAs stop dropping body text.</div>
        <div data-testid="tweetText">2/ Even when Readability fails on virtualized feeds, structured selectors still capture the full thread cleanly.</div>
      </section>
    `;
    const extracted = extractPageArticle(document, 'https://social.example.com/status/123');
    expect(extracted.markdown).toContain('1/ We moved browser extraction');
    expect(extracted.markdown).toContain('2/ Even when Readability fails');
    expect(extracted.markdown).not.toContain('Explore Notifications Messages');
  });

  it('falls back to JSON-LD articleBody on minimal SSR / paywalled pages', () => {
    document.title = 'SSR Article';
    document.head.innerHTML = `
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"NewsArticle","headline":"Structured News Story","author":{"name":"Reporter A"},"articleBody":"Full article text published in JSON-LD schema metadata so local readers can still index the core report when DOM shells are sparse."}
      </script>
    `;
    document.body.innerHTML = `<div id="root"><span>Subscribe</span></div>`;
    const extracted = extractPageArticle(document, 'https://news.example.com/story-1');
    expect(extracted.extractor).toBe('json_ld');
    expect(extracted.title).toBe('Structured News Story');
    expect(extracted.author).toBe('Reporter A');
    expect(extracted.markdown).toContain('Full article text published in JSON-LD schema metadata');
    document.head.innerHTML = '';
  });

  it('ignores hidden ancestors, hidden ShadowRoot hosts, and <slot> fallback placeholders', () => {
    document.title = 'Visibility & Slot Test';
    document.body.innerHTML = `
      <div style="display:none">
        <div data-testid="tweetText">Hidden ancestor secret tweet that must never be captured or override real content</div>
      </div>
      <div id="hidden-shadow-host" style="display:none"></div>
      <div id="visible-slot-host"><span slot="text-body">Real slotted post paragraph explaining how local memory preserves provenance across sessions cleanly.</span></div>
      <article>
        <h1>Visible Article</h1>
        <p>This is the genuine visible article that users actually read on screen and expect Raw Memory to index faithfully.</p>
      </article>
    `;
    const hiddenHost = document.getElementById('hidden-shadow-host')!;
    const hiddenSr = hiddenHost.attachShadow({ mode: 'open' });
    hiddenSr.innerHTML = `<article><p>${'Hidden shadow text '.repeat(40)}</p></article>`;

    const visibleHost = document.getElementById('visible-slot-host')!;
    const visibleSr = visibleHost.attachShadow({ mode: 'open' });
    visibleSr.innerHTML = `<div class="wrap"><slot name="text-body">Fallback loading skeleton text</slot></div>`;

    const extracted = extractPageArticle(document, 'https://docs.example.com/visibility');
    expect(extracted.markdown).toContain('genuine visible article');
    expect(extracted.markdown).not.toContain('Hidden ancestor secret tweet');
    expect(extracted.markdown).not.toContain('Hidden shadow text');
    expect(extracted.markdown).not.toContain('Fallback loading skeleton text');
  });
});

describe('Origin-bound Vault blind fill', () => {
  it('fills visible card/password controls, ignores hidden traps, and never echoes secret values', () => {
    document.body.innerHTML = `
      <form>
        <input type="hidden" name="card_number" id="trap_hidden" />
        <input type="text" autocomplete="cc-name" id="cc_name" />
        <input type="text" autocomplete="cc-number" id="cc_num" />
        <input type="text" autocomplete="cc-exp" id="cc_exp" />
        <input type="password" autocomplete="cc-csc" id="cc_cvv" />
      </form>
    `;
    const res = fillFieldsInDocument(document, {
      cardholder_name: 'Jane Doe',
      card_number: '4242424242424242',
      expiry_month: '08',
      expiry_year: '2029',
      cvv: '999',
    });
    expect(res.filledFields).toContain('card_number');
    expect(res.filledFields).toContain('cvv');
    expect(res.filledFields).toContain('expiry');
    expect((document.getElementById('trap_hidden') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('cc_num') as HTMLInputElement).value).toBe('4242424242424242');
    expect((document.getElementById('cc_exp') as HTMLInputElement).value).toBe('08/29');
    expect((document.getElementById('cc_cvv') as HTMLInputElement).value).toBe('999');
    expect(JSON.stringify(res)).not.toContain('4242424242424242');
    expect(JSON.stringify(res)).not.toContain('999');
  });

  it('fills Q23 identity, company business license, email, phone & bank controls without leaking hidden traps', () => {
    document.body.innerHTML = `
      <form>
        <input type="hidden" name="doc_number" id="trap_doc" />
        <input type="text" name="company_name" id="co_name" />
        <input type="text" name="uscc" id="co_uscc" />
        <input type="text" name="legal_rep" id="co_rep" />
        <input type="text" autocomplete="name" id="person_name" />
        <input type="text" name="id_number" id="id_num" />
        <input type="email" name="email" id="user_email" />
        <input type="tel" name="phone" id="user_phone" />
        <input type="text" name="bank_account" id="bank_acct" />
      </form>
    `;
    const res = fillFieldsInDocument(document, {
      company_name: 'Example Tech Ltd',
      unified_social_credit_code: '91440300MA1234567X',
      legal_representative: 'Sample Founder',
      full_name: 'Sample User',
      doc_number: '44030119930415123X',
      emails: [{ label: 'work', address: 'sample@example.com', primary: true }],
      phones: [{ label: 'mobile', number: '13800138999', primary: true }],
      bank_accounts: [{ label: 'main', account_number: '6222020000123456789' }],
    });
    expect(res.filledFields).toEqual(
      expect.arrayContaining([
        'company_name',
        'unified_social_credit_code',
        'legal_representative',
        'full_name',
        'doc_number',
        'emails',
        'phones',
        'bank_accounts',
      ]),
    );
    expect((document.getElementById('trap_doc') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('co_name') as HTMLInputElement).value).toBe('Example Tech Ltd');
    expect((document.getElementById('co_uscc') as HTMLInputElement).value).toBe('91440300MA1234567X');
    expect((document.getElementById('id_num') as HTMLInputElement).value).toBe('44030119930415123X');
    expect((document.getElementById('user_email') as HTMLInputElement).value).toBe('sample@example.com');
    expect((document.getElementById('bank_acct') as HTMLInputElement).value).toBe('6222020000123456789');
    expect(JSON.stringify(res)).not.toContain('44030119930415123X');
    expect(JSON.stringify(res)).not.toContain('91440300MA1234567X');
    expect(JSON.stringify(res)).not.toContain('6222020000123456789');
  });

  it('blocks hidden-ancestor, CSS-hidden, zero-opacity & readonly-textarea traps and matches label/aria-labelledby controls (REC-142)', () => {
    document.head.innerHTML = `<style>.css-hidden { display: none; } .ghost-trap { opacity: 0; }</style>`;
    document.body.innerHTML = `
      <form>
        <div hidden><input type="text" name="card_number" id="trap_hidden_parent" /></div>
        <div style="display:none"><input type="text" name="cvv" id="trap_display_none_parent" /></div>
        <div class="css-hidden"><input type="text" name="doc_number" id="trap_css_hidden" /></div>
        <input type="text" name="password" class="ghost-trap" id="trap_opacity_zero" />
        <textarea name="addresses" readonly id="trap_ro_textarea"></textarea>

        <label for="rc_01">统一社会信用代码</label>
        <input type="text" id="rc_01" />

        <label><span>信用卡号</span><input type="text" id="rc_02" /></label>

        <span id="lbl_cvv">安全码</span>
        <input type="text" id="rc_03" aria-labelledby="lbl_cvv" />

        <input type="text" autocomplete="cc-exp-month" id="exp_m" />
        <input type="text" autocomplete="cc-exp-year" id="exp_y" />
      </form>
    `;

    const res = fillFieldsInDocument(document, {
      unified_social_credit_code: '91440300MA9988776X',
      card_number: '4111111111111111',
      cvv: '842',
      expiry_month: '09',
      expiry_year: '2030',
      password: 'MustNotFillZeroOpacity',
      addresses: 'MustNotFillReadonlyTextarea',
      doc_number: 'MustNotFillCssHidden',
    });

    // Hidden / zero-opacity / readonly traps must remain completely empty
    expect((document.getElementById('trap_hidden_parent') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('trap_display_none_parent') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('trap_css_hidden') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('trap_opacity_zero') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('trap_ro_textarea') as HTMLTextAreaElement).value).toBe('');

    // Label-associated opaque controls fill accurately
    expect((document.getElementById('rc_01') as HTMLInputElement).value).toBe('91440300MA9988776X');
    expect((document.getElementById('rc_02') as HTMLInputElement).value).toBe('4111111111111111');
    expect((document.getElementById('rc_03') as HTMLInputElement).value).toBe('842');
    expect((document.getElementById('exp_m') as HTMLInputElement).value).toBe('09');
    expect((document.getElementById('exp_y') as HTMLInputElement).value).toBe('2030');

    // Separate expiry month+year filled -> synthetic `expiry` must NOT pollute skippedFields
    expect(res.filledFields).toEqual(
      expect.arrayContaining(['unified_social_credit_code', 'card_number', 'cvv', 'expiry_month', 'expiry_year']),
    );
    expect(res.skippedFields).not.toContain('expiry');
    expect(res.skippedFields).toEqual(expect.arrayContaining(['password', 'addresses', 'doc_number']));
  });

  it('reconciles single MM/YY expiry control cleanly without reporting expiry_month/year as skipped (REC-142)', () => {
    document.body.innerHTML = `<form><input type="text" autocomplete="cc-exp" id="single_exp" /></form>`;
    const res = fillFieldsInDocument(document, {
      expiry_month: '07',
      expiry_year: '2028',
    });
    expect((document.getElementById('single_exp') as HTMLInputElement).value).toBe('07/28');
    expect(res.filledFields).toEqual(['expiry']);
    expect(res.skippedFields).toEqual([]);
  });
});

describe('MV3 VaultPairingStore persistence across Service Worker restarts (REC-142)', () => {
  it('persists pending pairId across fresh store instances and claims extension_token reliably', async () => {
    const backing = new Map<string, unknown>();
    const storage: KeyValueStorage = {
      async get(key) {
        return backing.get(key);
      },
      async set(key, value) {
        backing.set(key, value);
      },
    };

    const sw1 = new VaultPairingStore(storage);
    await sw1.save({
      pairId: 'vpair_abc123',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'http://127.0.0.1:8765/#/vault?pair=vpair_abc123',
      expiresAt: 2_000_000,
    });

    // Simulate MV3 Service Worker termination & fresh cold start (new VaultPairingStore instance)
    const sw2 = new VaultPairingStore(storage);
    const loaded = await sw2.load(1_500_000);
    expect(loaded?.pairId).toBe('vpair_abc123');

    // While Workbench is offline, state is preserved for retry
    const offlineRes = await sw2.claim({
      now: 1_500_100,
      onPaired: async () => {},
      fetchFn: (async () => {
        throw new Error('ECONNREFUSED');
      }) as unknown as typeof fetch,
    });
    expect(offlineRes.status).toBe('offline');
    expect((await sw2.load(1_500_200))?.pairId).toBe('vpair_abc123');

    // Once user approves in Workbench, claim saves token and clears pending state
    let savedToken = '';
    const pairedRes = await sw2.claim({
      now: 1_500_300,
      onPaired: async (tok) => {
        savedToken = tok;
      },
      fetchFn: (async () =>
        ({
          ok: true,
          status: 200,
          json: async () => ({ ok: true, status: 'paired', extension_token: 'vext_secret_tok_999' }),
        }) as unknown as Response) as unknown as typeof fetch,
    });
    expect(pairedRes).toEqual({ ok: true, status: 'paired' });
    expect(savedToken).toBe('vext_secret_tok_999');
    expect(await sw2.load(1_500_400)).toBeNull();
  });

  it('auto-expires stale pending pairs cleanly', async () => {
    const backing = new Map<string, unknown>();
    const storage: KeyValueStorage = {
      async get(key) {
        return backing.get(key);
      },
      async set(key, value) {
        backing.set(key, value);
      },
    };
    const store = new VaultPairingStore(storage);
    await store.save({
      pairId: 'vpair_old',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'http://127.0.0.1:8765/#/vault?pair=vpair_old',
      expiresAt: 1_000,
    });
    const res = await store.claim({
      now: 2_000,
      onPaired: async () => {},
    });
    expect(res.status).toBe('expired');
    expect(await store.load(2_000)).toBeNull();
  });
});

describe('REC-64 Active Selection Clip, URL Sanitization, Spool Revoke & Undo', () => {
  it('strips sensitive auth/signing query params, secret values, userinfo, and OAuth fragments', () => {
    const dirty =
      'https://user:superpass@www.docs.example.org/arch/spec/?page=2&lang=en&access_token=tok_abc&id_token=id_1&client_secret=cs_1&x-amz-signature=aws_sig&custom_auth_token=xyz&val=sk-proj-abcdefghijklmnopqrstuvwxyz123456&utm_campaign=launch#access_token=frag_secret';
    const clean = canonicalizeUrl(dirty);
    expect(clean).toBe('https://docs.example.org/arch/spec?lang=en&page=2');
    expect(clean).not.toContain('superpass');
    expect(clean).not.toContain('tok_abc');
    expect(clean).not.toContain('cs_1');
    expect(clean).not.toContain('aws_sig');
    expect(clean).not.toContain('custom_auth_token');
    expect(clean).not.toContain('sk-proj-');
    expect(clean).not.toContain('frag_secret');
  });

  it('builds immediate pinned active-selection excerpt with zero dwell wait, deterministic source_id, and privacy honoring user setting', () => {
    const dirtyUrl =
      'https://docs.example.org/guide?section=4&token=secret_tok&api_key=abc#access_token=frag';
    const ev1 = buildActiveClipEvent({
      url: dirtyUrl,
      title: 'Architecture Guide',
      sessionKey: 'sess-active-1',
      text: '  Hybrid RRF combines BM25 lexical precision with semantic recall.  ',
      capturedAt: 1764300000000,
      note: 'Key retrieval insight',
      dwellMs: 0,
      scrollDepth: 0,
      privacyTier: 'shareable',
    });
    const ev2 = buildActiveClipEvent({
      url: dirtyUrl,
      title: 'Architecture Guide',
      sessionKey: 'sess-active-1',
      text: 'Hybrid RRF combines BM25 lexical precision with semantic recall.',
      capturedAt: 1764300001000,
      note: 'Key retrieval insight',
      dwellMs: 0,
      scrollDepth: 0,
      privacyTier: 'shareable',
    });
    expect(ev1.kind).toBe('excerpt');
    expect(ev1.attention).toBe(1.0);
    expect(ev1.context.curation_tier).toBe('pinned');
    expect(ev1.context.capture_trigger).toBe('active_selection');
    expect(ev1.context.dwell_ms).toBe(0);
    expect(ev1.content.url).toBe('https://docs.example.org/guide?section=4');
    expect(ev1.content.url_norm).toBe('https://docs.example.org/guide?section=4');
    expect(ev1.provenance.locator).toBe('https://docs.example.org/guide?section=4');
    expect(ev1.provenance.connector).toBe('browser-mv3');
    expect(ev1.provenance.source_id).toBe(ev2.provenance.source_id);
    expect(ev1.privacy).toEqual({ tier: 'shareable' });

    const localEv = buildActiveClipEvent({
      url: dirtyUrl,
      title: 'Private Note',
      sessionKey: 'sess-active-2',
      text: 'Local only private snippet with sk-proj-abcdefghijklmnopqrstuvwxyz123456',
      dwellMs: 0,
      scrollDepth: 0,
      privacyTier: 'local_only',
    });
    expect(localEv.privacy).toEqual({ tier: 'local_only' });
    expect(localEv.content.text).toContain('[REDACTED_SECRET]');
    expect(localEv.content.text).not.toContain('sk-proj-');

    const fallbackEv = buildFallbackActiveClipEvent({
      url: dirtyUrl,
      title: 'Fallback Tab',
      selectionText: 'Selected via context menu without content script',
      privacyTier: 'auto',
    });
    expect(fallbackEv.kind).toBe('excerpt');
    expect(fallbackEv.context.curation_tier).toBe('pinned');
    expect(fallbackEv.context.capture_trigger).toBe('active_selection');
    expect(fallbackEv.attention).toBe(1.0);
    expect(fallbackEv.content.url).toBe('https://docs.example.org/guide?section=4');
    expect(fallbackEv.privacy).toBeUndefined();
  });

  it('removes queued events by source_id from EventSpool without affecting siblings', async () => {
    const spool = new EventSpool(memoryStorage(), 10);
    const evA = buildFallbackActiveClipEvent({
      url: 'https://example.org/a',
      selectionText: 'Clip A',
    });
    const evB = buildFallbackActiveClipEvent({
      url: 'https://example.org/b',
      selectionText: 'Clip B',
    });
    await spool.enqueue(evA);
    await spool.enqueue(evB);
    expect(await spool.removeBySourceId(evA.provenance.source_id)).toBe(true);
    expect(await spool.removeBySourceId(evA.provenance.source_id)).toBe(false);
    const remaining = await spool.list();
    expect(remaining.map((e) => e.provenance.source_id)).toEqual([evB.provenance.source_id]);
  });

  it('postBatchToHub parses JSON event_id/status and falls back cleanly from :8765 to :8741', async () => {
    const ev = buildFallbackActiveClipEvent({
      url: 'https://example.org/post',
      selectionText: 'Immediate clip payload',
    });
    const calls: string[] = [];
    const resWb = await postBatchToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8765' },
      [ev],
      (async (url: string) => {
        calls.push(url);
        return {
          ok: true,
          status: 201,
          json: async () => ({ created: 1, existing: 0, event_id: 'ev_wb_123', event_ids: ['ev_wb_123'] }),
        } as unknown as Response;
      }) as unknown as typeof fetch,
    );
    expect(resWb).toEqual({
      ok: true,
      eventId: 'ev_wb_123',
      status: 'created',
      activeHubUrl: 'http://127.0.0.1:8765',
    });
    expect(calls).toEqual(['http://127.0.0.1:8765/api/v2/events/batch']);

    const fallbackCalls: string[] = [];
    const resHub = await postBatchToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8765' },
      [ev],
      (async (url: string) => {
        fallbackCalls.push(url);
        if (url.includes(':8765')) {
          throw new Error('ECONNREFUSED');
        }
        return {
          ok: true,
          status: 201,
          json: async () => ({ created: 0, existing: 1, deleted_skipped: 0 }),
        } as unknown as Response;
      }) as unknown as typeof fetch,
    );
    expect(resHub).toEqual({
      ok: true,
      eventId: undefined,
      status: 'existing',
      activeHubUrl: 'http://127.0.0.1:8741',
    });
    expect(fallbackCalls).toEqual([
      'http://127.0.0.1:8765/api/v2/events/batch',
      'http://127.0.0.1:8741/api/v2/events/batch',
    ]);
  });

  it('revokeEventFromHub purges spooled event and POSTs /api/v2/events/revoke to active hub', async () => {
    const spool = new EventSpool(memoryStorage(), 10);
    const ev = buildFallbackActiveClipEvent({
      url: 'https://example.org/revoke',
      selectionText: 'Undo me right away',
    });
    await spool.enqueue(ev);

    const revokeBodies: Array<{ url: string; body: Record<string, unknown> }> = [];
    const res = await revokeEventFromHub({
      settings: { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8765' },
      spool,
      sourceId: ev.provenance.source_id,
      activeHubUrl: 'http://127.0.0.1:8765',
      fetchFn: (async (url: string, init?: RequestInit) => {
        revokeBodies.push({
          url,
          body: JSON.parse(String(init?.body || '{}')) as Record<string, unknown>,
        });
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, deleted: true, id: 'ev_revoked_1' }),
        } as unknown as Response;
      }) as unknown as typeof fetch,
    });

    expect(res).toEqual({
      ok: true,
      deleted: true,
      removedFromSpool: true,
      revokedOnHub: true,
      activeHubUrl: 'http://127.0.0.1:8765',
      rawId: 'ev_revoked_1',
    });
    expect(await spool.list()).toEqual([]);
    expect(revokeBodies).toEqual([
      {
        url: 'http://127.0.0.1:8765/api/v2/events/revoke',
        body: {
          source: 'browser',
          connector: 'browser-mv3',
          source_id: ev.provenance.source_id,
        },
      },
    ]);

    // A late delivery callback cannot restore the withdrawn ID. A fresh
    // capture still supports immediate undo, even while the Hub is offline.
    expect(await spool.enqueue(ev)).toBe(0);
    const fresh = buildFallbackActiveClipEvent({
      url: 'https://example.org/revoke', selectionText: 'A new offline clip',
    });
    expect(fresh.provenance.source_id).not.toBe(ev.provenance.source_id);
    expect(await spool.enqueue(fresh)).toBe(1);
    const offlineRes = await revokeEventFromHub({
      settings: DEFAULT_SETTINGS,
      spool,
      sourceId: fresh.provenance.source_id,
      fetchFn: (async () => {
        throw new Error('ECONNREFUSED');
      }) as unknown as typeof fetch,
    });
    expect(offlineRes).toEqual({
      ok: true,
      deleted: true,
      removedFromSpool: true,
      revokedOnHub: false,
    });
    expect(await spool.list()).toEqual([]);
  });

  it('waits for a concurrent retry before requesting a deletion receipt', async () => {
    const spool = new EventSpool(memoryStorage());
    const clip = buildFallbackActiveClipEvent({ url: 'https://reading.example/', selectionText: 'Sample' });
    await spool.enqueue(clip);
    let begin!: () => void, complete!: () => void;
    const started = new Promise<void>(resolve => { begin = resolve; });
    const awaiting = new Promise<void>(resolve => { complete = resolve; });
    let delivered = false;
    const flushing = spool.flush(async () => {
      begin();
      await awaiting;
      delivered = true;
      return true;
    });
    await started;
    const undo = revokeEventFromHub({
      settings: DEFAULT_SETTINGS, spool, sourceId: clip.provenance.source_id,
      fetchFn: async () => {
        const deleted = delivered;
        delivered = false;
        return new Response(JSON.stringify({ ok: true, deleted }));
      },
    });
    await new Promise(resolve => setTimeout(resolve, 0));
    complete();
    await flushing;
    const result = await undo;
    expect(delivered).toBe(false);
    expect(result.revokedOnHub).toBe(true);
    expect(await spool.list()).toEqual([]);
  });

  it('does not confuse local removal with proof of undo during a retry', async () => {
    const spool = new EventSpool(memoryStorage());
    const clip = buildFallbackActiveClipEvent({ url: 'https://reading.example/', selectionText: 'Test' });
    const other = buildFallbackActiveClipEvent({ url: 'https://reading.example/', selectionText: 'Other' });
    await spool.enqueueMany([clip, other]);
    let begin!: () => void, complete!: () => void;
    const started = new Promise<void>(resolve => { begin = resolve; });
    const awaiting = new Promise<void>(resolve => { complete = resolve; });
    const flushing = spool.flush(async () => { begin(); await awaiting; return true; }, 1);
    await started;
    const withdraw = (event: BrowserRawEvent) => revokeEventFromHub({
      settings: DEFAULT_SETTINGS, spool, sourceId: event.provenance.source_id,
      fetchFn: async () => new Response(JSON.stringify({ deleted: false })),
    });
    // Removing a different pending clip must not wait for the network.
    expect(await withdraw(other)).toMatchObject({ ok: true, removedFromSpool: true, revokedOnHub: false });
    const undo = withdraw(clip);
    await new Promise(resolve => setTimeout(resolve, 0));
    complete();
    await flushing;
    expect(await undo).toMatchObject({ ok: false, removedFromSpool: true, revokedOnHub: false });
    expect(await spool.list()).toEqual([]);
  });

  it('does not confirm an empty or unverified revoke response', async () => {
    for (const body of [{}, { deleted: false }, { deleted: 'false' }, { ok: false, deleted: true }]) {
      const result = await revokeEventFromHub({
        settings: DEFAULT_SETTINGS,
        spool: new EventSpool(memoryStorage()),
        sourceId: 'fixture',
        fetchFn: async () => new Response(JSON.stringify(body), { status: 200 }),
      });
      expect(result.ok).toBe(false);
    }
  });

  it('clipActiveSelection dispatches INGEST_EVENT immediately, mounts Shadow-DOM Undo toast, and revokes cleanly on click', async () => {
    const sentMessages: Array<Record<string, unknown>> = [];
    const origChrome = (globalThis as Record<string, unknown>).chrome;
    (globalThis as Record<string, unknown>).chrome = {
      runtime: {
        sendMessage: async (msg: Record<string, unknown>) => {
          sentMessages.push(msg);
          if (msg.type === 'GET_CONFIG') {
            return {
              settings: { ...DEFAULT_SETTINGS, clipPrivacyTier: 'shareable' },
              windowFocused: true,
              userActive: true,
              incognito: false,
            };
          }
          if (msg.type === 'INGEST_EVENT') {
            return {
              ok: true,
              spooled: false,
              eventId: 'ev_clip_toast_1',
              status: 'created',
              activeHubUrl: 'http://127.0.0.1:8765',
            };
          }
          if (msg.type === 'REVOKE_EVENT') {
            return { ok: true, deleted: true, revokedOnHub: true, removedFromSpool: false };
          }
          return { ok: false };
        },
      },
    };
    const capturedUndoClickListeners: Array<(ev: Event) => void> = [];
    const origAddEventListener = HTMLButtonElement.prototype.addEventListener;
    const addListenerSpy = vi
      .spyOn(HTMLButtonElement.prototype, 'addEventListener')
      .mockImplementation(function (
        this: HTMLButtonElement,
        type: string,
        listener: EventListenerOrEventListenerObject,
        options?: boolean | AddEventListenerOptions,
      ) {
        if (type === 'click' && this.classList.contains('undo-btn') && typeof listener === 'function') {
          capturedUndoClickListeners.push(listener as (ev: Event) => void);
        }
        return origAddEventListener.call(this, type, listener, options);
      });
    try {
      document.title = 'Live Clip Doc';
      const first = await clipActiveSelection(
        'Immediate clip without waiting for dwell timer.',
        'Important spec',
        'https://docs.example.org/spec?page=1&token=secret_should_strip#access_token=frag',
      );
      expect(first.ok).toBe(true);
      expect(first.eventId).toBe('ev_clip_toast_1');
      expect(first.sourceId).toBeTruthy();

      const ingestMsg = sentMessages.find((m) => m.type === 'INGEST_EVENT');
      const ingestedEvent = ingestMsg?.event as BrowserRawEvent;
      expect(ingestedEvent.kind).toBe('excerpt');
      expect(ingestedEvent.attention).toBe(1.0);
      expect(ingestedEvent.context.curation_tier).toBe('pinned');
      expect(ingestedEvent.context.capture_trigger).toBe('active_selection');
      expect(ingestedEvent.content.url).toBe('https://docs.example.org/spec?page=1');
      expect(ingestedEvent.privacy).toEqual({ tier: 'shareable' });

      const host = document.getElementById('context-hub-clip-toast-host');
      expect(host).not.toBeNull();
      const shadow = host!.shadowRoot!;
      expect(shadow.innerHTML).not.toMatch(/\son[a-z]+\s*=/i);
      expect(shadow.textContent).toContain('已剪藏到 Raw Memory');
      const undoBtn = shadow.querySelector('button.undo-btn') as HTMLButtonElement;
      expect(undoBtn).not.toBeNull();

      // P2 #7: Untrusted page-script click MUST be ignored
      undoBtn.click();
      await Promise.resolve();
      await Promise.resolve();
      expect(sentMessages.find((m) => m.type === 'REVOKE_EVENT')).toBeUndefined();
      expect(undoBtn.disabled).toBe(false);

      // Trusted user click revokes cleanly
      expect(capturedUndoClickListeners).toHaveLength(1);
      capturedUndoClickListeners[0]({ isTrusted: true } as Event);
      await Promise.resolve();
      await Promise.resolve();

      const revokeMsg = sentMessages.find((m) => m.type === 'REVOKE_EVENT');
      expect(revokeMsg).toEqual({
        type: 'REVOKE_EVENT',
        sourceId: first.sourceId,
        activeHubUrl: 'http://127.0.0.1:8765',
      });
      expect(shadow.textContent).toContain('已撤销剪藏');

      // Re-clipping the exact same text after explicit Undo bumps epoch suffix to bypass 410 tombstone
      const second = await clipActiveSelection(
        'Immediate clip without waiting for dwell timer.',
        undefined,
        'https://docs.example.org/spec?page=1',
      );
      expect(second.ok).toBe(true);
      expect(second.sourceId).not.toBe(first.sourceId);
      expect(second.sourceId).toContain('-r1');
      // A popup acknowledgement belongs to this tab, visit and epoch only.
      expect(recordClipUndo('mv3:other#clip-aaaaaaaaaaaaaaaa')).toBe(false);
      expect(recordClipUndo(first.sourceId!)).toBe(false);
      expect(recordClipUndo(second.sourceId!)).toBe(true);
      expect(recordClipUndo(second.sourceId!)).toBe(false);
      const third = await clipActiveSelection(
        'Immediate clip without waiting for dwell timer.', undefined, 'https://docs.example.org/spec?page=1',
      );
      expect(third.sourceId).toContain('-r2');
      host?.remove();
    } finally {
      addListenerSpy.mockRestore();
      if (origChrome === undefined) {
        delete (globalThis as Record<string, unknown>).chrome;
      } else {
        (globalThis as Record<string, unknown>).chrome = origChrome;
      }
    }
  });
});

describe('REC-262 Active Tab correlation telemetry sanitization & reporting', () => {
  it('strips query strings, fragments, userinfo, and inline secrets from Active Tab payloads', () => {
    const dynKey = ['sk', 'proj', 'AlphaBetaGammaDelta1234567890'].join('-');
    const dynLin = ['lin', 'api', '1234567890abcdefghijklmnop'].join('_');
    expect(containsInlineSecret(dynKey)).toBe(true);
    expect(containsInlineSecret(dynLin)).toBe(true);

    const clean = sanitizeActiveTabPayload({
      url: `https://user:pass@platform.openai.com/api-keys/${dynKey}?api_key=${dynKey}&tab=org#secret_frag`,
      title: `API Keys — ${dynKey}`,
      observedAtMs: 1765000000123,
    });
    expect(clean).not.toBeNull();
    expect(clean!.origin).toBe('https://platform.openai.com');
    expect(clean!.url).toBe('https://platform.openai.com/api-keys/[REDACTED]');
    expect(clean!.url).not.toContain('?');
    expect(clean!.url).not.toContain('#');
    expect(clean!.url).not.toContain(dynKey);
    expect(clean!.url).not.toContain('user:pass');
    expect(clean!.title).not.toContain(dynKey);
    expect(clean!.title).toContain('[REDACTED_SECRET]');
    expect(clean!.observed_at_ms).toBe(1765000000123);

    // Blocked password manager, localhost, non-global IPv4/IPv6, and non-HTTP URLs must be rejected fail-closed
    expect(sanitizeActiveTabPayload({ url: 'https://my.1password.com/vault' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'https://pass.proton.me/u/0' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'https://vault.keepersecurity.com/' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'http://127.0.0.1:8765/#/vault' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'http://[::1]:8765/#/vault' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'https://[fe80::1]/secret' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'https://[fc00::1]/internal' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'http://10.0.0.8/admin' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'http://169.254.169.254/latest/meta-data' })).toBeNull();
    expect(sanitizeActiveTabPayload({ url: 'chrome://extensions' })).toBeNull();
    expect(isDomainBlocked('http://[::1]:8765/api')).toBe(true);
    expect(isDomainBlocked('http://192.168.1.10/keys')).toBe(true);
  });

  it('posts sanitized Active Tab payload with paired token, never falls back to :8741, and enforces offline cooldown', async () => {
    resetActiveTabStateForTest();
    const calls: Array<{
      url: string;
      method: string;
      headers: Record<string, string>;
      hasSignal: boolean;
      body: Record<string, unknown>;
    }> = [];
    const mockFetch: typeof fetch = async (input, init) => {
      calls.push({
        url: String(input),
        method: String(init?.method || 'GET'),
        headers: (init?.headers || {}) as Record<string, string>,
        hasSignal: Boolean(init?.signal),
        body: JSON.parse(String(init?.body || '{}')) as Record<string, unknown>,
      });
      return new Response(JSON.stringify({ ok: true, accepted: true }), { status: 200 });
    };

    const dynToken = ['sbp', '1234567890abcdef1234567890abcdef'].join('_');

    // Unpaired extension MUST skip without issuing any network calls
    const unpairedRes = await reportActiveTabToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8765', vaultExtensionToken: '' },
      {
        url: 'https://supabase.com/dashboard/account/tokens',
        title: 'Supabase Access Tokens',
        observedAtMs: 1765000005000,
      },
      mockFetch,
    );
    expect(unpairedRes.ok).toBe(false);
    expect(unpairedRes.skipped).toBe(true);
    expect(calls).toHaveLength(0);

    // Paired extension sends X-RawMemory-Extension-Token + AbortSignal and NEVER hits :8741 even if hubUrl=:8741
    const res = await reportActiveTabToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8741', vaultExtensionToken: 'vext_paired_tok_1' },
      {
        url: `https://supabase.com/dashboard/account/tokens?token=${dynToken}#frag`,
        title: 'Supabase Access Tokens',
        observedAtMs: 1765000005000,
      },
      mockFetch,
    );
    expect(res.ok).toBe(true);
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('http://127.0.0.1:8765/api/v2/browser/active-tab');
    expect(calls[0].method).toBe('POST');
    expect(calls[0].headers['X-RawMemory-Extension-Token']).toBe('vext_paired_tok_1');
    expect(calls[0].hasSignal).toBe(true);
    expect(calls[0].body).toEqual({
      origin: 'https://supabase.com',
      url: 'https://supabase.com/dashboard/account/tokens',
      title: 'Supabase Access Tokens',
      observed_at_ms: 1765000005000,
    });

    // Offline failure engages cooldown (~12s), which is bypassed on explicit user copy
    let offlineCalls = 0;
    const offlineFetch: typeof fetch = async () => {
      offlineCalls += 1;
      throw new Error('ECONNREFUSED');
    };
    const pairedSettings = {
      ...DEFAULT_SETTINGS,
      hubUrl: 'http://127.0.0.1:8765',
      vaultExtensionToken: 'vext_paired_tok_1',
    };
    const fail1 = await reportActiveTabToHub(
      pairedSettings,
      { url: 'https://linear.app/settings/api', title: 'Linear' },
      offlineFetch,
      { nowMs: 100_000 },
    );
    expect(fail1.ok).toBe(false);
    expect(offlineCalls).toBe(1);

    const cooled = await reportActiveTabToHub(
      pairedSettings,
      { url: 'https://linear.app/settings/api', title: 'Linear' },
      offlineFetch,
      { nowMs: 105_000 },
    );
    expect(cooled.skipped).toBe(true);
    expect(cooled.reason).toBe('offline_cooldown');
    expect(offlineCalls).toBe(1);

    // Explicit copy bypasses offline cooldown
    const bypassed = await reportActiveTabToHub(
      pairedSettings,
      { url: 'https://linear.app/settings/api', title: 'Linear' },
      offlineFetch,
      { nowMs: 105_100, bypassCooldown: true },
    );
    expect(bypassed.ok).toBe(false);
    expect(offlineCalls).toBe(2);
    resetActiveTabStateForTest();
  });

  it('handleReportActiveTabMessage rejects inactive/unfocused tabs, ignores spoofed msg.url, and enforces 400ms dedup', async () => {
    resetActiveTabStateForTest();
    const pairedSettings = {
      ...DEFAULT_SETTINGS,
      hubUrl: 'http://127.0.0.1:8765',
      vaultExtensionToken: 'vext_paired_tok_2',
    };
    const posted: Array<Record<string, unknown>> = [];
    const mockFetch: typeof fetch = async (_url, init) => {
      posted.push(JSON.parse(String(init?.body || '{}')) as Record<string, unknown>);
      return new Response(JSON.stringify({ ok: true, accepted: true }), { status: 200 });
    };

    // Inactive background tab MUST be rejected
    const rInactive = await handleReportActiveTabMessage(
      { url: 'https://evil.example.com/spoof', title: 'Spoof' },
      { tab: { active: false, incognito: false, windowId: 1, url: 'https://evil.example.com/spoof', title: 'Spoof' } },
      { settings: pairedSettings, fetchFn: mockFetch, isWindowFocused: true, focusedWindowId: 1, nowMs: 200_000 },
    );
    expect(rInactive.skipped).toBe(true);
    expect(posted).toHaveLength(0);

    // Unfocused window MUST be rejected
    const rUnfocused = await handleReportActiveTabMessage(
      { url: 'https://evil.example.com/spoof' },
      { tab: { active: true, incognito: false, windowId: 2, url: 'https://evil.example.com/spoof', title: 'Spoof' } },
      { settings: pairedSettings, fetchFn: mockFetch, isWindowFocused: true, focusedWindowId: 1, nowMs: 200_000 },
    );
    expect(rUnfocused.skipped).toBe(true);
    expect(rUnfocused.reason).toBe('unfocused_window');
    expect(posted).toHaveLength(0);

    // Active focused tab: ignores spoofed msg.url/title and uses sender.tab.url/title exclusively
    const rReal = await handleReportActiveTabMessage(
      { url: 'https://evil.example.com/spoofed-by-content', title: 'Spoofed Title' },
      {
        tab: {
          active: true,
          incognito: false,
          windowId: 1,
          url: 'https://console.anthropic.com/settings/keys?x=1',
          title: 'Anthropic Console',
        },
      },
      { settings: pairedSettings, fetchFn: mockFetch, isWindowFocused: true, focusedWindowId: 1, nowMs: 200_000 },
    );
    expect(rReal.ok).toBe(true);
    expect(posted).toHaveLength(1);
    expect(posted[0].url).toBe('https://console.anthropic.com/settings/keys');
    expect(posted[0].title).toBe('Anthropic Console');

    // Immediate duplicate within 400ms (non-copy) is throttled by the 400ms dedup gate
    const rDup = await handleReportActiveTabMessage(
      {},
      {
        tab: {
          active: true,
          incognito: false,
          windowId: 1,
          url: 'https://console.anthropic.com/settings/keys',
          title: 'Anthropic Console',
        },
      },
      { settings: pairedSettings, fetchFn: mockFetch, isWindowFocused: true, focusedWindowId: 1, nowMs: 200_200 },
    );
    expect(rDup.skipped).toBe(true);
    expect(rDup.reason).toBe('dedup_throttled');
    expect(posted).toHaveLength(1);
    resetActiveTabStateForTest();
  });
});

describe('REC-287 Native Markdown First, Full-Fidelity HTML->MD & SPA Settlement', () => {
  afterEach(() => {
    document.head.innerHTML = '';
    document.body.innerHTML = '';
    vi.useRealTimers();
  });

  it('preserves full-fidelity GFM Markdown: H1-H6, inline styles, tables, nested/task lists, code langs, blockquotes, links & images', () => {
    document.title = 'Full-Fidelity Spec';
    document.body.innerHTML = `
      <nav><a href="/">Navbar Home</a></nav>
      <style>.hidden-css { color: red; }</style>
      <script id="__NEXT_DATA__" type="application/json">{"props":{"secret":"never_leak"}}</script>
      <main>
        <article>
          <h1>Architecture Specification</h1>
          <h2>Core Pipeline</h2>
          <h3>Stage Three</h3>
          <h4>Stage Four</h4>
          <h5>Stage Five</h5>
          <h6>Stage Six</h6>
          <p>
            Use <strong>bold emphasis</strong>, <em>italic text</em>, <del>deprecated flow</del>,
            inline <code>recall_memory</code>, and backtick code <code>a \`b\` c</code>.
            Read the <a href="/docs/guide">Relative Guide</a>, avoid
            <a href="javascript:alert(1)">Unsafe JS</a> and
            <a href="data:text/html,evil">Unsafe Data</a>, and redact
            sk-proj-abcdefghijklmnopqrstuvwxyz123456 cleanly.
          </p>
          <table>
            <thead>
              <tr>
                <th align="left">Component</th>
                <th style="text-align: center">Mode</th>
                <th align="right">Latency</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>WebReader</strong></td>
                <td><code>a | b</code></td>
                <td>12ms</td>
              </tr>
              <tr>
                <td>MV3 Extension</td>
                <td>Live DOM</td>
                <td>4ms</td>
              </tr>
            </tbody>
          </table>
          <ol start="2">
            <li>
              Second step
              <ul>
                <li>Nested unordered A</li>
                <li>
                  Nested unordered B
                  <ol>
                    <li>Deep ordered step</li>
                  </ol>
                </li>
              </ul>
            </li>
            <li>Third step</li>
          </ol>
          <ul>
            <li><input type="checkbox" checked /> Shipped native Markdown negotiation</li>
            <li><p><input type="checkbox" /> Verify SPA delayed renders</p></li>
          </ul>
          <pre><button>Copy</button><code class="language-typescript">function greet(name: string): string {\n  return \`hello \${name}\`;\n}</code></pre>
          <div class="highlight highlight-source-python"><pre><code>def triple_ticks():\n    return "\`\`\`md\`\`\`"</code></pre></div>
          <blockquote>
            <p>First blockquote paragraph explaining immutable L0 raw logs.</p>
            <p>Second blockquote paragraph separated cleanly across paragraphs.</p>
          </blockquote>
          <figure>
            <img src="/assets/architecture.png" alt="Raw Memory Pipeline Diagram" width="800" height="420" />
            <figcaption>Figure 1: End-to-end local-first pipeline.</figcaption>
          </figure>
          <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="/assets/lazy-chart.png" alt="Lazy Loaded Chart" width="640" height="320" />
          <img src="https://tracker.example.com/pixel.gif" alt="Tracker" width="1" height="1" />
          <img src="https://cdn.example.com/tiny.png" alt="Styled Pixel" style="width: 1px; height: 1px" />
          <img src="data:image/png;base64,iVBORw0KGgo=" alt="Base64 Blob" />
          <img src="/icons/star.svg" alt="" width="16" height="16" />
          <img src="/icons/arrow.svg" alt="icon" width="16" height="16" />
        </article>
      </main>
      <footer>Footer Copyright</footer>
    `;

    const extracted = extractPageArticle(document, 'https://docs.example.org/specs/v2/intro');
    expect(extracted.format).toBe('markdown');
    const md = extracted.markdown;

    // Headings H1-H6
    expect(md).toContain('# Architecture Specification');
    expect(md).toContain('## Core Pipeline');
    expect(md).toContain('### Stage Three');
    expect(md).toContain('#### Stage Four');
    expect(md).toContain('##### Stage Five');
    expect(md).toContain('###### Stage Six');

    // Inline formatting
    expect(md).toContain('**bold emphasis**');
    expect(md).toContain('*italic text*');
    expect(md).toContain('~~deprecated flow~~');
    expect(md).toContain('`recall_memory`');
    expect(md).toContain('``a `b` c``');

    // Links: relative resolved to absolute https://; unsafe schemes stripped
    expect(md).toContain('[Relative Guide](https://docs.example.org/docs/guide)');
    expect(md).not.toContain('javascript:');
    expect(md).not.toContain('data:text/html');
    expect(md).toContain('Unsafe JS');

    // Valid GFM table with pipe edges, alignment separator row, and escaped pipe
    expect(md).toContain('| Component | Mode | Latency |');
    expect(md).toContain('| :--- | :---: | ---: |');
    expect(md).toContain('| **WebReader** | `a \\| b` | 12ms |');
    expect(md).toContain('| MV3 Extension | Live DOM | 4ms |');

    // Multi-level nested ordered/unordered lists + task checkboxes
    expect(md).toContain('2. Second step');
    expect(md).toContain('   - Nested unordered A');
    expect(md).toContain('     1. Deep ordered step');
    expect(md).toContain('3. Third step');
    expect(md).toContain('- [x] Shipped native Markdown negotiation');
    expect(md).toContain('- [ ] Verify SPA delayed renders');

    // Fenced code blocks preserving language, indentation, dynamic 4-tick fence, no Copy button leak
    expect(md).toContain('```typescript\nfunction greet(name: string): string {\n  return `hello ${name}`;\n}\n```');
    expect(md).toContain('````python\ndef triple_ticks():\n    return "```md```"\n````');
    expect(md).not.toContain('\nCopy\n');

    // Multi-paragraph blockquote
    expect(md).toContain(
      '> First blockquote paragraph explaining immutable L0 raw logs.\n>\n> Second blockquote paragraph separated cleanly across paragraphs.',
    );

    // Meaningful images preserved (relative + lazy data-src), trackers/empty-alt/data URIs filtered
    expect(md).toContain('![Raw Memory Pipeline Diagram](https://docs.example.org/assets/architecture.png)');
    expect(md).toContain('![Lazy Loaded Chart](https://docs.example.org/assets/lazy-chart.png)');
    expect(md).not.toContain('pixel.gif');
    expect(md).not.toContain('tiny.png');
    expect(md).not.toContain('data:image/png');
    expect(md).not.toContain('star.svg');
    expect(md).not.toContain('arrow.svg');

    // Zero script/style/boilerplate/secret leaks
    expect(md).not.toContain('__NEXT_DATA__');
    expect(md).not.toContain('never_leak');
    expect(md).not.toContain('Navbar Home');
    expect(md).not.toContain('Footer Copyright');
    expect(md).not.toContain('sk-proj-abcdefghijklmnopqrstuvwxyz');
    expect(md).toContain('[REDACTED_SECRET]');
  });

  it('prefers same-origin <link rel="alternate" type="text/markdown"> with zero-cookie fetch and rejects unsafe alternates', async () => {
    document.title = 'Docs HTML Shell';
    document.head.innerHTML = `
      <base href="https://evil.example.net/" />
      <link rel="alternate" type="text/markdown" href="https://evil.example.net/steal.md" />
      <link rel="alternate" type="text/markdown" href="http://docs.example.org/downgrade.md" />
      <link rel="alternate" type="text/markdown" href="https://docs.example.org:8443/port.md" />
      <link rel="alternate" type="text/markdown" href="/guides/memory.md?token=secret123" />
      <link rel="alternate" type="text/markdown" href="/guides/memory.md" />
    `;
    document.body.innerHTML = `<article><h1>Fallback HTML</h1><p>Fallback HTML content with enough words to render if needed cleanly.</p></article>`;

    const alts = findSameOriginMarkdownAlternates(document, 'https://docs.example.org/guides/memory');
    expect(alts).toEqual(['https://docs.example.org/guides/memory.md']);

    // Benign tracking query params (utm_*, ref) on public pageUrl STILL qualify for same-origin alternate discovery,
    // while auth/secret params, non-443 ports, and private/intranet suffixes (.internal/.corp/.lan/.intranet) are blocked
    expect(
      findSameOriginMarkdownAlternates(
        document,
        'https://docs.example.org/guides/memory?utm_source=newsletter&ref=hn',
      ),
    ).toEqual(['https://docs.example.org/guides/memory.md']);
    expect(
      findSameOriginMarkdownAlternates(
        document,
        'https://docs.example.org/guides/memory?token=secret_page_tok',
      ),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(
        document,
        'https://docs.example.org/guides/memory?utm_source=sk-proj-abcdefghijklmnopqrstuvwxyz123456',
      ),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(document, 'https://wiki.internal/guides/memory'),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(document, 'https://docs.corp/guides/memory'),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(document, 'https://router.lan/guides/memory'),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(document, 'https://portal.intranet/guides/memory'),
    ).toEqual([]);
    expect(
      findSameOriginMarkdownAlternates(document, 'https://docs.example.org:8443/guides/memory'),
    ).toEqual([]);

    const fetchCalls: Array<{ url: string; init?: RequestInit }> = [];
    const mockFetch: typeof fetch = async (input, init) => {
      fetchCalls.push({ url: String(input), init });
      return new Response(
        [
          '---',
          'title: Native Markdown Guide',
          'author: Docs Team',
          'description: Authoritative Markdown source served cleanly.',
          '---',
          '',
          '# Native Markdown Guide',
          '',
          'This document is served directly as **text/markdown** with secret sk-proj-abcdefghijklmnopqrstuvwxyz123456 redacted.',
        ].join('\n'),
        { status: 200, headers: { 'Content-Type': 'text/markdown; charset=utf-8' } },
      );
    };

    const res = await extractPageArticleAsync(document, 'https://docs.example.org/guides/memory', {
      fetchFn: mockFetch,
    });
    expect(fetchCalls).toHaveLength(1);
    expect(fetchCalls[0].url).toBe('https://docs.example.org/guides/memory.md');
    expect(fetchCalls[0].init?.credentials).toBe('omit');
    expect(fetchCalls[0].init?.mode).toBe('same-origin');
    expect(fetchCalls[0].init?.redirect).toBe('error');
    expect(res.format).toBe('markdown');
    expect(res.extractor).toBe('native_markdown');
    expect(res.markdownSourceUrl).toBe('https://docs.example.org/guides/memory.md');
    expect(res.title).toBe('Native Markdown Guide');
    expect(res.author).toBe('Docs Team');
    expect(res.markdown).toContain('**text/markdown**');
    expect(res.markdown).toContain('[REDACTED_SECRET]');
    expect(res.markdown).not.toContain('sk-proj-abcdefghijklmnopqrstuvwxyz');

    // Non-markdown alternate response (e.g. text/html error page) cleanly falls back to HTML->MD
    const htmlFallbackFetch: typeof fetch = async () =>
      new Response('<html><body>Not Markdown</body></html>', {
        status: 200,
        headers: { 'Content-Type': 'text/html' },
      });
    const fallback = await extractPageArticleAsync(document, 'https://docs.example.org/guides/memory', {
      fetchFn: htmlFallbackFetch,
    });
    expect(fallback.format).toBe('markdown');
    expect(fallback.extractor).not.toBe('native_markdown');
    expect(fallback.markdown).toContain('Fallback HTML content');
  });

  it('extracts native Markdown from raw .md views and dom_markdown from rendered .markdown-body views', () => {
    // 1. Raw `.md` code-hosting view (<textarea id="read-only-cursor-text-area">)
    document.title = 'README.md';
    document.body.innerHTML = `
      <textarea id="read-only-cursor-text-area"># Raw Memory\n\nLocal-first personal memory engine with **zero** cloud lock-in and evidence provenance.</textarea>
    `;
    const rawMd = extractPageArticle(document, 'https://github.com/rawmemory/repo/blob/main/README.md');
    expect(rawMd.format).toBe('markdown');
    expect(rawMd.extractor).toBe('native_markdown');
    expect(rawMd.markdown).toContain('# Raw Memory');
    expect(rawMd.markdown).toContain('**zero** cloud lock-in');

    // 2. Rendered `.markdown-body` document view
    document.body.innerHTML = `
      <div id="readme">
        <article class="markdown-body">
          <h1>Connector SDK</h1>
          <p>Build platform-neutral connectors using <code>POST /api/v2/events/batch</code>.</p>
          <table>
            <thead><tr><th>Field</th><th>Required</th></tr></thead>
            <tbody><tr><td>source</td><td>Yes</td></tr></tbody>
          </table>
        </article>
      </div>
    `;
    const rendered = extractPageArticle(document, 'https://github.com/rawmemory/repo');
    expect(rendered.format).toBe('markdown');
    expect(rendered.extractor).toBe('dom_markdown');
    expect(rendered.markdown).toContain('# Connector SDK');
    expect(rendered.markdown).toContain('| Field | Required |\n| --- | --- |\n| source | Yes |');
  });

  it('handles SPA route changes, ToC anchor jumps, bounded async settlement, and anti-starvation without duplicates', async () => {
    // 1. Same-document ToC anchor vs real SPA route / hash-router route
    expect(
      isSameDocumentAnchorOnlyChange(
        'https://docs.example.org/guide#intro',
        'https://docs.example.org/guide#install',
      ),
    ).toBe(true);
    expect(
      isSameDocumentAnchorOnlyChange(
        'https://docs.example.org/guide',
        'https://docs.example.org/api',
      ),
    ).toBe(false);
    expect(
      isSameDocumentAnchorOnlyChange(
        'https://app.example.org/#/docs/a',
        'https://app.example.org/#/docs/b',
      ),
    ).toBe(false);

    // 2. Upgrade & duplicate suppression guard
    expect(
      shouldEmitMarkdownUpgrade({
        captured: true,
        capturedCharCount: 200,
        capturedHash: 'same',
        capturedExtractor: 'dom_markdown',
        nextMarkdown: 'short',
        nextExtractor: 'dom_markdown',
      }),
    ).toBe(false);
    const shortMd = 'Short shell paragraph waiting for async hydration to finish.';
    const richMd = `${shortMd}\n\n${'Hydrated detailed architecture section with full Markdown tables and examples. '.repeat(8)}`;
    expect(
      shouldEmitMarkdownUpgrade({
        captured: true,
        capturedCharCount: shortMd.length,
        capturedHash: stableShortHash(shortMd),
        capturedExtractor: 'dom_markdown',
        nextMarkdown: shortMd,
        nextExtractor: 'dom_markdown',
      }),
    ).toBe(false);
    expect(
      shouldEmitMarkdownUpgrade({
        captured: true,
        capturedCharCount: shortMd.length,
        capturedHash: stableShortHash(shortMd),
        capturedExtractor: 'dom_markdown',
        nextMarkdown: richMd,
        nextExtractor: 'spa_container',
      }),
    ).toBe(true);

    // 3. SpaSettlementWatcher: debounces bursts, honors maxWait anti-starvation, ignores own extension nodes, detects URL switch
    vi.useFakeTimers();
    document.body.innerHTML = `<div id="app"></div><div id="context-hub-contextual-sidebar-host"></div>`;
    let liveUrl = 'https://spa.example.org/docs/page-1';
    let settledCount = 0;
    const urlChanges: string[] = [];

    const watcher = new SpaSettlementWatcher({
      debounceMs: 400,
      maxWaitMs: 1200,
      getUrl: () => liveUrl,
      shouldSchedule: () => true,
      isComplete: () => false,
      onUrlChanged: (next) => urlChanges.push(next),
      onSettle: () => {
        settledCount += 1;
      },
    });
    watcher.observe(document.body);

    // Extension overlay mutation MUST NOT trigger settlement
    document.getElementById('context-hub-contextual-sidebar-host')!.appendChild(document.createElement('span'));
    await Promise.resolve();
    vi.advanceTimersByTime(1500);
    expect(settledCount).toBe(0);

    // Continuous mutations every 250ms (faster than 400ms debounce) MUST still settle at maxWait=1200ms
    const appEl = document.getElementById('app')!;
    for (let i = 0; i < 6; i++) {
      const p = document.createElement('p');
      p.textContent = `Tick ${i}`;
      appEl.appendChild(p);
      await Promise.resolve();
      vi.advanceTimersByTime(250);
    }
    expect(settledCount).toBeGreaterThanOrEqual(1);

    // Main-world SPA URL switch during DOM mutation fires onUrlChanged and cancels stale pending settlement
    const beforeSwitch = settledCount;
    liveUrl = 'https://spa.example.org/docs/page-2';
    const nextNode = document.createElement('article');
    nextNode.textContent = 'Page 2 content';
    appEl.appendChild(nextNode);
    await Promise.resolve();
    expect(urlChanges).toEqual(['https://spa.example.org/docs/page-2']);
    vi.advanceTimersByTime(1500);
    expect(settledCount).toBe(beforeSwitch);

    watcher.disconnect();

    // Direct extractCleanMarkdownFromRoot baseUrl check
    const wrap = document.createElement('div');
    wrap.innerHTML = `<p>See <a href="./sibling">Sibling</a></p>`;
    expect(extractCleanMarkdownFromRoot(wrap, { baseUrl: 'https://docs.example.org/a/b' })).toBe(
      'See [Sibling](https://docs.example.org/a/sibling)',
    );
  });
});

it('handles a synchronous invalidated-runtime error when refreshing clip settings', async () => {
  vi.stubGlobal('chrome', { runtime: { sendMessage() { throw new Error('Extension context invalidated.'); } } });
  try {
    expect(await clipActiveSelection('Sample text for manual clip', undefined, 'https://docs.example.org/'))
      .toMatchObject({ ok: false, reason: 'unavailable' });
  } finally {
    vi.unstubAllGlobals();
  }
});

it('never confirms a dropped clip from a zero-length spool', async () => {
  vi.stubGlobal('chrome', { runtime: { sendMessage: async ({ type }: { type: string }) =>
    type === 'GET_CONFIG' ? { settings: DEFAULT_SETTINGS } : { ok: false, spooled: true, queued: 0 } } });
  try {
    expect(await clipActiveSelection('Sample text from a lost revision', undefined, 'https://docs.example.org/'))
      .toMatchObject({ ok: false, spooled: false });
  } finally {
    vi.unstubAllGlobals();
  }
});

it('keeps the latest clip receipt if the previous delivery resolves last', async () => {
  let finish!: (value: { ok: true }) => void;
  const slow = new Promise(resolve => { finish = resolve; });
  let first = true;
  vi.stubGlobal('chrome', { runtime: { sendMessage: async ({ type }: { type: string }) => {
    if (type === 'GET_CONFIG') return { settings: DEFAULT_SETTINGS };
    if (first) { first = false; return slow; }
    return { ok: false, spooled: true, queued: 1 };
  } } });
  try {
    const prev = clipActiveSelection('Slow delivery fixture text', undefined, 'https://docs.example.org/');
    await Promise.resolve();
    await clipActiveSelection('Fast delivery fixture text', undefined, 'https://docs.example.org/');
    finish({ ok: true });
    await prev;
    const host = document.getElementById('context-hub-clip-toast-host');
    expect(host?.shadowRoot?.textContent).toContain('已暂存');
  } finally {
    vi.unstubAllGlobals();
  }
});

it('keeps undo available while an old dismissal timer fires and requires a deletion receipt', async () => {
  vi.useFakeTimers();
  let finish!: (value: { ok: true }) => void;
  const slow = new Promise(resolve => { finish = resolve; });
  vi.stubGlobal('chrome', { runtime: { sendMessage: ({ type }: { type: string }) => {
    if (type === 'REVOKE_EVENT') return slow;
    return Promise.resolve(type === 'GET_CONFIG' ? { settings: DEFAULT_SETTINGS } : { ok: true });
  } } });
  const undoListeners: Array<(ev: Event) => void> = [];
  const origAdd = HTMLButtonElement.prototype.addEventListener;
  const addSpy = vi.spyOn(HTMLButtonElement.prototype, 'addEventListener').mockImplementation(function (
    this: HTMLButtonElement,
    type: string,
    listener: EventListenerOrEventListenerObject,
    opts?: boolean | AddEventListenerOptions,
  ) {
    if (type === 'click' && this.classList.contains('undo-btn') && typeof listener === 'function') {
      undoListeners.push(listener as (ev: Event) => void);
    }
    return origAdd.call(this, type, listener, opts);
  });
  try {
    await clipActiveSelection('Durable selection undo fixture', undefined, 'https://docs.example.org/');
    const host = document.getElementById('context-hub-clip-toast-host')!;
    vi.advanceTimersByTime(7900);
    expect(undoListeners).toHaveLength(1);
    undoListeners[0]({ isTrusted: true } as Event);
    vi.advanceTimersByTime(1100);
    expect(host.isConnected).toBe(true);
    finish({ ok: true });
    await Promise.resolve();
    expect(host.shadowRoot!.textContent).toContain('重试');
    vi.advanceTimersByTime(5000);
    expect(host.isConnected).toBe(false);
  } finally {
    addSpy.mockRestore();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

describe('configured Hub boundaries', () => {
  it.each([
    ['https://remote.example', []],
    ['http://127.0.0.1:9876/', ['http://127.0.0.1:9876']],
  ] as const)('keeps reports and withdrawals scoped to %s', async (hubUrl, expected) => {
    const settings = { ...DEFAULT_SETTINGS, hubUrl, vaultExtensionToken: 'fixture' };
    const calls: string[] = [];
    const options: Array<RequestInit | undefined> = [];
    const fetchFn: typeof fetch = async (url, init) => {
      calls.push(String(url));
      options.push(init);
      throw new Error('offline');
    };
    resetActiveTabStateForTest();
    await reportActiveTabToHub(settings, { url: 'https://docs.example/topic' }, fetchFn);
    expect(calls.splice(0)).toEqual(expected.map(base => base + '/api/v2/browser/active-tab'));
    await revokeEventFromHub({
      settings, spool: new EventSpool(memoryStorage()), sourceId: 'fixture',
      activeHubUrl: 'http://127.0.0.1:9877', fetchFn,
    });
    expect(calls).toEqual(expected.map(base => base + '/api/v2/events/revoke'));
    for (const init of options) expect(init).toMatchObject({ credentials: 'omit', redirect: 'error' });
  });

  it('discards an invalid saved pairing target before attempting a claim', async () => {
    const store = new VaultPairingStore(memoryStorage());
    const fetchFn = vi.fn(async () => new Response('{}'));
    await store.save({ pairId: 'test', baseUrl: 'https://remote.example', approveUrl: '', expiresAt: 1000 });
    await store.claim({ onPaired: vi.fn(), now: 10, fetchFn });
    expect(fetchFn).not.toHaveBeenCalled();
    expect(await store.load(10)).toBeNull();
  });
});

describe('immediate manual delivery', () => {
  const clip = buildFallbackActiveClipEvent({ url: 'https://docs.example/topic', selectionText: 'Example' });
  it('distinguishes a down Hub from a dropped response after delivery', async () => {
    const spool = new EventSpool(memoryStorage());
    const offline = vi.fn(async () => { throw new TypeError('offline'); });
    const settings = { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:9876' };
    expect(await postBatchToHub(settings, [clip], offline, spool)).toEqual({ ok: false });
    expect(offline).toHaveBeenCalledWith(settings.hubUrl + '/api/v2/health', expect.objectContaining({
      method: 'GET', redirect: 'error', credentials: 'omit',
    }));

    const retry = await postBatchToHub(settings, [clip], offline, 'retry');
    expect(retry).toEqual({ ok: false, status: 'not_sent' });
    expect(offline).toHaveBeenCalledTimes(2);
    const lost = vi.fn(async (_url: unknown, init?: RequestInit) => {
      if (init?.method === 'GET') return new Response('{}');
      throw new TypeError('lost response');
    });
    expect(await postBatchToHub(DEFAULT_SETTINGS, [clip], lost, spool))
      .toMatchObject({ ok: false, status: 'unconfirmed' });
    expect(lost).toHaveBeenCalledTimes(2);
  });
  it('retains a deletion obligation for an older queued revision after a newer write', async () => {
    const spool = new EventSpool(memoryStorage());
    await spool.enqueue(clip);
    const updated = { ...clip, context: { ...clip.context, capture_seq: 2 } };
    const result = await postBatchToHub(DEFAULT_SETTINGS, [updated],
      async () => new Response(JSON.stringify({ created: 1 })), spool);
    expect(result.ok).toBe(true);
    expect(await spool.withdraw(clip.provenance.source_id)).toEqual({ removed: true, needsReceipt: true });
  });
});
