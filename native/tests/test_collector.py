"""Exercise the actual collector against an owned fixture; never discovers a game PID."""
import argparse
import hashlib
import json
import struct
import subprocess
import sys
import queue
import threading
import time
import statistics
from contextlib import contextmanager
from pathlib import Path


class OwnedLines:
    """Bound test reads so an implementation failure cannot hang the test runner."""
    def __init__(self, process):
        self.process = process
        self.lines = queue.Queue()
        self.thread = threading.Thread(target=self.pump, daemon=True)
        self.thread.start()

    def pump(self):
        try:
            for line in self.process.stdout:
                self.lines.put(json.loads(line))
        except Exception as error:
            self.lines.put(error)
        finally:
            self.lines.put(None)

    def next(self, timeout=5):
        row = self.lines.get(timeout=timeout)
        if isinstance(row, Exception):
            raise row
        assert row is not None, "owned test process ended without the expected response"
        return row

    def send(self, command):
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        return self.next()


@contextmanager
def packet_fixture(collector, digest):
    """Only child processes created here are queried, mutated or cleaned up."""
    processes = []
    def start(arguments):
        process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        processes.append(process)
        return OwnedLines(process)
    try:
        fixture = start([str(collector), "--fixture"])
        ready = fixture.next()["payload"]
        base = [str(collector), "--pid", str(ready["pid"]), "--expected-path", str(collector),
                "--expected-sha256", digest, "--expected-creation", ready["creation_filetime"]]
        server = start(base + ["--serve", "--metrics"])
        server.identity = server.next()
        assert server.identity["kind"] == "native_identity"
        greeting = server.next()
        assert greeting["kind"] == "native_server_ready" and greeting["payload"]["packet_protocol"] == 1
        server.greeting = greeting["payload"]
        yield fixture, ready, base, server
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                if not process.stdin.closed:
                    process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Popen retains the exact handle for this locally spawned child.
                    process.kill()
                    process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if not stream.closed:
                    stream.close()


def run_packet_tests(collector, digest):
    tests = []
    def passed(name, **details):
        tests.append({"name": name, "passed": True, **details})
    def command(ready):
        return f"read {ready['address']} {len(b'EliteAccessOwnProcessFixture')} {ready['heap_owner_address']} {ready['address']} 4096"
    def object_command(ready):
        return f"object {hex(int(ready['address'], 16) + 256)} {ready['vtable_rva']} 0:8 8:16"
    def pending(row, kind, packet_id=1):
        p = row["payload"]
        assert row["kind"] == kind and p["packet_id"] == packet_id and p["pending"] is True and p["validated"] is False, row
        assert p["product_eligible"] is False and p["atomic_snapshot"] is False and p["aba_excluded"] is False
        assert p["runtime_semantics"] is None and p["mapping_validation"] == "packet_observed_pages_ranges_end_pending_v3"
        assert "diagnostic" not in p
        return p
    def invalid(server, row, reason, packet_id=1):
        p = row["payload"]
        assert row["kind"] == "native_error" and p["reason"] == reason, row
        assert p["packet_id"] == packet_id and p["packet_invalidated"] is True and p["terminal"] is True
        assert p["validated"] is False and p["product_eligible"] is False
        if reason not in ("unstable_double_read", "memory_mapping_changed"):
            assert "diagnostic" not in p
        assert server.next()["kind"] == "native_metrics"
        server.process.wait(timeout=5)
        assert server.process.returncode == 2

    with packet_fixture(collector, digest) as (fixture, ready, base, server):
        assert server.greeting.get("object_compact_hex") is True
        pending(server.send("begin 3 10000"), "native_packet_started")
        first = pending(server.send(command(ready)), "native_pending_sample")
        assert isinstance(first.get("capture_window_ns"), int) and first["capture_window_ns"] >= 0
        assert bytes.fromhex(first["bytes_hex"]) == b"EliteAccessOwnProcessFixture"
        fields = pending(server.send(object_command(ready)), "native_pending_object_snapshot")
        assert isinstance(fields.get("capture_window_ns"), int) and fields["capture_window_ns"] >= 0
        assert all(x["stable"] and "first_hex" in x and "second_hex" not in x for x in fields["fields"])
        pending(server.send(command(ready)), "native_pending_sample")
        result = server.send("end 1")
        p = result["payload"]
        assert result["kind"] == "native_packet_finished" and p["validated"] is True and p["pending"] is False
        assert (p["packet_id"], p["commands"], p["first_command_id"], p["last_command_id"], p["command_id"]) == (1, 3, 2, 4, 5)
        assert p["mapping_validation"] == "packet_observed_pages_initial_ranges_and_end_v3" and p["anchors"] == 2
        assert p["anchor_validation"] == "per_request_and_end" and p["identity_and_file_verified_at_end"] is True
        assert p["product_eligible"] is False and p["atomic_snapshot"] is False and p["aba_excluded"] is False
        assert server.send(command(ready))["kind"] == "native_sample"
        passed("packet_mixed_reads_are_pending_until_matching_validated_end")
        # A different mapping in the next packet is valid only after fresh first use.
        assert fixture.send("protect-readonly")["kind"] == "fixture_readonly"
        pending(server.send("begin 1 10000"), "native_packet_started", 7)
        pending(server.send(command(ready)), "native_pending_sample", 7)
        assert server.send("end 7")["payload"]["validated"] is True
        passed("packet_end_not_charged_to_budget_and_next_scope_discards_cache")

    with packet_fixture(collector, digest) as (_, ready, base, server):
        size = 40
        transcript = (command(ready) + "\n") * size
        ordinary = subprocess.run(base + ["--serve", "--metrics"], input=transcript + "quit\n", capture_output=True, text=True, timeout=10)
        batched = subprocess.run(base + ["--serve", "--metrics"], input=f"begin {size} 10000\n" + transcript + "end 1\nquit\n", capture_output=True, text=True, timeout=10)
        a, b = ([json.loads(line) for line in process.stdout.splitlines()] for process in (ordinary, batched))
        assert ordinary.returncode == batched.returncode == 0
        assert sum(r["kind"] == "native_sample" for r in a) == size
        assert sum(r["kind"] == "native_pending_sample" for r in b) == size and not any(r["kind"] == "native_sample" for r in b)
        assert a[-1]["payload"]["VirtualQueryEx"]["calls"] == 2 + 2 * size
        finished = next(row["payload"] for row in b if row["kind"] == "native_packet_finished")
        assert finished["mapping_validation"] == "packet_observed_pages_initial_ranges_and_end_v3"
        assert finished["mapping_pages"] == finished["mapping_initial_ranges"] == finished["mapping_end_queries"] == 1
        assert b[-1]["payload"]["VirtualQueryEx"]["calls"] == 2 + finished["mapping_initial_ranges"] + finished["mapping_end_queries"]
        assert b[-1]["payload"]["sha256"]["calls"] == 1
        passed("packet_queries_observed_pages_at_first_use_and_end", unscoped_queries=a[-1]["payload"]["VirtualQueryEx"]["calls"], scoped_queries=b[-1]["payload"]["VirtualQueryEx"]["calls"])

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        server.send("begin 3 10000")
        pending(server.send(command(ready)), "native_pending_sample")
        assert fixture.send("protect-readonly")["kind"] == "fixture_readonly"
        # Reads remain possible after this change: only final mapping validation catches it.
        pending(server.send(command(ready)), "native_pending_sample")
        rejected = server.send("end 1")
        invalid(server, rejected, "memory_mapping_changed")
        diagnostic = rejected["payload"]["diagnostic"]
        assert diagnostic["stage"] == "packet_end" and diagnostic["target"] == "recorded_page"
        assert diagnostic["address"] == ready["address"] and diagnostic["size"] == 4096
        previous, observed = diagnostic["previous_region"], diagnostic["observed_region"]
        assert previous["start"] == observed["start"] == ready["address"]
        assert previous["size"] == observed["size"] == 4096
        assert previous["allocation"] == observed["allocation"] == ready["address"]
        assert previous["protect"] == 4 and observed["protect"] == 2
        assert previous["state"] == observed["state"] == 0x1000
        passed("packet_readable_protection_change_invalidates_all_pending_results")

    for stage, request_kind in (("between", "owner"), ("end", "owner"), ("between", "vtable"), ("end", "vtable")):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            server.send("begin 3 10000")
            request = command(ready) if request_kind == "owner" else object_command(ready)
            server.send(request)
            change = "invalidate" if request_kind == "owner" else "invalidate-vtables"
            fixture.send(change)
            reason = "packet_anchor_changed_at_end" if stage == "end" else ("owner_anchor_mismatch" if request_kind == "owner" else "object_vtable_mismatch")
            rejected = server.send("end 1" if stage == "end" else request)
            invalid(server, rejected, reason)
            if stage == "end":
                mismatch = rejected['payload']['anchor_mismatch']
                assert mismatch['phase'] == 'packet_end'
                assert int(mismatch['observed_owner'], 0) == 0
                if request_kind == 'owner':
                    assert int(mismatch['owner_slot'], 0) == int(ready['heap_owner_address'], 0)
                    assert int(mismatch['expected_owner'], 0) == int(ready['address'], 0)
                else:
                    assert int(mismatch['owner_slot'], 0) == int(ready['address'], 0) + 256
                    assert int(mismatch['expected_owner'], 0) != 0
            else:
                assert 'anchor_mismatch' not in rejected['payload']
            passed(f"packet_{request_kind}_replacement_{stage}_invalidates_scope")

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        assert server.greeting["packet_end_retry"] is True
        pending(server.send("begin 1 10000"), "native_packet_started")
        previous = pending(server.send(command(ready)), "native_pending_sample")
        replacement = fixture.send("relocate-owner")
        assert replacement["kind"] == "fixture_owner_relocated"
        address = replacement["payload"]["address"]
        discarded = server.send("end_retry 1")
        assert discarded["kind"] == "native_packet_discarded"
        rejected = discarded["payload"]
        assert all(rejected[key] == previous[key] for key in ("pid", "creation_filetime", "build_id", "packet_id"))
        assert (rejected["command_id"], rejected["commands"]) == (3, 1)
        assert rejected["reason"] == "packet_anchor_changed_at_end" and rejected["packet_invalidated"] is True
        assert all(rejected[key] is False for key in ("pending", "validated", "product_eligible", "atomic_snapshot", "aba_excluded"))
        assert rejected["anchor_mismatch"] == {"phase": "packet_end", "owner_slot": ready["heap_owner_address"],
                                                  "expected_owner": ready["address"], "observed_owner": address}

        pending(server.send("begin 1 10000"), "native_packet_started", 4)
        expected = b"FreshOwnedReplacement"
        request = f"read {address} {len(expected)} {ready['heap_owner_address']} {address} 4096"
        current = pending(server.send(request), "native_pending_sample", 4)
        assert bytes.fromhex(current["bytes_hex"]) == expected
        finished = server.send("end_retry 4")
        assert finished["kind"] == "native_packet_finished"
        p = finished["payload"]
        assert (p["packet_id"], p["commands"], p["first_command_id"], p["last_command_id"], p["command_id"]) == (4, 1, 5, 5, 6)
        assert p["pending"] is False and p["validated"] is True and p["identity_and_file_verified_at_end"] is True
        assert "anchor_mismatch" not in p
        pending(server.send("begin 1 10000"), "native_packet_started", 7)
        invalid(server, server.send(command(ready)), "owner_anchor_mismatch", 7)
        passed("packet_end_retry_discards_old_scope_and_checks_new_owner_in_same_server")

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        pending(server.send("begin 1 10000"), "native_packet_started")
        pending(server.send(command(ready)), "native_pending_sample")
        assert fixture.send("protect-readonly")["kind"] == "fixture_readonly"
        invalid(server, server.send("end_retry 1"), "memory_mapping_changed")
        passed("packet_end_retry_keeps_other_end_failures_terminal")

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        server.send("begin 2 10000")
        server.send(command(ready))
        fixture.process.stdin.write("exit\n"); fixture.process.stdin.flush()
        fixture.process.wait(timeout=5)
        invalid(server, server.next(), "process_exited_or_identity_changed")
        passed("packet_detects_target_exit_while_waiting_for_next_command")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        started = time.monotonic()
        server.send("begin 2 100")
        invalid(server, server.next(), "packet_time_limit_exceeded")
        assert time.monotonic() - started < 5
        passed("packet_idle_deadline_requires_no_followup_input")

    for name, last, reason in (
        ("command_limit", "read", "packet_command_limit_exceeded"),
        ("nested_begin", "begin 2 10000", "packet_nested_begin"),
        ("wrong_end_id", "end 99", "packet_id_mismatch"),
        ("wrong_retry_end_id", "end_retry 99", "packet_id_mismatch"),
        ("malformed_retry_end", "end_retry 1 extra", "packet_end_requires_id"),
        ("quit_without_end", "quit", "packet_incomplete_quit"),
        ("eof_without_end", None, "packet_incomplete_eof"),
        ("malformed_command", "nonsense", "unknown_server_command"),
        ("oversized_command", "x" * 4097, "command_line_exceeds_4096"),
    ):
        with packet_fixture(collector, digest) as (_, ready, _, server):
            server.send(f"begin {1 if name == 'command_limit' else 2} 10000")
            server.send(command(ready))
            if last is None:
                server.process.stdin.close()
                response = server.next()
            else:
                response = server.send(command(ready) if last == "read" else last)
            invalid(server, response, reason)
            passed(f"packet_{name}_invalidates_prior_pending_results")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        for line in ("begin 0 1", "begin 12001 1", "begin 1 0", "begin 1 300001", "begin -1 10", "begin 1", "end 1"):
            rejected = server.send(line)
            assert rejected["kind"] == "native_error" and rejected["payload"]["terminal"] is False
            assert "packet_id" not in rejected["payload"]
        assert server.send(command(ready))["kind"] == "native_sample"
        passed("packet_invalid_begin_and_unmatched_end_preserve_unscoped_mode")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        server.send("begin 2 10000")
        pending(server.send(command(ready)), "native_pending_sample")
        invalid(server, server.send(object_command(ready) + " 3840:8"), "range_not_readable")
        passed("packet_partial_object_field_failure_is_terminal_not_accepted_snapshot")

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        fixture.send("churn")
        saw_unstable = False
        for _attempt in range(5):
            started = server.send("begin 50 10000")
            assert started["kind"] == "native_packet_started", started
            packet_id = started["payload"]["packet_id"]
            for _ in range(50):
                response = server.send(object_command(ready))
                if response["kind"] == "native_error":
                    invalid(server, response, "unstable_double_read", packet_id=packet_id)
                    diagnostic = response["payload"]["diagnostic"]
                    assert diagnostic["stage"] == "double_read" and diagnostic["target"] == "object_field"
                    assert int(diagnostic["address"], 16) == int(ready["address"], 16) + 264
                    assert diagnostic["size"] == 16 and 0 <= diagnostic["first_difference_offset"] < 8
                    assert {"first_hex", "second_hex", "excerpt_offset"}.isdisjoint(diagnostic)
                    saw_unstable = True
                    break
                pending(response, "native_pending_object_snapshot", packet_id=packet_id)
            if saw_unstable:
                break
            finished = server.send(f"end {packet_id}")
            assert finished["kind"] == "native_packet_finished", finished
        assert saw_unstable, "fixture did not expose a changing field in 250 attempts"
        fixture.send("stop-churn")
        passed("packet_changing_bytes_invalidate_entire_scope")

    for target in ("data", "module"):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            rva = int(fixture.send("churn")["payload"]["module_counter_rva"], 16)
            if target == "data":
                owner = int(ready["address"], 16)
                slot = int(ready["heap_owner_address"], 16)
                address, size, counter_offset = owner + 128, 256, 136
                request = f"read {address} {size} {slot} {owner} 4096"
                kind = "native_pending_sample"
            else:
                size, counter_offset = 8, 0
                request = f"module {rva} {size}"
                kind = "native_pending_module_sample"
                address = int(server.identity["payload"]["module_base"], 16) + rva
            saw_unstable = False
            for _attempt in range(5):
                started = server.send("begin 50 10000")
                assert started["kind"] == "native_packet_started", started
                packet_id = started["payload"]["packet_id"]
                for _ in range(50):
                    response = server.send(request)
                    if response["kind"] == "native_error":
                        invalid(server, response, "unstable_double_read", packet_id=packet_id)
                        diagnostic = response["payload"]["diagnostic"]
                        assert diagnostic["stage"] == "double_read" and diagnostic["target"] == target
                        assert int(diagnostic["address"], 16) == address and diagnostic["size"] == size
                        offset, difference = diagnostic["excerpt_offset"], diagnostic["first_difference_offset"]
                        first, second = map(bytes.fromhex, (diagnostic["first_hex"], diagnostic["second_hex"]))
                        assert counter_offset <= difference < counter_offset + 8
                        assert offset == max(0, difference - 8)
                        assert len(first) == len(second) == min(16, size - offset)
                        assert first[:difference - offset] == second[:difference - offset]
                        assert first[difference - offset] != second[difference - offset]
                        saw_unstable = True
                        break
                    pending(response, kind, packet_id=packet_id)
                if saw_unstable:
                    break
                finished = server.send(f"end {packet_id}")
                assert finished["kind"] == "native_packet_finished", finished
            assert saw_unstable, f"fixture did not expose changing {target} bytes in 250 attempts"
            fixture.send("stop-churn")
            passed(f"packet_changing_{target}_retains_only_bounded_difference_excerpt")

    for scenario in ("unchanged", "boundary_changed_before_lower_read", "boundary_changed_at_end"):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            low, high = int(ready["wide_address"], 16), int(ready["wide_high_address"], 16)
            server.send("begin 2 10000")
            pending(server.send(f"read {high} 8 {high + 64} {high} 4096"), "native_pending_sample")
            if scenario == "boundary_changed_before_lower_read":
                fixture.send("protect-wide-last-readonly")
            lower = server.send(f"read {low} 8 {low + 64} {low} 4096")
            pending(lower, "native_pending_sample")
            if scenario == "boundary_changed_at_end":
                fixture.send("protect-wide-last-readonly")
            result = server.send("end 1")["payload"]
            assert result["validated"] and result["mapping_pages"] == 2 and result["mapping_initial_ranges"] == 2 and result["mapping_end_queries"] == 1
            assert result["mapping_validation"] == "packet_observed_pages_initial_ranges_and_end_v3"
            server.send("quit")
            queries = server.next()["payload"]["VirtualQueryEx"]["calls"]
            assert queries == 2 + result["mapping_initial_ranges"] + result["mapping_end_queries"]
            passed(f"packet_high_then_low_page_{scenario}")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        low, high = int(ready["wide_address"], 16), int(ready["wide_high_address"], 16)
        server.send("begin 2 10000")
        pending(server.send(f"read {low} 8 {low + 64} {low} 4096"), "native_pending_sample")
        pending(server.send(f"read {high} 8 {high + 64} {high} 4096"), "native_pending_sample")
        end = server.send("end 1")["payload"]
        assert end["validated"] and end["mapping_pages"] == 2
        assert end["mapping_initial_ranges"] == end["mapping_end_queries"] == 1
        server.send("quit")
        assert server.next()["payload"]["VirtualQueryEx"]["calls"] == 2 + 1 + 1
        passed("packet_low_then_high_shares_initial_range_and_end_query")

    # Initial RW and RO page baselines can coexist when both remain unchanged.
    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low, high = int(ready["wide_address"], 16), int(ready["wide_high_address"], 16)
        assert fixture.send("protect-wide-page-2-readonly")["kind"] == "fixture_wide_page_readonly"
        server.send("begin 2 10000")
        pending(server.send(f"read {low} 8 {low + 64} {low} 4096"), "native_pending_sample")
        pending(server.send(f"read {high} 8 {high + 64} {high} 4096"), "native_pending_sample")
        end = server.send("end 1")["payload"]
        assert end["validated"] and end["mapping_pages"] == 2
        assert end["mapping_initial_ranges"] == end["mapping_end_queries"] == 2
        passed("packet_distinct_unchanged_page_protections_validate")

    # Observe page 0 and page 2, not the intervening page. A mutation of page 1
    # must not be mistaken for a mutation of either observed page.
    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low = int(ready["wide_address"], 16)
        server.send("begin 1 10000")
        pending(server.send(f"read {low} 8 {low + 8192 + 128} {low} 4096"), "native_pending_sample")
        changed = fixture.send("protect-wide-page-1-noaccess")
        assert changed["kind"] == "fixture_wide_page_noaccess" and changed["payload"]["page_index"] == 1
        end = server.send("end 1")["payload"]
        assert end["validated"] and end["mapping_pages"] == 2 and end["mapping_page_size"] == 4096
        assert end["mapping_end_queries"] == 2
        passed("packet_unobserved_gap_does_not_enter_page_ledger")

    # Page 1 inherits the earlier region's RW baseline, even though it is
    # actually first accessed after being changed to RO. End must reject it.
    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low = int(ready["wide_address"], 16)
        server.send("begin 2 10000")
        pending(server.send(f"read {low} 8 {low + 64} {low} 4096"), "native_pending_sample")
        changed = fixture.send("protect-wide-page-1-readonly")
        assert changed["kind"] == "fixture_wide_page_readonly" and changed["payload"]["page_index"] == 1
        page1 = low + 4096
        pending(server.send(f"read {page1} 8 {page1 + 64} {page1} 4096"), "native_pending_sample")
        rejected = server.send("end 1")
        invalid(server, rejected, "memory_mapping_changed")
        diag = rejected["payload"]["diagnostic"]
        assert diag["stage"] == "packet_end" and diag["target"] == "recorded_page"
        assert int(diag["address"], 16) == page1 and diag["size"] == 4096
        assert diag["previous_region"]["protect"] == 4 and diag["observed_region"]["protect"] == 2
        passed("packet_unobserved_page_inherits_initial_region_baseline")

    # A different packet must discard all prior initial regions. A page made
    # RO after the previous successful packet gets a new RO baseline.
    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low = int(ready["wide_address"], 16)
        page1 = low + 4096
        pending(server.send("begin 1 10000"), "native_packet_started")
        pending(server.send(f"read {low} 8 {low + 64} {low} 4096"), "native_pending_sample")
        assert server.send("end 1")["payload"]["validated"] is True
        assert fixture.send("protect-wide-page-1-readonly")["kind"] == "fixture_wide_page_readonly"
        pending(server.send("begin 1 10000"), "native_packet_started", 4)
        pending(server.send(f"read {page1} 8 {page1 + 64} {page1} 4096"), "native_pending_sample", 4)
        end = server.send("end 4")["payload"]
        assert end["validated"] and end["mapping_pages"] == end["mapping_initial_ranges"] == end["mapping_end_queries"] == 1
        assert end["mapping_validation"] == "packet_observed_pages_initial_ranges_and_end_v3"
        passed("packet_new_scope_discards_initial_range_cache")

    # Page 2 is observed RO before page 0 is queried. After page 2 is made RW,
    # a later page 0 query spans it but must not replace page 2's RO baseline.
    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low = int(ready["wide_address"], 16)
        high = low + 8192
        server.send("begin 2 10000")
        assert fixture.send("protect-wide-page-2-readonly")["kind"] == "fixture_wide_page_readonly"
        pending(server.send(f"read {high} 8 {high + 64} {high} 4096"), "native_pending_sample")
        assert fixture.send("protect-wide-page-2-readwrite")["kind"] == "fixture_wide_page_readwrite"
        pending(server.send(f"read {low} 8 {low + 64} {low} 4096"), "native_pending_sample")
        rejected = server.send("end 1")
        invalid(server, rejected, "memory_mapping_changed")
        diagnostic = rejected["payload"]["diagnostic"]
        assert diagnostic["stage"] == "packet_end" and diagnostic["target"] == "recorded_page"
        assert int(diagnostic["address"], 16) == high and diagnostic["size"] == 4096
        assert diagnostic["previous_region"]["protect"] == 2 and diagnostic["observed_region"]["protect"] == 4
        passed("packet_merged_current_region_checks_each_initial_page_attributes")

    for change, expected_kind in (("readonly", "fixture_wide_page_readonly"),
                                  ("noaccess", "fixture_wide_page_noaccess"),
                                  ("decommit", "fixture_wide_page_decommitted")):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            low = int(ready["wide_address"], 16)
            server.send("begin 1 10000")
            # This one read observes the last two bytes of page 0 and first
            # two of page 1; only page 0 holds its independent owner slot.
            pending(server.send(f"read {low + 4094} 4 {low + 64} {low} 8192"), "native_pending_sample")
            changed = fixture.send(f"{'decommit' if change == 'decommit' else 'protect'}-wide-page-1" + ("" if change == "decommit" else f"-{change}"))
            assert changed["kind"] == expected_kind and changed["payload"]["page_index"] == 1
            rejected = server.send("end 1")
            invalid(server, rejected, "memory_mapping_changed")
            diag = rejected["payload"]["diagnostic"]
            assert diag["stage"] == "packet_end" and diag["target"] == "recorded_page"
            assert int(diag["address"], 16) == low + 4096 and diag["size"] == 4096
            passed(f"packet_cross_page_observed_page_{change}_invalidates")

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        low = int(ready["wide_address"], 16)
        server.send("begin 1 10000")
        pending(server.send(f"read {low} 8 {low + 8192 + 128} {low} 4096"), "native_pending_sample")
        changed = fixture.send("protect-wide-page-2-readonly")
        assert changed["kind"] == "fixture_wide_page_readonly" and changed["payload"]["page_index"] == 2
        rejected = server.send("end 1")
        invalid(server, rejected, "memory_mapping_changed")
        diag = rejected["payload"]["diagnostic"]
        assert diag["stage"] == "packet_end" and diag["target"] == "recorded_page"
        assert int(diag["address"], 16) == low + 8192
        passed("packet_distinct_owner_page_protection_change_invalidates")

    for change in ("noaccess", "decommit"):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            low = int(ready["wide_address"], 16)
            server.send("begin 1 10000")
            pending(server.send(f"read {low} 8 {low + 8192 + 128} {low} 4096"), "native_pending_sample")
            name = "decommit-wide-page-2" if change == "decommit" else "protect-wide-page-2-noaccess"
            assert fixture.send(name)["payload"]["page_index"] == 2
            # Anchor reread currently precedes page revalidation, so an
            # unreadable/decommitted owner is rejected at the read boundary.
            invalid(server, server.send("end 1"), "read_failed_or_partial")
            passed(f"packet_distinct_owner_page_{change}_invalidates")

    for request_kind in ("module", "object_vtable"):
        with packet_fixture(collector, digest) as (fixture, ready, _, server):
            server.send("begin 1 10000")
            request = (f"module {ready['vtable_rva']} 8" if request_kind == "module"
                       else object_command(ready))
            pending(server.send(request), "native_pending_module_sample" if request_kind == "module"
                    else "native_pending_object_snapshot")
            assert fixture.send("protect-fixture-vtable-readwrite")["kind"] == "fixture_vtable_readwrite"
            rejected = server.send("end 1")
            invalid(server, rejected, "memory_mapping_changed")
            diag = rejected["payload"]["diagnostic"]
            address = int(server.identity["payload"]["module_base"], 16) + int(ready["vtable_rva"], 16)
            assert diag["stage"] == "packet_end" and diag["target"] == "recorded_page"
            assert int(diag["address"], 16) <= address < int(diag["address"], 16) + diag["size"]
            passed(f"packet_{request_kind}_image_page_protection_change_invalidates")

    with packet_fixture(collector, digest) as (_, ready, base, server):
        # Two queued chunks fill the bounded reader while quit is being handled.
        transcript = "quit\n" + ("x" * 4096 + "\n") * 20
        result = subprocess.run(base + ["--serve"], input=transcript, capture_output=True, text=True, timeout=5)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert result.returncode == 0 and rows[-1]["kind"] == "native_server_stopped"
        assert rows[-1]["payload"]["commands"] == 0
        passed("event_reader_quit_cancels_full_bounded_input_queue")
        result = subprocess.run(base + ["--serve"], input=command(ready), capture_output=True, text=True, timeout=5)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert result.returncode == 0 and rows[-2]["kind"] == "native_sample" and rows[-1]["kind"] == "native_server_stopped"
        passed("event_reader_eof_preserves_unterminated_final_command")
        result = subprocess.run(base + ["--serve"], input="x" * 4097 + "\n" + command(ready) + "\nquit\n", capture_output=True, text=True, timeout=5)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert result.returncode == 0 and rows[2]["payload"]["reason"] == "command_line_exceeds_4096"
        assert rows[3]["kind"] == "native_sample"
        passed("event_reader_long_line_is_drained_before_unscoped_recovery")

    with packet_fixture(collector, digest) as (_, _, _, server):
        server.send("begin 2 100")
        server.process.stdin.write("read "); server.process.stdin.flush()
        invalid(server, server.next(), "packet_time_limit_exceeded")
        passed("event_reader_partial_command_does_not_block_packet_deadline")

    with packet_fixture(collector, digest) as (_, _, _, server):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        def cpu_seconds():
            values = [wintypes.FILETIME() for _ in range(4)]
            assert kernel.GetProcessTimes(wintypes.HANDLE(int(server.process._handle)), *[ctypes.byref(value) for value in values])
            return sum((value.dwHighDateTime << 32) | value.dwLowDateTime for value in values[2:]) / 10000000
        server.send("begin 1 10000")
        before = cpu_seconds()
        time.sleep(0.25)
        used = cpu_seconds() - before
        assert used < 0.05, used
        assert server.send("end 1")["payload"]["validated"]
        passed("event_reader_idle_wait_does_not_spin", idle_seconds=0.25, process_cpu_seconds=used)

    with packet_fixture(collector, digest) as (fixture, ready, _, server):
        assert server.greeting["vtable_scan_protocol"] == 1
        expected_hits = [int(ready["address"], 16) + 256, int(ready["address"], 16) + 512]
        vtable_rva_int = int(ready["vtable_rva"], 16)
        scan_row = server.send(f"scan_vtable {ready['vtable_rva']} 8 3000")
        assert scan_row["kind"] == "native_vtable_scan", scan_row
        p = scan_row["payload"]
        assert p["command_id"] == 1 and p["pid"] == ready["pid"]
        assert str(p["creation_filetime"]) == str(ready["creation_filetime"]) and p["build_id"] == digest
        assert int(p["vtable_rva"], 16) == vtable_rva_int
        assert [int(h, 16) for h in p["hits"]] == expected_hits, p
        assert p["hit_count"] == 2 and p["scanned_bytes"] > 0 and p["complete"] is True
        assert isinstance(p["elapsed_ms"], int) and p["elapsed_ms"] >= 0
        assert p["runtime_semantics"] is None
        limited = server.send(f"scan_vtable {ready['vtable_rva']} 1 3000")
        assert limited["kind"] == "native_vtable_scan", limited
        lp = limited["payload"]
        assert lp["hit_count"] == 1 and len(lp["hits"]) == 1 and lp["complete"] is False
        assert int(lp["hits"][0], 16) in expected_hits
        # A search in slices goes on where the last one stopped and still finds every object once.
        assert server.greeting["vtable_scan_resume"] is True and int(p["next_address"], 16) == 0
        sliced, start = [], 0
        for _ in range(3):
            part = server.send(f"scan_vtable {ready['vtable_rva']} 1 3000 {hex(start)}")["payload"]
            sliced += [int(h, 16) for h in part["hits"]]
            start = int(part["next_address"], 16)
            if not start:
                break
        assert sliced == expected_hits and start == 0, (sliced, start)
        start, slices = 0, 0
        timed = []
        while slices == 0 or start:
            part = server.send(f"scan_vtable {ready['vtable_rva']} 8 1 {hex(start)}")["payload"]
            timed += [int(h, 16) for h in part["hits"]]
            following = int(part["next_address"], 16)
            assert not following or following > start, (start, following)
            start, slices = following, slices + 1
            assert slices < 5000
        assert timed == expected_hits, timed
        passed("server_scan_vtable_resumes", slices=slices)
        for bad_line, reason in (
            ("scan_vtable", "scan_vtable_requires_rva"),
            (f"scan_vtable {ready['vtable_rva']} 8 3000 0x7", "scan_vtable_start_invalid"),
            (f"scan_vtable {ready['vtable_rva']} 8 3000 0xfffffffffffffff8", "scan_vtable_start_invalid"),
            ("scan_vtable 0xffffffff", "scan_vtable_rva_outside_image"),
            (f"scan_vtable {ready['vtable_rva']} 0 3000", "scan_vtable_max_hits_invalid"),
            (f"scan_vtable {ready['vtable_rva']} 65 3000", "scan_vtable_max_hits_invalid"),
            (f"scan_vtable {ready['vtable_rva']} 8 0", "scan_vtable_max_ms_invalid"),
            (f"scan_vtable {ready['vtable_rva']} 8 15001", "scan_vtable_max_ms_invalid"),
            (f"scan_vtable {ready['vtable_rva']} 8 3000 0x0 extra", "unexpected_server_argument"),
        ):
            err = server.send(bad_line)
            assert err["kind"] == "native_error" and err["payload"]["reason"] == reason and err["payload"]["terminal"] is False, (bad_line, err)
        # Fast packet object_fields validation + recoverable object_vtable_mismatch discard
        fast_started = server.send("begin_fast 8 5000")
        assert fast_started["kind"] == "native_packet_started" and fast_started["payload"]["mapping_validation"] == "packet_rpm_anchors_fast_v1"
        fast_pid = fast_started["payload"]["packet_id"]
        fast_obj = server.send(object_command(ready))
        assert fast_obj["kind"] == "native_pending_object_snapshot" and fast_obj["payload"]["mapping_validation"] == "packet_rpm_anchors_fast_v1"
        fast_end = server.send(f"end_retry {fast_pid}")
        assert fast_end["kind"] == "native_packet_finished" and fast_end["payload"]["validated"] is True
        fast2 = server.send("begin_fast 8 5000")
        fast2_pid = fast2["payload"]["packet_id"]
        discarded_vt = server.send(f"object {hex(int(ready['address'], 16) + 256)} 0 0:8")
        assert discarded_vt["kind"] == "native_packet_discarded" and discarded_vt["payload"]["reason"] == "object_vtable_mismatch"
        assert discarded_vt["payload"]["packet_id"] == fast2_pid and discarded_vt["payload"]["packet_invalidated"] is True
        # Server still alive after fast-packet vtable mismatch discard
        after_scan = server.send(f"scan_vtable {ready['vtable_rva']}")
        assert after_scan["kind"] == "native_vtable_scan" and after_scan["payload"]["hit_count"] == 2
        # Fast packet timeout discards cleanly on next command without killing the collector server
        fast3 = server.send("begin_fast 8 20")
        fast3_pid = fast3["payload"]["packet_id"]
        time.sleep(0.06)
        discarded_to = server.send(object_command(ready))
        assert discarded_to["kind"] == "native_packet_discarded" and discarded_to["payload"]["reason"] == "packet_time_limit_exceeded", discarded_to
        assert discarded_to["payload"]["packet_id"] == fast3_pid and discarded_to["payload"]["packet_invalidated"] is True
        after_to_scan = server.send(f"scan_vtable {ready['vtable_rva']}")
        assert after_to_scan["kind"] == "native_vtable_scan" and after_to_scan["payload"]["hit_count"] == 2
        passed("server_scan_vtable_and_fast_object_snapshot_verified")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        server.send("begin 2 10000")
        invalid(server, server.send(f"scan_vtable {ready['vtable_rva']} 8 3000"), "scan_vtable_forbidden_in_packet")
        passed("server_scan_vtable_rejected_inside_packet")

    with packet_fixture(collector, digest) as (_, ready, _, server):
        # Fast packet expiring past the 200 ms WAIT_TIMEOUT loop must stay alive and discard on the next command.
        fast_idle = server.send("begin_fast 8 100")
        fast_idle_pid = fast_idle["payload"]["packet_id"]
        time.sleep(0.35)
        assert server.process.poll() is None
        discarded_read = server.send(command(ready))
        assert server.process.poll() is None
        dp = discarded_read["payload"]
        assert discarded_read["kind"] == "native_packet_discarded" and dp["reason"] == "packet_time_limit_exceeded", discarded_read
        assert dp["packet_id"] == fast_idle_pid and dp["commands"] == 0 and dp["packet_invalidated"] is True
        assert dp["pending"] is False and dp["validated"] is False
        # Also cover end_retry after a fast packet with one completed read expires past 200 ms.
        fast_end_exp = server.send("begin_fast 8 80")
        fast_end_pid = fast_end_exp["payload"]["packet_id"]
        pending_fast = server.send(command(ready))
        assert pending_fast["kind"] == "native_pending_sample" and pending_fast["payload"]["packet_id"] == fast_end_pid
        time.sleep(0.30)
        assert server.process.poll() is None
        discarded_end = server.send(f"end_retry {fast_end_pid}")
        assert server.process.poll() is None
        ep = discarded_end["payload"]
        assert discarded_end["kind"] == "native_packet_discarded" and ep["reason"] == "packet_time_limit_exceeded", discarded_end
        assert ep["packet_id"] == fast_end_pid and ep["commands"] == 1 and ep["packet_invalidated"] is True
        # PacketScope::reset must clear fastMode and prior packet counters/anchors/mappings.
        normal_start = server.send("begin 2 10000")
        normal_pid = normal_start["payload"]["packet_id"]
        assert normal_start["payload"]["mapping_validation"] == "packet_observed_pages_ranges_end_pending_v3"
        pending(server.send(command(ready)), "native_pending_sample", normal_pid)
        normal_end = server.send(f"end {normal_pid}")["payload"]
        assert normal_end["validated"] is True and normal_end["commands"] == 1
        assert normal_end["first_command_id"] == normal_end["last_command_id"]
        assert normal_end["anchors"] == 1 and normal_end["mapping_pages"] == 1
        # Explicit discard resets scope cleanly and emits elapsed_ms.
        disc_start = server.send("begin 2 10000")
        disc_pid = disc_start["payload"]["packet_id"]
        pending(server.send(command(ready)), "native_pending_sample", disc_pid)
        disc_row = server.send(f"discard {disc_pid}")
        assert disc_row["kind"] == "native_packet_discarded" and disc_row["payload"]["reason"] == "packet_discarded_by_client"
        assert disc_row["payload"]["packet_id"] == disc_pid and disc_row["payload"]["commands"] == 1
        assert isinstance(disc_row["payload"]["elapsed_ms"], int) and disc_row["payload"]["elapsed_ms"] >= 0
        assert server.send(command(ready))["kind"] == "native_sample"
        empty_start = server.send("begin 2 10000")
        empty_pid = empty_start["payload"]["packet_id"]
        empty_end = server.send(f"end {empty_pid}")["payload"]
        assert empty_end["validated"] is True and empty_end["commands"] == 0
        assert empty_end["first_command_id"] == 0 and empty_end["last_command_id"] == 0
        assert empty_end["anchors"] == 0 and empty_end["mapping_pages"] == 0
        passed("fast_packet_idle_timeout_past_wait_window_and_scope_reset")

    with packet_fixture(collector, digest) as (_, ready, base, _):
        def run_script(script):
            proc = subprocess.run(base + ["--serve", "--metrics"], input=script, capture_output=True, text=True, timeout=10)
            assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
            return [json.loads(line) for line in proc.stdout.splitlines()]

        obj_rows = run_script(f"begin_fast 8 5000\n{object_command(ready)}\nend 1\nquit\n")
        assert all(isinstance(r.get("qpc_ns"), int) and r["qpc_ns"] > 0 for r in obj_rows)
        assert [r["qpc_ns"] for r in obj_rows] == sorted(r["qpc_ns"] for r in obj_rows)
        obj_row = next(r for r in obj_rows if r["kind"] == "native_pending_object_snapshot")
        op = obj_row["payload"]
        assert set(op.keys()) == {
            "command_id", "pid", "creation_filetime", "build_id", "sample", "started_at", "capture_window_ns",
            "object_address", "vtable_rva", "vtable_checked_per_field", "mapping_validation",
            "fields", "atomic_snapshot", "candidate_only", "owner_proven", "object_lifetime",
            "runtime_semantics", "packet_id", "pending", "validated", "product_eligible", "aba_excluded",
        }, sorted(op.keys())
        assert isinstance(op["capture_window_ns"], int) and op["capture_window_ns"] >= 0
        assert op["vtable_checked_per_field"] is True and op["mapping_validation"] == "packet_rpm_anchors_fast_v1"
        assert len(op["fields"]) == 2 and all(f["stable"] and "first_hex" in f and "second_hex" not in f and f["error"] is None for f in op["fields"])
        # Coalesced [0, 24): 1 header + 1 initial vtable + (1 first + 1 vtable + 1 second + 1 vtable) + 1 end anchor = 7 RPMs.
        assert obj_rows[-1]["payload"]["ReadProcessMemory"]["calls"] == 7, obj_rows[-1]
        assert obj_rows[-1]["payload"]["VirtualQueryEx"]["calls"] == 2, obj_rows[-1]

        addr = int(ready["address"], 16)
        slot_a = ready["heap_owner_address"]
        slot_b = ready["owner_address"]
        same_items = " ".join(f"{hex(addr + i * 4)}:4:{slot_a}:{ready['address']}:4096" for i in range(4))
        fast_batch_rows = run_script(f"begin_fast 8 5000\nread_batch {same_items}\nend 1\nquit\n")
        fast_batch = next(r["payload"] for r in fast_batch_rows if r["kind"] == "native_pending_batch_sample")
        assert isinstance(fast_batch.get("capture_window_ns"), int) and fast_batch["capture_window_ns"] >= 0
        assert b"".join(bytes.fromhex(x) for x in fast_batch["items"]) == b"EliteAccessOwnPr"
        # 1 header + 1 unique pre-owner + 2*4 data reads + 1 unique post-owner + 1 end anchor = 12 RPMs.
        assert fast_batch_rows[-1]["payload"]["ReadProcessMemory"]["calls"] == 12, fast_batch_rows[-1]

        norm_batch_rows = run_script(f"begin 8 5000\nread_batch {same_items}\nend 1\nquit\n")
        # 1 header + 3*4 uncoalesced owner checks + 2*4 data reads + 1 end anchor = 22 RPMs.
        assert norm_batch_rows[-1]["payload"]["ReadProcessMemory"]["calls"] == 22, norm_batch_rows[-1]

        alt_items = " ".join(
            f"{hex(addr + i * 4)}:4:{slot_a if i % 2 == 0 else slot_b}:{ready['address']}:4096"
            for i in range(4)
        )
        alt_batch_rows = run_script(f"begin_fast 8 5000\nread_batch {alt_items}\nend 1\nquit\n")
        alt_batch = next(r["payload"] for r in alt_batch_rows if r["kind"] == "native_pending_batch_sample")
        assert b"".join(bytes.fromhex(x) for x in alt_batch["items"]) == b"EliteAccessOwnPr"
        # 1 header + 2 unique pre-owners + 2*4 data reads + 2 unique post-owners + 2 end anchors = 15 RPMs.
        assert alt_batch_rows[-1]["payload"]["ReadProcessMemory"]["calls"] == 15, alt_batch_rows[-1]

        # begin_fast vs begin evidence honesty for module & module_batch + capture_window_ns
        fast_mod_rows = run_script(f"begin_fast 8 5000\nmodule 0 2\nmodule_batch 0:2 {ready['vtable_rva']}:8\nend_retry 1\nquit\n")
        fast_mod = next(r["payload"] for r in fast_mod_rows if r["kind"] == "native_pending_module_sample")
        fast_mod_batch = next(r["payload"] for r in fast_mod_rows if r["kind"] == "native_pending_module_batch_sample")
        fast_end = next(r["payload"] for r in fast_mod_rows if r["kind"] == "native_packet_finished")
        assert fast_mod["main_image_mapping_verified"] is False and fast_mod["mapping_verification_mode"] == "startup_pe_bounds_only"
        assert fast_mod_batch["main_image_mapping_verified"] is False and fast_mod_batch["mapping_verification_mode"] == "startup_pe_bounds_only"
        assert all(isinstance(p.get("capture_window_ns"), int) and p["capture_window_ns"] >= 0 for p in (fast_mod, fast_mod_batch, fast_end))

        norm_mod_rows = run_script(f"begin 8 5000\nmodule 0 2\nmodule_batch 0:2 {ready['vtable_rva']}:8\nend 1\nquit\n")
        norm_mod = next(r["payload"] for r in norm_mod_rows if r["kind"] == "native_pending_module_sample")
        norm_mod_batch = next(r["payload"] for r in norm_mod_rows if r["kind"] == "native_pending_module_batch_sample")
        norm_end = next(r["payload"] for r in norm_mod_rows if r["kind"] == "native_packet_finished")
        assert norm_mod["main_image_mapping_verified"] is True and norm_mod["mapping_verification_mode"] == "virtual_query_page_ledger"
        assert norm_mod_batch["main_image_mapping_verified"] is True and norm_mod_batch["mapping_verification_mode"] == "virtual_query_page_ledger"
        assert all(isinstance(p.get("capture_window_ns"), int) and p["capture_window_ns"] >= 0 for p in (norm_mod, norm_mod_batch, norm_end))

        # Non-packet object snapshot retains second_hex and preserves per-field fallback on partial guard-page failure.
        non_pkt_obj = run_script(f"{object_command(ready)} 3840:8\nquit\n")
        non_pkt_payload = next(r["payload"] for r in non_pkt_obj if r["kind"] == "native_object_snapshot")
        assert isinstance(non_pkt_payload.get("capture_window_ns"), int) and non_pkt_payload["capture_window_ns"] >= 0
        assert non_pkt_payload["fields"][0]["stable"] is True and non_pkt_payload["fields"][0]["first_hex"] == non_pkt_payload["fields"][0]["second_hex"]
        assert non_pkt_payload["fields"][1]["stable"] is True and non_pkt_payload["fields"][1]["first_hex"] == non_pkt_payload["fields"][1]["second_hex"]
        assert non_pkt_payload["fields"][2]["error"] == "range_not_readable"

        # Phase 1 M3: object_batch(soft=1), read_batch_soft, and opt-in single-read
        obj1 = hex(addr + 256)
        obj2 = hex(addr + 512)
        guard = ready["guard_address"]
        vt = ready["vtable_rva"]
        soft_obj_rows = run_script(
            f"begin_fast 8 5000\n"
            f"object_batch soft=1 {obj1}:{vt}:0:8,8:16 {obj1}:0x0:0:8 {guard}:{vt}:0:8 {obj2}:{vt}:0:8\n"
            f"end_retry 1\nquit\n"
        )
        soft_obj = next(r["payload"] for r in soft_obj_rows if r["kind"] == "native_pending_object_batch")
        soft_obj_end = next(r["payload"] for r in soft_obj_rows if r["kind"] == "native_packet_finished")
        assert soft_obj["soft"] is True and soft_obj["count"] == 4
        assert isinstance(soft_obj.get("capture_window_ns"), int) and soft_obj["capture_window_ns"] >= 0
        assert soft_obj["items"][0]["ok"] is True and len(soft_obj["items"][0]["fields"]) == 2
        assert soft_obj["items"][1] == {"ok": False, "error": "object_vtable_mismatch", "fields": []}
        assert soft_obj["items"][2] == {"ok": False, "error": "read_failed_or_partial", "fields": []}
        assert soft_obj["items"][3]["ok"] is True
        # Only the 2 succeeded objects enrolled anchors.
        assert soft_obj_end["validated"] is True and soft_obj_end["anchors"] == 2

        soft_read_rows = run_script(
            f"begin_fast 8 5000\n"
            f"read_batch_soft {hex(addr)}:4:{slot_a}:{ready['address']}:4096 "
            f"{hex(addr)}:4:{slot_a}:{hex(addr - 8)}:4096 "
            f"{guard}:4:{slot_a}:{ready['address']}:8192\n"
            f"end_retry 1\nquit\n"
        )
        soft_read = next(r["payload"] for r in soft_read_rows if r["kind"] == "native_pending_batch_soft_sample")
        soft_read_end = next(r["payload"] for r in soft_read_rows if r["kind"] == "native_packet_finished")
        assert soft_read["count"] == 3
        assert soft_read["items"][0]["ok"] is True and bytes.fromhex(soft_read["items"][0]["bytes_hex"]) == b"Elit"
        assert soft_read["items"][1] == {"ok": False, "error": "owner_anchor_mismatch"}
        assert soft_read["items"][2] == {"ok": False, "error": "read_failed_or_partial"}
        assert soft_read_end["validated"] is True and soft_read_end["anchors"] == 1

        single_rows = run_script(
            f"begin_fast 8 5000\n"
            f"read_single {addr} 64 {slot_a} {ready['address']} 4096\n"
            f"read_batch single=1 {hex(addr)}:64:{slot_a}:{ready['address']}:4096 {hex(addr + 4)}:8:{slot_a}:{ready['address']}:4096\n"
            f"end_retry 1\nquit\n"
        )
        s_one = next(r["payload"] for r in single_rows if r["kind"] == "native_pending_sample")
        s_bat = next(r["payload"] for r in single_rows if r["kind"] == "native_pending_batch_sample")
        assert s_one["single_read"] is True and s_one["double_read_equal"] is False and s_one["torn_read_possible"] is True
        assert s_bat["single_read"] is True and s_bat["double_read_equal"] is False and s_bat["torn_read_possible"] is True
        assert bytes.fromhex(s_bat["items"][1]) == b"eAccessO"

        # Single-read >64B and non-fast rejections
        with packet_fixture(collector, digest) as (_, _, _, s_err):
            assert s_err.greeting.get("object_batch_protocol") == 1 and s_err.greeting.get("object_batch_soft") is True
            assert s_err.greeting.get("read_batch_soft_protocol") == 1 and s_err.greeting.get("read_single_protocol") == 1
            s_err.send("begin_fast 8 5000")
            err_big = s_err.send(f"read_single {addr} 65 {slot_a} {ready['address']} 4096")
            invalid(s_err, err_big, "single_read_size_exceeds_64")
        with packet_fixture(collector, digest) as (_, _, _, s_err2):
            s_err2.send("begin 8 5000")
            err_nf = s_err2.send(f"object_batch soft=1 {obj1}:{vt}:0:8")
            invalid(s_err2, err_nf, "object_batch_soft_requires_fast_mode")

        # Pipelined CRLF commands spanning multiple 16 KiB chunks exercise ServerInput cursor and queuedNewlines.
        crlf_script = ("begin_fast 400 10000\r\n" + (command(ready) + "\r\n") * 400 + "end 1\r\nquit\r\n").encode("ascii")
        assert len(crlf_script) > 16384
        crlf_proc = subprocess.run(base + ["--serve", "--metrics"], input=crlf_script, capture_output=True, timeout=10)
        assert crlf_proc.returncode == 0, (crlf_proc.returncode, crlf_proc.stdout, crlf_proc.stderr)
        crlf_rows = [json.loads(line) for line in crlf_proc.stdout.decode("utf-8").splitlines()]
        assert sum(r["kind"] == "native_pending_sample" for r in crlf_rows) == 400
        crlf_end = next(r["payload"] for r in crlf_rows if r["kind"] == "native_packet_finished")
        assert crlf_end["validated"] is True and crlf_end["commands"] == 400
        passed("fast_packet_object_batch_rpm_counts_and_pipelined_crlf")

        # Phase 2 primitives: text chase/walk_list/bundle and pipelined binary 1 handover
        with packet_fixture(collector, digest) as (fix_proc, fix_ready, fix_base, server):
            g_row = fix_proc.send("setup-graph")
            assert g_row["kind"] == "fixture_graph_ready"
            g = g_row["payload"]
            g_int = {k: int(v, 0) for k, v in g.items()}
            vt_rva = int(fix_ready["vtable_rva"], 0)
            b_fast = server.send("begin_fast 20 5000")
            assert b_fast["kind"] == "native_packet_started"

            # Text chase (12 hops with repeat + backlink + vtable)
            chase_spec = {
                "start_kind": "heap",
                "start_addr": g_int["chase_head"],
                "owner_slot": g_int["chase_slot"],
                "expected_owner": g_int["chase_head"],
                "span": 64,
                "max_hops": 16,
                "repeat": True,
                "steps": [{
                    "next_off": 0x10,
                    "span": 64,
                    "expected_vtable_rva": vt_rva,
                    "backlink_off": 0x18,
                    "backlink_mode": "prev_node",
                    "captures": [[0x20, 8]],
                }],
            }
            ch_rsp = server.send("chase " + json.dumps(chase_spec, separators=(",", ":")))
            assert ch_rsp["kind"] == "native_pending_chase"
            assert ch_rsp["payload"]["stop_reason"] == "null_ptr"
            assert len(ch_rsp["payload"]["hops"]) == 12

            # Text walk_list (200 nodes)
            wl_spec = {
                "head_addr": g_int["list_head"],
                "owner_slot": g_int["list_head_slot"],
                "expected_owner": g_int["list_head"],
                "span": 64,
                "sentinel": 0,
                "next_off": 0,
                "prev_off": 8,
                "node_read_size": 64,
                "node_span": 64,
                "max_nodes": 512,
                "max_total_bytes": 65536,
                "anchor_mode": "head_only",
                "extract_ranges": [[0x18, 8]],
            }
            wl_rsp = server.send("walk_list " + json.dumps(wl_spec, separators=(",", ":")))
            assert wl_rsp["kind"] == "native_pending_walk_list"
            assert wl_rsp["payload"]["visited_count"] == 200
            assert wl_rsp["payload"]["emitted_count"] == 200
            assert wl_rsp["payload"]["stop_reason"] == "sentinel"

            assert server.send(f"end_retry {b_fast['payload']['packet_id']}")["kind"] == "native_packet_finished"

            # Text bundle with variable binding
            bnd_rsp = server.send("bundle " + json.dumps({
                "max_commands": 4, "max_elapsed_ms": 5000, "fast": True,
                "ops": [
                    {
                        "op": "read",
                        "address": g_int["chase_head"] + 0x10,
                        "size": 8,
                        "owner_slot": g_int["chase_slot"],
                        "expected_owner": g_int["chase_head"],
                        "span": 128,
                    },
                    {
                        "op": "read",
                        "address": {"ref_op": 0, "ref_item": 0, "byte_off": 0, "add": 0x20},
                        "size": 8,
                        "owner_slot": g_int["chase_slot"],
                        "expected_owner": g_int["chase_head"],
                        "span": 128,
                    },
                ],
            }, separators=(",", ":")))
            assert bnd_rsp["kind"] == "native_bundle_finished" and bnd_rsp["payload"]["validated"] is True
            assert int.from_bytes(bytes.fromhex(bnd_rsp["payload"]["results"][1]["bytes_hex"]), "little") == 1

            # Malformed text bundle payloads and >32-bit integer overflows must return native_error without crashing
            for bad_bundle in (
                {"max_commands": 2, "max_elapsed_ms": 1000, "ops": [{"op": "module", "rva": 0}]},
                {"max_commands": 2, "max_elapsed_ms": 1000, "ops": [{"op": "object", "address": g_int["chase_head"], "vtable_rva": vt_rva, "fields": [[0]]}]},
                {"max_commands": 4294967297, "max_elapsed_ms": 1000, "ops": [{"op": "module", "rva": 0, "size": 4}]},
                {"max_commands": 2, "max_elapsed_ms": 1000, "ops": [{"op": "read", "address": g_int["chase_head"], "size": 4294967304, "owner_slot": g_int["chase_slot"], "expected_owner": g_int["chase_head"], "span": 64}]},
                {"max_commands": 2, "max_elapsed_ms": 1000, "ops": [{"op": "read", "address": {"ref_op": 65536, "byte_off": 0}, "size": 4, "owner_slot": g_int["chase_slot"], "expected_owner": g_int["chase_head"], "span": 64}]},
            ):
                err_rsp = server.send("bundle " + json.dumps(bad_bundle, separators=(",", ":")))
                assert err_rsp["kind"] == "native_error" and err_rsp["payload"]["terminal"] is False, err_rsp

            # Nested bundle while a packet is active terminates packet with packet_nested_begin
            assert server.send("begin_fast 4 5000")["kind"] == "native_packet_started"
            nest_rsp = server.send("bundle " + json.dumps({
                "max_commands": 2, "max_elapsed_ms": 1000, "fast": True,
                "ops": [{"op": "module", "rva": 0, "size": 4}],
            }, separators=(",", ":")))
            assert nest_rsp["kind"] == "native_error" and nest_rsp["payload"]["reason"] == "packet_nested_begin"
            assert nest_rsp["payload"]["terminal"] is True and nest_rsp["payload"]["packet_invalidated"] is True
            server.next()  # native_metrics on exit
        passed("phase2_text_chase_walk_list_and_bundle")

        # Pipelined binary 1 handover + ServerInput::buffered drain + binary chase/walk_list + RSP_SERVER_STOPPED + RSP_METRICS
        with packet_fixture(collector, digest) as (fix_proc, fix_ready, fix_base, _):
            g_row2 = fix_proc.send("setup-graph")
            assert g_row2["kind"] == "fixture_graph_ready"
            g = {k: int(v, 0) for k, v in g_row2["payload"].items()}
            bin_proc = subprocess.Popen(
                fix_base + ["--serve", "--metrics"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                id_line = json.loads(bin_proc.stdout.readline().decode("utf-8"))
                ready_line = json.loads(bin_proc.stdout.readline().decode("utf-8"))
                assert id_line["kind"] == "native_identity"
                assert ready_line["payload"]["binary_protocol"] == 1
                assert ready_line["payload"]["chase_protocol"] == 1
                assert ready_line["payload"]["walk_list_protocol"] == 1
                assert ready_line["payload"]["bundle_protocol"] == 1

                def pack_f(op, flags, cid, body=b""):
                    return struct.pack("<IHHII", 0x42414445, op, flags, cid, len(body)) + body

                addr = int(fix_ready["address"], 0)
                slot = int(fix_ready["owner_address"], 0)
                f_begin = pack_f(0x0002, 0x0001, 1, struct.pack("<II", 10, 5000))
                f_read = pack_f(0x0010, 0x0000, 2, struct.pack("<QIQQI", addr, 8, slot, addr, 4096))
                chase_body = (
                    struct.pack("<BQQQIHQBBH", 0, g["chase_head"], g["chase_slot"], g["chase_head"], 64, 16, 0, 1, 0, 1)
                    + struct.pack("<IQBIQIBQBH", 0x10, 0xFFFFFFFFFFFFFFFF, 0, 64, 0, 0xFFFFFFFF, 0, 0, 0, 1)
                    + struct.pack("<II", 0x20, 8)
                )
                f_chase = pack_f(0x0020, 0x0000, 3, chase_body)
                wl_body = (
                    struct.pack("<QQQIQIIIIIIBB", g["list_head"], g["list_head_slot"], g["list_head"], 64, 0,
                                0, 8, 64, 64, 512, 65536, 1, 0)
                    + struct.pack("<IQQBB", 0, 0xFFFFFFFFFFFFFFFF, 0, 0, 0)
                    + struct.pack("<H", 1) + struct.pack("<II", 0x18, 8)
                )
                f_wl = pack_f(0x0021, 0x0000, 4, wl_body)
                f_end = pack_f(0x0003, 0x0001, 5, struct.pack("<Q", 1))
                f_quit = pack_f(0x0001, 0x0000, 0, b"")

                # Pipeline binary 1\n AND all binary frames in a single write to test ServerInput::buffered drain!
                bin_proc.stdin.write(b"binary 1\n" + f_begin + f_read + f_chase + f_wl + f_end + f_quit)
                bin_proc.stdin.flush()

                bin_ack = json.loads(bin_proc.stdout.readline().decode("utf-8"))
                assert bin_ack["kind"] == "native_binary_ready"

                def read_exact_bytes(n):
                    buf = b""
                    while len(buf) < n:
                        chunk = bin_proc.stdout.read(n - len(buf))
                        assert chunk, f"unexpected eof after {len(buf)} bytes"
                        buf += chunk
                    return buf

                frames = []
                while True:
                    hdr_raw = bin_proc.stdout.read(16)
                    if not hdr_raw:
                        break
                    while len(hdr_raw) < 16:
                        chunk = bin_proc.stdout.read(16 - len(hdr_raw))
                        assert chunk
                        hdr_raw += chunk
                    magic, rsp_op, rsp_flags, rsp_cid, rsp_blen = struct.unpack("<IHHII", hdr_raw)
                    assert magic == 0x42414445
                    body = read_exact_bytes(rsp_blen) if rsp_blen else b""
                    frames.append((rsp_op, rsp_flags, rsp_cid, body))
                assert bin_proc.wait(timeout=5) == 0
                assert [f[0] for f in frames] == [0x8000, 0x8000, 0x8000, 0x8000, 0x8000, 0x8003, 0x8004]
                assert [f[2] for f in frames[:5]] == [1, 2, 3, 4, 5]
            finally:
                if bin_proc.poll() is None:
                    bin_proc.kill()
                    bin_proc.wait(timeout=5)
        passed("phase2_binary_pipelined_handover_drain_and_frames")
    return tests


def compare_request_timing(collector, reference, requests=200, rounds=3):
    """Compare sequential RPCs against one owned target per pair, no game access."""
    if not 1 <= requests <= 1000 or not 1 <= rounds <= 5:
        raise ValueError("timing bounds exceeded")
    digest = hashlib.sha256(collector.read_bytes()).hexdigest()
    results = []
    for index in range(rounds):
        with packet_fixture(collector, digest) as (_, ready, base, candidate):
            old_process = subprocess.Popen([str(reference)] + base[1:] + ["--serve", "--metrics"],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            old = OwnedLines(old_process)
            try:
                assert old.next()["kind"] == "native_identity" and old.next()["kind"] == "native_server_ready"
                pair = {"round": index + 1, "fixture_pid": ready["pid"], "fixture_creation": ready["creation_filetime"]}
                order = [("reference", old), ("candidate", candidate)]
                if index % 2:
                    order.reverse()
                pair["order"] = [name for name, _ in order]
                for name, server in order:
                    request = f"read {ready['address']} 8 {ready['heap_owner_address']} {ready['address']} 4096"
                    server.send(f"begin {requests + 20} 60000")
                    for _ in range(20):
                        assert server.send(request)["kind"] == "native_pending_sample"
                    latencies = []
                    started = time.perf_counter()
                    for _ in range(requests):
                        began = time.perf_counter_ns()
                        response = server.send(request)
                        latencies.append((time.perf_counter_ns() - began) / 1000000)
                        assert response["kind"] == "native_pending_sample" and response["payload"]["validated"] is False
                    elapsed = time.perf_counter() - started
                    assert server.send("end 1")["payload"]["validated"] is True
                    assert server.send("quit")["kind"] == "native_server_stopped"
                    metrics = server.next()["payload"]
                    server.process.wait(timeout=5)
                    assert server.process.returncode == 0
                    pair[name] = {"requests": requests, "elapsed_seconds": elapsed,
                                  "median_rtt_ms": statistics.median(latencies),
                                  "p95_rtt_ms": sorted(latencies)[max(0, int(len(latencies) * .95) - 1)],
                                  "request_rtt_ms": latencies, "metrics": metrics}
                results.append(pair)
            finally:
                if old_process.poll() is None:
                    old_process.stdin.close()
                    try:
                        old_process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        old_process.kill(); old_process.wait(timeout=5)
                for stream in (old_process.stdin, old_process.stdout, old_process.stderr):
                    if not stream.closed:
                        stream.close()
    result = {"scope": "owned_same_target_sequential_request_response", "game_observed": False,
              "warmup_requests_per_round": 20, "collector": str(collector), "collector_sha256": digest,
              "reference_collector": str(reference), "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
              "rounds": results}
    output = collector.parent / "timing-comparison.json"
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    concise = [{"round": x["round"], **{name: {k: v for k, v in x[name].items() if k != "request_rtt_ms"} for name in ("reference", "candidate")}} for x in results]
    print(json.dumps({"output": str(output), "rounds": concise, "game_observed": False}))


def run_tests(collector: Path):
    expected_hash = hashlib.sha256(collector.read_bytes()).hexdigest()
    tests = []
    fixture = subprocess.Popen([str(collector), "--fixture"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        ready = json.loads(fixture.stdout.readline())["payload"]
        base = [str(collector), "--pid", str(ready["pid"]), "--expected-path", str(collector), "--expected-sha256", expected_hash, "--expected-creation", ready["creation_filetime"]]

        def check(name, extra=(), reason=None, change=None):
            args = list(base)
            if change:
                index = args.index(change[0]) + 1
                args[index] = change[1]
            process = subprocess.run(args + list(extra), capture_output=True, text=True, timeout=15)
            records = [json.loads(line) for line in process.stdout.splitlines()]
            if reason:
                allowed = (reason,) if isinstance(reason, str) else reason
                assert process.returncode == 2 and records[-1]["payload"]["reason"] in allowed, (name, process.returncode, records)
            else:
                assert process.returncode == 0 and records[0]["kind"] == "native_identity", (name, process.returncode, records)
            tests.append({"name": name, "passed": True})
            return records

        check("exact_process_identity")
        records = check("image_rva_read", ["--rva", "0", "--size", "2"])
        assert records[-1]["payload"]["bytes_hex"] == "4d5a"
        anchor = ["--address", ready["address"], "--owner-address", ready["owner_address"], "--expected-owner", ready["address"], "--size", str(len(b"EliteAccessOwnProcessFixture"))]
        records = check("bounded_anchored_private_read", anchor + ["--samples", "3", "--interval-ms", "1"])
        assert len(records) == 4 and bytes.fromhex(records[-1]["payload"]["bytes_hex"]) == b"EliteAccessOwnProcessFixture"
        assert records[-1]["payload"]["runtime_semantics"] is None and records[-1]["payload"]["object_lifetime"] == "unproven"
        check("wrong_hash_rejected", reason="image_sha256_mismatch", change=("--expected-sha256", "0" * 64))
        check("wrong_executable_path_rejected", reason="image_path_or_file_identity_mismatch", change=("--expected-path", str(Path(sys.executable).resolve())))
        check("wrong_creation_rejected", reason="process_exited_or_identity_changed", change=("--expected-creation", str(int(ready["creation_filetime"]) + 1)))
        check("invalid_rva_rejected", ["--rva", "0xffffffff", "--size", "1"], "rva_outside_main_image")
        check("unanchored_heap_rejected", ["--address", ready["address"]], "absolute_read_requires_bounded_owner_anchor")
        check("inaccessible_page_rejected", ["--address", ready["guard_address"], "--owner-address", ready["owner_address"], "--expected-owner", ready["address"], "--size", "1"], "range_not_readable")
        check("cross_page_read_rejected", ["--address", hex(int(ready["guard_address"], 16) - 2), "--owner-address", ready["owner_address"], "--expected-owner", ready["address"], "--size", "4"], "range_not_readable")
        check("oversize_read_rejected", ["--size", "65537"], "read_size_must_be_1_to_65536")
        check("negative_read_rejected", ["--size", "-1"], "invalid_unsigned_integer")
        scan = ["--scan-vtable-rva", ready["vtable_rva"], "--scan-start", ready["address"], "--scan-end", ready["guard_address"], "--scan-snapshot-size", "64"]
        records = check("bounded_vtable_scan", scan)
        candidates = [row["payload"] for row in records if row["kind"] == "native_scan_candidate"]
        assert [int(row["address"], 16) for row in candidates] == [int(ready["address"], 16) + 256, int(ready["address"], 16) + 512]
        assert all(row["candidate_only"] and not row["owner_proven"] and row["runtime_semantics"] is None for row in candidates)
        assert records[-1]["payload"]["search_complete"] and records[-1]["payload"]["bytes_read"] == 4096
        records = check("scan_hit_budget", scan + ["--scan-max-hits", "1"])
        assert records[-1]["payload"]["stop_reason"] == "hit_budget" and records[-1]["payload"]["hits"] == 1
        resume = records[-1]["payload"]["next_address"]
        records = check("scan_resume_cursor", scan + ["--scan-start", resume])
        assert records[-1]["payload"]["hits"] == 1 and records[-1]["payload"]["search_complete"]
        records = check("scan_byte_budget", scan + ["--scan-budget-bytes", "128"])
        assert records[-1]["payload"]["stop_reason"] == "byte_budget" and records[-1]["payload"]["hits"] == 0
        assert not records[-1]["payload"]["search_complete"] and records[-1]["payload"]["bytes_read"] == 128
        records = check("scan_skip_inaccessible_region", scan + ["--scan-end", hex(int(ready["guard_address"], 16) + 4096)])
        assert records[-1]["payload"]["skipped_regions"] == 1 and records[-1]["payload"]["bytes_read"] == 4096
        check("scan_outside_image_rejected", scan + ["--scan-vtable-rva", "0xffffffff"], "scan_vtable_rva_outside_image")
        check("scan_direct_read_mix_rejected", scan + ["--rva", "0"], "scan_cannot_mix_with_direct_read")
        object_base = int(ready["address"], 16) + 256
        object_args = ["--object-address", hex(object_base), "--expected-vtable-rva", ready["vtable_rva"], "--field", "0:8", "--field", "8:16"]
        records = check("vtable_anchored_field_snapshots", object_args + ["--samples", "2"])
        assert len(records) == 3 and records[-1]["kind"] == "native_object_snapshot"
        assert all(field["stable"] and field["error"] is None for field in records[-1]["payload"]["fields"])
        assert not records[-1]["payload"]["atomic_snapshot"] and not records[-1]["payload"]["owner_proven"]
        records = check("api_timings_measure_one_hash_per_run", object_args + ["--samples", "2", "--metrics"])
        assert records[-1]["kind"] == "native_metrics"
        assert records[-1]["payload"]["sha256"]["calls"] == 1
        assert records[-1]["payload"]["VirtualQueryEx"]["calls"] > 1 and records[-1]["payload"]["ReadProcessMemory"]["calls"] > 1
        assert records[-1]["payload"]["VirtualQueryEx"]["calls"] <= 10, records[-1]
        server = subprocess.Popen(base + ["--serve", "--metrics"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert json.loads(server.stdout.readline())["kind"] == "native_identity"
            assert json.loads(server.stdout.readline())["kind"] == "native_server_ready"

            def request(line, command_id):
                server.stdin.write(line + "\n"); server.stdin.flush()
                row = json.loads(server.stdout.readline())
                assert row["payload"]["command_id"] == command_id
                return row

            command = f"read {ready['address']} {len(b'EliteAccessOwnProcessFixture')} {ready['owner_address']} {ready['address']} 4096"
            first = request(command, 1)
            assert first["kind"] == "native_sample" and bytes.fromhex(first["payload"]["bytes_hex"]) == b"EliteAccessOwnProcessFixture"
            bad = request("nonsense", 2)
            assert bad["kind"] == "native_error" and not bad["payload"]["terminal"]
            assert request(command, 3)["kind"] == "native_sample"
            bad = request(f"read {ready['address']} 65537 {ready['owner_address']} {ready['address']} 131072", 4)
            assert bad["payload"]["reason"] == "read_size_must_be_1_to_65536" and not bad["payload"]["terminal"]
            bad = request(f"read {ready['guard_address']} 8 {ready['owner_address']} {ready['address']} 8192", 5)
            assert bad["payload"]["reason"] == "range_not_readable" and not bad["payload"]["terminal"]
            assert request(command, 6)["kind"] == "native_sample"
            object_command = f"object {hex(object_base)} {ready['vtable_rva']} 0:8 8:16"
            snapshot = request(object_command, 7)
            payload = snapshot["payload"]
            assert snapshot["kind"] == "native_object_snapshot" and payload["vtable_checked_per_field"]
            assert payload["object_address"] == hex(object_base) and not payload["owner_proven"]
            assert not payload["atomic_snapshot"] and payload["object_lifetime"] == "unproven"
            assert all(field["stable"] and field["first_hex"] == field["second_hex"] for field in payload["fields"])
            assert request(command, 8)["kind"] == "native_sample"
            for command_id, invalid, reason in (
                (9, f"object {hex(object_base)} 0 0:8", "object_vtable_mismatch"),
                (10, object_command + " 16:4096", "object_snapshot_total_exceeds_4096"),
                (11, f"object {hex(object_base)} {ready['vtable_rva']}", "object_requires_address_vtable_and_fields"),
                (12, f"object {hex(object_base)} {ready['vtable_rva']} " + "0:1 " * 65, "field_range_invalid"),
                (13, f"object 0xfffffffffffffff8 {ready['vtable_rva']} 8:8", "field_address_overflow"),
                (14, f"object {hex(object_base)} {ready['vtable_rva']} -1:8", "invalid_unsigned_integer"),
            ):
                bad = request(invalid, command_id)
                assert bad["kind"] == "native_error" and bad["payload"]["reason"] == reason and not bad["payload"]["terminal"]
            partial = request(object_command + " 3840:8", 15)
            assert partial["kind"] == "native_object_snapshot" and partial["payload"]["fields"][-1]["error"] == "range_not_readable"
            assert request(command, 16)["kind"] == "native_sample"
            server.stdin.write("quit\n"); server.stdin.flush()
            assert json.loads(server.stdout.readline())["kind"] == "native_server_stopped"
            measured = json.loads(server.stdout.readline())
            assert measured["kind"] == "native_metrics" and measured["payload"]["sha256"]["calls"] == 1
            server.wait(timeout=5)
            assert server.returncode == 0
            tests.extend([{"name": name, "passed": True} for name in ("server_retains_identity_without_rehashing", "server_command_ids_and_error_recovery", "server_boundaries_and_quit")])
            tests.extend([{"name": name, "passed": True} for name in ("server_object_and_owned_read_interoperate", "server_object_bounds_vtable_and_error_recovery", "server_object_partial_fields_remain_explicit")])
        finally:
            if server.poll() is None:
                server.stdin.close(); server.wait(timeout=5)
        eof = subprocess.run(base + ["--serve"], input="", capture_output=True, text=True, timeout=5)
        assert eof.returncode == 0 and json.loads(eof.stdout.splitlines()[-1])["kind"] == "native_server_stopped"
        tests.append({"name": "server_eof_closes_owned_handles", "passed": True})
        for name, owner_slot, expected_queries in (
            ("server_merges_same_region_owner_mapping", ready["heap_owner_address"], 4),
            ("server_retains_distinct_owner_mapping", ready["owner_address"], 6),
        ):
            one = f"read {ready['address']} {len(b'EliteAccessOwnProcessFixture')} {owner_slot} {ready['address']} 4096\nquit\n"
            response = subprocess.run(base + ["--serve", "--metrics"], input=one, capture_output=True, text=True, timeout=5)
            rows = [json.loads(line) for line in response.stdout.splitlines()]
            assert response.returncode == 0 and rows[2]["kind"] == "native_sample", (name, rows)
            assert bytes.fromhex(rows[2]["payload"]["bytes_hex"]) == b"EliteAccessOwnProcessFixture"
            assert rows[-1]["payload"]["VirtualQueryEx"]["calls"] == expected_queries, (name, rows[-1])
            assert rows[-1]["payload"]["ReadProcessMemory"]["calls"] == 6, (name, rows[-1])
            tests.append({"name": name, "passed": True})
        fixture.stdin.write("churn\n"); fixture.stdin.flush()
        assert json.loads(fixture.stdout.readline())["kind"] == "fixture_churning"
        saw_unstable = False
        for _ in range(5):
            proc = subprocess.run(base + object_args + ["--samples", "50"], capture_output=True, text=True, timeout=15)
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            records = [json.loads(line) for line in proc.stdout.splitlines()]
            snapshots = [record["payload"] for record in records if record["kind"] == "native_object_snapshot"]
            assert len(snapshots) == 50
            assert all(record["fields"][0]["stable"] and record["fields"][1]["error"] is None for record in snapshots)
            if any(not record["fields"][1]["stable"] for record in snapshots):
                saw_unstable = True
                break
        assert saw_unstable, "expected at least one unstable snapshot while fixture churn thread is running"
        tests.append({"name": "changing_field_is_observation_not_false_stability", "passed": True})
        fixture.stdin.write("stop-churn\n"); fixture.stdin.flush()
        assert json.loads(fixture.stdout.readline())["kind"] == "fixture_churn_stopped"
        records = check("unreadable_object_field_is_explicit", object_args + ["--field", "3840:8"])
        assert records[-1]["payload"]["fields"][-1]["error"] == "range_not_readable"
        check("wrong_object_vtable_rejected", object_args + ["--expected-vtable-rva", "0"], "object_vtable_mismatch")
        check("object_fields_required", object_args[:4], "object_snapshot_requires_address_vtable_and_fields")
        check("object_field_budget_rejected", object_args + ["--field", "16:4096"], "object_snapshot_total_exceeds_4096")
        fixture.stdin.write("invalidate-vtables\n"); fixture.stdin.flush()
        assert json.loads(fixture.stdout.readline())["kind"] == "fixture_vtables_invalidated"
        records = check("invalidated_vtables_are_not_reported", scan)
        assert records[-1]["payload"]["hits"] == 0
        check("destroyed_object_vtable_rejected", object_args, "object_vtable_mismatch")
        fixture.stdin.write("invalidate\n"); fixture.stdin.flush()
        assert json.loads(fixture.stdout.readline())["kind"] == "fixture_invalidated"
        check("stale_owner_rejected", anchor, "owner_anchor_mismatch")
        fixture.stdin.write("release\n"); fixture.stdin.flush()
        assert json.loads(fixture.stdout.readline())["kind"] == "fixture_released"
        check("released_object_memory_rejected", object_args, "range_not_readable")
        server = subprocess.Popen(base + ["--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert json.loads(server.stdout.readline())["kind"] == "native_identity"
        assert json.loads(server.stdout.readline())["kind"] == "native_server_ready"
        fixture.stdin.write("exit\n"); fixture.stdin.flush(); fixture.wait(timeout=5)
        server.stdin.write(command + "\n"); server.stdin.flush()
        terminal = json.loads(server.stdout.readline())
        assert terminal["kind"] == "native_error" and terminal["payload"]["terminal"]
        server.wait(timeout=5)
        assert server.returncode == 2
        tests.append({"name": "server_rejects_terminated_process", "passed": True})
        check("exited_process_rejected", reason=("open_process_failed", "process_exited_or_identity_changed"))
    finally:
        if fixture.poll() is None:
            fixture.stdin.write("exit\n"); fixture.stdin.flush()
            fixture.wait(timeout=5)
    tests.extend(run_packet_tests(collector, expected_hash))
    result = {"scope": "owned_process_only", "collector_sha256": expected_hash,
              "collector_source_sha256": hashlib.sha256((Path(__file__).resolve().parents[1] / "collector" / "collector.cpp").read_bytes()).hexdigest(),
              "test_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "passed": len(tests), "tests": tests, "game_observed": False}
    output = collector.parent / "test-result.json"
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--collector", type=Path, required=True)
    parser.add_argument("--timing-reference", type=Path)
    parser.add_argument("--timing-requests", type=int, default=200)
    parser.add_argument("--timing-rounds", type=int, default=3)
    args = parser.parse_args()
    if args.timing_reference:
        compare_request_timing(args.collector.resolve(), args.timing_reference.resolve(), args.timing_requests, args.timing_rounds)
    else:
        run_tests(args.collector.resolve())
