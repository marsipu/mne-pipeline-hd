"""Export of saved results to the derivatives folder of mne-nodes."""

import json
from datetime import UTC, datetime
from pathlib import Path

import mne
import numpy as np
import pytest
from mne_nodes.backend.bids_mapping import BIDSRecording
from mne_nodes.backend.dataset_profile import profile_path
from mne_nodes.backend.provenance import condition_paths

from mne_pipeline_hd.pipeline.bids import export_project_bids
from mne_pipeline_hd.pipeline.bids_derivatives import (
    available_derivatives,
    default_node,
    validate_derivatives,
)
from mne_pipeline_hd.pipeline.loading import FSMRI, MEEG

TRIALS = ["auditory", "Left visual"]


@pytest.fixture
def project(controller):
    """Project with a recording and some results, saved like by the functions."""
    project = controller.pr
    name, mri = "secret_recording", "secret_mri"
    project.all_meeg, project.all_fsmri = [name], [mri]
    project.meeg_to_fsmri = {name: mri}
    project.meeg_to_erm = {name: None}
    project.sel_event_id = {name: dict.fromkeys(TRIALS)}
    project.meeg_event_id = {name: {"auditory": 1, "Left visual": 2}}
    project.meeg_ica_exclude = {name: [1]}
    project.save()
    (Path(controller.subjects_dir) / mri / "bem").mkdir(parents=True)
    (Path(controller.subjects_dir) / mri / "surf").mkdir()

    info = mne.create_info(["Fp1", "Fp2", "C3", "C4", "O1", "O2"], 100, "eeg")
    raw = mne.io.RawArray(np.random.default_rng(0).normal(size=(6, 1000)) * 1e-6, info)
    raw.set_montage("standard_1020")
    raw.set_meas_date(datetime(2020, 1, 2, tzinfo=UTC))
    raw.info["subject_info"] = {"his_id": "secret"}
    raw.set_eeg_reference(projection=True)
    meeg, fsmri = MEEG(name, controller), FSMRI(mri, controller)
    meeg.save_raw(raw)
    meeg.save_filtered(raw)
    events = np.array([[200, 0, 1], [400, 0, 2], [600, 0, 1], [800, 0, 2]])
    epochs = mne.Epochs(raw, events, meeg.event_id, preload=True)
    # Like an ICA after applying the projection, which must not be repeated
    epochs.apply_function(lambda data: data + 1e-5)
    meeg.save_epochs(epochs)
    evokeds = [epochs[trial].average() for trial in TRIALS]
    for trial, evoked in zip(TRIALS, evokeds, strict=True):
        evoked.comment = trial
    meeg.save_evokeds(evokeds)
    meeg.save_power_tfr_average(
        [
            evoked.compute_tfr("morlet", freqs=[10.0, 20.0], n_cycles=1)
            for evoked in evokeds
        ]
    )
    meeg.save_psd_raw(raw.compute_psd())
    meeg.save_ica(mne.preprocessing.ICA(2, max_iter=1).fit(raw, verbose="ERROR"))
    sphere = mne.make_sphere_model("auto", "auto", raw.info)
    src = mne.setup_volume_source_space(pos=40.0, sphere=sphere)
    src[0]["subject_his_id"] = mri
    fsmri.save_source_space(src)
    forward = mne.make_forward_solution(raw.info, None, src, sphere)
    meeg.save_forward(forward)
    meeg.save_noise_covariance(mne.compute_raw_covariance(raw))
    meeg.save_inverse_operator(
        mne.minimum_norm.make_inverse_operator(
            raw.info, forward, meeg.load_noise_covariance(), depth=None, loose=1.0
        )
    )
    stc = mne.SourceEstimate(np.ones((4, 5)), [np.arange(2), np.arange(2)], 0, 0.1)
    meeg.save_source_estimates(dict.fromkeys(TRIALS, stc))
    return project


def _export(project, destination, derivatives, **kwargs):
    export_project_bids(
        project,
        destination,
        [BIDSRecording("secret_recording", "001", "rest", "01")],
        {"secret_mri": "001"},
        derivatives=derivatives,
        **kwargs,
    )
    folder = destination / "derivatives/mne-nodes/sub-001/ses-01/eeg"
    return lambda name: folder / f"sub-001_ses-01_task-rest_desc-{name}"


@pytest.mark.parametrize("anonymize", [False, True])
def test_export_derivatives(project, tmp_path, anonymize):
    counts = available_derivatives(project)
    assert counts == dict.fromkeys(
        (
            "raw_filtered",
            "epochs",
            "ica",
            "evoked",
            "psd_raw",
            "tf_power_average",
            "noise_cov",
            "src",
            "forward",
            "inverse",
            "stcs",
        ),
        1,
    )
    derivatives = {key: default_node(project, key) for key in counts}
    # A recording may have no results of a selected type.
    derivatives["events"] = "my_events"
    path = _export(project, tmp_path / "bids", derivatives, anonymize=anonymize)

    raw = mne.io.read_raw_fif(path("filterRaw_raw.fif"))
    epochs = mne.read_epochs(path("makeEpochs_epo.fif"))
    saved = MEEG("secret_recording", project.ct).epochs_path
    np.testing.assert_allclose(
        *(
            mne.read_epochs(file, proj=False).get_data()
            for file in (path("makeEpochs_epo.fif"), saved)
        ),
        atol=1e-9,
    )
    ica = mne.preprocessing.read_ica(path("ICAFit_ica.fif"))
    spectrum = mne.time_frequency.read_spectrum(path("RawComputePsd_spectrum.h5"))
    mne.read_cov(path("makeNoiseCovarianceEpochs_cov.fif"))
    assert ica.exclude == [1]
    for data in (raw, epochs, ica, spectrum):
        assert (data.info["meas_date"].year < 1925) == anonymize
        assert (data.info["subject_info"]["his_id"] == "secret") != anonymize

    # mne-nodes knows the subject by the name of its exported folder.
    src = mne.read_source_spaces(path("setupSourceSpace_src.fif"))
    forward = mne.read_forward_solution(path("getForwardSolution_fwd.fif"))
    inverse = mne.minimum_norm.read_inverse_operator(path("getInverseOperator_inv.fif"))
    for source_space in (src, forward["src"], inverse["src"]):
        assert source_space[0]["subject_his_id"] == "sub-001"

    for name, read in (
        ("computeEvoked_ave.fif", mne.read_evokeds),
        ("tfrMorletPower_tfr.h5", mne.time_frequency.read_tfrs),
        ("makeSourceEstimate_stc.h5", mne.read_source_estimate),
    ):
        files = condition_paths(path(name))
        assert list(files) == TRIALS
        node, _, ending = name.partition("_")
        assert files["auditory"] == path(f"{node}Auditory_{ending}")
        for trial, file in files.items():
            data = read(file)
            if name.startswith("computeEvoked"):
                assert [evoked.comment for evoked in data] == [trial]
            elif name.startswith("makeSource"):
                assert data.subject == "sub-001"
    assert not list(path("").parent.glob("*myEvents*"))
    profile = json.loads(profile_path(tmp_path / "bids").read_text())
    (condition_set,) = profile["conditions"]
    assert list(condition_set["conditions"]) == TRIALS
    assert condition_set["recordings"]["recordings"] == [
        "sub-001_ses-01_task-rest_eeg.vhdr"
    ]
    if anonymize:
        for file in path("").parent.iterdir():
            assert b"secret" not in file.read_bytes(), file


@pytest.mark.parametrize("overwrite", [False, True])
def test_existing_derivatives(project, tmp_path, overwrite):
    """Results of mne-nodes are only replaced as a whole and if requested."""
    derivatives = {"epochs": "make_epochs", "evoked": "compute_evoked"}
    destination = tmp_path / "bids"
    path = _export(project, destination, {})
    assert not path("").parent.exists()
    path = _export(project, destination, derivatives)
    epochs, sidecar = path("makeEpochs_epo.fif"), path("makeEpochs_epo.json")
    evoked = path("computeEvokedAuditory_ave.fif")
    epochs.unlink()
    sidecar.write_text(json.dumps({"MNENodes": {"Fingerprint": "of mne-nodes"}}))
    evoked.write_text("changed")
    other = path("other_epo.fif")
    other.write_text("other")
    profile = profile_path(destination)
    profile.write_text(profile.read_text().replace("{", '{"kept": 1,', 1))
    _export(
        project,
        destination,
        derivatives,
        overwrite=overwrite,
        delete_other_files=True,
    )
    # New data next to the old fingerprint would count as a verified result.
    assert epochs.exists() == overwrite
    assert ("Fingerprint" in sidecar.read_text()) != overwrite
    assert (evoked.read_bytes() == b"changed") != overwrite
    assert not other.exists()
    assert json.loads(profile.read_text())["kept"] == 1


def test_invalid_nodes():
    validate_derivatives({"epochs": "make_epochs", "epochs_eog": "make_epochs-1"})
    for nodes, message in (
        ({"epochs": "make_epochs", "epochs_eog": "make_epochs"}, "same file"),
        ({"epochs": " "}, "Enter the name"),
        ({"unknown": "node"}, "Unknown"),
    ):
        with pytest.raises(ValueError, match=message):
            validate_derivatives(nodes)
