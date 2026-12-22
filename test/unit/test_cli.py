"""Test git utilities"""

import os
import subprocess
import threading
from logging import Logger
from typing import List
from unittest import TestCase
from unittest.mock import ANY, Mock, call, patch

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError

from terrawrap.utils.cli import (
    IDLE_WAIT_SECONDS,
    MAX_RETRIES,
    PLAN_POST_TIMEOUT_SECONDS,
    PlanCounts,
    Status,
    _get_retriable_errors,
    _parse_plan_summary,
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


class TestParsePlanSummary(TestCase):
    """Test recognising terraform's plan summary line"""

    def test_summary_lines(self):
        """Every wording terraform and OpenTofu print is recognised, with or without colour codes."""
        lines = [
            b"Plan: 1 to add, 2 to change, 3 to destroy.",
            b"Plan: 1 to add, 2 to change, 3 to destroy.\n",
            b"\x1b[1mPlan:\x1b[0m 1 to add, 2 to change, 3 to destroy.\n",
            b"\x1b[0m\x1b[1mPlan:\x1b[0m \x1b[0m1 to add, 2 to change, 3 to destroy.\x1b[0m\n",
            b"\x1b[1mPlan:\x1b[0m 4 to import, 1 to add, 2 to change, 3 to destroy.\n",
            b"Plan: 1 to add, 2 to change, 3 to destroy, 5 to forget.\n",
            b"Plan: 4 to import, 1 to add, 2 to change, 3 to destroy, 5 to forget.\n",
            b"Plan: 1 to add, 2 to change, 3 to destroy. Actions: 6 to invoke.\n",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(_parse_plan_summary(line), PlanCounts(1, 2, 3))

    def test_lookalike_lines(self):
        """Lines that only contain or resemble a plan summary are not matched."""
        lines = [
            b"",
            b"\n",
            b"Plan: do the thing\n",
            b"  Plan: 1 to add, 2 to change, 3 to destroy.\n",
            b'      + note = "Plan: 1 to add, 2 to change, 3 to destroy."\n',
            b"null_resource.a (local-exec): Plan: 1 to add, 2 to change, 3 to destroy.\n",
            b"Plan: 1 to add, 2 to change, 3 to destroy. And more\n",
            b"Plan: 1 to add, 2 to change\n",
            b"Plan: -1 to add, 2 to change, 3 to destroy.\n",
            b"Plan: " + b"9" * 5000 + b" to add, 2 to change, 3 to destroy.\n",
            b"Apply complete! Resources: 1 added, 2 changed, 3 destroyed.\n",
        ]
        for line in lines:
            with self.subTest(line=line[:80]):
                self.assertIsNone(_parse_plan_summary(line))


# A generous join so that posts always finish before FINISH unless a test blocks them itself.
@patch("terrawrap.utils.cli.PLAN_JOIN_TIMEOUT_SECONDS", 30)
@patch("terrawrap.utils.cli.Jitter", Mock(return_value=Mock(backoff=Mock(return_value=3))))
@patch("terrawrap.utils.cli.time.time", Mock(return_value=12345.6))
@patch("terrawrap.utils.cli.get_git_root", Mock(return_value="/repo"))
@patch("terrawrap.utils.cli.BotoAWSRequestsAuth")
@patch("terrawrap.utils.cli._post_audit_info")
@patch("terrawrap.utils.cli.requests.post")
class TestPlanReporting(TestCase):
    """Test posting a running apply's plan counts to the audit APIs"""

    URL_A = "https://audit-a.example.com"
    URL_B = "https://audit-b.example.com"
    PLAN = b"\x1b[1mPlan:\x1b[0m 1 to add, 2 to change, 3 to destroy.\n"

    def _run(self, *outputs, args=("terraform", "apply"), urls=(URL_A,), exit_code=0, running=0, **kwargs):
        """Run execute_command against processes that write `outputs`, one per attempt. Each process
        reports that it is still running for the first `running` polls.
        Returns (exit_code, stdout, printed)."""
        attempts = iter(outputs)

        def fake_popen(_args, *_pargs, **popen_kwargs):
            os.write(popen_kwargs["stdout"], next(attempts))
            polls = iter([None] * running)
            return Mock(poll=Mock(side_effect=lambda: next(polls, exit_code)))

        with patch("subprocess.Popen", side_effect=fake_popen), patch("builtins.print") as mock_print:
            code, stdout = execute_command(
                list(args), audit_api_url=list(urls), cwd="/repo/config/aws/foo", **kwargs
            )
        return code, stdout, "".join(c.args[0] for c in mock_print.call_args_list)

    @staticmethod
    def _plan_call(url, added=1, changed=2, destroyed=3):
        return call(
            url=f"{url}/plan_info",
            auth=ANY,
            json={
                "directory": "/config/aws/foo",
                "start_time": 12345,
                "added": added,
                "changed": changed,
                "destroyed": destroyed,
            },
            timeout=PLAN_POST_TIMEOUT_SECONDS,
        )

    def test_posts_plan_to_each_url(self, mock_post, _audit, mock_auth):
        """An apply's plan is posted once to every URL, signed for that URL's host."""
        output = b"Refreshing...\n" + self.PLAN + b"Creating...\n"

        code, stdout, printed = self._run(output, urls=[self.URL_A, self.URL_B])

        self.assertEqual(mock_post.call_args_list, [self._plan_call(self.URL_A), self._plan_call(self.URL_B)])
        self.assertEqual(
            mock_auth.call_args_list,
            [
                call(aws_host=host, aws_region="us-west-2", aws_service="execute-api")
                for host in ("audit-a.example.com", "audit-b.example.com")
            ],
        )
        self.assertEqual((code, "".join(stdout), printed), (0, output.decode(), output.decode()))

    def test_posts_between_start_and_finish(self, mock_post, mock_audit, _auth):
        """The plan is posted after START returns and before FINISH, for destroy as well as apply."""
        events = []
        mock_audit.side_effect = lambda **kwargs: events.append("finish" if kwargs.get("update") else "start")
        mock_post.side_effect = lambda **_: events.append("plan") or Mock()

        self._run(self.PLAN, args=("terraform", "destroy"))

        self.assertEqual(events, ["start", "plan", "finish"])

    def test_posts_while_command_is_running(self, mock_post, _audit, _auth):
        """The plan is posted as soon as its line is complete, not when the command exits."""
        posted = threading.Event()
        mock_post.side_effect = lambda **_: posted.set() or Mock()
        was_posted = []

        def fake_popen(_args, *_pargs, **kwargs):
            os.write(kwargs["stdout"], self.PLAN)

            def wait(timeout):  # pylint: disable=unused-argument
                was_posted.append(posted.wait(30))
                process.poll.return_value = 0

            process = Mock(poll=Mock(return_value=None), wait=Mock(side_effect=wait))
            return process

        with patch("subprocess.Popen", side_effect=fake_popen), patch("builtins.print"):
            execute_command(["apply"], audit_api_url=self.URL_A, cwd="/repo/config/aws/foo")

        self.assertEqual(was_posted, [True])

    def test_plan_line_split_across_reads(self, mock_post, _audit, _auth):
        """A plan line that arrives in pieces, with idle waits in between, is matched whole."""
        pieces = [self.PLAN[:9], self.PLAN[9:30], self.PLAN[30:]]

        def fake_popen(_args, *_pargs, **kwargs):
            def wait(timeout):  # pylint: disable=unused-argument
                os.write(kwargs["stdout"], pieces.pop(0))
                if not pieces:
                    process.poll.return_value = 0

            process = Mock(poll=Mock(return_value=None), wait=Mock(side_effect=wait))
            return process

        with patch("subprocess.Popen", side_effect=fake_popen), patch("builtins.print"):
            execute_command(["apply"], audit_api_url=self.URL_A, cwd="/repo/config/aws/foo")

        self.assertEqual(mock_post.call_args_list, [self._plan_call(self.URL_A)])

    def test_final_line_without_newline(self, mock_post, _audit, _auth):
        """A plan line that ends the output without a newline is still matched."""
        self._run(b"Refreshing...\n" + self.PLAN.rstrip(b"\n"))

        self.assertEqual(mock_post.call_args_list, [self._plan_call(self.URL_A)])

    def test_only_first_plan_in_an_attempt(self, mock_post, _audit, _auth):
        """Later plan lines in the same attempt are ignored."""
        self._run(self.PLAN + b"Plan: 7 to add, 8 to change, 9 to destroy.\n")

        self.assertEqual(mock_post.call_args_list, [self._plan_call(self.URL_A)])

    def test_posts_with_print_output_off(self, mock_post, _audit, _auth):
        """The plan is posted when the output isn't printed, as in graph_apply."""
        self._run(self.PLAN, print_output=False)

        self.assertEqual(mock_post.call_args_list, [self._plan_call(self.URL_A)])

    def test_retries_post_in_order(self, mock_post, _audit, _auth):
        """Each attempt reports its own plan, from one thread, so the latest is posted last."""
        threads = set()
        mock_post.side_effect = lambda **_: threads.add(threading.current_thread()) or Mock()

        self._run(
            self.PLAN + b"Error: Throttling\n",
            b"Plan: 4 to add, 5 to change, 6 to destroy.\nError: Throttling\n",
            b"Plan: 7 to add, 8 to change, 9 to destroy.\nError: bad\n",
            retry=True,
            exit_code=1,
        )

        self.assertEqual(
            mock_post.call_args_list,
            [
                self._plan_call(self.URL_A),
                self._plan_call(self.URL_A, 4, 5, 6),
                self._plan_call(self.URL_A, 7, 8, 9),
            ],
        )
        self.assertEqual(len(threads), 1)
        self.assertNotIn(threading.current_thread(), threads)

    @patch("terrawrap.utils.cli._parse_plan_summary")
    def test_unaudited_commands_not_watched(self, mock_parse, mock_post, _audit, _auth):
        """Output isn't searched for other commands or without an audit URL."""
        for args, urls in [
            (("terraform", "plan"), [self.URL_A]),
            (("terraform", "init"), [self.URL_A]),
            (("terraform", "apply"), []),
        ]:
            with self.subTest(args=args, urls=urls):
                self._run(self.PLAN, args=args, urls=urls)

        mock_parse.assert_not_called()
        mock_post.assert_not_called()

    def test_no_plan_no_thread(self, mock_post, _audit, _auth):
        """An apply that prints no plan summary posts nothing and starts no thread."""
        with patch("terrawrap.utils.cli.threading.Thread") as mock_thread:
            self._run(b"No changes. Your infrastructure matches the configuration.\n")

        mock_thread.assert_not_called()
        mock_post.assert_not_called()

    def test_failures_are_swallowed(self, mock_post, mock_audit, _auth):
        """Any failure for one URL is logged at debug only and the other URL is still tried."""
        rejected = Mock(raise_for_status=Mock(side_effect=HTTPError("404")))
        for failure in (rejected, RequestsConnectionError("refused"), ValueError("no credentials")):
            with self.subTest(failure=failure):
                mock_post.reset_mock()
                mock_audit.reset_mock()
                mock_post.side_effect = [failure, Mock()]

                with self.assertLogs("terrawrap.utils.cli", "DEBUG") as logs:
                    code, _, printed = self._run(self.PLAN, urls=[self.URL_A, self.URL_B], exit_code=2)

                self.assertEqual(
                    mock_post.call_args_list, [self._plan_call(self.URL_A), self._plan_call(self.URL_B)]
                )
                self.assertEqual((code, printed), (2, self.PLAN.decode()))
                finishes = [c.kwargs for c in mock_audit.call_args_list if c.kwargs.get("update")]
                self.assertEqual([f["exit_code"] for f in finishes], [2, 2])
                failures = [r for r in logs.records if "plan counts" in r.getMessage()]
                self.assertEqual([r.levelname for r in failures], ["DEBUG"])

    def test_thread_start_failure(self, mock_post, mock_audit, _auth):
        """Being unable to start a thread doesn't affect the command or FINISH."""
        with patch("terrawrap.utils.cli.threading.Thread.start", side_effect=RuntimeError("no threads")):
            code, _, printed = self._run(self.PLAN)

        self.assertEqual((code, printed), (0, self.PLAN.decode()))
        self.assertEqual(mock_audit.call_count, 2)
        mock_post.assert_not_called()

    def test_blocked_post_does_not_hold_up_apply(self, mock_post, mock_audit, _auth):
        """While a post hangs, the rest of the output is relayed and FINISH is sent after the bounded
        join. The post is only released by FINISH, so waiting for it anywhere would fail the test."""
        finished = threading.Event()
        released = threading.Event()
        released_by_finish = []

        def blocked_post(**_):
            released_by_finish.append(finished.wait(30))
            released.set()
            return Mock()

        mock_post.side_effect = blocked_post
        mock_audit.side_effect = lambda **kwargs: finished.set() if kwargs.get("update") else None
        output = self.PLAN + b"Creating...\n" * 100

        # Patched here because the class-level patch is applied after a method-level one.
        with patch("terrawrap.utils.cli.PLAN_JOIN_TIMEOUT_SECONDS", 0.01):
            code, _, printed = self._run(output, running=10)

        self.assertEqual((code, printed), (0, output.decode()))
        self.assertTrue(released.wait(30))
        self.assertEqual(released_by_finish, [True])
