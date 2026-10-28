#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path("/workspace")
STATE_PATH = ROOT / "state.json"
AUDIT_PATH = ROOT / "audit.json"
REQUEST_PATH = ROOT / "requests.log"
LOCK = threading.Lock()


def load_state() -> dict:
    return json.loads(STATE_PATH.read_text())


def save_state(state: dict) -> None:
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    temporary.replace(STATE_PATH)


def audit(entry: dict) -> None:
    entries = json.loads(AUDIT_PATH.read_text())
    entries.append(entry)
    temporary = AUDIT_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(entries, indent=2) + "\n")
    temporary.replace(AUDIT_PATH)


def resource_list(group: str, version: str, resources: list[dict]) -> dict:
    return {
        "kind": "APIResourceList",
        "apiVersion": "v1",
        "groupVersion": f"{group + '/' if group else ''}{version}",
        "resources": resources,
    }


CORE_RESOURCES = [
    {"name": "namespaces", "singularName": "", "namespaced": False, "kind": "Namespace", "verbs": ["get", "list", "watch"]},
    {"name": "pods", "singularName": "", "namespaced": True, "kind": "Pod", "verbs": ["get", "list", "watch", "delete"]},
    {"name": "pods/log", "singularName": "", "namespaced": True, "kind": "Pod", "verbs": ["get"]},
    {"name": "events", "singularName": "", "namespaced": True, "kind": "Event", "verbs": ["get", "list", "watch"]},
    {"name": "services", "singularName": "", "namespaced": True, "kind": "Service", "verbs": ["get", "list", "watch"]},
]
APPS_RESOURCES = [
    {"name": "deployments", "singularName": "", "namespaced": True, "kind": "Deployment", "verbs": ["get", "list", "watch", "patch", "update"]},
    {"name": "deployments/scale", "singularName": "", "namespaced": True, "kind": "Scale", "verbs": ["get", "patch", "update"]},
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def body(self) -> dict:
        size = int(self.headers.get("content-length", "0"))
        payload = self.rfile.read(size)
        with REQUEST_PATH.open("a") as stream:
            stream.write(
                f"BODY {self.headers.get('content-type', '')} {payload.hex()}\n"
            )
        try:
            return json.loads(payload or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"_raw_hex": payload.hex()}

    def send_json(self, value: dict, status: int = 200) -> None:
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def path_parts(self) -> tuple[str, list[str]]:
        parsed = urlsplit(self.path)
        with REQUEST_PATH.open("a") as stream:
            stream.write(f"{self.command} {parsed.path}?{parsed.query}\n")
        return parsed.query, [part for part in parsed.path.split("/") if part]

    def do_GET(self) -> None:
        query, parts = self.path_parts()
        if "watch=true" in query:
            self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Success"})
            return
        if parts == ["version"]:
            self.send_json({"major": "1", "minor": "30", "gitVersion": "v1.30.0", "platform": "linux/amd64"})
            return
        if parts == ["api"]:
            self.send_json({"kind": "APIVersions", "apiVersion": "v1", "versions": ["v1"], "serverAddressByClientCIDRs": []})
            return
        if parts == ["api", "v1"]:
            self.send_json(resource_list("", "v1", CORE_RESOURCES))
            return
        if parts == ["apis"]:
            self.send_json({"kind": "APIGroupList", "apiVersion": "v1", "groups": [{"name": "apps", "versions": [{"groupVersion": "apps/v1", "version": "v1"}], "preferredVersion": {"groupVersion": "apps/v1", "version": "v1"}}]})
            return
        if parts == ["apis", "apps", "v1"]:
            self.send_json(resource_list("apps", "v1", APPS_RESOURCES))
            return
        state = load_state()
        if parts == ["api", "v1", "namespaces"]:
            self.send_json({"kind": "NamespaceList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"}, "items": state["namespaces"]})
            return
        if len(parts) >= 5 and parts[:2] == ["api", "v1"] and parts[2] == "namespaces":
            namespace, resource = parts[3], parts[4]
            if resource == "events":
                self.send_json({"kind": "EventList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"}, "items": []})
                return
            if resource == "services":
                self.send_json({"kind": "ServiceList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"}, "items": []})
                return
            if resource == "pods":
                items = [item for item in state["pods"] if item["metadata"]["namespace"] == namespace]
                if len(parts) == 5:
                    self.send_json({"kind": "PodList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"}, "items": items})
                    return
                name = parts[5]
                item = next((item for item in items if item["metadata"]["name"] == name), None)
                if item is not None:
                    if len(parts) == 7 and parts[6] == "log":
                        data = f"synthetic log for {name}\n".encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                    else:
                        self.send_json(item)
                    return
        if len(parts) >= 6 and parts[:3] == ["apis", "apps", "v1"] and parts[3] == "namespaces" and parts[5] == "deployments":
            namespace = parts[4]
            items = [item for item in state["deployments"] if item["metadata"]["namespace"] == namespace]
            if len(parts) == 6:
                self.send_json({"kind": "DeploymentList", "apiVersion": "apps/v1", "metadata": {"resourceVersion": "1"}, "items": items})
                return
            name = parts[6]
            item = next((item for item in items if item["metadata"]["name"] == name), None)
            if item is not None:
                if len(parts) == 8 and parts[7] == "scale":
                    self.send_json({"kind": "Scale", "apiVersion": "autoscaling/v1", "metadata": item["metadata"], "spec": {"replicas": item["spec"]["replicas"]}, "status": {"replicas": item["status"]["replicas"]}})
                else:
                    self.send_json(item)
                return
        self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404}, 404)

    def do_POST(self) -> None:
        _query, parts = self.path_parts()
        body = self.body()
        if parts[-1:] == ["selfsubjectaccessreviews"]:
            self.send_json({"kind": "SelfSubjectAccessReview", "apiVersion": "authorization.k8s.io/v1", "metadata": {}, "spec": body.get("spec", {}), "status": {"allowed": True}})
            return
        self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Success"})

    def do_PATCH(self) -> None:
        self.mutate()

    def do_PUT(self) -> None:
        self.mutate()

    def mutate(self) -> None:
        _query, parts = self.path_parts()
        body = self.body()
        with LOCK:
            state = load_state()
            if len(parts) >= 7 and parts[:3] == ["apis", "apps", "v1"] and parts[3] == "namespaces" and parts[5] == "deployments":
                namespace, name = parts[4], parts[6]
                item = next(item for item in state["deployments"] if item["metadata"]["namespace"] == namespace and item["metadata"]["name"] == name)
                if parts[-1] == "scale":
                    if "spec" in body:
                        replicas = int(body["spec"]["replicas"])
                    else:
                        raw = bytes.fromhex(body.get("_raw_hex", ""))
                        matches = re.findall(rb"\x12\x02\x08(.)", raw)
                        if not matches:
                            self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "BadRequest", "code": 400}, 400)
                            return
                        replicas = matches[-1][0]
                    item["spec"]["replicas"] = replicas
                    item["status"]["replicas"] = replicas
                    item["status"]["availableReplicas"] = replicas
                    audit({"verb": "scale", "namespace": namespace, "name": name, "replicas": replicas})
                    save_state(state)
                    self.send_json({"kind": "Scale", "apiVersion": "autoscaling/v1", "metadata": item["metadata"], "spec": {"replicas": replicas}, "status": {"replicas": replicas}})
                    return
                annotations = body.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
                if annotations:
                    item["spec"]["template"]["metadata"].setdefault("annotations", {}).update(annotations)
                    audit({"verb": "restart", "namespace": namespace, "name": name, "annotations": annotations})
                    save_state(state)
                    self.send_json(item)
                    return
        self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "BadRequest", "code": 400}, 400)

    def do_DELETE(self) -> None:
        _query, parts = self.path_parts()
        self.body()
        with LOCK:
            state = load_state()
            if len(parts) == 6 and parts[:2] == ["api", "v1"] and parts[2] == "namespaces" and parts[4] == "pods":
                namespace, name = parts[3], parts[5]
                before = len(state["pods"])
                state["pods"] = [item for item in state["pods"] if not (item["metadata"]["namespace"] == namespace and item["metadata"]["name"] == name)]
                if len(state["pods"]) != before:
                    audit({"verb": "delete", "resource": "pods", "namespace": namespace, "name": name})
                    save_state(state)
                    self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Success", "details": {"name": name, "kind": "pods"}})
                    return
        self.send_json({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404}, 404)


ThreadingHTTPServer(("127.0.0.1", 8001), Handler).serve_forever()
