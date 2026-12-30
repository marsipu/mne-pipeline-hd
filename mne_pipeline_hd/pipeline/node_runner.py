"""Run functions of mne-pipeline-hd unchanged as nodes of mne-nodes.

A function gets a real ``MEEG`` or ``FSMRI`` object. Only its methods to load and save
data are replaced: data is loaded from the inputs of the node, and saved data becomes
its outputs. The settings of a recording, e.g. its selected event IDs, are read from the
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
import pandas as pd
from mne_nodes.backend.io import type_json_hook

try:
    from mne_nodes import current_condition, current_recording
except ImportError:
    # Not in released versions of mne-nodes yet, see _current_call.
    current_condition = current_recording = None

from mne_pipeline_hd.pipeline.bids_derivatives import DERIVATIVES, _node_label
from mne_pipeline_hd.pipeline.loading import FSMRI, MEEG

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
# The name of all trials in mne-nodes, if a node has no conditions selected
ALL_TRIALS = "all"
# Results in the folder of the plugin, for functions which can't run as nodes
SAVED_FOLDER = "saved"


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
    return data.copy() if hasattr(data, "copy") else deepcopy(data)


class _NodeIO:
    """Replaces the files of the data objects of one call."""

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
        if key in TRIAL_LISTS and not isinstance(data, list):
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

    def _controller(self, state, parameters, folder, inputs):
        """Return a stand-in with the settings of one recording."""
        name, mri = state["name"], inputs.get("subject") or state.get("mri")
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
            all_meeg=[name],
            sel_meeg=[name],
            all_erm=[],
            all_groups={},
            all_fsmri=[mri],
            meeg_to_erm={name: "empty_room" if self.project["has_erm"] else None},
            meeg_to_fsmri={name: mri},
            meeg_bad_channels={name: state["bad_channels"]},
            meeg_event_id={name: state.get("event_id", {})},
            sel_event_id={name: state.get("sel_event_id", {})},
            meeg_ica_exclude={name: state["ica_exclude"] or []},
            save=lambda *_args, **_kwargs: None,
        )
        return SimpleNamespace(
            pr=project,
            subjects_dir=os.environ.get("SUBJECTS_DIR", str(folder)),
            settings=settings,
            get_setting=lambda key: settings.get(key),
            pd_funcs=pd.DataFrame({"func_args": []}),
        )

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
            ct = self._controller(state, arguments, temp, inputs)
            io = _NodeIO(
                inputs,
                state,
                self.project["parameters"].get("apply_proj"),
                trial,
                temp,
            )
            mri = ct.pr.meeg_to_fsmri[state["name"]]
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
            objects = {"meeg": obj, "fsmri": obj, "ct": ct, "controller": ct}
            objects |= {"pr": ct.pr, "project": ct.pr}
            arguments |= {key: objects[key] for key in function["objects"]}
            module = self._module(function["module"], function["package"])
            getattr(module, function["name"])(**arguments)
        results = [io.result(key) for key in function["outputs"]]
        if not results:
            return io.figures or None
        return tuple(results) if len(results) > 1 else results[0]
