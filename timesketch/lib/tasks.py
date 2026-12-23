# Copyright 2015 Google Inc. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Celery task for processing Plaso storage files."""

from hashlib import sha1
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from typing import Optional
from urllib.parse import urlparse
import yaml
import prometheus_client

from celery import chain
from celery import group
from celery import signals
from flask import current_app
from opensearchpy.exceptions import NotFoundError
from opensearchpy.exceptions import RequestError
from sqlalchemy import create_engine
from timesketch.app import configure_logger
from timesketch.app import create_celery_app
from timesketch.lib import datafinder
from timesketch.lib import errors
from timesketch.lib.analyzers import manager
from timesketch.lib.analyzers.dfiq_plugins.manager import DFIQAnalyzerManager
from timesketch.lib.datastores.opensearch import OpenSearchDataStore
from timesketch.lib.definitions import METRICS_NAMESPACE
from timesketch.lib.utils import read_and_validate_csv
from timesketch.lib.utils import read_and_validate_jsonl
from timesketch.lib.utils import send_email
from timesketch.models import db_session
from timesketch.models.sketch import Analysis
from timesketch.models.sketch import AnalysisSession
from timesketch.models.sketch import SearchIndex
from timesketch.models.sketch import Sketch
from timesketch.models.sketch import Timeline
from timesketch.models.sketch import InvestigativeQuestionApproach
from timesketch.models.sketch import InvestigativeQuestionConclusion
from timesketch.models.user import User

# Metrics definitions
METRICS = {
    "worker_csv_jsonl_runs": prometheus_client.Counter(
        "worker_csv_jsonl_runs",
        "Number of times the run_csv_jsonl task has been run",
        namespace=METRICS_NAMESPACE,
    ),
    "worker_mapping_increase": prometheus_client.Gauge(
        "worker_mapping_increase",
        "Number of times a mapping increase is requested",
        ["index_name", "timeline_id"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_mapping_increase_limit_exceeded": prometheus_client.Counter(
        "worker_mapping_increase_limit_exceeded",
        "Number of times the OpenSearch mapping increase ran into the upper limit",
        ["index_name"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_files_parsed": prometheus_client.Counter(
        "worker_files_parsed",
        "Number of files parsed by the worker task",
        ["source_type"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_events_added": prometheus_client.Gauge(
        "worker_events_added",
        "Number of events added by the worker parsing task",
        ["index_name", "timeline_id", "source_type"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_import_errors": prometheus_client.Counter(
        "worker_import_errors",
        "Number of errors during the import",
        ["index_name", "error_type"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_run_time": prometheus_client.Summary(
        "worker_run_time_seconds",
        "Runtime of the worker task in seconds",
        ["index_name", "timeline_id", "source_type"],
        namespace=METRICS_NAMESPACE,
    ),
    "worker_index_not_ready_errors": prometheus_client.Counter(
        "worker_index_not_ready_errors",
        "Number of times the IndexNotReadyError was triggered",
        ["index_name", "timeline_id", "source_type"],
        namespace=METRICS_NAMESPACE,
    ),
}

# To be able to determine plaso's version.
try:
    import plaso
    from plaso.storage import factory as plaso_storage_factory
except ImportError:
    plaso = None
    plaso_storage_factory = None


logger = logging.getLogger("timesketch.tasks")
celery = create_celery_app()


PLASO_MINIMUM_VERSION = 20260720


# pylint: disable=unused-argument
@signals.after_setup_logger.connect
def setup_loggers(*args, **kwargs):
    """Configure the logger."""
    configure_logger()


def get_import_errors(error_container: dict, index_name: str, total_count: int):
    """Returns a string with error message or an empty string if no errors.

    Args:
      error_container: dict with error messages for each index.
      index_name: string with the search index name.
      total_count: integer with the total amount of events indexed.
    """
    if index_name not in error_container:
        return ""

    index_dict = error_container[index_name]
    error_list = index_dict.get("errors", [])

    if not error_list:
        return ""

    error_count = len(error_list)

    error_types = index_dict.get("types")
    error_details = index_dict.get("details")

    if error_types:
        top_type = error_types.most_common()[0][0]
        for error_type in error_types:
            METRICS["worker_import_errors"].labels(
                index_name=index_name, error_type=error_type
            ).inc(error_types.get(error_type, 0))
    else:
        top_type = "Unknown Reasons"

    if error_details:
        top_details = error_details.most_common()[0][0]
    else:
        top_details = "Unknown Reasons"

    if total_count is None:
        total_count = 0

    if not top_type:
        top_type = "Unknown Reasons"
    if not top_details:
        top_details = "Unknown Reasons"

    return (
        "{:d} out of {:d} events imported. Most common error type "
        'is "{:s}" with the detail of "{:s}"'
    ).format(total_count - error_count, total_count, top_type, top_details)


class SqlAlchemyTask(celery.Task):
    """An abstract task that runs on task completion."""

    abstract = True

    def after_return(self, *args, **kwargs):
        """Close the database session on task completion."""
        db_session.remove()
        super().after_return(*args, **kwargs)


# pylint: disable=unused-argument
@signals.worker_process_init.connect
def init_worker(**kwargs):
    """Create new database engine per worker process."""
    url = celery.conf.get("SQLALCHEMY_DATABASE_URI")
    engine_options = celery.conf.get("SQLALCHEMY_ENGINE_OPTIONS", {})
    # Ensure pool_pre_ping is enabled by default.
    if "pool_pre_ping" not in engine_options:
        engine_options["pool_pre_ping"] = True
    engine = create_engine(url, future=True, **engine_options)
    db_session.configure(bind=engine)


def _close_index(index_name, data_store, timeline_id):
    """Helper function to close an index if it is not used somewhere else.
    Args:
        index_name: String with the OpenSearch index name.
        data_store: Instance of opensearch.OpenSearchDataStore.
        timeline_id: ID of the timeline the index belongs to.
    """
    indices = SearchIndex.query.filter_by(index_name=index_name).all()
    for index in indices:
        for timeline in index.timelines:
            if timeline.get_status.status in ("closed", "deleted", "archived"):
                continue

            if timeline.id != timeline_id:
                return

    try:
        data_store.client.indices.close(index=index_name)
    except NotFoundError:
        logger.error(
            "Unable to close index: {:s} - index not " "found".format(index_name)
        )


def _set_timeline_status(timeline_id: int, status: Optional[str] = None):
    """Sets the status for a timeline and its related search index.

    This helper function updates the status of a timeline based on the status of its
    data sources. The automatic status determination follows a specific logic:
    - If all data sources have a "fail" status, the timeline is set to "fail".
    - If any data source is in a "processing" state, the timeline is set to
      "processing".
    - Otherwise, if all data sources are "ready" or a mix of "ready" and "fail", the
      timeline is set to "ready".

    It can also accept an optional status string to override the automatic status
    calculation. After updating the timeline's status, it commits the changes to
    the database and refreshes the corresponding search index. The refresh is
    attempted up to five times with a one-second delay between retries to account
    for potential delays in index creation. If the new status is "ready," it
    triggers any associated analyzers.

    Args:
        timeline_id: The unique integer ID of the timeline to update.
        status: An optional string to set the timeline's status to.
                Valid values are "ready", "processing", or "fail". If not provided,
                the status is determined automatically.
    """
    timeline = Timeline.get_by_id(timeline_id)
    if not timeline:
        logger.warning("Cannot set status: No such timeline")
        return

    list_datasources_status = [
        datasource.get_status for datasource in timeline.datasources
    ]

    if not status:
        logger.debug(
            "Calculating status for timeline %d based on datasources: %s",
            timeline_id,
            str(list_datasources_status),
        )
        status = ""
        if len(set(list_datasources_status)) == 1 and "fail" in list_datasources_status:
            status = "fail"
        else:
            if "processing" in list_datasources_status:
                status = "processing"
            else:
                status = "ready"

    timeline.set_status(status)
    # Commit changes to database
    db_session.add(timeline)
    db_session.commit()

    sketch_id = timeline.sketch.id if timeline.sketch else 0

    logger.debug(
        "Status for timeline (ID: %d) in sketch (ID: %d) set to %s",
        timeline.id,
        sketch_id,
        status,
    )

    # Refresh the index so it is searchable for the analyzers right away.
    if status == "ready":
        if not timeline.searchindex:
            logger.error(
                "Timeline (ID: %d) has no associated search index.", timeline_id
            )
            return
        datastore = OpenSearchDataStore()
        # Retry refreshing the index a few times if it fails.
        index_name = timeline.searchindex.index_name
        for i in range(5):
            try:
                datastore.client.indices.refresh(index=index_name)
                break  # Success
            except Exception as e:  # pylint: disable=broad-except
                if i == 4:  # Last attempt
                    logger.error(
                        "Unable to refresh index: %s in sketch (ID: %d). "
                        "Gave up after 5 attempts. Error: %s",
                        index_name,
                        sketch_id,
                        str(e),
                        exc_info=True,
                    )
                else:
                    # Show error message for attempts 0-4 only if debug is enabled
                    logger.debug(
                        "Attempt %d to refresh index %s in sketch (ID: %d) failed: %s",
                        i + 1,
                        index_name,
                        sketch_id,
                        str(e),
                    )
                    time.sleep(1)  # Wait a second before retrying

    # If status is set to ready, check for analyzers to execute.
    if timeline.get_status.status == "ready":
        analyzer_manager = DFIQAnalyzerManager(sketch=timeline.sketch)
        sessions = analyzer_manager.trigger_analyzers_for_timelines(
            timelines=[timeline]
        )
        if sessions:
            logger.info(
                "Executed %d analyzers on the new timeline (ID: %d) "
                "in sketch (ID: %d)",
                len(sessions),
                timeline.id,
                sketch_id,
            )


def _set_datasource_status(timeline_id, file_path, status, error_message=None):
    """Set the status and optional error message on the datasource for a timeline.

    Args:
        timeline_id (int): Primary key ID of the timeline.
        file_path (str): File path on disk for the datasource.
        status (str): Status string to set (e.g. 'fail', 'ready').
        error_message (str, optional): Error message to record on failure.

    Raises:
        KeyError: If no timeline or datasource with the given file path is found.
    """
    timeline = Timeline.get_by_id(timeline_id)
    if not timeline:
        raise KeyError(f"No timeline found with ID: {timeline_id}")

    for datasource in timeline.datasources:
        if datasource.get_file_on_disk == file_path:
            datasource.set_status(status)
            if error_message:
                datasource.set_error_message(error_message)
            _set_timeline_status(timeline_id, status)
            return

    raise KeyError(
        f"No datasource found in timeline {timeline_id} with file_path: {file_path}"
    )


def _set_datasource_total_events(timeline_id, file_path, total_file_events):
    """Set the total file events on the datasource for a given timeline.

    Args:
        timeline_id (int): Primary key ID of the timeline.
        file_path (str): File path on disk for the datasource.
        total_file_events (int): Total event count to record.

    Raises:
        KeyError: If no datasource with the given file path is found in the
            timeline.
    """
    timeline = Timeline.get_by_id(timeline_id)
    if not timeline:
        raise KeyError(f"No timeline found with ID: {timeline_id}")
    for datasource in timeline.datasources:
        if datasource.get_file_on_disk == file_path:
            datasource.set_total_file_events(total_file_events)
            return
    raise KeyError(f"No datasource found in the timeline with file_path: {file_path}")


def _get_index_task_class(file_extension):
    """Get correct index task function for the supplied file type.

    Args:
        file_extension (str): File type based on filename extension.

    Returns:
        A task function.

    Raises:
        KeyError if no task class can be found.
    """
    if file_extension == "plaso":
        index_class = run_plaso
    elif file_extension in ["csv", "jsonl", "json"]:
        index_class = run_csv_jsonl
    else:
        raise KeyError(f"No task that supports {file_extension:s}")
    return index_class


# pylint: disable=too-many-arguments
def build_index_pipeline(
    file_path: str = "",
    events: str = "",
    timeline_name: str = "",
    index_name: str = "",
    file_extension: str = "",
    sketch_id: Optional[int] = None,
    only_index: bool = False,
    timeline_id: Optional[int] = None,
    headers_mapping: Optional[dict] = None,
    delimiter: str = ",",
    plaso_event_filter: str = "",
):
    """Build a pipeline for index and analysis.

    Args:
        file_path: The full path to a file to upload, either a file_path or
            or events need to be defined.
        events: String with the event data, either file_path or events
            needs to be defined.
        timeline_name: Name of the timeline to create.
        index_name: Name of the index to index to.
        file_extension: The file extension of the file.
        sketch_id: The ID of the sketch to analyze.
        only_index: If set to true then only indexing tasks are run, not
            analyzers. This is to be used when uploading data in chunks,
            we don't want to run the analyzers until all chunks have been
            uploaded.
        timeline_id: Optional ID of the timeline object this data belongs to.
        headers_mapping: list of dicts containing:
                         (i) target header we want to replace [key=target],
                         (ii) source header we want to insert [key=source], and
                         (iii) def. value if we add a new column [key=default_value]
        delimiter: Delimiter to use. Default uses ","
        plaso_event_filter: filter string for Plaso files.

    Returns:
        Celery chain with indexing task (or single indexing task) and analyzer
        task group.
    """
    if not (file_path or events):
        raise RuntimeError("Unable to upload data, missing either a file or events.")
    index_task_class = _get_index_task_class(file_extension)
    index_task = None
    sketch_analyzer_chain = None
    searchindex = SearchIndex.query.filter_by(index_name=index_name).first()

    if file_extension in {"csv", "jsonl", "json"}:
        # passing the extra argument: headers_mapping
        index_task = index_task_class.s(
            file_path,
            events,
            timeline_name,
            index_name,
            file_extension,
            timeline_id,
            headers_mapping,
            delimiter,
        )
    elif file_extension == "plaso":
        index_task = index_task_class.s(
            file_path,
            events,
            timeline_name,
            index_name,
            file_extension,
            timeline_id,
            plaso_event_filter,
        )
    else:
        # This should have been caught by _get_index_task_class. But adding this
        # here again to make the linter happy.
        raise KeyError(f"No task that supports {file_extension:s}")

    # TODO: Check if a scenario is set or an investigative question
    # is in the sketch, and then enable data finder on the newly
    # indexed data.
    if only_index:
        return index_task

    if sketch_id:
        sketch_analyzer_chain, _ = build_sketch_analysis_pipeline(
            sketch_id, searchindex.id, user_id=None
        )

    # If there are no analyzers just run the indexer.
    if not sketch_analyzer_chain:
        return index_task

    if sketch_analyzer_chain:
        return chain(index_task, run_sketch_init.s(), sketch_analyzer_chain)

    if current_app.config.get("ENABLE_EMAIL_NOTIFICATIONS"):
        return chain(index_task, run_email_result_task.s())

    return chain(index_task)


def _create_question_conclusion(
    user_id: int, approach_id: str, analysis_results: str, analysis: Analysis
):
    """Creates a QuestionConclusion for a user and approach.

    Args:
        user_id: (int) The user ID.
        approach_id: (str) The approach ID.
        analysis_results: (str) The analysis results.
        analysis: (timesketch.models.sketch.Analysis) The actual conclusion of
                  the analysis.

    Returns:
        InvestigativeQuestionConclusion: A QuestionConclusion object or None.
    """
    approach = InvestigativeQuestionApproach.get_by_id(approach_id)
    if not approach:
        logging.error("No approach with ID '%s' found.", str(approach_id))
        return None

    if not analysis_results:
        logging.error(
            "Can't create an InvestigativeQuestionConclusion without any "
            "conclusion or analysis_results provided."
        )
        return None

    # TODO: (jkppr) Parse the analysis_results and extract added stories,
    # searches, graphs, aggregations and add to the object!
    question_conclusion = InvestigativeQuestionConclusion(
        conclusion=analysis_results,
        investigativequestion_id=approach.investigativequestion_id,
        automated=True,
    )
    question_conclusion.analysis.append(analysis)
    db_session.add(question_conclusion)
    db_session.commit()

    return question_conclusion if question_conclusion else None


def build_sketch_analysis_pipeline(
    sketch_id,
    searchindex_id,
    user_id,
    analyzer_names=None,
    analyzer_kwargs=None,
    analyzer_force_run=False,
    timeline_id=None,
    include_dfiq=False,
    approach_id=None,
):
    """Build a pipeline for sketch analysis.

    If no analyzer_names is passed in then we assume auto analyzers should be
    run and get this list from the configuration. Parameters to the analyzers
    can be passed in to this function, otherwise they will be taken from the
    configuration. Either default kwargs for auto analyzers or defaults for
    manually run analyzers.

    Args:
        sketch_id (int): The ID of the sketch to analyze.
        searchindex_id (int): The ID of the searchindex to analyze.
        user_id (int): The ID of the user who started the analyzer.
        analyzer_names (list): List of analyzers to run.
        analyzer_kwargs (dict): Arguments to the analyzers.
        analyzer_force_run (bool): If true then force the analyzer to run.
        timeline_id (int): Optional int of the timeline to run the analyzer on.
        include_dfiq (bool): If trie then include dfiq analyzers in the task.
        approach_id (int): Optional ID of the approach triggering the analyzer.

    Returns:
        A tuple with a Celery group with analysis tasks or None if no analyzers
        are enabled and an analyzer session ID.
    """
    tasks = []
    if not analyzer_names:
        analyzer_names = current_app.config.get("AUTO_SKETCH_ANALYZERS", [])
        if not analyzer_kwargs:
            analyzer_kwargs = current_app.config.get("AUTO_SKETCH_ANALYZERS_KWARGS", {})

    # Exit early if no sketch analyzers are configured to run.
    if not analyzer_names:
        return None, None

    if not analyzer_kwargs:
        analyzer_kwargs = current_app.config.get("ANALYZERS_DEFAULT_KWARGS", {})

    if user_id:
        user = User.get_by_id(user_id)
    else:
        user = None

    sketch = Sketch.get_by_id(sketch_id)
    analysis_session = AnalysisSession(user=user, sketch=sketch)
    db_session.add(analysis_session)

    analyzers = manager.AnalysisManager.get_analyzers(analyzer_names, include_dfiq)
    for analyzer_name, analyzer_class in analyzers:
        base_kwargs = analyzer_kwargs.get(analyzer_name, {})
        searchindex = SearchIndex.get_by_id(searchindex_id)

        timeline = None
        if timeline_id:
            timeline = Timeline.get_by_id(timeline_id)

        if not timeline:
            timeline = Timeline.query.filter_by(
                sketch=sketch, searchindex=searchindex
            ).first()

        additional_kwargs = analyzer_class.get_kwargs()
        if isinstance(additional_kwargs, dict):
            additional_kwargs = [additional_kwargs]

        kwargs_list = list(additional_kwargs) if additional_kwargs else []

        if base_kwargs:
            if isinstance(base_kwargs, list):
                kwargs_list.extend(base_kwargs)
            else:
                kwargs_list.append(base_kwargs)

        if not kwargs_list:
            kwargs_list = [{}]

        # Create a hash of the analyzer arguments to compare with later analyzer
        # executions if the analyzer arguments / config changed.
        kwargs_list_hash = sha1(
            json.dumps(kwargs_list, sort_keys=True).encode("utf-8")
        ).hexdigest()

        if not analyzer_force_run:
            skip_analysis = False
            for past_analysis in timeline.analysis:
                if (
                    (past_analysis.analyzer_name == analyzer_name)
                    and (past_analysis.get_status.status == "DONE")
                    and (past_analysis.created_at > timeline.updated_at)
                ):
                    for attribute in past_analysis.get_attributes:
                        if attribute.value == kwargs_list_hash:
                            skip_analysis = True
                            break
                    if skip_analysis:
                        break

            if skip_analysis:
                continue

        for kwargs in kwargs_list:
            analysis = Analysis(
                name=analyzer_name,
                description=analyzer_name,
                analyzer_name=analyzer_name,
                parameters=json.dumps(kwargs),
                user=user,
                sketch=sketch,
                timeline=timeline,
                approach_id=approach_id,
            )
            analysis.add_attribute(name="kwargs_hash", value=kwargs_list_hash)
            analysis.set_status("PENDING")
            db_session.add(analysis)
            analysis_session.analyses.append(analysis)
            db_session.commit()

            tasks.append(
                run_sketch_analyzer.s(
                    sketch_id,
                    analysis.id,
                    analyzer_name,
                    timeline_id=timeline_id,
                    **kwargs,
                )
            )
    # Commit the analysis session to the database.
    if len(analysis_session.analyses) > 0:
        db_session.add(analysis_session)
        db_session.commit()

    if current_app.config.get("ENABLE_EMAIL_NOTIFICATIONS"):
        tasks.append(run_email_result_task.s(sketch_id))

    if not tasks:
        return None, None

    return chain(tasks), analysis_session


@celery.task(track_started=True)
def run_sketch_init(index_name_list):
    """Create sketch init Celery task.

    This task is needed to enable chaining of index analyzers and sketch
    analyzer task groups. In order to run the sketch analyzers after indexing
    this task needs to execute before any sketch analyzers.

    Args:
        index_name_list: List of index names.

    Returns:
        List with first entry of index_name_list.
    """
    if isinstance(index_name_list, str):
        index_name_list = [index_name_list]
    return index_name_list[:1][0]


@celery.task(track_started=True)
def run_email_result_task(index_name: str, sketch_id: Optional[int] = None):
    """Create email Celery task.

    This task is run after all sketch analyzers are done and emails
    the result of all analyzers to the user who imported the data.

    Args:
        index_name: An index name.
        sketch_id: A sketch ID (optional).

    Returns:
        Email sent status.
    """
    # We need to get a fake request context so that url_for() will work.
    with current_app.test_request_context():
        searchindex = SearchIndex.query.filter_by(index_name=index_name).first()
        sketch = None

        try:
            to_username = searchindex.user.username
        except AttributeError:
            logger.warning("No user to send email to.")
            return ""

        if sketch_id:
            sketch = Sketch.get_by_id(sketch_id)

        subject = f"Timesketch: [{searchindex.name:s}] is ready"

        # TODO: Use jinja templates.
        body = "Your timeline [{:s}] has been imported and is ready.".format(
            searchindex.name
        )

        if sketch:
            view_urls = sketch.get_view_urls()
            view_links = []
            for view_url, view_name in iter(view_urls.items()):
                view_links.append(f'<a href="{view_url:s}">{view_name:s}</a>')

            body = body + f"<br><br><b>Sketch</b><br>{sketch.external_url:s}"

            analysis_results = searchindex.description.replace("\n", "<br>")
            body = body + f"<br><br><b>Analysis</b>{analysis_results:s}"

            if view_links:
                body = body + "<br><br><b>Views</b><br>" + "<br>".join(view_links)

        try:
            send_email(subject, body, to_username, use_html=True)
        except RuntimeError as e:
            return repr(e)

    return f"Sent email to {to_username:s}"


@celery.task(track_started=True)
def run_sketch_analyzer(
    index_name: str,
    sketch_id: int,
    analysis_id: int,
    analyzer_name: str,
    timeline_id: Optional[int] = None,
    **kwargs,
):
    """Create a Celery task for a sketch analyzer.

    Args:
        index_name: Name of the datastore index.
        sketch_id: ID of the sketch to analyze.
        analysis_id: ID of the analysis.
        analyzer_name: Name of the analyzer.
        timeline_id: Int of the timeline this analyzer belongs to.
        **kwargs: Keyword arguments for the analyzer.

    Returns:
      Name (str) of the index.
    """
    analyzer_class = manager.AnalysisManager.get_analyzer(analyzer_name)
    try:
        analyzer = analyzer_class(
            sketch_id=sketch_id,
            index_name=index_name,
            timeline_id=timeline_id,
            **kwargs,
        )
    except Exception:  # pylint: disable=broad-except
        analysis = Analysis.get_by_id(analysis_id)
        result = traceback.format_exc()
        if analysis:
            analysis.set_status("ERROR")
            analysis.result = result
            db_session.add(analysis)
            db_session.commit()

        logger.error(
            "Unable to initialize analyzer %s (ID:%d): %s",
            analyzer_name,
            analysis_id,
            result,
        )
        raise

    result = analyzer.run_wrapper(analysis_id)
    logger.info("[%s] result: %s", analyzer_name, result)
    if hasattr(analyzer_class, "IS_DFIQ_ANALYZER") and analyzer_class.IS_DFIQ_ANALYZER:
        analysis = Analysis.get_by_id(analysis_id)
        user_id = analysis.user.id
        approach_id = analysis.approach_id
        question_conclusion = _create_question_conclusion(
            user_id, approach_id, result, analysis
        )
        if question_conclusion:
            logger.info(
                '[{:s}] added a conclusion to dfiq: "{:s}"'.format(
                    analyzer_name, question_conclusion.investigativequestion.name
                )
            )
    return index_name


@celery.task(track_started=True, base=SqlAlchemyTask)
def run_plaso(
    file_path: str,
    events: str,
    timeline_name: str,
    index_name: str,
    source_type: str,
    timeline_id: int,
    plaso_event_filter: str = "",
) -> Optional[str]:
    """Create a Celery task for processing Plaso storage file.

    Args:
        file_path: Path to the plaso file on disk.
        events: String with event data, invalid for plaso files.
        timeline_name: Name of the Timesketch timeline.
        index_name: Name of the datastore index.
        source_type: Type of file, csv or jsonl.
        timeline_id: ID of the timeline object this data belongs to.
        plaso_event_filter: Filter string for Plaso files.

    Raises:
        RuntimeError: If the function is called using events, plaso
            is not installed or is of unsupported version.
        DataIngestionError: If the searchindex can't be created.
        ImportError: If the searchindex can't be created.
        NameError: If the searchindex can't be created.
        UnboundLocalError: If the searchindex can't be created.
        RequestError: If the searchindex can't be created.
        IndexNotReadyError: If the searchindex isn't ready.
        DatastoreConnectionError: If the opensearch connection isn't available.
        subprocess.CalledProcessError: If the psort command fails.
        Exception: For any other unexpected errors during processing.

    Returns:
        Name (str) of the index or None in case of an error
    """
    time_start = time.time()
    timeline = Timeline.get_by_id(timeline_id)
    sketch_id = timeline.sketch_id if timeline else None

    # Pre-validation checks for Plaso availability and version.
    error_message = None
    if not plaso:
        error_message = (
            "Plaso isn't installed, unable to continue processing plaso files"
        )
    else:
        try:
            plaso_version = int(plaso.__version__)
            if plaso_version < PLASO_MINIMUM_VERSION:
                error_message = (
                    f"Plaso version is out of date (installed version: "
                    f"{plaso_version:d}, please upgrade to a version that is "
                    f"{PLASO_MINIMUM_VERSION:d} or later)"
                )
        except (ValueError, TypeError) as e:
            error_message = (
                f"Plaso version could not be parsed (installed version: "
                f"{getattr(plaso, '__version__', 'unknown')}, error: {e}), please "
                f"ensure it is {PLASO_MINIMUM_VERSION:d} or later"
            )

    if error_message:
        if sketch_id:
            error_message = f"[Sketch ID: {sketch_id:d}] {error_message}."
        else:
            error_message = f"{error_message}."

        try:
            _set_datasource_status(
                timeline_id, file_path, "fail", error_message=error_message
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error("Failed to set datasource status: %s", e)
        raise RuntimeError(error_message)

    if events:
        raise RuntimeError("Plaso uploads need a file, not events.")

    # Read event count from Plaso storage file
    try:
        if sketch_id:
            logger.info(
                "[Sketch ID: %s] Reading event count from %s for index %s",
                sketch_id,
                file_path,
                index_name,
            )
        else:
            logger.info(
                "Reading event count from %s for index %s", file_path, index_name
            )
        storage_reader = (
            plaso_storage_factory.StorageFactory.CreateStorageReaderForFile(file_path)
        )
        if not storage_reader:
            raise RuntimeError(f"Unable to open Plaso storage reader for {file_path}")

        try:
            total_file_events = storage_reader.GetNumberOfAttributeContainers("event")
        finally:
            storage_reader.Close()

        if total_file_events is None:
            raise RuntimeError(f"Unable to read event containers from {file_path}")
        logger.info(
            "Finished reading event count (%d) from %s", total_file_events, file_path
        )
    except Exception as e:  # pylint: disable=broad-except
        # Mark the searchindex and timelines as failed and exit the task
        error_msg = traceback.format_exc()
        _set_datasource_status(timeline_id, file_path, "fail", error_message=error_msg)
        logger.error(
            "Error importing Plaso file (%s): %s\n%s", file_path, str(e), error_msg
        )
        raise

    mappings = None
    mappings_file_path = current_app.config.get("PLASO_MAPPING_FILE", "")
    if os.path.isfile(mappings_file_path):
        try:
            with open(mappings_file_path, "r", encoding="utf-8") as mfh:
                mappings = json.load(mfh)

                if not isinstance(mappings, dict):
                    raise RuntimeError(
                        "Unable to create mappings, the mappings are not a "
                        "dict, please look at the file: {:s}".format(mappings_file_path)
                    )
        except (json.JSONDecodeError, OSError):
            logger.error("Unable to read in mapping", exc_info=True)
    try:
        opensearch = OpenSearchDataStore()
        connection = opensearch.client.transport.get_connection()
        parsed_url = urlparse(connection.host)
        opensearch_server = parsed_url.hostname
        opensearch_port = connection.port

    except errors.DatastoreConnectionError as e:
        error_msg = f"Failed to connect to OpenSearch for Plaso import: {e}"
        _set_datasource_status(timeline_id, file_path, "fail", error_message=error_msg)
        logger.critical(error_msg, exc_info=True)
        raise

    searchindex = SearchIndex.query.filter_by(index_name=index_name).first()

    try:
        os_index_name = opensearch.create_index(
            index_name=index_name, mappings=mappings
        )
        if searchindex and os_index_name:
            searchindex.set_status("ready")
            db_session.add(searchindex)
            db_session.commit()
    except errors.DataIngestionError as e:
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        raise
    except errors.IndexNotReadyError as e:
        # This triggers if the index does not return a good state.
        METRICS["worker_index_not_ready_errors"].labels(
            index_name=index_name, timeline_id=timeline_id, source_type=source_type
        ).inc()
        logger.error("Unable to create index [%s]: %s", index_name, str(e))
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        searchindex.set_status("fail")
        raise
    except (RuntimeError, ImportError, NameError, UnboundLocalError, RequestError) as e:
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        raise

    except Exception as e:  # pylint: disable=broad-except
        # Mark the searchindex and timelines as failed and exit the task
        error_msg = traceback.format_exc()
        logger.error("Error (%s): %s\n%s", file_path, str(e), error_msg)
        try:
            # Closing the db session here ensures we use a fresh connection from
            # the pool when we try to write the fail status into the DB!
            db_session.remove()
        except Exception as db_err:  # pylint: disable=broad-except
            # If the db is so broken we can't even close the session, log it!
            logger.error(
                "Failed to remove broken db_session: %s", db_err, exc_info=True
            )

        try:
            _set_datasource_status(
                timeline_id, file_path, "fail", error_message=error_msg
            )
        except Exception as db_err:  # pylint: disable=broad-except
            # If we still can't write to DB (e.g. DB server is down), log it!
            logger.critical("Could not update timeline status to failed: %s", db_err)
        return None

    if not opensearch.client.indices.exists(index=index_name):
        error_msg = (
            f"Index '{index_name}' for timeline ID [{timeline_id}] "
            f"and file [{file_path}] does not exist, aborting."
        )
        logger.critical(error_msg)
        raise RuntimeError(error_msg)

    logger.info(
        "Index timeline (ID: %d) [%s] to index [%s] (source: %s)",
        timeline_id,
        file_path,
        index_name,
        source_type,
    )

    _set_datasource_total_events(timeline_id, file_path, total_file_events)
    _set_datasource_status(timeline_id, file_path, "processing")

    try:
        psort_path = current_app.config["PSORT_PATH"]
    except KeyError:
        psort_path = "psort.py"
    resolved_psort_path = shutil.which(psort_path) or psort_path

    if resolved_psort_path.endswith(".py"):
        cmd = [
            sys.executable,
            resolved_psort_path,
        ]
    else:
        cmd = [
            resolved_psort_path,
        ]

    cmd.extend(
        [
            "-o",
            "opensearch_ts",
            "--server",
            opensearch_server,
            "--port",
            str(opensearch_port),
            "--status_view",
            "none",
            "--index_name",
            index_name,
        ]
    )

    log_file_path = "/dev/null"
    log_dir = current_app.config.get("PLASO_LOG_FOLDER")

    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)

            # Generate unique filename: psort_INDEXNAME_TIMESTAMP_UUID.log.gz
            timestamp = time.strftime("%Y%m%dT%H%M%S")
            unique_suffix = uuid.uuid4().hex[:8]
            log_filename = f"psort_{index_name}_{timestamp}_{unique_suffix}.log.gz"
            log_full_path = os.path.join(log_dir, log_filename)

            log_file_path = log_full_path
            logger.info(
                "[%s] Psort log enabled: Writing to [%s]", index_name, log_full_path
            )

        except OSError as e:
            # If the admin defined a path but it's not writable, log a warning
            # and fall back to /dev/null/
            logger.error(
                "PLASO_LOG_FOLDER is set to [%s] but could not be created/"
                "accessed: %s. Logging falling back to /dev/null.",
                log_dir,
                e,
            )

    cmd.extend(["--logfile", log_file_path])

    if mappings_file_path:
        cmd.extend(["--opensearch_mappings", mappings_file_path])

    if timeline_id:
        cmd.extend(["--timeline_identifier", str(timeline_id)])

    opensearch_username = current_app.config.get("OPENSEARCH_USER", "")
    if opensearch_username:
        cmd.extend(["--opensearch_user", opensearch_username])

    opensearch_password = current_app.config.get("OPENSEARCH_PASSWORD", "")

    opensearch_ssl = current_app.config.get("OPENSEARCH_SSL", False)
    if opensearch_ssl:
        cmd.extend(["--use_ssl"])
        ca_certs = current_app.config.get("OPENSEARCH_CA_CERTS")
        if ca_certs:
            cmd.extend(["--ca_certificates_file_path", ca_certs])

    psort_memory = current_app.config.get("PLASO_UPPER_MEMORY_LIMIT", None)
    if psort_memory is not None:
        cmd.extend(["--process_memory_limit", str(psort_memory)])

    opensearch_flush_interval = current_app.config.get(
        "OPENSEARCH_FLUSH_INTERVAL", None
    )
    if opensearch_flush_interval:
        cmd.extend(["--flush_interval", str(opensearch_flush_interval)])

    plaso_formatters_file_path = current_app.config.get("PLASO_FORMATTERS", "")
    if plaso_formatters_file_path:
        cmd.extend(["--custom_formatter_definitions", plaso_formatters_file_path])

    cmd.append("--")

    cmd.append(file_path)

    if plaso_event_filter:
        cmd.append(plaso_event_filter)

    # Run psort.py
    try:
        # Prepare the environment for the subprocess. We pass the OpenSearch
        # password via an environment variable to avoid exposing it in the
        # process list.
        subprocess_env = os.environ.copy()
        if opensearch_password:
            subprocess_env["PLASO_OPENSEARCH_PASSWORD"] = opensearch_password

        logger.info("Plaso cmd line: %s start", cmd)
        subprocess.check_output(
            cmd, stderr=subprocess.STDOUT, encoding="utf-8", env=subprocess_env
        )
        logger.info("Plaso cmd line: %s finish", cmd)
    except subprocess.CalledProcessError as e:
        # Mark the searchindex and timelines as failed and exit the task
        error_msg = f"Psort process failed for {file_path}: {e.output}"
        logger.error("Psort command failed: %s", " ".join(e.cmd))
        logger.error(error_msg)
        _set_datasource_status(timeline_id, file_path, "fail", error_message=error_msg)
        raise RuntimeError(error_msg) from e

    # Mark the searchindex and timelines as ready
    _set_datasource_status(timeline_id, file_path, "ready")
    time_took_to_run = time.time() - time_start
    METRICS["worker_run_time"].labels(
        index_name=index_name, timeline_id=timeline_id, source_type=source_type
    ).observe(time_took_to_run)
    return index_name


@celery.task(track_started=True, base=SqlAlchemyTask)
def run_csv_jsonl(
    file_path: str,
    events: str,
    timeline_name: str,
    index_name: str,
    source_type: str,
    timeline_id: int,
    headers_mapping: Optional[dict] = None,
    delimiter: str = ",",
):
    """Create a Celery task for processing a CSV or JSONL file.

    Args:
        file_path: Path to the JSON or CSV file.
        events: A string with the events.
        timeline_name: Name of the Timesketch timeline.
        index_name: Name of the datastore index.
        source_type: Type of file, csv or jsonl.
        timeline_id: ID of the timeline object this data belongs to.
        headers_mapping: list of dicts containing:
                         (i) target header we want to insert [key=target],
                         (ii) sources header we want to rename/combine [key=source],
                         (iii) def. value if we add a new column [key=default_value]
        delimiter: Delimiter to use. Default uses ","

    Raises:
        DatastoreConnectionError: If the opensearch connection isn\'t available.
        Exception: For any other unexpected errors during processing.

    Returns:
        Name (str) of the index.
    """
    METRICS["worker_csv_jsonl_runs"].inc()
    time_start = time.time()

    if events:
        file_handle = io.StringIO(events)
        source_type = "jsonl"
    else:
        file_handle = open(  # pylint: disable=consider-using-with
            file_path, "r", encoding="utf-8", errors="replace"
        )
        METRICS["worker_files_parsed"].labels(source_type=source_type).inc()

    validators = {
        "csv": read_and_validate_csv,
        "jsonl": read_and_validate_jsonl,
        "json": read_and_validate_jsonl,
    }
    read_and_validate = validators.get(source_type)

    # get the number of total events by counting the line of the file
    # Run $ wc -l filepath
    cmd = ["wc", "-l", file_path]
    total_events = 0
    try:
        total_events = (
            subprocess.run(cmd, capture_output=True, check=True)
            .stdout.decode("utf-8")
            .split(" ")[0]
        )
    except subprocess.CalledProcessError:
        pass

    _set_datasource_total_events(timeline_id, file_path, total_events)
    _set_datasource_status(timeline_id, file_path, "processing")
    # Log information to Celery
    logger.info(
        "Index timeline [{:s}] to index [{:s}] (source: {:s})".format(
            timeline_name, index_name, source_type
        )
    )

    mappings = None
    mappings_file_path = current_app.config.get("GENERIC_MAPPING_FILE", "")
    if os.path.isfile(mappings_file_path):
        try:
            with open(mappings_file_path, "r", encoding="utf-8") as mfh:
                mappings = json.load(mfh)

                if not isinstance(mappings, dict):
                    raise RuntimeError(
                        "Unable to create mappings, the mappings are not a "
                        "dict, please look at the file: {:s}".format(mappings_file_path)
                    )
        except (json.JSONDecodeError, OSError):
            logger.error("Unable to read in mapping", exc_info=True)

    opensearch = OpenSearchDataStore()

    # Reason for the broad exception catch is that we want to capture
    # all possible errors and exit the task.
    final_counter = 0
    error_msg = ""
    error_count = 0
    unique_keys = set()
    limit_buffer_percentage = float(
        current_app.config.get("OPENSEARCH_MAPPING_BUFFER", 0.1)
    )
    upper_mapping_limit = int(
        current_app.config.get("OPENSEARCH_MAPPING_UPPER_LIMIT", 1000)
    )

    searchindex = SearchIndex.query.filter_by(index_name=index_name).first()

    try:
        os_index_name = opensearch.create_index(
            index_name=index_name, mappings=mappings
        )
        if searchindex and os_index_name:
            searchindex.set_status("ready")
            db_session.add(searchindex)
            db_session.commit()
        current_index_mapping_properties = (
            opensearch.client.indices.get_mapping(index=index_name)
            .get(index_name, {})
            .get("mappings", {})
            .get("properties", {})
        )
        unique_keys = set(current_index_mapping_properties)

        try:
            current_limit = int(
                opensearch.client.indices.get_settings(index=index_name)[index_name][
                    "settings"
                ]["index"]["mapping"]["total_fields"]["limit"]
            )
        except KeyError:
            current_limit = 1000

        for event in read_and_validate(
            file_handle=file_handle,
            headers_mapping=headers_mapping,
            delimiter=delimiter,
        ):
            unique_keys.update(event.keys())
            # Calculating the new limit. Each unique key is counted twice due to
            # the "keyword" type plus a percentage buffer (default 10%).
            new_limit = int((len(unique_keys) * 2) * (1 + limit_buffer_percentage))
            # To prevent mapping explosions we still check against an upper
            # mapping limit set in timesketch.conf (default: 1000).
            if new_limit > upper_mapping_limit:
                METRICS["worker_mapping_increase_limit_exceeded"].labels(
                    index_name=index_name
                ).inc()
                error_msg = (
                    f"Error: Indexing timeline [{timeline_name}] into [{index_name}] "
                    f"exceeds the upper field mapping limit of {upper_mapping_limit}. "
                    f"New calculated mapping limit: {new_limit}. Review your "
                    "import data or adjust OPENSEARCH_MAPPING_UPPER_LIMIT."
                )
                logger.error(error_msg)
                _set_datasource_status(
                    timeline_id, file_path, "fail", error_message=str(error_msg)
                )
                return None

            if new_limit > current_limit and current_limit < upper_mapping_limit:
                new_limit = min(new_limit, upper_mapping_limit)
                opensearch.client.indices.put_settings(
                    index=index_name,
                    body={"index.mapping.total_fields.limit": new_limit},
                )
                METRICS["worker_mapping_increase"].labels(
                    index_name=index_name, timeline_id=timeline_id
                ).set(new_limit)
                logger.info(
                    "OpenSearch index [%s] mapping limit increased to: %d",
                    index_name,
                    new_limit,
                )
                current_limit = new_limit

            opensearch.import_event(index_name, event, timeline_id=timeline_id)
            final_counter += 1

        # Import the remaining events
        results = opensearch.flush_queued_events()

        error_container = results.get("error_container", {})
        error_count = len(error_container.get(index_name, {}).get("errors", []))
        error_msg = get_import_errors(
            error_container=error_container,
            index_name=index_name,
            total_count=results.get("total_events", 0),
        )

    except errors.DataIngestionError as e:
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        raise

    except errors.IndexNotReadyError as e:
        # This triggers if the index does not return a good state.
        METRICS["worker_index_not_ready_errors"].labels(
            index_name=index_name, timeline_id=timeline_id, source_type=source_type
        ).inc()
        logger.error("Unable to create index [%s]: %s", index_name, str(e))
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        searchindex.set_status("fail")
        raise

    except (RuntimeError, ImportError, NameError, UnboundLocalError, RequestError) as e:
        _set_datasource_status(timeline_id, file_path, "fail", error_message=str(e))
        raise

    except Exception as e:  # pylint: disable=broad-except
        # Mark the searchindex and timelines as failed and exit the task
        error_msg = traceback.format_exc()
        logger.error("Error: %s\n%s", str(e), error_msg)
        try:
            # Closing the db session here ensures we use a fresh connection from
            # the pool when we try to write the fail status into the DB!
            db_session.remove()
        except Exception as db_err:  # pylint: disable=broad-except
            # If the db is so broken we can't even close the session, log it!
            logger.error(
                "Failed to remove db_session during error handling. DB Error: %s",
                db_err,
                exc_info=True,
            )
        try:
            _set_datasource_status(
                timeline_id, file_path, "fail", error_message=str(error_msg)
            )
        except Exception as db_err:  # pylint: disable=broad-except
            # If we still can't write to DB (e.g. DB server is down), log it!
            logger.critical(
                "CRITICAL: Could not update timeline status to failed. DB Error: %s",
                db_err,
            )
        return None

    METRICS["worker_events_added"].labels(
        index_name=index_name, timeline_id=timeline_id, source_type=source_type
    ).set(final_counter)
    if error_count:
        logger.info(
            "Index timeline (ID: {:d}) to index [{:s}] - {:d} out of {:d} "
            "events imported (in total {:d} errors were discovered) ".format(
                timeline_id,
                index_name,
                (final_counter - error_count),
                final_counter,
                error_count,
            )
        )
    else:
        logger.info(
            "Index timeline (ID: {:d}) to index [{:s}] - {:d} events imported.".format(
                timeline_id, index_name, final_counter
            )
        )

    # Set status to ready when done
    _set_datasource_status(
        timeline_id, file_path, "ready", error_message=str(error_msg)
    )

    time_took_to_run = time.time() - time_start
    METRICS["worker_run_time"].labels(
        index_name=index_name, timeline_id=timeline_id, source_type=source_type
    ).observe(time_took_to_run)
    return index_name


@celery.task(track_started=True)
def find_data_task(
    rule_name, sketch_id, start_date, end_date, timeline_ids=None, parameters=None
):
    """Runs a task to find out if data exists in a dataset.

    Args:
        rule_name (str): A rule names to run.
        sketch_id (int): Sketch identifier.
        start_date (str): A string with an ISO formatted timestring for the
            start date of the data search.
        end_date (str): A string with an ISO formatted timestring for the
            end date of the data search.
        timeline_ids (list): An optional list of integers for the timelines
            within the the sketch to limit the data search to. If not provided
            all timelines are searched.
        parameters (dict): An optional dict with key/value pairs of parameters
            and their values, used for filling in regular expressions.

    Returns:
        A dict with the key value being the rule name used and the value
        as a tuple with two items, boolean whether data was found and a
        reason string.
    """
    results = {}
    data_finder_path = current_app.config.get("DATA_FINDER_PATH")
    if not data_finder_path:
        logger.error(
            "Unable to find data, missing data finder path in the "
            "configuration file."
        )
        return results

    if not os.path.isfile(data_finder_path):
        logger.error(
            "Unable to read data finder rules, the file does not exist, "
            "please verify that the path in DATA_FINDER_PATH variable is "
            "correct and points to a readable file."
        )
        return results

    data_finder_dict = {}
    with open(data_finder_path, "r", encoding="utf-8") as fh:
        try:
            data_finder_dict = yaml.safe_load(fh)
        except yaml.parser.ParserError:
            logger.error("Unable to read in YAML config file", exc_info=True)
            return results

    if rule_name not in data_finder_dict:
        results[rule_name] = (False, "Rule not defined")
        return results

    data_finder = datafinder.DataFinder()
    data_finder.set_start_date(start_date)
    data_finder.set_end_date(end_date)
    data_finder.set_parameters(parameters)
    data_finder.set_rule(data_finder_dict.get(rule_name))
    data_finder.set_timeline_ids(timeline_ids)
    data_finder.set_sketch_id(sketch_id)

    sketch = Sketch.get_by_id(sketch_id)
    indices = set()
    for timeline in sketch.active_timelines:
        if timeline.id not in timeline_ids:
            continue
        indices.add(timeline.searchindex.index_name)

    data_finder.set_indices(list(indices))

    results[rule_name] = data_finder.find_data()
    return results


def run_data_finder(
    rule_names, sketch_id, start_date, end_date, timeline_ids=None, parameters=None
):
    """Runs a task to find out if data exists in a dataset.

    Args:
        rule_names (list): A list of rule names to run.
        sketch_id (int): Sketch identifier.
        start_date (str): A string with an ISO formatted timestring for the
            start date of the data search.
        end_date (str): A string with an ISO formatted timestring for the
            end date of the data search.
        timeline_ids (list): An optional list of integers for the timelines
            within the the sketch to limit the data search to. If not provided
            all timelines are searched.
        parameters (dict): An optional dict with key/value pairs of parameters
            and their values, used for filling in regular expressions.

    Returns:
        Celery task object.
    """
    task_group = group(
        find_data_task.s(
            rule_name=x,
            sketch_id=sketch_id,
            start_date=start_date,
            end_date=end_date,
            timeline_ids=timeline_ids,
            parameters=parameters,
        )
        for x in rule_names
    )
    return task_group
