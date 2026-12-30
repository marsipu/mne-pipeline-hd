"""Project-wide BIDS export dialog."""

from pathlib import Path

import mne
from qtpy import compat
from qtpy.QtCore import Qt, QTimer
from qtpy.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from mne_pipeline_hd.gui.gui_utils import (
    ErrorDialog,
    ExceptionTuple,
    WorkerDialog,
)
from mne_pipeline_hd.pipeline.bids import (
    DATASET_DESCRIPTION_FIELDS,
    BIDSRecording,
    bids_mapping_from_pattern,
    default_bids_mapping,
    infer_bids_sessions,
    validate_bids_mapping,
)
from mne_pipeline_hd.pipeline.bids_derivatives import (
    DERIVATIVES,
    available_derivatives,
    default_node,
    validate_derivatives,
)
from mne_pipeline_hd.pipeline.node_plugin import (
    computes_bem,
    result_nodes,
    selected_nodes,
)


class CheckBoxDelegate(QStyledItemDelegate):
    """Outline checkboxes, which are hardly visible in tables when unchecked."""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.data(Qt.CheckStateRole) is None:
            return
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        rect = option.widget.style().subElementRect(
            QStyle.SE_ItemViewItemCheckIndicator, option, option.widget
        )
        painter.save()
        painter.setPen(option.palette.text().color())
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(rect.adjusted(0, 0, -1, -1))
        painter.restore()


class DatasetDescriptionDialog(QDialog):
    """Edit optional dataset metadata without committing cancelled changes."""

    def __init__(self, parent, metadata):
        super().__init__(parent)
        self.setWindowTitle("BIDS dataset description")
        self.setModal(True)
        self.resize(600, 650)
        layout = QVBoxLayout(self)
        help_label = QLabel(
            "Optional metadata for the root dataset_description.json. "
            "For list fields, enter one item per line. Blank fields are omitted. "
            "A blank dataset name uses the export default. These entries are "
            "preserved even when anonymization is enabled; review them before sharing."
        )
        help_label.setWordWrap(True)
        layout.addWidget(help_label)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        panel = QWidget()
        form = QFormLayout(panel)
        self.fields = {}
        for key, (label, multiple) in DATASET_DESCRIPTION_FIELDS.items():
            value = metadata.get(key, [] if multiple else "")
            if multiple or key in ("acknowledgements", "how_to_acknowledge"):
                field = QPlainTextEdit()
                field.setMaximumHeight(85)
                field.setPlainText("\n".join(value) if multiple else value)
            else:
                field = QLineEdit(value)
            form.addRow(label + (" (one per line)" if multiple else ""), field)
            self.fields[key] = field
        scroll.setWidget(panel)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def metadata(self):
        result = {}
        for key, field in self.fields.items():
            text = (
                field.toPlainText()
                if isinstance(field, QPlainTextEdit)
                else field.text()
            ).strip()
            if text:
                result[key] = (
                    [line.strip() for line in text.splitlines() if line.strip()]
                    if DATASET_DESCRIPTION_FIELDS[key][1]
                    else text
                )
        return result


class BIDSExportDialog(QDialog):
    """Export a project as a BIDS dataset with a pipeline for mne-nodes.

    The tabs are the steps of the export: the recordings, the functions which become
    the pipeline, their saved results and the destination. The dialog is not modal, so
    that functions can be selected in the main window meanwhile.
    """

    def __init__(self, main_win):
        super().__init__(main_win)
        self.project = main_win.ct.pr
        self.dataset_description = {}
        self.setWindowTitle("Export project to BIDS and mne-nodes")
        self.select_buttons = []
        main_layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs)
        self._add_recordings()
        self._add_functions()
        self._add_derivatives()
        self._add_destination()
        self.export_button = QPushButton("Export project")
        self.export_button.clicked.connect(self._export)
        main_layout.addWidget(self.export_button)
        # The pipeline is exported by default, if there are functions for it.
        self.pipeline_wanted = True
        self.watershed_wanted = False
        self.copy_watershed.clicked.connect(self._watershed_clicked)
        self.export_functions.clicked.connect(self._pipeline_clicked)
        self.export_functions.setChecked(self.export_functions.isEnabled())
        # Several functions can change at once, e.g. those of a group.
        self.update_timer = QTimer(self)
        self.update_timer.setSingleShot(True)
        self.update_timer.setInterval(100)
        self.update_timer.timeout.connect(self._update_functions)
        self.resize(1000, 750)
        self.show()

    def _add_tab(self, title):
        """Add a tab for the next step and return its layout."""
        tab = QWidget()
        self.tabs.addTab(tab, f"{self.tabs.count() + 1}. {title}")
        return QVBoxLayout(tab)

    def _add_recordings(self):
        """Add the step to select recordings and MRIs with their BIDS labels."""
        recordings, mri_subjects = default_bids_mapping(self.project)
        layout = self._add_tab("Recordings")
        info = QLabel(
            "Export the checked original recordings and FreeSurfer reconstructions with "
            "T1 images, empty-room recordings, existing transforms and events from the "
            "active parameter preset. If recordings are unchecked, only empty-room "
            "recordings assigned to checked ones are exported. The selected event IDs "
            "become conditions of mne-nodes.\n"
            "Review the suggested labels below. Recordings sharing a participant MRI "
            "must use the same subject. Mark shared anatomy using Shared template "
            "to allow different subjects. Empty sessions are inferred at export from matching "
            "digitization points, falling back to measurement dates. Run may be empty."
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        pattern_layout = QHBoxLayout()
        self.filename_pattern = QLineEdit()
        self.filename_pattern.setPlaceholderText(
            "Filename pattern, e.g. {subject}_{session}_{task}_{run}"
        )
        pattern_layout.addWidget(self.filename_pattern)
        self.apply_pattern_button = QPushButton("Apply filename pattern")
        self.apply_pattern_button.clicked.connect(self._apply_pattern)
        pattern_layout.addWidget(self.apply_pattern_button)
        self.infer_sessions_button = QPushButton("Infer sessions")
        self.infer_sessions_button.clicked.connect(self._infer_sessions)
        pattern_layout.addWidget(self.infer_sessions_button)
        layout.addLayout(pattern_layout)
        pattern_help = QLabel(
            "Use {subject}, {session}, {task}, {run}, or Python regex named groups "
            r"such as (?P<run>\d+). Match the complete recording name shown below "
            "(not its path or the added -raw.fif suffix). Omitted groups keep current "
            "labels. Use Infer sessions to fill blank sessions from metadata in a "
            "background worker. Nonnumeric run labels are sorted within each subject/session/task "
            "and numbered from 1, skipping existing numeric runs. "
            "Subject changes also update assigned MRI labels. Unmatched rows stay "
            "unchanged and are reported. Matching rows must validate."
        )
        pattern_help.setWordWrap(True)
        layout.addWidget(pattern_help)
        self.pattern_status = QLabel()
        self.pattern_status.setWordWrap(True)
        self.pattern_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.pattern_status)
        self.tables = QSplitter(Qt.Horizontal)
        recordings_panel = QWidget(self)
        recordings_layout = QVBoxLayout(recordings_panel)
        recordings_layout.setContentsMargins(0, 0, 0, 0)
        recordings_layout.addWidget(QLabel("Recordings"))
        self.recordings = QTableWidget(len(recordings), 5)
        self.recordings.setHorizontalHeaderLabels(
            ["Recording", "Subject", "Session", "Task", "Run"]
        )
        for row, recording in enumerate(recordings):
            for column, value in enumerate(
                [
                    recording.name,
                    recording.subject,
                    recording.session,
                    recording.task,
                    recording.run,
                ]
            ):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setFlags(
                        (item.flags() & ~Qt.ItemIsEditable) | Qt.ItemIsUserCheckable
                    )
                    item.setCheckState(Qt.Checked)
                self.recordings.setItem(row, column, item)
        self.recordings.resizeColumnsToContents()
        self.recordings.setItemDelegate(CheckBoxDelegate(self.recordings))
        recordings_layout.addLayout(self._select_buttons(self.recordings))
        recordings_layout.addWidget(self.recordings)
        self.tables.addWidget(recordings_panel)
        mri_panel = QWidget(self)
        mri_layout = QVBoxLayout(mri_panel)
        mri_layout.setContentsMargins(0, 0, 0, 0)
        mri_layout.addWidget(
            QLabel("FreeSurfer segmentations (including unassigned MRIs)")
        )
        self.mris = QTableWidget(len(mri_subjects), 3)
        self.mris.setHorizontalHeaderLabels(
            ["FreeSurfer subject", "BIDS subject / template", "Shared template"]
        )
        for row, (mri, subject) in enumerate(mri_subjects.items()):
            item = QTableWidgetItem(mri)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.mris.setItem(row, 0, item)
            label_item = QTableWidgetItem(subject)
            self.mris.setItem(row, 1, label_item)
            shared_item = QTableWidgetItem()
            shared_item.setFlags(
                (shared_item.flags() & ~Qt.ItemIsEditable) | Qt.ItemIsUserCheckable
            )
            shared_item.setCheckState(Qt.Unchecked)
            shared_item.setToolTip(
                "Export once as tpl-<label>; allow different recording subjects."
            )
            self.mris.setItem(row, 2, shared_item)
        self.mris.resizeColumnsToContents()
        self.mris.setItemDelegate(CheckBoxDelegate(self.mris))
        mri_layout.addLayout(self._select_buttons(self.mris))
        mri_layout.addWidget(self.mris)
        self.tables.addWidget(mri_panel)
        self.tables.setStretchFactor(0, 2)
        self.tables.setStretchFactor(1, 1)
        layout.addWidget(self.tables, 1)

    def _add_destination(self):
        """Add the step to choose the destination and other options."""
        layout = self._add_tab("Destination")
        destination_layout = QHBoxLayout()
        self.destination = QLineEdit()
        self.destination.setPlaceholderText(
            "New, empty or existing BIDS destination directory"
        )
        destination_layout.addWidget(self.destination)
        browse = QPushButton("Browse")
        browse.clicked.connect(self._browse)
        destination_layout.addWidget(browse)
        layout.addLayout(destination_layout)
        self.overwrite = QCheckBox("Overwrite existing files")
        self.overwrite.setToolTip(
            "Replace files in an existing dataset that are also part of this export. "
            "If unchecked, they are kept and only missing files are added."
        )
        layout.addWidget(self.overwrite)
        self.delete_other_files = QCheckBox("Delete files not part of this export")
        self.delete_other_files.setToolTip(
            "Permanently delete files in an existing dataset that this export would "
            "not write, including other derivatives and unselected items. "
            "Hidden top-level entries such as .git are kept."
        )
        layout.addWidget(self.delete_other_files)
        self.copy_watershed = QCheckBox(
            "Copy watershed BEM with FreeSurfer segmentations"
        )
        self.copy_watershed.setToolTip(
            "Include the bem/watershed folder and the BEM surfaces "
            "(e.g. bem/inner_skull.surf) of each exported segmentation, "
            "if available. They are always copied if an exported function computes "
            "the BEM."
        )
        layout.addWidget(self.copy_watershed)

        self.description_button = QPushButton("Dataset description...")
        self.description_button.clicked.connect(self._edit_description)
        layout.addWidget(self.description_button)
        self.anonymize = QCheckBox("Anonymize electrophysiology metadata")
        layout.addWidget(self.anonymize)
        warning = QLabel(
            "Anonymization removes identifying electrophysiology metadata and shifts "
            "all recording dates together, including empty-room dates. It does NOT "
            "deface or anonymize MRI images or native FreeSurfer files. Review these "
            "files, event descriptions and BIDS labels before sharing the dataset."
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)
        layout.addStretch()

    def _add_functions(self):
        """Add the step to export the selected functions as a pipeline."""
        layout = self._add_tab("Functions")
        help_label = QLabel(
            "The functions selected in the main window become a pipeline of mne-nodes, "
            "with the parameters of the active preset. Their saved results count as "
            "computed, so select the functions and the preset which computed them "
            "before the export. mne-pipeline-hd must be installed together with "
            "mne-nodes to run the pipeline."
        )
        help_label.setWordWrap(True)
        layout.addWidget(help_label)
        self.export_functions = QCheckBox("Export the functions as a pipeline")
        self.export_functions.toggled.connect(self._functions_toggled)
        layout.addWidget(self.export_functions)
        self.no_functions = QLabel("No functions are selected in the main window.")
        layout.addWidget(self.no_functions)
        self.functions = QTableWidget(0, 3)
        self.functions.setHorizontalHeaderLabels(["Function", "In mne-nodes", "Reason"])
        self.functions.setEditTriggers(QTableWidget.NoEditTriggers)
        self.functions.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.functions, 1)
        self._fill_functions()

    def _fill_functions(self):
        """Show the functions selected in the main window."""
        functions, skipped = selected_nodes(self.project)
        self.nodes = result_nodes(functions)
        self.needs_bem = computes_bem(functions)
        self.export_functions.setEnabled(bool(functions))
        rows = [
            (
                function.name,
                "Node" if function.reason is None else "Node with its saved results",
                function.reason or "",
            )
            for function in functions
        ]
        rows += [(name, "Not exported", reason) for name, reason in skipped.items()]
        self.no_functions.setVisible(not rows)
        self.functions.setRowCount(len(rows))
        for row, texts in enumerate(rows):
            for column, text in enumerate(texts):
                self.functions.setItem(row, column, QTableWidgetItem(text))
        self.functions.resizeColumnsToContents()

    def functions_changed(self):
        """Update the functions soon after those in the main window changed."""
        self.update_timer.start()

    def _pipeline_clicked(self, checked):
        self.pipeline_wanted = checked

    def _watershed_clicked(self, checked):
        self.watershed_wanted = checked

    def _update_functions(self):
        """Update the functions and results, but keep what the user entered."""
        self.update_timer.stop()
        nodes = self.nodes if self.export_functions.isChecked() else {}
        self._fill_functions()
        if self.project.p_preset != self.preset:
            # Each preset has its own results.
            self._fill_derivatives()
            nodes = {}
        self.export_functions.blockSignals(True)
        self.export_functions.setChecked(
            self.pipeline_wanted and self.export_functions.isEnabled()
        )
        self.export_functions.blockSignals(False)
        self._update_nodes(nodes)

    def _add_derivatives(self):
        """Add the step to select saved results."""
        layout = self._add_tab("Saved results")
        self.derivatives = QTableWidget(0, 3)
        self.derivatives.setHorizontalHeaderLabels(
            ["Saved results", "Recordings", "Node in mne-nodes"]
        )
        self.derivatives.horizontalHeader().setStretchLastSection(True)
        self.derivatives.setItemDelegate(CheckBoxDelegate(self.derivatives))
        self.derivatives_help = QLabel()
        self.derivatives_help.setToolTip(
            "The suggested nodes are from the plugins simple-functions and "
            "mne-functions. Add the output for nodes with several outputs, "
            "e.g. tfr_morlet:power."
        )
        self.derivatives_help.setWordWrap(True)
        layout.addWidget(self.derivatives_help)
        layout.addLayout(self._select_buttons(self.derivatives))
        layout.addWidget(self.derivatives, 1)
        self._fill_derivatives()

    def _fill_derivatives(self):
        """Show the saved results of the active preset."""
        self.preset = self.project.p_preset
        counts = available_derivatives(self.project)
        self.derivatives.setRowCount(len(counts))
        for row, (key, count) in enumerate(counts.items()):
            item = QTableWidgetItem(DERIVATIVES[key].name)
            item.setData(Qt.UserRole, key)
            item.setFlags((item.flags() & ~Qt.ItemIsEditable) | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            count_item = QTableWidgetItem(f"{count} of {len(self.project.all_meeg)}")
            count_item.setFlags(count_item.flags() & ~Qt.ItemIsEditable)
            node_item = QTableWidgetItem(default_node(self.project, key))
            for column, cell in enumerate((item, count_item, node_item)):
                self.derivatives.setItem(row, column, cell)
        self.derivatives.resizeColumnsToContents()
        self.derivatives_help.setText(
            "mne-nodes finds saved results by the name of the node computing them. "
            "Results of the exported functions have their nodes already. For others, "
            "enter the node names of your own pipeline."
            if counts
            else "The active parameter preset has no saved results."
        )

    def _functions_toggled(self, checked):
        """Use the nodes of the exported functions for their saved results."""
        self._update_nodes({} if checked else self.nodes)

    def _update_nodes(self, previous):
        """Update the saved results whose nodes changed from the previous ones."""
        exported = self.export_functions.isChecked()
        # The export copies the surfaces for a node computing the BEM in any case.
        needs_bem = exported and self.needs_bem
        self.copy_watershed.setEnabled(not needs_bem)
        self.copy_watershed.setChecked(needs_bem or self.watershed_wanted)
        nodes = self.nodes if exported else {}
        for row in range(self.derivatives.rowCount()):
            item = self.derivatives.item(row, 0)
            key = item.data(Qt.UserRole)
            if nodes.get(key) == previous.get(key):
                continue
            self.derivatives.item(row, 2).setText(
                nodes.get(key) or default_node(self.project, key)
            )
            if (key in nodes) != (key in previous):
                item.setCheckState(Qt.Checked if key in nodes else Qt.Unchecked)

    def _selected_derivatives(self):
        """Return the node of each checked result."""
        return {
            self.derivatives.item(row, 0)
            .data(Qt.UserRole): self.derivatives.item(row, 2)
            .text()
            .strip()
            for row in range(self.derivatives.rowCount())
            if self.derivatives.item(row, 0).checkState() == Qt.Checked
        }

    def _select_buttons(self, table):
        """Create buttons to check or uncheck all rows of a table."""

        def select(state):
            for row in range(table.rowCount()):
                table.item(row, 0).setCheckState(state)

        layout = QHBoxLayout()
        for text, state in (("Select all", Qt.Checked), ("Select none", Qt.Unchecked)):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, state=state: select(state))
            layout.addWidget(button)
            self.select_buttons.append(button)
        layout.addStretch()
        return layout

    def _edit_description(self):
        self.description_dialog = DatasetDescriptionDialog(
            self, self.dataset_description
        )
        self.description_dialog.accepted.connect(self._description_accepted)
        self.description_dialog.open()

    def _description_accepted(self):
        self.dataset_description = self.description_dialog.metadata()

    def _browse(self):
        destination = compat.getexistingdirectory(self, "Choose BIDS directory")
        if destination:
            self.destination.setText(destination)

    def _mapping(self, selected=False):
        recordings = []
        for row in range(self.recordings.rowCount()):
            if selected and self.recordings.item(row, 0).checkState() != Qt.Checked:
                continue
            name = self.recordings.item(row, 0).text()
            subject, session, task, run = (
                self.recordings.item(row, column).text().strip()
                for column in range(1, 5)
            )
            recordings.append(BIDSRecording(name, subject, task, session, run))
        mri_subjects = {
            self.mris.item(row, 0).text(): self.mris.item(row, 1).text().strip()
            for row in range(self.mris.rowCount())
            if not selected or self.mris.item(row, 0).checkState() == Qt.Checked
        }
        return recordings, mri_subjects

    def _selected_only(self):
        """Return whether any recording or MRI is excluded from the export."""
        return any(
            table.item(row, 0).checkState() != Qt.Checked
            for table in (self.recordings, self.mris)
            for row in range(table.rowCount())
        )

    def _shared_mris(self):
        return frozenset(
            self.mris.item(row, 0).text()
            for row in range(self.mris.rowCount())
            if self.mris.item(row, 2).checkState() == Qt.Checked
        )

    def _apply_pattern(self):
        self.pattern_status.clear()
        recordings, mri_subjects = self._mapping()
        skipped = []
        try:
            recordings, mri_subjects = bids_mapping_from_pattern(
                self.project,
                recordings,
                mri_subjects,
                self.filename_pattern.text(),
                skipped_names=skipped,
                shared_mris=self._shared_mris(),
            )
        except ValueError as error:
            QMessageBox.warning(self, "Cannot apply filename pattern", str(error))
            return
        for row, recording in enumerate(recordings):
            for column, entity in enumerate(("subject", "session", "task", "run"), 1):
                self.recordings.item(row, column).setText(getattr(recording, entity))
        for row in range(self.mris.rowCount()):
            self.mris.item(row, 1).setText(mri_subjects[self.mris.item(row, 0).text()])
        self.pattern_status.setText(
            f"Applied pattern to {len(recordings) - len(skipped)} recordings. "
            + (f"Skipped (unchanged): {', '.join(skipped)}. " if skipped else "")
            + "Review labels before export."
        )

    def _infer_sessions(self):
        recordings, mri_subjects = self._mapping(selected=True)
        selected_only = self._selected_only()
        if all(recording.session for recording in recordings):
            self.pattern_status.setText("No blank sessions to infer.")
            return
        try:
            validate_bids_mapping(
                self.project,
                recordings,
                mri_subjects,
                allow_missing_sessions=True,
                allow_subset=selected_only,
                shared_mris=self._shared_mris(),
            )
        except ValueError as error:
            QMessageBox.warning(self, "Cannot infer sessions", str(error))
            return
        self.pattern_status.clear()
        self._set_inference_enabled(False)
        self.session_worker_dialog = WorkerDialog(
            self,
            self._infer_session_metadata,
            recordings=recordings,
            mri_subjects=mri_subjects,
            selected_only=selected_only,
            shared_mris=self._shared_mris(),
            title="Inferring BIDS sessions",
            return_exception=True,
        )
        self.session_worker_dialog.thread_finished.connect(self._sessions_finished)

    def _read_infos(self, names, worker_signals):
        data_path = Path(self.project.data_path)
        paths = {name: data_path / name / f"{name}-raw.fif" for name in names}
        try:
            from mne_nodes.backend.fif_header import read_fif_info
            from mne_nodes.backend.threads import map_threads
        except ImportError:
            # Not in released versions of mne-nodes yet, read one by one instead.
            infos = {}
            worker_signals.pgbar_max.emit(len(names))
            for number, (name, path) in enumerate(paths.items(), 1):
                worker_signals.pgbar_text.emit(f"Reading metadata: {name}")
                infos[name] = mne.io.read_info(path)
                worker_signals.pgbar_n.emit(number)
            return infos
        results = map_threads(
            lambda name: read_fif_info(paths[name]),
            names,
            worker_signals=worker_signals,
            text=lambda name: f"Reading metadata: {name}",
        )
        return dict(zip(names, results, strict=True))

    def _infer_session_metadata(
        self, recordings, mri_subjects, selected_only, shared_mris, worker_signals
    ):
        infos = self._read_infos(
            [recording.name for recording in recordings], worker_signals
        )
        worker_signals.pgbar_text.emit(
            "Grouping digitization points and measurement dates..."
        )
        derived = infer_bids_sessions(recordings, infos)
        validate_bids_mapping(
            self.project,
            derived,
            mri_subjects,
            allow_subset=selected_only,
            shared_mris=shared_mris,
        )
        worker_signals.pgbar_text.emit("Session inference complete.")
        return derived

    def _set_inference_enabled(self, enabled):
        for widget in (
            self.recordings,
            self.mris,
            self.apply_pattern_button,
            self.infer_sessions_button,
            self.export_button,
            *self.select_buttons,
        ):
            widget.setEnabled(enabled)

    def _sessions_finished(self, result):
        self._set_inference_enabled(True)
        if isinstance(result, ExceptionTuple):
            ErrorDialog(result, parent=self)
            return
        sessions = {recording.name: recording.session for recording in result}
        for row in range(self.recordings.rowCount()):
            name = self.recordings.item(row, 0).text()
            if name in sessions:
                self.recordings.item(row, 2).setText(sessions[name])
        self.pattern_status.setText(
            f"Session inference complete for {len(result)} recordings. Review labels before export."
        )

    def _confirm_deletion(self, destination):
        if not destination.is_dir() or not any(destination.iterdir()):
            return True
        answer = QMessageBox.question(
            self,
            "Delete other files?",
            f"All files in {destination} that are not part of this export will be "
            "permanently deleted, including other derivatives and unselected "
            "recordings or MRIs. Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def _export(self):
        if self.update_timer.isActive():
            self._update_functions()
        destination = self.destination.text().strip()
        if not destination:
            self.tabs.setCurrentIndex(3)
            QMessageBox.warning(self, "BIDS export", "Set a destination directory.")
            return
        recordings, mri_subjects = self._mapping(selected=True)
        selected_only = self._selected_only()
        try:
            validate_bids_mapping(
                self.project,
                recordings,
                mri_subjects,
                allow_missing_sessions=True,
                allow_subset=selected_only,
                shared_mris=self._shared_mris(),
            )
        except ValueError as error:
            self.tabs.setCurrentIndex(0)
            QMessageBox.warning(self, "Invalid BIDS labels", str(error))
            return
        derivatives = self._selected_derivatives()
        try:
            validate_derivatives(derivatives)
        except ValueError as error:
            self.tabs.setCurrentIndex(2)
            QMessageBox.warning(self, "Invalid nodes", str(error))
            return
        if self.delete_other_files.isChecked() and not self._confirm_deletion(
            Path(destination).expanduser()
        ):
            return
        self.export_button.setEnabled(False)
        self.worker_dialog = WorkerDialog(
            self,
            self.project.export_bids,
            destination=destination,
            recordings=recordings,
            mri_subjects=mri_subjects,
            anonymize=self.anonymize.isChecked(),
            dataset_description=dict(self.dataset_description),
            selected_only=selected_only,
            shared_mris=self._shared_mris(),
            overwrite=self.overwrite.isChecked(),
            delete_other_files=self.delete_other_files.isChecked(),
            copy_watershed=self.copy_watershed.isChecked(),
            derivatives=derivatives,
            export_functions=self.export_functions.isChecked(),
            title="Exporting project to BIDS",
            show_console=True,
            return_exception=True,
        )
        self.worker_dialog.thread_finished.connect(self._finished)

    def _finished(self, result):
        self.export_button.setEnabled(True)
        if isinstance(result, ExceptionTuple):
            ErrorDialog(result, parent=self)
        else:
            QMessageBox.information(
                self, "BIDS export complete", f"Dataset saved to {result}"
            )
