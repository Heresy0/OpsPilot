"""异步路由调用同步服务时统一处理线程切换和异常映射。"""
import asyncio
import logging

from fastapi import HTTPException

from incidents.support import IncidentError
from providers.errors import ProviderError
from workflow.admission import CapacityExceeded


async def call(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except IncidentError as exc:
        raise HTTPException(exc.status, exc.code) from None
    except ProviderError as exc:
        raise HTTPException(422, exc.code) from None
    except CapacityExceeded as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "5"}) from None
    except Exception as exc:
        logging.getLogger("incident.api").error("incident_api_failed | exception_type=%s", type(exc).__name__)
        raise HTTPException(503, "工单服务或存储暂不可用。") from None
