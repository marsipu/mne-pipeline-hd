"""Create a pipeline of mne-nodes from the nodes of an exported plugin.

mne-nodes only reuses saved results if the history stored with them equals its current
pipeline. The history depends on all nodes, parameters and connections, so mne-nodes
itself creates it here. It runs in a process of its own with temporary settings, since
it would change those of the user otherwise.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mne_pipeline_hd.pipeline.pipeline_utils import logger


def create_pipeline(
    bids_root, config, pipeline, functions, recordings, exported, groups=None
):
    """Write a pipeline file and mark exported results as results of its nodes.

    Parameters
    ----------
    bids_root : Path
        The exported dataset.
    config : Path
        The configuration file of the plugin.
    pipeline : Path
        The pipeline file to write.
    functions : list of HDFunction
        The functions from ``node_plugin.selected_nodes``.
    recordings : list of BIDSPath
        The recordings to select in the pipeline.
    exported : set of Path
        The files of results written by this export. The history of others is kept.
    groups : dict | None
        The BIDSPaths of the recordings of each group by its name.

    Returns
    -------
    result : dict
        The number of results mne-nodes accepts as up to date (``current``) and the
        names of nodes with other results (``other``).
    """
    from mne_pipeline_hd.pipeline.node_plugin import saved_outputs

    saved = saved_outputs(functions)
    nodes = [
        {
            "name": function.node,
            "sources": function.sources,
            # Data which later functions change is only saved in its last version.
            "saved": saved[function.node],
            "selects_condition": function.selects_condition,
        }
        for function in functions
    ]
    task = {
        "bids_root": str(bids_root),
        "config": str(config),
        "pipeline": str(pipeline),
        "nodes": nodes,
        "subject_nodes": [f.node for f in functions if f.level == "subject"],
        "recordings": [path.basename for path in recordings],
        "exported": [str(path) for path in exported],
        "groups": {
            name: [path.basename for path in paths]
            for name, paths in (groups or {}).items()
        },
    }
    with TemporaryDirectory(prefix="mne-nodes-", ignore_cleanup_errors=True) as temp:
        settings = Path(temp) / "settings"
        settings.mkdir()
        task_file, result_file = Path(temp) / "task.json", Path(temp) / "result.json"
        task_file.write_text(json.dumps(task), encoding="utf-8")
        environment = {
            **os.environ,
            "MNENODES_SETTINGS_DIR": str(settings),
            "QT_QPA_PLATFORM": "offscreen",
            # mne-nodes must not change the MNE-Python config of the user.
            "_MNE_FAKE_HOME_DIR": temp,
        }
        process = subprocess.run(
            [sys.executable, "-m", __name__, str(task_file), str(result_file)],
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if not result_file.is_file():
            logger().error(process.stderr)
            raise RuntimeError(
                "mne-nodes could not create the pipeline: "
                + (process.stderr.strip().splitlines() or ["unknown error"])[-1]
            )
        return json.loads(result_file.read_text(encoding="utf-8"))


def _write_history(report, exported):
    """Add the history mne-nodes expects to the files of an exported result."""
    from mne_nodes.backend.io import TypedJSONEncoder
    from mne_nodes.backend.provenance import _plain, condition_paths, sidecar_path

    paths = condition_paths(report.path) or {None: report.path}
    # The result itself has no data if it has files per condition.
    if not {Path(path) for path in paths.values()} <= exported:
        return
    for path in paths.values():
        sidecar = sidecar_path(path)
        fields = json.loads(sidecar.read_text(encoding="utf-8"))
        # Encoded like mne-nodes does it, so that both are equal when they are read.
        fields.setdefault("MNENodes", {}).update(
            Function=report.node,
            ProcessingHistory=_plain(report.expected),
            UnverifiedSources=[],
        )
        sidecar.write_text(
            json.dumps(fields, indent=1, cls=TypedJSONEncoder), encoding="utf-8"
        )


def _build(task):
    """Create the pipeline with mne-nodes, see ``create_pipeline``."""
    import mne_nodes
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    mne_nodes.gui_mode = False
    from mne_nodes.backend import controller as backend
    from mne_nodes.backend.conditions import condition_entry
    from mne_nodes.backend.selection_analysis import inspect_selection_history
    from mne_nodes.backend.settings import Settings
    from mne_nodes.gui.node.node_viewer import GraphState, NodeViewer

    # Only the plugin of the project is needed.
    backend.get_plugin_entry_points = list
    settings = Settings()
    settings.set("first_start", False)
    settings.set("bids_root", Path(task["bids_root"]))
    pipeline = Path(task["pipeline"])
    ct = backend.Controller(settings=settings)
    # It would be loaded otherwise.
    pipeline.unlink(missing_ok=True)
    ct.new_config(pipeline)
    ct.set("name", pipeline.stem)
    ct.ensure_deriv_root(interactive=False)
    ct.load_plugin_path(Path(task["config"]))

    viewer = NodeViewer(ct)
    dataset = viewer.add_input_node()
    recordings = [
        path
        for path in ct.available_recordings()
        if path.basename in task["recordings"]
    ]
    datatypes = sorted({path.datatype for path in recordings})
    entries = [
        condition_entry(condition_set.name, name)
        for condition_set in ct.condition_sets()
        for name in condition_set.conditions
    ]
    nodes = {}
    for info in task["nodes"]:
        name = info["name"]
        if info["selects_condition"]:
            ct.set_parameter("condition", entries, name)
        node = nodes[name] = viewer.add_function_node(name)
        for key, (source, output) in info["sources"].items():
            outputs = datatypes if output == "recording" else [output]
            for port in outputs:
                (nodes[source] if source else dataset).output(
                    port_name=port
                ).connect_to(node.input(port_name=key))
        node.set_saved_outputs(info["saved"])
    viewer.auto_layout_nodes()
    viewer._set_graph_state(GraphState.LOADED)
    ct.set_selected_recordings(recordings)
    if task["groups"]:
        # The dataset can have groups of other projects.
        existing = ct.get("custom_groups")
        names = {
            (
                f"{name} ({pipeline.stem})"
                if existing.get(name, members) != members
                else name
            ): members
            for name, members in task["groups"].items()
        }
        ct.set("custom_groups", {**existing, **names})
        ct.set("group_by", "custom")
        ct.set("selected_inputs", {**ct.get("selected_inputs"), "custom": list(names)})
    app.processEvents()

    history = viewer._history_nodes()
    exported = {Path(path) for path in task["exported"]}
    for report in inspect_selection_history(ct, history, recordings):
        # Those after nodes for subjects used other data, see node_plugin.result_nodes.
        used = {entry["Node"] for entry in report.expected}
        if report.exists and used.isdisjoint(task["subject_nodes"]):
            _write_history(report, exported)
    reports = inspect_selection_history(ct, history, recordings)
    viewer.store_graph()
    ct.save_config()
    return {
        "current": sum(report.state == "current" for report in reports),
        "other": sorted(
            {
                f"{report.node}: {report.state}"
                for report in reports
                if report.state not in ("current", "missing")
            }
        ),
    }


if __name__ == "__main__":
    _task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    _result = _build(_task)
    Path(sys.argv[2]).write_text(json.dumps(_result), encoding="utf-8")
    # Skips the destruction of Qt objects in random order.
    os._exit(0)
