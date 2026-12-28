"""Comprehensive tests for REC-284: Workbench Markdown engine, preview stripper, XSS hygiene & 4-surface integration."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _ASSETS_DIR, _WORKBENCH_JS_MODULES, _render_workbench_html

_REPO_ROOT = Path(__file__).resolve().parent.parent

GOLDEN_MARKDOWN = """---
title: Golden Memory Spec
tags: [markdown, local-first]
owner: self
reviewers:
  - alice
  - bob
---

# 一级标题：Markdown 底座

## 二级标题与中英文标点

这是**「核心原则」**，采用**本地优先（Local-First）**策略，以及***粗斜体***、*斜体*、_latin_italic_、~~已废弃规则~~。
变量名 `raw_memory_v2` 和正文里的 local_first_storage 与 2 * 3 * 4 绝不能被误伤。
行内代码保护：`*not_italic* _not_em_ [not](https://example.com) [[not_wiki]]` 以及 ``code with `tick` inside``。

### 三级标题：多级嵌套与任务清单

- 顶级要点 A
  - 二级要点 A1
    1. 三级编号一
    2. 三级编号二
  - [x] 已完成子任务
  - [ ] 待完成子任务
- 顶级要点 B

#### 四级标题：连续引用与 Callout

> 第一行连续引用，包含**加粗**。
> 第二行属于同一个引用块：
> - 引用内列表项一
> - 引用内列表项二

> [!NOTE]
> 这是默认备注提示框，包含 `inline_code`。

> [!TIP] 自定义技巧标题
> - 善用快捷键 `⌘K`
> - 支持 [[wiki/arch|系统架构]] 与 [[memory-spec]]

> [!IMPORTANT]
> 本地优先与严格隐私红线。

> [!WARNING]
> 注意控制长表格在窄屏横向滚动。

> [!CAUTION]
> 严禁执行不可信正文里的脚本。

##### 五级标题：GFM 表格

| 模块 | 对齐居中 | 延迟 |
| :--- | :---: | ---: |
| 渲染引擎 | `a | b` | **2ms** |
| 摘要清洗 | [文档](https://rawmemory.app/docs) | 0.5ms |

###### 六级标题：多语言代码块与链接

```python
# Compute local score
def score(n):
    return "ok" if n > 0 else "none"
```

~~~bash
echo "hello raw-memory"
~~~

安全链接：[Wikipedia](https://en.wikipedia.org/wiki/Foo_(bar))、[联系邮箱](mailto:hello@rawmemory.app)、<https://rawmemory.app>、![架构图](https://rawmemory.app/arch.png)。

---

结尾段落。
"""


def _find_jsdom_node_modules() -> Path | None:
    candidates: list[Path] = [_REPO_ROOT / "extensions" / "browser" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_REPO_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = (_REPO_ROOT / common_path).resolve()
            candidates.append(common_path.parent / "extensions" / "browser" / "node_modules")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "jsdom").is_dir():
            return cand
    return None


def _run_jsdom(tmp_path: Path, name: str, script: str, payload: dict) -> dict:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for REC-284 JSDOM tests"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_rec284_golden_markdown_renderer_and_frontmatter(tmp_path: Path) -> None:
    """Verify full GFM AST rendering: H1-H6, CJK bold, nested lists, tasks, continuous quotes, callouts, tables, code, wikilinks & frontmatter."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
  },
});

const w = dom.window;
const doc = w.document;

const htmlDefault = w.renderSafeMarkdown(payload.golden, { enableWikiLinks: true });
const htmlWithFm = w.renderSafeMarkdown(payload.golden, { enableWikiLinks: true, showFrontmatter: true });

const box = doc.createElement('div');
box.innerHTML = htmlDefault;

const fmBox = doc.createElement('div');
fmBox.innerHTML = htmlWithFm;

const headings = [1, 2, 3, 4, 5, 6].map((n) => box.querySelector(`h${n}`)?.textContent?.trim() || '');
const strongTexts = Array.from(box.querySelectorAll('strong')).map((el) => el.textContent);
const emTexts = Array.from(box.querySelectorAll('em')).map((el) => el.textContent);
const delTexts = Array.from(box.querySelectorAll('del')).map((el) => el.textContent);
const codeTexts = Array.from(box.querySelectorAll(':not(pre) > code')).map((el) => el.textContent);

const nestedUlDepth = Boolean(box.querySelector('ul > li > ul > li > ol > li'));
const taskItems = Array.from(box.querySelectorAll('.md-task-item')).map((li) => ({
  checked: Boolean(li.querySelector('.md-task-box.is-checked')),
  text: li.querySelector('.md-task-text')?.textContent?.trim() || '',
}));

const blockquotes = box.querySelectorAll('blockquote');
const bqHasNestedList = Boolean(blockquotes[0] && blockquotes[0].querySelector('ul > li'));
const bqHasTwoLines = Boolean(blockquotes[0] && blockquotes[0].textContent.includes('第一行连续引用') && blockquotes[0].textContent.includes('第二行属于同一个引用块'));

const calloutTypes = Array.from(box.querySelectorAll('.md-callout')).map((el) => ({
  type: el.dataset.callout,
  title: el.querySelector('.md-callout-title')?.textContent?.trim() || '',
  hasList: Boolean(el.querySelector('ul > li')),
}));

const thAligns = Array.from(box.querySelectorAll('.md-table-wrap th')).map((th) => th.style.textAlign);
const tablePipeInCode = box.querySelector('.md-table-wrap tbody td:nth-child(2) code')?.textContent || '';

const codeBlocks = Array.from(box.querySelectorAll('.md-code-block')).map((cb) => ({
  lang: cb.querySelector('.md-code-lang')?.textContent?.trim() || '',
  hasCopyBtn: Boolean(cb.querySelector('[data-md-action="copy-code"]')),
  hasInlineOnclick: Boolean(cb.querySelector('[onclick]')),
  codeText: cb.querySelector('pre code')?.textContent || '',
  hasHighlightSpan: Boolean(cb.querySelector('pre code .md-hl-kw')),
}));

const links = Array.from(box.querySelectorAll('a')).map((a) => ({
  href: a.getAttribute('href'),
  target: a.getAttribute('target'),
  rel: a.getAttribute('rel'),
  text: a.textContent.trim(),
}));

const wikiLinks = Array.from(box.querySelectorAll('.kn-md-wikilink')).map((b) => ({
  target: b.dataset.wikiTarget,
  text: b.textContent.trim(),
}));

console.log(JSON.stringify({
  headings,
  strongTexts,
  emTexts,
  delTexts,
  codeTexts,
  snakeUntouched: box.textContent.includes('local_first_storage') && !emTexts.includes('first'),
  mathUntouched: box.textContent.includes('2 * 3 * 4'),
  nestedUlDepth,
  taskItems,
  blockquoteCount: blockquotes.length,
  bqHasNestedList,
  bqHasTwoLines,
  calloutTypes,
  thAligns,
  tablePipeInCode,
  codeBlocks,
  links,
  wikiLinks,
  imgCount: box.querySelectorAll('img').length,
  hasHr: Boolean(box.querySelector('hr')),
  defaultStripsFm: !box.textContent.includes('Golden Memory Spec') && !box.textContent.includes('alice'),
  optShowsFm: Boolean(fmBox.querySelector('details.md-frontmatter')) && fmBox.textContent.includes('Golden Memory Spec') && fmBox.textContent.includes('alice, bob'),
  hasNullLeak: htmlDefault.includes('\u0000') || htmlWithFm.includes('\u0000'),
}));
"""
    out = _run_jsdom(
        tmp_path,
        "rec284_golden",
        script,
        {"html": _render_workbench_html(), "golden": GOLDEN_MARKDOWN},
    )
    assert out["hasNullLeak"] is False
    assert out["headings"] == [
        "一级标题：Markdown 底座",
        "二级标题与中英文标点",
        "三级标题：多级嵌套与任务清单",
        "四级标题：连续引用与 Callout",
        "五级标题：GFM 表格",
        "六级标题：多语言代码块与链接",
    ]
    assert "「核心原则」" in out["strongTexts"]
    assert "本地优先（Local-First）" in out["strongTexts"]
    assert "斜体" in out["emTexts"]
    assert "latin_italic" in out["emTexts"]
    assert "已废弃规则" in out["delTexts"]
    assert "*not_italic* _not_em_ [not](https://example.com) [[not_wiki]]" in out["codeTexts"]
    assert "code with `tick` inside" in out["codeTexts"]
    assert out["snakeUntouched"] is True
    assert out["mathUntouched"] is True
    assert out["nestedUlDepth"] is True
    assert out["taskItems"] == [
        {"checked": True, "text": "已完成子任务"},
        {"checked": False, "text": "待完成子任务"},
    ]
    assert out["blockquoteCount"] == 1
    assert out["bqHasNestedList"] is True
    assert out["bqHasTwoLines"] is True
    assert [c["type"] for c in out["calloutTypes"]] == ["note", "tip", "important", "warning", "caution"]
    assert out["calloutTypes"][1]["title"] == "自定义技巧标题"
    assert out["calloutTypes"][1]["hasList"] is True
    assert out["thAligns"] == ["left", "center", "right"]
    assert out["tablePipeInCode"] == "a | b"
    assert len(out["codeBlocks"]) == 2
    assert out["codeBlocks"][0]["lang"] == "python"
    assert out["codeBlocks"][0]["hasCopyBtn"] is True
    assert out["codeBlocks"][0]["hasInlineOnclick"] is False
    assert out["codeBlocks"][0]["hasHighlightSpan"] is True
    assert 'def score(n):\n    return "ok" if n > 0 else "none"' in out["codeBlocks"][0]["codeText"]
    assert out["codeBlocks"][1]["lang"] == "bash"
    assert out["codeBlocks"][1]["codeText"] == 'echo "hello raw-memory"'
    assert out["imgCount"] == 0, "Untrusted Markdown must never emit <img> tags"
    assert out["hasHr"] is True
    assert out["defaultStripsFm"] is True
    assert out["optShowsFm"] is True
    hrefs = {ln["href"] for ln in out["links"]}
    assert "https://en.wikipedia.org/wiki/Foo_(bar)" in hrefs
    assert "mailto:hello@rawmemory.app" in hrefs
    assert "https://rawmemory.app" in hrefs
    assert "https://rawmemory.app/arch.png" in hrefs
    assert all(ln["target"] == "_blank" and ln["rel"] == "noopener noreferrer" for ln in out["links"])
    assert out["wikiLinks"] == [
        {"target": "wiki/arch", "text": "系统架构"},
        {"target": "memory-spec", "text": "memory-spec"},
    ]


def test_rec284_xss_security_vectors_fail_closed(tmp_path: Path) -> None:
    """Verify every XSS payload (tags, on*=, obfuscated schemes, nested markdown, code lang, callout, frontmatter) is escaped or blocked."""
    xss_markdown = "\n\n".join(
        [
            "---",
            "title: <script>window.__xss=1</script>",
            "note: <img src=x onerror=\"window.__xss=2\">",
            "---",
            "",
            "<script>window.__xss=3</script>",
            '<img src=x onerror="window.__xss=4">',
            '<svg onload="window.__xss=5"></svg>',
            '<iframe src="javascript:window.__xss=6"></iframe>',
            "[js](javascript:window.__xss=7)",
            "[mixed](JaVaScRiPt:alert(1))",
            "[spaced](   javascript : alert(1))",
            "[ent-tab](java&#x09;script:alert(1))",
            "[ent-dec](&#106;avascript:alert(1))",
            "[ent-pad](&#000000106;avascript:alert(1))",
            "[ent-colon](javascript&colon;alert(1))",
            "[pct](%6a%61%76%61%73%63%72%69%70%74%3aalert(1))",
            "[vbs](vbscript:msgbox(1))",
            "[data-html](data:text/html,<script>window.__xss=8</script>)",
            "[data-b64](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
            "![img-js](javascript:alert(1)) ![img-data](data:image/svg+xml,<svg onload=1>)",
            "[[javascript:alert(9)]] [[java&#x09;script:alert(10)]] [[data:text/html,hi]]",
            "[nested **bold** `<img onerror=1>`](javascript:alert(11))",
            '[attr-break](https://example.com" onclick="window.__xss=12)',
            "[nest-file](https://example.com/[x](file:///foo) ) [b](https://x.com/onmouseover=window.__xss=13//)",
            "> [!NOTE] <img src=x onerror=\"window.__xss=14\">",
            "> <script>window.__xss=15</script>",
            "",
            "| <svg onload=1> | [bad](javascript:alert(1)) |",
            "| --- | --- |",
            "| <img src=x onerror=1> | `ok` |",
            "",
            '```python" onmouseover="window.__xss=16',
            "<script>window.__xss=17</script>",
            "```",
        ]
    )

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__xss = 0;
    w.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
  },
});

const w = dom.window;
const doc = w.document;
const host = doc.createElement('div');
host.innerHTML = w.renderSafeMarkdown(payload.xssMd, { enableWikiLinks: true, showFrontmatter: true });
doc.body.appendChild(host);

const allEls = Array.from(host.querySelectorAll('*'));
const onAttrs = [];
const badHrefs = [];
for (const el of allEls) {
  for (const attr of Array.from(el.attributes)) {
    if (/^on/i.test(attr.name)) onAttrs.push(`${el.tagName}:${attr.name}=${attr.value}`);
    if (attr.name === 'href') {
      const v = attr.value.replace(/\s+/g, '').toLowerCase();
      if (/^(?:javascript|vbscript|data):/.test(v)) badHrefs.push(attr.value);
    }
  }
}
const nonCalloutSvgs = Array.from(host.querySelectorAll('svg')).filter((s) => !s.classList.contains('md-callout-ic'));
const badWikiTargets = Array.from(host.querySelectorAll('.kn-md-wikilink'))
  .map((b) => b.dataset.wikiTarget || '')
  .filter((t) => /javascript|vbscript|data/i.test(t));

console.log(JSON.stringify({
  xss: w.__xss,
  scriptCount: host.querySelectorAll('script').length,
  imgCount: host.querySelectorAll('img').length,
  iframeCount: host.querySelectorAll('iframe').length,
  nonCalloutSvgCount: nonCalloutSvgs.length,
  onAttrs,
  badHrefs,
  badWikiTargets,
  blockedLinkCount: host.querySelectorAll('.md-blocked-link').length,
  hasNullLeak: host.innerHTML.includes('\u0000'),
}));
"""
    out = _run_jsdom(
        tmp_path,
        "rec284_xss",
        script,
        {"html": _render_workbench_html(), "xssMd": xss_markdown},
    )
    assert out["xss"] == 0
    assert out["scriptCount"] == 0
    assert out["imgCount"] == 0
    assert out["iframeCount"] == 0
    assert out["nonCalloutSvgCount"] == 0
    assert out["onAttrs"] == []
    assert out["badHrefs"] == []
    assert out["badWikiTargets"] == []
    assert out["blockedLinkCount"] >= 10
    assert out["hasNullLeak"] is False


def test_rec284_strip_markdown_for_preview_zero_raw_symbols(tmp_path: Path) -> None:
    """Verify stripMarkdownForPreview eliminates every raw Markdown symbol while preserving meaningful prose & code calls."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  beforeParse(w) {
    w.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
  },
});

const w = dom.window;
const fullPreview = w.stripMarkdownForPreview(payload.golden, 0);
const shortPreview = w.stripMarkdownForPreview(payload.golden, 60);
const codePreserved = w.stripMarkdownForPreview('调用 handlers[key](payload) 与 [raw-memory](核心引擎) 保留 local_first_storage 与 2 * 3 * 4');
const htmlStripped = w.stripMarkdownForPreview('## **标题** <script>alert(1)</script> <img src=x onerror=1> [文档](https://example.com) &amp; `code`');
const quoteStripped = w.stripMarkdownForPreview('> 第一行引用\n> > 嵌套引用\n> [!WARNING] 警告正文');

w.showToast('## 已更新 **核心记忆** [详情](https://example.com/a)');
const toastText = w.document.getElementById('toast')?.textContent || '';

console.log(JSON.stringify({
  fullPreview,
  shortPreview,
  codePreserved,
  htmlStripped,
  quoteStripped,
  toastText,
}));
"""
    out = _run_jsdom(
        tmp_path,
        "rec284_strip",
        script,
        {"html": _render_workbench_html(), "golden": GOLDEN_MARKDOWN},
    )
    fp = out["fullPreview"]
    for forbidden in ("**", "~~", "```", "~~~", "`", "](", "![", "[[", "]]", "[!NOTE]", "[!TIP]", "|---", ":---", "Golden Memory Spec", "_latin_italic_"):
        assert forbidden not in fp, f"Raw Markdown token {forbidden!r} leaked into preview: {fp!r}"
    assert not re.search(r"(?:^|\s)#{1,6}\s", fp), f"Heading hash leaked: {fp!r}"
    assert ">" not in out["quoteStripped"] and "[!WARNING]" not in out["quoteStripped"]
    assert out["quoteStripped"] == "第一行引用 嵌套引用 警告正文"
    assert "「核心原则」" in fp
    assert "本地优先（Local-First）" in fp
    assert "系统架构" in fp
    assert "已完成子任务" in fp
    assert len(out["shortPreview"]) <= 64 and out["shortPreview"].endswith("…")
    assert out["codePreserved"] == "调用 handlers[key](payload) 与 [raw-memory](核心引擎) 保留 local_first_storage 与 2 * 3 * 4"
    assert out["htmlStripped"] == "标题 文档 & code"
    assert out["toastText"] == "已更新 核心记忆 详情"


def test_rec284_all_four_workbench_surfaces_and_cmdk_jsdom(tmp_path: Path) -> None:
    """Verify Golden Markdown renders cleanly across Today, Memory Atlas, Knowledge, Project Profiles & CmdK, with zero raw syntax in previews."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const nowMs = Date.now();
const golden = payload.golden;

const copiedLog = [];
const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.__xss = 0;
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error)));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason)));
    w.matchMedia = () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} });
    w.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    Object.defineProperty(w.navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (txt) => { copiedLog.push(txt); },
      },
    });
    const ok = (data) => Promise.resolve({ ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) });
    w.fetch = (url) => {
      const u = String(url);
      if (u.startsWith('/api/v1/feed/memory-diffs')) {
        return ok({
          unread_count: 1,
          batches: [{
            dream_run_key: 'run_golden',
            created_at: nowMs - 1000,
            items: [{
              id: 'diff_golden',
              memory_id: 'mem_golden',
              target_kind: 'memory',
              memory_kind: 'preference',
              change_type: 'added',
              title: '## **Markdown 渲染底座**',
              body: golden,
              project: 'raw-memory',
              primary_source: 'ai_chat',
              created_at: nowMs - 1000,
              reviewed: false,
              evidence_count: 1,
            }],
          }],
        });
      }
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 12, active_memories: 3, new_this_week_memories: 1 },
          rhythm: { streak_days: 5, days: [] },
          recent_feed: [],
          recent_recalls: [{ memory_id: 'mem_golden', title: '## **Markdown 渲染底座**', body: golden, kind: 'preference', ts_ms: nowMs }],
        });
      }
      if (u.startsWith('/api/memory/provenance/')) {
        return ok({
          target: { id: 'mem_golden', title: 'Markdown 渲染底座', body: golden },
          episodes: [{
            id: 'ep_1',
            title: '### **架构评审**',
            summary: '> [!NOTE]\n> 评审摘要 **加粗** [链接](https://rawmemory.app)',
            events: [{
              id: 'ev_1',
              source: 'ai_chat',
              source_label: 'AI 对话',
              actor: 'self',
              t_start: nowMs - 2000,
              snippet: '## 原话 **重点** [文档](https://rawmemory.app/spec)',
            }],
          }],
          supersession_chain: [
            { id: 'dec_1', title: '旧版', body: '## 旧方案 **不支持** `表格`', status: 'superseded', valid_at: nowMs - 9000 },
            { id: 'dec_2', title: '新版', body: '## 新方案 **全面升级**', status: 'active', is_current: true, valid_at: nowMs - 1000 },
          ],
          evidence_total: 1,
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: { profile_key: 'self', static_traits: ['## **后端能力层优先**'], dynamic_focus: [] },
          project_profiles: {
            'raw-memory': { project: 'raw-memory', display_name: 'Raw Memory', summary: golden },
          },
          memories: [{
            id: 'mem_golden',
            kind: 'preference',
            title: '## **Markdown 渲染底座**',
            body: golden,
            project: null,
            scope: 'global',
            privacy_tier: 'shareable',
            trust_level: 'user_direct',
            tags: ['markdown'],
            evidence_count: 1,
            evidence_sources: ['ai_chat'],
            usage_count: 3,
            updated_at: nowMs - 1000,
          }],
          decisions: [],
          summary: { active_memories: 1, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/v1/knowledge/vault/overview')) {
        return ok({
          available: true,
          configured: true,
          vault_mode: 'unified',
          storage: { name: 'MyKnowledge', path: '/tmp/vault' },
          counts: { total: 1, structured_total: 1, local_notes_total: 1, concepts: 1 },
          pages: [{
            rel_path: 'wiki/concepts/golden.md',
            title: '## **Golden Knowledge**',
            category: 'concept',
            summary: '## 摘要 **加粗** [文档](https://rawmemory.app) `code`',
            bullets: ['支持**中英文标点加粗**与 `inline`'],
            links: [],
            updated_date: '2026-12-18',
          }],
          local_notes: [{
            rel_path: 'wiki/concepts/golden.md',
            title: '## **Golden Knowledge**',
            folder: 'wiki/concepts',
            summary: '> [!NOTE] **笔记摘要** `code`',
            is_structured_wiki: true,
            updated_date: '2026-12-18',
          }],
          folders: [{ folder: 'wiki/concepts', count: 1 }],
          edges: [],
          pending_vault_files: [],
          raw_candidates: [],
        });
      }
      if (u.startsWith('/api/v1/knowledge/vault/page')) {
        return ok({
          rel_path: 'wiki/concepts/golden.md',
          title: 'Golden Knowledge',
          vault_name: 'MyKnowledge',
          total_chars: golden.length,
          markdown: golden,
        });
      }
      if (u.startsWith('/api/debug/overview') || u.startsWith('/api/memory/project-profiles')) {
        return ok({
          projects: [{ project: 'raw-memory', event_count: 10, memory_count: 1 }],
          project_profiles: [{
            project: 'raw-memory',
            display_name: '**Raw Memory**',
            summary: golden,
            repos: ['rawmemory/raw-memory'],
            domains: ['rawmemory.app'],
            status_pointers: [{ label: '架构文档', how_to_check: '查看 [Spec](https://rawmemory.app) 的**核心原则**' }],
            tech_notes: ['支持 `renderSafeMarkdown` 与 ~~旧正则~~'],
          }],
        });
      }
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));

  const hasRawMd = (txt) => /\*\*|~~|```|\[\!NOTE\]|\]\(https?:|\[\[/.test(txt) || /(?:^|\s)#{1,6}\s/.test(txt);

  // ===== 1. Memory activity =====
  w.switchTab('memory-review');
  const todayTab = doc.getElementById('tab-memory-review');
  const todayBody = todayTab.querySelector('.hb-fcard .hb-fcard-body');
  const todayHasCompactClass = Boolean(todayBody && todayBody.classList.contains('md-prose') && todayBody.classList.contains('md-prose--compact'));
  const todayHasTable = Boolean(todayBody && todayBody.querySelector('.md-table-wrap table'));
  const todayHasCallout = Boolean(todayBody && todayBody.querySelector('.md-callout--tip'));
  const todayHasNestedList = Boolean(todayBody && todayBody.querySelector('ul > li > ul > li > ol > li'));
  const todayHasCodeBlock = Boolean(todayBody && todayBody.querySelector('.md-code-block [data-md-action="copy-code"]'));
  const todayPreviewAttr = todayBody ? (todayBody.dataset.previewExcerpt || '') : '';
  const todayTitleTxt = todayTab.querySelector('.hb-fcard .hb-fcard-title')?.textContent?.trim() || '';
  const todayRecallLogTxt = todayTab.querySelector('.hb-log-row')?.textContent?.trim() || '';

  // Click delegated code copy button on Today
  copiedLog.length = 0;
  todayBody.querySelector('[data-md-action="copy-code"]')?.click();
  const todayCopiedCode = copiedLog[0] || '';

  // Open provenance drawer -> collapsed quote has zero raw markdown
  todayTab.querySelector('[data-home-action="toggle-card-provenance"]')?.click();
  await new Promise((r) => setTimeout(r, 100));
  const todayProvQuoteTxt = todayTab.querySelector('.hb-prov-quote-text')?.textContent?.trim() || '';

  // Today inline annotation Edit / Preview toggle
  todayTab.querySelector('[data-home-action="start-edit"]')?.click();
  const editTa = todayTab.querySelector('[data-home-edit-key]');
  editTa.value = '**重要批注** 与 `code`';
  editTa.dispatchEvent(new w.Event('input', { bubbles: true }));
  todayTab.querySelector('[data-home-action="set-edit-mode"][data-mode="preview"]')?.click();
  const todayEditPreviewStrong = todayTab.querySelector('.hb-fcard-editor .md-editor-preview strong')?.textContent || '';
  todayTab.querySelector('[data-home-action="cancel-edit"]')?.click();

  // ===== 2. Memory Atlas =====
  w.switchTab('memory');
  await new Promise((r) => setTimeout(r, 220));
  const memTab = doc.getElementById('tab-memory');
  const railTitle = memTab.querySelector('.mv2-rail-item .mv2-rail-title')?.textContent?.trim() || '';
  const railExcerpt = memTab.querySelector('.mv2-rail-item .mv2-rail-excerpt')?.textContent?.trim() || '';
  const atlasSheet = memTab.querySelector('.mv2-sheet-body.md-prose');
  const atlasHasTable = Boolean(atlasSheet && atlasSheet.querySelector('.md-table-wrap table'));
  const atlasHasCallout = Boolean(atlasSheet && atlasSheet.querySelector('.md-callout--warning'));
  const atlasHasNested = Boolean(atlasSheet && atlasSheet.querySelector('ul > li > ul > li > ol > li'));

  // One-click Copy Markdown in Memory Atlas
  copiedLog.length = 0;
  memTab.querySelector('[data-ma-action="copy-markdown"]')?.click();
  const atlasCopiedMd = copiedLog[0] || '';

  // Edit / Preview toggle in Memory Atlas preserves draft
  memTab.querySelector('[data-ma-action="toggle-edit"]')?.click();
  const maEdBody = doc.getElementById('ma_ed_body');
  maEdBody.value = '## 预览标题\n\n这是**实时预览**段落';
  maEdBody.dispatchEvent(new w.Event('input', { bubbles: true }));
  memTab.querySelector('[data-ma-action="set-edit-mode"][data-mode="preview"]')?.click();
  const maEditPreviewH2 = memTab.querySelector('.ma-edit-panel .md-editor-preview h2')?.textContent || '';
  const maEditPreviewStrong = memTab.querySelector('.ma-edit-panel .md-editor-preview strong')?.textContent || '';
  const maEditTextareaStillPreserved = doc.getElementById('ma_ed_body')?.value?.includes('实时预览') || false;
  memTab.querySelector('[data-ma-action="cancel-edit"]')?.click();

  // ===== 3. Knowledge =====
  w.switchTab('knowledge');
  await new Promise((r) => setTimeout(r, 220));
  w.eval("KN_STATE.vaultViewMode = 'list'; renderKnowledge();");
  const knTab = doc.getElementById('tab-knowledge');
  const knListTitle = knTab.querySelector('.kn-atlas-list-title')?.textContent?.trim() || '';
  const knListSum = knTab.querySelector('.kn-atlas-list-sum')?.textContent?.trim() || '';
  knTab.querySelector('.kn-atlas-list-row[data-kn-action="vault-select-page"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const knInspSum = knTab.querySelector('.kn-atlas-inspector-summary')?.textContent?.trim() || '';
  knTab.querySelector('[data-kn-action="vault-toggle-reader"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const knProse = knTab.querySelector('.kn-reader-prose.md-prose');
  const knHasTable = Boolean(knProse && knProse.querySelector('.md-table-wrap table'));
  const knHasCallout = Boolean(knProse && knProse.querySelector('.md-callout--caution'));
  const knDefaultStripsFm = Boolean(knProse && !knProse.textContent.includes('Golden Memory Spec'));
  knTab.querySelector('[data-kn-action="vault-toggle-frontmatter"]')?.click();
  const knToggleShowsFm = Boolean(knTab.querySelector('.kn-reader-prose details.md-frontmatter'));
  copiedLog.length = 0;
  knTab.querySelector('[data-kn-action="vault-copy-markdown"]')?.click();
  const knCopiedMd = copiedLog[0] || '';
  knTab.querySelector('[data-kn-action="vault-reader-mode"][data-mode="raw"]')?.click();
  const knRawPreVisible = Boolean(knTab.querySelector('.kn-reader-raw'));

  // ===== 4. Project Dossiers (Profiles) =====
  w.switchTab('profiles');
  await new Promise((r) => setTimeout(r, 200));
  const profTab = doc.getElementById('tab-profiles');
  const profTitle = profTab.querySelector('.prof-card strong')?.textContent?.trim() || '';
  const profSum = profTab.querySelector('.prof-card .prof-summary.md-prose.md-prose--compact');
  const profHasTable = Boolean(profSum && profSum.querySelector('.md-table-wrap table'));
  const profHasCallout = Boolean(profSum && profSum.querySelector('.md-callout--important'));
  const profHasCode = Boolean(profSum && profSum.querySelector('.md-code-block'));
  copiedLog.length = 0;
  profTab.querySelector('[data-md-action="copy-profile-md"]')?.click();
  const profCopiedMd = copiedLog[0] || '';

  // Test result rendering independently of the retired global search UI.
  doc.body.appendChild(doc.createElement('div')).id = "cmdkBody";
  w.eval(`
    STATE.cmdkItems = [{
      title: '## **Markdown 搜索结果**',
      subtitle: '> [!NOTE] **副标题** [文档](https://rawmemory.app) \`code\`',
      body: ${JSON.stringify(golden)},
      kind: '偏好',
      group: '记忆',
      privacy_tier: 'shareable',
      t_ms: Date.now(),
    }];
    STATE.cmdkSelectedIdx = 0;
    renderCmdK();
  `);
  const cmdkRowText = doc.querySelector('#cmdkBody .cmdk-row')?.textContent?.trim() || '';
  const cmdkPreviewBody = doc.querySelector('#cmdkBody .cmdk-preview-body.md-prose.md-prose--compact');
  const cmdkHasTable = Boolean(cmdkPreviewBody && cmdkPreviewBody.querySelector('.md-table-wrap table'));
  const cmdkHasCallout = Boolean(cmdkPreviewBody && cmdkPreviewBody.querySelector('.md-callout--note'));
  copiedLog.length = 0;
  doc.querySelector('#cmdkBody [data-md-action="copy-cmdk-md"]')?.click();
  const cmdkCopiedMd = copiedLog[0] || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    xss: w.__xss,
    today: {
      todayHasCompactClass,
      todayHasTable,
      todayHasCallout,
      todayHasNestedList,
      todayHasCodeBlock,
      todayPreviewClean: !hasRawMd(todayPreviewAttr),
      todayTitleClean: !hasRawMd(todayTitleTxt) && todayTitleTxt.includes('Markdown 渲染底座'),
      todayRecallClean: !hasRawMd(todayRecallLogTxt),
      todayProvClean: !hasRawMd(todayProvQuoteTxt),
      todayCopiedCodeOk: todayCopiedCode.includes('def score(n):') && !todayCopiedCode.includes('复制'),
      todayEditPreviewStrong,
    },
    atlas: {
      railTitleClean: !hasRawMd(railTitle) && railTitle.includes('Markdown 渲染底座'),
      railExcerptClean: !hasRawMd(railExcerpt) && railExcerpt.length > 0,
      atlasHasTable,
      atlasHasCallout,
      atlasHasNested,
      atlasCopiedMdOk: atlasCopiedMd.includes('# 一级标题：Markdown 底座'),
      maEditPreviewH2,
      maEditPreviewStrong,
      maEditTextareaStillPreserved,
    },
    knowledge: {
      knListTitleClean: !hasRawMd(knListTitle) && knListTitle.includes('Golden Knowledge'),
      knListSumClean: !hasRawMd(knListSum) && knListSum.includes('摘要'),
      knInspSumClean: !hasRawMd(knInspSum),
      knHasTable,
      knHasCallout,
      knDefaultStripsFm,
      knToggleShowsFm,
      knCopiedMdOk: knCopiedMd.includes('title: Golden Memory Spec'),
      knRawPreVisible,
    },
    profiles: {
      profTitleClean: !hasRawMd(profTitle) && profTitle === 'Raw Memory',
      profHasTable,
      profHasCallout,
      profHasCode,
      profCopiedMdOk: profCopiedMd.includes('# **Raw Memory**') || profCopiedMd.includes('# Raw Memory'),
    },
    cmdk: {
      cmdkRowClean: !hasRawMd(cmdkRowText) && cmdkRowText.includes('Markdown 搜索结果'),
      cmdkHasTable,
      cmdkHasCallout,
      cmdkCopiedMdOk: cmdkCopiedMd.includes('# 一级标题：Markdown 底座'),
    },
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(
        tmp_path,
        "rec284_surfaces",
        script,
        {"html": _render_workbench_html(), "golden": GOLDEN_MARKDOWN},
    )
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["xss"] == 0

    assert out["today"]["todayHasCompactClass"] is True
    assert out["today"]["todayHasTable"] is True
    assert out["today"]["todayHasCallout"] is True
    assert out["today"]["todayHasNestedList"] is True
    assert out["today"]["todayHasCodeBlock"] is True
    assert out["today"]["todayPreviewClean"] is True
    assert out["today"]["todayTitleClean"] is True
    assert out["today"]["todayRecallClean"] is True
    assert out["today"]["todayProvClean"] is True
    assert out["today"]["todayCopiedCodeOk"] is True
    assert out["today"]["todayEditPreviewStrong"] == "重要批注"

    assert out["atlas"]["railTitleClean"] is True
    assert out["atlas"]["railExcerptClean"] is True
    assert out["atlas"]["atlasHasTable"] is True
    assert out["atlas"]["atlasHasCallout"] is True
    assert out["atlas"]["atlasHasNested"] is True
    assert out["atlas"]["atlasCopiedMdOk"] is True
    assert out["atlas"]["maEditPreviewH2"] == "预览标题"
    assert out["atlas"]["maEditPreviewStrong"] == "实时预览"
    assert out["atlas"]["maEditTextareaStillPreserved"] is True

    assert out["knowledge"]["knListTitleClean"] is True
    assert out["knowledge"]["knListSumClean"] is True
    assert out["knowledge"]["knInspSumClean"] is True
    assert out["knowledge"]["knHasTable"] is True
    assert out["knowledge"]["knHasCallout"] is True
    assert out["knowledge"]["knDefaultStripsFm"] is True
    assert out["knowledge"]["knToggleShowsFm"] is True
    assert out["knowledge"]["knCopiedMdOk"] is True
    assert out["knowledge"]["knRawPreVisible"] is True

    assert out["profiles"]["profTitleClean"] is True
    assert out["profiles"]["profHasTable"] is True
    assert out["profiles"]["profHasCallout"] is True
    assert out["profiles"]["profHasCode"] is True
    assert out["profiles"]["profCopiedMdOk"] is True

    assert out["cmdk"]["cmdkRowClean"] is True
    assert out["cmdk"]["cmdkHasTable"] is True
    assert out["cmdk"]["cmdkHasCallout"] is True
    assert out["cmdk"]["cmdkCopiedMdOk"] is True


def test_rec284_css_tokens_syntax_and_zero_inline_handlers() -> None:
    """Verify workbench.css REC-284 section uses pure theme tokens (light/dark parity), balanced braces, and zero inline event handlers."""
    css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")

    start = css.index("/* Safe Rendered Markdown Prose (REC-284")
    end = css.index("/* AI Chat Multi-Turn Thread Cards */", start)
    md_css = css[start:end]

    for selector in (
        ".md-prose",
        ".md-prose--compact",
        ".md-table-wrap",
        ".md-code-block",
        ".md-code-copy",
        ".md-callout",
        ".md-callout--note",
        ".md-callout--tip",
        ".md-callout--important",
        ".md-callout--warning",
        ".md-callout--caution",
        ".md-frontmatter",
        ".md-editor-bar",
        ".md-editor-preview",
    ):
        assert selector in md_css, f"Missing CSS rule for {selector}"

    # Zero hardcoded hex colors inside REC-284 Markdown styles (strict Light/Dark CSS token parity)
    assert re.search(r"#[0-9a-fA-F]{3,8}\b", md_css) is None, "Hardcoded hex colors forbidden in REC-284 CSS block"

    # Zero inline DOM event handlers in owned modular files
    for fname in ("today.js", "memory_atlas.js", "knowledge.js"):
        src = (_ASSETS_DIR / fname).read_text(encoding="utf-8")
        m = re.search(r"\bon(?:click|input|change|submit|keydown|keyup)\s*=", src, re.IGNORECASE)
        assert m is None, f"Unexpected inline event handler in {fname}: {m.group(0)!r}"

    # All workbench JS modules pass node --check
    node_bin = shutil.which("node")
    if node_bin:
        for mod in _WORKBENCH_JS_MODULES:
            subprocess.run([node_bin, "--check", str(_ASSETS_DIR / mod)], check=True, timeout=10.0)
