Exporting a project to BIDS and MNE-Nodes
=========================================

Choose **Export > Export project to BIDS and mne-nodes** to copy a project using
MNE-BIDS, together with its pipeline for MNE-Nodes. The tabs of the dialog are the
steps of the export:

#. **Recordings**: check the recordings and MRIs to export and review their labels.
#. **Functions**: the functions selected in the main window become a pipeline (see
   `Continuing in MNE-Nodes`_). Uncheck **Export the functions as a pipeline** to
   export only the dataset.
#. **Saved results**: check the results of the active parameter preset to export.
   Results of the exported functions are checked already.
#. **Destination**: choose the folder, what happens to existing files, and whether to
   anonymize the recordings.

The main window stays usable while the dialog is open. When you select or deselect
functions or change the parameter preset there, the dialog updates its functions and
their saved results. Changing the project closes it.

The source project is not modified. Select a new or empty destination directory,
or an existing BIDS dataset (see `Exporting into an existing dataset`_). The
destination is changed only after the complete export has been prepared.

The export WorkerDialog shows stage-based progress for reading recording
metadata, session/coordinate preparation, empty-room and participant recordings,
FreeSurfer reconstructions, transforms and final publication. Large individual
recordings or FreeSurfer directories can take time without advancing the bar;
progress counts completed work items, not bytes or estimated time.

Exporting into an existing dataset
----------------------------------

A destination that is not empty must contain a ``dataset_description.json``, and must
not contain the project or FreeSurfer source folders. Two independent options, both
off by default, control what happens to the files already in it:

* **Overwrite existing files** replaces files that are also part of this export.
  Otherwise they are kept and only missing files are added. Recordings which are
  completely exported already are then not copied again. This includes
  ``README`` and ``dataset_description.json``, so changed dataset-description
  entries only take effect with this option.
* **Delete files not part of this export** permanently deletes all files this
  export would not write, after a confirmation. This includes derivatives from other
  software, and unchecked recordings or MRIs.
  Hidden top-level entries such as ``.git`` or ``.bidsignore`` are kept, and
  linked directories are not followed. Otherwise all these files are kept.

``participants.tsv`` and ``*_scans.tsv`` are always merged row by row, so that they
list both kept and newly exported data. For entries in both tables the new values are
used only when overwriting; additional columns are preserved. Entries that are not
part of this export are removed only when deleting other files.

The complete export is prepared before any existing file is changed, so a failed
export leaves the existing dataset unchanged. An error while the prepared files are
moved into the dataset (for example a file opened by another program) can leave it
partially updated; repeat the export in this case. When labels were changed since the
last export, files with the previous labels remain unless other files are deleted.
Anonymization determines its date shift for each export, so relative timing between
kept and newly exported recordings may not be preserved.

Continuing in MNE-Nodes
-----------------------

Before the export, select the functions and the parameter preset which computed your
results in the main window. Each function becomes a node ``hd_<function>``, which runs
the unchanged function with the current parameters, event IDs, bad channels and
excluded ICA components. The exported results count as already computed by these nodes.

Open the pipeline ``code/mne-nodes/hd_<project>.json`` of the dataset in MNE-Nodes. If
it asks for the plugin, select the folder ``hd_<project>`` next to it. MNE-Pipeline-HD
must be installed in the same environment. In existing datasets, a number is added to
the names unless **Overwrite existing files** is checked.

* Functions which use other recordings with ``MEEG(...)`` become nodes of subjects. They
  get all recordings of the subject in the dataset, and all of these get the same
  result. Their saved results are not exported, since MNE-Pipeline-HD computes them for
  each recording, which can depend on the order.
* Functions for the whole project, e.g. comparisons of groups, become nodes of all
  selected groups. Functions which load another project are not exported.
* Nodes of subjects and all groups need a version of MNE-Nodes which provides them.
  Otherwise, and for other functions which can't run as nodes, the nodes return saved
  results which are exportable, also after you computed the data before them again. The
  same applies to functions which need the data of such functions.
* The selected groups become custom groups of MNE-Nodes, also in anonymized exports, and
  functions for groups become nodes of groups. They need a version of MNE-Nodes which
  provides ``current_group``. Files they write to the folder for grand averages are in
  ``derivatives/hd_<project>/grand_averages``.
* The basic functions for grand averages of evokeds, source estimates and label time
  courses average the recordings of each subject first, so that all subjects count
  equally. Turn off ``average_subjects`` to weight all recordings equally as
  MNE-Pipeline-HD does.
* If a function morphs to another segmentation, e.g. ``fsaverage``, this is exported as a
  shared template.
* If only some recordings have an empty-room recording, the nodes run without it.

The selected event IDs become conditions of MNE-Nodes. Recordings with different event
IDs or selections get different condition sets. Selections which are Python code can't
be converted and are reported.

Dataset description
-------------------

Click **Dataset description...** to edit the root ``dataset_description.json``
metadata in a child dialog: dataset name, authors, license, acknowledgements,
how to acknowledge, funding, ethics approvals, references/links and dataset DOI.
Enter one item per line in list fields such as authors and funding. Blank fields
are omitted; a blank name uses the project name, or ``Exported dataset`` when
anonymizing. **OK** retains edits for this export dialog; **Cancel** discards
them. These settings are not saved to the source project.

User-supplied metadata is preserved even for anonymized exports, so review it
before sharing. Derivative descriptions keep their automatically generated
metadata. The Python API accepts the same optional ``dataset_description``
dictionary using the keyword names from ``mne_bids.make_dataset_description``
(for example ``{"authors": ["First Author"], "data_license": "CC0"}``).

Review the editable subject, session, task and run labels for every recording.
Labels contain only ASCII letters and digits, without entity prefixes such as
``sub-``. Run numbers must be positive integers; session and run are optional.
Suggested numeric subject labels group recordings by their assigned FreeSurfer
MRI. Recordings sharing a participant MRI must share a BIDS subject. Explicitly
marked shared templates do not imply that recordings belong to the same participant.
Also review the subject
labels for FreeSurfer reconstructions, including MRIs not assigned to recordings.
The recording and FreeSurfer tables are displayed side-by-side with a draggable
divider.

Shared template anatomy
----------------------

Check **Shared template** on any FreeSurfer row to allow its assigned recordings
to have different BIDS subjects. No MRI names are special-cased, including
``fsaverage``. Mark templates before applying your filename pattern, which can
then derive recording subject labels independently. The adjacent editable label
is used as the template label and must contain only ASCII letters and digits.
When selected for export, each template is copied once to
``derivatives/freesurfer/tpl-<label>``. It is not written as a participant T1w
image in the raw dataset. Existing transform files remain recording-specific.
Ordinary participant MRIs retain the one-subject consistency checks; this
shared status is an explicit user choice, not inferred from folder names.
The Python API accepts ``shared_mris={"any MRI folder name"}`` on
``default_bids_mapping``, ``bids_mapping_from_pattern`` and ``project.export_bids``.

Automatic sessions
------------------

Leave session cells empty to infer them at export time, independently for each
BIDS subject:

* Recordings with matching digitization points belong to the same session, even
  if their measurement dates differ. This uses the same comparison as the
  coregistration-copy feature: corresponding point types, identifiers and
  coordinate frames must agree, with coordinates matching within one micrometre.
  Missing digitization is never treated as a match.
* For recordings without digitization, the measurement's calendar date is used.
  They join a digitization group on that date if it is unambiguous; otherwise
  recordings without digitization on the same date form their own session.
  Different digitizations remain separate even on the same date.
* Supplied session labels are never changed. A blank session inherits a unique
  supplied label in its metadata group. Otherwise groups receive numeric labels
  such as ``01``, ``02``, skipping supplied labels. Group numbering follows
  recording-name order, not table order. Actual dates are not used as labels,
  avoiding disclosure of original dates in anonymized exports.

If a recording has neither digitization nor a measurement date, or its metadata
matches multiple supplied sessions or multiple digitizations on the same date,
export fails explicitly and requests a manual session label. Inferred labels are
logged. Duplicate recording paths are checked again after inference; they are
not silently renumbered. The Python API performs the same inference.

When recordings in a subject/session have different exact digitization metadata
(including digitized versus non-digitized recordings), the exporter assigns
``acq-coords01``, ``acq-coords02``, etc. to distinguish their coordinate sidecars.
Matching setups share an acquisition label; recordings in a session with only
one setup need no acquisition label. This also applies to empty-room recordings
on the same date. Session labels are preserved, and coordinate files are never
overwritten to resolve conflicts. Transform filenames include these labels too.

Deriving labels from recording names
-----------------------------------

Enter a **Filename pattern** and click **Apply filename pattern** to populate the
tables automatically. Match the complete recording name as displayed in the
left-hand table, without its directory or the pipeline-added ``-raw.fif`` suffix.
For example, for ``012_visit1_rest_01`` use::

    {subject}_{session}_{task}_{run}

This yields subject ``012``, session ``visit1``, task ``rest`` and run ``01``.
The placeholders match ASCII letters and digits, including ``{run}``.
Other pattern text uses Python regular-expression syntax. For more control,
use named groups, including optional groups and regex quantifiers::

    (?P<subject>\d{3})_(?P<session>visit\d+)_(?P<task>rest|motor)_(?P<run>\d+)

The supported group names are ``subject``, ``session``, ``task`` and ``run``.
Entities omitted from the pattern retain their current labels. An optional
named group that does not participate in a match clears that entity.
For example, ``.*_run{run}`` updates only run labels.

Nonnumeric run labels are automatically converted to positive integers, for both
``{run}`` and ``(?P<run>...)``. Within each subject/session/task group, distinct
nonnumeric labels are sorted lexicographically (case-sensitive) and assigned the
lowest available numbers starting at 1. Existing numeric labels, including leading
zeros, are preserved and their numbers are skipped when assigning new ones.
For example, ``{subject}_{task}_{run}`` maps ``pp1a_256_a`` and ``pp1a_256_b``
to runs ``1`` and ``2``. If run ``01`` already exists in that group, ``a`` and
``b`` become ``2`` and ``3`` instead. Numbering is independent of table order and
restarts for each group; it depends on which labels are present, so a lone ``b``
becomes ``1``. Empty optional runs stay empty; numeric zero and invalid labels
remain errors. Repeated labels are not assigned distinct numbers to hide a
duplicate recording. Review the resulting numeric values before exporting.

Derived subject labels also update assigned FreeSurfer subjects; unassigned
MRIs retain their current labels. Conflicting subjects for a shared MRI,
duplicate BIDS recording labels, invalid labels, invalid regexes and unmatched
recording names are reported explicitly. Matching rows are updated while
unmatched rows keep their previous values; skipped names appear in the status
message. Invalid patterns or invalid matching labels still leave both tables
unchanged. Subject changes update assigned MRI labels, so unmatched recordings
sharing that MRI may need manual subject edits before export. Review or manually edit
the results before exporting; applying a pattern does not write any files.
Applying a pattern only parses names; it does not read recording files.
Click **Infer sessions** separately to populate blank session cells from metadata.
A background WorkerDialog shows which recording header is being read, progress,
and the digitization/date grouping phase while the GUI stays responsive.
Supplied sessions are preserved. Editing the tables, applying patterns and
exporting are disabled during inference. Session cells are updated together only
after successful inference and validation. Missing files or ambiguous metadata
leave both tables unchanged and display an error. Export still automatically
infers any sessions left blank.

Exported data
-------------

By default the entire project is exported. Uncheck recordings or FreeSurfer subjects
in the first column of the tables to exclude them. **Select all** and **Select none**
above each table change all of its rows.
Recording and FreeSurfer selections are independent: selecting a recording does
not force its MRI to be exported. Included MRIs must still have consistent BIDS
subject labels. If any recording is excluded, only empty-room recordings assigned to
included recordings are exported; otherwise all of them are.
Files of excluded items which already exist in the destination are kept, unless
**Delete files not part of this export** is enabled.
Unselected files are not opened or required to exist. Selecting only FreeSurfer
subjects is supported; an entirely empty selection is rejected. Session inference
also respects the selection. Regex application still
operates on all rows.

The export includes:

* All checked original MEG/EEG recordings. MNE-BIDS writes
  available recording metadata, annotations, channel information, digitization
  and participant information. Project bad-channel assignments are included.
  EEG/iEEG recordings stored as FIF are converted to BrainVision using pybv.
* Saved events from the **active parameter preset**, with the complete project
  event-ID mapping read directly at export time from
  ``_pipeline_scripts/meeg_event_id_<project-name>.json``, not the cached
  in-memory mapping or just labels selected for epoching. Save event-ID edits
  before exporting. A missing or invalid event-ID JSON file fails the export
  explicitly. Unlabelled event codes receive ``event/<code>`` descriptions.
* Original empty-room recordings, including unassigned recordings if no recording
  is excluded, under ``sub-emptyroom``. Measurement dates are required. Recordings sharing a date
  have distinct run numbers. Assigned recordings are linked through MNE-BIDS'
  ``AssociatedEmptyRoom`` metadata.
* Available ``mri/T1.mgz`` images as BIDS T1w images. These are reconstructed T1
  images; the exporter does not invent missing acquisition metadata or landmarks.
* Native FreeSurfer ``mri``, ``surf``, ``label``, ``stats`` and ``scripts``
  directories in ``derivatives/freesurfer/sub-<label>``. Pipeline source models,
  BEM solutions and other files outside these reconstruction directories are
  excluded, unless they are exported as saved results.
* Optionally the ``bem/watershed`` folder and the BEM surfaces ``brain.surf``,
  ``inner_skull.surf``, ``outer_skull.surf`` and ``outer_skin.surf`` in ``bem`` of
  each exported segmentation, with
  **Copy watershed BEM with FreeSurfer segmentations** (off by default, always on
  and grayed out if an exported function computes the BEM). The original
  FreeSurfer subject name at the start of the file names is replaced by the exported
  folder name, e.g. ``sub-001_inner_skull_surface``. Missing or
  unreadable BEM surfaces are created from the watershed folder. Segmentations
  without this folder are exported without it and a warning is logged.
* Existing recording-specific ``*-trans.fif`` files in
  ``derivatives/mne-nodes``, where MNE-Nodes finds them automatically, for example
  ``sub-001/ses-01/meg/sub-001_ses-01_task-rest_run-01_trans.fif``.
  These remain native MNE transforms, not a standardized BIDS transform format.
  In an existing dataset, **Overwrite existing files** also replaces transforms saved
  by MNE-Nodes for the same recordings. The ``dataset_description.json`` of an
  existing ``derivatives/mne-nodes`` folder is always kept.

* The saved results checked in the dialog, in ``derivatives/mne-nodes``. Dipoles,
  connectivity and grand averages can't be exported, and label time courses only with the
  Python API together with the functions.

Plots are not copied. Missing optional
events, T1 images or transforms are not generated. Missing original recordings
or registered FreeSurfer reconstructions fail the export explicitly.

Optional anonymization
----------------------

**Anonymize electrophysiology metadata** is off by default. When enabled,
MNE-BIDS removes identifying electrophysiology metadata and applies one shared
automatically determined date shift to all original and empty-room recordings,
preserving their relative timing. The shift is not stored in the exported dataset.

This is **not full dataset anonymization**: MRI images are not defaced, and native
FreeSurfer images, headers, scripts and logs are copied unchanged and can contain
identifying information. BIDS labels, annotations and event descriptions may
also identify participants. Review and sanitize these before sharing the dataset.

Python API
----------

``project.export_bids(destination, recordings=None, mri_subjects=None,
anonymize=False)`` exports the same data without opening the dialog. The keyword
arguments ``overwrite``, ``delete_other_files`` and ``copy_watershed`` (all ``False``
by default) correspond to the options described above; there is no confirmation
before deleting files. ``export_functions=True`` exports the selected functions, and
``derivatives`` maps the saved results to their nodes, e.g. those from
``mne_pipeline_hd.pipeline.node_plugin.result_nodes``. Use
``default_bids_mapping(project)`` from ``mne_pipeline_hd.pipeline.bids`` to obtain
editable ``BIDSRecording`` objects and the FreeSurfer-name-to-BIDS-subject mapping.

Exporting custom functions to MNE-Nodes
---------------------------------------

This command is independent of the export dialog. It rewrites some custom functions
into a path-loaded MNE-Nodes plugin, which doesn't need MNE-Pipeline-HD to run. The output directory must already exist and must not contain
the output files. For example, from a command prompt::

    python -m mne_pipeline_hd.pipeline.mne_nodes_export diss_funcs.py diss_funcs_functions.csv output --parameters diss_funcs_parameters.csv

The command reads the standard Pipeline-HD parameters first; repeat
``--parameters`` to add custom parameter CSV files, with later files taking
precedence. It creates ``diss_funcs.py`` and ``diss_funcs_config.json`` in the
output directory without changing the source. Load the JSON using **Plugins >
Load Plugin from Path** in MNE-Nodes. Review and test generated code and
install its imported dependencies before using it. Parameter defaults not
present in the supplied CSVs are taken from Pipeline-HD's default settings,
not the current project's parameter preset.

Direct supported ``meeg.load_*`` calls become inputs, and a matching
``meeg.save_*`` becomes an output. A simple raw/filtered selection becomes
one raw input: connect the desired recording rather than selecting it inside
the node. Recording names and bad-channel lists become explicit inputs;
modified bad-channel lists are returned. Simple CSV sidecars become DataFrame
inputs or outputs, rather than files written inside the function. Output
DataFrames represent the data at the original save point. Eligible local helper
functions are included in the exported source. Simple MRI label selection and
combination can also be exported with a list of labels as input and the
combined labels as output. Simple group plotting functions accept one list of
loaded data per recording plus a matching list of recording names, and return
the figure instead of saving it internally. Both lists must have equal lengths.

Other project state, complex or conditional I/O, most group functions, and
unsupported parameter widgets require manual migration. Each skipped function
is reported; the command exits with a nonzero status if any were skipped. For
the supplied ``diss_funcs`` example, most functions still need manual migration;
the exporter does not convert the entire package.

The Python API ``export_custom_functions(source, functions_csv, parameter_csvs,
destination)`` in ``mne_pipeline_hd.pipeline.mne_nodes_export`` returns the
exported names and a mapping of skipped names to reasons. Supply the standard
parameter CSV explicitly when calling the API.
