"""Export of the selected functions as a plugin with a pipeline for mne-nodes."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import mne
import numpy as np
import pandas as pd
import pytest
from mne_nodes.backend.bids_mapping import BIDSRecording
from mne_nodes.backend.provenance import condition_paths

from mne_pipeline_hd.pipeline.bids import export_project_bids
from mne_pipeline_hd.pipeline.function_utils import RunController
from mne_pipeline_hd.pipeline.loading import MEEG
from mne_pipeline_hd.pipeline.node_plugin import (
    HAS_LEVELS,
    HDFunction,
    _run_order,
    result_nodes,
    selected_nodes,
)
from mne_pipeline_hd.pipeline.node_runner import _keep_shared_projs

NAME = "secret_recording"
TRIALS = {"auditory": None, "Left visual": None}
FUNCTIONS = [
    "filter_data",
    "eeg_reference_raw",
    "scale_raw",
    "epoch_raw",
    "shift_epochs",
    "estimate_noise_covariance",
    "get_evokeds",
    "compute_psd_raw",
    "average_psd",
    "tfr",
]
GROUP_FUNCTIONS = ["export_names", "grand_avg_evokeds"]
PROJECT_FUNCTIONS = ["compare_groups"]
CUSTOM = '''
def _scale(meeg, factor):
    raw = meeg.load_filtered()
    raw.apply_function(lambda data: data * factor, picks="eeg")
    meeg.save_filtered(raw)


def scale_raw(meeg, factor):
    """Scale the data of recordings with this name."""
    _scale(meeg, factor if meeg.name.startswith("secret") else 1)


def shift_epochs(meeg):
    """Change epochs after applying projections, like an ICA."""
    epochs = meeg.load_epochs()
    epochs.apply_function(lambda data: data + 1e-5, picks="eeg")
    meeg.save_epochs(epochs)


def average_psd(meeg):
    """Average the power spectrum with other recordings."""
    from mne_pipeline_hd.pipeline.loading import MEEG

    psd = meeg.load_psd_raw()
    psd._data = psd._data + 2 * MEEG(meeg.name, meeg.ct).load_psd_raw()._data
    meeg.save_psd_raw(psd)


def _collect(group):
    return {
        f"{group.name}-{meeg.name}-{evoked.comment}": evoked.nave
        for evokeds, meeg in _items(group)
        for evoked in evokeds
    }


def _items(group):
    items = []
    for evokeds, meeg in group.load_items(data_type="evoked"):
        items.append((evokeds, meeg))
    return items


def export_names(group):
    """Write a file with data of each recording."""
    import json
    from pathlib import Path

    Path(group.save_dir, "names.json").write_text(json.dumps(_collect(group)))


def compare_groups(ct):
    """Write a file with data of all selected groups."""
    import json
    from pathlib import Path

    from mne_pipeline_hd.pipeline.loading import Group

    data = {}
    for name in ct.pr.sel_groups:
        group = Group(name, ct)
        data[name] = len(_items(group))
    Path(ct.pr.save_dir_averages, "groups.json").write_text(json.dumps(data))
'''
# Runs the exported pipeline again in mne-nodes, without reusing any results
RUN = """
import sys
from pathlib import Path
from qtpy.QtWidgets import QApplication
app = QApplication([])
import mne_nodes
mne_nodes.gui_mode = False
from mne_nodes.backend import controller
controller.get_plugin_entry_points = list
from mne_nodes.backend.settings import Settings
settings = Settings()
settings.set("first_start", False)
settings.set("bids_root", Path(sys.argv[1]))
ct = controller.Controller(settings=settings)
ct.load_plugin_path(Path(sys.argv[3]))
ct.config_path = Path(sys.argv[4])
ct.deriv_root = Path(sys.argv[2])
from mne_nodes.gui.node.node_viewer import NodeViewer
viewer = NodeViewer(ct)
viewer.load_nodes(ct.get("node_config"))
from mne_nodes.backend.code_generation import CodeGenerator
sequence = viewer._runnable_sequence([viewer.input_node])
code = CodeGenerator(ct, sequence).code
Path(sys.argv[5]).write_text(code, encoding="utf-8")
"""


@pytest.fixture
def project(controller, monkeypatch, tmp_path):
    """Project whose results were computed by its selected functions."""
    project = controller.pr
    package = tmp_path / "packages" / "custom"
    package.mkdir(parents=True)
    (package / "custom_funcs.py").write_text(CUSTOM)
    monkeypatch.syspath_prepend(package)
    monkeypatch.delitem(sys.modules, "custom_funcs", raising=False)
    row = controller.pd_funcs.loc["eeg_reference_raw"].copy()
    row["module"], row["pkg_name"], row["func_args"] = "custom_funcs", "custom", ""
    rows = [
        row.to_frame(name).T for name in ("scale_raw", "shift_epochs", "average_psd")
    ]
    # Custom functions are listed last, but don't run last.
    group_row = row.copy()
    group_row["target"] = "Group"
    rows.append(group_row.to_frame("export_names").T)
    project_row = row.copy()
    project_row["target"] = "Other"
    rows.append(project_row.to_frame("compare_groups").T)
    controller.pd_funcs = pd.concat([controller.pd_funcs, *rows])

    project.all_meeg, project.sel_meeg = [NAME], [NAME]
    project.all_erm = ["empty"]
    project.meeg_to_fsmri, project.meeg_to_erm = {}, {NAME: "empty"}
    project.sel_event_id = {NAME: dict(TRIALS)}
    # Epochs only have the selected events.
    project.meeg_event_id = {NAME: {"auditory": 1, "Left visual": 2, "other": 3}}
    project.meeg_bad_channels = {NAME: ["C4"]}
    project.sel_functions = [
        *FUNCTIONS,
        *GROUP_FUNCTIONS,
        *PROJECT_FUNCTIONS,
        "source_estimate",
    ]
    project.all_groups = {"all": [NAME], "same": [NAME]}
    project.sel_groups = ["all", "same"]
    project.parameters[project.p_preset].update(
        lowpass=30.0,
        ch_types=["eeg", "mag"],
        t_epoch=(-0.2, 0.5),
        baseline=(-0.2, 0),
        reject={"eeg": 125e-6},
        flat=None,
        noise_cov_mode="Empty-Room",
        noise_cov_method="empirical",
        tfr_freqs=np.array([10.0, 20.0]),
        tfr_n_cycles=np.array([1.0, 2.0]),
        factor=2,
        n_jobs=1,
        enable_cuda=False,
    )
    project.save()
    info = mne.create_info(
        ["Fp1", "Fp2", "C3", "C4", "O1", "O2", "MEG1", "MEG2"],
        100,
        ["eeg"] * 6 + ["mag"] * 2,
    )
    scales = np.array([1e-5] * 6 + [1e-12] * 2)[:, None]
    for channel, scale in zip(info["chs"], scales[:, 0], strict=True):
        # The step between two values of 16-bit data
        channel["cal"] = scale / 1000
    for seed, name in enumerate(("empty", NAME)):
        data = np.random.default_rng(seed).normal(size=(8, 6000)) * scales
        raw = mne.io.RawArray(data, info.copy())
        raw.set_montage("standard_1020", on_missing="ignore")
        raw.set_meas_date(datetime(2020, 1, 2, tzinfo=UTC))
        # Data is rounded each time it is saved with 16 bits.
        file = tmp_path / f"{name}-raw.fif"
        raw.save(file, fmt="short")
        meeg = MEEG(name, controller)
        meeg.save_raw(mne.io.read_raw_fif(file, preload=True))
    # The empty-room recording is assigned to an object when it is created.
    meeg = MEEG(NAME, controller)
    onsets = np.arange(100, 5900, 100)
    meeg.save_events(
        np.column_stack([onsets, 0 * onsets, np.resize([1, 2, 3], len(onsets))])
    )
    run = RunController(controller)
    run.all_steps = [(NAME, name) for name in FUNCTIONS]
    run.start()
    assert not run.errors
    return project


def _python(script, folder, *arguments, fails=False):
    environment = {
        **os.environ,
        "MNENODES_SETTINGS_DIR": str(folder),
        "QT_QPA_PLATFORM": "offscreen",
        "MPLBACKEND": "agg",
    }
    process = subprocess.run(
        [sys.executable, str(script), *map(str, arguments)],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = process.stdout + process.stderr
    assert (process.returncode != 0) == fails, output[-6000:]
    return output


def test_exported_pipeline(project, tmp_path, caplog, monkeypatch):
    """mne-nodes accepts the results and computes the same ones with the plugin."""
    # Older versions of mne-nodes can't run functions for subjects or all groups.
    # Without its result, the data of the function before it is not the exported one.
    with monkeypatch.context() as patch:
        patch.setattr(f"{selected_nodes.__module__}.HAS_LEVELS", False)
        patch.setattr(f"{selected_nodes.__module__}._saved_path", lambda *_args: None)
        functions, skipped = selected_nodes(project)
        assert skipped["average_psd"] == "it uses other recordings or groups"
        assert skipped["compare_groups"] == "it runs for the whole project"
        assert "psd_raw" not in result_nodes(functions)

    functions, skipped = selected_nodes(project)
    assert [f.name for f in functions] == [
        *FUNCTIONS,
        *GROUP_FUNCTIONS,
        *(PROJECT_FUNCTIONS if HAS_LEVELS else ()),
    ]
    expected_skipped = {
        "source_estimate": "no selected function before it computes its input inverse",
    }
    if HAS_LEVELS:
        levels = {f.name: f.level for f in functions}
        assert levels["average_psd"] == "subject"
        assert levels["compare_groups"] == "all"
    else:
        expected_skipped["compare_groups"] = "it runs for the whole project"
    assert skipped == expected_skipped
    nodes = result_nodes(functions)
    # The last function changing the data computes the exported result.
    assert nodes["raw_filtered"] == "hd_scale_raw"
    assert nodes["tf_power_average"] == "hd_tfr:tf_power_average"

    destination = tmp_path / "bids"
    with caplog.at_level("INFO"):
        export_project_bids(
            project,
            destination,
            [BIDSRecording(NAME, "001", "rest", "01")],
            {},
            derivatives=nodes,
            export_functions=True,
        )
    assert f"{len(nodes)} exported results count as computed" in caplog.text
    assert "would compute these results again" not in caplog.text

    code = destination / "code" / "mne-nodes"
    script, settings = tmp_path / "run.py", tmp_path / "settings"
    settings.mkdir()
    script.write_text(RUN)
    computed = tmp_path / "computed"
    computed.mkdir()
    generated = tmp_path / "generated.py"
    pipeline = code / "hd_test.json"
    _python(
        script,
        settings,
        destination,
        computed,
        code / "hd_test" / "hd_test_config.json",
        pipeline,
        generated,
    )
    output = _python(generated, settings, fails=not HAS_LEVELS)

    if HAS_LEVELS:
        # Functions of groups get the data of all recordings and conditions.
        averages = destination / "derivatives" / "hd_test" / "grand_averages"
        trials = json.loads((averages / "names.json").read_text(encoding="utf-8"))
        # Both groups write this file, the last one replaces it.
        assert list(trials) == [f"same-{NAME}-{trial}" for trial in TRIALS]
        averaged = list(computed.rglob("*hdGrandAvgEvokeds*_ave.fif"))
        assert len(averaged) == 2 * len(TRIALS)
        groups = json.loads((averages / "groups.json").read_text(encoding="utf-8"))
        assert groups == {"all": 1, "same": 1}
    else:
        # Only the nodes of both groups fail, all others are compared below.
        assert f"with {2 * len(GROUP_FUNCTIONS)} errors" in output
        assert "groups of mne-pipeline-hd need a newer version of mne-nodes" in output
    # The result of a subject is not exported, but computed again.
    psd = next(computed.rglob("*hdAveragePsd*_spectrum.h5"))
    data = mne.time_frequency.read_spectrum(psd).get_data()
    expected = MEEG(NAME, project.ct).load_psd_raw().get_data()
    np.testing.assert_allclose(data, expected, rtol=1e-3)

    folder = Path("sub-001", "ses-01", "meg")
    exported = destination / "derivatives" / "mne-nodes" / folder
    prefix = "sub-001_ses-01_task-rest_desc-hd"
    for name, read in (
        ("ScaleRaw_raw.fif", lambda path: mne.io.read_raw_fif(path).get_data()),
        (
            "ShiftEpochs_epo.fif",
            lambda path: mne.read_epochs(path, proj=False).get_data(),
        ),
        ("EstimateNoiseCovariance_cov.fif", lambda path: mne.read_cov(path).data),
        ("GetEvokeds_ave.fif", lambda path: mne.read_evokeds(path)[0].data),
        (
            "TfrTfPowerAverage_tfr.h5",
            lambda path: mne.time_frequency.read_tfrs(path).data,
        ),
    ):
        path = exported / f"{prefix}{name}"
        again = computed / folder / path.name
        files = condition_paths(path)
        assert list(files) == (list(TRIALS) if "ave" in name or "tfr" in name else [])
        others = condition_paths(again) or {None: again}
        for condition, file in (files or {None: path}).items():
            data, expected = read(others[condition]), read(file)
            # Per channel, since those of MEG have much smaller values
            scale = np.abs(expected).max(axis=-1, keepdims=True)
            assert scale.all(), name
            np.testing.assert_allclose(
                data / scale, expected / scale, atol=2e-6, err_msg=name
            )


def test_run_order():
    """Custom functions run between the basic ones which need their data."""

    def function(name, inputs, outputs, package=None, target="MEEG"):
        inputs = dict.fromkeys(inputs.split(), True)
        return HDFunction(
            name, target, "", package, {}, inputs=inputs, outputs=outputs.split()
        )

    functions = [
        function("epochs", "raw_filtered events", "epochs"),
        function("cov", "epochs", "noise_cov"),
        function("forward", "src", "forward"),
        function("inverse", "noise_cov forward", "inverse"),
        function("stcs", "inverse evoked", "stcs"),
        function("ltc", "stcs src", "ltc"),
        function("src", "subject", "src", target="FSMRI"),
        # Reads the forward solution and changes the source space it was made from
        function("restrict", "forward", "forward src", "custom"),
        function("evokeds", "clean_epochs", "evoked", "custom"),
        function("clean", "epochs", "clean_epochs", "custom"),
        function("average", "noise_cov", "noise_cov", "custom"),
        function("scale", "noise_cov", "noise_cov", "custom"),
        function("events", "raw", "events", "custom"),
    ]
    names = [f.name for f in _run_order(functions)]
    assert sorted(names) == sorted(f.name for f in functions)
    for order in (
        ["src", "events", "epochs", "cov", "forward", "inverse", "stcs", "ltc"],
        ["cov", "average", "scale", "inverse"],
        ["forward", "restrict", "inverse"],
        ["epochs", "clean", "evokeds", "stcs"],
    ):
        assert [name for name in names if name in order] == order


def test_shared_projections():
    """The average of a subject has no projections of single recordings."""
    names = ["EEG1", "EEG2"]

    def covariance(*vectors):
        projs = [
            mne.Projection(
                active=True,
                data={
                    "nrow": 1,
                    "ncol": 2,
                    "row_names": None,
                    "col_names": names,
                    "data": np.array([vector]),
                },
            )
            for vector in vectors
        ]
        return mne.Covariance(np.eye(2), names, [], projs, 10)

    first, second = covariance([1.0, 0], [0, 1.0]), covariance([0.6, 0.8], [0, 1.0])
    average = first.copy()
    _keep_shared_projs(average, [{"noise_cov": first}, {"noise_cov": second}])
    assert average["projs"] == [second["projs"][1]]
    assert len(first["projs"]) == 2


def test_anonymized_functions(project, tmp_path):
    destination = tmp_path / "bids"
    export_project_bids(
        project,
        destination,
        [BIDSRecording(NAME, "001", "rest", "01")],
        {},
        anonymize=True,
        export_functions=True,
    )
    for file in (destination / "code").rglob("*.json"):
        assert NAME not in file.read_text(encoding="utf-8"), file
    settings = json.loads(
        (destination / "code/mne-nodes/hd_export/hd_export_project.json").read_text()
    )
    assert list(settings["recordings"]) == ["sub-001_ses-01_task-rest"]
