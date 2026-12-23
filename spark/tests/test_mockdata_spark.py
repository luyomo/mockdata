"""Run from the repository root: pytest spark/tests"""
import csv
import glob
import json
import re
import sys
import uuid
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "spark"))

import mockdata_spark as m  # noqa: E402

SAMPLES = sorted([*ROOT.glob("etc/*.yaml"), *ROOT.glob("examples/**/*.yaml")])


def col(body, dtype="string", name="c"):
    return f"  - {{Name: {name}, DataType: '{dtype}', {body}}}\n"


def cfg(*columns):
    return "COLUMNS:\n" + "".join(columns)


@pytest.fixture(scope="session")
def spark():
    from pyspark.sql import SparkSession

    session = (SparkSession.builder.master("local[2]").config("spark.ui.enabled", "false")
               .config("spark.sql.session.timeZone", "UTC")
               .config("spark.sql.codegen.wholeStage", "false").getOrCreate())
    yield session
    session.stop()


def rows_of(spark, text, rows=2000, seed=7, offset=0, partitions=3):
    table = m.parse_config(text, rows, offset)
    return m.build_dataframe(spark, table, seed, partitions).collect()


def values_of(spark, *columns, **kwargs):
    return [r["c"] for r in rows_of(spark, cfg(*columns), **kwargs)]


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: str(p.relative_to(ROOT)))
def test_repository_samples_generate(spark, path):
    rows = rows_of(spark, path.read_text(), rows=50)
    assert len(rows) == 50


def test_sequence_and_offset(spark):
    assert sorted(values_of(spark, col("Function: sequence", "bigint"), rows=100)) == list(range(1, 101))
    started = col("Function: sequence, Parameters: [{key: start, value: 30002}]", "bigint")
    assert sorted(values_of(spark, started, rows=5, offset=10)) == list(range(30012, 30017))


@pytest.mark.parametrize("body,dtype,expected", [
    ("Function: random, Min: 3, Max: 6", "int", {3, 4, 5, 6}),
    ("Function: random, Max: 2", "int", {0, 1, 2}),
    ("Function: list, Values: [NO, 12:30, '007', 2022-01-01]", "string", {"NO", "12:30", "007", "2022-01-01"}),
    ("Function: list, Values: [1, 2]", "int", {1, 2}),
    ("Function: BROWSER", "varchar(20)", {"Chrome", "IE", "Safari"}),
    ("Function: RandomInt", "int", set(range(100))),
    ("Function: RandomDate, Parameters: [{key: min, value: 2024-02-28}, {key: max, value: 2024-03-01}]", "date",
     {date(2024, 2, 28), date(2024, 2, 29), date(2024, 3, 1)}),
])
def test_exact_value_sets(spark, body, dtype, expected):
    assert set(values_of(spark, col(body, dtype))) == expected


def test_weighted_functions(spark):
    got = values_of(spark, col("Function: WeightedList, Parameters: [{key: values, value: [A, B, null, Z]}, "
                               "{key: weights, value: [70, 20, 10, 0]}]"), rows=20000)
    assert set(got) == {"A", "B", None}
    assert got.count("A") / 20000 == pytest.approx(0.7, abs=0.02)
    assert got.count(None) / 20000 == pytest.approx(0.1, abs=0.02)

    got = values_of(spark, col("Function: WeightedIntRange, Parameters: [{key: values, value: ['1-10', '-5--3']}, "
                               "{key: weights, value: [1, 3]}]", "integer"), rows=20000)
    assert set(got) == set(range(1, 11)) | {-5, -4, -3}
    assert sum(v < 0 for v in got) / 20000 == pytest.approx(0.75, abs=0.02)


def test_string_functions(spark):
    got = values_of(spark, col("Function: RandomString, Parameters: [{key: min, value: '0'}, {key: max, value: 4}]"))
    assert {len(v) for v in got} == {0, 1, 2, 3, 4}
    assert set("".join(got)) == set(m.LETTERS)

    got = values_of(spark, col("Function: UniqueRandomString, Parameters: [{key: min, value: 0}, {key: max, value: 1}]"))
    assert len(set(got)) == 2000 and all(re.fullmatch(r"[A-Za-z]?\d+", v) for v in got)

    got = values_of(spark, col("Function: uuid"))
    assert len(set(got)) == 2000
    assert all(uuid.UUID(v).version == 4 and uuid.UUID(v).variant == uuid.RFC_4122 for v in got)

    assert all(re.fullmatch(r"[0-9a-f]{20}", v) for v in values_of(spark, col("Function: RandomHex")))
    for v in values_of(spark, col("Function: IPADDR")):
        octets = [int(o) for o in v.split(".")]
        assert len(octets) == 4 and 1 <= octets[0] <= 254 and max(octets) <= 255


@pytest.mark.parametrize("length", [1, 6, 7, 120, m.MAX_UNROLLED_LETTERS, 1000])
def test_random_string_length_and_distribution(spark, length):
    body = f"Function: RandomString, Parameters: [{{key: min, value: {length}}}, {{key: max, value: {length}}}]"
    got = values_of(spark, col(body), rows=3000)
    assert {len(v) for v in got} == {length}
    if length >= 6:
        assert len(set(got)) == 3000
        counts = Counter("".join(got))
        expected = 3000 * length / 52
        # Chi-square with 51 degrees of freedom: above 110 has probability around 1e-6.
        assert sum((counts[c] - expected) ** 2 / expected for c in m.LETTERS) < 110


def test_long_string_loop_matches_unrolled(spark, monkeypatch):
    body = "Function: RandomString, Parameters: [{key: min, value: 50}, {key: max, value: 60}]"
    unrolled = values_of(spark, col(body), rows=50)
    monkeypatch.setattr(m, "MAX_UNROLLED_LETTERS", 0)
    assert values_of(spark, col(body), rows=50) == unrolled


def test_decimal(spark):
    got = values_of(spark, col("Function: RandomDecimal", "decimal(4,2)"))
    assert min(got) >= 0 and 99 < max(got) < 100 and None not in got
    assert all(re.fullmatch(r"\d+\.\d\d", v) for v in values_of(spark, col("Function: RandomDecimal")))


def test_template(spark):
    body = ("Function: Template, Parameters: [{key: content, value: "
            "'{\"ip\": \"{{$IPADDR}}\", \"same\": \"{{ $IPADDR }}\", \"u\": \"{{.GenerateData}}\"}'}, "
            "{key: min, value: 1}, {key: max, value: 3}, {key: format, value: 'u%04d'}]")
    got = [json.loads(v) for v in values_of(spark, col(body, "json"))]
    assert all(v["ip"] == v["same"] for v in got)
    assert {v["u"] for v in got} == {"u0001", "u0002", "u0003"}


def test_date_after_and_null_probability(spark):
    text = cfg(
        col("Function: RandomDate, NullProbability: 0.3, "
            "Parameters: [{key: min, value: 2024-01-01}, {key: max, value: 2024-12-31}]", "datetime", "a"),
        col("Function: RandomDate, Parameters: [{key: after, value: a}, {key: minDays, value: 1}, "
            "{key: maxDays, value: 3}]", "date", "b"))
    rows = rows_of(spark, text, rows=10000)
    assert sum(r.a is None for r in rows) / 10000 == pytest.approx(0.3, abs=0.02)
    assert all((r.a is None) == (r.b is None) for r in rows)
    assert {(r.b - r.a.date()).days for r in rows if r.a} == {1, 2, 3}


def test_seed_reproducible_and_independent_of_partitions(spark):
    text = (ROOT / "etc/data.config.yaml").read_text()
    first = sorted(rows_of(spark, text, partitions=1))
    assert first == sorted(rows_of(spark, text, partitions=5))
    assert first != sorted(rows_of(spark, text, seed=8))
    split = rows_of(spark, text, rows=1200) + rows_of(spark, text, rows=800, offset=1200)
    assert first == sorted(split)


def test_same_function_in_two_columns_is_independent(spark):
    body = "Function: random, Min: 1, Max: 100"
    rows = rows_of(spark, cfg(col(body, "int", "a"), col(body, "int", "b")))
    assert sum(r.a == r.b for r in rows) < 100


@pytest.mark.parametrize("columns,message", [
    ([col("Function: nope")], "unknown Function"),
    ([col("Function: uuid", "geometry")], "unsupported DataType"),
    ([col("Function: uuid", "int")], "do not fit DataType int"),
    ([col("Function: uuid"), col("Function: uuid", name="C")], "duplicate column name"),
    ([col("Function: random, Max: 300", "tinyint")], "do not fit DataType tinyint"),
    ([col("Function: random", "int")], "requires both min and max"),
    ([col("Function: random, Min: 5, Max: 1", "int")], "greater than max"),
    ([col("Function: RandomDecimal", "decimal(3,2)")], "does not fit"),
    ([col("Function: list, Values: [1, x]", "int")], "'x' does not fit"),
    ([col("Function: RandomString, Max: 5")], "Max is only valid with Function: random"),
    ([col("Function: uuid, NullProbability: 2")], "NullProbability"),
    ([col("Function: uuid, Nullable: true")], "unknown key"),
    ([col("Function: sequence, Parameters: [{key: begin, value: 1}]", "int")], "unknown key"),
    ([col("Function: template, Parameters: [{key: content, value: '{{$NOPE}}'}]")], "unknown template placeholder"),
    ([col("Function: RandomDate, Parameters: [{key: after, value: zz}]", "date")], "defined earlier"),
    ([col("Function: WeightedList, Parameters: [{key: values, value: [a]}, {key: weights, value: [1, 2]}]")],
     "same length"),
])
def test_invalid_config_is_rejected(columns, message):
    with pytest.raises(m.ConfigError, match=re.escape(message)):
        m.parse_config(cfg(*columns), 10)


def test_sequence_overflow_is_rejected():
    with pytest.raises(m.ConfigError, match="do not fit DataType int"):
        m.parse_config(cfg(col("Function: sequence", "int")), 3_000_000_000)


def test_rows_come_from_config_unless_overridden():
    text = "ROWS: 5\n" + cfg(col("Function: uuid"))
    assert m.parse_config(text).rows == 5
    assert m.parse_config(text, 9).rows == 9
    with pytest.raises(m.ConfigError, match="no row count"):
        m.parse_config(cfg(col("Function: uuid")))


def _args(tmp_path, *extra):
    return m.parse_args(["--config", "x", "--output", str(tmp_path / "out"), *extra])


def test_csv_output(spark, tmp_path):
    text = cfg(col("Function: sequence", "int", "id"),
               col("Function: Template, Parameters: [{key: content, value: '{\"a\": \"{{$BROWSER}}\", \"b\": 1}'}]",
                   "json", "j"),
               col("Function: uuid, NullProbability: 1", name="n"),
               col("Function: list, Values: ['']", name="empty"))
    df = m.build_dataframe(spark, m.parse_config(text, 20), 1, 2)
    m.write(df, _args(tmp_path, "--csv-header"))
    files = glob.glob(str(tmp_path / "out" / "*.csv"))
    assert len(files) == 2
    ids = []
    for name in files:
        with open(name, newline="") as handle:
            lines = list(csv.reader(handle, doublequote=False, escapechar="\\"))
        assert lines[0] == ["id", "j", "n", "empty"]
        for row in lines[1:]:
            ids.append(int(row[0]))
            assert json.loads(row[1])["a"] in m.BROWSERS
        raw = Path(name).read_text().splitlines()[1]
        assert raw.endswith(',\\N,""'), raw
    assert sorted(ids) == list(range(1, 21))


@pytest.mark.parametrize("fmt", ["parquet", "json", "orc"])
def test_typed_formats_round_trip(spark, tmp_path, fmt):
    text = (ROOT / "examples/example.config.yaml").read_text()
    df = m.build_dataframe(spark, m.parse_config(text, 30), 1, 2)
    m.write(df, _args(tmp_path, "--format", fmt))
    back = spark.read.schema(df.schema).format(fmt).load(str(tmp_path / "out"))
    assert sorted(map(str, back.collect())) == sorted(map(str, df.collect()))
