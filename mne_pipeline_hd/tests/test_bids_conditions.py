"""Conversion of selected event IDs to condition sets of mne-nodes."""

import json

import pytest
from mne_bids import BIDSPath
from mne_nodes.backend.conditions import condition_sets, recording_conditions
from mne_nodes.backend.dataset_profile import profile_path

from mne_pipeline_hd.pipeline.bids_conditions import export_conditions

EVENT_ID = {"T1": -3, "T3/left": 5, "T3/right": 6}


def _recording(subject, selected, event_id=EVENT_ID, has_events=True):
    path = BIDSPath(
        subject=subject, task="a", datatype="meg", suffix="meg", extension=".fif"
    )
    return f"name{subject}", path, selected, event_id, has_events


def _conditions(root, recording):
    """Return the conditions like mne-nodes, as events and query by name."""
    profile = json.loads(profile_path(root).read_text())
    conditions = recording_conditions(
        condition_sets(profile["conditions"]), recording[1]
    )
    return {name: (c.events, c.query) for name, c in conditions.items()}


def test_condition_sets(tmp_path):
    code = "epochs.metadata.sort_values(by='rating').index[:len(epochs)//2]"
    recordings = [
        _recording("1", {"T1": None, "T3": None}),
        # The same in another order and as list of an older project
        _recording("2", ["T3", "T1"]),
        _recording("3", {"T1": None, "high": "rating > 5", "lower": code}),
        _recording("4", {"T1": None, "missing": None}, {"T1": 7}, has_events=False),
        _recording("5", {}),
    ]
    export_conditions(tmp_path, tmp_path / "new", recordings)
    sets = json.loads(profile_path(tmp_path).read_text())["conditions"]
    assert [
        (data["name"], len(data["recordings"]["recordings"]), data["event_id"])
        for data in sets
    ] == [("T1, T3", 2, {}), ("T1, high", 1, {}), ("T1", 1, {"T1": 7})]
    both = {"T1": (["T1"], ""), "T3": (["T3"], "")}
    assert _conditions(tmp_path, recordings[0]) == both
    assert _conditions(tmp_path, recordings[1]) == both
    # Without the Python code, which mne-nodes doesn't support
    assert _conditions(tmp_path, recordings[2]) == {
        "T1": (["T1"], ""),
        "high": (["T1"], "rating > 5"),
    }
    assert _conditions(tmp_path, recordings[3]) == {"T1": (["T1"], "")}
    assert _conditions(tmp_path, recordings[4]) == {}


@pytest.mark.parametrize("overwrite", [False, True])
def test_existing_conditions(tmp_path, overwrite):
    root, destination = tmp_path / "root", tmp_path / "bids"
    first = _recording("1", {"T1": None})
    path = export_conditions(destination, destination, [first])
    profile = json.loads((destination / path).read_text())
    profile["custom_groups"] = {"group": ["file"]}
    profile["conditions"][0]["conditions"]["T1"]["query"] = "changed"
    (destination / path).write_text(json.dumps(profile))
    recordings = [first, _recording("2", {"T1": None})]
    export_conditions(root, destination, recordings, overwrite=overwrite)
    assert json.loads((root / path).read_text())["custom_groups"] == {"group": ["file"]}
    query = "" if overwrite else "changed"
    assert _conditions(root, first) == {"T1": (["T1"], query)}
    assert _conditions(root, recordings[1]) == {"T1": (["T1"], "")}

    # Never write over a file which could not be read.
    (destination / path).write_text("{")
    (root / path).unlink()
    assert export_conditions(root, destination, recordings, overwrite=True) == path
    assert not (root / path).exists()
