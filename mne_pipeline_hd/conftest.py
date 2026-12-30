"""
Authors: Martin Schulz <dev@mgschulz.de>
License: BSD 3-Clause
Github: https://github.com/marsipu/mne-pipeline-hd
"""

from os import mkdir
from pathlib import Path

import mne
import pytest

from mne_pipeline_hd.gui.main_window import MainWindow
from mne_pipeline_hd.pipeline.controller import Controller
from mne_pipeline_hd.pipeline.pipeline_utils import _set_test_run


@pytest.fixture(autouse=True)
def mne_config(tmp_path_factory, monkeypatch):
    """Keep the MNE config of the user, since a controller sets SUBJECTS_DIR there."""
    monkeypatch.setenv("SUBJECTS_DIR", "")
    # Use datasets which are downloaded already.
    data_path = mne.get_config("MNE_DATA", str(Path.home() / "mne_data"))
    Path(data_path).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MNE_DATA", data_path)
    home = tmp_path_factory.mktemp("mne_home")
    monkeypatch.setenv("_MNE_FAKE_HOME_DIR", str(home))


@pytest.fixture
def controller(tmpdir):
    # Initialize testing-environment
    _set_test_run()
    # Create home-path
    home_path = tmpdir.join("TestHome")
    mkdir(home_path)
    # Create Controller
    ct = Controller(home_path, "test")

    return ct


@pytest.fixture
def main_window(controller, qtbot):
    mw = MainWindow(controller)
    qtbot.addWidget(mw)

    return mw
