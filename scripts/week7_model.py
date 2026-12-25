import re


def select(args: list[str]) -> tuple[str, str, int]:
    if not args:
        return ("Qwen/Qwen2.5-0.5B-Instruct",
                "7ae557604adf67be50417f59c2c2f167def9a775", 2_000_000_000)
    if len(args) != 3 or args[0] != "chat" or not re.fullmatch("[0-9a-f]{40}", args[1]):
        raise ValueError("Expected: chat FULL_COMMIT_SHA MAX_BYTES")
    cap = int(args[2])
    if not 0 < cap <= 4_000_000_000:
        raise ValueError("Review the download and storage budget; cap outside this lab")
    return "Qwen/Qwen2.5-1.5B-Instruct", args[1], cap


def check_size(expected: dict[str, int], cap: int) -> None:
    if not expected or sum(expected.values()) > cap:
        raise ValueError("Missing snapshot or over the reviewed limit; do not upload")


def check_existing(existing: dict[str, int], expected: dict[str, int]) -> None:
    if any(expected.get(key) != size for key, size in existing.items()):
        raise ValueError("Conflicting object; inspect the revision instead of overwriting")
