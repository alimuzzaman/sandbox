"""A real store worker process whose server and key store are one JSON file.

Only the HTTPS exchange and the OS key store are replaced. Frames, grant checks, the
sign-in, every request shape and the sign-out are the production code. The file holds
synthetic values only. Usage: ``python -I secret_store_child.py REPO STATE``.
"""

from __future__ import annotations

import fcntl
import json
import signal
import sys
from urllib.parse import parse_qs, unquote, urlsplit


REPO, STATE = sys.argv[1:3]
sys.path.insert(0, REPO)

from sandbox.secrets.credentials import manifest                        # noqa: E402
from sandbox.secrets.credentials.base import CredentialStoreError       # noqa: E402
from sandbox.secrets.ownership import worker as base                    # noqa: E402
from sandbox.secrets.stores.worker import StoreWorker, main             # noqa: E402


class State:
    """The shared file, locked for one exchange at a time and never left half written."""

    def __enter__(self) -> dict:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        self.stream = open(STATE, "r+", encoding="utf-8")
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        self.data = json.load(self.stream)
        return self.data

    def __exit__(self, *_exc) -> None:
        self.stream.seek(0)
        self.stream.truncate()
        json.dump(self.data, self.stream)
        self.stream.close()
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


class KeyStore:
    def _read(self, locator) -> str:
        with State() as state:
            if state["locked"]:
                raise CredentialStoreError("credential_locked")
            if f"{locator.service}/{locator.account}" not in state["logins"]:
                raise CredentialStoreError("credential_missing")
            return state["logins"][f"{locator.service}/{locator.account}"]


def answer(status: int, data: object) -> tuple[int, bytearray]:
    return status, bytearray(json.dumps(data).encode("utf-8"))


def exchange(state: dict, worker: StoreWorker, method: str, target: str, body) -> tuple[int, bytearray]:
    if state["down"]:
        raise base._NotSent("endpoint_unreachable")
    if target == base.LOGIN_PATH:
        data = json.loads(body)
        state["requests"].append(["login", data["clientId"]])
        if state["clients"].get(data["clientId"]) != data["clientSecret"]:
            return answer(401, {"message": "Invalid credentials"})
        return answer(200, {"accessToken": "synthetic-" + data["clientId"], "expiresIn": 300,
                            "accessTokenMaxTTL": 300, "tokenType": "Bearer"})
    if target == base.REVOKE_PATH:
        state["requests"].append(["revoke"])
        if state["revoke_fails"]:
            return answer(503, {})
        return answer(200, {"message": base.REVOKE_ACKNOWLEDGMENT})
    url = urlsplit(target)
    assert url.path.startswith(base.SECRET_PREFIX), "unexpected route"
    name = unquote(url.path.removeprefix(base.SECRET_PREFIX))
    if method == "GET":
        query = {key: value[0] for key, value in parse_qs(url.query).items()}
        assert set(query) == {"projectId", "environment", "secretPath", "type", "viewSecretValue",
                              "expandSecretReferences", "includeImports"}, "GET shape"
        view = query["viewSecretValue"] == "true"
        state["requests"].append(["get", name, view])
        where = query
    else:
        data = json.loads(body)
        view, where = False, data
        state["requests"].append([method.lower(), name])
        wanted = {"projectId", "environment", "secretPath", "type", "secretValue"}
        assert method in ("POST", "PATCH"), "method"
        assert set(data) == (wanted | {"secretComment"} if method == "POST" else wanted), "write shape"
    behavior = state["script"].get(name)
    items = state["items"].setdefault(
        f"{where['projectId']}|{where['environment']}|{where['secretPath']}", {})
    if behavior == "denied":
        return answer(403, {"message": "forbidden"})
    if behavior == "limited":
        return answer(429, {"message": "slow down"})
    if method != "GET":
        if where["secretPath"] in state["no_folder"]:
            return answer(404, {"message": "Folder not found"})
        if behavior == "approval":
            return answer(200, {"approval": {"id": "synthetic"}})
        if behavior == "refused":
            return answer(422, {"message": "no"})
        if behavior == "raced":
            items[name] = {"id": "other-" + name, "version": 1, "value": "synthetic-other-writer"}
        if method == "POST" and name in items:
            return answer(400, {"message": f"Secret '{name}' already exists"})
        if behavior == "deleted_first":
            items.pop(name, None)
        if method == "PATCH" and name not in items:
            return answer(404, {"message": "Secret not found"})
        if behavior == "dropped":
            raise base._Uncertain("operation_timeout")
        old = items.get(name, {"id": "id-" + name, "version": 0})
        items[name] = {"id": old["id"], "version": old["version"] + 1,
                       "value": data["secretValue"].strip()}
        if behavior == "lost_answer":
            raise base._Uncertain("operation_timeout")
        if behavior == "overwritten":
            items[name] = {**items[name], "version": old["version"] + 2, "value": "synthetic-later-writer"}
        if behavior == "unreadable":
            state["script"][name] = "broken"
    if behavior == "broken":
        return answer(500, {"message": "synthetic"})
    if name not in items:
        return answer(404, {"message": "Secret not found"})
    record = {"id": items[name]["id"], "version": items[name]["version"], "secretKey": name,
              "workspace": where["projectId"], "environment": where["environment"], "type": "shared"}
    if method == "GET":
        record.update(secretPath=where["secretPath"], secretValueHidden=not view,
                      secretValue=items[name]["value"] if view else "<hidden-by-infisical>")
        if behavior == "hidden":
            record.update(secretValueHidden=True, secretValue="<hidden-by-infisical>")
        if behavior == "elsewhere":
            record["secretPath"] = "/elsewhere"
        if behavior == "moves":
            items[name]["version"] += 1
        if behavior == "vanishes":
            del items[name]
    return answer(200, {"secret": record})


def request(worker, method, target, body=None, *, auth=True, timeout=None):
    assert worker.user_agent == "sandbox-secret-store/1"
    assert auth == (target not in (base.LOGIN_PATH, base.REVOKE_PATH))
    with State() as state:
        return exchange(state, worker, method, target, body)


manifest.create_credential_store = lambda *_args, **_kwargs: KeyStore()
StoreWorker._request = request
main()
