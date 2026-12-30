"""Export the selected functions of a project as a plugin for mne-nodes.

Each function becomes a node, which runs the unchanged function, see ``node_runner``.
The data it loads and saves, found in its source code, becomes the inputs and outputs of
the node. Its parameters have the values of the active parameter preset. The nodes of
functions which can't run for a single recording return their saved results instead.
"""

import ast
import builtins
import inspect
import json
import os
import re
import shutil
import sys
import textwrap
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
from mne_nodes.backend.io import TypedJSONEncoder

from mne_pipeline_hd.pipeline.bids_derivatives import (
    DERIVATIVES,
    _load_meeg,
    _saved_path,
    export_derivatives,
)
from mne_pipeline_hd.pipeline.loading import FSMRI, MEEG
from mne_pipeline_hd.pipeline.mne_nodes_export import _parameter
from mne_pipeline_hd.pipeline.node_runner import PER_TRIAL, SAVED_FOLDER, recording_key
from mne_pipeline_hd.pipeline.pipeline_utils import QS, logger

# Outputs of the input node of mne-nodes by data type. "recording" stands for the type
# of the recordings, e.g. "meg".
DATASET_PORTS = {
    "raw": "recording",
    "erm": "raw_er",
    "events": "events",
    "info": "info",
    "trans": "trans",
    "subject": "subject",
}
# Other port names which nodes of other plugins use for this data
ALIASES = {
    "raw": ["raw"],
    "erm": ["raw_er", "raw"],
    "raw_filtered": ["raw"],
    "erm_filtered": ["raw"],
    "epochs_eog": ["epochs"],
    "epochs_ecg": ["epochs"],
    "psd_raw": ["spectrum"],
    "psd_epochs": ["spectrum"],
    "tf_power_epochs": ["tfr"],
    "tf_power_average": ["averagetfr", "tfr"],
    "tf_itc_average": ["averagetfr", "tfr"],
    "forward": ["fwd"],
    "inverse": ["inv", "inverse_operator"],
    "noise_cov": ["cov", "covariance"],
    "stcs": ["stc"],
    "stcs_morphed": ["stc"],
    "bem_solution": ["bem"],
    "volume_src": ["src"],
}
# How mne-nodes reads and writes the data types, if not by the aliases
IO_FUNCTIONS = {
    "raw_filtered": ("hd_read_raw", "Raw.save"),
    "erm_filtered": ("hd_read_raw", "Raw.save"),
    "events": ("read_events", "write_events"),
    "epochs": ("read_epochs", "Epochs.save"),
    "epochs_eog": ("read_epochs", "Epochs.save"),
    "epochs_ecg": ("read_epochs", "Epochs.save"),
    "ica": ("read_ica", "ICA.save"),
    "evoked": ("read_evokeds", "write_evokeds"),
    "psd_raw": ("read_spectrum", "Spectrum.save"),
    "psd_epochs": ("read_spectrum", "Spectrum.save"),
    "tf_power_epochs": ("read_tfrs", "write_tfrs"),
    "tf_power_average": ("read_tfrs", "write_tfrs"),
    "tf_itc_average": ("read_tfrs", "write_tfrs"),
    "noise_cov": ("read_cov", "Covariance.save"),
    "src": ("read_source_spaces", "write_source_spaces"),
    "volume_src": ("read_source_spaces", "write_source_spaces"),
    "bem_solution": ("read_bem_solution", "write_bem_solution"),
    "forward": ("read_forward_solution", "write_forward_solution"),
    "inverse": ("read_inverse_operator", "write_inverse_operator"),
    "stcs": ("read_source_estimate", "SourceEstimate.save"),
    "stcs_morphed": ("read_source_estimate", "SourceEstimate.save"),
}
# Names of the arguments for objects of the pipeline, see function_utils.get_arguments
OBJECTS = ("meeg", "fsmri", "ct", "controller", "pr", "project")
_IGNORED_METHODS = {
    "plot_save",
    "load_json",
    "save_json",
    "remove_json",
    "remove_path",
    "set_bad_channels",
    "set_ica_exclude",
    "get_parameter",
}
_SCRIPT = '''"""Functions of the project {name} of mne-pipeline-hd as nodes of mne-nodes.

Written by the BIDS export of mne-pipeline-hd, which must be installed to run them.
"""

import mne
from mne_pipeline_hd.pipeline.node_runner import NodeRunner

_run = NodeRunner(__file__)


def hd_read_raw(path):
    """Read raw data saved by a node."""
    return mne.io.read_raw_fif(path, preload=True)
'''


@dataclass
class HDFunction:
    """A function of the pipeline with the data it loads and saves."""

    name: str
    target: str
    module: str
    package: str | None
    parameters: dict
    objects: list[str] = field(default_factory=list)
    # Data types with whether they are required
    inputs: dict[str, bool] = field(default_factory=dict)
    outputs: list[str] = field(default_factory=list)
    # The node and output which each input is connected to
    sources: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Why it can't run as a node. It returns its saved results then.
    reason: str | None = None
    # Outputs which no other selected function changes later, as for the saved files
    results: list[str] = field(default_factory=list)

    @property
    def node(self):
        # Without the prefix, some would replace functions of other plugins.
        return f"hd_{self.name}"

    @property
    def selects_condition(self):
        """Whether the node runs per condition, but gets data of all trials."""
        return bool(PER_TRIAL & set(self.outputs)) and not any(
            key in PER_TRIAL and required for key, required in self.inputs.items()
        )

    def output_node(self, key):
        """Return the name of the node for an output, see ``_node_label``."""
        suffix = DERIVATIVES[key].suffix if key in DERIVATIVES else key
        if len(self.outputs) > 1 and suffix != key:
            return f"{self.node}:{key}"
        return self.node


def _io_methods(cls):
    """Map the methods to load and save data to their data types."""
    parameters = dict.fromkeys(
        ("tfr_method", "morph_to", "src_spacing", "apply_proj"), ""
    )
    parameters |= {"target_labels": [], "con_methods": [], "ecd_times": {}}
    # The methods are only listed by objects, which would create folders.
    obj = cls.__new__(cls)
    obj.__dict__.update(
        name="",
        p_preset="",
        pa=parameters,
        subjects_dir="",
        erm="",
        sel_trials={},
        fsmri=SimpleNamespace(name=""),
        pr=SimpleNamespace(data_path=os.curdir),
        ct=None,
    )
    obj.init_paths()
    methods = {}
    for key, io in obj.io_dict.items():
        for kind in ("load", "save"):
            if io[kind] is not None:
                methods[io[kind].__name__] = (kind, key)
    return methods


class _DataFinder(ast.NodeVisitor):
    """Finds the data a function loads and saves with its current parameters."""

    def __init__(self, module, objects, values, has_erm):
        self.module = module
        # Names of variables with a MEEG, FSMRI or the project
        self.objects = objects
        self.values = values
        self.has_erm = has_erm
        self.methods = {"meeg": _io_methods(MEEG), "fsmri": _io_methods(FSMRI)}
        self.inputs = {}
        self.outputs = {}
        self.enabled = True
        self.visited = set()
        self.reason = None

    def unsupported(self, reason):
        # The outputs are still needed to know which data is changed.
        self.reason = self.reason or reason

    def add_input(self, key):
        if key in ("evoked_eog", "evoked_ecg"):
            # They are averaged when they are loaded.
            key = key.replace("evoked", "epochs")
        if key in self.outputs and self.enabled:
            return
        self.inputs[key] = self.inputs.get(key, False) or self.enabled

    def add_output(self, key):
        # Data which is not saved with the current parameters is no output.
        if self.enabled:
            self.outputs[key] = True

    def evaluate(self, node):
        """Return the value of code with only parameters, or raise an exception."""
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        values = {name: self.values[name] for name in names if name in self.values}
        if any(kind == "meeg" for kind in self.objects.values()):
            meeg = next(n for n, kind in self.objects.items() if kind == "meeg")
            values[meeg] = SimpleNamespace(erm="empty_room" if self.has_erm else None)
        allowed = {
            name: getattr(builtins, name)
            for name in ("all", "any", "bool", "isinstance", "len", "list", "dict")
        } | {"str": str, "tuple": tuple, "int": int, "float": float}
        code = compile(ast.Expression(node), "<parameters>", "eval")
        return eval(code, {"__builtins__": allowed, "np": np}, values)  # noqa: S307

    def _known(self, test):
        """Return whether a condition is met, or None if this depends on data."""
        try:
            return bool(self.evaluate(test))
        except Exception:  # noqa: BLE001
            return None

    def _visit_branches(self, node, branches):
        self.visit(node.test)
        known = self._known(node.test)
        enabled = self.enabled
        for branch, used in zip(branches, (known is not False, known is not True)):
            self.enabled = enabled and used
            for statement in branch:
                self.visit(statement)
        self.enabled = enabled

    def visit_If(self, node):
        self._visit_branches(node, (node.body, node.orelse))

    def visit_IfExp(self, node):
        self._visit_branches(node, ([node.body], [node.orelse]))

    def visit_Attribute(self, node):
        text = ast.unparse(node)
        if re.search(r"\b(all_(meeg|fsmri|groups)|sel_(meeg|fsmri|groups))$", text):
            self.unsupported("it uses other recordings or groups")
        self.generic_visit(node)

    def _kind(self, node):
        """Return whether code is a MEEG or FSMRI object."""
        if isinstance(node, ast.Name):
            return self.objects.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "fsmri":
            return "fsmri" if self._kind(node.value) == "meeg" else None
        return None

    def visit_Call(self, node):
        for child in (*node.args, *node.keywords):
            self.visit(child)
        self.visit(node.func)
        if isinstance(node.func, ast.Name):
            if node.func.id in ("MEEG", "Group"):
                self.unsupported("it uses other recordings or groups")
            elif node.func.id == "FSMRI":
                self.unsupported("it uses other segmentations")
            self._visit_helper(node)
            return
        kind = self._kind(getattr(node.func, "value", None))
        if kind not in self.methods or not isinstance(node.func, ast.Attribute):
            return
        method = node.func.attr
        if method == "get_trial_epochs":
            self.add_input("epochs")
        elif method == "load_info":
            self.add_input("info")
        elif method in ("load", "save"):
            try:
                key = self.evaluate(node.args[0])
            except Exception:  # noqa: BLE001
                key = None
            if key not in {name for _, name in self.methods[kind].values()}:
                self.unsupported(f"the type of data in {ast.unparse(node)} is unknown")
                return
            getattr(self, "add_input" if method == "load" else "add_output")(key)
        elif method in self.methods[kind]:
            action, key = self.methods[kind][method]
            getattr(self, "add_input" if action == "load" else "add_output")(key)
        elif method == "get_labels":
            self.add_input("subject")
        elif method.startswith(("load", "save")) and method not in _IGNORED_METHODS:
            self.unsupported(f"{method} is not supported")

    def _visit_helper(self, node):
        """Follow objects of the pipeline which are passed to other functions."""
        helper = getattr(self.module, node.func.id, None)
        if not inspect.isfunction(helper) or helper.__module__.startswith(
            "mne_pipeline_hd.pipeline"
        ):
            return
        try:
            bound = inspect.signature(helper).bind_partial(
                *node.args, **{k.arg: k.value for k in node.keywords if k.arg}
            )
        except TypeError:
            return
        objects = {}
        for name, value in bound.arguments.items():
            kind = self._kind(value) if isinstance(value, ast.AST) else None
            if kind is not None:
                objects[name] = kind
        if not objects or helper in self.visited:
            return
        self.visited.add(helper)
        previous = self.module, self.objects, self.values
        values = {}
        for name, value in bound.arguments.items():
            if isinstance(value, ast.AST) and name not in objects:
                try:
                    values[name] = self.evaluate(value)
                except Exception:  # noqa: BLE001
                    continue
        self.find(helper, objects, values)
        self.module, self.objects, self.values = previous

    def find(self, function, objects, values):
        self.module = sys.modules[function.__module__]
        self.objects = objects
        tree = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
        changed = {
            n.id
            for n in ast.walk(tree)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        self.values = {k: v for k, v in values.items() if k not in changed}
        for statement in tree.body:
            self.visit(statement)


def _values(project, function):
    """Return the parameters of a function like ``function_utils.get_arguments``."""
    parameters = project.parameters[project.p_preset]
    values = {}
    for name, argument in inspect.signature(function).parameters.items():
        if name in OBJECTS or argument.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if name == "n_jobs":
            # mne-nodes replaces None with the cores available to a recording.
            values[name] = None
        elif name == "show_plots":
            # Nodes of mne-nodes show their plots themselves.
            values[name] = False
        elif name in parameters:
            values[name] = parameters[name]
        elif name in project.ct.settings:
            values[name] = project.ct.settings[name]
        elif name in QS().childKeys():
            values[name] = QS().value(name)
        elif argument.default is not inspect.Parameter.empty:
            values[name] = argument.default
        elif name in project.ct.default_settings["qsettings"]:
            values[name] = project.ct.default_settings["qsettings"][name]
        else:
            raise ValueError(f"its parameter {name} has no value")
    return values | project.add_kwargs.get(function.__name__, {})


def _analyze(project, name, has_erm):
    """Return a function with its data, or raise a ValueError if it has none."""
    row = project.ct.pd_funcs.loc[name]
    if row["target"] not in ("MEEG", "FSMRI"):
        raise ValueError("it runs for groups or the whole project")
    function = getattr(import_module(row["module"]), name)
    parameters = _values(project, function)
    objects = [n for n in inspect.signature(function).parameters if n in OBJECTS]
    kind = row["target"].lower()
    finder = _DataFinder(None, {}, {}, has_erm)
    finder.find(
        function, {n: kind for n in objects if n in ("meeg", "fsmri")}, parameters
    )
    inputs = finder.inputs
    if row["target"] == "FSMRI":
        inputs["subject"] = True
    if "erm" in inputs and not has_erm:
        inputs["erm"] = False
    if not inputs or not (finder.outputs or row["tab"] == "Plot"):
        raise ValueError(
            finder.reason or "it doesn't load and save data in a supported way"
        )
    package = row["pkg_name"]
    return HDFunction(
        name,
        row["target"],
        row["module"],
        None if package == "basic" or pd.isna(package) else package,
        parameters,
        objects,
        inputs,
        list(finder.outputs),
        reason=finder.reason,
    )


def _use_saved(project, function, names):
    """Let a function return its saved results, or raise a ValueError."""
    listings = {}
    outputs = [
        key
        for key in function.results
        if any(
            (meeg := _load_meeg(project, name)) is not None
            and _saved_path(meeg, key, listings) is not None
            for name in names
        )
    ]
    if not outputs:
        raise ValueError(function.reason)
    function.outputs = function.results = outputs
    function.parameters, function.objects = {}, []
    # The data is not used, but the node is connected like the function.
    function.inputs = dict.fromkeys(function.sources, True)
    if not function.inputs:
        function.inputs = {"info": True}
        function.sources = {"info": ("", DATASET_PORTS["info"])}


def _with_erm(project, names):
    """Return whether each recording has an empty-room recording."""
    return [project.meeg_to_erm.get(name) not in (None, "None") for name in names]


def selected_nodes(project, recordings=None):
    """Convert the selected functions of a project to connected nodes.

    Parameters
    ----------
    project : Project
        The project with the selected functions and the active parameter preset.
    recordings : list of str | None
        The names of the recordings to run the nodes for, all by default.

    Returns
    -------
    functions : list of HDFunction
        The functions in the order in which they run.
    skipped : dict
        Why other selected functions have no node.

    Notes
    -----
    Functions with a ``reason`` can't run as a node and return their saved results.
    """
    names = project.all_meeg if recordings is None else recordings
    with_erm = _with_erm(project, names)
    has_erm = bool(with_erm) and all(with_erm)
    table = project.ct.pd_funcs
    selected = [name for name in table.index if name in project.sel_functions]
    # Functions of segmentations run first, see RunController.
    selected.sort(key=lambda name: table.loc[name, "target"] != "FSMRI")
    analyzed, skipped, last = [], {}, {}
    for name in selected:
        try:
            analyzed.append(_analyze(project, name, has_erm))
        except ValueError as error:
            skipped[name] = str(error)
            continue
        last.update(dict.fromkeys(analyzed[-1].outputs, name))
    functions, sources, unavailable = [], {}, {}
    for function in analyzed:
        function.results = [
            key
            for key in function.outputs
            if key in DERIVATIVES and last[key] == function.name
        ]
        for key, required in function.inputs.items():
            if key in unavailable:
                problem = f"{unavailable[key]} is not exported, which computes its"
            elif key in sources:
                function.sources[key] = sources[key]
                continue
            elif key in DATASET_PORTS:
                if key != "erm" or has_erm:
                    function.sources[key] = ("", DATASET_PORTS[key])
                continue
            else:
                problem = "no selected function before it computes its"
            if required and function.reason is None:
                function.reason = f"{problem} input {key}"
        if function.reason is not None:
            try:
                _use_saved(project, function, names)
            except ValueError as error:
                skipped[function.name] = str(error)
                # Later functions must not use the data without its changes.
                unavailable |= dict.fromkeys(function.outputs, function.name)
                continue
        functions.append(function)
        for key in function.outputs:
            sources[key] = (function.node, key)
            unavailable.pop(key, None)
    if any(with_erm) and not has_erm:
        logger().warning(
            "Some recordings have no empty-room recording, so the nodes run without "
            "them for all recordings."
        )
    return functions, skipped


def result_nodes(functions):
    """Return the node which computes each data type last, as for DERIVATIVES."""
    return {
        key: function.output_node(key)
        for function in functions
        for key in function.results
    }


def _parameter_config(project, name, value):
    """Return the widget of a parameter with its current value as default."""
    if name == "n_jobs":
        return {"gui": "IntGui", "default": None, "none_select": True}
    table = project.ct.pd_params
    if name in table.index:
        row = {k: "" if pd.isna(v) else str(v) for k, v in table.loc[name].items()}
        try:
            # The value must be readable from text without changing it.
            if value is None or ast.literal_eval(repr(value)) == value:
                return _parameter(name, {**row, "default": repr(value)}) | {
                    "default": value
                }
        except (ValueError, SyntaxError):
            pass
    config = {"default": value}
    if isinstance(value, np.ndarray):
        config["gui"] = "ArrayGui"
    elif isinstance(value, bool):
        config["gui"] = "BoolGui"
    elif isinstance(value, (int, float)):
        config["gui"] = "IntGui" if isinstance(value, int) else "FloatGui"
        config |= {"min_val": min(-1000, value), "max_val": max(1000, value)}
    else:
        guis = {str: "StringGui", list: "ListGui", tuple: "TupleGui", dict: "DictGui"}
        config["gui"] = guis.get(type(value), "MultiTypeGui")
        config["none_select"] = value is None
    return config


def _ports(function, keys, apply_proj, *, inputs):
    """Return the metadata of inputs or outputs."""
    ports = {}
    for key in keys:
        port = {"accepted_ports": [key, *ALIASES.get(key, [])]}
        if inputs:
            port["optional"] = not function.inputs[key] or key not in function.sources
        if key in DERIVATIVES and key in IO_FUNCTIONS:
            port["read"], port["write"] = IO_FUNCTIONS[key]
            port["suffix"] = DERIVATIVES[key].suffix
            port["extension"] = DERIVATIVES[key].extension
            if key in ("epochs", "evoked"):
                port["read_kwargs"] = {"proj": bool(apply_proj)}
            if key in ("stcs", "stcs_morphed"):
                port["write_kwargs"] = {"ftype": "h5"}
        ports[key] = port
    return ports


def _node_config(project, function):
    apply_proj = project.parameters[project.p_preset].get("apply_proj")
    row = project.ct.pd_funcs.loc[function.name]
    parameters = {
        name: _parameter_config(project, name, value)
        for name, value in function.parameters.items()
    }
    if function.selects_condition:
        parameters["condition"] = {"gui": "ConditionGui", "default": []}
    return {
        "inputs": _ports(function, function.inputs, apply_proj, inputs=True),
        "parameters": parameters,
        "outputs": _ports(function, function.outputs, apply_proj, inputs=False),
        "category": "mne_pipeline_hd",
        "sub_category": row["group"] if isinstance(row["group"], str) else None,
        "plot": row["tab"] == "Plot",
    }


def plugin_name(project_name):
    """Return the name of the plugin of a project, a valid name of a module."""
    return "hd_" + (re.sub(r"\W+", "_", project_name, flags=re.ASCII).strip("_") or "x")


def write_plugin(
    project,
    functions,
    folder,
    recordings,
    mri_folders,
    event_ids,
    formats,
    name,
    *,
    daysback=None,
    progress,
):
    """Write a plugin for mne-nodes.

    Parameters
    ----------
    project : Project
        The project with the functions.
    functions : list of HDFunction
        The functions from ``selected_nodes``.
    folder : Path
        The new folder of the plugin, which is named like the plugin.
    recordings : dict
        The BIDSPath of each recording by its name.
    mri_folders : dict
        The new name of each FreeSurfer subject.
    event_ids : dict
        The event IDs of each recording by its name.
    formats : dict
        The number format of each recording and empty-room recording by its name.
    name : str | None
        The name of the project, or None to leave out its name and those of its
        recordings, e.g. for anonymization.
    daysback : int | None
        Anonymize saved results in the plugin, see ``export_derivatives``.
    progress : callable
        Is called with a text for each saved result.

    Returns
    -------
    config : Path
        The configuration file of the plugin.
    """
    folder.mkdir(parents=True)
    states = {}
    for recording, path in recordings.items():
        key = recording_key(path)
        mri = project.meeg_to_fsmri.get(recording)
        selected = project.sel_event_id.get(recording) or {}
        states[key] = {
            "name": recording if name is not None else key,
            "mri": None if mri in (None, "None") else mri_folders.get(mri, mri),
            "format": formats.get(recording),
            "erm_format": formats.get(project.meeg_to_erm.get(recording)),
            "bad_channels": list(project.meeg_bad_channels.get(recording, [])),
            "ica_exclude": project.meeg_ica_exclude.get(recording),
            "event_id": event_ids.get(recording, {}),
            "sel_event_id": (
                dict.fromkeys(selected) if isinstance(selected, list) else selected
            ),
        }
    settings = {
        "name": name or "",
        "preset": project.p_preset,
        "parameters": project.parameters[project.p_preset],
        "recordings": states,
        "has_erm": all(_with_erm(project, recordings)),
        "functions": {
            function.name: {
                "name": function.name,
                "target": function.target,
                "module": function.module,
                "package": function.package,
                "objects": function.objects,
                "inputs": list(function.inputs),
                "outputs": function.outputs,
                "selects_condition": function.selects_condition,
                "saved": (
                    {key: function.output_node(key) for key in function.outputs}
                    if function.reason is not None
                    else None
                ),
            }
            for function in functions
        },
    }
    script = _SCRIPT.replace("{name}", name or "")
    for function in functions:
        arguments = [*function.inputs, *function.parameters]
        arguments += ["condition"] if function.selects_condition else []
        signature = ", ".join(f"{argument}=None" for argument in arguments)
        original = getattr(import_module(function.module), function.name)
        doc = inspect.getdoc(original) or f"Run {function.name} of mne-pipeline-hd."
        if function.reason is not None:
            doc = (
                f"Return the results which {function.name} of mne-pipeline-hd saved, "
                f"because {function.reason}."
            )
        script += (
            f"\n\ndef {function.node}({signature}):\n"
            f"    {doc!r}\n"
            f"    return _run({function.name!r}, locals())\n"
        )
        if function.package is not None and function.reason is None:
            target = folder / "custom_packages" / function.package
            source = Path(inspect.getfile(original)).parent
            target.mkdir(parents=True, exist_ok=True)
            for file in source.glob("*.py"):
                shutil.copy2(file, target / file.name)
    saved = {
        key: function.output_node(key)
        for function in functions
        if function.reason is not None
        for key in function.outputs
    }
    if saved:
        root = folder / SAVED_FOLDER
        export_derivatives(
            project,
            root,
            root,
            recordings,
            saved,
            mri_folders,
            daysback=daysback,
            overwrite=True,
            progress=progress,
        )
    config = {"format_version": 1}
    config["hd_read_raw"] = {
        "parameters": {"path": {"gui": "PathGui", "default": ""}},
    }
    config |= {f.node: _node_config(project, f) for f in functions}
    (folder / f"{folder.name}.py").write_text(script, encoding="utf-8")
    for file, content in (("config", config), ("project", settings)):
        (folder / f"{folder.name}_{file}.json").write_text(
            json.dumps(content, indent=2, cls=TypedJSONEncoder), encoding="utf-8"
        )
    return folder / f"{folder.name}_config.json"
