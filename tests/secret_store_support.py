"""One synthetic machine with secret stores; no real server, key store or terminal."""

from __future__ import annotations

import json
from pathlib import Path
import secrets
import sys

from sandbox.secrets.audit import SecretAudit
from sandbox.secrets.credentials.base import CredentialStoreError, locator_for_policy
from sandbox.secrets.service import SecretService
from sandbox.secrets.sources import SourceRegistry
from sandbox.secrets.stores.broker import StoreAdapter
from sandbox.secrets.stores.config import STORES_FILE, load_stores
from sandbox.secrets.stores.service import StoreService


REPO = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).with_name("secret_store_child.py")
OPEN_STORE = {
    "domain": "personal", "endpoint": "https://vault.example.invalid", "projectId": "project-p",
    "environment": "prod", "folders": ["/asb", "/shared"], "readClientId": "personal-reader",
    "writeClientId": "personal-writer", "operations": ["create", "replace"], "confirmWrites": False,
    "timeoutSeconds": 5,
}
CREATE_ONLY_STORE = {
    **OPEN_STORE, "domain": "office", "projectId": "project-o", "folders": ["/shared"],
    "readClientId": "office-reader", "writeClientId": "office-writer", "operations": ["create"],
}
READ_ONLY_STORE = {
    key: value for key, value in {
        **OPEN_STORE, "projectId": "project-l", "folders": ["/production"],
        "readClientId": "live-reader"}.items()
    if key not in ("writeClientId", "operations", "confirmWrites")
}


def private_file(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


class ChildAdapter(StoreAdapter):
    def __init__(self, state: Path) -> None:
        super().__init__()
        self.state = state

    def _command(self) -> list[str]:
        return [sys.executable, "-I", str(CHILD), str(REPO), str(self.state)]


class KeyStore:
    """The parent's side of the synthetic key store."""

    def __init__(self, machine: "Machine") -> None:
        self.machine = machine
        self.prepared = 0

    def prepare(self) -> None:
        self.prepared += 1

    def put(self, grant, value, *, intent) -> None:
        locator = locator_for_policy(grant)
        account = f"{locator.service}/{locator.account}"
        state = self.machine.state()
        if intent == "create" and account in state["logins"]:
            raise CredentialStoreError("credential_exists")
        state["logins"][account] = value
        self.machine.save_state(state)


class Machine:
    def __init__(self, root: Path, stores: dict | None = None) -> None:
        self.root = root.resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        for directory in (self.home, self.project):
            directory.mkdir(mode=0o700)
        self.personal = self.root / "personal.env"
        self.canaries: list[str] = []
        self.local = self.value()
        private_file(self.personal, f"LOCAL_KEY='{self.local}'\n")
        self.state_file = self.root / "state.json"
        self.stores = stores if stores is not None else {
            "personal": OPEN_STORE, "office": CREATE_ONLY_STORE, "live": READ_ONLY_STORE}
        self.register(self.stores)
        clients = {client: self.value() for store in self.stores.values()
                   for client in (store["readClientId"], store.get("writeClientId")) if client}
        private_file(self.state_file, json.dumps({
            "items": {}, "script": {}, "clients": clients, "logins": {}, "requests": [],
            "down": False, "locked": False, "revoke_fails": False, "no_folder": []}))
        self.key_store = KeyStore(self)
        self.sources: dict = {}
        self.sign_in()

    def __repr__(self) -> str:
        return "<synthetic machine>"

    def value(self) -> str:
        made = secrets.token_hex(24)
        self.canaries.append(made)
        return made

    def register(self, stores: dict) -> None:
        private_file(self.home / STORES_FILE, json.dumps({"version": 1, "stores": stores}))

    def state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def save_state(self, state: dict) -> None:
        private_file(self.state_file, json.dumps(state))

    def change(self, **changes) -> None:
        self.save_state({**self.state(), **changes})

    def requests(self) -> list:
        """What reached the server since the last call."""
        found = self.state()["requests"]
        self.change(requests=[])
        return found

    def stored(self, project: str, folder: str) -> dict:
        return {name: item["value"] for name, item in
                self.state()["items"].get(f"{project}|prod|{folder}", {}).items()}

    def sign_in(self) -> None:
        clients = self.state()["clients"]
        for store in load_stores(self.home).values():
            for capability in StoreService.capabilities(store):
                self.key_store.put(store.grant(capability, store.folders[0], (), home=self.home),
                                   clients[store.client_for(capability)], intent="replace")

    def secrets(self) -> SecretService:
        runtime = self.home / "runtime" / "secrets"
        return SecretService(
            SourceRegistry(self.project, self.sources, personal_path=self.personal),
            SecretAudit(runtime / "audit.jsonl"), revision_key_path=runtime / "revision.key")

    def service(self, *, confirm=None) -> StoreService:
        return StoreService(self.secrets(), load_stores(self.home), home=self.home,
                            adapter=ChildAdapter(self.state_file), credential_store=self.key_store,
                            confirm=confirm)

    def audit(self) -> list[dict]:
        path = self.home / "runtime" / "secrets" / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("ascii").splitlines()]

    def holds_no_value(self, *texts: object) -> bool:
        whole = "\n".join(text if isinstance(text, str) else json.dumps(text) for text in texts)
        return not any(value in whole for value in self.canaries)
