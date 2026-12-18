"""CLI presentation helpers for consistent console output."""

from __future__ import annotations

from .events import emit, has_handler

_verbose = False


def set_verbose(value: bool) -> None:
    global _verbose
    _verbose = value


def is_verbose() -> bool:
    return _verbose


def print_debug(message: str, *, enabled: bool | None = None) -> None:
    visible = _verbose if enabled is None else enabled
    if visible:
        _print("debug", message)


def summarize_error(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if line.upper().startswith("ERROR:")]
    message = (errors[-1] if errors else (lines[-1] if lines else "Unknown error"))
    return message.removeprefix("ERROR:").strip()[:350]

TRAXX_BANNER = r"""
######## ########     ###    ##     ## ##     ##
   ##    ##     ##   ## ##    ##   ##   ##   ##
   ##    ##     ##  ##   ##    ## ##     ## ##
   ##    ########  ##     ##    ###       ###
   ##    ##   ##   #########   ## ##     ## ##
   ##    ##    ##  ##     ##  ##   ##   ##   ##
   ##    ##     ## ##     ## ##     ## ##     ##
""".strip("\n")


def print_banner() -> None:
    if _verbose:
        print(TRAXX_BANNER)
    print("Traxx | Spotify playlist sync and audio downloads")


def print_section(title: str) -> None:
    if not has_handler():
        print(f"\n== {title} ==")


def _print(level: str, message: str) -> None:
    if not emit("log", level=level, message=message):
        label = "OK" if level == "success" else level.upper()
        print(f"[{label}] {message}", flush=True)


def print_info(message: str) -> None:
    _print("info", message)


def print_success(message: str) -> None:
    _print("success", message)


def print_warning(message: str) -> None:
    _print("warning", message)


def print_error(message: str) -> None:
    _print("error", message)
