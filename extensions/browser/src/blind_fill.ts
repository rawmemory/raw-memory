/**
 * Local Origin-Bound Vault Blind Fill DOM Engine.
 *
 * Security invariants:
 * - Only writes to visible, enabled form controls (refuses `type="hidden"` / disabled fields
 *   to defend against hidden-field exfiltration traps).
 * - Uses native prototype value setters + `input`/`change` events so React/Vue/Next.js controlled
 *   inputs update cleanly.
 * - Never echoes filled secret values in its return object — returns field keys only.
 */

export interface BlindFillResult {
  filledFields: string[];
  skippedFields: string[];
}

const FIELD_PATTERNS: Record<string, RegExp> = {
  card_number: /\b(cc-number|card[-_ ]?num|cardnumber|pan)\b|卡号/i,
  cardholder_name: /\b(cc-name|card[-_ ]?holder|name[-_ ]?on[-_ ]?card)\b|持卡人/i,
  expiry_month: /\b(cc-exp-month|exp[-_ ]?month)\b/i,
  expiry_year: /\b(cc-exp-year|exp[-_ ]?year)\b/i,
  expiry: /\b(cc-exp|expir|exp[-_ ]?date)\b|有效期/i,
  cvv: /\b(cc-csc|cvv|cvc|security[-_ ]?code)\b|安全码/i,
  username: /\b(username|login|user[-_ ]?id)\b|账号|用户名/i,
  password: /\b(current-password|new-password|password|passwd)\b|密码/i,
  doc_number: /\b(id[-_ ]?num(ber)?|id[-_ ]?card|passport|doc[-_ ]?num(ber)?|national[-_ ]?id)\b|身份证|证件号|护照号/i,
  unified_social_credit_code: /\b(uscc|credit[-_ ]?code|tax[-_ ]?id|vat[-_ ]?id)\b|统一社会信用代码|信用代码|税号/i,
  company_name: /\b(company[-_ ]?name|organization|org[-_ ]?name|company)\b|企业名称|公司名称|企业全称/i,
  legal_representative: /\b(legal[-_ ]?rep(resentative)?)\b|法定代表人|法人/i,
  bank_accounts: /\b(bank[-_ ]?acct|account[-_ ]?num(ber)?|iban|bank[-_ ]?account)\b|银行账号|收款账号/i,
  emails: /\b(e?mail)\b|邮箱/i,
  phones: /\b(tel|phone|mobile)\b|手机|电话/i,
  postal_code: /\b(postal|zip|postcode)\b|邮编/i,
  city: /\b(city|locality)\b|城市/i,
  province: /\b(province|state|region)\b|省份/i,
  country: /\b(country)\b|国家/i,
  addresses: /\b(street-address|address-line1|address|addr)\b|地址/i,
  legal_name_en: /\b(legal[-_ ]?name[-_ ]?en|billing[-_ ]?name)\b/i,
  full_name: /\b(full[-_ ]?name|your[-_ ]?name|applicant[-_ ]?name|holder[-_ ]?name)\b|姓名/i,
};

const MATCH_PRIORITY: string[] = [
  'card_number',
  'cardholder_name',
  'expiry_month',
  'expiry_year',
  'expiry',
  'cvv',
  'password',
  'username',
  'doc_number',
  'unified_social_credit_code',
  'company_name',
  'legal_representative',
  'bank_accounts',
  'emails',
  'phones',
  'postal_code',
  'city',
  'province',
  'country',
  'addresses',
  'legal_name_en',
  'full_name',
];

const NON_PASSWORD_SECRET_SIGNAL =
  /\b(cc-csc|cvv|cvc|security[-_ ]?code|pin|otp|one-time-code)\b|安全码|验证码/i;

function isZeroCssLength(value: string | null | undefined): boolean {
  if (!value) return false;
  return /^\s*0(?:\.0+)?(?:px|em|rem|%|vh|vw|pt|cm|mm|in)?\s*$/i.test(value);
}

function parseCssPx(value: string | null | undefined): number | null {
  if (!value) return null;
  const m = /^\s*(-?\d+(?:\.\d+)?)px\s*$/i.exec(value);
  return m ? Number.parseFloat(m[1]) : null;
}

function isInsetHiding(clipPath: string): boolean {
  const m = /inset\(\s*([^)]+)\)/i.exec(clipPath);
  if (!m) return false;
  // Strip optional `round ...` radius clause before parsing 1..4 edge inset tokens
  const edgePart = m[1].split(/\bround\b/i)[0].trim();
  if (!edgePart) return false;
  const tokens = edgePart.split(/\s+/).filter(Boolean);
  if (tokens.length < 1 || tokens.length > 4) return false;

  const pct = (tok: string): number | null => {
    const pm = /^(-?\d+(?:\.\d+)?)%$/.exec(tok);
    return pm ? Number.parseFloat(pm[1]) : null;
  };
  const values = tokens.map(pct);
  if (values.some((v) => v !== null && v >= 100)) {
    return true;
  }
  const top = values[0];
  const right = values.length >= 2 ? values[1] : values[0];
  const bottom = values.length >= 3 ? values[2] : values[0];
  const left = values.length === 4 ? values[3] : right;
  if (top !== null && bottom !== null && top + bottom >= 100) {
    return true;
  }
  if (left !== null && right !== null && left + right >= 100) {
    return true;
  }
  return false;
}

function isClipHiding(clipPath: string, clip: string): boolean {
  if (clipPath) {
    if (isInsetHiding(clipPath)) {
      return true;
    }
    if (
      /circle\(\s*0(?:\.0+)?(?:\D|$)|ellipse\(\s*0(?:\.0+)?(?:\D|$)|polygon\(\s*0(?:px|%)?\s+0(?:px|%)?\s*\)/i.test(
        clipPath,
      )
    ) {
      return true;
    }
  }
  if (clip && /rect\(\s*0(?:px)?[\s,]+0(?:px)?[\s,]+0(?:px)?[\s,]+0(?:px)?\s*\)/i.test(clip)) {
    return true;
  }
  return false;
}

function isTransformHiding(transform: string, scaleProp: string): boolean {
  if (scaleProp && /^\s*0(?:\.0+)?(?:\s+0(?:\.0+)?)?\s*$/.test(scaleProp)) {
    return true;
  }
  if (
    transform &&
    /scale(?:3d|[xyz])?\(\s*0(?:\.0+)?\s*(?:[,)])|scale(?:3d)?\([^)]*,\s*0(?:\.0+)?\s*(?:[,)])|matrix\(\s*0(?:\.0+)?\s*,|matrix\([^,]+,[^,]+,[^,]+,\s*0(?:\.0+)?\s*,/i.test(
      transform,
    )
  ) {
    return true;
  }
  return false;
}

function isStyleHidden(
  style: CSSStyleDeclaration | null | undefined,
  isTarget: boolean,
): { hidden: boolean; isFixed: boolean } {
  if (!style) return { hidden: false, isFixed: false };
  const display = (style.display || '').toLowerCase();
  const visibility = (style.visibility || '').toLowerCase();
  if (display === 'none' || visibility === 'hidden' || visibility === 'collapse') {
    return { hidden: true, isFixed: false };
  }
  if (style.opacity !== '') {
    const op = Number.parseFloat(style.opacity);
    if (!Number.isNaN(op) && op < 0.1) {
      return { hidden: true, isFixed: false };
    }
  }
  const contentVisibility = (
    style.getPropertyValue?.('content-visibility') ||
    (style as unknown as Record<string, string>).contentVisibility ||
    ''
  )
    .trim()
    .toLowerCase();
  if (contentVisibility === 'hidden') {
    return { hidden: true, isFixed: false };
  }
  const clipPath = (
    style.getPropertyValue?.('clip-path') ||
    (style as unknown as Record<string, string>).clipPath ||
    ''
  ).trim();
  const clip = (style.getPropertyValue?.('clip') || style.clip || '').trim();
  if (isClipHiding(clipPath, clip)) {
    return { hidden: true, isFixed: false };
  }
  const transform = (style.getPropertyValue?.('transform') || style.transform || '').trim();
  const scaleProp = (style.getPropertyValue?.('scale') || '').trim();
  if (isTransformHiding(transform, scaleProp)) {
    return { hidden: true, isFixed: false };
  }
  const w = (style.width || '').trim();
  const h = (style.height || '').trim();
  const maxW = (style.maxWidth || '').trim();
  const maxH = (style.maxHeight || '').trim();
  const overflow = (style.overflow || '').toLowerCase();
  const overflowX = (style.overflowX || '').toLowerCase();
  const overflowY = (style.overflowY || '').toLowerCase();
  const clipsOverflow =
    overflow === 'hidden' ||
    overflow === 'clip' ||
    overflowX === 'hidden' ||
    overflowX === 'clip' ||
    overflowY === 'hidden' ||
    overflowY === 'clip';
  if (isTarget) {
    if (isZeroCssLength(w) || isZeroCssLength(h) || isZeroCssLength(maxW) || isZeroCssLength(maxH)) {
      return { hidden: true, isFixed: false };
    }
  } else if (
    (isZeroCssLength(w) && isZeroCssLength(h)) ||
    (clipsOverflow && (isZeroCssLength(w) || isZeroCssLength(h) || isZeroCssLength(maxW) || isZeroCssLength(maxH)))
  ) {
    return { hidden: true, isFixed: false };
  }
  const position = (style.position || '').toLowerCase();
  const isFixed = position === 'fixed';
  if (position === 'fixed' || position === 'absolute') {
    const left = parseCssPx(style.left);
    const top = parseCssPx(style.top);
    const right = parseCssPx(style.right);
    const bottom = parseCssPx(style.bottom);
    if (
      (left !== null && (left <= -500 || left >= 5000)) ||
      (top !== null && (top <= -500 || top >= 5000)) ||
      (right !== null && (right >= 5000 || right <= -5000)) ||
      (bottom !== null && (bottom >= 5000 || bottom <= -5000))
    ) {
      return { hidden: true, isFixed };
    }
  }
  return { hidden: false, isFixed };
}

function findMatchingSelectOption(
  el: HTMLSelectElement,
  fieldKey: string,
  value: string,
): HTMLOptionElement | null {
  const options = Array.from(el.options).filter((opt) => !opt.disabled);
  const exact = options.find((opt) => opt.value === value);
  if (exact) return exact;
  if (fieldKey === 'expiry_month' && /^\d{1,2}$/.test(value)) {
    const targetMonth = Number.parseInt(value, 10);
    if (targetMonth >= 1 && targetMonth <= 12) {
      const normalized = options.find(
        (opt) => /^\d{1,2}$/.test(opt.value.trim()) && Number.parseInt(opt.value.trim(), 10) === targetMonth,
      );
      if (normalized) return normalized;
    }
  }
  if (fieldKey === 'expiry_year') {
    if (/^\d{4}$/.test(value)) {
      const shortYear = value.slice(-2);
      const matchShort = options.find((opt) => opt.value.trim() === shortYear);
      if (matchShort) return matchShort;
    } else if (/^\d{2}$/.test(value)) {
      const fullYear = `20${value}`;
      const matchFull = options.find((opt) => opt.value.trim() === fullYear);
      if (matchFull) return matchFull;
    }
  }
  return null;
}

function setNativeControlValue(
  el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement,
  value: string,
  fieldKey = '',
): boolean {
  if (el instanceof HTMLSelectElement) {
    const matchedOption = findMatchingSelectOption(el, fieldKey, value);
    if (!matchedOption) {
      return false;
    }
    const targetValue = matchedOption.value;
    const desc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
    if (desc?.set) {
      desc.set.call(el, targetValue);
    } else {
      el.value = targetValue;
    }
    if (el.selectedIndex < 0 || el.value !== targetValue) {
      return false;
    }
    el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  }
  const proto =
    el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc?.set) {
    desc.set.call(el, value);
  } else {
    el.value = value;
  }
  el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}

const MAX_SHADOW_DEPTH = 8;

function getComposedParentElement(el: Element): Element | null {
  if (el.parentElement) return el.parentElement;
  const parent = el.parentNode;
  if (parent && parent.nodeType === 11 && 'host' in parent) {
    const host = (parent as ShadowRoot).host;
    if (host instanceof Element) return host;
  }
  return null;
}

function collectDomTree(
  root: Document | ShadowRoot,
  doc: Document,
  controls: Element[],
  roots: Array<Document | ShadowRoot>,
  visitedRoots: Set<Node>,
  depth: number,
): void {
  if (depth > MAX_SHADOW_DEPTH || visitedRoots.has(root)) return;
  visitedRoots.add(root);
  roots.push(root);
  for (const el of Array.from(root.querySelectorAll('*'))) {
    if (el.ownerDocument !== doc) continue;
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      controls.push(el);
    }
    let shadow: ShadowRoot | null = null;
    try {
      shadow = el.shadowRoot;
    } catch {
      shadow = null;
    }
    if (shadow && shadow.nodeType === 11 && shadow.host === el && depth < MAX_SHADOW_DEPTH) {
      collectDomTree(shadow, doc, controls, roots, visitedRoots, depth + 1);
    }
  }
}

function isFillableElement(el: Element): el is HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement {
  if (
    !(el instanceof HTMLInputElement) &&
    !(el instanceof HTMLTextAreaElement) &&
    !(el instanceof HTMLSelectElement)
  ) {
    return false;
  }
  if (
    el.disabled ||
    ((el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) && el.readOnly)
  ) {
    return false;
  }
  if (el instanceof HTMLInputElement) {
    const t = (el.type || 'text').toLowerCase();
    if (['hidden', 'submit', 'button', 'checkbox', 'radio', 'file', 'image', 'reset'].includes(t)) {
      return false;
    }
  }
  if (el.closest('[hidden], [aria-hidden="true"], [inert]')) {
    return false;
  }
  const doc = el.ownerDocument;
  const win = doc?.defaultView;
  let hasFixedAncestor = false;
  let prev: Element | null = null;
  let cur: Element | null = el;
  const visitedAncestors = new Set<Element>();
  while (cur) {
    if (visitedAncestors.has(cur)) {
      return false;
    }
    visitedAncestors.add(cur);
    if (
      cur.hasAttribute('hidden') ||
      cur.hasAttribute('inert') ||
      cur.getAttribute('aria-hidden')?.toLowerCase() === 'true'
    ) {
      return false;
    }
    if (cur.tagName.toLowerCase() === 'details' && !cur.hasAttribute('open')) {
      const directSummary = Array.from(cur.children).find((c) => c.tagName.toLowerCase() === 'summary');
      if (!directSummary || !prev || (prev !== directSummary && !directSummary.contains(prev))) {
        return false;
      }
    }
    const isTarget = cur === el;
    const inlineCheck = isStyleHidden((cur as HTMLElement).style, isTarget);
    if (inlineCheck.hidden) return false;
    if (inlineCheck.isFixed) hasFixedAncestor = true;

    const rawStyle = cur.getAttribute('style') || '';
    if (rawStyle) {
      if (/content-visibility\s*:\s*hidden/i.test(rawStyle)) {
        return false;
      }
      const rawClipPath = /(?:^|;)\s*clip-path\s*:\s*([^;]+)/i.exec(rawStyle)?.[1] || '';
      const rawClip = /(?:^|;)\s*clip\s*:\s*([^;]+)/i.exec(rawStyle)?.[1] || '';
      if (isClipHiding(rawClipPath, rawClip)) {
        return false;
      }
    }

    if (win && typeof win.getComputedStyle === 'function') {
      const cs = win.getComputedStyle(cur);
      const computedCheck = isStyleHidden(cs, isTarget);
      if (computedCheck.hidden) return false;
      if (computedCheck.isFixed) hasFixedAncestor = true;
    }
    prev = cur;
    cur = getComposedParentElement(cur);
  }

  if (typeof el.getBoundingClientRect === 'function') {
    const rect = el.getBoundingClientRect();
    const isAllZeroRect =
      rect.width === 0 &&
      rect.height === 0 &&
      rect.top === 0 &&
      rect.left === 0 &&
      rect.right === 0 &&
      rect.bottom === 0;
    const rootRect = doc?.documentElement?.getBoundingClientRect?.();
    const bodyRect = doc?.body?.getBoundingClientRect?.();
    const hasLayoutEngine =
      (rootRect?.width ?? 0) > 0 ||
      (rootRect?.height ?? 0) > 0 ||
      (bodyRect?.width ?? 0) > 0 ||
      (bodyRect?.height ?? 0) > 0 ||
      (doc?.documentElement?.clientWidth ?? 0) > 0;
    if (!isAllZeroRect || hasLayoutEngine) {
      if (rect.width <= 1 || rect.height <= 1) {
        return false;
      }
      const scrollX = win?.scrollX || 0;
      const scrollY = win?.scrollY || 0;
      if (hasFixedAncestor) {
        const vw = win?.innerWidth || 0;
        const vh = win?.innerHeight || 0;
        if (rect.right <= 0 || rect.bottom <= 0 || (vw > 0 && rect.left >= vw) || (vh > 0 && rect.top >= vh)) {
          return false;
        }
      } else if (rect.right + scrollX <= 0 || rect.bottom + scrollY <= 0) {
        return false;
      }
    }
  }
  return true;
}

function isCompatibleControlForField(
  fieldKey: string,
  ctrl: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement,
): boolean {
  const inputType = ctrl instanceof HTMLInputElement ? (ctrl.type || 'text').toLowerCase() : '';
  if (ctrl instanceof HTMLInputElement && inputType === 'search') {
    return false;
  }
  if (fieldKey === 'password') {
    return ctrl instanceof HTMLInputElement && inputType === 'password';
  }
  if (fieldKey === 'cvv') {
    return ctrl instanceof HTMLInputElement && ['text', 'tel', 'number', 'password'].includes(inputType);
  }
  if (fieldKey === 'card_number') {
    return ctrl instanceof HTMLInputElement && ['text', 'tel', 'number'].includes(inputType);
  }
  if (['doc_number', 'bank_accounts', 'unified_social_credit_code'].includes(fieldKey)) {
    return ctrl instanceof HTMLInputElement && !['url', 'email', 'password'].includes(inputType);
  }
  if (['expiry', 'expiry_month', 'expiry_year'].includes(fieldKey)) {
    return (
      ctrl instanceof HTMLSelectElement ||
      (ctrl instanceof HTMLInputElement && !['url', 'email', 'password'].includes(inputType))
    );
  }
  return true;
}

function coercePrimaryString(fieldKey: string, raw: unknown): string {
  if (typeof raw === 'string') return raw.trim();
  if (typeof raw === 'number') return String(raw);
  if (Array.isArray(raw) && raw.length > 0) {
    const first = raw.find((x) => x && typeof x === 'object' && (x as Record<string, unknown>).primary) ?? raw[0];
    if (typeof first === 'string') return first.trim();
    if (first && typeof first === 'object') {
      const rec = first as Record<string, unknown>;
      if (fieldKey === 'phones') return String(rec.number || '').trim();
      if (fieldKey === 'emails') return String(rec.address || '').trim();
      if (fieldKey === 'addresses') return String(rec.full_address || rec.address || '').trim();
      if (fieldKey === 'bank_accounts') return String(rec.account_number || rec.account_no || '').trim();
    }
  }
  return '';
}

function collectAssociatedLabelText(
  el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement,
  doc: Document,
): string {
  const texts: string[] = [];
  const seen = new Set<Element>();
  const pushNode = (node: Element | null | undefined) => {
    if (!node || seen.has(node)) return;
    seen.add(node);
    const txt = (node.textContent || '').replace(/\s+/g, ' ').trim();
    if (txt) texts.push(txt.slice(0, 120));
  };

  if ('labels' in el && el.labels) {
    for (const lbl of Array.from(el.labels)) {
      pushNode(lbl);
    }
  }
  const parentLabel = el.closest('label');
  if (parentLabel) {
    pushNode(parentLabel);
  }
  const rootNode = typeof el.getRootNode === 'function' ? el.getRootNode() : doc;
  const queryRoot: Document | ShadowRoot =
    rootNode && 'querySelectorAll' in rootNode ? (rootNode as Document | ShadowRoot) : doc;

  if (el.id) {
    for (const lbl of Array.from(queryRoot.querySelectorAll('label[for]'))) {
      if (lbl.getAttribute('for') === el.id) {
        pushNode(lbl);
      }
    }
  }
  const labelledBy = (el.getAttribute('aria-labelledby') || '').trim();
  if (labelledBy) {
    for (const refId of labelledBy.split(/\s+/)) {
      if (!refId) continue;
      const refEl =
        'getElementById' in queryRoot && typeof queryRoot.getElementById === 'function'
          ? queryRoot.getElementById(refId)
          : null;
      pushNode(refEl);
    }
  }
  return texts.join(' ');
}

function controlSignalText(
  el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement,
  doc: Document,
): string {
  const parts = [
    el.getAttribute('autocomplete') || '',
    el.getAttribute('name') || '',
    el.id || '',
    el.getAttribute('placeholder') || '',
    el.getAttribute('aria-label') || '',
    collectAssociatedLabelText(el, doc),
  ];
  return parts.join(' ').trim();
}

export function fillFieldsInDocument(
  doc: Document,
  fields: Record<string, unknown>,
  selectorMap: Record<string, string> = {},
): BlindFillResult {
  const filledFields: string[] = [];
  const skippedFields: string[] = [];

  const expanded: Record<string, unknown> = { ...fields };
  const hasSyntheticExpiry = Boolean(expanded.expiry_month && expanded.expiry_year && !expanded.expiry);
  if (hasSyntheticExpiry) {
    const m = String(expanded.expiry_month).padStart(2, '0');
    const y = String(expanded.expiry_year).slice(-2);
    expanded.expiry = `${m}/${y}`;
  }

  const rawControls: Element[] = [];
  const searchableRoots: Array<Document | ShadowRoot> = [];
  collectDomTree(doc, doc, rawControls, searchableRoots, new Set<Node>(), 0);
  const allControls = rawControls.filter(isFillableElement);
  const used = new Set<Element>();

  const orderedEntries = Object.entries(expanded).sort(([a], [b]) => {
    const ia = MATCH_PRIORITY.indexOf(a);
    const ib = MATCH_PRIORITY.indexOf(b);
    return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib);
  });

  for (const [fieldKey, rawVal] of orderedEntries) {
    if (
      fieldKey === 'expiry' &&
      hasSyntheticExpiry &&
      filledFields.includes('expiry_month') &&
      filledFields.includes('expiry_year')
    ) {
      continue;
    }
    const strVal = coercePrimaryString(fieldKey, rawVal);
    if (!strVal) {
      skippedFields.push(fieldKey);
      continue;
    }

    let target: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null = null;
    const explicitSel = selectorMap[fieldKey];
    if (explicitSel) {
      try {
        outer: for (const root of searchableRoots) {
          for (const cand of Array.from(root.querySelectorAll(explicitSel))) {
            if (
              cand.ownerDocument === doc &&
              isFillableElement(cand) &&
              isCompatibleControlForField(fieldKey, cand) &&
              !used.has(cand)
            ) {
              target = cand;
              break outer;
            }
          }
        }
      } catch {
        // Invalid selector falls through to semantic matching
      }
    }

    if (!target) {
      const pattern = FIELD_PATTERNS[fieldKey];
      if (pattern) {
        for (const ctrl of allControls) {
          if (used.has(ctrl)) continue;
          if (!isCompatibleControlForField(fieldKey, ctrl)) continue;
          const signal = controlSignalText(ctrl, doc);
          if (fieldKey === 'password') {
            if (NON_PASSWORD_SECRET_SIGNAL.test(signal)) continue;
            target = ctrl;
            break;
          }
          if (
            fieldKey === 'full_name' &&
            ((ctrl.getAttribute('autocomplete') || '').toLowerCase() === 'name' ||
              (ctrl.getAttribute('name') || '').toLowerCase() === 'name' ||
              ctrl.id.toLowerCase() === 'name')
          ) {
            target = ctrl;
            break;
          }
          if (pattern.test(signal)) {
            target = ctrl;
            break;
          }
        }
      }
    }

    if (target && setNativeControlValue(target, strVal, fieldKey)) {
      used.add(target);
      filledFields.push(fieldKey);
    } else {
      skippedFields.push(fieldKey);
    }
  }

  const finalSkipped =
    hasSyntheticExpiry && filledFields.includes('expiry')
      ? skippedFields.filter((k) => k !== 'expiry_month' && k !== 'expiry_year')
      : skippedFields;

  return { filledFields, skippedFields: finalSkipped };
}
