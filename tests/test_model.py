import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from issue_planner.contract import ContractError, owner_criteria, requirements
from issue_planner import analyse
from issue_planner.exploration import Checkout
from issue_planner.limits import LIMITS, MODEL
from issue_planner.model import GoModel, INSTRUCTION, _proposal, explore, response_stream


def sse(value):
    return f"data: {json.dumps(value)}\n\n".encode()


def terminal(output):
    return {"type": "response.completed", "response": {
        "status": "completed", "output": output,
        "usage": {"input_tokens": 200, "output_tokens": 400},
    }}


class StreamTests(unittest.TestCase):
    def read(self, *frames):
        return response_stream(io.BytesIO(b"".join(frames)), time.monotonic() + 20)

    def test_valid_looking_json_in_a_truncated_stream_is_never_a_proposal(self):
        delta = sse({"type": "response.output_text.delta", "delta": '{"outcome":"no_split"}'})
        with self.assertRaisesRegex(ContractError, "without a completed response"):
            self.read(delta)
        with self.assertRaisesRegex(ContractError, "did not complete"):
            self.read(delta, sse({"type": "response.incomplete"}))
        self.assertEqual(self.read(delta, sse(terminal([])))["status"], "completed")

    def test_provider_inactivity_and_stream_size_bounds_fail_closed(self):
        elapsed = iter([0, 100, 100])
        with self.assertRaisesRegex(ContractError, "inactivity"):
            response_stream(io.BytesIO(b""), 300, clock=lambda: next(elapsed))
        with patch("issue_planner.model.LIMITS", replace(LIMITS, stream_line_bytes=8)):
            with self.assertRaisesRegex(ContractError, "byte limit"):
                self.read(sse(terminal([])))

    def test_stream_activity_resets_inactivity_even_without_deltas(self):
        now = {"t": 0.0}

        class Ticking(io.BytesIO):
            def readline(self, *args):
                now["t"] += 10
                return super().readline(*args)

        events = b"".join(sse({"type": "response.in_progress"}) for _ in range(5))
        events += sse(terminal([{"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": "{}"}]}]))
        # A reasoning phase that streams lifecycle events every ten seconds is
        # provider activity, not inactivity; a silent stream still fails closed.
        result = response_stream(Ticking(events), 400, clock=lambda: now["t"])
        self.assertEqual(result["status"], "completed")

    def test_transient_http_error_cannot_loop_or_expose_provider_content(self):
        transport = Mock(side_effect=HTTPError("url", 503, "secret provider details", {}, None))
        model = GoModel(MODEL, "secret-key", session="fixture", transport=transport)
        with self.assertRaisesRegex(ContractError, "OpenCode Go returned HTTP 503"):
            model.call([])
        transport.assert_called_once()
        outbound = transport.call_args.args[0]
        self.assertEqual(outbound.get_header("X-opencode-session"), "fixture")

    def test_provider_error_discloses_only_allowlisted_categories(self):
        detail = io.BytesIO(b'{"error":{"type":"MissingSessionID","message":"private payload"}}')
        transport = Mock(side_effect=HTTPError("url", 400, "private payload", {}, detail))
        model = GoModel(MODEL, "secret-key", session="fixture", transport=transport)
        with self.assertRaisesRegex(ContractError, r"^OpenCode Go returned HTTP 400 \(session header missing\)$"):
            model.call([])

    def test_each_budget_stops_before_a_network_call(self):
        for limits, reason in [
            (replace(LIMITS, model_calls=0), "model call"),
            (replace(LIMITS, aggregate_input_units=1), "aggregate input"),
            (replace(LIMITS, estimated_microdollars=1), "estimated cost"),
            (replace(LIMITS, aggregate_output_tokens=0), "aggregate output"),
        ]:
            transport = Mock()
            with self.subTest(reason=reason), patch("issue_planner.model.LIMITS", limits):
                with self.assertRaisesRegex(ContractError, reason):
                    GoModel(MODEL, "key", session="fixture", transport=transport).call([])
                transport.assert_not_called()
        with self.assertRaisesRegex(ContractError, "unknown pricing"):
            GoModel("provider/unknown", "key", session="fixture")

    def test_completed_calls_settle_output_reservations_to_verified_usage(self):
        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        transport = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        model = GoModel(MODEL, "key", session="fixture", transport=transport)
        with patch("issue_planner.model.LIMITS", replace(
            LIMITS, model_calls=7, model_output_tokens_per_call=6000,
            aggregate_output_tokens=30000,
        )):
            for _ in range(6):
                self.assertEqual(model.call([]), [])
            self.assertEqual(transport.call_count, 6)
            self.assertEqual(model.output_used, 2400)
            self.assertEqual(model.output_reserved, 2400)

    def test_completed_calls_settle_input_but_each_new_request_reserves_before_transport(self):
        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        transport = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        model = GoModel(MODEL, "key", session="fixture", transport=transport)
        # Derive the single-request reservation from the same production
        # payload so this stays valid if the instruction text changes.
        from issue_planner.contract import canonical
        from issue_planner.model import INSTRUCTION, TOOLS
        one_request = len(canonical({
            "model": MODEL.split("/", 1)[1], "input": [], "tools": TOOLS, "store": False,
            "instructions": INSTRUCTION, "stream": True, "max_output_tokens": LIMITS.model_output_tokens_per_call,
            "reasoning": {"effort": "low"},
        })) + LIMITS.provider_framing_units
        self.assertGreater(one_request, 200)
        with patch("issue_planner.model.LIMITS", replace(LIMITS, aggregate_input_units=one_request + 200)):
            self.assertEqual(model.call([]), [])
            self.assertEqual(model.input_reserved, 200)
            self.assertEqual(model.call([]), [])
            with self.assertRaisesRegex(ContractError, "aggregate input budget exhausted"):
                model.call([])
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(model.input_used, 400)

    def test_unverified_input_usage_keeps_conservative_reservation(self):
        class Stream(io.BytesIO):
            headers = Message()

        Stream.headers["content-type"] = "text/event-stream"
        model = GoModel(MODEL, "key", session="fixture",
                        transport=lambda *_args, **_kwargs: Stream(sse({"type": "response.incomplete"})))
        with self.assertRaisesRegex(ContractError, "did not complete"):
            model.call([])
        self.assertEqual(model.input_used, 0)
        self.assertGreater(model.input_reserved, LIMITS.provider_framing_units)
        self.assertEqual(model.output_reserved, LIMITS.model_output_tokens_per_call)

    def test_provider_input_usage_above_reservation_fails_closed_without_settlement(self):
        class Stream(io.BytesIO):
            headers = Message()

        Stream.headers["content-type"] = "text/event-stream"
        response = terminal([])
        response["response"]["usage"]["input_tokens"] = LIMITS.aggregate_input_units + 1
        model = GoModel(MODEL, "key", session="fixture",
                        transport=lambda *_args, **_kwargs: Stream(sse(response)))
        with self.assertRaisesRegex(ContractError, "provider usage exceeds reserved bounds"):
            model.call([])
        self.assertEqual(model.input_used, 0)
        self.assertGreater(model.input_reserved, LIMITS.provider_framing_units)

    def test_incomplete_call_keeps_its_full_output_reservation(self):
        class IncompleteStream(io.BytesIO):
            headers = Message()

        IncompleteStream.headers["content-type"] = "text/event-stream"
        model = GoModel(MODEL, "key", session="fixture",
                        transport=lambda *_args, **_kwargs: IncompleteStream(sse({"type": "response.incomplete"})))
        with self.assertRaisesRegex(ContractError, "did not complete"):
            model.call([])
        self.assertEqual(model.output_reserved, LIMITS.model_output_tokens_per_call)
        self.assertEqual(model.output_used, 0)

    def test_verified_usage_still_enforces_aggregate_output_ceiling(self):
        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        transport = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        model = GoModel(MODEL, "key", session="fixture", transport=transport)
        with patch("issue_planner.model.LIMITS", replace(
            LIMITS, model_output_tokens_per_call=400, aggregate_output_tokens=400,
        )):
            self.assertEqual(model.call([]), [])
            with self.assertRaisesRegex(ContractError, "aggregate output budget exhausted"):
                model.call([])
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(model.output_reserved, 400)

    def test_twenty_completed_model_calls_allowed_twenty_first_fails_before_network(self):
        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        transport = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        model = GoModel(MODEL, "key", session="fixture", transport=transport)
        for _ in range(20):
            self.assertEqual(model.call([]), [])
        with self.assertRaisesRegex(ContractError, "model call budget exhausted"):
            model.call([])
        self.assertEqual(transport.call_count, 20)
        self.assertEqual(model.output_used, 8000)
        self.assertLess(model.output_reserved, LIMITS.aggregate_output_tokens)

    def test_reserved_synthesis_request_disables_tools_without_changing_other_budgets(self):
        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        transport = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        model = GoModel(MODEL, "key", session="fixture", transport=transport)
        self.assertEqual(model.call([], final=True), [])
        payload = json.loads(transport.call_args.args[0].data)
        self.assertEqual(payload["tools"], [])
        self.assertIn("Final synthesis", payload["instructions"])
        self.assertIn('"oneOf"', payload["instructions"])
        self.assertEqual(payload["text"]["format"], {"type": "json_object"})
        self.assertEqual(payload["max_output_tokens"], LIMITS.model_output_tokens_per_call)
        self.assertEqual(model.input_used, 200)
        self.assertEqual(model.output_reserved, 400)


class ExplorationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        subprocess.run(["git", "init", "-q", str(self.path)], check=True)
        (self.path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        (self.path / "escape").symlink_to("/etc/passwd")
        (self.path / ".env").write_text("CREDENTIAL=secret", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.path), "add", "-f", "."], check=True)
        subprocess.run(["git", "-C", str(self.path), "-c", "user.email=test@example.com",
                        "-c", "user.name=Fixture", "commit", "-qm", "fixture"], check=True)

    def test_symlink_and_credentials_never_enter_readable_tree(self):
        checkout = Checkout(str(self.path))
        self.assertEqual(checkout.paths, {"app.py"})
        for path in ("../outside", "escape", ".env", ".git/config"):
            with self.assertRaisesRegex(ContractError, "not a tracked"):
                checkout.call("read", {"path": path})
        (self.path / "app.py").unlink()
        (self.path / "app.py").symlink_to("/etc/passwd")
        with self.assertRaises(OSError):
            checkout.call("read", {"path": "app.py"})

    def test_repeated_tools_and_no_progress_terminate(self):
        checkout = Checkout(str(self.path))
        original = checkout.call("search", {"query": "run", "prefix": ""})
        before = checkout.bytes_read
        again = checkout.call("search", {"query": "run", "prefix": ""})
        self.assertIn(original, again)
        self.assertIn("Repeated identical request", again)
        self.assertEqual(checkout.bytes_read, before)
        self.assertEqual(checkout.calls, 2)
        self.assertEqual(checkout.stalled_calls, 1)
        self.assertIn("def run()", checkout.call("read", {"path": "app.py"}))
        self.assertEqual(checkout.stalled_calls, 0)
        for count, query in enumerate(("none", "unmatched"), 1):
            feedback = checkout.call("search", {"query": query, "prefix": ""})
            self.assertIn("synthesize a proposal", feedback)
            self.assertIn("read a known relevant file", feedback)
            self.assertIn("do not continue searching", feedback)
            self.assertEqual(checkout.stalled_calls, count)
        with self.assertRaisesRegex(ContractError, "no progress"):
            checkout.call("search", {"query": "absent", "prefix": ""})

    def test_repeated_empty_search_still_counts_stalls_and_guides_synthesis(self):
        checkout = Checkout(str(self.path))
        request = {"query": "no-such-match", "prefix": ""}
        first = checkout.call("search", request)
        self.assertIn("synthesize a proposal", first)
        self.assertEqual(checkout.stalled_calls, 1)
        before = checkout.bytes_read
        second = checkout.call("search", request)
        self.assertIn("synthesize a proposal", second)
        self.assertIn("Repeated identical request", second)
        self.assertEqual(checkout.stalled_calls, 2)
        self.assertEqual(checkout.bytes_read, before)
        with self.assertRaisesRegex(ContractError, "exploration made no progress"):
            checkout.call("search", request)
        self.assertEqual(checkout.stalled_calls, LIMITS.no_progress_calls)
        self.assertEqual(checkout.calls, LIMITS.no_progress_calls)

    def test_repeat_loop_counts_tool_calls_and_terminates(self):
        checkout = Checkout(str(self.path))
        request = {"query": "run", "prefix": ""}
        checkout.call("search", request)
        original_bytes = checkout.bytes_read
        for repeat in range(1, LIMITS.no_progress_calls):
            self.assertIn("Repeated identical request", checkout.call("search", request))
            self.assertEqual(checkout.stalled_calls, repeat)
        with self.assertRaisesRegex(ContractError, "no progress"):
            checkout.call("search", request)
        self.assertEqual(checkout.calls, LIMITS.no_progress_calls + 1)
        self.assertEqual(checkout.bytes_read, original_bytes)
        with patch("issue_planner.exploration.LIMITS", replace(LIMITS, tool_calls=checkout.calls)):
            with self.assertRaisesRegex(ContractError, "tool call budget"):
                checkout.call("search", request)

    def test_exploration_trace_categories_counters_and_redaction(self):
        checkout = Checkout(str(self.path))
        secret = "PRIVATE_QUERY_OR_RESULT"
        with patch.object(checkout, "_search", side_effect=[
            secret, secret, "new result", "", "", "",
        ]), redirect_stderr(io.StringIO()) as stderr:
            checkout.call("search", {"query": secret, "prefix": ""})
            checkout.call("search", {"query": secret, "prefix": ""})
            checkout.call("search", {"query": "different", "prefix": ""})
            checkout.call("search", {"query": "new", "prefix": ""})
            checkout.call("search", {"query": "empty1", "prefix": ""})
            checkout.call("search", {"query": "empty2", "prefix": ""})
            with self.assertRaisesRegex(ContractError, "no progress"):
                checkout.call("search", {"query": "empty3", "prefix": ""})
        lines = stderr.getvalue().splitlines()
        self.assertEqual(lines, [
            f"Exploration: tool=search category=new-information calls=1 stalled=0 bytes=0 inspected=0",
            f"Exploration: tool=search category=identical-repeat calls=2 stalled=1 bytes=0 inspected=0",
            f"Exploration: tool=search category=already-seen calls=3 stalled=2 bytes=0 inspected=0",
            f"Exploration: tool=search category=new-information calls=4 stalled=0 bytes=0 inspected=0",
            "Exploration: tool=search category=empty-result calls=5 stalled=1 bytes=0 inspected=0",
            "Exploration: tool=search category=empty-result calls=6 stalled=2 bytes=0 inspected=0",
            "Exploration: tool=search category=empty-result calls=7 stalled=3 bytes=0 inspected=0",
        ])
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(checkout.calls, 7)

    def test_read_trace_does_not_print_path_or_file_content(self):
        (self.path / "app.py").write_text("PRIVATE_FILE_CONTENT\n", encoding="utf-8")
        checkout = Checkout(str(self.path))
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertIn("PRIVATE_FILE_CONTENT", checkout.call("read", {"path": "app.py"}))
        self.assertEqual(stderr.getvalue().splitlines(), [
            "Exploration: tool=read category=new-information calls=1 stalled=0 bytes=21 inspected=1",
        ])
        self.assertNotIn("app.py", stderr.getvalue())
        self.assertNotIn("PRIVATE_FILE_CONTENT", stderr.getvalue())

    def test_repeated_read_uses_cached_bytes_not_the_checkout(self):
        checkout = Checkout(str(self.path))
        request = {"path": "app.py"}
        content = checkout.call("read", request)
        amount = checkout.bytes_read
        (self.path / "app.py").unlink()
        (self.path / "app.py").symlink_to("/etc/passwd")
        repeated = checkout.call("read", request)
        self.assertIn(content, repeated)
        self.assertIn("Repeated identical request", repeated)
        self.assertEqual(checkout.bytes_read, amount)
        self.assertEqual(checkout.inspected, {"app.py"})

    def test_analysis_runner_reports_repeat_loop_as_failed_attempt(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        output = lambda identifier: [{"type": "function_call", "name": "search",
                                      "call_id": identifier, "arguments": '{"query":"run","prefix":""}'}]
        model = Mock(end=time.monotonic() + 20, calls=0, input_used=0, output_used=0)
        model.call.side_effect = [output(str(index)) for index in range(LIMITS.no_progress_calls + 1)]
        model.estimated_cost.return_value = 0
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertIn("issue-planner analysis: exploration made no progress", stderr.getvalue())
        self.assertIn("Exploration: tool=search category=identical-repeat calls=4 stalled=3", stderr.getvalue())
        self.assertEqual(model.call.call_count, LIMITS.no_progress_calls + 1)

    def test_analysis_runner_empty_search_feedback_then_fails_closed(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        output = lambda index: [{"type": "function_call", "name": "search", "call_id": str(index),
                                 "arguments": json.dumps({"query": f"unmatched-{index}", "prefix": ""})}]
        model = Mock(end=time.monotonic() + 20, calls=0, input_used=0, output_used=0)
        model.call.side_effect = [output(index) for index in range(3)]
        model.estimated_cost.return_value = 0
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertIn("Exploration: tool=search category=empty-result calls=3 stalled=3", stderr.getvalue())
        self.assertIn("issue-planner analysis: exploration made no progress", stderr.getvalue())
        self.assertEqual(model.call.call_count, 3)
        self.assertIn("synthesize a proposal", model.call.call_args_list[2].args[0][-1]["output"])

    def test_analysis_runner_rejects_twenty_first_model_call_before_network(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}

        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        provider = Mock(side_effect=lambda *_args, **_kwargs: CompletedStream(sse(terminal([]))))
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=0, calls=0)
        def exhaust(model, _checkout, _source, _clarification_answers):
            for _ in range(21):
                model.call([])
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", side_effect=lambda _model, key, session:
                      GoModel(MODEL, key, session=session, transport=provider)), \
                patch("issue_planner.analyse.explore", side_effect=exhaust), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertIn("issue-planner analysis: model call budget exhausted", stderr.getvalue())
        self.assertEqual(provider.call_count, 20)

    def test_synthesis_reserve_requires_final_proposal_and_preserves_runner_failure(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        model = Mock(end=time.monotonic() + 20, calls=0, input_used=0, output_used=0)
        model.estimated_cost.return_value = 0
        def tool_call(conversation, *, final=False):
            model.calls += 1
            if model.calls > 20:
                raise ContractError("missing synthesis reserve")
            return [{"type": "function_call", "name": "search", "call_id": str(model.calls),
                     "arguments": json.dumps({"query": f"term{model.calls}", "prefix": ""})}]
        model.call.side_effect = tool_call
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=0, calls=1)
        checkout.call.side_effect = lambda *_args: f"new evidence {checkout.call.call_count}"
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertIn("reserved synthesis", stderr.getvalue())
        self.assertEqual(model.calls, 19)
        self.assertEqual(checkout.call.call_count, 18)
        self.assertTrue(model.call.call_args.kwargs["final"])

    def test_synthesis_reserve_keeps_one_schema_correction_call(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        proposal = {"outcome": "no_split", "derived_criteria": [],
                    "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                             "evidence": "Run focused tests"}},
                    "completion": {"integration_criterion": None}}
        model = Mock(end=time.monotonic() + 20, calls=0, input_used=0, output_used=0)
        model.estimated_cost.return_value = 0
        final_modes = []
        def respond(conversation, *, final=False):
            model.calls += 1
            final_modes.append(final)
            if model.calls <= 18:
                return [{"type": "function_call", "name": "search", "call_id": str(model.calls),
                         "arguments": json.dumps({"query": f"term{model.calls}", "prefix": ""})}]
            text = "{}" if model.calls == 19 else json.dumps(proposal)
            return [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": text}]}]
        model.call.side_effect = respond
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=0, calls=1)
        checkout.call.side_effect = lambda *_args: f"new evidence {checkout.call.call_count}"
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                patch("issue_planner.analyse.emit") as emitted, \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            status = analyse.main()
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(final_modes, [False] * 18 + [True, True])
        self.assertEqual(checkout.call.call_count, 18)
        self.assertEqual(emitted.call_args.args[0], "proposal")

    def test_runner_repairs_malformed_json_without_reexploration(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        proposal = {"outcome": "no_split", "derived_criteria": [],
                    "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                             "evidence": "Run focused tests"}},
                    "completion": {"integration_criterion": None}}
        model = Mock(end=time.monotonic() + 20, calls=0, input_used=0, output_used=0)
        model.estimated_cost.return_value = 0
        seen = []
        def respond(conversation, *, final=False):
            model.calls += 1
            seen.append((final, list(conversation)))
            if model.calls == 1:
                return [{"type": "function_call", "name": "read", "call_id": "1",
                         "arguments": '{"path":"app.py"}'}]
            text = '{"outcome":' if model.calls == 2 else json.dumps(proposal)
            return [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": text}]}]
        model.call.side_effect = respond
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=16, calls=1)
        checkout.call.return_value = "def run(): pass"
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                patch("issue_planner.analyse.emit") as emitted, \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 0)
        self.assertEqual([final for final, _ in seen], [False, False, True])
        self.assertEqual(checkout.call.call_count, 1)
        self.assertIn("malformed or ambiguous JSON", seen[-1][1][-1]["content"][0]["text"])
        self.assertIn("category=json path=$", stderr.getvalue())
        self.assertNotIn("def run()", stderr.getvalue())
        self.assertEqual(emitted.call_args.args[0], "proposal")

    def test_ambiguous_multiple_objects_and_schema_errors_are_repaired_once(self):
        source = requirements("Example", "- [ ] Keep the example working")
        good = {"outcome": "no_split", "derived_criteria": [],
                "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                         "evidence": "Run tests"}},
                "completion": {"integration_criterion": None}}
        for bad, category, path in [
            (json.dumps(good) + json.dumps(good), "json", "$"),
            ('{"outcome":"no_split","outcome":"split"}', "json", "$"),
            (json.dumps({**good, "coverage": {"owner-1": {"owner": 1, "contributors": [],
                                                          "evidence": "Run tests"}}}),
             "schema", "$.coverage.owner-1.owner"),
            (json.dumps({**good, "completion": {}}), "schema", "$.completion.integration_criterion"),
        ]:
            with self.subTest(category=category, path=path):
                checkout = Checkout(str(self.path))
                model = Mock(calls=0, end=time.monotonic() + 20)
                seen = []
                def respond(conversation, *, final=False):
                    model.calls += 1
                    seen.append((conversation, final))
                    if model.calls == 1:
                        return [{"type": "function_call", "name": "read", "call_id": "1",
                                 "arguments": '{"path":"app.py"}'}]
                    text = bad if model.calls == 2 else json.dumps(good)
                    return [{"type": "message", "role": "assistant", "content": [
                        {"type": "output_text", "text": text}]}]
                model.call.side_effect = respond
                with redirect_stderr(io.StringIO()) as stderr:
                    result = explore(model, checkout, source)
                self.assertEqual(result["outcome"], "no_split")
                self.assertEqual(checkout.calls, 1)
                self.assertTrue(seen[-1][1])
                self.assertIn(f"category={category} path={path}", stderr.getvalue())
                self.assertIn("Deterministic proposal check failed:", seen[-1][0][-1]["content"][0]["text"])

    def test_multiple_output_segments_are_repaired_without_echoing_content(self):
        source = requirements("Example", "- [ ] Keep the example working")
        checkout = Checkout(str(self.path))
        model = Mock(calls=0, end=time.monotonic() + 20)
        model.call.side_effect = [
            [{"type": "function_call", "name": "read", "call_id": "a", "arguments": '{"path":"app.py"}'}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "secret draft 1"},
                {"type": "output_text", "text": "secret draft 2"}]}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"outcome":"needs_clarification","questions":["Specify scope?"]}'}]}],
        ]
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(explore(model, checkout, source)["outcome"], "needs_clarification")
        self.assertEqual(checkout.calls, 1)
        self.assertIn("category=multiple-output path=$.output", stderr.getvalue())
        self.assertNotIn("secret draft", stderr.getvalue())

    def test_analysis_sends_numbered_answers_with_their_original_questions(self):
        source = requirements("Example", "- [ ] Keep the example working", answers=["1. Yes"])
        context = [{"generation": 1, "questions": ["May results be saved?"], "answer_indexes": [0]}]
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 2, "sources": source,
                  "clarification_answers": context}
        proposal = {
            "outcome": "no_split", "derived_criteria": [],
            "coverage": {"owner-1": {"owner": "parent", "contributors": [], "evidence": "Verify the result"}},
            "completion": {"integration_criterion": None},
        }
        model = Mock(calls=0, end=time.monotonic() + 20, input_used=0, output_used=0)
        model.call.side_effect = [
            [{"type": "function_call", "name": "read", "call_id": "a", "arguments": '{"path":"app.py"}'}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(proposal)}]}],
        ]
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                patch("issue_planner.analyse.emit") as emit, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 0)
        request = json.loads(model.call.call_args_list[0].args[0][0]["content"][0]["text"])
        self.assertEqual(request["requirements"]["answers"], ["1. Yes"])
        self.assertEqual(request["clarification_answers"], context)
        self.assertEqual(emit.call_args.args[1]["outcome"], "no_split")

    def test_untrusted_field_name_is_never_logged(self):
        source = requirements("Example", "- [ ] Keep the example working")
        checkout = Checkout(str(self.path))
        model = Mock(calls=0, end=time.monotonic() + 20)
        model.call.side_effect = [
            [{"type": "function_call", "name": "read", "call_id": "a", "arguments": '{"path":"app.py"}'}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps({
                    "outcome": "no_split", "derived_criteria": [], "coverage": {},
                    "completion": {"integration_criterion": None}, "PRIVATE_SECRET_FIELD": "secret",
                })}]}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"outcome":"needs_clarification","questions":["Which scope?"]}'}]}],
        ]
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(explore(model, checkout, source)["outcome"], "needs_clarification")
        self.assertIn("category=schema path=$.<extra>", stderr.getvalue())
        self.assertNotIn("PRIVATE_SECRET_FIELD", stderr.getvalue())
        self.assertNotIn("secret", stderr.getvalue())

    def test_runner_fails_after_single_schema_repair_without_publishing(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        class Stream(io.BytesIO):
            headers = Message()
        Stream.headers["content-type"] = "text/event-stream"
        def output(index):
            if index == 0:
                result = [{"type": "function_call", "name": "read", "call_id": "a",
                           "arguments": '{"path":"app.py"}'}]
            else:
                result = [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": '{"outcome":"no_split","completion":{}}'}]}]
            return Stream(sse(terminal(result)))
        provider = Mock(side_effect=[output(index) for index in range(3)])
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=16, calls=1)
        checkout.call.return_value = "def run(): pass"
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", side_effect=lambda _model, key, session:
                      GoModel(MODEL, key, session=session, transport=provider)), \
                patch("issue_planner.analyse.emit") as emitted, \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertEqual(provider.call_count, 3)
        self.assertEqual(checkout.call.call_count, 1)
        emitted.assert_not_called()
        self.assertIn("category=schema path=$.derived_criteria", stderr.getvalue())
        self.assertIn("issue-planner analysis:", stderr.getvalue())

    def test_last_two_model_calls_are_synthesis_then_one_repair_with_no_twenty_first(self):
        source = requirements("Example", "- [ ] Keep the example working")
        checkout = Checkout(str(self.path))
        checkout.call("read", {"path": "app.py"})
        model = Mock(calls=18, end=time.monotonic() + 20)
        final_modes = []
        def bad_response(conversation, *, final=False):
            model.calls += 1
            final_modes.append(final)
            if model.calls > LIMITS.model_calls:
                raise AssertionError("repair exceeded model-call budget")
            return [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"outcome":"split","slices":"invalid"}'}]}]
        model.call.side_effect = bad_response
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaisesRegex(
            ContractError, r"missing field at \$\.derived_criteria"
        ):
            explore(model, checkout, source)
        self.assertEqual(model.calls, 20)
        self.assertEqual(final_modes, [True, True])
        self.assertEqual(checkout.calls, 1)
        self.assertIn("category=schema path=$.derived_criteria correction=1/1", stderr.getvalue())

    def test_contract_failure_feeds_exact_error_but_logs_only_category_and_path(self):
        source = requirements("Example", "- [ ] Keep the example working")
        checkout = Checkout(str(self.path))
        bad = {"outcome": "no_split", "derived_criteria": [],
               "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                        "evidence": "Safe evidence"}},
               "completion": {"integration_criterion": None}}
        model = Mock(calls=0, end=time.monotonic() + 20)
        seen = []
        def respond(conversation, *, final=False):
            model.calls += 1
            seen.append((conversation, final))
            if model.calls == 1:
                return [{"type": "function_call", "name": "read", "call_id": "a",
                         "arguments": '{"path":"app.py"}'}]
            item = dict(bad)
            if model.calls == 2:
                item["coverage"] = {"owner-2": bad["coverage"]["owner-1"]}
            return [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(item)}]}]
        model.call.side_effect = respond
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(explore(model, checkout, source)["outcome"], "no_split")
        self.assertEqual(checkout.calls, 1)
        self.assertTrue(seen[-1][1])
        self.assertIn("invalid proposal coverage", seen[-1][0][-1]["content"][0]["text"])
        self.assertIn("category=contract path=$", stderr.getvalue())
        self.assertNotIn("Safe evidence", stderr.getvalue())


    def test_analysis_runner_settles_input_across_tool_history_and_emits_proposal(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        proposal = {"outcome": "no_split", "derived_criteria": [],
                    "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                             "evidence": "Run focused tests"}},
                    "completion": {"integration_criterion": None}}

        class CompletedStream(io.BytesIO):
            headers = Message()

        CompletedStream.headers["content-type"] = "text/event-stream"
        output = lambda index: [{"type": "function_call", "name": "search", "call_id": str(index),
                                 "arguments": json.dumps({"query": f"term{index}", "prefix": ""})}]
        final = [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": json.dumps(proposal)}]}]
        provider = Mock(side_effect=[CompletedStream(sse(terminal(item))) for item in
                                     (output(0), output(1), final)])
        checkout = Mock(paths={"app.py"}, inspected={"app.py"}, bytes_read=0, calls=1)
        checkout.call.side_effect = lambda *_args: "relevant evidence " + "x" * 3500
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.model.LIMITS", replace(LIMITS, aggregate_input_units=20_000)), \
                patch("issue_planner.analyse.GoModel", side_effect=lambda _model, key, session:
                      GoModel(MODEL, key, session=session, transport=provider)), \
                patch("issue_planner.analyse.emit") as emitted, \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            status = analyse.main()
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(provider.call_count, 3)
        self.assertEqual(emitted.call_args.args[0], "proposal")

    def test_twenty_four_tool_calls_allowed_twenty_fifth_fails_closed(self):
        checkout = Checkout(str(self.path))
        with patch.object(checkout, "_search", side_effect=lambda query, _prefix: f"unique {query}") as search:
            for index in range(24):
                self.assertEqual(checkout.call("search", {"query": f"q{index}", "prefix": ""}),
                                 f"unique q{index}")
            with self.assertRaisesRegex(ContractError, "tool call budget exhausted"):
                checkout.call("search", {"query": "q24", "prefix": ""})
        self.assertEqual(checkout.calls, 25)
        self.assertEqual(search.call_count, 24)

    def test_analysis_runner_rejects_twenty_fifth_tool_call(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        output = [{"type": "function_call", "name": "search", "call_id": str(index),
                   "arguments": json.dumps({"query": f"q{index}", "prefix": ""})}
                  for index in range(25)]
        model = Mock(end=time.monotonic() + 20, calls=1, input_used=200, output_used=400)
        model.call.return_value = output
        model.estimated_cost.return_value = 0
        checkout = Checkout(str(self.path))
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch.object(checkout, "_search", side_effect=lambda query, _prefix: f"unique {query}") as search, \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
            self.assertEqual(analyse.main(), 1)
        self.assertIn("issue-planner analysis: tool call budget exhausted", stderr.getvalue())
        self.assertEqual(checkout.calls, 25)
        self.assertEqual(search.call_count, 24)

    def test_file_bytes_and_call_budgets_are_cumulative(self):
        checkout = Checkout(str(self.path))
        with patch("issue_planner.exploration.LIMITS", replace(LIMITS, repository_bytes=5, tool_calls=2)):
            self.assertEqual(checkout.call("read", {"path": "app.py"}), "def r")
            with self.assertRaisesRegex(ContractError, "byte budget"):
                checkout.call("search", {"query": "not its path", "prefix": ""})
            with self.assertRaisesRegex(ContractError, "tool call budget"):
                checkout.call("search", {"query": "anything", "prefix": ""})

    def _large_checkout(self):
        for number in range(32):
            (self.path / f"docs{number:02d}.md").write_text("other content\n" * 400, encoding="utf-8")
        (self.path / "src").mkdir()
        (self.path / "src" / "formatting.py").write_text("def write_dl():\n    pass\n", encoding="utf-8")
        (self.path / "src" / "click").mkdir()
        (self.path / "src" / "click" / "core.py").write_text(
            "def calculate_term_width():\n    return 42\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.path), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.path), "-c", "user.email=test@example.com",
                        "-c", "user.name=Fixture", "commit", "-qm", "large tree"], check=True)
        return Checkout(str(self.path))

    def test_broad_search_keeps_budget_for_a_focused_read(self):
        checkout = self._large_checkout()
        reply = checkout.call("search", {"query": "write_dl", "prefix": ""})
        self.assertIn("Content scan capped", reply)
        self.assertLessEqual(checkout.bytes_read, LIMITS.search_scan_bytes)
        self.assertEqual(checkout.call("search", {"query": "formatting", "prefix": ""}), "src/formatting.py")
        self.assertIn("def write_dl", checkout.call("read", {"path": "src/formatting.py"}))

    def test_distinct_broad_searches_reuse_bounded_file_prefixes(self):
        checkout = self._large_checkout()
        with patch("issue_planner.exploration.LIMITS", replace(LIMITS, search_scan_files=3)):
            self.assertIn("Content scan capped", checkout.call("search", {"query": "write_dl", "prefix": ""}))
            first_bytes = checkout.bytes_read
            self.assertGreater(first_bytes, 0)
            self.assertIn("Content scan capped", checkout.call("search", {"query": "term_width", "prefix": ""}))
        self.assertEqual(checkout.bytes_read, first_bytes)
        self.assertEqual(checkout.calls, 2)
        self.assertEqual(checkout.stalled_calls, 0)
        # A longer focused read of a cached scan prefix still charges new
        # repository bytes and cannot use the cache to escape the byte cap.
        scanned = min(path for path in checkout.inspected if path.startswith("docs"))
        cached_bytes = len(checkout._prefixes[scanned][0])
        self.assertEqual(len(checkout.call("read", {"path": scanned})),
                          min(len((self.path / scanned).read_bytes()), LIMITS.tool_read_bytes))
        self.assertEqual(checkout.bytes_read - first_bytes,
                         min(len((self.path / scanned).read_bytes()), LIMITS.tool_read_bytes)
                         - cached_bytes)
        self.assertLessEqual(checkout.bytes_read, LIMITS.repository_bytes)
        self.assertIn("filename fragments", INSTRUCTION)
        self.assertIn("final JSON proposal", INSTRUCTION)

    def test_cached_prefix_cannot_extend_past_repository_byte_cap(self):
        checkout = self._large_checkout()
        scanned = "docs00.md"
        prefix = checkout._read(scanned, 4_000)
        checkout.bytes_read = LIMITS.repository_bytes - 600
        self.assertEqual(checkout._read(scanned, LIMITS.tool_read_bytes), prefix
                         + (self.path / scanned).read_bytes()[4_000:4_600])
        self.assertEqual(checkout.bytes_read, LIMITS.repository_bytes)
        with self.assertRaisesRegex(ContractError, "repository read byte budget exhausted"):
            checkout._read(scanned, LIMITS.tool_read_bytes)

    def test_analysis_runner_reuses_search_bytes_and_preserves_exit_path(self):
        source = requirements("Example", "- [ ] Keep the example working")
        ticket = {"run": 100, "repository": "R", "parent": "P", "generation": 1, "sources": source}
        source_criterion = next(iter(owner_criteria(source).values()))
        proposal = {"outcome": "no_split", "derived_criteria": [],
                    "coverage": {"owner-1": {"owner": "parent", "contributors": [],
                                             "evidence": "Run focused tests"}},
                    "completion": {"integration_criterion": None}}
        model = Mock(end=time.monotonic() + 20, calls=3, input_used=100, output_used=100)
        model.estimated_cost.return_value = 100
        model.call.side_effect = [
            [{"type": "function_call", "name": "search", "call_id": "a",
              "arguments": '{"query":"run","prefix":""}'}],
            [{"type": "function_call", "name": "search", "call_id": "b",
              "arguments": '{"query":"return","prefix":""}'}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(proposal)}]}],
        ]
        checkout = Checkout(str(self.path))
        environment = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "100", "PLANNER_TICKET": "ticket",
                       "PLANNER_MODEL": MODEL, "OPENCODE_GO_API_KEY": "fixture", "PLANNER_CHECKOUT": str(self.path)}
        with patch.dict(os.environ, environment), patch("issue_planner.analyse.checked_ticket", return_value=ticket), \
                patch("issue_planner.analyse.Checkout", return_value=checkout), \
                patch("issue_planner.analyse.GoModel", return_value=model), \
                patch("issue_planner.analyse.emit") as emitted, \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as stdout:
            status = analyse.main()
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(checkout.bytes_read, len((self.path / "app.py").read_bytes()))
        self.assertEqual(emitted.call_args.args[0], "proposal")
        self.assertEqual(emitted.call_args.args[1]["criteria"][0]["text"], source_criterion)
        self.assertNotIn("issue-planner analysis:", stderr.getvalue())

    def test_distinct_capped_searches_are_progress_not_stalls(self):
        checkout = self._large_checkout()
        # Three capped searches with distinct queries each eliminate new files
        # and carry a query-specific instruction; they are not a stall loop.
        for query in ("write_dl", "term_width", "definition list"):
            self.assertIn("Content scan capped", checkout.call("search", {"query": query, "prefix": ""}))
        self.assertEqual(checkout.calls, 3)
        self.assertEqual(checkout.stalled_calls, 0)

    def test_search_accepts_one_trailing_slash_on_directory_prefix(self):
        checkout = self._large_checkout()
        self.assertIn(
            "src/click/core.py: def calculate_term_width",
            checkout.call("search", {"query": "calculate_term_width", "prefix": "src/click/"}),
        )
        with self.assertRaisesRegex(ContractError, "invalid search prefix"):
            checkout.call("search", {"query": "calculate_term_width", "prefix": "src/click//"})
        with self.assertRaisesRegex(ContractError, "invalid search prefix"):
            checkout.call("search", {"query": "calculate_term_width", "prefix": "/"})

    def test_model_must_inspect_and_cannot_choose_administrative_fields(self):
        checkout = Checkout(str(self.path))
        source = requirements("Example", "- [ ] Keep the example working")
        identifier, criterion = next(iter(owner_criteria(source).items()))
        bad = {
            "outcome": "no_split", "derived_criteria": [],
            "coverage": {"owner-1": {"owner": "parent", "contributors": [], "evidence": "Run tests"}},
            "completion": {"integration_criterion": None}, "labels": ["ai-task"],
        }
        with self.assertRaisesRegex(ContractError, "unexpected"):
            _proposal(json.dumps(bad), source, checkout.paths)
        del bad["labels"]
        model = Mock(calls=0)
        model.end = time.monotonic() + 20
        model.call.side_effect = [
            [{"type": "function_call", "name": "read", "call_id": "test", "arguments": '{"path":"app.py"}'}],
            [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(bad)},
            ]}],
        ]
        expected = {
            "outcome": "no_split", "criteria": [{"id": identifier, "text": criterion}],
            "coverage": {identifier: bad["coverage"]["owner-1"]},
            "completion": {"integration_criterion": None},
        }
        self.assertEqual(explore(model, checkout, source), expected)

    def test_owner_aliases_must_be_covered_and_cannot_be_overridden(self):
        source = requirements("Example", "- [ ] Keep the example working")
        raw = {"outcome": "no_split", "derived_criteria": [], "coverage": {},
               "completion": {"integration_criterion": None}}
        with self.assertRaisesRegex(ContractError, "invalid proposal coverage"):
            _proposal(json.dumps(raw), source, {"app.py"})
        raw["derived_criteria"] = [{"id": "owner-1", "text": "Replace the owner's requirements"}]
        with self.assertRaisesRegex(ContractError, r"invalid string at \$\.derived_criteria\[0\]\.id"):
            _proposal(json.dumps(raw), source, {"app.py"})

    def test_code_display_is_escaped_but_admin_syntax_is_rejected(self):
        sources = requirements("T", "")
        prompt = {"outcome": "needs_clarification", "questions": ["Accept [+] and values < 0?"]}
        checked = _proposal(json.dumps(prompt), sources, {"app.py"})
        self.assertEqual(checked["questions"], ["Accept &#91;+&#93; and values &lt; 0?"])
        for value in ("Apply @owner", "<!-- hidden command -->", "Fixes #12", "::warning::unsafe"):
            prompt["questions"] = [value]
            with self.subTest(value=value), self.assertRaises(ContractError):
                _proposal(json.dumps(prompt), sources, {"app.py"})

    def test_schema_correction_is_bounded_and_cannot_publish_bad_output(self):
        checkout = Checkout(str(self.path))
        source = requirements("Example", "")
        model = Mock(calls=0)
        model.end = time.monotonic() + 20
        invalid = [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": '{"outcome":"split","labels":["unsafe"]}'},
        ]}]
        model.call.side_effect = [
            [{"type": "function_call", "name": "read", "call_id": "one", "arguments": '{"path":"app.py"}'}],
            invalid,
            invalid,
        ]
        with self.assertRaisesRegex(ContractError, r"missing field at \$\.derived_criteria"):
            explore(model, checkout, source)
        self.assertEqual(model.call.call_count, 3)
