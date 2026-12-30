"""Export saved results of the pipeline as derivatives which mne-nodes can load.

mne-nodes finds a saved result by the node which computed it. Its files are named
after the recording with the label of this node, e.g. ``desc-makeEpochs_epo.fif``
for the node ``make_epochs``. Results per condition have one file for each condition
and are listed in the JSON file of the result.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import mne
import numpy as np
from mne.minimum_norm import (
    InverseOperator,
    read_inverse_operator,
    write_inverse_operator,
)
from mne.time_frequency import read_spectrum, read_tfrs, write_tfrs
from mne_nodes.backend.bids_mapping import bids_label

from mne_pipeline_hd.pipeline.loading import FSMRI, MEEG
from mne_pipeline_hd.pipeline.pipeline_utils import logger


def _read_ica(path, meeg):
    ica = mne.preprocessing.read_ica(path)
    # The excluded components are stored in the project, see MEEG.load_ica
    ica.exclude = list(meeg.pr.meeg_ica_exclude.get(meeg.name, ica.exclude))
    return ica


def _read_evokeds(path, _meeg):
    return {
        evoked.comment: evoked
        for evoked in mne.read_evokeds(path, proj=False, verbose="WARNING")
    }


def _read_tfrs(path, meeg):
    tfrs = read_tfrs(path)
    tfrs = tfrs if isinstance(tfrs, list) else [tfrs]
    names = [getattr(tfr, "comment", None) for tfr in tfrs]
    if None in names or len(set(names)) < len(names):
        # They are saved in the order of the selected trials.
        names = list(meeg.sel_trials)
    return dict(zip(names, tfrs, strict=True))


def _read_stcs(paths, _meeg):
    return {
        trial: mne.read_source_estimate(path.removesuffix("-lh.stc"))
        for trial, path in paths.items()
    }


def _read_ltcs(paths, _meeg):
    return {
        trial: {label: np.load(path) for label, path in labels.items()}
        for trial, labels in paths.items()
    }


def _write_raw(path, raw):
    raw.save(path, fmt=raw.orig_format)
    raw.close()


@dataclass(frozen=True)
class Derivative:
    """How a data type of the pipeline is saved for mne-nodes."""

    name: str
    # The node of mne-nodes computing this data, with ``:output`` if it has several
    node: str
    suffix: str
    extension: str
    read: Callable
    write: Callable
    # Whether it belongs to the FreeSurfer segmentation of a recording
    from_mri: bool = False
    # Whether only nodes of an exported plugin can load it
    plugin_only: bool = False


def _raw(name, node):
    return Derivative(
        name,
        node,
        "raw",
        ".fif",
        # Without preload, large recordings are copied in parts.
        lambda path, _: mne.io.read_raw_fif(path, preload=False),
        _write_raw,
    )


def _epochs(name, node):
    return Derivative(
        name,
        node,
        "epo",
        ".fif",
        # mne-nodes should decide itself whether to apply projections.
        # Without preload, MNE-Python would apply active ones again nevertheless.
        lambda path, _: mne.read_epochs(path, proj=False, preload=True),
        lambda path, epochs: epochs.save(path),
    )


def _spectrum(name, node):
    return Derivative(
        name,
        node,
        "spectrum",
        ".h5",
        lambda path, _: read_spectrum(path),
        lambda path, spectrum: spectrum.save(path),
    )


def _tfr(name, node):
    return Derivative(name, node, "tfr", ".h5", _read_tfrs, write_tfrs)


def _stcs(name, node):
    return Derivative(
        name,
        node,
        "stc",
        ".h5",
        _read_stcs,
        lambda path, stc: stc.save(path, ftype="h5"),
    )


def _src(name, node):
    return Derivative(
        name,
        node,
        "src",
        ".fif",
        lambda path, _: mne.read_source_spaces(path),
        lambda path, src: src.save(path),
        from_mri=True,
    )


# Data types of MEEG.io_dict and FSMRI.io_dict with their nodes from the plugins
# simple-functions and mne-functions. Only data which mne-nodes can load is listed.
DERIVATIVES = {
    "raw_filtered": _raw("Filtered raw", "filter_raw"),
    "erm_filtered": _raw("Filtered empty-room", "filter_raw-1"),
    "events": Derivative(
        "Events",
        "get_events",
        "eve",
        ".fif",
        lambda path, _: mne.read_events(path),
        mne.write_events,
    ),
    "epochs": _epochs("Epochs", "make_epochs"),
    "epochs_eog": _epochs("EOG epochs", "create_eog_epochs"),
    "epochs_ecg": _epochs("ECG epochs", "create_ecg_epochs"),
    "ica": Derivative(
        "ICA",
        "ICA.fit",
        "ica",
        ".fif",
        _read_ica,
        lambda path, ica: ica.save(path),
    ),
    "evoked": Derivative(
        "Evokeds",
        "compute_evoked",
        "ave",
        ".fif",
        _read_evokeds,
        mne.write_evokeds,
    ),
    "psd_raw": _spectrum("Power spectrum (raw)", "Raw.compute_psd"),
    "psd_epochs": _spectrum("Power spectrum (epochs)", "Epochs.compute_psd"),
    "tf_power_epochs": _tfr("Time-frequency power (epochs)", "Epochs.compute_tfr"),
    "tf_power_average": _tfr("Time-frequency power", "tfr_{method}:power"),
    "tf_itc_average": _tfr("Inter-trial coherence", "tfr_{method}:itc"),
    "noise_cov": Derivative(
        "Noise covariance",
        "make_noise_covariance_{mode}",
        "cov",
        ".fif",
        lambda path, _: mne.read_cov(path),
        mne.write_cov,
    ),
    "src": _src("Source space", "setup_source_space"),
    "volume_src": _src("Volume source space", "setup_volume_source_space"),
    "bem_solution": Derivative(
        "BEM solution",
        "make_bem_solution",
        "bem",
        ".h5",
        lambda path, _: mne.read_bem_solution(path),
        mne.write_bem_solution,
        from_mri=True,
    ),
    "forward": Derivative(
        "Forward solution",
        "get_forward_solution",
        "fwd",
        ".fif",
        lambda path, _: mne.read_forward_solution(path, verbose="WARNING"),
        mne.write_forward_solution,
    ),
    "inverse": Derivative(
        "Inverse operator",
        "get_inverse_operator",
        "inv",
        ".fif",
        lambda path, _: read_inverse_operator(path, verbose="WARNING"),
        write_inverse_operator,
    ),
    "stcs": _stcs("Source estimates", "make_source_estimate"),
    "morph": Derivative(
        "Source morph",
        "compute_source_morph",
        "morph",
        ".h5",
        lambda path, _: mne.read_source_morph(path),
        lambda path, morph: morph.save(path),
    ),
    "stcs_morphed": _stcs("Morphed source estimates", "SourceMorph.apply"),
    # A dict of arrays with the data and times of each label
    "ltc": Derivative(
        "Label time courses",
        "label_time_course",
        "ltc",
        ".npz",
        _read_ltcs,
        lambda path, ltc: np.savez(path, **ltc),
        plugin_only=True,
    ),
}


class _SavedFSMRI(FSMRI):
    """Paths of a segmentation, without downloading fsaverage if it is missing."""

    def init_fsaverage(self):
        pass


def _load_meeg(project, name):
    """Return the MEEG object of a recording, or None if it has no folder."""
    if not (Path(project.data_path) / name).is_dir():
        return None
    mri = project.meeg_to_fsmri.get(name)
    if mri in (None, "None"):
        return MEEG(name, project.ct)
    # MEEG would create a FSMRI otherwise, which may download fsaverage.
    meeg = MEEG(name, project.ct, fsmri=SimpleNamespace(name=mri))
    meeg.fsmri = _SavedFSMRI(mri, project.ct)
    return meeg


def _saved_path(meeg, key, listings):
    """Return the saved file of a data type, or a dict of files per trial.

    ``listings`` caches the names in each folder, since checking single files is slow
    on network drives.
    """
    source = meeg.fsmri if DERIVATIVES[key].from_mri else meeg
    if key not in getattr(source, "io_dict", {}):
        return None

    def find(path):
        if path is None:
            return None
        if isinstance(path, dict):
            files = {name: find(file) for name, file in path.items()}
            return files if files and all(files.values()) else None
        folder, name = os.path.split(path)
        if folder not in listings:
            listings[folder] = (
                set(os.listdir(folder)) if os.path.isdir(folder) else set()
            )
        # Source estimates are saved per hemisphere.
        return next(
            (
                os.path.join(folder, file)
                for file in (name, f"{name}-lh.stc")
                if file in listings[folder]
            ),
            None,
        )

    path = source.io_dict[key]["path"]
    old_path = source.deprecated_paths.get(key)
    if isinstance(path, dict):
        old_path = old_path or {}
        found = {
            trial: find(file) or find(old_path.get(trial))
            for trial, file in path.items()
        }
        return {trial: file for trial, file in found.items() if file} or None
    return find(path) or find(old_path)


def available_derivatives(project):
    """Return the number of recordings with saved results for each data type.

    Only results of the active parameter preset are included.
    """
    counts = dict.fromkeys(DERIVATIVES, 0)
    listings = {}
    for name in project.all_meeg:
        meeg = _load_meeg(project, name)
        if meeg is not None:
            for key, derivative in DERIVATIVES.items():
                if derivative.plugin_only:
                    continue
                counts[key] += _saved_path(meeg, key, listings) is not None
    return {key: count for key, count in counts.items() if count}


def default_node(project, key):
    """Suggest the node of mne-nodes which computes a data type."""
    parameters = project.parameters[project.p_preset]
    has_erm = any(erm not in (None, "None") for erm in project.meeg_to_erm.values())
    epochs = parameters.get("noise_cov_mode") == "epochs" or not has_erm
    node = DERIVATIVES[key].node.format(
        method=parameters.get("tfr_method"), mode="epochs" if epochs else "raw"
    )
    # This function only returns the power, so its label has no output name.
    return "tfr_stockwell" if node == "tfr_stockwell:power" else node


def _node_label(node):
    """Return the label of the files of a node, see CodeGenerator.output_label."""
    name, _, output = node.partition(":")
    label = bids_label(name)
    if output:
        output = bids_label(output)
        label += output[:1].upper() + output[1:]
    return label


def validate_derivatives(derivatives):
    """Check the nodes given for each data type before writing anything."""
    unknown = set(derivatives) - set(DERIVATIVES)
    if unknown:
        raise ValueError(f"Unknown derivatives: {', '.join(sorted(unknown))}")
    files = {}
    for key, node in derivatives.items():
        derivative = DERIVATIVES[key]
        label = _node_label(node)
        if not any(char.isalnum() for char in node) or not label.isascii():
            raise ValueError(f"Enter the name of a node for {derivative.name}.")
        # Some file systems ignore case.
        other = files.setdefault((label.lower(), derivative.suffix), derivative.name)
        if other != derivative.name:
            raise ValueError(
                f"{other} and {derivative.name} need different nodes, since they "
                "would be saved to the same file."
            )


def _set_subject(data, subject):
    """Replace the name of the FreeSurfer subject, which is renamed by the export."""
    if isinstance(data, mne.SourceSpaces):
        for space in data:
            space["subject_his_id"] = subject
    elif isinstance(data, (mne.Forward, InverseOperator)):
        _set_subject(data["src"], subject)
    elif isinstance(data, mne.SourceEstimate):
        data.subject = subject
    elif isinstance(data, mne.SourceMorph):
        data.subject_from = subject


def _anonymize(data, daysback):
    """Remove the same metadata as from the exported recordings."""
    # These contain the original names of files, folders and subjects.
    texts = dict.fromkeys(("meas_file", "mri_file", "command_line", "working_dir"), "")
    if isinstance(data, (mne.Forward, InverseOperator)):
        with data["info"]._unlock():
            data["info"].update(texts)
        _anonymize(data["src"], daysback)
    elif isinstance(data, mne.SourceSpaces):
        data.info.update({key: "" for key in texts if key in data.info})
    elif hasattr(data, "anonymize") and getattr(data, "annotations", 0) is not None:
        # Fails for epochs without annotations, which only have the info.
        data.anonymize(daysback=daysback)
    elif getattr(data, "info", None) is not None:
        mne.io.anonymize_info(data.info, daysback=daysback)


def _write_sidecar(path, description, fields=None):
    # The same key and file name as in mne_nodes.backend.provenance
    sidecar = {"Description": description}
    if fields:
        sidecar["MNENodes"] = fields
    path.with_suffix(".json").write_text(
        json.dumps(sidecar, indent=4) + "\n", encoding="utf-8"
    )


def _save(path, data, derivative, description):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not isinstance, as e.g. forward solutions are dictionaries, too
    if type(data) is not dict:
        derivative.write(path, data)
        _write_sidecar(path, description)
        return
    from mne_nodes.backend.conditions import condition_label

    files = {}
    stem, _, ending = path.name.rpartition("_")
    for condition, value in data.items():
        file = path.with_name(f"{stem}{condition_label(condition)}_{ending}")
        derivative.write(file, value)
        _write_sidecar(
            file, f"{description} ({condition})", {"Condition": str(condition)}
        )
        files[condition] = file.name
    _write_sidecar(path, description, {"Conditions": files})


def export_derivatives(
    project,
    root,
    destination,
    recordings,
    derivatives,
    mri_folders,
    *,
    daysback=None,
    overwrite=False,
    progress,
):
    """Write the selected saved results of recordings to a derivatives folder.

    Parameters
    ----------
    project : Project
        The project with the saved results of its active parameter preset.
    root, destination : Path
        The derivatives folder to write to, and the one it is published to later.
    recordings : dict
        The BIDSPath of each recording by its name.
    derivatives : dict
        The node of mne-nodes for each data type to export, see ``DERIVATIVES``.
    mri_folders : dict
        The new name of each FreeSurfer subject.
    daysback : int | None
        Anonymize the metadata and shift dates by this number of days, if given.
    overwrite : bool
        Whether to write results which already exist in ``destination``.
    progress : callable
        Is called with a text for each result.

    Returns
    -------
    kept : set of Path
        The files of results which are kept, relative to ``destination``.
    """
    kept = set()
    listings = {}
    for name, bids_path in recordings.items():
        meeg = _load_meeg(project, name)
        for key, node in derivatives.items():
            derivative = DERIVATIVES[key]
            progress(f"Exporting {derivative.name}: {name}", advance=True)
            source = _saved_path(meeg, key, listings)
            if source is None:
                logger().info(f"No {derivative.name} saved for {name}, skipping.")
                continue
            path = (
                bids_path.copy()
                .update(
                    root=root,
                    description=_node_label(node),
                    suffix=derivative.suffix,
                    extension=derivative.extension,
                    split=None,
                    check=False,
                )
                .fpath
            )
            relative = path.relative_to(root)
            existing = destination / relative
            # Keep or replace a result as a whole. Its JSON file describes its data.
            if not overwrite and (
                existing.exists() or existing.with_suffix(".json").exists()
            ):
                logger().info(f"Kept existing derivative: {relative}")
                stem, _, _ = existing.name.rpartition("_")
                kept.update(
                    file.relative_to(destination)
                    for file in existing.parent.glob(f"{stem}*_{derivative.suffix}*")
                )
                continue
            data = derivative.read(source, meeg)
            mri = project.meeg_to_fsmri.get(name)
            subject = mri_folders.get(mri, mri)
            if key == "stcs_morphed":
                morph_to = meeg.pa["morph_to"]
                subject = mri_folders.get(morph_to, morph_to)
            per_condition = type(data) is dict
            for value in data.values() if per_condition else [data]:
                _set_subject(value, subject)
                if key == "morph":
                    value.subject_to = mri_folders.get(
                        value.subject_to, value.subject_to
                    )
                if daysback is not None:
                    _anonymize(value, daysback)
            _save(
                path,
                data,
                derivative,
                f"{derivative.name} computed with the parameter preset "
                f"{project.p_preset} of mne-pipeline-hd",
            )
    return kept
