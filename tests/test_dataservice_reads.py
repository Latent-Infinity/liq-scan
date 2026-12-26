"""Bar reads go through ``DataService`` and return what ``read_multi`` returned.

Every frame here is hand-built mechanics data (round prices, constant
volume) written with ``ParquetStore`` into ``tmp_path``; none of it is
market evidence. The old path (``ParquetStore.read_multi``) is called
directly only as the parity reference.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from liq.data.exceptions import LockboxViolationError
from liq.data.lockbox import USAGE_LOG_FILENAME
from liq.data.service import DataService
from liq.scan.engine import ScanEngine
from liq.store.parquet import ParquetStore

_SRC = Path(__file__).resolve().parents[1] / "src" / "liq" / "scan"


def _mechanics_bars(start: datetime, n: int, px: float = 10.0) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "timestamp": [start + timedelta(minutes=i) for i in range(n)],
            "open": [px] * n,
            "high": [px + 1] * n,
            "low": [px - 1] * n,
            "close": [px] * n,
            "volume": [100] * n,
        }
    )


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from liq.data.settings import get_settings, get_store

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    get_settings.cache_clear()
    get_store.cache_clear()
    store = ParquetStore(str(tmp_path))
    yield store, DataService(), tmp_path
    get_settings.cache_clear()
    get_store.cache_clear()


def _engine(ds: DataService, store: ParquetStore, **kw: str) -> ScanEngine:
    kw.setdefault("purpose", "dev_smoke")
    kw.setdefault("arm_id", "liq-scan-tests")
    return ScanEngine(data_service=ds, store=store, **kw)  # type: ignore[arg-type]


# Month-boundary span so each key holds two partition files.
_SPAN_START = datetime(2024, 5, 31, 23, 50, tzinfo=UTC)


class TestReadParity:
    @pytest.mark.parametrize(
        ("start", "end", "symbols"),
        [
            # Half-open window crossing a day and a month boundary.
            (
                datetime(2024, 5, 31, 23, 55, tzinfo=UTC),
                datetime(2024, 6, 1, 0, 5, tzinfo=UTC),
                ["BBB", "AAA"],
            ),
            # One requested key has no data on disk.
            (
                datetime(2024, 5, 31, 23, 50, tzinfo=UTC),
                datetime(2024, 6, 1, 0, 10, tzinfo=UTC),
                ["AAA", "NOPE", "BBB"],
            ),
            # Window holds no rows for keys that exist.
            (
                datetime(2024, 7, 1, 13, 30, tzinfo=UTC),
                datetime(2024, 7, 1, 14, 0, tzinfo=UTC),
                ["AAA", "BBB"],
            ),
            # Every key missing.
            (
                datetime(2024, 5, 31, 23, 50, tzinfo=UTC),
                datetime(2024, 6, 1, 0, 10, tzinfo=UTC),
                ["NOPE"],
            ),
            # Non-UTC window bounds.
            (
                datetime(2024, 5, 31, 23, 58, tzinfo=UTC).astimezone(ZoneInfo("America/New_York")),
                datetime(2024, 6, 1, 0, 3, tzinfo=UTC),
                ["AAA", "BBB"],
            ),
        ],
    )
    def test_dataservice_read_matches_read_multi(
        self, stack, start: datetime, end: datetime, symbols: list[str]
    ) -> None:
        store, ds, _root = stack
        store.write("databento/AAA/bars/1m", _mechanics_bars(_SPAN_START, 20, px=10.0))
        store.write("databento/BBB/bars/1m", _mechanics_bars(_SPAN_START, 20, px=20.0))
        engine = _engine(ds, store)

        new = engine._read_bars(symbols, start, end)
        old = store.read_multi([f"databento/{s}/bars/1m" for s in symbols], start=start, end=end)

        assert_frame_equal(new.data, old.data)
        assert new.missing_keys == old.missing_keys

    def test_key_directory_without_files_is_missing(self, stack) -> None:
        store, ds, root = stack
        (root / "databento" / "EMPTY" / "bars" / "1m").mkdir(parents=True)
        start, end = _SPAN_START, _SPAN_START + timedelta(minutes=10)

        new = _engine(ds, store)._read_bars(["EMPTY"], start, end)
        old = store.read_multi(["databento/EMPTY/bars/1m"], start=start, end=end)

        assert_frame_equal(new.data, old.data)
        assert new.missing_keys == old.missing_keys == ("databento/EMPTY/bars/1m",)


class TestDeclaredPurpose:
    def test_engine_requires_purpose_and_arm_id(self, stack) -> None:
        store, ds, _root = stack
        with pytest.raises(TypeError):
            ScanEngine(data_service=ds, store=store)  # type: ignore[call-arg]

    def test_read_is_logged_with_arm_id(self, stack) -> None:
        store, ds, root = stack
        store.write("databento/AAA/bars/1m", _mechanics_bars(_SPAN_START, 20))
        _engine(ds, store, arm_id="scan-arm-x")._read_bars(
            ["AAA"], _SPAN_START, _SPAN_START + timedelta(minutes=5)
        )
        log = (root / USAGE_LOG_FILENAME).read_text()
        assert "scan-arm-x" in log
        assert "dev_smoke" in log

    def test_research_read_reaching_lockbox_is_refused(self, stack) -> None:
        store, ds, root = stack
        store.write("tradestation/AAA/bars/1m", _mechanics_bars(_SPAN_START, 20))
        engine = _engine(ds, store, provider="tradestation", purpose="discovery", arm_id="arm-q")
        with pytest.raises(LockboxViolationError, match="lockbox"):
            engine._read_bars(
                ["AAA"],
                datetime(2026, 1, 5, 14, 30, tzinfo=UTC),
                datetime(2026, 1, 5, 15, 0, tzinfo=UTC),
            )
        log = root / USAGE_LOG_FILENAME
        assert not log.exists() or "arm-q" not in log.read_text()

    def test_exclusive_midnight_end_does_not_claim_next_day(self, stack) -> None:
        # A window ending exactly at the lockbox's first instant reads nothing
        # from it, so the guard must not be told it does.
        store, ds, _root = stack
        store.write("tradestation/AAA/bars/1m", _mechanics_bars(_SPAN_START, 20))
        engine = _engine(ds, store, provider="tradestation", purpose="discovery", arm_id="arm-q")
        result = engine._read_bars(
            ["AAA"],
            datetime(2024, 12, 31, 23, 0, tzinfo=UTC),
            datetime(2025, 1, 1, 0, 0, tzinfo=UTC),
        )
        assert result.missing_keys == ()


# Calls that read store parquet; persistence.py reads only liq-scan's own
# scan-run outputs, never bars.
_FORBIDDEN_CALLS = {"read_multi", "read_parquet", "scan_parquet", "read_latest", "read_pinned_path"}
_STORE_READ_ALLOWED_FILES = {"persistence.py"}
# shortcut: DataService has no stored corporate-actions reader yet; this one
# site stays a direct read until it does.
_STORE_READ_ALLOWED_FUNCTIONS = {("engine.py", "_first_split_event")}


def _direct_reads() -> list[str]:
    found: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self, filename: str) -> None:
            self.filename = filename
            self.func = "<module>"

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            outer, self.func = self.func, node.name
            self.generic_visit(node)
            self.func = outer

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                store_read = (
                    attr == "read"
                    and "store" in ast.unparse(node.func.value).lower()
                    and self.filename not in _STORE_READ_ALLOWED_FILES
                    and (self.filename, self.func) not in _STORE_READ_ALLOWED_FUNCTIONS
                )
                if attr in _FORBIDDEN_CALLS or store_read:
                    found.append(f"{self.filename}:{node.lineno} {attr}")
            self.generic_visit(node)

    for path in sorted(_SRC.rglob("*.py")):
        _Visitor(path.name).visit(ast.parse(path.read_text(), filename=str(path)))
    return found


def test_src_does_not_read_store_parquet_directly() -> None:
    assert _direct_reads() == []


def test_direct_read_scan_detects_a_planted_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "planted.py").write_text(
        "def f(store, keys, s, e):\n    store.read_multi(keys, s, e)\n    return store.read('k')\n"
    )
    monkeypatch.setitem(globals(), "_SRC", tmp_path)
    assert _direct_reads() == ["planted.py:2 read_multi", "planted.py:3 read"]


@pytest.mark.parametrize(
    "args",
    [
        [
            "execute",
            "--universe",
            "AAA",
            "--as-of",
            "2024-06-03T20:00:00+00:00",
            "--window",
            "trading_minutes:30",
        ],
        ["sweep", "--query", "q.yaml", "--start", "2024-06-03", "--end", "2024-06-03"],
    ],
)
def test_cli_requires_purpose_and_arm_id(args: list[str]) -> None:
    from typer.testing import CliRunner

    from liq.scan.cli import app

    runner = CliRunner()
    missing_purpose = runner.invoke(app, args)
    assert missing_purpose.exit_code == 2
    assert "--purpose" in missing_purpose.output
    missing_arm = runner.invoke(app, [*args, "--purpose", "dev_smoke"])
    assert missing_arm.exit_code == 2
    assert "--arm-id" in missing_arm.output
