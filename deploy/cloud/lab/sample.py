"""仅在演练 API 容器内用合成账号调用 DocPilot 的测试辅助函数。"""
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from backend.app.core.config import ContractSettings
from backend.app.db.contracts import ContractTask
from backend.app.db.models import KnowledgeBase, KnowledgeBaseUserGrant, Tenant, User
from backend.app.db.session import create_session_factory
from backend.app.main import create_app
from backend.app.workers.worker import DocumentWorker

config = ContractSettings.from_environment()
assert config.database_url.endswith('@business-db:5432/contracts_test')
sessions = create_session_factory(create_engine(config.database_url))
task = Path('/tmp/sample-task')
if sys.argv[1] == 'consume':
    from uuid import UUID
    key = UUID(task.read_text())
    worker = DocumentWorker(sessions, config.storage_root)
    for _ in range(2):
        worker.run(key)
        with sessions() as db:
            if db.get(ContractTask, key).status == 'succeeded':
                print('succeeded')
                break
    else:
        raise RuntimeError('合成任务未完成')
else:
    # 镜像只装运行依赖，测试文件中的 fixture 装饰器无需 pytest 运行器。
    sys.modules['pytest'] = SimpleNamespace(fixture=lambda f: f)
    from backend.tests.support.api import StubTokenVerifier, create_record, make_pdf, upload
    with sessions.begin() as db:
        from sqlalchemy import select
        existing = db.scalar(select(KnowledgeBase))
        if not existing:
            tenant = Tenant(name='lab')
            db.add(tenant)
            db.flush()
            library = KnowledgeBase(tenant_id=tenant.id, name='test', visibility='restricted')
            editor = User(tenant_id=tenant.id, external_subject='editor', name='test')
            db.add_all([library, editor])
            db.flush()
            db.add(KnowledgeBaseUserGrant(tenant_id=tenant.id, knowledge_base_id=library.id,
                                     user_id=editor.id, permission='editor'))
        else:
            library = existing
    with TestClient(create_app(config, session_factory=sessions, token_verifier=StubTokenVerifier())) as client:
        workspace = SimpleNamespace(client=client, library=library.id)
        result = upload(workspace, create_record(workspace, 'LAB-02' if existing else 'LAB-01'), make_pdf('Test purchase contract amount USD 7200 delivery within 15 days.'))
        task.write_text(result['task']['id'])
        print('queued')
