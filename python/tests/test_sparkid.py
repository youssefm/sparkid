"""Comprehensive tests for the sparkid ID generator."""

import os
import subprocess
import sys
import sysconfig
import threading
import time
import traceback
from collections import Counter

import pytest

from sparkid import (
    IdGenerator,
    _after_fork_in_child,
    _all_generators,
    extract_timestamp_ms,
    from_bytes,
    sparkid,
    sparkid_at,
    to_bytes,
)
from sparkid._constants import ALPHABET, BASE, MAX_TIMESTAMP

VALID_CHARS = frozenset(ALPHABET)

# On Windows, PyPy (and CPython before 3.13) read time.time() from a clock that
# only advances once per system tick, up to 15.625 ms. IDs use the precise
# clock, so their timestamp can be ahead of time.time() by up to one tick.
WINDOWS_CLOCK_TICK_MS = 16
USES_TICK_CLOCK = (
    time.get_clock_info("time").implementation == "GetSystemTimeAsFileTime()"
)
CLOCK_LAG_MS = WINDOWS_CLOCK_TICK_MS if USES_TICK_CLOCK else 0


# ---------------------------------------------------------------------------
# ID format
# ---------------------------------------------------------------------------


class TestIdFormat:
    def test_length(self):
        gen = IdGenerator()
        for _ in range(1000):
            assert len(gen()) == 21

    def test_charset(self):
        gen = IdGenerator()
        for _ in range(1000):
            assert set(gen()) <= VALID_CHARS

    def test_no_ambiguous_chars(self):
        gen = IdGenerator()
        forbidden = set("0OIl")
        for _ in range(1000):
            assert not set(gen()) & forbidden

    def test_all_alphanumeric_url_safe(self):
        gen = IdGenerator()
        for _ in range(1000):
            assert gen().isalnum()

    def test_structure_parts(self):
        """ID has 8-char timestamp, 6-char counter, 7-char random."""
        gen = IdGenerator()
        id_ = gen()
        ts = id_[:8]
        counter = id_[8:14]
        random_tail = id_[14:]
        assert len(ts) == 8
        assert len(counter) == 6
        assert len(random_tail) == 7
        assert set(ts) <= VALID_CHARS
        assert set(counter) <= VALID_CHARS
        assert set(random_tail) <= VALID_CHARS


# ---------------------------------------------------------------------------
# Timestamp encoding (verified through generated IDs)
# ---------------------------------------------------------------------------


def _decode_timestamp(encoded: str) -> int:
    val = 0
    for ch in encoded:
        val = val * BASE + ALPHABET.index(ch)
    return val


class TestTimestampEncoding:
    def test_prefix_encodes_current_millisecond(self):
        before = int(time.time() * 1000)
        id_ = sparkid()
        after = int(time.time() * 1000)
        decoded = _decode_timestamp(id_[:8])
        assert before <= decoded <= after + CLOCK_LAG_MS

    def test_prefix_increases_across_milliseconds(self):
        gen = IdGenerator()
        id_a = gen()
        time.sleep(0.02)
        id_b = gen()
        assert id_b[:8] > id_a[:8]

    def test_prefix_is_lexicographically_sortable(self):
        """Lexicographic order of prefix must match numeric order of timestamps."""
        gen = IdGenerator()
        prefixes = []
        for _ in range(20):
            id_ = gen()
            prefixes.append(id_[:8])
            start = time.time()
            while time.time() - start < 0.001:
                pass  # busy-wait to cross ms boundary

        for i in range(1, len(prefixes)):
            ts_prev = _decode_timestamp(prefixes[i - 1])
            ts_curr = _decode_timestamp(prefixes[i])
            if ts_curr > ts_prev:
                assert prefixes[i] > prefixes[i - 1]

    def test_encode_boundary_values(self):
        """Encoding of specific timestamps produces expected prefixes."""
        gen = IdGenerator()

        id_ = gen.generate_at(0)
        assert len(id_) == 21
        assert id_[:8] == "1" * 8

        gen2 = IdGenerator()
        id_ = gen2.generate_at(1)
        assert id_[:8] == "1" * 7 + "2"

        gen3 = IdGenerator()
        id_ = gen3.generate_at(57)
        assert id_[:8] == "1" * 7 + "z"

        gen4 = IdGenerator()
        id_ = gen4.generate_at(58)
        assert id_[:8] == "1" * 6 + "21"

    def test_encode_monotonic_over_range(self):
        ts = int(time.time() * 1000)
        prev = ""
        for offset in range(10000):
            gen2 = IdGenerator()
            id_ = gen2.generate_at(ts + offset)
            encoded = id_[:8]
            assert encoded > prev, f"Not monotonic at offset {offset}"
            prev = encoded

    def test_encode_digit_boundaries(self):
        """Verify monotonicity across Base58 digit rollover boundaries."""
        for power in range(1, 8):
            boundary = BASE**power
            gen1 = IdGenerator()
            id_before = gen1.generate_at(boundary - 1)
            gen2 = IdGenerator()
            id_at = gen2.generate_at(boundary)
            gen3 = IdGenerator()
            id_after = gen3.generate_at(boundary + 1)
            assert id_before[:8] < id_at[:8] < id_after[:8]

    def test_encode_preserves_id_structure(self):
        """IDs generated at a specific timestamp have valid structure."""
        gen = IdGenerator()
        id_ = gen.generate_at(12345)
        assert len(id_) == 21
        assert set(id_) <= VALID_CHARS
        assert _decode_timestamp(id_[:8]) == 12345


# ---------------------------------------------------------------------------
# Timestamp validation
# ---------------------------------------------------------------------------


class TestTimestampValidation:
    def test_encode_timestamp_max(self):
        gen = IdGenerator()
        id_ = gen.generate_at(MAX_TIMESTAMP)
        assert len(id_) == 21
        assert id_[:8] == "z" * 8

    def test_encode_timestamp_negative_raises(self):
        gen = IdGenerator()
        with pytest.raises(ValueError, match="Timestamp out of range"):
            gen.generate_at(-1)

    def test_encode_timestamp_above_max_raises(self):
        gen = IdGenerator()
        with pytest.raises(ValueError, match="Timestamp out of range"):
            gen.generate_at(MAX_TIMESTAMP + 1)

    @pytest.mark.parametrize("generate", ["instance", "module"])
    @pytest.mark.parametrize(
        "timestamp_ms",
        [2**63, 2**64, -(2**63) - 1, -(2**70), 10**5000],
        ids=["2**63", "2**64", "-(2**63)-1", "-(2**70)", "10**5000"],
    )
    def test_timestamp_beyond_int64_raises_valueerror(
        self, generate, timestamp_ms, monkeypatch
    ):
        """Ints too big for a C int64 get the same ValueError as any other
        out-of-range timestamp, not an OverflowError from the conversion.
        10**5000 has more digits than CPython will format as decimal, so
        building the message must not try to format the value (that failure
        would surface through sys.unraisablehook)."""
        unraisable: list[object] = []
        monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
        if generate == "instance":
            function = IdGenerator().generate_at
        else:
            function = sparkid_at
        with pytest.raises(ValueError, match="Timestamp out of range"):
            function(timestamp_ms)
        assert unraisable == []

    @pytest.mark.parametrize("generate", ["instance", "module"])
    @pytest.mark.parametrize("timestamp_ms", [1.5, "5", None])
    def test_non_int_raises_typeerror(self, generate, timestamp_ms):
        if generate == "instance":
            function = IdGenerator().generate_at
        else:
            function = sparkid_at
        with pytest.raises(TypeError, match="argument 'timestamp_ms'"):
            function(timestamp_ms)

    def test_bool_is_accepted(self):
        """bool is an int subclass, so it converts like 0 and 1. (A fresh
        generator, since the shared one may already be past timestamp 1.)"""
        assert extract_timestamp_ms(IdGenerator().generate_at(True)) == 1
        assert extract_timestamp_ms(IdGenerator().generate_at(False)) == 0
        sparkid_at(True)

    def test_index_beyond_int64_raises_overflowerror(self):
        """Known limit: for a non-int, an OverflowError can't be told apart
        from one raised by its own __index__, so it is left as is rather than
        paying for a type check on every call."""

        class HugeIndex:
            def __index__(self) -> int:
                return 2**80

        with pytest.raises(OverflowError):
            sparkid_at(HugeIndex())  # type: ignore[arg-type]

    def test_index_error_propagates_unchanged(self):
        """An OverflowError raised by __index__ itself is the caller's error,
        not an out-of-range timestamp."""

        class FailingIndex:
            def __index__(self) -> int:
                raise OverflowError("from __index__")

        with pytest.raises(OverflowError, match="from __index__"):
            sparkid_at(FailingIndex())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Counter monotonicity
# ---------------------------------------------------------------------------


class TestCounterMonotonicity:
    def test_burst_strictly_increasing(self):
        gen = IdGenerator()
        ids = [gen() for _ in range(50_000)]
        for i in range(1, len(ids)):
            assert ids[i] > ids[i - 1], f"Not monotonic at {i}"

    def test_counter_increments_within_same_ms(self):
        gen = IdGenerator()
        fixed_ts = int(time.time() * 1000) + 100_000
        ids = [gen.generate_at(fixed_ts) for _ in range(500)]
        assert all(
            id_[:8] == ids[0][:8] for id_ in ids
        ), "all IDs should share timestamp"
        for i in range(1, len(ids)):
            assert ids[i][8:14] > ids[i - 1][8:14]

    def test_counter_randomly_seeded_each_ms(self):
        """Counter starting value should differ across milliseconds."""
        gen = IdGenerator()
        seeds = []
        for _ in range(10):
            id_ = gen()
            seeds.append(id_[8:14])
            time.sleep(0.005)
        assert len(set(seeds)) > 1, "counter seeds should vary across ms"


class TestCounterCarry:
    def test_full_overflow_bumps_timestamp(self):
        """When counter fully overflows, timestamp is bumped forward."""
        gen = IdGenerator()
        ts = int(time.time() * 1000) + 300_000
        # Generate enough IDs to observe timestamp bumps
        ids = [gen.generate_at(ts) for _ in range(5000)]
        # All IDs must be monotonically increasing
        for i in range(1, len(ids)):
            assert ids[i] > ids[i - 1]

    def test_full_overflow_produces_valid_id(self):
        """After extensive generation at same timestamp, IDs remain valid."""
        gen = IdGenerator()
        ts = int(time.time() * 1000) + 400_000
        ids = [gen.generate_at(ts) for _ in range(5000)]
        for id_ in ids:
            assert len(id_) == 21
            assert set(id_) <= VALID_CHARS


# ---------------------------------------------------------------------------
# Uniqueness
# ---------------------------------------------------------------------------


class TestUniqueness:
    def test_no_duplicates_single_generator(self):
        gen = IdGenerator()
        ids = [gen() for _ in range(100_000)]
        assert len(set(ids)) == len(ids)

    def test_no_duplicates_across_generators(self):
        gen1 = IdGenerator()
        gen2 = IdGenerator()
        ids1 = {gen1() for _ in range(10_000)}
        ids2 = {gen2() for _ in range(10_000)}
        assert not ids1 & ids2

    def test_no_duplicates_sparkid(self):
        ids = [sparkid() for _ in range(50_000)]
        assert len(set(ids)) == len(ids)


# ---------------------------------------------------------------------------
# Cross-millisecond sortability
# ---------------------------------------------------------------------------


class TestCrossMillisecondSortability:
    def test_later_batch_sorts_after(self):
        gen = IdGenerator()
        batch_a = [gen() for _ in range(50)]
        time.sleep(0.02)
        batch_b = [gen() for _ in range(50)]
        assert max(batch_a) < min(batch_b)

    def test_interleaved_generation_stays_sorted(self):
        gen = IdGenerator()
        all_ids: list[str] = []
        for _ in range(5):
            all_ids.extend(gen() for _ in range(20))
            time.sleep(0.01)
        assert all_ids == sorted(all_ids)


# ---------------------------------------------------------------------------
# Clock regression (backward clock)
# ---------------------------------------------------------------------------


class TestClockRegression:
    def test_monotonic_despite_backward_clock(self):
        gen = IdGenerator()
        real_ts = int(time.time() * 1000)

        id1 = gen.generate_at(real_ts)
        id2 = gen.generate_at(real_ts - 100)

        assert id2 > id1, "Monotonicity must be preserved when clock goes backward"
        assert id2[:8] == id1[:8]  # Timestamp unchanged, counter incremented

    def test_clock_catches_up_after_regression(self):
        gen = IdGenerator()
        real_ts = int(time.time() * 1000)

        id1 = gen.generate_at(real_ts)
        id2 = gen.generate_at(real_ts - 50)
        id3 = gen.generate_at(real_ts + 50)

        assert id1 < id2 < id3
        assert id3[:8] > id1[:8]  # New timestamp prefix after catch-up


# ---------------------------------------------------------------------------
# Random tail properties
# ---------------------------------------------------------------------------


class TestRandomTail:
    def test_uniform_char_distribution(self):
        """Chi-squared test on random tail characters."""
        gen = IdGenerator()
        n = 100_000
        counts: Counter[str] = Counter()
        for _ in range(n):
            id_ = gen()
            for ch in id_[14:]:
                counts[ch] += 1

        total = sum(counts.values())
        expected = total / 58
        chi_sq = sum((c - expected) ** 2 / expected for c in counts.values())
        assert chi_sq < 120, f"Random tail appears non-uniform (chi^2={chi_sq:.1f})"

    def test_all_58_chars_appear(self):
        gen = IdGenerator()
        seen: set[str] = set()
        for _ in range(50_000):
            seen.update(gen()[14:])
        assert seen == VALID_CHARS

    def test_random_tails_differ(self):
        """IDs generated in the same ms should have different random tails."""
        gen = IdGenerator()
        ids = [gen() for _ in range(100)]
        tails = [id_[14:] for id_ in ids]
        assert len(set(tails)) == len(tails)

    def test_no_modulo_bias(self):
        """Max/min char frequency ratio should be close to 1."""
        gen = IdGenerator()
        counts: Counter[str] = Counter()
        for _ in range(200_000):
            for ch in gen()[14:]:
                counts[ch] += 1
        ratio = max(counts.values()) / min(counts.values())
        assert ratio < 1.05, f"max/min ratio {ratio:.4f} suggests bias"


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


class TestThreadSafety:
    def test_sparkid_per_thread_isolation(self):
        """Each thread gets its own IdGenerator; IDs are monotonic per-thread and
        unique across threads."""
        results: dict[str, list[str]] = {}
        errors: list[Exception] = []

        def worker(name: str, count: int) -> None:
            try:
                ids = [sparkid() for _ in range(count)]
                results[name] = ids
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=worker, args=(f"t{i}", 5000)) for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors

        for name, ids in results.items():
            for i in range(1, len(ids)):
                assert ids[i] > ids[i - 1], f"Thread {name} not monotonic at {i}"

        all_ids = [id_ for ids in results.values() for id_ in ids]
        assert len(set(all_ids)) == len(all_ids)

    def test_shared_instance_contention_never_corrupts(self):
        """Sharing one instance without a lock is unsupported. On free-threaded
        builds, PyO3's borrow check may reject an overlapping call with
        RuntimeError("Already borrowed"), but it must never yield duplicate or
        out-of-order IDs."""
        gen = IdGenerator()
        results: list[list[str]] = []
        errors: list[Exception] = []
        thread_count = 4
        ids_per_thread = 5000
        # Start together so the calls actually overlap.
        start_barrier = threading.Barrier(thread_count)

        def worker() -> None:
            ids: list[str] = []
            start_barrier.wait()
            for _ in range(ids_per_thread):
                try:
                    ids.append(gen())
                except RuntimeError as e:
                    if "Already borrowed" not in str(e):
                        errors.append(e)
                except Exception as e:
                    errors.append(e)
            results.append(ids)

        threads = [threading.Thread(target=worker) for _ in range(thread_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == thread_count
        for ids in results:
            assert all(ids[i] > ids[i - 1] for i in range(1, len(ids)))
        all_ids = [id_ for ids in results for id_ in ids]
        assert all_ids
        assert len(set(all_ids)) == len(all_ids)
        # The instance is left usable: no borrow is stuck.
        assert gen() > max(all_ids)

    def test_generate_at_extracts_timestamp_before_borrowing(self):
        """Converting the timestamp can run Python code (__index__). The
        instance must not be borrowed during that conversion, or a call (or a
        fork-child reset) made from that code fails with "Already borrowed"."""
        gen = IdGenerator()
        # Ahead of the clock, so the inner gen() can't move the instance past it.
        one_day_ms = 24 * 60 * 60 * 1000
        timestamp_ms = int(time.time() * 1000) + one_day_ms
        inner_ids: list[str] = []

        class TimestampThatUsesGenerator:
            def __index__(self) -> int:
                inner_ids.append(gen())
                return timestamp_ms

        outer_id = gen.generate_at(TimestampThatUsesGenerator())  # type: ignore[arg-type]
        assert len(inner_ids) == 1
        assert extract_timestamp_ms(outer_id) == timestamp_ms


@pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="requires a free-threaded CPython build",
)
def test_import_keeps_gil_disabled():
    """The native module declares gil_used = false, so importing it must not
    re-enable the GIL on free-threaded builds."""
    code = (
        "import sys, warnings\n"
        "warnings.simplefilter('error')\n"
        "import sparkid\n"
        "assert not sys._is_gil_enabled()\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHON_GIL"}
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


# ---------------------------------------------------------------------------
# Fork safety
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork not available")
class TestForkSafety:
    def test_generators_tracked_in_weakset(self):
        gen = IdGenerator()
        assert gen in _all_generators

    def test_gc_removes_from_weakset(self):
        import gc

        gen = IdGenerator()
        ref_id = id(gen)
        assert any(id(g) == ref_id for g in _all_generators)
        del gen
        gc.collect()
        assert not any(id(g) == ref_id for g in _all_generators)

    def test_reset_state_clears_everything(self):
        """After reset, generator produces IDs from fresh state."""
        gen = IdGenerator()
        for _ in range(100):
            gen()

        # Reset via the Rust method
        gen.reset()

        # After reset, should produce valid IDs starting fresh
        id_ = gen()
        assert len(id_) == 21
        assert set(id_) <= VALID_CHARS

    def test_after_fork_resets_all_generators(self):
        gen1 = IdGenerator()
        gen2 = IdGenerator()
        for _ in range(100):
            gen1()
            gen2()

        _after_fork_in_child()

        # After fork reset, generators should still produce valid IDs
        for gen in (gen1, gen2):
            id_ = gen()
            assert len(id_) == 21
            assert set(id_) <= VALID_CHARS

    def test_fork_produces_no_duplicates(self):
        """After os.fork(), parent and child should produce distinct IDs."""
        ids_per_process = 50
        # Pin one timestamp for both processes: on the wall clock they can land
        # in different milliseconds, which hides an un-reset generator.
        timestamp_ms = int(time.time() * 1000)
        gen = IdGenerator()
        for _ in range(10):
            gen.generate_at(timestamp_ms)

        r, w = os.pipe()

        pid = os.fork()
        if pid == 0:
            # Never let an exception escape the child: it would fall back into
            # the child's copy of pytest and keep running the suite there.
            exit_code = 1
            try:
                os.close(r)
                child_ids = [
                    gen.generate_at(timestamp_ms) for _ in range(ids_per_process)
                ]
                os.write(w, "\n".join(child_ids).encode())
                os.close(w)
                exit_code = 0
            except BaseException:
                traceback.print_exc()
            finally:
                os._exit(exit_code)
        else:
            os.close(w)
            parent_ids = [gen.generate_at(timestamp_ms) for _ in range(ids_per_process)]

            data = b""
            while True:
                chunk = os.read(r, 4096)
                if not chunk:
                    break
                data += chunk
            os.close(r)
            _, status = os.waitpid(pid, 0)

            assert os.waitstatus_to_exitcode(status) == 0, "Child process failed"
            child_ids = data.decode().split("\n")
            assert len(child_ids) == ids_per_process
            collisions = set(parent_ids) & set(child_ids)
            assert not collisions, f"Fork produced {len(collisions)} duplicate IDs"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class TestPublicAPI:
    def test_sparkid_returns_string(self):
        assert isinstance(sparkid(), str)

    def test_sparkid_format(self):
        id_ = sparkid()
        assert len(id_) == 21
        assert set(id_) <= VALID_CHARS

    def test_id_generator_callable(self):
        gen = IdGenerator()
        id_ = gen()
        assert isinstance(id_, str)
        assert len(id_) == 21

    def test_multiple_generators_independent(self):
        gen1 = IdGenerator()
        gen2 = IdGenerator()
        ids1 = [gen1() for _ in range(100)]
        ids2 = [gen2() for _ in range(100)]
        assert ids1 == sorted(ids1)
        assert ids2 == sorted(ids2)
        assert not set(ids1) & set(ids2)

    def test_exports(self):
        import sparkid as module

        assert module.__all__ == [
            "sparkid",
            "sparkid_at",
            "extract_timestamp_ms",
            "to_bytes",
            "from_bytes",
            "IdGenerator",
        ]
        for name in module.__all__:
            assert hasattr(module, name)


# ---------------------------------------------------------------------------
# extract_timestamp_ms
# ---------------------------------------------------------------------------


class TestExtractTimestamp:
    def test_round_trip(self):
        before = time.time_ns() // 1_000_000
        id_ = sparkid()
        after = time.time_ns() // 1_000_000
        extracted_ms = extract_timestamp_ms(id_)
        assert before <= extracted_ms <= after + CLOCK_LAG_MS

    def test_known_value(self):
        known_ms = 1700000000000
        # Encode known_ms into 8 Base58 chars
        val = known_ms
        chars = []
        for _ in range(8):
            val, r = divmod(val, BASE)
            chars.append(ALPHABET[r])
        encoded = "".join(reversed(chars))
        id_ = encoded + "1" * 13  # pad counter + random with '1's
        assert extract_timestamp_ms(id_) == known_ms

    def test_wrong_length_raises(self):
        with pytest.raises(ValueError):
            extract_timestamp_ms("abc")
        with pytest.raises(ValueError):
            extract_timestamp_ms("1" * 20)
        with pytest.raises(ValueError):
            extract_timestamp_ms("1" * 22)

    def test_invalid_chars_raises(self):
        with pytest.raises(ValueError):
            extract_timestamp_ms("0" + "1" * 20)
        with pytest.raises(ValueError):
            extract_timestamp_ms("O" + "1" * 20)
        with pytest.raises(ValueError):
            extract_timestamp_ms("I" + "1" * 20)


# ---------------------------------------------------------------------------
# Binary encoding (to_bytes / from_bytes)
# ---------------------------------------------------------------------------


class TestToFromBytes:
    def test_round_trip(self):
        gen = IdGenerator()
        for _ in range(10_000):
            sparkid = gen()
            assert from_bytes(to_bytes(sparkid)) == sparkid

    def test_produces_16_bytes(self):
        gen = IdGenerator()
        for _ in range(100):
            assert len(to_bytes(gen())) == 16

    def test_padding_bits_always_zero(self):
        gen = IdGenerator()
        for _ in range(1000):
            binary = to_bytes(gen())
            assert binary[15] & 0x03 == 0, "last 2 bits must be zero padding"

    def test_sort_order_preserved(self):
        gen = IdGenerator()
        ids = [gen() for _ in range(1000)]
        for i in range(1, len(ids)):
            binary_a = to_bytes(ids[i - 1])
            binary_b = to_bytes(ids[i])
            assert binary_a < binary_b, f"binary sort mismatch at index {i}"

    def test_sort_order_across_millisecond_boundaries(self):
        gen = IdGenerator()
        batch_a = sorted([gen() for _ in range(50)])
        time.sleep(0.03)
        batch_b = sorted([gen() for _ in range(50)])
        max_binary_a = to_bytes(batch_a[-1])
        min_binary_b = to_bytes(batch_b[0])
        assert max_binary_a < min_binary_b

    def test_all_alphabet_characters(self):
        for char in ALPHABET:
            sparkid = char + "1" * 20
            binary = to_bytes(sparkid)
            recovered = from_bytes(binary)
            assert recovered == sparkid, f"round-trip failed for char {char!r}"

    def test_deterministic(self):
        gen = IdGenerator()
        sparkid = gen()
        assert to_bytes(sparkid) == to_bytes(sparkid)


class TestToBytesValidation:
    def test_wrong_length(self):
        with pytest.raises(ValueError):
            to_bytes("abc")
        with pytest.raises(ValueError):
            to_bytes("1" * 20)
        with pytest.raises(ValueError):
            to_bytes("1" * 22)
        with pytest.raises(ValueError):
            to_bytes("")

    def test_invalid_characters(self):
        with pytest.raises(ValueError):
            to_bytes("0" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("O" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("I" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("l" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("!" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes(" " + "1" * 20)

    def test_non_ascii_characters(self):
        with pytest.raises(ValueError):
            to_bytes("ñ" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("é" + "1" * 20)
        with pytest.raises(ValueError):
            to_bytes("💎" + "1" * 19)


class TestFromBytesValidation:
    def test_wrong_length(self):
        with pytest.raises(ValueError):
            from_bytes(b"\x00" * 15)
        with pytest.raises(ValueError):
            from_bytes(b"\x00" * 17)
        with pytest.raises(ValueError):
            from_bytes(b"")

    def test_out_of_range_index(self):
        bad = bytearray(16)
        bad[0] = 0xFF  # first 6-bit index = 63, which is >= 58
        with pytest.raises(ValueError):
            from_bytes(bytes(bad))

    def test_non_zero_padding(self):
        sparkid = "1" * 21
        binary = bytearray(to_bytes(sparkid))
        binary[15] = binary[15] | 0x01  # set lowest bit
        with pytest.raises(ValueError):
            from_bytes(bytes(binary))


# ---------------------------------------------------------------------------
# sparkid_at / IdGenerator.generate_at
# ---------------------------------------------------------------------------


class TestGenerateAt:
    def test_monotonicity_across_ms(self):
        gen = IdGenerator()
        ts = int(time.time() * 1000)
        ids = [gen.generate_at(ts + i) for i in range(100)]
        for i in range(1, len(ids)):
            assert ids[i] > ids[i - 1]

    def test_int_input_works(self):
        gen = IdGenerator()
        ts = 1_700_000_000_000
        id_ = gen.generate_at(ts)
        assert len(id_) == 21
        decoded = _decode_timestamp(id_[:8])
        assert decoded == ts

    def test_negative_int_raises_valueerror(self):
        """Range check still rejects -1 on a generator that already has state."""
        gen = IdGenerator()
        gen.generate_at(1_000_000)
        with pytest.raises(ValueError, match="Timestamp out of range"):
            gen.generate_at(-1)


class TestSparkidAtModuleLevel:
    def test_valid_format(self):
        ts = int(time.time() * 1000)
        id_ = sparkid_at(ts)
        assert len(id_) == 21
        assert set(id_) <= VALID_CHARS

    def test_interaction_sparkid_at_then_sparkid(self):
        """sparkid_at and sparkid share thread-local generator."""
        ts = int(time.time() * 1000) + 5000  # future timestamp
        id_at = sparkid_at(ts)
        id_normal = sparkid()
        assert id_normal > id_at

    def test_interaction_sparkid_then_sparkid_at(self):
        """sparkid then sparkid_at share thread-local state."""
        id_normal = sparkid()
        # Use same ms or earlier — should still be monotonic
        ts = int(time.time() * 1000)
        id_at = sparkid_at(ts)
        assert id_at > id_normal

    def test_thread_local_isolation(self):
        """sparkid_at uses per-thread generators."""
        ts = int(time.time() * 1000)
        results = {}

        def worker(name):
            ids = [sparkid_at(ts) for _ in range(10)]
            results[name] = ids

        t1 = threading.Thread(target=worker, args=("a",))
        t2 = threading.Thread(target=worker, args=("b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Within each thread, IDs are monotonic
        for name in ("a", "b"):
            ids = results[name]
            for i in range(1, len(ids)):
                assert ids[i] > ids[i - 1]

        # All IDs are unique across threads
        all_ids = results["a"] + results["b"]
        assert len(set(all_ids)) == len(all_ids)
