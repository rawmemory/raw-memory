# HTML → Markdown extraction lab

Run this experiment on isolated, offline page snapshots. It uses the extension's synchronous extractor,
DOM candidate, pre-reader filter and post-reader redaction and length cap. It never installs an extension,
attaches to a running browser, fetches an alternate representation, or sends events to the Hub.
The lab has a separate lockfile. WebXtract and Turndown are lab-only dependencies.
The browser build uses Readability and unified for eligible articles containing code or tables.
It checks the filtered source against the reader output before conversion, keeps the source if
preformatted text or table counts differ, and uses its own renderer for rich lists and alignment.
The `current` row includes these production decisions. The `guarded` row is the earlier prototype.

## Reproduce

From `extensions/browser`, with Node 22 or later and Chrome installed, run the following.

```sh
npm ci
npm --prefix lab ci --ignore-scripts
npm --prefix lab test
ROUNDS=18 npm run --silent bench:markdown > /tmp/markdown-results.json
```

Set `CHROME_PATH` to a compatible Chrome executable if needed. The runner launches headless Chrome
with a fresh context per document. HTTP requests can only receive the one locally supplied document.
The browser stays offline, service workers are blocked, and CSP blocks scripts, forms and external assets.
Inline styles remain active. These pages do not reproduce interactions, hydration or live stylesheets.

The default corpus contains synthetic examples only. To add independently reviewed **public** snapshots,
set `SNAPSHOTS` to a local directory containing `cases.json` and a corresponding `<id>.html` per row.
The runner only reads these files. An example manifest follows. Use the SHA-256 of the original bytes.
For non-UTF-8 files, set the optional `charset` field to the original character encoding.

```json
[{
  "id": "guide",
  "url": "https://example.org/guide",
  "group": "docs",
  "sha256": "replace-with-digest",
  "must": ["Introduction", "Worked example"],
  "avoid": ["Sign up"],
  "codeSelector": "main pre",
  "codeCount": 1,
  "links": ["https://example.org/reference"],
  "tables": 1,
  "holdout": true
}]
```

Do not use personal browsing exports, logged-in pages or links with query strings. Keep real snapshots
and manifests out of git. The report contains IDs, hashes, counts, selected engines and timing samples.
It omits page text, extracted Markdown and URLs. Treat untrusted pages as data even in this lab.

## Comparisons

| Key | Path |
| --- | --- |
| current | Production `extractPageArticle`, including all synchronous fallbacks. The actual winning engine is recorded. |
| dom | Existing SPA/DOM candidate alone, which can be empty. |
| webxtract | [WebXtract](https://github.com/taehnkim/webxtract/blob/main/docs/document-mode.md) browser bundle in experimental Markdown mode, on a filtered clone. |
| turndown | Main scope → [Turndown](https://github.com/mixmark-io/turndown) with GFM. |
| unified | Same scope → [hast-util-to-mdast](https://github.com/syntax-tree/hast-util-to-mdast) and mdast Markdown output with GFM. |
| readability | [Mozilla Readability](https://github.com/mozilla/readability) → Turndown with GFM. |
| readerUnified | Readability → unified. |
| guarded | Readability → unified, switching to the main scope if the reader changed the ordered preformatted texts or table count. |
| routed | Use WebXtract for documents without a preformatted block or a table within main/article. Otherwise use guarded. |

Main scope removes navigation, asides and footers, then selects a unique article, main landmark or body.
Guarding checks intermediate HTML. It cannot guarantee that a Markdown serializer will preserve every block.
The two exploratory strategies are evaluated alongside the basic paths. The runner does not tune them from
expected labels. The small supplemental set tagged `holdout` is a replication sample, not a blind benchmark.

## Interpret the data

- `must` counts case-sensitive, whitespace-normalized text probes in Markdown tokens. `noise` counts
  unwanted control phrases, lower is better. Both are partial checks. `allAnchors` requires all must-haves
  and zero noise, and does not imply fidelity of code, links or tables.
- `codes` matches complete Markdown code tokens against rendered `innerText` or authored fixture strings,
  one reference per match. Line endings and one surrounding newline are normalized. Indentation matters.
  A visible code snippet flattened to plain text fails. A large programming manual can dominate this count.
- `links` matches designated destinations resolved relative to the page. `tables` checks GFM table count
  capped at the expected minimum. It does not check each cell. `truncated` refers to the 60,000 UTF-16
  unit output cap only. No metric alone establishes completeness.
- Two warmups per path precede rotating timed rounds on each document. Use a multiple of nine rounds to
  balance positions. Percentiles pool individual conversions in each corpus. Browser wall time includes
  input preparation, extraction and redaction. It excludes launch, navigation, module load, scoring and IPC.
  Empty results count. Changes in the input DOM, unstable output, leaked canaries or exceptions abort the run.
- Timings do not measure idle CPU, memory or the cost of an installed extension. Cross-check cold start,
  scrolling and dynamic pages separately before changing production behavior.
