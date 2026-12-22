from immich_merge.fingerprint import edits_fingerprint, fingerprint


def test_a_fingerprint_ignores_key_order_and_sees_every_value() -> None:
    assert fingerprint({"a": 1, "b": [2, 3]}) == fingerprint({"b": [2, 3], "a": 1})
    assert fingerprint({"a": 1, "b": [2, 3]}) != fingerprint({"a": 1, "b": [3, 2]})
    assert len(fingerprint({})) == 64


def test_an_edit_list_enters_as_actions_and_parameters_only() -> None:
    from_immich = [
        {"id": "first-id", "action": "crop", "parameters": {"x": 1, "y": 2, "width": 3, "height": 4}},
        {"id": "second-id", "action": "rotate", "parameters": {"angle": 90}},
    ]
    from_database = [
        {"action": "crop", "parameters": {"height": 4, "width": 3, "y": 2, "x": 1}},
        {"action": "rotate", "parameters": {"angle": 90}},
    ]
    assert edits_fingerprint(from_immich) == edits_fingerprint(from_database)


def test_an_edit_lists_order_and_values_change_its_fingerprint() -> None:
    crop = {"action": "crop", "parameters": {"x": 1, "y": 2, "width": 3, "height": 4}}
    rotate = {"action": "rotate", "parameters": {"angle": 90}}
    assert edits_fingerprint([crop, rotate]) != edits_fingerprint([rotate, crop])
    assert edits_fingerprint([rotate]) != edits_fingerprint([{"action": "rotate", "parameters": {"angle": 270}}])
    assert edits_fingerprint([]) != edits_fingerprint([rotate])
