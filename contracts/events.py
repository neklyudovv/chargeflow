import json
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker


@lru_cache
def _validator():
    schema = json.loads(Path(__file__).with_name("events.v1.schema.json").read_text())
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_event(event):
    _validator().validate(event)
    return event
