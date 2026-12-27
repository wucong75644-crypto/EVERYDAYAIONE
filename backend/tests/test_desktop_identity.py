"""桌面身份只读边界，使用真实密码校验和只读内存数据源。"""

from types import SimpleNamespace

import pytest

from core.security import hash_password
from services.desktop_identity import DesktopIdentity, IdentityDenied, IdentityUnavailable

PHONE = "13800138000"
BASE = "https://api.example.com/api/v1"


class ReadOnlyTable:
    def __init__(self, rows):
        self.rows = rows

    def select(self, columns):
        self.columns = columns.split(", ")
        return self

    def eq(self, field, value):
        self.rows = [row for row in self.rows if row[field] == value]
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    def execute(self):
        return SimpleNamespace(data=[{key: row[key] for key in self.columns} for row in self.rows])


@pytest.fixture(scope="module")
def password_hash():
    return hash_password("test-password")


@pytest.fixture
def db(password_hash):
    records = {
        "organizations": [{"id": "company", "name": "企业", "status": "active"}],
        "users": [{
            "id": "user", "nickname": "员工", "status": "active", "phone": PHONE,
            "password_hash": password_hash, "credits": 0,
        }],
        "org_members": [{"org_id": "company", "user_id": "user", "status": "active"}],
    }
    return SimpleNamespace(records=records, table=lambda name: ReadOnlyTable(records[name]))


@pytest.fixture
def service(db):
    return DesktopIdentity(db, frozenset({"company"}), model_base_url=BASE)


def test_same_identity_and_live_balance(service, db):
    assert service.authenticate("company", PHONE, "test-password") == "user"
    assert service.phone_user("company", PHONE) == "user"
    assert service.is_member("company", "user")
    info = service.bootstrap("company", "user")
    assert info["credits"] == {"balance": 0, "unit": "积分"}
    assert info["user"] == {"id": "user", "display_name": "员工"}
    assert info["org"] == {"id": "company", "name": "企业"}
    assert info["model_base_url"] == BASE
    assert info["default_model"] is None
    assert not any(info["capabilities"].values())
    db.records["users"][0]["credits"] = 42
    assert service.bootstrap("company", "user")["credits"]["balance"] == 42


@pytest.mark.parametrize("table", ["organizations", "users", "org_members"])
@pytest.mark.parametrize("issue", ["missing", "duplicate", "disabled"])
def test_ineligible_identity_rejected(service, db, table, issue):
    rows = db.records[table]
    if issue == "missing":
        rows.clear()
    elif issue == "duplicate":
        rows.append(dict(rows[0], status="disabled"))
    else:
        rows[0]["status"] = "disabled"
    assert not service.is_member("company", "user")
    with pytest.raises(IdentityDenied):
        service.phone_user("company", PHONE)
    with pytest.raises(IdentityDenied):
        service.authenticate("company", PHONE, "test-password")
    with pytest.raises(IdentityDenied):
        service.bootstrap("company", "user")


@pytest.mark.parametrize("password", [None, "", "wrong-password"])
def test_password_cannot_fall_back_to_phone(service, password):
    with pytest.raises(IdentityDenied):
        service.authenticate("company", PHONE, password)


def test_missing_hash_cannot_fall_back_to_phone(db, service):
    db.records["users"][0]["password_hash"] = None
    with pytest.raises(IdentityDenied):
        service.authenticate("company", PHONE, "test-password")


def test_same_org_name_elsewhere_blocks_password_login(db, service):
    db.records["organizations"].append({"id": "other", "name": "企业", "status": "active"})
    with pytest.raises(IdentityDenied):
        service.authenticate("company", PHONE, "test-password")


@pytest.mark.parametrize("url", [None, "http://company/api/v1", "https://company@evil/api/v1",
                                 "https://company/api/v1?x=y", "https://company:65536/api/v1"])
def test_bad_model_origin_blocks_bootstrap(db, url):
    service = DesktopIdentity(db, frozenset({"company"}), model_base_url=url)
    with pytest.raises(IdentityDenied):
        service.bootstrap("company", "user")


def test_org_access_defaults_to_denied(db, service):
    assert not DesktopIdentity(db).is_member("company", "user")
    assert not service.is_member("other", "user")
    assert not service.is_member("company", "unknown")
    with pytest.raises(IdentityDenied):
        service.phone_user("company", "13900139000")


@pytest.mark.parametrize("credits", [None, False, "0"])
def test_missing_or_malformed_balance_is_not_an_authorization_error(db, service, credits):
    db.records["users"][0]["credits"] = credits
    with pytest.raises(IdentityUnavailable):
        service.bootstrap("company", "user")
