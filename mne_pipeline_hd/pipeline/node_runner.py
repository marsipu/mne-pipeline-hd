"""Run functions of mne-pipeline-hd unchanged as nodes of mne-nodes.

A function gets a real ``MEEG``, ``FSMRI`` or ``Group`` object. Only the methods to load
and save data are replaced: data is loaded from the inputs of the node, and saved data
becomes its outputs. Other files of groups, e.g. tables, are written to a folder in the
derivatives. The settings of a recording, e.g. its selected event IDs, are read from the
file ``<plugin>_project.json`` written with the plugin, see ``node_plugin``.
"""

import importlib.util
import json
import os
import sys
from copy import deepcopy
from functools import partial
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import mne
import numpy as np
import pandas as pd
from mne_nodes.backend.io import type_json_hook

try:
    from mne_nodes import current_condition, current_recording
except ImportError:
    # Not in released versions of mne-nodes yet, see _current_call.
    current_condition = current_recording = None
try:
    from mne_nodes import average_subjects, current_group
except ImportError:
    # Nodes of groups need a newer version, see NodeRunner._run_group.
    average_subjects = current_group = None

from mne_pipeline_hd.pipeline.bids_derivatives import DERIVATIVES, _node_label
from mne_pipeline_hd.pipeline.loading import FSMRI, MEEG, Group

# Data with one item per trial, which is one result per condition in mne-nodes
TRIAL_LISTS = {
    "evoked",
    "tf_power_epochs",
    "tf_itc_epochs",
    "tf_power_average",
    "tf_itc_average",
}
TRIAL_DICTS = {"stcs", "stcs_morphed", "ecd", "ltc", "src_con"}
PER_TRIAL = TRIAL_LISTS | TRIAL_DICTS
# Results of groups, which are a dict of trials, too
GROUP_RESULTS = {"grand_avg_evoked", "grand_avg_stc", "grand_avg_ltc"}
# Data which can be averaged over the recordings of a subject
AVERAGED = {"evoked", "stcs", "stcs_morphed", "ltc"}
# Parameter of the nodes of groups
AVERAGE_SUBJECTS = "average_subjects"
# The name of all trials in mne-nodes, if a node has no conditions selected
ALL_TRIALS = "all"
# Results in the folder of the plugin, for functions which can't run as nodes
SAVED_FOLDER = "saved"
# Source spaces of segmentations in the folder of the plugin, which are morphed to
SEGMENTATIONS = "segmentations"


def recording_key(path):
    """Return the entities of a BIDSPath, which identify a recording."""
    return path.copy().update(suffix=None, extension=None, split=None).basename


def _current_call():
    """Return the recording and condition a node of mne-nodes is called for."""
    if current_recording is not None:
        path = current_recording()
        return None if path is None else recording_key(path), current_condition()
    # Older versions can't tell this, so it is looked up in their calls.
    recording = condition = None
    frame = sys._getframe(1)
    while frame is not None and recording is None:
        if frame.f_globals.get("__name__", "").startswith("mne_nodes.backend."):
            values = frame.f_locals
            if frame.f_code.co_name == "call_per_condition" and condition is None:
                condition = values.get("condition")
            source = getattr(values.get("self"), "source", None)
            if hasattr(source, "basename"):
                recording = recording_key(source)
        frame = frame.f_back
    return recording, condition


class _FSMRI(FSMRI):
    """A segmentation, without downloading fsaverage if it is missing."""

    def init_fsaverage(self):
        pass


def _copy(data):
    if type(data) is dict:
        return {key: _copy(value) for key, value in data.items()}
    return data.copy() if hasattr(data, "copy") else deepcopy(data)


def _average(items):
    """Average the data of one trial from several recordings of a subject."""
    first = items[0]
    if isinstance(first, mne.Evoked):
        average = mne.grand_average(items)
        average.comment = first.comment
        return average
    if isinstance(first, dict):
        return {key: np.mean([item[key] for item in items], axis=0) for key in first}
    average = first.copy()
    average.data = np.mean([item.data for item in items], axis=0)
    return average


def _keep_shared_projs(cov, recordings):
    """Remove projections from a covariance which not all recordings have.

    It has those of the first recording. MNE-Python would apply them to the others in
    addition to their own, which removes too much of their data.
    """
    others = [
        value["projs"]
        for inputs in recordings
        for value in inputs.values()
        if isinstance(value, mne.Covariance)
    ]
    cov["projs"] = [p for p in cov["projs"] if all(p in projs for projs in others)]


class _NodeIO:
    """Replaces the files of the data objects of one call.

    ``trial`` is that of the data in ``inputs``, or None for a dict of all trials.
    """

    def __init__(self, inputs, state, apply_proj, trial, folder):
        self.inputs = inputs
        self.state = state
        self.apply_proj = apply_proj
        self.trial = trial
        self.folder = Path(folder)
        self.saved = {}
        self.json = {}
        self.figures = []

    def attach(self, obj):
        """Let an object load from the inputs and save to the outputs."""
        for key, io in obj.io_dict.items():
            # Other data without a function to save it is derived from saved data.
            if io["save"] is None and key != "erm":
                continue
            for kind in ("load", "save"):
                if io[kind] is None:
                    continue
                method = partial(getattr(self, kind), key)
                method.__name__ = io[kind].__name__
                setattr(obj, method.__name__, method)
                io[kind] = method
        obj.load_json = lambda name, default=None: self.json.get(name, default)
        obj.save_json = self.save_json
        obj.remove_json = lambda name: self.json.pop(name, None)
        obj.remove_path = lambda key: self.saved.pop(key, None)
        obj.plot_save = self.plot_save

    def load(self, key):
        """Return a copy, as if it was read from a file each time."""
        if key in self.saved:
            return self._read_epochs(key, _copy(self.saved[key]))
        data = self.inputs.get(key)
        if data is None:
            raise FileNotFoundError(f"The input {key} of the node is not connected.")
        data = _copy(data)
        if self.trial is None and key in PER_TRIAL:
            if key in TRIAL_LISTS:
                for trial, item in data.items():
                    item.comment = trial
                data = list(data.values())
        elif key in TRIAL_LISTS and not isinstance(data, list):
            data = [data]
        elif key in TRIAL_DICTS:
            data = {self.trial: data}
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, mne.io.BaseRaw):
                item.load_data()
            # MEEG applies projections when reading these.
            elif key == "evoked" and self.apply_proj:
                item.apply_proj()
        if key == "raw":
            bads = self.state["bad_channels"]
            data.info["bads"] = [ch for ch in bads if ch in data.ch_names]
        elif key == "ica" and self.state["ica_exclude"] is not None:
            data.exclude = list(self.state["ica_exclude"])
        return self._read_epochs(key, data)

    def _read_epochs(self, key, data):
        """Apply projections to epochs like MEEG does when it reads them.

        MNE-Python also applies those again which are active already. This changes the
        data if it was modified since then, e.g. by an ICA.
        """
        if key not in ("epochs", "epochs_eog", "epochs_ecg") or not data.info["projs"]:
            return data
        if key == "epochs" and not self.apply_proj:
            return data
        path = self.folder / f"{key}-epo.fif"
        data.save(path, overwrite=True, verbose="WARNING")
        return mne.read_epochs(path, proj=True, preload=True, verbose="WARNING")

    def save(self, key, data):
        if isinstance(data, mne.io.BaseRaw):
            kind = "erm_format" if key.startswith("erm") else "format"
            number_format = self.state.get(kind)
            # MEEG saves raw data in the format of the recording. This rounds the data
            # if these are integers, which changes e.g. the noise covariance.
            if number_format in ("short", "int"):
                path = self.folder / f"{key}-raw.fif"
                data.save(path, fmt=number_format, overwrite=True, verbose="WARNING")
                rounded = mne.io.read_raw_fif(path, preload=True, verbose="WARNING")
                # Not the read data itself, since MNE-Python needs its deleted file.
                data = data.copy().load_data()
                data[:] = rounded.get_data()
        self.saved[key] = data

    def save_json(self, name, data):
        self.json[name.removesuffix(".json")] = data

    def plot_save(self, *_args, matplotlib_figure=None, brain=None, **_kwargs):
        # mne-nodes saves the plots of nodes itself.
        figure = matplotlib_figure if brain is None else brain
        if figure is not None:
            self.figures += figure if isinstance(figure, list) else [figure]

    def result(self, key):
        """Return the data of an output."""
        if key not in self.saved:
            # E.g. an ICA without excluded components doesn't change the data.
            return self.inputs.get(key)
        data = self.saved[key]
        if key not in PER_TRIAL:
            return data
        if key in TRIAL_LISTS:
            data = {getattr(item, "comment", None): item for item in data}
        if self.trial not in data and len(data) == 1:
            return next(iter(data.values()))
        if self.trial not in data:
            raise ValueError(f"No {key} was computed for {self.trial}.")
        return data[self.trial]


class NodeRunner:
    """Runs the functions of a plugin written by ``node_plugin``."""

    def __init__(self, script):
        script = Path(script)
        self.folder = script.parent
        path = script.with_name(f"{script.stem}_project.json")
        with path.open(encoding="utf-8") as file:
            self.project = json.load(file, object_hook=type_json_hook)
        self._modules = {}

    def _module(self, name, package):
        """Import the module of a function, custom ones from the plugin folder."""
        if package is None:
            return import_module(f"mne_pipeline_hd.functions.{name}")
        if (package, name) not in self._modules:
            folder = self.folder / "custom_packages" / package
            # Modules of a package may import each other.
            if str(folder) not in sys.path:
                sys.path.append(str(folder))
            spec = importlib.util.spec_from_file_location(
                f"_{self.folder.name}_{package}_{name}", folder / f"{name}.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            self._modules[package, name] = module
        return self._modules[package, name]

    def _state(self, recording, function):
        states = self.project["recordings"]
        if recording in states:
            return deepcopy(states[recording])
        if function["target"] == "FSMRI":
            return {"name": "", "bad_channels": [], "ica_exclude": None}
        if recording is None:
            raise RuntimeError(
                "The recording is unknown. The nodes of mne-pipeline-hd only run for "
                "single recordings in a pipeline of mne-nodes."
            )
        raise ValueError(
            f"The recording {recording} was not exported from mne-pipeline-hd "
            "together with this plugin, so its settings are unknown."
        )

    def _controller(self, states, parameters, folder, mri):
        """Return a stand-in with the settings of the recordings.

        ``mri`` replaces the segmentation of the recordings, if it is given.
        """
        names = [state["name"] for state in states]
        mris = {state["name"]: mri or state.get("mri") for state in states}

        def setting(key, default):
            return {s["name"]: s.get(key, default) or default for s in states}

        # Results of earlier calls never exist here, so nothing is skipped.
        settings = {
            "overwrite": True,
            "show_plots": False,
            "save_plots": False,
            "img_format": ".png",
            "dpi": 150,
        }
        project = SimpleNamespace(
            name=self.project["name"],
            p_preset=self.project["preset"],
            parameters={
                self.project["preset"]: {**self.project["parameters"], **parameters}
            },
            add_kwargs={},
            data_path=str(folder),
            figures_path=str(folder),
            plot_files={},
            all_meeg=names,
            sel_meeg=names,
            all_erm=[],
            all_groups={},
            all_fsmri=list(dict.fromkeys(mris.values())),
            meeg_to_erm=dict.fromkeys(
                names, "empty_room" if self.project["has_erm"] else None
            ),
            meeg_to_fsmri=mris,
            meeg_bad_channels=setting("bad_channels", []),
            meeg_event_id=setting("event_id", {}),
            sel_event_id=setting("sel_event_id", {}),
            meeg_ica_exclude=setting("ica_exclude", []),
            save=lambda *_args, **_kwargs: None,
        )
        return SimpleNamespace(
            pr=project,
            subjects_dir=os.environ.get("SUBJECTS_DIR", str(folder)),
            settings=settings,
            get_setting=lambda key: settings.get(key),
            pd_funcs=pd.DataFrame({"func_args": []}),
        )

    def _run_group(self, name, function, inputs, arguments):
        """Run a function with a group, whose recordings load the inputs."""
        if current_group is None:
            raise RuntimeError(
                "The nodes of groups of mne-pipeline-hd need a newer version of "
                "mne-nodes."
            )
        from mne_nodes.backend.conditions import ConditionResults

        name_and_recordings = current_group()
        if name_and_recordings is None:
            raise RuntimeError("This node only runs for groups in a pipeline.")
        group_name, recordings = name_and_recordings
        average = arguments.pop(AVERAGE_SUBJECTS, False)
        states, data = self._group_data(function, recordings, inputs, average)
        with TemporaryDirectory(prefix="hd-node-", ignore_cleanup_errors=True) as temp:
            ct = self._controller(states, arguments, temp, None)
            ct.pr.all_groups = {group_name: [state["name"] for state in states]}
            ct.pr.save_dir_averages = self._averages_folder(recordings)
            apply_proj = self.project["parameters"].get("apply_proj")
            io = _NodeIO(
                {k: dict(v) for k, v in inputs.items() if k in GROUP_RESULTS},
                {},
                apply_proj,
                None,
                temp,
            )
            self._attach_members(ct, states, data, temp, io)
            group = Group(group_name, ct)
            trials = [
                trial
                for key, value in inputs.items()
                if key in PER_TRIAL | GROUP_RESULTS
                for trial in value
            ]
            if trials:
                group.sel_trials = dict.fromkeys(trials)
            self._call_function(function, arguments, ct, group=group)
        results = [ConditionResults(io.saved[key]) for key in function["outputs"]]
        if not results:
            return io.figures or None
        return tuple(results) if len(results) > 1 else results[0]

    def _averages_folder(self, recordings):
        """Return the folder for files which functions of groups write themselves."""
        derivatives = recordings[0].root / "derivatives"
        folder = derivatives / self.folder.name / "grand_averages"
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)

    def _call_function(self, function, arguments, ct, **objects):
        """Call a function with its parameters and objects of the pipeline."""
        objects |= {"ct": ct, "controller": ct, "pr": ct.pr, "project": ct.pr}
        arguments |= {key: objects[key] for key in function["objects"]}
        module = self._module(function["module"], function["package"])
        getattr(module, function["name"])(**arguments)

    def _attach_members(self, ct, states, data, folder, group_io=None):
        """Let the objects of several recordings load their inputs.

        Returns the ``_NodeIO`` of each recording by its name.
        """
        apply_proj = self.project["parameters"].get("apply_proj")
        members = {
            state["name"]: _NodeIO(data[state["name"]], state, apply_proj, None, folder)
            for state in states
        }
        by_mri = {state["mri"]: members[state["name"]] for state in states}

        def attach(obj):
            if isinstance(obj, Group):
                if group_io is not None:
                    files = obj.load_json, obj.save_json, obj.remove_json
                    group_io.attach(obj)
                    obj.load_json, obj.save_json, obj.remove_json = files
            elif isinstance(obj, MEEG):
                members[obj.name].attach(obj)
                obj.load_info = lambda: _copy(members[obj.name].inputs["info"])
            elif obj.name in by_mri:
                by_mri[obj.name].attach(obj)
            elif obj.name is not None:
                self._attach_segmentation(obj)

        ct.attach_io = attach
        return members

    def _run_subject(self, function, inputs, arguments):
        """Run a function which uses all recordings of a subject once for them.

        Each recording has the data of the inputs, so the result does not depend on the
        recording the function runs for.
        """
        recordings = current_group().recordings
        states, data = self._group_data(function, recordings, inputs, False)
        with TemporaryDirectory(prefix="hd-node-", ignore_cleanup_errors=True) as temp:
            ct = self._controller(states, arguments, temp, None)
            io = self._attach_members(ct, states, data, temp)[states[0]["name"]]
            meeg = MEEG(states[0]["name"], ct)
            self._call_function(function, arguments, ct, meeg=meeg)
        results = [io.result(key) for key in function["outputs"]]
        for result in results:
            if isinstance(result, mne.Covariance):
                _keep_shared_projs(result, data.values())
        if not results:
            return io.figures or None
        return tuple(results) if len(results) > 1 else results[0]

    def _run_all_groups(self, function, inputs, arguments):
        """Run a function of the project, which loads the data of several groups."""
        names = dict.fromkeys(
            name
            for port, value in inputs.items()
            for groups in (value.values() if port in PER_TRIAL else [value])
            for name in groups
        )
        states, data, all_groups = {}, {}, {}
        for name in names:
            members = {
                port: (
                    {
                        trial: groups[name]
                        for trial, groups in value.items()
                        if name in groups
                    }
                    if port in PER_TRIAL
                    else value[name]
                )
                for port, value in inputs.items()
            }
            items = [
                item
                for port, value in members.items()
                for item in (value.values() if port in PER_TRIAL else [value])
            ]
            recordings = {p.basename: p for item in items for p in item.recordings}
            group_states, group_data = self._group_data(
                function, list(recordings.values()), members, False
            )
            # A group has the conditions of its first recording in mne-pipeline-hd.
            trials = [t for p in PER_TRIAL & set(members) for t in members[p]]
            for state in group_states:
                if trials:
                    state["sel_event_id"] = dict.fromkeys(trials)
                states[state["name"]] = state
                data.setdefault(state["name"], {}).update(group_data[state["name"]])
            # Groups with the name of another project's group are renamed in the export.
            name = name.removesuffix(f" ({self.folder.name})")
            all_groups[name] = [state["name"] for state in group_states]
        with TemporaryDirectory(prefix="hd-node-", ignore_cleanup_errors=True) as temp:
            ct = self._controller(list(states.values()), arguments, temp, None)
            ct.pr.all_groups = all_groups
            ct.pr.sel_groups = list(all_groups)
            ct.pr.save_dir_averages = self._averages_folder(current_group().recordings)
            self._attach_members(ct, list(states.values()), data, temp)
            self._call_function(function, arguments, ct)

    def _group_data(self, function, recordings, inputs, average):
        """Return the states and the inputs of each recording of a group.

        With ``average``, a subject only has one recording with its averaged data.
        """
        paths = {recording_key(path): path for path in recordings}
        states = {key: self._state(key, function) for key in paths}
        data = {key: {} for key in paths}
        first = {}
        for key, path in paths.items():
            first.setdefault(path.subject, key)
        for port, value in inputs.items():
            if port in GROUP_RESULTS:
                continue
            per_trial = port in PER_TRIAL
            for trial, items in (value if per_trial else {None: value}).items():
                if average:
                    subjects = list(dict.fromkeys(p.subject for p in items.recordings))
                    keys = [first[subject] for subject in subjects]
                    items = average_subjects(items, _average)
                else:
                    keys = [recording_key(path) for path in items.recordings]
                for key, item in zip(keys, items, strict=True):
                    if per_trial:
                        data[key].setdefault(port, {})[trial] = item
                    else:
                        data[key][port] = item
        # Recordings without any data, e.g. after errors, are left out.
        used = [key for key in paths if data[key]]
        for key in used:
            trials = [t for p in PER_TRIAL & set(data[key]) for t in data[key][p]]
            if trials:
                states[key]["sel_event_id"] = dict.fromkeys(trials)
        return [states[k] for k in used], {states[k]["name"]: data[k] for k in used}

    def _attach_segmentation(self, fsmri):
        """Let another segmentation load its source space exported with the plugin."""
        path = self.folder / SEGMENTATIONS / f"{fsmri.name}-src.fif"
        fsmri.load_source_space = lambda: mne.read_source_spaces(path)

    def _load_saved(self, recording, trial, key, node, state):
        """Return a result which was exported together with the plugin."""
        from mne_nodes.backend.conditions import condition_label

        derivative = DERIVATIVES[key]
        label = _node_label(node)
        if key in PER_TRIAL:
            label += condition_label(trial)
        name = f"desc-{label}_{derivative.suffix}{derivative.extension}"
        folder = self.folder / SAVED_FOLDER
        path = next(folder.rglob(f"{recording}_{name}"), None)
        if path is None and derivative.from_mri and recording is not None:
            # These are the same for all recordings of a subject.
            subject = recording.partition("_")[0]
            path = next(folder.rglob(f"{subject}_*{name}"), None)
        if path is None:
            raise FileNotFoundError(
                f"mne-pipeline-hd had no saved {key} for {recording}"
                + (f" and {trial}." if key in PER_TRIAL else ".")
            )
        if key in ("stcs", "stcs_morphed"):
            return mne.read_source_estimate(path)
        exclude = {} if state["ica_exclude"] is None else {"": state["ica_exclude"]}
        meeg = SimpleNamespace(
            name="", pr=SimpleNamespace(meeg_ica_exclude=exclude), sel_trials=[trial]
        )
        data = derivative.read(path, meeg)
        if key in PER_TRIAL:
            data = next(iter(data.values()))
        if isinstance(data, mne.io.BaseRaw):
            data.load_data()
        elif key in ("epochs", "evoked") and self.project["parameters"].get(
            "apply_proj"
        ):
            data.apply_proj()
        return data

    def __call__(self, name, arguments):
        """Run a function with the arguments of its node."""
        function = self.project["functions"][name]
        if function["target"] == "Group":
            inputs = {key: arguments.pop(key, None) for key in function["inputs"]}
            inputs = {key: data for key, data in inputs.items() if data is not None}
            if "n_jobs" in arguments and arguments["n_jobs"] is None:
                arguments["n_jobs"] = -1
            return self._run_group(name, function, inputs, arguments)
        # Plugins of earlier exports have no level.
        if function.get("level") in ("subject", "all"):
            inputs = {key: arguments.pop(key, None) for key in function["inputs"]}
            inputs = {key: data for key, data in inputs.items() if data is not None}
            if "n_jobs" in arguments and arguments["n_jobs"] is None:
                arguments["n_jobs"] = -1
            if function["level"] == "subject":
                return self._run_subject(function, inputs, arguments)
            return self._run_all_groups(function, inputs, arguments)
        recording, condition = _current_call()
        condition = arguments.pop("condition", None) or condition
        inputs = {key: arguments.pop(key, None) for key in function["inputs"]}
        inputs = {key: data for key, data in inputs.items() if data is not None}
        if "n_jobs" in arguments and arguments["n_jobs"] is None:
            arguments["n_jobs"] = -1
        state = self._state(recording, function)
        trial = condition.name if condition is not None else ALL_TRIALS
        if function["selects_condition"] and trial == ALL_TRIALS:
            raise ValueError(f"Select the conditions {name} should run for.")
        if function["saved"] is not None:
            results = [
                self._load_saved(recording, trial, key, node, state)
                for key, node in function["saved"].items()
            ]
            return tuple(results) if len(results) > 1 else results[0]
        with TemporaryDirectory(prefix="hd-node-", ignore_cleanup_errors=True) as temp:
            ct = self._controller([state], arguments, temp, inputs.get("subject"))
            io = _NodeIO(
                inputs,
                state,
                self.project["parameters"].get("apply_proj"),
                trial,
                temp,
            )
            mri = ct.pr.meeg_to_fsmri[state["name"]]

            def attach(obj):
                # Others are attached below.
                if isinstance(obj, FSMRI) and obj.name not in (None, mri):
                    self._attach_segmentation(obj)

            ct.attach_io = attach
            if mri is not None:
                fsmri = _FSMRI(mri, ct)
                io.attach(fsmri)
            else:
                fsmri = SimpleNamespace(name=None)
            if function["target"] == "FSMRI":
                obj = fsmri
            else:
                # MEEG would create its own FSMRI, if the names differed.
                obj = MEEG(state["name"], ct, fsmri=SimpleNamespace(name=mri))
                obj.fsmri = fsmri
                io.attach(obj)
                obj.load_info = lambda: _copy(inputs["info"])
                if mri == "fsaverage":
                    obj.load_transformation = lambda: "fsaverage"
                if condition is not None:
                    selected = obj.sel_trials.get(trial, condition.query or None)
                    obj.sel_trials = {trial: selected}
            self._call_function(function, arguments, ct, meeg=obj, fsmri=obj)
        results = [io.result(key) for key in function["outputs"]]
        if not results:
            return io.figures or None
        return tuple(results) if len(results) > 1 else results[0]
