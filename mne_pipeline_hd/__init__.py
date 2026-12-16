"""
Authors: Martin Schulz <dev@mgschulz.de>
License: BSD 3-Clause
Github: https://github.com/marsipu/mne-pipeline-hd
"""

import os

# Use PySide6 like mne-nodes, even if other Qt bindings (e.g. PyQt5) are installed.
# A QT_API set by the user takes precedence.
os.environ.setdefault("QT_API", "pyside6")

# Keep reference to Qt-objects without parent for tests
# and to avoid garbage collection
_object_refs = {
    "welcome_window": None,
    "main_window": None,
    "plot_manager": None,
    "dialogs": dict(),
    "parameter_widgets": dict(),
    "color_tester": None,
}
