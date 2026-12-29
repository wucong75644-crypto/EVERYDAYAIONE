"""桌面身份的只读查询。调用方负责核验短信或会话、换码前复核及事务身份。"""

import re
from collections.abc import Callable
from urllib.parse import urlsplit

from core.security import verify_password


class IdentityDenied(Exception):
    """统一拒绝，避免泄露手机号是否注册及企业成员关系。"""


class IdentityUnavailable(IdentityDenied):
    """账户事实不完整，无法返回可靠余额。"""


def _trusted_base_url(value: str | None) -> str:
    # 仅接收部署方配置，不能从客户端请求、Host、转发头推导模型服务地址。
    if not isinstance(value, str) or not re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/api/v1", value,
    ):
        raise IdentityDenied
    try:
        url = urlsplit(value)
        if not url.hostname or url.port == 0:
            raise IdentityDenied
    except ValueError:
        raise IdentityDenied from None
    return value


class DesktopIdentity:
    """复用网站账号与企业成员关系，不签发网站令牌、不切换网站当前企业。"""

    def __init__(
        self, db, enabled_orgs: frozenset[str] = frozenset(), *, model_base_url: str | None = None,
    ):
        self._db = db
        self._enabled_orgs = frozenset(enabled_orgs)
        self._model_base_url = model_base_url

    def _active(self, table: str, columns: str, **filters: str) -> dict:
        # 不预先按状态过滤，避免一条有效、一条已禁用的歧义记录被视为唯一。
        query = self._db.table(table).select(columns)
        for field, value in filters.items():
            query = query.eq(field, value)
        rows = query.limit(2).execute().data
        if not rows or len(rows) != 1 or rows[0].get("status") != "active":
            raise IdentityDenied
        return rows[0]

    def _organization(self, org_id: str) -> dict:
        if not org_id or org_id not in self._enabled_orgs:
            raise IdentityDenied
        org = self._active("organizations", "id, name, status", id=org_id)
        name = org.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise IdentityDenied
        return org

    def _check_membership(self, org_id: str, user_id: str) -> None:
        if not user_id:
            raise IdentityDenied
        self._active("org_members", "status", org_id=org_id, user_id=user_id)

    def is_member(self, org_id: str, user_id: str) -> bool:
        """换码与设备会话使用。业务拒绝返回 False，存储故障保持异常。"""
        try:
            self._organization(org_id)
            self._check_membership(org_id, user_id)
            self._active("users", "status", id=user_id)
        except IdentityDenied:
            return False
        return True

    def _phone_account(self, org_id: str, phone: str, *, password_required: bool) -> dict:
        if not isinstance(phone, str) or not re.fullmatch(r"1[3-9][0-9]{9}", phone):
            raise IdentityDenied
        org = self._organization(org_id)
        columns = "id, status"
        if password_required:
            # 复用企业密码登录的精确全称约束，不能回退到个人账号登录。
            named = self._active("organizations", "id, status", name=org["name"])
            if str(named["id"]) != org_id:
                raise IdentityDenied
            columns += ", password_hash"
        user = self._active("users", columns, phone=phone)
        self._check_membership(org_id, user["id"])
        return user

    def phone_user(self, org_id: str, phone: str) -> str:
        """仅供调用方成功核销该手机号的桌面登录验证码后解析身份。"""
        return str(self._phone_account(org_id, phone, password_required=False)["id"])

    def authenticate(self, org_id: str, phone: str, password: str,
                     *, on_password_check: Callable[[], None] | None = None) -> str:
        """密码登录必须验证密码，无密码输入不得转为短信登录。"""
        if not isinstance(password, str) or not 6 <= len(password) <= 32:
            raise IdentityDenied
        user = self._phone_account(org_id, phone, password_required=True)
        if on_password_check is not None:
            on_password_check()
        password_hash = user.get("password_hash")
        if not isinstance(password_hash, str) or not password_hash:
            raise IdentityDenied
        try:
            valid = verify_password(password, password_hash)
        except ValueError:
            raise IdentityDenied from None
        if not valid:
            raise IdentityDenied
        return str(user["id"])

    def bootstrap(self, org_id: str, user_id: str) -> dict:
        """仅供通过设备会话检查后使用。模型目录接通前所有推理能力关闭。"""
        base_url = _trusted_base_url(self._model_base_url)
        org = self._organization(org_id)
        self._check_membership(org_id, user_id)
        # 与 CreditService.get_balance 共用 users.credits，同次读取账号状态和余额。
        user = self._active("users", "id, nickname, credits, status", id=user_id)
        balance = user.get("credits")
        if type(balance) is not int:
            raise IdentityUnavailable
        return {
            "user": {"id": user_id, "display_name": user.get("nickname") or ""},
            "org": {"id": org_id, "name": org["name"]},
            "credits": {"balance": balance, "unit": "积分"},
            "model_base_url": base_url,
            "default_model": None,
            "capabilities": {
                "chat": False, "image_generation": False, "image_edit": False, "embeddings": False,
            },
        }
