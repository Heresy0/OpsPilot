"""数据源适配器共用的错误码与重试标记。"""


class ProviderError(Exception):
    def __init__(self, code, retryable=False):
        self.code, self.retryable = code, retryable
