"""Module for containing CLI convenience functions"""

from __future__ import print_function

import base64
import codecs
import contextlib
import gzip
import logging
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from enum import Enum
from typing import Callable, List, NamedTuple, Optional, Tuple, Union
from urllib.parse import urlparse

import requests
from amplify_aws_utils.resource_helper import Jitter
from aws_requests_auth.boto_utils import BotoAWSRequestsAuth
from requests.exceptions import HTTPError

from terrawrap.utils.git_utils import get_git_hash, get_git_root

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
RETRIABLE_ERRORS = [
    "RequestError: send request failed",
    "unexpected EOF",
    "Throttling",
    "timeout while waiting for state",
    "ServiceUnavailable: Service Unavailable",
    "failed to decode query XML error response",
    "connection reset",
    "Connection reset",
    "Please try again.",
    "Client.Timeout exceeded",
    "Request limit for operation",
    "try again later",
    "handshake timeout",
    "SSL_ERROR_SYSCALL",
    "Api Rate Limit Exceeded",
    "TooManyUpdates",
    "409 Conflict",
    "504 Gateway Timeout",
]
AUDIT_POST_PATH = "/audit_info"
AUDIT_UPDATE_PATH = "/update_audit_info"
AUDIT_PLAN_PATH = "/plan_info"
PLAN_POST_TIMEOUT_SECONDS = 5
# Longest the final audit update is held up, in total, by plan posts that haven't finished.
PLAN_JOIN_TIMEOUT_SECONDS = 2
OUTPUT_COMPRESSION_THRESHOLD = 5 * 1024 * 1024
# Longest a running command's new output can go unnoticed while the relay loop is idle.
IDLE_WAIT_SECONDS = 0.05

ANSI_STYLE = re.compile(rb"\x1b\[[0-9;]*m")
# Terraform adds "N to import" before the counts and "Actions: N to invoke." after them;
# OpenTofu adds "N to forget" after them.
PLAN_SUMMARY = re.compile(
    rb"Plan: (?:[0-9]+ to [a-z]+, )*"
    rb"([0-9]{1,9}) to add, ([0-9]{1,9}) to change, ([0-9]{1,9}) to destroy"
    rb"(?:, [0-9]+ to [a-z]+)*\."
    rb"(?: Actions: [0-9]+ to invoke\.)?"
)


class Status(str, Enum):
    """Enum for status of execute_command"""

    SUCCESS = "SUCCESS"
    IN_PROGRESS = "IN PROGRESS"
    FAILED = "FAILED"


class PlanCounts(NamedTuple):
    """Resource counts from terraform's plan summary line"""

    added: int
    changed: int
    destroyed: int


class _PlanReporter:
    """Posts plan counts to the audit APIs, in order, from a single background thread."""

    def __init__(self, audit_api_urls: List[str], path: str, start_time: int):
        self._audit_api_urls = audit_api_urls
        self._path = path
        self._start_time = start_time
        self._plans: "queue.SimpleQueue[Optional[PlanCounts]]" = queue.SimpleQueue()
        self._thread: Optional[threading.Thread] = None

    def submit(self, counts: PlanCounts) -> None:
        """Queue counts to be posted, without waiting for the post."""
        self._plans.put(counts)
        if self._thread is None:
            thread = threading.Thread(target=self._run, name="terrawrap-plan-reporter", daemon=True)
            try:
                thread.start()
            except RuntimeError as error:
                logger.debug("Unable to start the plan reporter thread: %s", error)
                return
            self._thread = thread

    def close(self) -> None:
        """Wait up to PLAN_JOIN_TIMEOUT_SECONDS for queued counts to be posted."""
        if self._thread is not None:
            self._plans.put(None)
            self._thread.join(timeout=PLAN_JOIN_TIMEOUT_SECONDS)

    def _run(self) -> None:
        while (counts := self._plans.get()) is not None:
            for url in self._audit_api_urls:
                # Plan counts are optional extra detail and not every audit API accepts them, so no
                # failure may reach the user or keep the other URLs from being tried.
                try:
                    _post_plan_info(url, self._path, self._start_time, counts)
                except Exception as error:  # pylint: disable=broad-except
                    logger.debug("Unable to post plan counts to %s: %s", url, error)


# pylint: disable=too-many-locals
def execute_command(
    args: Union[List[str], str],
    *pargs,
    print_output: bool = True,
    capture_stderr: bool = True,
    print_command: bool = False,
    retry: bool = False,
    timeout: int = 15 * 60,
    audit_api_url: Optional[Union[str, List[str]]] = None,
    **kwargs,
) -> Tuple[int, List[str]]:
    """
    Convenience function for executing a given command and optionally printing the output.
    :param args: List of arguments to execute, or a single string.
    :param pargs: Any additional positional arguments to Popen.
    :param print_output: True if the output of the command should be printed immediately. Defaults to True.
    :param capture_stderr: True if stderr should be captured. Defaults to True.
    :param print_command: True if the command should be printed before executing. Defaults to False.
    :param timeout: Max amount of time to keep retrying to execute command. Defaults to 15 minutes.
    :param retry: Retry a number of times if network errors. Defaults to False.
    :param audit_api_url: Audit API URL(s) to submit POST requests to. Accepts a single URL or a list
    of URLs; each URL receives the same audit info. Defaults to None so no data is sent.
    :param kwargs: Any additional keyword arguments to Popen.
    :return: A tuple of the exit code and output of the command.
    """
    try_count = 0

    audit_api_urls = [audit_api_url] if isinstance(audit_api_url, str) else list(audit_api_url or [])

    # It's possible for an envvar to be set to none, so exclude those envvars.
    if "env" in kwargs:
        kwargs["env"] = {key: value for key, value in kwargs["env"].items() if value is not None}

    # Get time - nanoseconds since epoch
    start_time = int(time.time())

    plan_reporter: Optional[_PlanReporter] = None

    if audit_api_urls and kwargs["cwd"] and ("apply" in args or "destroy" in args):
        plan_reporter = _PlanReporter(audit_api_urls, kwargs["cwd"], start_time)
        for url in audit_api_urls:
            try:
                # Call _post_audit_info for working directory, setting status to 'in progress'
                _post_audit_info(
                    audit_api_url=url,
                    path=kwargs["cwd"],
                    start_time=start_time,
                )
            except HTTPError as http_exception:
                logger.error("An error occurred while connecting to audit API: %s", http_exception)

    else:
        logger.info("No audit_api_url provided")

    jitter = Jitter()
    time_passed = 0
    exit_code = 0
    stdout: List[str] = []
    while try_count < MAX_RETRIES if retry else 1:
        exit_code, stdout = _execute_command(
            args,
            print_output,
            capture_stderr,
            print_command,
            *pargs,
            on_plan=plan_reporter.submit if plan_reporter else None,
            **kwargs,
        )

        try_count += 1

        network_errors = _get_retriable_errors(stdout)
        if exit_code != 0 and network_errors and retry:
            logger.warning(
                "Found network errors while running %s command: %s",
                args,
                network_errors,
            )
        else:
            # The command either succeeded or failed with a non network error. don't retry
            break

        if time_passed >= timeout:
            break

        time_passed = jitter.backoff()

    if plan_reporter:
        plan_reporter.close()
        # Call _post_audit_info again, this time to update the 'in progress' entry with new status and output
        for url in audit_api_urls:
            try:
                _post_audit_info(
                    audit_api_url=url,
                    path=kwargs["cwd"],
                    exit_code=exit_code,
                    stdout=stdout,
                    start_time=start_time,
                    update=True,
                )
            except HTTPError as http_exception:
                logger.error("An error occurred while connecting to audit API: %s", http_exception)
    else:
        logger.info("No audit_api_url provided")

    if time_passed >= timeout:
        raise TimeoutError(f"Timed out retrying {args} command")

    return exit_code, stdout


def _execute_command(
    args: Union[List[str], str],
    print_output: bool,
    capture_stderr: bool,
    print_command: bool,
    *pargs,
    on_plan: Optional[Callable[[PlanCounts], None]] = None,
    **kwargs,
) -> Tuple[int, List[str]]:
    """
    Private function for executing a given command and optionally printing the output.
    :param args: List of arguments to execute, or a single string.
    :param print_output: True if the output of the command should be printed immediately. Defaults to True.
    :param capture_stderr: True if stderr should be captured. Defaults to True.
    :param print_command: True if the command should be printed before executing. Defaults to False.
    :param pargs: Any additional positional arguments to Popen.
    :param on_plan: Called with the counts from the first plan summary line in the output. It runs on
    the loop that relays the output, so it must not block. Defaults to None so output isn't searched.
    :param kwargs: Any additional keyword arguments to Popen.
    :return: A tuple of the exit code and output of the command.
    """
    stdout_write, stdout_path = tempfile.mkstemp()
    with open(stdout_path, "rb") as stdout_read, open("/dev/null", "w", encoding="utf-8") as dev_null:
        if print_command:
            print(f"Executing: {' '.join(args)}")

        kwargs["stdout"] = stdout_write
        kwargs["stderr"] = stdout_write if capture_stderr else dev_null

        # pylint: disable=consider-using-with
        process = subprocess.Popen(args, *pargs, **kwargs)

        # Terraform's output (e.g. the box-drawing characters in its error
        # formatting) contains multi-byte UTF-8 sequences. Decoding one raw
        # byte at a time would mangle those into replacement characters, so
        # feed bytes through an incremental decoder that buffers only the
        # 1-3 bytes of a single in-progress character - not whole lines -
        # preserving the immediate, un-buffered flush that interactive
        # terraform prompts (which don't end in a newline) rely on.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        line = bytearray()
        while True:
            process_done = process.poll() is not None
            raw_byte = stdout_read.read(1)
            is_eof = raw_byte == b"" and process_done
            output = decoder.decode(raw_byte, final=is_eof)

            if print_output and output:
                print(output, end="", flush=True)

            if on_plan is not None:
                line += raw_byte
                if raw_byte == b"\n" or is_eof:
                    counts = _parse_plan_summary(line)
                    line.clear()
                    if counts is not None:
                        on_plan(counts)
                        on_plan = None

            if is_eof:
                break

            if raw_byte == b"":
                # wait() checks for exit at short, growing intervals, so quick commands aren't held
                # for the whole timeout as they would be by a sleep.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=IDLE_WAIT_SECONDS)

        exit_code = process.poll()

        stdout_read.seek(0)
        stdout = [line.decode(errors="replace") for line in stdout_read.readlines()]

        # ignoring mypy error below because it thinks exit_code can sometimes be None
        # we know that will never be the case because the above While loop will keep looping forever
        # until exit_code is not None
        return exit_code, stdout  # type: ignore


def _get_retriable_errors(out: List[str]) -> List[str]:
    """Filter line output for retriable errors"""
    return [line for line in out if any(error in line for error in RETRIABLE_ERRORS)]


def _parse_plan_summary(line: Union[bytes, bytearray]) -> Optional[PlanCounts]:
    """Return the counts if the whole line is a plan summary, ignoring colour codes."""
    if b"Plan:" not in line:
        return None
    match = PLAN_SUMMARY.fullmatch(ANSI_STYLE.sub(b"", line).rstrip())
    return PlanCounts(*map(int, match.groups())) if match else None


def _audit_directory(path: str) -> str:
    """Return the directory the audit API knows a path by: relative to its git root, with a leading slash."""
    return path.replace(get_git_root(path), "")


def _audit_auth(audit_api_url: str) -> BotoAWSRequestsAuth:
    """Return the SigV4 signer for an audit API."""
    return BotoAWSRequestsAuth(
        aws_host=urlparse(audit_api_url).hostname,
        aws_region="us-west-2",
        aws_service="execute-api",
    )


def _post_plan_info(audit_api_url: str, path: str, start_time: int, counts: PlanCounts) -> None:
    """Post a running apply's plan counts to one audit API, raising on any failure."""
    response = requests.post(
        url=audit_api_url + AUDIT_PLAN_PATH,
        auth=_audit_auth(audit_api_url),
        json={"directory": _audit_directory(path), "start_time": start_time, **counts._asdict()},
        timeout=PLAN_POST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def _post_audit_info(
    audit_api_url: str,
    path: str,
    start_time: int,
    exit_code: Optional[int] = None,
    stdout: Optional[List[str]] = None,
    update: bool = False,
):
    sha = get_git_hash(path)
    path = _audit_directory(path)

    status = (
        Status.IN_PROGRESS if exit_code is None else (Status.SUCCESS if exit_code == 0 else Status.FAILED)
    )

    logger.info("Attempting to send data to Audit API: %s - %s", path, status)

    url = (audit_api_url + AUDIT_UPDATE_PATH) if update else (audit_api_url + AUDIT_POST_PATH)

    auth = _audit_auth(audit_api_url)

    stdout_str = "".join(stdout) if stdout else ""

    payload = {
        "directory": path,
        "start_time": start_time,
        "status": status,
        "git_hash": sha,
        # Echo the CodeBuild build id so terraform-audit-api can correlate a
        # UI-triggered apply back to its PENDING placeholder row. Empty string
        # (not None) for pipeline/local applies with no CodeBuild build: the API
        # deserializes build_id as a required str and rejects null, and treats ""
        # as "no correlation" (reconcile is skipped).
        "build_id": os.environ.get("CODEBUILD_BUILD_ID") or "",
    }

    if len(stdout_str) > OUTPUT_COMPRESSION_THRESHOLD:
        compressed = gzip.compress(stdout_str.encode("utf-8"))
        payload["output"] = ""
        payload["output_compressed"] = base64.b64encode(compressed).decode("ascii")
        logger.info(
            "Compressed output for %s: %s -> %s bytes",
            path,
            len(stdout_str),
            len(compressed),
        )
    else:
        payload["output"] = stdout_str

    try:
        response = requests.post(
            url=url,
            auth=auth,
            json=payload,
            timeout=30,
        )
        response.raise_for_status()
        logger.info("Successfully posted data to provided url: %s", audit_api_url)
    except requests.exceptions.RequestException:
        logger.error("Unable to post data to provided url: %s", audit_api_url)
