"""Command line entry point: runs the web server."""

import argparse
import sys
import types
from collections.abc import Sequence

import uvicorn
from fastapi import FastAPI

from immich_merge import get_version, interrupt
from immich_merge.api import create_app, default_app_dependencies
from immich_merge.config import load_environment
from immich_merge.state import NewerStateError, prepare_state


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser; the tool takes no options besides help and version."""
    parser = argparse.ArgumentParser(
        prog="immich_merge",
        description="Serve the ImmichMerge web app. Configuration comes from environment variables.",
    )
    parser.add_argument("--version", action="version", version=get_version())
    return parser


class RecordingServer(uvicorn.Server):
    """A server that records the first signal it captures, since uvicorn re-raises the captured ones last first."""

    def handle_exit(self, sig: int, frame: types.FrameType | None) -> None:
        """Pass on each signal but one Python runs inside this handler or the uvicorn one it calls, as on_signal does.

        Such a signal arrived with the first, as when SIGINT and SIGTERM are sent together. Passed on, it reaches
        uvicorn as a second signal, and uvicorn takes a SIGINT after any signal as a forced exit. That skips the wait
        for open connections and the lifespan shutdown, whose task is then cancelled with a logged traceback.
        """
        if interrupt.inside_handler(frame, RecordingServer.handle_exit.__code__, uvicorn.Server.handle_exit.__code__):
            return
        if not interrupt.received:
            interrupt.received.append(sig)
        super().handle_exit(sig, frame)


def serve(app: FastAPI, *, host: str, port: int, log_level: str) -> None:
    """Run the app until it is stopped; the signal that stopped it stays recorded for the entry point."""
    RecordingServer(uvicorn.Config(app, host=host, port=port, log_level=log_level)).run()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the server until it is stopped; an interrupt propagates to interrupt.run_interruptible.

    Returns 1 without serving where a newer version of the tool wrote state.db.
    """
    build_parser().parse_args(argv)
    env = load_environment()
    try:
        prepare_state(env.config_dir)
    except NewerStateError as error:
        print(f"immich_merge: {error}", file=sys.stderr)
        return 1
    deps = default_app_dependencies(env)
    deps.workbench.start()
    app = create_app(deps)
    serve(app, host="0.0.0.0", port=env.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "immich_merge"))
