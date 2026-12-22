"""Test git utilities"""

import os
import subprocess
from logging import Logger
from typing import List
from unittest import TestCase
from unittest.mock import ANY, call, patch

from requests.exceptions import HTTPError

from terrawrap.utils.cli import (
    IDLE_WAIT_SECONDS,
    MAX_RETRIES,
    Status,
    _get_retriable_errors,
    _post_audit_info,
    execute_command,
)

MOCK_ERROR = HTTPError()


class TestCli(TestCase):
    """Test cli utilities"""

    def setUp(self):
        self.popen_patcher = patch("subprocess.Popen")
        self.mock_popen = self.popen_patcher.start()
        self.mock_process = self.mock_popen.return_value

        self.jitter_patcher = patch("terrawrap.utils.cli.Jitter")
        self.mock_jitter = self.jitter_patcher.start()
        self.mock_jitter.return_value.backoff.return_value = 3

    def tearDown(self):
        self.popen_patcher.stop()
        self.jitter_patcher.stop()

    def test_execute_command(self):
        """Test executing a command successfully"""
        self.mock_process.poll.return_value = 0
        exit_code, stdout = execute_command(["echo", "1 "])

        self.assertEqual(self.mock_popen.call_count, 1)
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout, [])

    def _run_with_stdout_bytes(self, payload: bytes, *, poll_results=(0,)):
        """Feed `payload` into the temp file terrawrap streams from, as if a
        subprocess had written it, then run execute_command against it.
        `poll_results` is returned from successive process.poll() calls (the
        last value repeats once exhausted), letting a test simulate the
        process still running for a while before it exits.
        Returns (exit_code, stdout, printed_text)."""

        def fake_popen(_args, *_pargs, **kwargs):
            os.write(kwargs["stdout"], payload)
            return self.mock_process

        def poll_side_effect(_results=list(poll_results)):
            return _results.pop(0) if len(_results) > 1 else _results[0]

        self.mock_popen.side_effect = fake_popen
        self.mock_process.poll.side_effect = poll_side_effect

        with patch("builtins.print") as mock_print:
            exit_code, stdout = execute_command(["echo"])

        printed_chunks = [print_call.args[0] for print_call in mock_print.call_args_list]
        return exit_code, stdout, printed_chunks

    def test_execute_command_decodes_multibyte_utf8_split_across_reads(self):
        """Terraform's box-drawing characters (e.g. U+2502) are multi-byte UTF-8
        sequences. Reading/decoding one raw byte at a time used to mangle each
        byte into its own U+FFFD replacement character; the incremental decoder
        must reassemble the full character instead."""
        payload = "│ lock info\n".encode("utf-8")

        _, stdout, printed_chunks = self._run_with_stdout_bytes(payload)
        printed = "".join(printed_chunks)

        self.assertEqual(printed, "│ lock info\n")
        self.assertNotIn("�", printed)
        self.assertEqual(stdout, ["│ lock info\n"])
        # The 3-byte "│" sequence collapses into a single decoded character
        # rather than 3 separate (mangled) print calls.
        self.assertEqual(printed_chunks[0], "│")

    def test_execute_command_flushes_prompt_without_trailing_newline(self):
        """A terraform prompt (e.g. `Enter a value:`) has no trailing newline
        and still must reach the user immediately, not be withheld waiting for
        a newline or process exit - otherwise interactive `apply` runs would
        appear to hang while actually waiting on stdin."""
        prompt = b"Enter a value: "

        # poll() reports "still running" for every byte of the prompt, so the
        # read loop can't rely on process exit to flush output - it must print
        # as soon as each character is decodable, not buffer until EOF.
        _, _, printed_chunks = self._run_with_stdout_bytes(prompt, poll_results=(None,) * len(prompt) + (0,))

        self.assertEqual("".join(printed_chunks), "Enter a value: ")
        # Each ASCII byte is printed as its own chunk as soon as it's decoded,
        # proving output isn't batched/withheld until the process exits.
        self.assertEqual(len(printed_chunks), len(prompt))

    def test_execute_command_reads_output_flushed_as_the_process_exits(self):
        """A process can flush its last bytes and exit in the window between a read
        that finds nothing and the poll that reports the exit. Declaring EOF on that
        poll alone leaves those bytes unread, so they never reach the terminal - while
        the returned output, re-read from the file, is complete and hides the loss."""
        payload = b"0\n1\n2\n"
        stdout_fd = []

        def fake_popen(_args, *_pargs, **kwargs):
            stdout_fd.append(kwargs["stdout"])
            return self.mock_process

        def flush_then_exit():
            if stdout_fd:
                os.write(stdout_fd.pop(), payload)
            return 0

        self.mock_popen.side_effect = fake_popen
        self.mock_process.poll.side_effect = flush_then_exit

        with patch("builtins.print") as mock_print:
            exit_code, stdout = execute_command(["echo"])

        self.assertEqual(exit_code, 0)
        self.assertEqual("".join(c.args[0] for c in mock_print.call_args_list), "0\n1\n2\n")
        self.assertEqual(stdout, ["0\n", "1\n", "2\n"])

    def _run_quiet_process(self, *, idle_waits: int, final_output: bytes = b""):
        """Run execute_command against a process that prints nothing until its
        `idle_waits`-th wait(), during which it writes `final_output` and exits.
        Returns (exit_code, stdout, printed_text)."""
        stdout_fd = []
        waits: List[float] = []

        def fake_popen(_args, *_pargs, **kwargs):
            stdout_fd.append(kwargs["stdout"])
            return self.mock_process

        def poll():
            self.assertLess(self.mock_process.poll.call_count, 100, "relay loop is spinning")
            return 0 if len(waits) == idle_waits else None

        def wait(timeout):
            waits.append(timeout)
            if len(waits) < idle_waits:
                raise subprocess.TimeoutExpired("echo", timeout)
            os.write(stdout_fd[0], final_output)
            return 0

        self.mock_popen.side_effect = fake_popen
        self.mock_process.poll.side_effect = poll
        self.mock_process.wait.side_effect = wait

        with patch("builtins.print") as mock_print:
            exit_code, stdout = execute_command(["echo"])

        return exit_code, stdout, "".join(c.args[0] for c in mock_print.call_args_list)

    def test_execute_command_waits_between_reads_of_a_quiet_process(self):
        """A running process that prints nothing is polled once per wait, not in a busy loop."""
        exit_code, stdout, _ = self._run_quiet_process(idle_waits=3)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout, [])
        self.assertEqual(self.mock_process.wait.call_args_list, [call(timeout=IDLE_WAIT_SECONDS)] * 3)
        # One poll per wait, one that observes the exit, and one for the exit code.
        self.assertEqual(self.mock_process.poll.call_count, 5)

    def test_execute_command_reads_output_flushed_during_the_idle_wait(self):
        """Output written just before the process exits during a wait is still relayed in full."""
        exit_code, stdout, printed = self._run_quiet_process(idle_waits=2, final_output=b"0\n1\n2\n")

        self.assertEqual(exit_code, 0)
        self.assertEqual(printed, "0\n1\n2\n")
        self.assertEqual(stdout, ["0\n", "1\n", "2\n"])

    def test_execute_command_does_not_wait_while_output_is_available(self):
        """Relaying a backlog from a running process never waits, so throughput is unaffected."""
        payload = b"0\n1\n2\n"

        self._run_with_stdout_bytes(payload, poll_results=(None,) * len(payload) + (0,))

        self.mock_process.wait.assert_not_called()

    def test_execute_command_replaces_truncated_multibyte_sequence_at_eof(self):
        """A multi-byte sequence truncated by process exit (e.g. output cut off
        mid-character) is replaced, not left buffered forever - proving the
        incremental decoder's final flush can't hang the read loop."""
        truncated = b"\xe2\x94"  # first two of three bytes of U+2502

        exit_code, stdout, printed_chunks = self._run_with_stdout_bytes(truncated)

        self.assertEqual(exit_code, 0)
        self.assertEqual("".join(printed_chunks), "�")
        self.assertEqual(stdout, ["�"])

    @patch("terrawrap.utils.cli._get_retriable_errors")
    @patch("io.open")
    def test_execute_command_retry(self, mock_open, mock_network_error):
        """Test retrying execution because of network errors"""
        self.mock_process.poll.side_effect = [1, 1, 1, 0]
        mock_network_error.side_effect = [["Throttling"], []]
        mock_stdout_read = mock_open.return_value
        mock_stdout_read.readline.return_value = b""

        exit_code, stdout = execute_command(["echo", "1"], retry=True)

        self.assertEqual(self.mock_popen.call_count, 2)
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout, [])

    @patch("terrawrap.utils.cli._get_retriable_errors")
    @patch("io.open")
    def test_execute_command_max_retry(self, mock_open, mock_network_error):
        """Test retrying execution because of network errors up to 5 times"""
        self.mock_process.poll.return_value = 255
        mock_network_error.side_effect = [
            ["Throttling"],
            ["unexpected EOF"],
            ["Throttling"],
            ["unexpected EOF"],
            ["Throttling"],
            ["unexpected EOF"],
        ]
        mock_stdout_read = mock_open.return_value
        mock_stdout_read.readline.return_value = b""

        exit_code, stdout = execute_command(["echo", "1"], retry=True)

        self.assertEqual(self.mock_popen.call_count, MAX_RETRIES)
        self.assertEqual(exit_code, 255)
        self.assertEqual(stdout, [])

    def test_get_retriable_errors_504(self):
        """Lines carrying a known transient signature (e.g. a 504 Gateway
        Timeout from the backend API) are retriable; unrelated lines are not."""
        lines = [
            "Error: error updating monitor: 504 Gateway Timeout\n",
            "Error: invalid resource address\n",
        ]

        self.assertEqual(
            _get_retriable_errors(lines),
            ["Error: error updating monitor: 504 Gateway Timeout\n"],
        )

    @patch.object(Logger, "error")
    @patch("terrawrap.utils.cli._post_audit_info")
    def test_execute_command_silent_error(self, mock_audit_info, mock_logger):
        """Test silent error execution because of network errors"""
        self.mock_process.poll.return_value = 255
        mock_audit_info_api = "MOCK_AUDIT_INFO_API"
        mock_error = MOCK_ERROR
        mock_audit_info.side_effect = mock_error

        expected_calls = [
            call("An error occurred while connecting to audit API: %s", mock_error),
            call("An error occurred while connecting to audit API: %s", mock_error),
        ]

        exit_code, stdout = execute_command(
            ["apply", "1"], audit_api_url=mock_audit_info_api, cwd=os.getcwd()
        )
        self.assertEqual(exit_code, 255)
        self.assertEqual(stdout, [])

        mock_logger.assert_has_calls(expected_calls)

    @patch("terrawrap.utils.cli._post_audit_info")
    def test_execute_command_multiple_audit_urls(self, mock_audit_info):
        """A list of audit API URLs posts the initial and update audit info to every URL."""
        self.mock_process.poll.return_value = 0
        urls = ["https://audit-a.example.com", "https://audit-b.example.com"]

        exit_code, _ = execute_command(["apply", "1"], audit_api_url=urls, cwd=os.getcwd())

        self.assertEqual(exit_code, 0)
        posted_urls = [c.kwargs["audit_api_url"] for c in mock_audit_info.call_args_list]
        # Initial 'in progress' post to each URL, then the status update to each URL.
        self.assertEqual(urls + urls, posted_urls)
        for update_call in mock_audit_info.call_args_list[2:]:
            self.assertTrue(update_call.kwargs["update"])

    @patch.object(Logger, "error")
    @patch("terrawrap.utils.cli._post_audit_info")
    def test_execute_command_multi_url_one_fails(self, mock_audit_info, mock_logger):
        """A failing audit URL is logged and does not block posting to the remaining URLs."""
        self.mock_process.poll.return_value = 0
        urls = ["https://audit-a.example.com", "https://audit-b.example.com"]
        mock_audit_info.side_effect = [MOCK_ERROR, None, MOCK_ERROR, None]

        exit_code, _ = execute_command(["apply", "1"], audit_api_url=urls, cwd=os.getcwd())

        self.assertEqual(exit_code, 0)
        posted_urls = [c.kwargs["audit_api_url"] for c in mock_audit_info.call_args_list]
        self.assertEqual(urls + urls, posted_urls)
        mock_logger.assert_has_calls(
            [
                call("An error occurred while connecting to audit API: %s", MOCK_ERROR),
                call("An error occurred while connecting to audit API: %s", MOCK_ERROR),
            ]
        )

    @patch("terrawrap.utils.cli.BotoAWSRequestsAuth")
    @patch("requests.post")
    def test_post_audit_info_statuses(self, mock_post, _):
        """Test Audit API helper function for each possible status"""
        statuses = {Status.IN_PROGRESS: None, Status.FAILED: 2, Status.SUCCESS: 0}

        fake_url = "https://foo.bar"
        os.chdir(os.path.normpath(os.path.dirname(__file__) + "/../helpers"))

        for status, exit_code in statuses.items():
            _post_audit_info(
                audit_api_url=fake_url,
                path=os.path.join(os.getcwd(), "mock_directory/config/.tf_wrapper"),
                start_time=12345,
                exit_code=exit_code,
            )

            mock_post.assert_called_with(
                url="https://foo.bar/audit_info",
                auth=ANY,
                json={
                    "directory": "/test/helpers/mock_directory/config/.tf_wrapper",
                    "start_time": 12345,
                    "status": status,
                    "output": "",
                    "git_hash": ANY,
                    # ANY: build_id is read from CODEBUILD_BUILD_ID, which is None
                    # locally but set when this suite runs inside CodeBuild.
                    "build_id": ANY,
                },
                timeout=30,
            )

    @patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "terraform-apply:abc-123"})
    @patch("terrawrap.utils.cli.BotoAWSRequestsAuth")
    @patch("requests.post")
    def test_post_audit_info_echoes_build_id(self, mock_post, _):
        """The audit payload echoes CODEBUILD_BUILD_ID so the API can correlate
        the apply back to its UI-triggered PENDING placeholder."""
        os.chdir(os.path.normpath(os.path.dirname(__file__) + "/../helpers"))

        _post_audit_info(
            audit_api_url="https://foo.bar",
            path=os.path.join(os.getcwd(), "mock_directory/config/.tf_wrapper"),
            start_time=12345,
            exit_code=0,
        )

        self.assertEqual(mock_post.call_args.kwargs["json"]["build_id"], "terraform-apply:abc-123")

    @patch.dict(os.environ)
    @patch("terrawrap.utils.cli.BotoAWSRequestsAuth")
    @patch("requests.post")
    def test_post_audit_info_build_id_empty(self, mock_post, _):
        """Outside CodeBuild (e.g. a pipeline ECS apply) build_id is "" — never
        None, since the API deserializes build_id as a required str and rejects
        null."""
        os.environ.pop("CODEBUILD_BUILD_ID", None)
        os.chdir(os.path.normpath(os.path.dirname(__file__) + "/../helpers"))

        _post_audit_info(
            audit_api_url="https://foo.bar",
            path=os.path.join(os.getcwd(), "mock_directory/config/.tf_wrapper"),
            start_time=12345,
            exit_code=0,
        )

        self.assertEqual(mock_post.call_args.kwargs["json"]["build_id"], "")

    @patch("terrawrap.utils.cli.BotoAWSRequestsAuth")
    @patch("requests.post")
    def test_post_audit_info_signs_for_url_host(self, _, mock_auth):
        """SigV4 host must come from the audit_api_url, not a hardcoded value."""
        os.chdir(os.path.normpath(os.path.dirname(__file__) + "/../helpers"))

        _post_audit_info(
            audit_api_url="https://terraform-audit-api.devops-testing.amplify.com",
            path=os.path.join(os.getcwd(), "mock_directory/config/.tf_wrapper"),
            start_time=12345,
            exit_code=0,
        )

        mock_auth.assert_called_with(
            aws_host="terraform-audit-api.devops-testing.amplify.com",
            aws_region="us-west-2",
            aws_service="execute-api",
        )
