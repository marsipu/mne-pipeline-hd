"""Convert event IDs and selected event IDs to condition sets of mne-nodes.

mne-nodes stores them with the dataset, see ``mne_nodes.backend.conditions`` and
``mne_nodes.backend.dataset_profile``.
"""

import ast
import json

from mne_nodes.backend.conditions import (
    SET_SEPARATOR,
    ConditionSet,
    condition_sets,
    event_tags,
)
from mne_nodes.backend.dataset_profile import (
    PROFILE_FORMAT_VERSION,
    profile_path,
    read_profile,
)

from mne_pipeline_hd.pipeline.pipeline_utils import logger


def _is_expression(selection):
    """Whether epochs are selected by Python code instead of a metadata query.

    MEEG.get_trial_epochs evaluates the text and only uses it as a query if this
    fails, e.g. since ``rating`` in ``rating > 5`` is no variable.
    """
    if not isinstance(selection, str):
        return True
    try:
        tree = ast.parse(selection.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return False
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return not names or bool(names & {"epochs", "np", "mne", "self"})


def recording_conditions(selected, event_id):
    """Return a condition for each selected event ID, and why others have none.

    ``selected`` maps the name of each trial to None or a metadata query.
    """
    if isinstance(selected, list):
        # Projects of older versions
        selected = dict.fromkeys(selected)
    tags = event_tags(event_id)
    # Queries select from epochs, which only have the selected events.
    events = sorted(trial for trial in selected if trial in tags)
    conditions, skipped = {}, {}
    for trial, selection in selected.items():
        if not selection or selection in tags:
            event = selection or trial
            if event in tags:
                conditions[trial] = {"events": [event], "query": ""}
            else:
                skipped[trial] = "it is none of their event IDs"
        elif _is_expression(selection):
            skipped[trial] = (
                "mne-nodes only supports metadata queries, but no Python code: "
                f"{selection}"
            )
        else:
            conditions[trial] = {"events": events, "query": selection}
    return conditions, skipped


def create_condition_sets(recordings):
    """Group recordings with the same event IDs and conditions to condition sets.

    Parameters
    ----------
    recordings : list of tuple
        The name in the project, the file name in the dataset, the selected event
        IDs, the event IDs and whether events were exported for each recording.
    """
    groups, all_skipped = {}, {}
    for name, file_name, selected, event_id, has_events in recordings:
        conditions, skipped = recording_conditions(selected, event_id)
        for reason in skipped.items():
            all_skipped.setdefault(reason, []).append(name)
        if not conditions:
            continue
        key = json.dumps([conditions, event_id], sort_keys=True)
        group = groups.setdefault(
            key,
            {
                "name": "",
                "recordings": {"mode": "recordings", "recordings": []},
                "event_id": {},
                "conditions": conditions,
            },
        )
        group["recordings"]["recordings"].append(file_name)
        if not has_events:
            # The dataset has no event IDs for events found later in mne-nodes.
            group["event_id"] = dict(event_id)
    for (trial, reason), names in all_skipped.items():
        logger().warning(
            f"No condition {trial} for {len(names)} recordings, since {reason} "
            f"({', '.join(names)})"
        )
    return list(groups.values())


def _name_set(condition_set, used):
    base = ", ".join(condition_set["conditions"]).replace(SET_SEPARATOR, ":")
    base = base if len(base) <= 50 else f"{base[:47]}..."
    name, number = base, 2
    while name in used:
        name, number = f"{base} ({number})", number + 1
    condition_set["name"] = name
    used.add(name)


def _add_sets(existing, new, recordings, overwrite):
    """Return the existing condition sets with those of the exported recordings."""
    existing = json.loads(json.dumps(existing))
    exported = {path.basename: path for path in recordings}
    for data in existing if overwrite else []:
        selection = data.get("recordings", {})
        if selection.get("mode") == "recordings":
            selection["recordings"] = [
                name for name in selection["recordings"] if name not in exported
            ]
    if overwrite:
        existing = [
            data
            for data in existing
            if data.get("recordings", {}).get("mode") != "recordings"
            or data["recordings"]["recordings"]
        ]
    parsed = condition_sets(existing)
    added = []
    for data in new:
        names = data["recordings"]["recordings"]
        if not overwrite:
            names = [
                name
                for name in names
                if not any(s.recordings.matches(exported[name]) for s in parsed)
            ]
        if not names:
            continue
        same = next(
            (
                old
                for old in existing
                if old.get("recordings", {}).get("mode") == "recordings"
                and ConditionSet.from_dict(old).conditions
                == ConditionSet.from_dict(data).conditions
                and old.get("event_id", {}) == data["event_id"]
            ),
            None,
        )
        if same is not None:
            same["recordings"]["recordings"].extend(names)
        else:
            data["recordings"]["recordings"] = names
            added.append(data)
    used = {data.get("name", "") for data in existing}
    for data in added:
        _name_set(data, used)
    # The first set defining a condition counts.
    return added + existing


def export_conditions(root, destination, recordings, *, overwrite=False):
    """Add condition sets to the settings mne-nodes stores with a dataset.

    Parameters
    ----------
    root, destination : Path
        The dataset to write to, and the one it is published to later.
    recordings : list of tuple
        As for ``create_condition_sets``, but with the BIDSPath of each recording
        instead of its file name.
    overwrite : bool
        Replace the condition sets existing recordings have already.

    Returns
    -------
    path : Path | None
        The settings relative to the dataset if it has any, also if unchanged.
    """
    target = profile_path(root)
    relative = target.relative_to(root)
    existing_path = destination / relative
    profile, error = read_profile(existing_path.parent)
    if error is not None:
        logger().warning(
            f"The conditions were not exported, since {existing_path} can't be read: "
            f"{error}"
        )
        return relative
    new = create_condition_sets(
        [(name, path.basename, *rest) for name, path, *rest in recordings]
    )
    old = profile.get("conditions", [])
    sets = _add_sets(old, new, [path for _, path, *_ in recordings], overwrite)
    if sets == old:
        return relative if existing_path.is_file() else None
    version = PROFILE_FORMAT_VERSION
    if existing_path.is_file():
        stored = json.loads(existing_path.read_text(encoding="utf-8"))
        version = stored.get("format_version", version)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {"format_version": version, **profile, "conditions": sets}, indent=4
        ),
        encoding="utf-8",
    )
    logger().info(
        "Exported condition sets: " + ", ".join(data["name"] for data in sets)
    )
    return relative
