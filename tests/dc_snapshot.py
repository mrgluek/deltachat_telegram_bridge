"""A message as the bridge really gets it from the core: the JSON of get_message (camelCase keys) wrapped in
deltachat2's Message, which snake-cases them (`viewType` -> `view_type`). Use this for message fakes: with a
SimpleNamespace a test can give a message any name, and the code it tests can read a name that the real object
does not have (`viewtype`, the MsgData input field) without any test noticing.

tests/test_dc_snapshot.py checks these keys against a running core."""
from deltachat2 import Message

# the keys of core 2.71.0's message object that the bridge reads or a test sets, with neutral values
_DEFAULTS = {
    "id": 1, "chatId": 10, "fromId": 12, "viewType": "Text", "text": "", "file": None, "fileName": None,
    "fileBytes": 0, "fileMime": None, "quote": None, "overrideSenderName": None, "isInfo": False, "isBot": False,
    "isEdited": False, "isForwarded": False, "hasHtml": False, "downloadState": "Done", "state": 10,
}


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.capitalize() for part in rest)


def snapshot(**fields) -> Message:
    """snapshot(view_type="Sticker", file=path); an unknown name is an error."""
    raw = dict(_DEFAULTS)
    for name, value in fields.items():
        key = _camel(name)
        if key not in raw:
            raise KeyError(f"not a key of a message: {name}")
        raw[key] = value
    return Message(raw)
