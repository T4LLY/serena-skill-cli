import json

from serena_skill_cli.output import render


def test_compact_json_is_default():
    text = render({"a": 1})
    assert "\n" not in text
    assert json.loads(text) == {"a": 1}
