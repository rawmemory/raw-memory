/** Local previews only. Never emit, navigate to or reload an image URL.
 * Only the pixels of an already rendered image enter a fresh canvas. */
import { isAiDomainBlocked } from './sanitizer';

export interface ImagePreview {
  position: number;
  /** Base64 PNG, without a data URL prefix. */
  png: string;
}

const PNG = 'data:image/png;base64,';
const MAX_IMAGE = 192 * 1024;
const MAX_TURN = 384 * 1024;
const MAX_IMAGES = 6;
const DECORATION = [
  'img[role="none" i]', 'img[role="presentation" i]', '.avatar', '.emoji', '.icon', '.logo', '.badge',
  '[data-testid*="avatar" i]', '[data-testid*="icon" i]', 'a[download]',
  'svg', 'math', 'mjx-container', '.katex',
].join(',');
const TRACKER = /(?:^|[\/_.?&=-])(?:favicon|icon|emoji|avatar|logo|badge|pixel|track(?:er|ing)?|beacon|spacer|analytics)(?:[\/_.?&=-]|$)/i;

function inlineRaster(src: string): boolean {
  // An untrusted MIME declaration alone is not a raster signature.
  const match = /^data:image\/(png|jpeg|webp|gif|avif);base64,/i.exec(src);
  if (!match || src.length > 16 * 1024 * 1024) return false;
  const bytes = atob(src.slice(match[0].length, match[0].length + 24));
  switch (match[1].toLowerCase()) {
    case 'png': return bytes.startsWith('\x89PNG\r\n\x1a\n');
    case 'jpeg': return bytes.startsWith('\xff\xd8\xff');
    case 'webp': return bytes.startsWith('RIFF') && bytes.slice(8, 12) === 'WEBP';
    case 'gif': return /^GIF8[79]a/.test(bytes);
    case 'avif': return /^ftypavi[fs]/.test(bytes.slice(4));
    default: return false;
  }
}

function rasterSource(img: HTMLImageElement, src: string, blockedDomains: string[]): boolean {
  if (/^data:/i.test(src)) return inlineRaster(src);
  if (!src.startsWith('https://') || src.length > 8192 || isAiDomainBlocked(src, blockedDomains)) return false;
  const url = new URL(src);
  if (url.username || url.password) return false;
  const path = decodeURIComponent(decodeURIComponent(url.pathname + url.search));
  if (/svg/i.test(path) || TRACKER.test(url.hostname + path)) return false;
  // Prefer a browser-reported type, including for extensionless assets.
  // A browser without this hint must at least have a known raster suffix.
  const timing = img.ownerDocument.defaultView?.performance;
  const resource = timing?.getEntriesByName?.(src, 'resource').at(-1) as
    (PerformanceEntry & { contentType?: string }) | undefined;
  const type = resource?.contentType;
  return type ? /^image\/(?:png|jpeg|webp|gif|avif)$/i.test(type)
    : /\.(?:png|jpe?g|webp|gif|avif)$/i.test(url.pathname);
}

function encode(img: HTMLImageElement, width: number, height: number): string | undefined {
  const canvas = img.ownerDocument.createElement('canvas');
  let scale = Math.min(1, 1600 / Math.max(width, height), Math.sqrt(1_000_000 / (width * height)));
  try {
    for (let pass = 0; pass < 3; pass++) {
      canvas.width = Math.max(1, Math.floor(width * scale));
      canvas.height = Math.max(1, Math.floor(height * scale));
      const context = canvas.getContext('2d');
      if (!context) return;
      context.drawImage(img, 0, 0, canvas.width, canvas.height);
      // Origin-unclean canvases throw. Never retry by requesting the source.
      const encoded = canvas.toDataURL('image/png');
      if (!encoded.startsWith(PNG) || encoded.length <= PNG.length) return;
      const length = encoded.length - PNG.length;
      if (length <= MAX_IMAGE) return encoded.slice(PNG.length);
      scale *= 0.85 * Math.sqrt(MAX_IMAGE / length);
    }
  } finally {
    canvas.width = canvas.height = 0;
  }
}

// A URL is not an image identity. Reused nodes can change source, and two
// downloads of the same URL can contain different pixels.
type Cached = {src: string; width: number; height: number; png?: string};
const cache = new WeakMap<HTMLImageElement, Cached>();
const watched = new WeakSet<HTMLImageElement>();

function preview(img: HTMLImageElement, blockedDomains: string[]): string | undefined {
  const src = img.currentSrc;
  const width = img.naturalWidth;
  const height = img.naturalHeight;
  if (!img.complete || !src || !width || !height || !img.isConnected) return;
  // With a reused, non-responsive image the browser may still display the
  // previous source while its replacement is pending.
  if (img.hasAttribute('src') && !img.srcset && !img.closest('picture') && img.src !== src) return;
  // Policy can change while the same node and resource stay mounted.
  // Discard any old pixels on denial, even if there has been no load event.
  let allowed = false;
  try {
    allowed = rasterSource(img, src, blockedDomains);
  } catch { /* Malformed source or policy. Leave the placeholder alone. */ }
  if (!allowed) {
    cache.delete(img);
    return;
  }
  const entry = cache.get(img);
  if (entry?.src === src && entry.width === width && entry.height === height) return entry.png;
  if (!watched.has(img)) {
    const invalidate = () => cache.delete(img);
    img.addEventListener('load', invalidate);
    img.addEventListener('error', invalidate);
    watched.add(img);
  }
  const result: Cached = {src, width, height};
  try {
    result.png = encode(img, width, height);
  } catch {
    // Unknown type, cross-origin image or unavailable canvas. Keep the gap.
  }
  cache.set(img, result);
  return result.png;
}

/** One instance per message, after the same visibility checks as its text.
 * Keep ordinals stable even if a preceding image didn't load or was denied. */
export class TurnPreviews {
  constructor(private readonly blockedDomains: string[]) {}

  private position = 0;
  private remaining = MAX_TURN;
  private readonly images: ImagePreview[] = [];

  placeholder(img: HTMLImageElement): string {
    if (img.closest(DECORATION) ||
        (img.naturalWidth > 0 && img.naturalWidth <= 24) || (img.naturalHeight > 0 && img.naturalHeight <= 24) ||
        (img.hasAttribute('width') && img.width <= 24) || (img.hasAttribute('height') && img.height <= 24)) {
      return '';
    }
    if (img.complete && img.naturalWidth && img.naturalHeight) {
      const bounds = img.getBoundingClientRect();
      if (bounds.width <= 24 || bounds.height <= 24) return '';
    }
    const position = ++this.position;
    if (position <= MAX_IMAGES && this.remaining > 0) {
      const png = preview(img, this.blockedDomains);
      if (png && png.length <= this.remaining) {
        this.remaining -= png.length;
        this.images.push({position, png});
      }
    }
    return '[图片 ' + position + ']';
  }

  retained(text: string): ImagePreview[] {
    // Do not associate a preview with a truncated or ambiguous placeholder.
    return this.images.filter(({position}) => {
      const marker = '[图片 ' + position + ']';
      const start = text.indexOf(marker);
      return start !== -1 && text.lastIndexOf(marker) === start;
    });
  }
}
