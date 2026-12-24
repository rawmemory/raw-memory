"""Deterministic URL canonicalization and cross-channel anchor extraction."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .privacy import canonicalize_url

_URL_RE = re.compile(
    r"https?://[^\s<>\"'`()\[\]{}\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+", re.I
)
_GH_REPO_RE = re.compile(r"(?:github|gitlab)\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
_GH_PR_RE = re.compile(
    r"(?:github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)|"
    r"gitlab\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/-/merge_requests/(\d+))",
    re.I,
)
_GH_ISSUE_RE = re.compile(
    r"(?:github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)|"
    r"gitlab\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/-/issues/(\d+))",
    re.I,
)
_GH_COMMIT_RE = re.compile(
    r"(?:github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/commit/|"
    r"gitlab\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/-/commit/)([0-9a-f]{7,40})\b",
    re.I,
)
_GH_RELEASE_RE = re.compile(
    r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/tag/([A-Za-z0-9_.+-]+)",
    re.I,
)
_ISSUE_KEY_RE = re.compile(r"\b([A-Z]{2,8}-\d{1,6})\b")
_COMMIT_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_REPO_PAIR_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_EXPLICIT_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}-\d{1,6}$")
_BRANCH_ISSUE_KEY_RE = re.compile(r"(?:^|[/_\-\s])([a-zA-Z]{2,8}-\d{1,6})(?:$|[/_\-\s])")
_NON_ISSUE_BRANCH_PREFIXES = frozenset(
    {
        "UTF",
        "HTTP",
        "HTTPS",
        "NODE",
        "SHA",
        "MD",
        "RC",
        "BETA",
        "ALPHA",
        "PHASE",
        "STEP",
        "PR",
        "PY",
        "ISO",
        "RFC",
        "API",
        "UI",
        "UX",
        "CI",
        "CD",
        "OS",
        "DB",
        "SQL",
        "CSS",
        "HTML",
        "JSON",
        "YAML",
        "XML",
        "TLS",
        "SSL",
        "SSH",
        "TCP",
        "UDP",
        "DNS",
        "IP",
        "IPV",
        "MAC",
        "IOS",
        "ARM",
    }
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_UNIX_PATH_RE = re.compile(r"(?:^|[\s`'(])(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){2,})")

# Platform-neutral generic feed / aggregator / homepage path patterns (never brand/site literals)
_LOW_SIGNAL_EXACT_PATHS = frozenset(
    {
        "",
        "/",
        "/home",
        "/hot",
        "/feed",
        "/feeds",
        "/explore",
        "/discover",
        "/trending",
        "/popular",
        "/recommended",
        "/recommend",
        "/for-you",
        "/foryou",
        "/following",
        "/follow",
        "/timeline",
        "/top",
        "/latest",
        "/newest",
        "/ranking",
        "/rankings",
        "/rank",
        "/ranks",
        "/billboard",
        "/square",
        "/plaza",
        "/index",
        "/index.html",
        "/index.htm",
    }
)
_LOW_SIGNAL_PATH_PREFIXES = (
    "/hot/",
    "/feed/",
    "/feeds/",
    "/explore/",
    "/discover/",
    "/trending/",
    "/popular/",
    "/ranking/",
    "/rankings/",
    "/v/popular",
    "/r/popular",
    "/r/all",
)


def extract_url_host(raw_url: str) -> str:
    """Return normalized lowercase hostname (without leading `www.`) for an HTTP(S) URL."""
    if not raw_url:
        return ""
    try:
        parts = urlsplit(raw_url.strip())
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    return host[4:] if host.startswith("www.") else host


def is_low_signal_feed_url(raw_url: str) -> bool:
    """Return True when an HTTP(S) URL points to a generic feed, hot-list, or bare homepage."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False
    stripped = raw_url.strip()
    try:
        raw_parts = urlsplit(stripped)
    except ValueError:
        return False
    if raw_parts.scheme.lower() not in ("http", "https") or not raw_parts.hostname:
        return False
    # Meaningful client-side hash routes (e.g. `#/projects/...`) are specific views, not bare homepages
    if raw_parts.fragment.startswith("/"):
        return False

    norm = canonicalize_url(stripped)
    try:
        parts = urlsplit(norm)
    except ValueError:
        return False
    path = (parts.path or "/").lower()
    if path in ("", "/"):
        return not bool(parts.query)
    if path in _LOW_SIGNAL_EXACT_PATHS:
        return True
    return any(path == pref or path.startswith(pref + "/") or (pref.endswith("/") and path.startswith(pref)) for pref in _LOW_SIGNAL_PATH_PREFIXES)


def _row_or_dict_val(item: Any, key: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(key)
    try:
        return item[key]
    except (KeyError, IndexError, TypeError):
        return None


def is_low_signal_browser_record(item: Any) -> bool:
    """Classify low-signal browser feed homepages (and bare feed URL copies) across dicts & SQLite rows."""
    source = str(_row_or_dict_val(item, "source") or "").casefold()
    kind = str(_row_or_dict_val(item, "kind") or "").casefold()
    content = _row_or_dict_val(item, "content")
    context = _row_or_dict_val(item, "context")
    provenance = _row_or_dict_val(item, "provenance")
    if (not isinstance(content, Mapping) or not isinstance(context, Mapping)) and _row_or_dict_val(
        item, "event_json"
    ):
        try:
            parsed_ev = json.loads(str(_row_or_dict_val(item, "event_json")))
            if isinstance(parsed_ev, dict):
                if not isinstance(content, Mapping):
                    content = parsed_ev.get("content")
                if not isinstance(context, Mapping):
                    context = parsed_ev.get("context")
                if not isinstance(provenance, Mapping):
                    provenance = parsed_ev.get("provenance")
        except (ValueError, TypeError):
            pass

    c_map = content if isinstance(content, Mapping) else {}
    ctx_map = context if isinstance(context, Mapping) else {}
    prov_map = provenance if isinstance(provenance, Mapping) else {}

    if source == "clipboard":
        if kind != "copy":
            return False
        url_val = str(c_map.get("url") or "").strip()
        clip_type = str(c_map.get("clip_type") or "").casefold()
        body_val = str(c_map.get("text") or _row_or_dict_val(item, "body_text") or "").strip()
        if url_val and (clip_type == "url" or body_val == url_val):
            return is_low_signal_feed_url(url_val)
        return False

    if source != "browser":
        return False
    if kind == "search_query":
        return ctx_map.get("search_source") in ("keyword_search_terms", "content_annotations")
    if kind in ("bookmark", "highlight", "annotation"):
        return False
    if c_map.get("excerpts"):
        return False

    tier = _row_or_dict_val(item, "curation_tier") or ctx_map.get("curation_tier")
    if str(tier or "").casefold() == "low_signal":
        return True

    url_candidates: list[str] = []
    for cand in (
        c_map.get("url_norm"),
        c_map.get("url"),
        _row_or_dict_val(item, "locator"),
        prov_map.get("locator"),
    ):
        if isinstance(cand, str) and cand.strip():
            url_candidates.append(cand.strip())
    body_text = str(_row_or_dict_val(item, "body_text") or "").strip()
    if body_text:
        last_line = body_text.splitlines()[-1].strip()
        if last_line.lower().startswith(("http://", "https://")):
            url_candidates.append(last_line)
    return any(is_low_signal_feed_url(u) for u in url_candidates)


def extract_anchors(event: dict[str, Any]) -> list[str]:
    """Deterministically extract cross-channel join anchors from an event."""
    anchors: set[str] = set()
    for existing in event.get("anchors") or []:
        if isinstance(existing, str) and existing.strip():
            anchors.add(existing.strip())

    content = event.get("content") or {}
    context = event.get("context") or {}

    urls: list[str] = []
    for key in ("url_norm", "url", "source_url"):
        val = content.get(key)
        if isinstance(val, str) and val.strip():
            urls.append(val.strip())
    ctx_source_url = context.get("source_url")
    if isinstance(ctx_source_url, str) and ctx_source_url.strip():
        urls.append(ctx_source_url.strip())

    text_blobs = [
        str(content.get("title") or ""),
        str(content.get("text") or ""),
        str(content.get("summary") or ""),
        str(context.get("window_title") or ""),
    ]
    for ex in content.get("excerpts") or []:
        if isinstance(ex, dict) and ex.get("text"):
            text_blobs.append(str(ex["text"]))
    joined = "\n".join(text_blobs)

    for m in _URL_RE.finditer(joined):
        urls.append(m.group(0))

    for u in list(dict.fromkeys(urls))[:20]:
        norm = canonicalize_url(u)
        anchors.add(f"url:{norm}")
        try:
            parsed = urlsplit(norm)
            hostname = parsed.hostname
        except ValueError:
            hostname = None
        if hostname:
            anchors.add(f"domain:{hostname}")
        gh = _GH_REPO_RE.search(norm)
        if gh:
            repo = gh.group(1).removesuffix(".git").lower()
            anchors.add(f"repo:{repo}")
        pr_m = _GH_PR_RE.search(norm)
        if pr_m:
            pr_repo = (pr_m.group(1) or pr_m.group(3) or "").removesuffix(".git").lower()
            pr_num = pr_m.group(2) or pr_m.group(4) or ""
            if pr_repo and pr_num:
                anchors.add(f"pr:{pr_repo}#{pr_num}")
        iss_m = _GH_ISSUE_RE.search(norm)
        if iss_m:
            iss_repo = (iss_m.group(1) or iss_m.group(3) or "").removesuffix(".git").lower()
            iss_num = iss_m.group(2) or iss_m.group(4) or ""
            if iss_repo and iss_num:
                anchors.add(f"issue:{iss_repo}#{iss_num}")
        cm_m = _GH_COMMIT_RE.search(norm)
        if cm_m:
            anchors.add(f"commit:{cm_m.group(1)[:12].lower()}")
        rel_m = _GH_RELEASE_RE.search(norm)
        if rel_m:
            rel_repo = rel_m.group(1).removesuffix(".git").lower()
            anchors.add(f"release:{rel_repo}@{rel_m.group(2)}")

    for m in _ISSUE_KEY_RE.finditer(joined):
        anchors.add(f"issue:{m.group(1)}")

    # Structured neutral work-item metadata in context (issue keys, repos, branches, commits, tags)
    repo_norm = ""
    raw_repo = context.get("repo") or context.get("repository")
    if isinstance(raw_repo, str):
        cand_repo = raw_repo.strip().removesuffix(".git")
        if _REPO_SLUG_RE.match(cand_repo):
            repo_norm = cand_repo.lower()
            anchors.add(f"repo:{repo_norm}")

    for key_field in ("issue_key", "identifier", "linked_issue"):
        val = context.get(key_field)
        if isinstance(val, str):
            norm_issue = val.strip().upper()
            if _EXPLICIT_ISSUE_KEY_RE.match(norm_issue):
                anchors.add(f"issue:{norm_issue}")

    raw_branch = context.get("branch") or context.get("head_branch")
    if isinstance(raw_branch, str) and raw_branch.strip():
        br = raw_branch.strip()[:120]
        anchors.add(f"branch:{repo_norm}@{br}" if repo_norm else f"branch:{br}")
        for m in _BRANCH_ISSUE_KEY_RE.finditer(br):
            key = m.group(1).upper()
            prefix = key.split("-", 1)[0]
            if prefix not in _NON_ISSUE_BRANCH_PREFIXES:
                anchors.add(f"issue:{key}")

    for sha_field in ("commit_sha", "head_sha", "sha"):
        raw_sha = context.get(sha_field)
        if isinstance(raw_sha, str) and _COMMIT_SHA_RE.match(raw_sha.strip()):
            anchors.add(f"commit:{raw_sha.strip()[:12].lower()}")

    for tag_field in ("release_tag", "tag_name"):
        raw_tag = context.get(tag_field)
        if isinstance(raw_tag, str) and raw_tag.strip():
            tag_s = raw_tag.strip()[:80]
            anchors.add(f"release:{repo_norm}@{tag_s}" if repo_norm else f"release:{tag_s}")

    for m in _UNIX_PATH_RE.finditer(joined):
        p = m.group(1)
        if len(p) <= 180 and not p.startswith(("/api/", "/v1/", "/v2/", "/static/")):
            anchors.add(f"path:{p}")

    # Structured neutral cross-channel context anchors emitted by collectors 01-08
    known_repo: str | None = None
    for repo_key in ("repo", "repository"):
        rv = context.get(repo_key)
        if isinstance(rv, str) and rv.strip():
            rm = _REPO_PAIR_RE.match(rv.strip().removeprefix("repo:"))
            if rm:
                known_repo = rm.group(1).lower()
                anchors.add(f"repo:{known_repo}")
    if not known_repo:
        for anc in sorted(anchors):
            if anc.startswith("repo:"):
                known_repo = anc[len("repo:") :].strip().lower()
                break

    for wk_key in ("work_item_key", "work_item_id"):
        wv = context.get(wk_key)
        if isinstance(wv, str) and wv.strip():
            clean_w = wv.strip().removeprefix("work_item:")
            if _ISSUE_KEY_RE.fullmatch(clean_w.upper()):
                anchors.add(f"issue:{clean_w.upper()}")
                anchors.add(f"work_item:{clean_w.upper()}")
            elif clean_w:
                anchors.add(f"work_item:{clean_w.lower()[:120]}")

    for ik_key in ("issue_key", "ticket_id", "linked_issue", "identifier"):
        iv = context.get(ik_key)
        items_iv = iv if isinstance(iv, list) else ([iv] if iv is not None else [])
        for raw_iv in items_iv:
            if not isinstance(raw_iv, str) or not raw_iv.strip():
                continue
            clean_i = raw_iv.strip().removeprefix("issue:")
            if _ISSUE_KEY_RE.fullmatch(clean_i.upper()):
                anchors.add(f"issue:{clean_i.upper()}")
            elif ik_key != "identifier" and clean_i:
                anchors.add(f"issue:{clean_i.lower()[:120]}")

    for pr_key in ("pr", "pr_key"):
        pv = context.get(pr_key)
        if isinstance(pv, str) and pv.strip():
            clean_p = pv.strip().removeprefix("pr:").lower()
            if "#" in clean_p:
                anchors.add(f"pr:{clean_p[:140]}")

    for cm_key in ("commit_sha", "commit", "head_sha", "sha"):
        cv = context.get(cm_key)
        if isinstance(cv, str) and _COMMIT_HEX_RE.fullmatch(cv.strip()):
            anchors.add(f"commit:{cv.strip()[:12].lower()}")

    for rel_key in ("release_tag", "release"):
        rlv = context.get(rel_key)
        if isinstance(rlv, str) and rlv.strip():
            clean_rel = rlv.strip().removeprefix("release:")
            if "@" in clean_rel:
                anchors.add(f"release:{clean_rel[:120]}")
            elif known_repo:
                anchors.add(f"release:{known_repo}@{clean_rel[:80]}")
            else:
                anchors.add(f"release:{clean_rel[:120]}")

    thread_val = context.get("thread_id")
    if isinstance(thread_val, str) and thread_val.strip():
        tv = thread_val.strip()
        if tv.startswith("thread:"):
            anchors.add(tv[:140])
        else:
            src_ns = str(event.get("source") or "generic").strip().lower()
            anchors.add(f"thread:{src_ns}:{tv[:100]}")

    mt_val = context.get("meeting_id")
    if isinstance(mt_val, str) and mt_val.strip():
        anchors.add(f"meeting:{mt_val.strip().removeprefix('meeting:')[:120]}")

    cal_ev_val = context.get("calendar_event_id")
    if isinstance(cal_ev_val, str) and cal_ev_val.strip():
        anchors.add(f"calendar_event:{cal_ev_val.strip().removeprefix('calendar_event:')[:120]}")

    fp_val = context.get("file_path")
    if isinstance(fp_val, str) and fp_val.strip():
        fp_clean = fp_val.strip().removeprefix("path:")
        if fp_clean.startswith("/") and len(fp_clean) <= 180 and not fp_clean.startswith(
            ("/api/", "/v1/", "/v2/", "/static/")
        ):
            anchors.add(f"path:{fp_clean}")
        elif fp_clean:
            anchors.add(f"doc:{fp_clean.removeprefix('doc:')[:160]}")

    for doc_key in ("doc_id", "doc_path", "document_name", "source_document"):
        dv = context.get(doc_key)
        if isinstance(dv, str) and dv.strip():
            anchors.add(f"doc:{dv.strip().removeprefix('doc:')[:160]}")

    agent_sess = context.get("agent_session_id")
    if not agent_sess and context.get("execution_status") and context.get("session_id"):
        agent_sess = context.get("session_id")
    if isinstance(agent_sess, str) and agent_sess.strip():
        sv = agent_sess.strip().removeprefix("session:")
        prov_name = str(context.get("provider") or "").strip().lower()
        if prov_name and not sv.lower().startswith(f"{prov_name}:"):
            anchors.add(f"session:{prov_name}:{sv[:100]}")
        else:
            anchors.add(f"session:{sv[:120]}")

    run_val = context.get("run_id")
    if isinstance(run_val, str) and run_val.strip():
        anchors.add(f"run:{run_val.strip().removeprefix('run:')[:120]}")
    for doc_path_key in ("document_path", "source_document_path"):
        dp = context.get(doc_path_key)
        if isinstance(dp, str):
            dp_clean = dp.strip()
            if dp_clean and len(dp_clean) <= 320 and not dp_clean.startswith(("http://", "https://")):
                anchors.add(f"path:{dp_clean}")
    for doc_name_key in ("document_name", "source_document"):
        dn = context.get(doc_name_key)
        if isinstance(dn, str):
            dn_clean = dn.strip().lower()
            if dn_clean and len(dn_clean) <= 160 and "/" not in dn_clean:
                anchors.add(f"doc:{dn_clean}")

    project = event.get("project") or context.get("project")
    if isinstance(project, str) and project.strip():
        anchors.add(f"project:{project.strip().lower()}")

    return sorted(anchors)[:64]
