"""Export original project data and selected native derivatives to BIDS."""

import json
import os
import re
import shutil
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import mne
from mne_bids import (
    BIDSPath,
    get_anonymization_daysback,
    make_dataset_description,
    write_anat,
    write_raw_bids,
)
from mne_nodes.backend.bids_mapping import (
    BIDSRecording,
    coordinate_acquisitions,
    infer_bids_sessions,
    recordings_from_pattern,
)
from mne_nodes.backend.bids_mapping import (
    convert_run_labels as _convert_run_labels,
)
from mne_nodes.backend.bids_mapping import (
    validate_bids_label as _validate_label,
)

from mne_pipeline_hd.pipeline.bids_conditions import export_conditions
from mne_pipeline_hd.pipeline.bids_derivatives import (
    export_derivatives,
    validate_derivatives,
)
from mne_pipeline_hd.pipeline.node_pipeline import create_pipeline
from mne_pipeline_hd.pipeline.node_plugin import (
    plugin_name,
    selected_nodes,
    write_plugin,
)
from mne_pipeline_hd.pipeline.pipeline_utils import logger, type_json_hook

# Exclude pipeline-generated source models and inverse solutions. From bem/, only the
# watershed and BEM surfaces can be included optionally.
FREESURFER_DIRECTORIES = ("mri", "surf", "label", "stats", "scripts")
BEM_SURFACES = ("brain", "inner_skull", "outer_skull", "outer_skin")

DATASET_DESCRIPTION_FIELDS = {
    "name": ("Dataset name", False),
    "authors": ("Authors", True),
    "data_license": ("License (e.g. CC0)", False),
    "acknowledgements": ("Acknowledgements", False),
    "how_to_acknowledge": ("How to acknowledge", False),
    "funding": ("Funding", True),
    "ethics_approvals": ("Ethics approvals", True),
    "references_and_links": ("References and links", True),
    "doi": ("Dataset DOI", False),
}


def validate_dataset_description(description):
    """Validate supported MNE-BIDS dataset-description keyword arguments."""
    unknown = set(description) - set(DATASET_DESCRIPTION_FIELDS)
    if unknown:
        raise ValueError(
            f"Unsupported dataset description fields: {', '.join(sorted(unknown))}"
        )
    for key, value in description.items():
        label, multiple = DATASET_DESCRIPTION_FIELDS[key]
        values = value if multiple and isinstance(value, list) else [value]
        if (
            (multiple and not isinstance(value, list))
            or not values
            or any(not isinstance(item, str) or not item.strip() for item in values)
        ):
            raise ValueError(
                f"{label} must be nonempty text"
                + (" entries in a list." if multiple else ".")
            )


def default_bids_mapping(project, *, shared_mris=()):
    """Suggest non-identifying labels, grouping recordings by assigned MRI."""
    subjects = {}
    recordings = []
    mri_subjects = {}
    for name in project.all_meeg:
        mri = project.meeg_to_fsmri.get(name)
        if mri == "None":
            mri = None
        key = ("mri", mri) if mri and mri not in shared_mris else ("recording", name)
        subject = subjects.setdefault(key, f"{len(subjects) + 1:03}")
        if mri:
            if mri in shared_mris:
                mri_subjects.setdefault(mri, f"template{len(mri_subjects) + 1}")
            else:
                mri_subjects[mri] = subject
        recordings.append(BIDSRecording(name, subject))
    for mri in project.all_fsmri:
        if mri not in mri_subjects:
            if mri in shared_mris:
                mri_subjects[mri] = f"template{len(mri_subjects) + 1}"
                continue
            subject = f"{len(subjects) + 1:03}"
            subjects[("mri", mri)] = subject
            mri_subjects[mri] = subject
    counts = Counter(recording.subject for recording in recordings)
    runs = Counter()
    for recording in recordings:
        if counts[recording.subject] > 1:
            runs[recording.subject] += 1
            recording.run = f"{runs[recording.subject]:02}"
    return recordings, mri_subjects


def bids_mapping_from_pattern(
    project,
    recordings,
    mri_subjects,
    pattern,
    *,
    session_infos=None,
    skipped_names=None,
    shared_mris=(),
):
    """Derive labels from complete recording names without changing the inputs.

    Accept Python regex named groups and the shorthand placeholders {subject},
    {session}, {task} and {run}. Entities absent from the pattern retain their
    current values. Unmatched recordings remain unchanged. Matching rows must be
    valid before they can be applied. Nonnumeric run labels are sorted within each
    subject/session/task group and assigned the lowest unused positive integers.
    """
    derived, unmatched, entities = recordings_from_pattern(recordings, pattern)
    if session_infos is not None:
        derived = infer_bids_sessions(derived, session_infos)
    if "run" in entities:
        matched_names = {recording.name for recording in derived}
        _convert_run_labels(
            derived
            + [
                replace(recording)
                for recording in recordings
                if recording.name not in matched_names
                and isinstance(recording.run, str)
                and re.fullmatch(r"[0-9]+", recording.run)
            ]
        )
    mri_subjects = dict(mri_subjects)
    if "subject" in entities:
        assigned_subjects = {}
        for recording in derived:
            mri = project.meeg_to_fsmri.get(recording.name)
            if mri not in (None, "None") and mri not in shared_mris:
                previous = assigned_subjects.setdefault(mri, recording.subject)
                if previous != recording.subject:
                    raise ValueError(
                        f"The filename pattern assigns different BIDS subject labels "
                        f"to recordings sharing participant MRI {mri}."
                    )
        mri_subjects.update(assigned_subjects)
    validate_bids_mapping(
        project,
        derived,
        mri_subjects,
        allow_missing_sessions=True,
        allow_subset=True,
        shared_mris=shared_mris,
    )
    if unmatched:
        logger().warning(f"Filename pattern skipped: {', '.join(unmatched)}")
    if skipped_names is not None:
        skipped_names.extend(unmatched)
    matched = {recording.name: recording for recording in derived}
    return [
        matched.get(recording.name, replace(recording)) for recording in recordings
    ], mri_subjects


def validate_bids_mapping(
    project,
    recordings,
    mri_subjects,
    *,
    allow_missing_sessions=False,
    allow_subset=False,
    shared_mris=(),
    added_mris=(),
):
    """Reject ambiguous or incomplete mappings before writing anything.

    ``added_mris`` are segmentations the functions need besides those of the project.
    """
    names = [recording.name for recording in recordings]
    if (
        len(names) != len(set(names))
        or not set(names) <= set(project.all_meeg)
        or (not allow_subset and set(names) != set(project.all_meeg))
    ):
        raise ValueError(
            "Provide exactly one BIDS mapping for every project recording."
        )
    if not recordings and not mri_subjects and (allow_subset or not project.all_erm):
        raise ValueError("The project contains no data to export.")
    assigned_mris = {
        project.meeg_to_fsmri[name]
        for name in project.all_meeg
        if project.meeg_to_fsmri.get(name) not in (None, "None")
    }
    available_mris = {*project.all_fsmri, *assigned_mris, *added_mris}
    if not set(shared_mris) <= available_mris:
        raise ValueError("Shared templates must be registered project MRIs.")
    if not set(mri_subjects) <= available_mris or (
        not allow_subset and set(mri_subjects) != available_mris
    ):
        raise ValueError("Provide a subject label for every FreeSurfer segmentation.")
    for mri, subject in mri_subjects.items():
        _validate_label(subject, f"Subject for MRI {mri}")
        if subject == "emptyroom":
            raise ValueError('The subject label "emptyroom" is reserved.')
    participant_labels = [
        subject for mri, subject in mri_subjects.items() if mri not in shared_mris
    ]
    if len(set(participant_labels)) != len(participant_labels):
        raise ValueError("Different FreeSurfer segmentations need different subjects.")
    template_labels = [
        label for mri, label in mri_subjects.items() if mri in shared_mris
    ]
    if len(set(template_labels)) != len(template_labels):
        raise ValueError("Shared templates need unique template labels.")
    paths = set()
    for recording in recordings:
        for label in ("subject", "session", "task", "run"):
            _validate_label(
                getattr(recording, label), label, optional=label in ("session", "run")
            )
        if recording.subject == "emptyroom":
            raise ValueError('The subject label "emptyroom" is reserved.')
        if recording.run and (not recording.run.isdigit() or int(recording.run) < 1):
            raise ValueError("Run must be a positive integer or empty.")
        key = (
            recording.subject,
            recording.session,
            recording.task,
            int(recording.run) if recording.run else None,
        )
        if key in paths and not (allow_missing_sessions and not recording.session):
            raise ValueError(
                "Recordings must have unique subject/session/task/run labels."
            )
        paths.add(key)
        mri = project.meeg_to_fsmri.get(recording.name)
        if (
            mri in mri_subjects
            and mri not in shared_mris
            and mri_subjects[mri] != recording.subject
        ):
            raise ValueError(
                f"Recording {recording.name} and its MRI need the same subject label."
            )


def _read_event_ids(project):
    path = Path(project.meeg_event_id_path)
    with path.open("r") as file:
        event_ids = json.load(file, object_hook=type_json_hook)
    if not isinstance(event_ids, dict):
        raise TypeError(
            f"Event-ID JSON must contain a recording-to-label mapping: {path}"
        )
    for name, labels in event_ids.items():
        if not isinstance(labels, dict) or any(
            not isinstance(label, str)
            or not label
            or not isinstance(code, int)
            or isinstance(code, bool)
            for label, code in labels.items()
        ):
            raise ValueError(f"Invalid event-ID mapping for recording {name} in {path}")
    logger().info(f"Read BIDS event-ID labels directly from {path}")
    return event_ids


def _event_metadata(event_ids, name, raw, events):
    # Unlike MEEG.event_id, use all labels, not only trials selected for epochs.
    event_id = dict(event_ids.get(name, {}))
    used_codes = set(event_id.values())
    if events is not None:
        for code in sorted(set(events[:, 2]) - used_codes):
            label = f"event/{code}"
            while label in event_id:
                label += "/unlabeled"
            event_id[label] = int(code)
    next_code = max(event_id.values(), default=0) + 1
    for description in raw.annotations.description:
        if description not in event_id:
            event_id[description] = next_code
            next_code += 1
    return event_id or None


def _description(root, name, derivative=False, metadata=None):
    metadata = dict(metadata or {})
    name = metadata.pop("name", name)
    make_dataset_description(
        path=root,
        name=name,
        dataset_type="derivative" if derivative else "raw",
        generated_by=[{"Name": root.name}] if derivative else None,
        **metadata,
    )


def _derivatives_description(trans_root, destination, name):
    """Describe the derivatives folder of MNE-Nodes, keeping its own description."""
    trans_root.mkdir(parents=True)
    path = trans_root / "dataset_description.json"
    existing = destination / "derivatives" / trans_root.name / path.name
    if existing.is_file():
        shutil.copy2(existing, path)
        return
    _description(trans_root, name, derivative=True)
    description = json.loads(path.read_text(encoding="utf-8"))
    description["GeneratedBy"] = [{"Name": "mne-pipeline-hd"}]
    # MNE-Nodes refers to the raw dataset by this name and keeps this description.
    description["DatasetLinks"] = {"raw": "../.."}
    path.write_text(json.dumps(description, indent=4) + "\n", encoding="utf-8")


def _check_destination(destination):
    """Accept only new, empty or existing BIDS directories."""
    if not destination.exists():
        return
    if not destination.is_dir() or (
        any(destination.iterdir())
        and not (destination / "dataset_description.json").is_file()
    ):
        raise FileExistsError(
            "The BIDS destination must be a new or empty directory or an existing "
            "BIDS dataset containing a dataset_description.json."
        )


def _relative_files(root):
    """List all files below root without following linked directories."""
    return [
        (Path(directory) / name).relative_to(root)
        for directory, _, names in os.walk(root)
        for name in names
    ]


def _table_key(path):
    """Return the key column of tables shared by several recordings."""
    if path == Path("participants.tsv"):
        return "participant_id"
    if path.name.endswith("_scans.tsv"):
        return "filename"
    return None


def _read_table(path, key):
    header, *lines = path.read_text(encoding="utf-8-sig").rstrip("\n").split("\n")
    columns = header.split("\t")
    if key not in columns:
        raise ValueError(f"Column {key} is missing in {path}")
    rows = [dict(zip(columns, line.split("\t"))) for line in lines if line.strip()]
    return columns, {row[key]: row for row in rows if key in row}


def _exported_files(destination, path, raw, has_events):
    """Find a recording which is completely exported to the destination already.

    Returns its BIDS path and its relative files, including those shared with other
    recordings of the session, or None if any file or table row is missing.
    """
    stem = path.basename
    session = f"sub-{path.subject}" + (f"_ses-{path.session}" if path.session else "")
    folder = Path(*session.split("_"))
    scans = folder / f"{session}_scans.tsv"
    participants = Path("participants.tsv")
    if not all((destination / table).is_file() for table in (scans, participants)):
        return None
    acquisition = f"_acq-{path.acquisition}" if path.acquisition else ""
    for datatype, extensions in (
        ("meg", (".fif",)),
        ("eeg", (".vhdr", ".vmrk", ".eeg")),
        ("ieeg", (".vhdr", ".vmrk", ".eeg")),
    ):
        directory = destination / folder / datatype
        if not directory.is_dir():
            continue
        names = {file.name for file in directory.iterdir()}
        data = [f"{stem}_{datatype}{extension}" for extension in extensions]
        if f"{stem}_split-01_meg.fif" in names:
            data = [f"{stem}_split-01_meg.fif"]
        required = {*data, f"{stem}_{datatype}.json", f"{stem}_channels.tsv"}
        if has_events:
            required.add(f"{stem}_events.tsv")
        shared = {
            name
            for name in names
            if re.fullmatch(
                rf"{session}{acquisition}(_space-[A-Za-z0-9]+)?"
                r"_(coordsystem|electrodes)\.(json|tsv)",
                name,
            )
        }
        needs_coordinates = path.subject != "emptyroom" and (
            datatype == "meg" or raw.info["dig"]
        )
        if (
            not required <= names
            or (needs_coordinates and not shared)
            or f"{datatype}/{data[0]}"
            not in _read_table(destination / scans, "filename")[1]
            or f"sub-{path.subject}"
            not in _read_table(destination / participants, "participant_id")[1]
        ):
            continue
        own = {
            name
            for name in names
            if re.fullmatch(
                rf"{stem}(_split-\d+)?_({datatype}|channels|events)\.\w+", name
            )
        }
        files = {folder / datatype / name for name in own | shared}
        files |= {scans, participants}
        # Files which are written with every recording
        files |= {
            file.relative_to(destination)
            for pattern in ("README*", "participants.json")
            for file in destination.glob(pattern)
        }
        return (
            path.copy().update(
                datatype=datatype, suffix=datatype, extension=extensions[0]
            ),
            files,
        )
    return None


def _first_split(path, root):
    """Return the path of a recording, or of its first file if it was split."""
    first = path.copy().update(root=root, split="01", check=False)
    return first if first.fpath.is_file() else path


def _merge_table(
    existing, new, key, *, overwrite, delete_other_files, kept_rows=frozenset()
):
    """Merge existing rows into the new table, so that no kept data gets unlisted."""
    old_columns, old_rows = _read_table(existing, key)
    new_columns, new_rows = _read_table(new, key)
    columns = list(dict.fromkeys(old_columns + new_columns))
    names = [
        name
        for name in old_rows
        if name in new_rows or name in kept_rows or not delete_other_files
    ]
    names += [name for name in new_rows if name not in old_rows]
    lines = ["\t".join(columns)]
    for name in names:
        old, updated = old_rows.get(name, {}), new_rows.get(name, {})
        row = {**old, **updated} if overwrite else {**updated, **old}
        lines.append("\t".join(row.get(column, "n/a") for column in columns))
    new.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _publish(
    root,
    destination,
    *,
    overwrite,
    delete_other_files,
    kept_files=frozenset(),
    merged_files=frozenset(),
):
    """Move the complete export from root to a new or existing destination.

    ``kept_files`` are part of the export, but were not written to root since they
    already exist in the destination. ``merged_files`` contain the data of the existing
    files already, so they always replace them.
    """
    # Recheck at publication time, the export may have taken a long time.
    _check_destination(destination)
    if not destination.exists() or not any(destination.iterdir()):
        if destination.exists():
            destination.rmdir()
        root.replace(destination)
        return
    for path in kept_files:
        # Merge tables without new rows too, they may list deleted recordings.
        if _table_key(path) is not None and not (root / path).exists():
            header = (destination / path).read_text(encoding="utf-8-sig").split("\n")[0]
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(f"{header}\n", encoding="utf-8", newline="\n")
    files = _relative_files(root)
    # Merge before touching the destination, so that invalid tables change nothing.
    merged = set(merged_files)
    for path in files:
        key = _table_key(path)
        if key is not None and (destination / path).is_file():
            _merge_table(
                destination / path,
                root / path,
                key,
                overwrite=overwrite,
                delete_other_files=delete_other_files,
                # Rows are named after a subject folder or relative file.
                kept_rows={kept.parts[0] for kept in kept_files}
                | {
                    kept.relative_to(path.parent).as_posix()
                    for kept in kept_files
                    if kept.is_relative_to(path.parent)
                },
            )
            merged.add(path)
    if delete_other_files:
        # Delete before writing: names may differ only in case on some file systems.
        written = {os.path.normcase(path) for path in (*files, *kept_files)}
        for path in _relative_files(destination):
            # Keep hidden top-level entries like .git, .datalad or .bidsignore
            if path.parts[0].startswith(".") or os.path.normcase(path) in written:
                continue
            (destination / path).unlink()
            logger().info(f"Deleted file not included in BIDS export: {path}")
            for parent in (destination / path).parents:
                if parent == destination or any(parent.iterdir()):
                    break
                parent.rmdir()
    for path in files:
        target = destination / path
        # lexists also protects unavailable git-annex links
        if os.path.lexists(target) and not overwrite and path not in merged:
            logger().info(f"Kept existing file: {path}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        (root / path).replace(target)


def _copy_watershed(source, target):
    """Copy watershed and BEM surfaces, renaming their FreeSurfer subject prefix."""
    watershed = source / "bem" / "watershed"
    for name in BEM_SURFACES:
        # bem/*.surf may be missing or a link from WSL, which Windows can't read.
        # os.path.isfile is False for these links, while Path.is_file may raise.
        for surface in (
            source / "bem" / f"{name}.surf",
            watershed / f"{source.name}_{name}_surface",
        ):
            if os.path.isfile(surface):
                (target / "bem").mkdir(exist_ok=True)
                shutil.copy2(surface, target / "bem" / f"{name}.surf")
                break
    if not watershed.is_dir():
        logger().warning(f"No watershed BEM found for {source.name}, skipping.")
        return
    copied = target / "bem" / "watershed"
    shutil.copytree(watershed, copied)
    prefix = f"{source.name}_"
    for path in list(copied.iterdir()):
        if path.name.startswith(prefix):
            path.rename(
                path.with_name(f"{target.name}_{path.name.removeprefix(prefix)}")
            )


def export_project_bids(
    project,
    destination,
    recordings=None,
    mri_subjects=None,
    *,
    anonymize=False,
    worker_signals=None,
    dataset_description=None,
    selected_only=False,
    shared_mris=(),
    overwrite=False,
    delete_other_files=False,
    copy_watershed=False,
    derivatives=None,
    export_functions=False,
):
    """Copy a complete project into a new, empty or existing BIDS directory.

    Events come from the active parameter preset. FreeSurfer reconstruction
    directories and existing head/MRI transforms are included as derivatives.
    The selected event IDs of the recordings become condition sets of mne-nodes.
    ``derivatives`` adds saved results of this preset for mne-nodes. It maps data types
    to the name of the node which computes them in mne-nodes, see
    ``bids_derivatives.DERIVATIVES`` and ``bids_derivatives.default_node``.
    ``export_functions`` adds the selected functions as a plugin for mne-nodes with a
    pipeline, in which the results in ``derivatives`` count as computed already. For
    this, use the nodes from ``node_plugin.result_nodes``. Functions computing a BEM
    turn on ``copy_watershed``.
    Anonymization applies to electrophysiology metadata, not MRI/FreeSurfer files.
    The destination is changed only after the entire export has been prepared.

    In an existing BIDS dataset, files which are also part of this export are kept
    unless ``overwrite`` is True, and the data of recordings which are completely
    exported already is not copied again. Files which are not part of this export are kept
    unless ``delete_other_files`` is True. Rows of participants.tsv and scans.tsv are
    merged accordingly. ``copy_watershed`` adds ``bem/watershed`` and the
    BEM surfaces, e.g. ``bem/inner_skull.surf``, to the FreeSurfer derivatives where
    available.
    """
    if worker_signals is not None:
        worker_signals.pgbar_text.emit("Validating BIDS export...")
    shared_mris = frozenset(shared_mris)
    defaults, default_mris = default_bids_mapping(project, shared_mris=shared_mris)
    derivatives = dict(derivatives or {})
    validate_derivatives(derivatives)
    dataset_description = dict(dataset_description or {})
    validate_dataset_description(dataset_description)
    recordings = defaults if recordings is None else list(recordings)
    mri_subjects = default_mris if mri_subjects is None else dict(mri_subjects)
    validate_bids_mapping(
        project,
        recordings,
        mri_subjects,
        allow_missing_sessions=True,
        allow_subset=selected_only,
        shared_mris=shared_mris,
    )
    functions, added_mris = [], []
    if export_functions:
        functions, skipped_functions = selected_nodes(
            project, [recording.name for recording in recordings]
        )
        for name, reason in skipped_functions.items():
            logger().warning(f"{name} is not exported as a node: {reason}.")
        for function in functions:
            if function.reason is not None:
                logger().warning(
                    f"The node of {function.name} returns the saved results, because "
                    f"{function.reason}."
                )
        # Nodes computing a BEM need its surfaces.
        copy_watershed = copy_watershed or any(
            "bem_solution" in function.outputs and function.reason is None
            for function in functions
        )
        if not functions:
            raise ValueError("None of the selected functions can be exported as nodes.")
        # Morphing needs the surfaces of the segmentation it morphs to.
        for mri in {mri for function in functions for mri in function.segmentations}:
            if mri not in mri_subjects:
                shared_mris |= {mri}
                added_mris.append(mri)
                numbers = (f"template{n}" for n in range(1, len(mri_subjects) + 2))
                mri_subjects[mri] = next(
                    label for label in numbers if label not in mri_subjects.values()
                )
    event_ids = _read_event_ids(project) if recordings else {}
    destination = Path(destination).expanduser().resolve()
    for source in (project.project_path, project.ct.subjects_dir):
        if Path(source).resolve() in (destination, *destination.parents):
            raise ValueError(
                "Export outside the project and FreeSurfer source folders."
            )
        # Source files could otherwise be overwritten or deleted.
        if destination in Path(source).resolve().parents:
            raise ValueError(
                "The BIDS destination must not contain the project or FreeSurfer "
                "source folders."
            )
    _check_destination(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Excluding only MRIs keeps unassigned empty-room recordings.
    all_recordings = {r.name for r in recordings} == set(project.all_meeg)
    empty_names = list(
        dict.fromkeys(
            (list(project.all_erm) if all_recordings else [])
            + [
                project.meeg_to_erm[name]
                for name in [recording.name for recording in recordings]
                if project.meeg_to_erm.get(name) not in (None, "None")
            ]
        )
    )
    raw_names = list(dict.fromkeys([r.name for r in recordings] + empty_names))
    trans_paths = {
        r.name: Path(project.data_path)
        / r.name
        / f"{project.meeg_to_fsmri.get(r.name)}-trans.fif"
        for r in recordings
    }
    trans_paths = {name: path for name, path in trans_paths.items() if path.is_file()}
    total = (
        len(raw_names)
        + 1
        + len(empty_names)
        + len(recordings)
        + len(mri_subjects)
        + len(trans_paths)
        + len(recordings) * len(derivatives)
        + len(recordings)
        * sum(len(f.outputs) for f in functions if f.reason is not None)
        + 1
    )
    completed = 0

    def progress(text, *, advance=False):
        nonlocal completed
        if advance:
            completed += 1
        if worker_signals is not None:
            worker_signals.pgbar_text.emit(text)
            worker_signals.pgbar_n.emit(completed)

    if worker_signals is not None:
        worker_signals.pgbar_max.emit(total)
    with ExitStack() as stack:
        raws = {}
        for name in raw_names:
            progress(f"Reading recording metadata: {name}")
            path = Path(project.data_path) / name / f"{name}-raw.fif"
            raw = mne.io.read_raw_fif(path, preload=False)
            stack.callback(raw.close)
            bads = project.meeg_bad_channels.get(name, raw.info["bads"])
            raw.info["bads"] = [ch for ch in raw.ch_names if ch in bads]
            raws[name] = raw
            progress(f"Read metadata: {name}", advance=True)
        progress("Inferring sessions and preparing coordinate metadata...")
        recordings = infer_bids_sessions(
            recordings, {name: raw.info for name, raw in raws.items()}
        )
        validate_bids_mapping(
            project,
            recordings,
            mri_subjects,
            allow_subset=selected_only,
            shared_mris=shared_mris,
            added_mris=added_mris,
        )
        for name in empty_names:
            if "meg" not in raws[name] or raws[name].info["meas_date"] is None:
                raise ValueError(
                    f"Empty-room {name} needs MEG data and a measurement date."
                )
        for recording in recordings:
            erm = project.meeg_to_erm.get(recording.name)
            if erm not in (None, "None") and "meg" not in raws[recording.name]:
                raise ValueError(
                    f"Only MEG recordings can have empty-room data: {recording.name}"
                )
        anonymization = None
        if anonymize:
            dated = [raw for raw in raws.values() if raw.info["meas_date"] is not None]
            daysback = get_anonymization_daysback(dated)[0] if dated else 0
            anonymization = {
                "daysback": daysback,
                "keep_his": False,
                "keep_source": False,
            }
            logger().warning(
                "Only electrophysiology metadata is anonymized. MRI and native "
                "FreeSurfer files may contain identifying information and are not defaced."
            )
        acquisitions = coordinate_acquisitions(
            [(r.name, r.subject, r.session) for r in recordings]
            + [
                (name, "emptyroom", raws[name].info["meas_date"].strftime("%Y%m%d"))
                for name in empty_names
            ],
            {name: raw.info for name, raw in raws.items()},
        )
        progress("Export metadata prepared.", advance=True)
        with TemporaryDirectory(prefix=".bids-export-", dir=destination.parent) as temp:
            root = Path(temp) / "dataset"
            root.mkdir()
            _description(
                root,
                "Exported dataset" if anonymize else project.name,
                metadata=dataset_description,
            )
            recording_paths, recording_events, skipped = {}, {}, {}
            with_events = set()
            for recording in recordings:
                path = BIDSPath(
                    root=root,
                    subject=recording.subject,
                    session=recording.session or None,
                    task=recording.task,
                    run=recording.run or None,
                    acquisition=acquisitions.get(recording.name),
                )
                events_path = (
                    Path(project.data_path)
                    / recording.name
                    / f"{recording.name}_{project.p_preset}-eve.fif"
                )
                events = mne.read_events(events_path) if events_path.is_file() else None
                recording_paths[recording.name] = path
                recording_events[recording.name] = events
                raw = raws[recording.name]
                has_events = bool(
                    len(raw.annotations) or (events is not None and len(events))
                )
                if has_events:
                    with_events.add(recording.name)
                if not overwrite:
                    exported = _exported_files(destination, path, raw, has_events)
                    if exported is not None:
                        skipped[recording.name] = exported
            # New recordings refer to their empty-room recording in root.
            needed_empty = {
                project.meeg_to_erm.get(recording.name)
                for recording in recordings
                if recording.name not in skipped
            }
            empty_paths = {}
            runs = Counter()
            for name in empty_names:
                progress(f"Exporting empty-room recording: {name}")
                session = raws[name].info["meas_date"].strftime("%Y%m%d")
                runs[session] += 1
                path = BIDSPath(
                    root=root,
                    subject="emptyroom",
                    session=session,
                    task="noise",
                    run=f"{runs[session]:02}",
                    datatype="meg",
                    acquisition=acquisitions.get(name),
                )
                if not overwrite and name not in needed_empty:
                    date = raws[name].info["meas_date"]
                    if anonymization is not None:
                        date -= timedelta(anonymization["daysback"])
                    exported = _exported_files(
                        destination,
                        path.copy().update(session=date.strftime("%Y%m%d")),
                        raws[name],
                        has_events=False,
                    )
                    if exported is not None:
                        skipped[name] = exported
                        logger().info(f"Kept existing recording: {name}")
                        progress(f"Kept existing recording: {name}", advance=True)
                        continue
                empty_paths[name] = write_raw_bids(
                    raws[name],
                    path,
                    anonymize=anonymization,
                )
                progress(f"Exported empty-room recording: {name}", advance=True)
            transforms, exported_paths = [], {}
            for recording in recordings:
                if recording.name in skipped:
                    exported_paths[recording.name] = skipped[recording.name][0]
                    if recording.name in trans_paths:
                        transforms.append(
                            (skipped[recording.name][0], trans_paths[recording.name])
                        )
                    logger().info(f"Kept existing recording: {recording.name}")
                    progress(f"Kept existing recording: {recording.name}", advance=True)
                    continue
                progress(f"Exporting recording: {recording.name}")
                logger().info(f"Exporting BIDS recording {recording.name}")
                path = recording_paths[recording.name]
                events = recording_events[recording.name]
                raw = raws[recording.name]
                raw_path = write_raw_bids(
                    raw,
                    path,
                    events=events,
                    event_id=_event_metadata(event_ids, recording.name, raw, events),
                    empty_room=empty_paths.get(project.meeg_to_erm.get(recording.name)),
                    anonymize=anonymization,
                )
                exported_paths[recording.name] = raw_path
                if recording.name in trans_paths:
                    transforms.append((raw_path, trans_paths[recording.name]))
                progress(f"Exported recording: {recording.name}", advance=True)
            fs_root = root / "derivatives" / "freesurfer"
            for mri, subject in mri_subjects.items():
                progress(f"Copying FreeSurfer reconstruction and T1 image: {mri}")
                source = Path(project.ct.subjects_dir) / mri
                if not source.is_dir():
                    raise FileNotFoundError(
                        f"FreeSurfer segmentation not found: {source}"
                    )
                target = fs_root / (
                    f"tpl-{subject}" if mri in shared_mris else f"sub-{subject}"
                )
                for directory in FREESURFER_DIRECTORIES:
                    if (source / directory).is_dir():
                        progress(f"Copying FreeSurfer {mri}: {directory}")
                        shutil.copytree(source / directory, target / directory)
                if not target.exists():
                    raise ValueError(
                        f"No FreeSurfer reconstruction files found in {source}"
                    )
                if copy_watershed:
                    progress(f"Copying watershed BEM: {mri}")
                    _copy_watershed(source, target)
                t1 = source / "mri" / "T1.mgz"
                if t1.is_file() and mri not in shared_mris:
                    session = next(
                        (
                            recording.session
                            for recording in recordings
                            if recording.subject == subject
                            and project.meeg_to_fsmri.get(recording.name) == mri
                            and recording.session
                        ),
                        None,
                    )
                    write_anat(
                        t1,
                        BIDSPath(
                            root=root, subject=subject, session=session, suffix="T1w"
                        ),
                    )
                progress(f"Exported FreeSurfer reconstruction: {mri}", advance=True)
            if mri_subjects:
                _description(
                    fs_root, "Native FreeSurfer reconstructions", derivative=True
                )
            # The default derivatives folder of MNE-Nodes
            trans_root = root / "derivatives" / "mne-nodes"
            kept_files = set().union(*(files for _, files in skipped.values()))
            progress("Exporting conditions...")
            profile = export_conditions(
                root,
                destination,
                [
                    (
                        name,
                        _first_split(path, destination if name in skipped else root),
                        project.sel_event_id.get(name) or {},
                        event_ids.get(name, {}),
                        name in with_events,
                    )
                    for name, path in exported_paths.items()
                ],
                overwrite=overwrite,
            )
            if profile is not None:
                kept_files.add(profile)
            if transforms or derivatives:
                _derivatives_description(
                    trans_root,
                    destination,
                    (
                        "Results of mne-pipeline-hd"
                        if derivatives
                        else "Head-MRI transforms"
                    ),
                )
            if derivatives or functions:
                mri_folders = {
                    project.meeg_to_fsmri.get(r.name): f"sub-{r.subject}"
                    for r in recordings
                    if project.meeg_to_fsmri.get(r.name) not in shared_mris
                }
                mri_folders |= {
                    mri: f"tpl-{label}" if mri in shared_mris else f"sub-{label}"
                    for mri, label in mri_subjects.items()
                }
            if derivatives:
                kept = export_derivatives(
                    project,
                    trans_root,
                    destination / "derivatives" / "mne-nodes",
                    exported_paths,
                    derivatives,
                    mri_folders,
                    daysback=anonymization["daysback"] if anonymization else None,
                    overwrite=overwrite,
                    progress=progress,
                )
                kept_files |= {Path("derivatives", "mne-nodes", file) for file in kept}
            if transforms:
                # The path used by mne_nodes.backend.coregistration.trans_path
                for path, source in transforms:
                    progress(f"Copying head-MRI transform: {path.basename}")
                    target = (
                        path.copy()
                        .update(
                            root=trans_root,
                            suffix="trans",
                            extension=".fif",
                            split=None,
                            check=False,
                        )
                        .fpath
                    )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    progress(f"Copied transform: {path.basename}", advance=True)
            written = set()
            if functions:
                progress("Exporting the selected functions...")
                code = Path("code", "mne-nodes")
                first = plugin = plugin_name("export" if anonymize else project.name)
                number = 1
                while not overwrite and any(
                    (destination / code / name).exists()
                    for name in (plugin, f"{plugin}.json")
                ):
                    number += 1
                    plugin = f"{first}_{number}"
                write_plugin(
                    project,
                    functions,
                    root / code / plugin,
                    exported_paths,
                    mri_folders,
                    event_ids,
                    {name: raw.orig_format for name, raw in raws.items()},
                    None if anonymize else project.name,
                    daysback=anonymization["daysback"] if anonymization else None,
                    progress=progress,
                )
                written = {
                    destination / "derivatives" / "mne-nodes" / path
                    for path in _relative_files(trans_root)
                }
            progress("Finalizing BIDS dataset...")
            _publish(
                root,
                destination,
                overwrite=overwrite,
                delete_other_files=delete_other_files,
                kept_files=kept_files,
                merged_files={profile},
            )
    if functions:
        progress("Creating the pipeline of mne-nodes...")
        folder = destination / code / plugin
        result = create_pipeline(
            destination,
            folder / f"{plugin}_config.json",
            folder.with_suffix(".json"),
            functions,
            [_first_split(path, destination) for path in exported_paths.values()],
            written,
            {
                group: [
                    _first_split(exported_paths[name], destination)
                    for name in project.all_groups.get(group, [])
                    if name in exported_paths
                ]
                for group in project.sel_groups
            },
        )
        logger().info(
            f"Pipeline for mne-nodes: {folder.with_suffix('.json')}, its plugin: "
            f"{folder}. {result['current']} exported results count as computed."
        )
        if result["other"]:
            logger().warning(
                "mne-nodes would compute these results again: "
                + ", ".join(result["other"])
            )
    progress("BIDS export complete.", advance=True)
    logger().info(f"BIDS export complete: {destination}")
    return destination
