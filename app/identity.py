"""由服务端确定的调用身份与观测记录可见范围。"""
from dataclasses import dataclass

from incidents.support import IncidentError


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    user_id: str
    role: str = "user"

    def bind(self, request):
        for key in ("tenant_id", "user_id"):
            if request.get(key) is not None and request[key] != getattr(self, key):
                raise IncidentError("请求身份与访问令牌不一致。", status=403)
        return {**request, "tenant_id": self.tenant_id, "user_id": self.user_id}


def observation_visible(row, principal: Principal):
    return row.get("visibility") == "public_synthetic" or (
        row.get("tenant_id") == principal.tenant_id and row.get("user_id") == principal.user_id)
