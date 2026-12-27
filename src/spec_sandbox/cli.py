"""Command line: plan, check, serve, image."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__
from .app import App
from .check import STEPS, run
from .infer import CANNED, ECHO, REFUSED, STATEFUL, Plan
from .server import make
from .spec import Spec, SpecError

MEANING = {
    STATEFUL: "create, read, change, delete and list on records the sandbox keeps",
    ECHO: "an action on a record: answers with the stored record, and its effect is not modelled",
    CANNED: "answered from the response schema, nothing kept",
    REFUSED: "not served: the sandbox answers 501 and changes nothing",
}
DOCKERFILE = """\
FROM python:3.12-slim
RUN useradd --system sandbox && mkdir /data && chown sandbox /data
WORKDIR /sandbox
COPY spec_sandbox ./spec_sandbox
COPY spec.json hints.json seed.json ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER sandbox
VOLUME /data
EXPOSE 4010
HEALTHCHECK --interval=10s --timeout=3s CMD ["python", "-c", \\
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4010/_sandbox', timeout=2)"]
ENTRYPOINT ["python", "-m", "spec_sandbox", "serve", "spec.json", "--host", "0.0.0.0", "--port", "4010", \\
            "--hints", "hints.json", "--seed", "seed.json", "--state", "/data/state.json"]
"""


def _json_file(path: str | None) -> dict:
    if not path:
        return {}
    found = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(found, dict):
        raise SpecError(f"{path} must hold a JSON object")
    return found


def cmd_plan(args) -> int:
    spec = Spec.load(args.spec)
    app = App(spec, _json_file(args.hints))
    plan: Plan = app.plan
    if args.json:
        about = app.about()
        print(json.dumps({"spec": about["spec"], "operations": about["operations"], "plan": app.describe()}, indent=2))
        return 0
    counts = plan.counts()
    print(f"{spec.title} {spec.version}: {len(plan.routes)} operations")
    for mode in (STATEFUL, ECHO, CANNED, REFUSED):
        print(f"  {mode:<9}{counts[mode]:>5}  {MEANING[mode]}")
    loose = sum(1 for route in plan.routes if app.unmodelled(route))
    print(f"writes among the echo and canned operations: {loose} (serve --strict answers them with 501)")
    asked = ", ".join(app.auth.kinds) or "nothing"
    print(f"sign-in the spec asks for: {asked}")
    broken = spec.scan()
    if broken:
        print(f"references in the spec that cannot be followed: {len(broken)} (each is read as: any value)")
    kept = [c for c in plan.collections.values() if c.kinds]
    print(f"collections: {len(kept)}, of which {sum(1 for c in kept if c.writable)} take writes")
    lists = {r.collection.path: r for r in plan.routes if r.kind == "list" and r.mode == STATEFUL}
    for collection in sorted(kept, key=lambda c: c.path):
        kinds = " ".join(k for k in ("create", "retrieve", "update", "delete", "list") if k in collection.kinds)
        line = f"  {collection.path}  [{kinds}]  id in {collection.id_field}"
        if collection.path in lists:
            line += f"  paging: {app.paging(lists[collection.path]).describe()}"
        print(line)
    if args.all:
        print("every operation:")
        for entry in app.describe():
            note = f"  ({entry['note']})" if entry.get("note") else ""
            print(f"  {entry['mode']:<9}{entry['operation']}{note}")
    return 0


def cmd_check(args) -> int:
    spec = Spec.load(args.spec)
    report = run(spec, _json_file(args.hints), independent=not args.built_in)
    totals = report.totals()
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(f"{report.title} {report.version}, replies checked with {report.validator}")
        print(f"{totals['collections']} collections, {totals['passed']} pass every step")
        if totals["check_could_not_ask"]:
            print(
                f"  {totals['check_could_not_ask']} more could not be asked: the check did not manage to write a "
                f"request their spec accepts"
            )
        for step in STEPS:
            ran = totals["steps"][step]
            if ran["ran"]:
                print(f"  {step:<9}{ran['ok']:>4} of {ran['ran']}")
        print(
            f"replies that fit the schema the spec documents: {totals['replies_valid']} of {totals['replies_checked']}"
        )
        if totals["replies_checked_built_in"]:
            print(
                f"  of those, checked with the built-in validator because the library could not read "
                f"their schema: {totals['replies_checked_built_in']}"
            )
        print(f"fields written and read back: {totals['fields_read_back']} of {totals['fields_sent']}")
        failed = [r for r in report.results if not r.passed]
        if failed:
            print("not passing:")
            for result in failed:
                for step, outcome in result.steps.items():
                    if outcome != "ok":
                        print(f"  {result.collection}  {step}: {outcome}")
        lost: dict[str, int] = {}
        for result in report.results:
            for name in result.lost:
                lost[name] = lost.get(name, 0) + 1
        if lost:
            names = ", ".join(f"{k} ({v})" for k, v in sorted(lost.items(), key=lambda kv: (-kv[1], kv[0])))
            print(f"fields not read back as written: {names}")
    return 1 if args.strict and totals["passed"] < totals["collections"] else 0


def cmd_serve(args) -> int:
    spec = Spec.load(args.spec)
    app = App(
        spec,
        _json_file(args.hints),
        key=args.key,
        ttl=args.token_ttl,
        always_auth=args.require_auth,
        state=args.state,
        seed=_json_file(args.seed),
        loose_refs=args.loose_refs,
        strict=args.strict,
    )
    if args.rate_limit:
        requests, _, seconds = args.rate_limit.partition("/")
        app.faults.limit = (int(requests), float(seconds or 60))
    server = make(app, args.host, args.port, args.quiet)
    counts = app.plan.counts()
    host, port = server.server_address[:2]
    print(f"{spec.title} {spec.version} sandbox on http://{host}:{port}{spec.base_path}", file=sys.stderr)
    print(
        f"  {counts[STATEFUL]} operations keep state, {counts[ECHO]} echo, {counts[CANNED]} canned, "
        f"{counts[REFUSED]} refused; {sum(len(r) for r in app.store.tables.values())} records to start with",
        file=sys.stderr,
    )
    print(f"  key: {app.auth.key}   OAuth client: {app.auth.client[0]} / {app.auth.client[1]}", file=sys.stderr)
    print(f"  token endpoint: {', '.join(sorted(app.auth.token_paths))}", file=sys.stderr)
    print(f"  controls: http://{host}:{port}/_sandbox", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_image(args) -> int:
    spec = Spec.load(args.spec)
    hints, seed = _json_file(args.hints), _json_file(args.seed)
    App(spec, hints, seed=seed)  # fail here, not when the container starts
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    package = out / "spec_sandbox"
    if package.exists():
        shutil.rmtree(package)
    shutil.copytree(Path(__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (out / "spec.json").write_text(json.dumps(spec.doc), encoding="utf-8")
    (out / "hints.json").write_text(json.dumps(hints, indent=2), encoding="utf-8")
    (out / "seed.json").write_text(json.dumps(seed, indent=2), encoding="utf-8")
    (out / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8", newline="\n")
    tag = args.tag or "spec-sandbox-image"
    print(f"wrote {out}")
    print(f"  docker build -t {tag} {out}")
    print(f"  docker run --rm -p 127.0.0.1:4010:4010 {tag}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spec-sandbox",
        description="A sandbox that keeps state, made from an OpenAPI spec.",
    )
    parser.add_argument("--version", action="version", version=f"spec-sandbox {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="what the sandbox would do for each operation of a spec")
    plan.add_argument("spec", help="an OpenAPI 3 file or address, JSON or YAML")
    plan.add_argument("--hints", help="a JSON file of hints")
    plan.add_argument("--all", action="store_true", help="list every operation")
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(run=cmd_plan)

    check = sub.add_parser("check", help="run every collection through create, read, change, list and delete")
    check.add_argument("spec")
    check.add_argument("--hints")
    check.add_argument("--built-in", action="store_true", help="check replies with the built-in validator only")
    check.add_argument("--strict", action="store_true", help="exit 1 when a collection does not pass")
    check.add_argument("--json", action="store_true")
    check.set_defaults(run=cmd_check)

    serve = sub.add_parser("serve", help="serve the sandbox")
    serve.add_argument("spec")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=4010)
    serve.add_argument("--key", default="sandbox-key", help="the credential the sandbox accepts from the start")
    serve.add_argument("--seed", help="a JSON file of records to start with: {collection path: [records]}")
    serve.add_argument("--state", help="a file to keep records in between runs")
    serve.add_argument("--hints")
    serve.add_argument("--token-ttl", type=int, default=3600, help="seconds an OAuth access token lasts")
    serve.add_argument("--rate-limit", help="requests/seconds for each credential, such as 100/60")
    serve.add_argument("--require-auth", action="store_true", help="ask for credentials even where the spec does not")
    serve.add_argument("--loose-refs", action="store_true", help="accept a write that names a record that is not there")
    serve.add_argument("--strict", action="store_true", help="answer 501 to a write the sandbox does not model")
    serve.add_argument("--quiet", action="store_true")
    serve.set_defaults(run=cmd_serve)

    image = sub.add_parser("image", help="write a Docker build folder for one spec's sandbox")
    image.add_argument("spec")
    image.add_argument("--out", required=True)
    image.add_argument("--hints")
    image.add_argument("--seed")
    image.add_argument("--tag")
    image.set_defaults(run=cmd_image)

    args = parser.parse_args(argv)
    try:
        code = args.run(args)
        sys.stdout.flush()
        return code
    except (SpecError, OSError, ValueError) as error:
        if _reader_left(error):
            return 0
        print(f"spec-sandbox: {error}", file=sys.stderr)
        return 2


def _reader_left(error: Exception) -> bool:
    """Whether whatever was reading the output has gone, as with `spec-sandbox plan spec.json | head`.

    Linux says so with a broken pipe. Windows gives a plain OSError, so there the test is whether standard
    output still takes a flush. The rest of the output then goes nowhere, so Python has nothing to complain
    about when it exits.
    """
    gone = isinstance(error, BrokenPipeError)
    if not gone and isinstance(error, OSError):
        try:
            sys.stdout.flush()
        except (OSError, ValueError):
            gone = True
    if gone:
        with contextlib.suppress(OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return gone


if __name__ == "__main__":
    raise SystemExit(main())
