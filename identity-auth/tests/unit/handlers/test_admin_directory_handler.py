import json

import pytest

import handlers.admin_directory_handler as directory_handler


class FakeRepo:
    def __init__(self, names):
        self.names = names
        self.asked: list[list[str]] = []

    def get_names_by_ids(self, ids):
        self.asked.append(ids)
        return {i: self.names[i] for i in ids if i in self.names}


@pytest.fixture
def repo():
    fake = FakeRepo({"a1": "Super Admin", "a2": "Vikram Shah"})
    directory_handler._deps = {"admin_repo": fake}
    yield fake
    directory_handler._deps = None


def _event(ids, caller=True):
    event = {"headers": {}, "queryStringParameters": {"ids": ids} if ids is not None else None}
    if caller:
        event["requestContext"] = {
            "authorizer": {"lambda": {"adminId": "ops-1", "roles": "Ops", "pages": "inventory"}}
        }
    return event


def test_returns_names_for_known_ids_only(repo):
    response = directory_handler.handler(_event("a2,unknown,a1,a2"), None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["data"]["items"] == [
        {"id": "a2", "name": "Vikram Shah"},
        {"id": "a1", "name": "Super Admin"},
    ]
    assert repo.asked == [["a2", "unknown", "a1"]]  # de-duplicated


def test_any_signed_in_admin_may_ask_but_not_anonymous(repo):
    assert directory_handler.handler(_event("a1", caller=False), None)["statusCode"] == 401


def test_no_ids_is_an_empty_list(repo):
    response = directory_handler.handler(_event(None), None)

    assert json.loads(response["body"])["data"]["items"] == []


def test_too_many_ids_is_rejected(repo):
    ids = ",".join(f"id{i}" for i in range(directory_handler.MAX_IDS + 1))

    response = directory_handler.handler(_event(ids), None)

    assert response["statusCode"] == 422
    assert repo.asked == []


# --- MA-165 FR-5: list-all mode ------------------------------------------------


class ListRepo(FakeRepo):
    def __init__(self, active):
        super().__init__({})
        self.active = active
        self.limits: list[int] = []

    def list_active_names(self, limit):
        self.limits.append(limit)
        return self.active[:limit]


def _all_event(params):
    event = _event(None)
    event["queryStringParameters"] = params
    return event


def test_all_lists_active_admins_with_ids_and_names_only():
    repo = ListRepo([("a2", "Asha"), ("a1", "Vikram")])
    directory_handler._deps = {"admin_repo": repo}
    try:
        response = directory_handler.handler(_all_event({"all": "true"}), None)
    finally:
        directory_handler._deps = None

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["data"] == {
        "items": [{"id": "a2", "name": "Asha"}, {"id": "a1", "name": "Vikram"}],
        "truncated": False,
    }
    assert repo.limits == [directory_handler.MAX_LIST_ALL + 1]


def test_all_is_capped_and_says_so():
    repo = ListRepo([(f"a{i}", f"Admin {i:04d}") for i in range(directory_handler.MAX_LIST_ALL + 1)])
    directory_handler._deps = {"admin_repo": repo}
    try:
        data = json.loads(directory_handler.handler(_all_event({"all": "true"}), None)["body"])["data"]
    finally:
        directory_handler._deps = None

    assert len(data["items"]) == directory_handler.MAX_LIST_ALL
    assert data["truncated"] is True


@pytest.mark.parametrize("params", [{"all": "true", "ids": "a1"}, {"all": "yes"}])
def test_all_rejects_bad_combinations(params):
    directory_handler._deps = {"admin_repo": ListRepo([])}
    try:
        assert directory_handler.handler(_all_event(params), None)["statusCode"] == 422
    finally:
        directory_handler._deps = None
