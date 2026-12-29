"""Send the plan of another library's export to a running ImmichMerge, a dry run unless `--live` is given.

Run it as `uv run python scripts/replay.py --url URL --export FILE`.
The export is the file `GET /api/export` answered in the other library, and URL is the tool of this one.
A dry run asks for the plan, prints what it would send and what has no match here, and changes nothing.
`--live` sends the plan's requests through the tool's own routes, so its dry run setting must be off.
It then asks for a new plan, until a plan holds no request.
A second start goes on from where the library is.

A key table is a CSV file of two columns with no header: the SHA-1 of an original file, and a key of your choice.
Photos of the two libraries match where their keys and EXIF orientations do.
Give one key only to files that show the same picture, the same way up and uncropped, at any size.
A table replaces the SHA-1 for its whole library, so a photo it leaves out or gives no key matches nothing.

The exit status is 0 once nothing is left to send, or after a dry run, and 1 where it stopped before that.
ARCHITECTURE.md section 5, Replay, describes the plan.
"""

import argparse
import contextlib
import csv
import json
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Container
from pathlib import Path
from typing import Any, cast

import httpx
from tier2_corpus import replace_file

from immich_merge import interrupt
from immich_merge.api_models import API_VERSION

CLIENT_HEADERS = {"ImmichMerge-Client": "replay"}
POLL_SECONDS = 1.0
MAX_PLANS = 200
"""A bound that only ends a cycle. A plan moves at most 500 faces off a person, so a large library takes several."""
_SHA1 = re.compile("[0-9a-fA-F]{40}")

STEPS = ("turns", "people", "answers")

Sent = Counter[tuple[str, str]]


class Stopped(Exception):  # noqa: N818 - the name is what the script does
    """Why the replay ends before nothing is left to send."""


class Refused(Stopped):
    """The tool answered a request with a refusal, so it did not act on it."""


def read_table(path: Path) -> dict[str, str]:
    """A key table as SHA-1 to key."""
    table: dict[str, str] = {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for number, row in enumerate(csv.reader(handle), start=1):
            if not row:
                continue
            if len(row) != 2 or not _SHA1.fullmatch(row[0].strip()):
                raise ValueError(f"{path}: line {number} is not a SHA-1 and a key")
            sha1, key = row[0].strip().lower(), row[1].strip()
            if not key:
                continue
            if table.setdefault(sha1, key) != key:
                raise ValueError(f"{path}: line {number} gives {sha1} a second key")
    return table


def read_body(args: argparse.Namespace) -> dict[str, Any]:
    """The body of the plan request. The decision record is not read by it, so it is left out."""
    export = json.loads(args.export.read_text(encoding="utf-8"))
    if not isinstance(export, dict):
        raise ValueError(f"{args.export}: not an export")
    export = cast("dict[str, Any]", export)
    body: dict[str, Any] = {"export": {name: value for name, value in export.items() if name != "decisions"}}
    for name, path in (("export_keys", args.export_keys), ("import_keys", args.import_keys)):
        if path is not None:
            body[name] = read_table(path)
    return body


def call(http: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    """One request's answer. It is sent once, since a write must not be sent again on a guess."""
    try:
        response = http.request(method, path, **kwargs)
        if response.is_success:
            return response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        raise Stopped(f"{method} {path} failed: {type(error).__name__}: {error}") from error
    try:
        detail = response.json()["detail"]
    except ValueError, KeyError, TypeError:
        detail = response.text[:500]
    stopped = Refused if response.is_client_error else Stopped
    raise stopped(f"{method} {path} answered {response.status_code}: {detail}")


def wait(what: str, read: Callable[[], Any], going: str, seconds: float) -> Any:
    """Read until the state is no longer `going`, for at most `seconds`."""
    deadline = time.monotonic() + seconds
    while (document := read())["state"] == going:
        if time.monotonic() >= deadline:
            raise Stopped(f"{what} was still {going} after {seconds:g} seconds")
        time.sleep(POLL_SECONDS)
    return document


def check_tool(http: httpx.Client, live: bool, seconds: float) -> None:
    """Stop on a tool of another API version, or one that would send nothing to Immich, then wait for its faces."""
    status = call(http, "GET", "/api/status")
    version = status.get("api_version")
    if version != API_VERSION:
        raise Stopped(
            f"the tool's API version is {version}, and this script was written for {API_VERSION}."
            " Run the script from a checkout of the release that the tool runs"
        )
    if live and status["settings"]["dry_run"]:
        raise Stopped(
            "the tool's dry run setting is on, so its runs would change nothing in Immich."
            ' Turn it off with PUT /api/settings {"dry_run": false}, then start again'
        )
    store = wait("the face store", lambda: call(http, "GET", "/api/store"), "loading", seconds)
    if store["state"] != "ready":
        raise Stopped(f"the face store is {store['state']}: {store['error']}")


def send(http: httpx.Client, request: dict[str, Any], sent: Sent, seconds: float, name: str = "replay") -> None:
    """Send one request of a plan, and see the run it starts to its end.

    It counts as sent from before the call, since the tool may act on a request whose answer is lost.
    """
    path = request["path"]
    key = request["step"], path
    sent[key] += 1
    try:
        answer = call(http, "POST", path, json=request["body"])
    except Refused:
        sent -= Counter([key])
        raise
    except Stopped as error:
        raise Stopped(f"{error}. The tool may have acted on the request") from error
    except KeyboardInterrupt:
        print(f"{name}: the tool may have acted on POST {path}", file=sys.stderr)
        raise
    if not request["run"]:
        return
    run_id = answer["run_id"]
    print(f"waiting for run {run_id} of {path}", flush=True)
    run = wait(f"run {run_id}", lambda: call(http, "GET", f"/api/merge/{run_id}"), "running", seconds)
    if run["mode"] != "live":
        reason = run.get("dry_run_reason") or "the tool made it one"
        raise Stopped(f"run {run_id} of {path} was a dry run: {reason}")
    if run["outcome"] != "completed":
        raise Stopped(f"run {run_id} of {path} ended {run['outcome']}: {run['error'] or 'see the run in the tool'}")


def print_requests(counts: Sent) -> None:
    for (step, path), count in counts.items():
        print(f"  {step}  POST {path}  {count}", flush=True)


def replay(
    http: httpx.Client,
    body: dict[str, Any],
    live: bool,
    seconds: float,
    sent: Sent,
    plans: list[dict[str, Any]],
    steps: Container[str] = STEPS,
    name: str = "replay",
) -> None:
    """Ask for a plan and, where live, send it, until a plan holds no request of `steps`.

    Every plan is added to `plans`, with only the requests of those steps.
    """
    check_tool(http, live, seconds)
    while True:
        plan = call(http, "POST", "/api/replay/plan", json=body)
        plan["requests"] = [each for each in plan["requests"] if each["step"] in steps]
        repeated = bool(plans) and bool(plan["requests"]) and plan["requests"] == plans[-1]["requests"]
        plans.append(plan)
        print(f"plan {len(plans)}: {len(plan['requests'])} requests, {plan['waiting']} waiting", flush=True)
        print_requests(Counter((each["step"], each["path"]) for each in plan["requests"]))
        if not live or not plan["requests"]:
            return
        if repeated:
            raise Stopped("the plan asks for what the one before it asked for, so sending it again would not end")
        if len(plans) > MAX_PLANS:
            raise Stopped(f"there were still requests after {MAX_PLANS} plans")
        for request in plan["requests"]:
            send(http, request, sent, seconds, name)


def finish(plans: list[dict[str, Any]], sent: Sent, live: bool, report: Path | None) -> None:
    """What was sent, and what the last plan could not match."""
    if live:
        print(f"requests sent: {sent.total()}")
        print_requests(sent)
    else:
        print("dry run: nothing was changed, and --live sends the requests")
    if not plans:
        return
    unmatched = plans[-1]["unmatched"]
    print(f"unmatched: {sum(len(each['ids']) for each in unmatched)}")
    for each in unmatched:
        print(f"  {each['kind']}  {each['reason']}  {len(each['ids'])}")
    sys.stdout.flush()
    if report is not None:
        replace_file(report, lambda path: path.write_text(json.dumps(unmatched, indent=1), encoding="utf-8"))


def connect(url: str, api_key_file: Path | None, http: httpx.Client | None) -> contextlib.AbstractContextManager[Any]:
    """The client of the tool, or `http` where one is given, sending this script's headers."""
    headers = dict(CLIENT_HEADERS)
    if api_key_file is not None:
        headers["x-api-key"] = api_key_file.read_text(encoding="utf-8").strip()
    if http is None:
        return httpx.Client(base_url=url, headers=headers, timeout=httpx.Timeout(600.0, connect=10.0))
    http.headers.update(headers)
    return contextlib.nullcontext(http)


def guarded(name: str, live: bool, work: Callable[[], None], finish: Callable[[], None]) -> int:
    """Do the work and then `finish`, however the work ends, and answer the exit status."""
    status = 0
    try:
        work()
    except Stopped as error:
        print(f"{name}: stopped: {error}", file=sys.stderr)
        status = 1
    except KeyboardInterrupt:
        if live:
            print(f"{name}: a run the tool already started goes on there", file=sys.stderr)
        raise
    finally:
        try:
            finish()
        except OSError as error:
            print(f"{name}: {error}", file=sys.stderr)
            status = 1
    return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="the address of the tool, such as http://127.0.0.1:8080")
    parser.add_argument("--export", type=Path, required=True, help="the export of the other library")
    parser.add_argument("--export-keys", type=Path, help="the key table of the export's library")
    parser.add_argument("--import-keys", type=Path, help="the key table of this library")
    parser.add_argument("--api-key-file", type=Path, help="an admin's API key, where the tool's sign-in is on")
    parser.add_argument("--live", action="store_true", help="send the requests (default: dry run)")
    parser.add_argument("--report", type=Path, help="write the last plan's unmatched list here as JSON")
    parser.add_argument(
        "--timeout",
        type=float,
        default=3600.0,
        help="bound on the faces loading and on each run, in seconds (default: 3600)",
    )
    return parser


def main(argv: list[str] | None = None, http: httpx.Client | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        body = read_body(args)
        client = connect(args.url, args.api_key_file, http)
    except (OSError, ValueError, csv.Error, httpx.InvalidURL) as error:
        print(f"replay: {error}", file=sys.stderr)
        return 1
    sent: Sent = Counter()
    plans: list[dict[str, Any]] = []
    with client as connected:
        return guarded(
            "replay",
            args.live,
            lambda: replay(connected, body, args.live, args.timeout, sent, plans),
            lambda: finish(plans, sent, args.live, args.report),
        )


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "replay"))
