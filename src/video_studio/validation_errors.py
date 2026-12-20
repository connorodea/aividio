"""The client-facing shape of a 422 error list: each item carries `loc`, `msg` and `type` and nothing else.

`input` and `ctx` can hold the submitted value (a secret, a token, a URL with credentials), and `url` points at
library docs, so none of them is sent. Every 422 that lists field errors goes through here.
"""

from collections.abc import Iterable, Mapping
from typing import Any

ERROR_FIELDS = ("loc", "msg", "type")
_FIXED_MSG = {
    "uuid_parsing": "Input should be a valid UUID",
}


def _clean_loc(e: Mapping[str, Any]) -> Any:
    loc = e.get("loc")
    if e.get("type") == "extra_forbidden" and isinstance(loc, list | tuple) and loc:
        # The trailing item on extra_forbidden is the caller's own unvalidated key name.
        return list(loc[:-1]) or ["body"]
    return loc


def _clean_msg(e: Mapping[str, Any]) -> Any:
    kind = e.get("type")
    if kind in _FIXED_MSG:
        return _FIXED_MSG[kind]
    msg = e.get("msg")
    if kind == "union_tag_invalid" and isinstance(msg, str):
        _, sep, expected = msg.partition(" does not match any of the expected tags: ")
        return f"Input tag{sep}{expected}" if sep else "Input tag is not one of the expected tags"
    return msg


def public_errors(errors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in errors:
        item = {k: e[k] for k in ERROR_FIELDS if k in e}
        if "loc" in item:
            item["loc"] = _clean_loc(e)
        if "msg" in item:
            item["msg"] = _clean_msg(e)
        out.append(item)
    return out
