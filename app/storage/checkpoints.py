"""为官方 PostgreSQL 检查点存储接入统一的事务级执行权保护。"""
from contextlib import contextmanager
from langgraph.checkpoint.postgres import PostgresSaver


class FencedPostgresSaver(PostgresSaver):
    def __init__(self, backend):
        super().__init__(backend.pool)
        self.backend = backend

    @contextmanager
    def _cursor(self, *, pipeline=False):
        # 检查执行权与写入检查点使用同一个事务，防止已失去执行权的实例
        # 覆盖检查点或提交待处理任务的写入。
        with self.lock, self.backend.pool.connection() as conn, conn.transaction():
            self.backend.guard(conn)
            with conn.cursor(binary=True) as cursor:
                yield cursor
