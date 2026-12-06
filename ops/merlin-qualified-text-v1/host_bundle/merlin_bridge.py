#!/usr/bin/env python3
"""Connect a loopback Merlin Studio to its private ChatGPT plugin."""
import argparse
from model_qualification import ModelQualifier
import getpass
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_CONFIG = Path.home() / ".config" / "merlin-plugin" / "bridge.json"
ID = re.compile("[0-9a-f]{32}")
PROVIDERS = {"crossref", "arxiv"}

# Exact source/license/build evidence is pinned in QUALIFIED_PROFILE.json.
MODEL_QUALIFIER = ModelQualifier(runtime_license_verified=True)


class BridgeError(Exception):
    """An error safe to return to the plugin."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def config_from(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"origin", "key", "service_token"}:
        raise ValueError("Expected the pairing credential from Merlin Production")
    url = urlsplit(data["origin"])
    if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".chatgpt.site")
            or url.username or url.password or url.port or url.path or url.query or url.fragment):
        raise ValueError("Expected the HTTPS origin of the private Merlin Site")
    if not isinstance(data["key"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{64}", data["key"]):
        raise ValueError("Invalid relay key")
    token = data["service_token"]
    if not isinstance(token, str) or not 16 <= len(token) <= 4096 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("Invalid service credential")
    return data


def configure(path):
    data = config_from(getpass.getpass("Paste the private Merlin pairing credential: "))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".bridge-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print(f"Pairing saved for {data['origin']}.")


def fit(text, maximum):
    return str(text or "").encode()[:maximum].decode("utf-8", errors="ignore")


def fields(value, names):
    return {key: value[key] for key in names if key in value}


def identity(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise BridgeError("Expected an exact Merlin ID.")
    return value


class Studio:
    def __init__(self, port):
        self.port = port

    def request(self, path, payload=None, *, raw=False):
        headers = {}
        encoded = None
        if payload is not None:
            headers = {"X-Merlin-Token": self.request("/api/status")["session_token"],
                       "Content-Type": "application/json"}
            encoded = json.dumps(payload).encode()
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET" if payload is None else "POST", path, encoded, headers)
            response = connection.getresponse()
            if response.status >= 400:
                if response.status == 404:
                    raise BridgeError("Merlin could not find that record or API route.")
                if response.status == 403 and path == "/api/research/jobs":
                    raise BridgeError("Merlin refused the research request. Check Network research in Studio Settings.")
                if response.status == 409 and raw:
                    raise BridgeError("The saved evidence failed Merlin Studio's checksum check.")
                if response.status == 400 and path == "/api/plugin/chat":
                    raise BridgeError("Merlin rejected the chat request. Check model setup and active runs in Studio.")
                raise BridgeError(f"Merlin Studio returned HTTP {response.status}.")
            value = response.read(4 * 1024 * 1024 + 1)
            if len(value) > 4 * 1024 * 1024:
                raise BridgeError("Merlin returned more data than the bridge can read.")
            return value if raw else json.loads(value)
        except (OSError, HTTPException, ValueError, KeyError) as exc:
            raise BridgeError("Merlin Studio did not provide a usable response.") from exc
        finally:
            connection.close()

    def status(self):
        try:
            detail = self.request("/api/status")
        except BridgeError:
            return {"studio_ready": False}
        model = detail.get("model", {})
        status = {"studio_ready": detail.get("ready") is True,
                  "model_configured": model.get("configured") is True,
                  "model_reachable_last_studio_probe": model.get("reachable") is True,
                  "text_chat_available": detail.get("plugin_text_chat") is True,
                  "core_protocol_healthy": detail.get("core_runtime", {}).get("healthy") is True,
                  "literature_queue_ready": False}
        if detail.get("research_queue"):
            try:
                status["literature_queue_ready"] = isinstance(self.request("/api/research/jobs").get("jobs"), list)
            except BridgeError:
                pass
        status["model_qualification"] = self.model_qualification(detail)
        return status

    def model_qualification(self, detail=None, budget_seconds=3.0):
        try:
            detail = detail if detail is not None else self.request("/api/status")
            settings = self.request("/api/settings")
        except BridgeError:
            return MODEL_QUALIFIER.qualify({}, {}, budget_seconds=budget_seconds)
        return MODEL_QUALIFIER.qualify(detail, settings, budget_seconds=budget_seconds)

    def submit_research(self, args):
        query = args.get("query")
        source = args.get("source", "all")
        limit = args.get("limit", 10)
        if not isinstance(query, str) or not 2 <= len(" ".join(query.split())) <= 200:
            raise BridgeError("Enter a public literature search query of 2–200 characters.")
        if source not in {"all", *PROVIDERS} or type(limit) is not int or not 1 <= limit <= 20:
            raise BridgeError("Invalid research source or result limit.")
        receipt = self.request("/api/research/jobs", {"query": query, "source": source, "limit": limit})
        return {"job_id": receipt["id"], "status": "queued"}

    def list_research(self, args):
        limit = args.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise BridgeError("Choose a result limit from 1 to 20.")
        return {"jobs": self.request("/api/research/jobs")["jobs"][:limit]}

    def get_research(self, args):
        job = self.request("/api/research/jobs/" + identity(args.get("job_id")))
        response = fields(job, ("id", "query", "source", "result_limit", "status", "evidence_sources"))
        summary = job.get("result")
        if isinstance(summary, dict):
            response["retrieval"] = fields(summary, ("source_response_sha256", "errors", "error_class",
                                                     "retrieved_at", "claim_verification"))
            records = summary.get("results", [])
            response["records"] = [
                {name: fit(record[name], 750) for name in
                 ("title", "url", "source", "source_id", "published", "claim_verification") if name in record}
                for record in records[:20] if isinstance(record, dict)
            ]
        return response

    def verify_evidence(self, args):
        job_id = identity(args.get("job_id"))
        source = args.get("source")
        if source not in PROVIDERS:
            raise BridgeError("Choose Crossref or arXiv.")
        path = "/api/research/jobs/" + job_id
        job = self.request(path)
        expected = (job.get("result") or {}).get("source_response_sha256", {}).get(source)
        if source not in job.get("evidence_sources", []) or not expected:
            raise BridgeError("No saved provider response was found for that source and job.")
        captured = self.request(path + "/evidence/" + source, raw=True)
        observed = sha256(captured).hexdigest()
        return {"job_id": job_id, "source": source, "bytes": len(captured),
                "recorded_sha256": expected, "computed_sha256": observed, "verified": expected == observed}

    def start_chat(self, args):
        message = args.get("message")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 8000 or message.lstrip().startswith("/"):
            raise BridgeError("Enter a text-model prompt of 1–8000 characters.")
        body = {"message": message}
        if "conversation_id" in args:
            body["conversation_id"] = identity(args["conversation_id"])
        qualification = self.model_qualification(budget_seconds=6.0)
        if qualification.get("qualified") is not True:
            raise BridgeError("The local model does not currently match its qualified runtime profile.")
        return self.request("/api/plugin/chat", body)

    def get_chat(self, args):
        run_id = identity(args.get("run_id"))
        detail = self.request("/api/runs/" + run_id)
        run = detail["run"]
        response = fields(run, ("id", "conversation_id", "status", "created_at", "updated_at"))
        if run.get("error"):
            response["message"] = "Merlin could not complete the run. Details are available under Studio Activity."
        if run["status"] == "waiting_approval":
            response["message"] = "Review the pending action in Studio."
        if run["status"] == "completed":
            for event in run.get("events", []):
                if event.get("type") == "lean_verification":
                    response["lean_verification"] = event["receipt"]
            answers = [m["content"] for m in detail["conversation"]["messages"]
                       if m["role"] == "assistant" and run["created_at"] <= m["created_at"] <= run["updated_at"]]
            if answers:
                response["answer"] = fit(answers[-1], 16000)
                response["answer_truncated"] = response["answer"] != answers[-1]
        return response

    def cancel_chat(self, args):
        return self.request("/api/runs/" + identity(args.get("run_id")) + "/cancel", {})


def relay_request(config, path, data):
    request = Request(config["origin"] + path, data=json.dumps(data).encode(), method="POST",
                      headers={"Content-Type": "application/json",
                               "OAI-Sites-Authorization": "Bearer " + config["service_token"],
                               "X-Merlin-Relay-Key": config["key"]})
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            raw = response.read(96 * 1024 + 1)
            if len(raw) > 96 * 1024:
                raise BridgeError("The relay reply exceeded its byte limit.")
            return json.loads(raw)
    except HTTPError as exc:
        raise BridgeError(f"The private Site returned HTTP {exc.code}.") from None
    except (URLError, OSError, ValueError):
        raise BridgeError("The private Site could not be reached.") from None


def serve(config, studio):
    handlers = {
        "merlin_research_submit": studio.submit_research, "merlin_research_list": studio.list_research,
        "merlin_research_get": studio.get_research, "merlin_evidence_verify": studio.verify_evidence,
        "merlin_chat_start": studio.start_chat, "merlin_chat_get": studio.get_chat,
        "merlin_chat_cancel": studio.cancel_chat,
    }
    status, next_status, last_error = {}, 0, None
    while True:
        try:
            if time.monotonic() >= next_status:
                status = studio.status()
                next_status = time.monotonic() + 4
            job = relay_request(config, "/bridge/poll", {"status": status}).get("request")
            if job and time.time() * 1000 < job["expires_at"]:
                try:
                    handler = handlers.get(job["name"])
                    if not handler or not isinstance(job.get("arguments"), dict):
                        raise BridgeError("The bridge does not implement that request.")
                    data, ok = handler(job["arguments"]), True
                except BridgeError as exc:
                    data, ok = {"error": str(exc)}, False
                except (ValueError, TypeError, KeyError):
                    data, ok = {"error": "Merlin returned an unexpected result."}, False
                relay_request(config, "/bridge/result", {"id": job["id"], "lease": job["lease"],
                                                        "data": data, "ok": ok})
            if last_error:
                print("Reconnected to Merlin Production.", flush=True)
                last_error = None
            time.sleep(1)
        except BridgeError as exc:
            if str(exc) != last_error:
                print(str(exc), flush=True)
            last_error = str(exc)
            time.sleep(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--studio-port", type=int, default=8771)
    parser.add_argument("command", choices=("configure", "doctor", "run"))
    args = parser.parse_args()
    studio = Studio(args.studio_port)
    try:
        if args.command == "configure":
            configure(args.config)
        elif args.command == "doctor":
            print(json.dumps(studio.status(), indent=2))
        else:
            if args.config.stat().st_mode & 0o077:
                raise ValueError("Bridge configuration must be owner-only (chmod 600).")
            config = config_from(args.config.read_text())
            print(f"Connecting loopback Studio on port {args.studio_port} to {config['origin']}.", flush=True)
            serve(config, studio)
    except (OSError, ValueError, TypeError, BridgeError) as exc:
        parser.exit(1, f"Merlin bridge: {exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

