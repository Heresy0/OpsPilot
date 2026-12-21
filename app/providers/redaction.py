"""外部文本进入证据、模型或报告前的脱敏与长度限制。"""
import re


def safe_text(text, *, max_chars=1800):
    # 仅将脱敏后的日志消息放进模型提示词和证据，避免传入原始日志文档。
    text = re.sub(r'(?i)\b(bearer|basic)\s+[^\s,;"\'}]+', r'\1 [REDACTED]', str(text))
    text = re.sub(r'''(?i)(["']?(?:password|token|api[_-]?key|secret|authorization|access_token|refresh_token)["']?\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)''',
                  r'\1[REDACTED]', text)
    text = re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+:[^/@\s]+@', r'\1[REDACTED]@', text)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]+', '[REDACTED]', text)
    return text[:max_chars]
