"""审批后执行的修复流程，独立于 Agent 的只读工具。"""
import os


def repairs_enabled() -> bool:
    """Only an explicit server-side opt-in enables manual and rule-based repairs."""
    return os.getenv('OPSPILOT_REPAIRS_ENABLED') == '1'
