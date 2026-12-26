"""Small offline EN/ZH concept vocabulary shared by SQLite and Markdown retrieval."""

from __future__ import annotations

import re
from typing import Literal

from .tokenizer import normalize_text

_BILINGUAL_CONCEPT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("naming", ("name", "named", "naming", "rename", "renamed", "called", "codename", "branding", "名称", "名字", "命名", "定名", "改名", "更名", "叫什么", "叫做", "称作", "代号")),
    ("clipboard", ("clipboard", "pasteboard", "剪贴板", "剪切板", "粘贴板", "剪貼簿", "剪貼板")),
    ("auth_grant", ("authorize", "authorization", "auth", "approval", "approve", "grant", "permission", "consent", "allow", "授权", "审批", "许可", "放行", "同意")),
    ("credential_secret", ("password", "passwords", "credential", "credentials", "secret", "secrets", "passphrase", "apikey", "api key", "token", "vault", "密码", "口令", "凭据", "凭证", "密钥", "资料库", "保险库")),
    ("popup_interrupt", ("popup", "popups", "modal", "dialog", "prompt", "interrupt", "interruption", "confirm", "confirmation", "弹窗", "弹框", "确认框", "打断", "中断", "静默", "无感")),
    ("biometric", ("biometric", "fingerprint", "touchid", "touch id", "faceid", "unlock", "指纹", "生物", "解锁", "触控")),
    ("natural_language", ("natural", "conversation", "conversational", "speak", "intent", "declare", "自然语言", "对话", "直接说", "说话", "声明", "意图", "口述")),
    ("share_card", ("share", "sharing", "card", "cards", "poster", "export", "分享", "卡片", "海报", "导出")),
    ("aspect_ratio", ("ratio", "aspect", "proportion", "dimension", "size", "layout", "vertical", "portrait", "9:16", "比例", "长宽比", "尺寸", "排版", "布局", "竖版")),
    ("mobile_device", ("mobile", "phone", "iphone", "ios", "android", "watch", "wearable", "手机", "移动端", "手表", "穿戴")),
    ("screenshot_shortcut", ("screenshot", "capture", "screen", "shortcut", "shortcuts", "hotkey", "button", "截图", "截屏", "快捷指令", "快捷键", "侧边", "双击")),
    ("schedule_periodic", ("schedule", "scheduled", "cron", "daily", "nightly", "periodic", "sleep", "timer", "auto", "automatic", "定时", "每日", "每天", "周期", "夜间", "睡眠", "自动")),
    ("memory_curation", ("memory", "memories", "curate", "curation", "consolidate", "dream", "autodream", "distill", "summarize", "记忆", "整理", "沉淀", "汇总", "归纳", "蒸馏")),
    ("audio_transcript", ("audio", "voice", "record", "recording", "transcript", "transcribe", "asr", "speech", "语音", "录音", "转写", "逐字稿", "音频")),
    ("speaker_id", ("speaker", "diarization", "voiceprint", "multi-factor", "说话人", "声纹", "识别", "区分")),
    ("test_verify", ("test", "testing", "verify", "verification", "benchmark", "eval", "evaluation", "e2e", "regression", "ci", "测试", "验证", "验收", "评测", "基准", "回归")),
    ("multi_machine", ("remote", "ssh", "machine", "parallel", "worktree", "environment", "多机", "远端", "远程", "真机", "洁净", "并行", "环境")),
    ("deploy_release", ("deploy", "release", "publish", "ship", "upgrade", "install", "build", "package", "sign", "部署", "发布", "发版", "上线", "升级", "安装", "打包", "签名")),
    ("privacy_boundary", ("privacy", "private", "local", "redact", "redacted", "encrypt", "encrypted", "sandbox", "boundary", "隐私", "私密", "本机", "本地", "脱敏", "加密", "边界", "隔离")),
    ("style_pref", ("preference", "prefer", "style", "concise", "habit", "tone", "ux", "ui", "clean", "minimal", "偏好", "习惯", "风格", "简洁", "极简", "体验", "界面")),
    ("sync_cloud", ("sync", "cloud", "icloud", "backup", "drive", "transfer", "同步", "云盘", "云端", "备份", "传输")),
    ("search_recall", ("search", "recall", "retrieve", "retrieval", "query", "index", "fts", "semantic", "rerank", "检索", "搜索", "召回", "查询", "索引", "语义", "重排")),
    ("lifecycle_decay", ("ttl", "expire", "expired", "decay", "forget", "conflict", "contradiction", "duplicate", "promote", "procedural", "过期", "失效", "衰减", "遗忘", "冲突", "矛盾", "重复", "晋升", "规则")),
    ("database_storage", ("sqlite", "database", "wal", "storage", "cache", "latency", "slow", "fast", "performance", "数据库", "存储", "缓存", "延迟", "耗时", "慢查询", "性能", "提速")),
    ("browser_web", ("browser", "history", "extension", "web", "page", "url", "bookmark", "浏览器", "历史", "扩展", "插件", "网页", "书签")),
    ("communication_collab", ("communicate", "communication", "perspective", "feedback", "review", "issue", "ticket", "plan", "沟通", "视角", "反馈", "评审", "工单", "规划", "推进")),
)


def bilingual_concept_ids(
    text: str, *, language: Literal["en", "zh"] | None = None,
) -> set[str]:
    """Match whole Latin words and literal CJK phrases, counting each concept once."""
    low = normalize_text(text)
    if not low:
        return set()
    words = set(re.findall(r"[a-z0-9]+(?:[-_:][a-z0-9]+)*", low)) if language != "zh" else set()
    concepts: set[str] = set()
    for cid, terms in _BILINGUAL_CONCEPT_GROUPS:
        for term in terms:
            if term.isascii():
                if language == "zh":
                    continue
                found = term in low if " " in term else term in words
            else:
                found = language != "en" and term in low
            if found:
                concepts.add(cid)
                break
    return concepts
