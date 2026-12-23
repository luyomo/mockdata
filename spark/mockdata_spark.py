#!/usr/bin/env python3
"""Generate mock table data from a YAML config with PySpark (AWS EMR Serverless).

What it does
    Reads one YAML file that describes the columns of ONE table, generates the
    requested number of rows in parallel, and writes them to a directory
    (normally on S3) as CSV, Parquet, JSON Lines or ORC. It does not connect to
    or load any database.

Inputs
    --config   YAML column definitions (s3://... or a local path)
    --output   Target directory (s3://... or a local path)
    --rows     Total number of rows; defaults to ROWS in the config

Output
    Spark part files under --output, plus an empty _SUCCESS marker. The last
    line on stdout is a one-line JSON summary (status, rows, seed, ...).

Exit codes
    0 success | 2 bad arguments or invalid config (nothing written) |
    1 any runtime failure (missing file, S3 permissions, output exists, ...)

Quick start
    python mockdata_spark.py --config table.yaml --validate-only   # no Spark needed
    spark-submit mockdata_spark.py --config table.yaml --preview 10
    spark-submit mockdata_spark.py --config s3://b/table.yaml \\
        --output s3://b/out/orders/ --rows 100000000 --format parquet

See spark/README.md for the config reference and the EMR Serverless commands.

How generation works
    Every value is a pure function of (seed, column name, row number), computed
    with native Spark expressions. The same seed therefore yields the same data
    whatever the partition count, and retried tasks cannot change values.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional

import yaml

try:
    from pyspark.sql import functions as F
except ImportError:  # --validate-only works on machines without Spark.
    F = None

LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
# Every two-letter string. Looking up pairs is far cheaper than building single letters.
LETTER_PAIRS = [a + b for a in LETTERS for b in LETTERS]
# Longer strings use a loop, which is slower per letter but keeps the generated code small.
MAX_UNROLLED_LETTERS = 300
BROWSERS = ["Chrome", "IE", "Safari"]
ROW = "__mockdata_row_number"  # 1-based row number, dropped before writing
MAX_BIGINT = 2**63 - 1
DEFAULT_ROWS_PER_PARTITION = 1_000_000


class ConfigError(ValueError):
    """The YAML config or the arguments cannot produce valid data."""


# --------------------------------------------------------------------------
# YAML parsing
# --------------------------------------------------------------------------
class _TextLoader(yaml.SafeLoader):
    """Loads every scalar as text, except null.

    PyYAML's default rules would turn unquoted list values such as NO, 12:30 or
    007 into False, 750 and 7. Numbers and dates are converted explicitly below.
    """


_TextLoader.yaml_implicit_resolvers = {
    first_char: [(tag, rx) for tag, rx in resolvers if tag == "tag:yaml.org,2002:null"]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _to_int(value: Any, what: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be an integer, got {value!r}") from None


def _to_date(value: Any, what: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be a YYYY-MM-DD date, got {value!r}") from None


def _to_list(value: Any, what: str) -> List[Optional[str]]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{what} must be a non-empty list")
    if any(isinstance(item, (list, dict)) for item in value):
        raise ConfigError(f"{what} must contain only plain values")
    return value


def _check_keys(mapping: Any, allowed: set, what: str) -> None:
    if not isinstance(mapping, dict):
        raise ConfigError(f"{what} must be a mapping")
    unknown = sorted(str(k) for k in set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"{what}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------
INT_BITS = {"tinyint": 8, "smallint": 16, "mediumint": 32, "int": 32, "integer": 32, "bigint": 64}
INT_SPARK_TYPE = {8: "tinyint", 16: "smallint", 32: "int", 64: "bigint"}
FLOAT_TYPES = {"float": "float", "double": "double"}
STRING_TYPES = {
    "string", "varchar", "char", "text", "tinytext", "mediumtext", "longtext", "json", "enum", "uuid",
}
OTHER_TYPES = {"date": "date", "datetime": "timestamp", "timestamp": "timestamp",
               "bool": "boolean", "boolean": "boolean"}


@dataclass
class DataType:
    family: str  # int | decimal | float | string | date | timestamp | boolean
    spark: str  # Spark SQL type name
    limit: Optional[Decimal] = None  # exclusive magnitude limit (int and decimal)
    scale: int = 0


def parse_type(text: Any) -> DataType:
    match = re.fullmatch(r"\s*([a-z]+)\s*(?:\(([^)]*)\))?\s*(?:unsigned)?\s*", str(text).lower())
    name, args = match.groups() if match else (None, None)
    if name in INT_BITS:
        bits = INT_BITS[name]
        return DataType("int", INT_SPARK_TYPE[bits], Decimal(2 ** (bits - 1)))
    if name in ("decimal", "numeric"):
        parts = re.fullmatch(r"\s*(\d+)\s*(?:,\s*(\d+)\s*)?", args or "18,2")
        precision, scale = (int(parts.group(1)), int(parts.group(2) or 0)) if parts else (0, 0)
        if not (1 <= precision <= 38 and scale <= precision):
            raise ConfigError(f"invalid DataType {text!r}")
        return DataType("decimal", f"decimal({precision},{scale})", Decimal(10) ** (precision - scale), scale)
    if name in FLOAT_TYPES:
        return DataType("float", FLOAT_TYPES[name])
    if name in STRING_TYPES:
        return DataType("string", "string")
    if name in OTHER_TYPES:
        return DataType(OTHER_TYPES[name], OTHER_TYPES[name])
    supported = sorted([*INT_BITS, "decimal(p,s)", *FLOAT_TYPES, *STRING_TYPES, *OTHER_TYPES])
    raise ConfigError(f"unsupported DataType {text!r}; supported: {', '.join(supported)}")


# --------------------------------------------------------------------------
# Random primitives: Spark expressions that depend only on seed + column + row
# --------------------------------------------------------------------------
class Draw:
    """Independent random streams for one column. `tag` names each stream."""

    def __init__(self, seed: int, column: str):
        self.prefix = f"{seed}/{column}"

    def _salt(self, tag: str):
        digest = hashlib.sha256(f"{self.prefix}/{tag}".encode()).digest()
        return F.lit(int.from_bytes(digest[:8], "big", signed=True)).cast("bigint")

    def integer(self, low: int, high: int, tag: str):
        """Uniform bigint in [low, high], both inclusive."""
        span = F.lit(high - low + 1).cast("bigint")
        return F.lit(low).cast("bigint") + F.pmod(F.xxhash64(self._salt(tag), F.col(ROW)), span)

    def fraction(self, tag: str):
        """Uniform double in [0, 1)."""
        return self.integer(0, 2**53 - 1, tag) / F.lit(float(2**53))

    def letters(self, low: int, high: int, tag: str):
        """Random letters; the length is uniform in [low, high]."""
        if high == 0:
            return F.lit("")
        salt = self._salt(tag)
        pairs = F.split(F.lit(",".join(LETTER_PAIRS)), ",")  # folded to a constant array

        def six_letters(i):
            # Three pairs, each from its own 21 bits of one hash.
            bits = F.xxhash64(salt, F.col(ROW), i)
            indexes = [F.pmod(F.shiftrightunsigned(bits, 21 * n).bitwiseAND(F.lit(2**21 - 1)),
                              F.lit(len(LETTER_PAIRS))) for n in range(3)]
            return F.concat(*[F.element_at(pairs, index.cast("int") + F.lit(1)) for index in indexes])

        groups = math.ceil(high / 6)
        if high <= MAX_UNROLLED_LETTERS:
            text = F.concat(*[six_letters(F.lit(i)) for i in range(1, groups + 1)])
        else:
            text = F.concat_ws("", F.transform(F.sequence(F.lit(1), F.lit(groups)), six_letters))
        return text.substr(F.lit(1), self.integer(low, high, tag + "/length").cast("int"))

    def uuid4(self, tag: str):
        digest = F.md5(F.concat_ws("/", self._salt(tag), F.col(ROW)))
        variant = F.translate(F.substring(digest, 17, 1), "0123456789abcdef", "89ab" * 4)
        return F.concat(
            F.substring(digest, 1, 8), F.lit("-"), F.substring(digest, 9, 4), F.lit("-4"),
            F.substring(digest, 14, 3), F.lit("-"), variant, F.substring(digest, 18, 3), F.lit("-"),
            F.substring(digest, 21, 12),
        )

    def pick(self, values: List[Optional[str]], tag: str):
        options = F.array(*[F.lit(v).cast("string") for v in values])
        return F.element_at(options, self.integer(1, len(values), tag).cast("int"))

    def weighted(self, options: List[Any], weights: List[float], tag: str):
        """Picks one of the Spark expressions in `options` by relative weight."""
        chosen = [(o, w) for o, w in zip(options, weights) if w > 0]
        point = self.fraction(tag) * F.lit(math.fsum(weights))
        # The heaviest option is the fallback, so float rounding cannot select nothing.
        fallback = max(range(len(chosen)), key=lambda i: chosen[i][1])
        result, cumulative = None, 0.0
        for option, weight in chosen:
            cumulative += weight
            condition = point < F.lit(cumulative)
            result = F.when(condition, option) if result is None else result.when(condition, option)
        return result.otherwise(chosen[fallback][0])


# --------------------------------------------------------------------------
# Generators: each parse_* validates its settings and returns a Generator
# --------------------------------------------------------------------------
@dataclass
class Generator:
    kind: str  # int | decimal | date | string | literal
    build: Callable[[Draw, Dict[str, Any]], Any]  # (draw, earlier columns) -> Spark Column
    low: int = 0  # value range when kind == "int"
    high: int = 0
    literals: Optional[List[Optional[str]]] = None  # when kind == "literal"


@dataclass
class Settings:
    """What the user wrote for one column."""

    values: Any
    minimum: Any
    maximum: Any
    params: Dict[str, Any]
    first_row: int
    last_row: int
    dates_so_far: List[str]  # earlier RandomDate columns


def _bounds(low: Any, high: Any, what: str, low_limit: int = -MAX_BIGINT) -> tuple:
    if low is None or high is None:
        raise ConfigError(f"{what} requires both min and max")
    low, high = _to_int(low, f"{what} min"), _to_int(high, f"{what} max")
    if low > high:
        raise ConfigError(f"{what} min ({low}) is greater than max ({high})")
    if low < low_limit or high - low >= MAX_BIGINT or high > MAX_BIGINT:
        raise ConfigError(f"{what} range {low}..{high} is out of bounds")
    return low, high


def parse_sequence(s: Settings) -> Generator:
    start = _to_int(s.params.get("start", 1), "start")
    return Generator("int", lambda d, _: F.col(ROW) + F.lit(start - 1).cast("bigint"),
                     low=start + s.first_row - 1, high=start + s.last_row - 1)


def parse_random(s: Settings) -> Generator:
    low, high = _bounds("0" if s.minimum is None else s.minimum, s.maximum, "random (Min/Max)")
    return Generator("int", lambda d, _: d.integer(low, high, "value"), low, high)


def parse_list(s: Settings) -> Generator:
    values = _to_list(s.values, "Values")
    return Generator("literal", lambda d, _: d.pick(values, "value"), literals=values)


def _weights(s: Settings, count: int) -> List[float]:
    raw = _to_list(s.params.get("weights"), "weights")
    try:
        weights = [float(w) for w in raw]
    except (TypeError, ValueError):
        raise ConfigError(f"weights must be numbers, got {raw}") from None
    if len(weights) != count:
        raise ConfigError(f"values and weights must have the same length ({count} != {len(weights)})")
    if any(w < 0 or not math.isfinite(w) for w in weights) or sum(weights) <= 0:
        raise ConfigError("weights must be >= 0 with a sum greater than 0")
    return weights


def parse_weighted_list(s: Settings) -> Generator:
    values = _to_list(s.params.get("values"), "values")
    weights = _weights(s, len(values))
    return Generator("literal", literals=values, build=lambda d, _: d.weighted(
        [F.lit(v).cast("string") for v in values], weights, "value"))


def parse_weighted_int_range(s: Settings) -> Generator:
    ranges = []
    for text in _to_list(s.params.get("values"), "values"):
        match = re.fullmatch(r"\s*(-?\d+)\s*-\s*(-?\d+)\s*", str(text))
        if not match:
            raise ConfigError(f"invalid range {text!r}; expected \"min-max\", for example \"1-10\"")
        ranges.append(_bounds(*match.groups(), f"range {text!r}"))
    weights = _weights(s, len(ranges))
    return Generator(
        "int", low=min(r[0] for r in ranges), high=max(r[1] for r in ranges),
        build=lambda d, _: d.weighted([d.integer(lo, hi, "value") for lo, hi in ranges], weights, "range"))


def parse_random_date(s: Settings) -> Generator:
    after = s.params.get("after")
    if after:
        low, high = _bounds(s.params.get("minDays", "0"), s.params.get("maxDays", "7"), "minDays/maxDays")
        if after not in s.dates_so_far:
            raise ConfigError(f"after: {after!r} must be a RandomDate column defined earlier in COLUMNS")
        return Generator("date", lambda d, cols: F.date_add(
            cols[after].cast("date"), d.integer(low, high, "value").cast("int")))
    first, last = _to_date(s.params.get("min"), "min"), _to_date(s.params.get("max"), "max")
    if first > last:
        raise ConfigError(f"min ({first}) is later than max ({last})")
    return Generator("date", lambda d, _: F.date_add(
        F.lit(first.isoformat()).cast("date"), d.integer(0, (last - first).days, "value").cast("int")))


def parse_random_string(s: Settings) -> Generator:
    low, high = _bounds(s.params.get("min"), s.params.get("max"), "string length", low_limit=0)
    return Generator("string", lambda d, _: d.letters(low, high, "value"))


def parse_unique_random_string(s: Settings) -> Generator:
    low, high = _bounds(s.params.get("min"), s.params.get("max"), "string length", low_limit=0)
    return Generator("string", lambda d, _: F.concat(d.letters(low, high, "value"), F.col(ROW).cast("string")))


# Functions without settings. Usable as a column Function and as {{$NAME}} in a template.
def _random_decimal(d: Draw, tag: str):
    return F.format_string("%d.%02d", d.integer(0, 99, tag + "/int"), d.integer(0, 99, tag + "/frac"))


SIMPLE = {
    "UUID": ("string", lambda d, tag: d.uuid4(tag)),
    "BROWSER": ("string", lambda d, tag: d.pick(BROWSERS, tag)),
    "IPADDR": ("string", lambda d, tag: F.concat_ws(
        ".", d.integer(1, 254, tag + "/0"), *[d.integer(0, 255, f"{tag}/{i}") for i in (1, 2, 3)])),
    "RandomInt": ("int", lambda d, tag: d.integer(0, 99, tag)),
    "RandomDecimal": ("decimal", _random_decimal),
    "RandomHex": ("string", lambda d, tag: F.lower(F.hex(d.letters(10, 10, tag)))),
}


def parse_template(s: Settings) -> Generator:
    content = s.params.get("content")
    if not isinstance(content, str):
        raise ConfigError("template requires a content parameter")
    # Odd elements are placeholder names: "a{{$X}}b" -> ["a", "$X", "b"]
    parts = re.split(r"\{\{\s*(.*?)\s*\}\}", content)
    names = set(parts[1::2])
    allowed = {f"${name}" for name in SIMPLE} | {".GenerateData"}
    if names - allowed:
        raise ConfigError(f"unknown template placeholder(s) {sorted(names - allowed)}; allowed: {sorted(allowed)}")
    if ".GenerateData" in names:
        low, high = _bounds(s.params.get("min", "0"), s.params.get("max"), "template")
        fmt = s.params.get("format", "%d")
        if not re.fullmatch(r"[^%]*%(0?[1-9]\d*)?d[^%]*", str(fmt)):
            raise ConfigError(f"format must contain exactly one integer verb such as %d or %08d, got {fmt!r}")

    def build(d: Draw, _):
        def render(name):
            if name == ".GenerateData":
                return F.format_string(fmt, d.integer(low, high, name))
            return SIMPLE[name[1:]][1](d, name).cast("string")

        return F.concat(*[render(p) if i % 2 else F.lit(p) for i, p in enumerate(parts)])

    return Generator("string", build)


# lower-case Function name -> (parser, allowed Parameters keys)
FUNCTIONS: Dict[str, tuple] = {
    "sequence": (parse_sequence, {"start"}),
    "random": (parse_random, set()),
    "list": (parse_list, set()),
    "weightedlist": (parse_weighted_list, {"values", "weights"}),
    "weightedintrange": (parse_weighted_int_range, {"values", "weights"}),
    "randomdate": (parse_random_date, {"min", "max", "after", "minDays", "maxDays"}),
    "randomstring": (parse_random_string, {"min", "max"}),
    "uniquerandomstring": (parse_unique_random_string, {"min", "max"}),
    "template": (parse_template, {"name", "content", "min", "max", "format"}),
}


def _simple_parser(name: str) -> Callable[[Settings], Generator]:
    kind, build = SIMPLE[name]
    return lambda s: Generator(kind, lambda d, _: build(d, "value"), low=0, high=99)


FUNCTIONS.update({name.lower(): (_simple_parser(name), set()) for name in SIMPLE})
FUNCTION_NAMES = ["sequence", "random", "list", "WeightedList", "WeightedIntRange", "RandomDate",
                  "RandomString", "UniqueRandomString", "template", *SIMPLE]


# --------------------------------------------------------------------------
# Config -> validated table definition
# --------------------------------------------------------------------------
@dataclass
class ColumnSpec:
    name: str
    type: DataType
    null_probability: float
    generator: Generator


@dataclass
class TableSpec:
    rows: int
    row_offset: int
    columns: List[ColumnSpec]


def _check_literal(value: str, dtype: DataType) -> None:
    try:
        if dtype.family == "int":
            ok = abs(int(value)) < dtype.limit
        elif dtype.family == "decimal":
            ok = abs(round(Decimal(value), dtype.scale)) < dtype.limit
        elif dtype.family == "float":
            ok = math.isfinite(float(value))
        elif dtype.family == "date":
            ok = bool(_to_date(value, "value"))
        elif dtype.family == "timestamp":
            ok = bool(datetime.fromisoformat(value))
        elif dtype.family == "boolean":
            ok = value.lower() in ("true", "false")
        else:
            ok = True
    except (ValueError, InvalidOperation):
        ok = False
    if not ok:
        raise ConfigError(f"value {value!r} does not fit DataType {dtype.spark}")


def _check_type(generator: Generator, dtype: DataType) -> None:
    """Rejects combinations that Spark would turn into NULLs or cast errors."""
    if generator.kind == "literal":
        for value in generator.literals:
            if value is not None:
                _check_literal(value, dtype)
        return
    accepted = {
        "int": {"int", "decimal", "float", "string"},
        "decimal": {"decimal", "float", "string"},
        "date": {"date", "timestamp", "string"},
        "string": {"string"},
    }[generator.kind]
    if dtype.family not in accepted:
        raise ConfigError(f"this Function produces {generator.kind} values, which do not fit DataType {dtype.spark}")
    if generator.kind == "int":
        limit = dtype.limit or Decimal(2**63)
        if max(abs(generator.low), abs(generator.high)) >= limit:
            raise ConfigError(f"values {generator.low}..{generator.high} do not fit DataType {dtype.spark}")
    if generator.kind == "decimal":
        _check_literal("99.99", dtype)


def _parse_column(raw: Any, first_row: int, last_row: int, earlier_dates: List[str]) -> ColumnSpec:
    _check_keys(raw, {"IDX", "Name", "DataType", "Function", "Values", "Min", "Max", "NullProbability",
                      "Parameters"}, "column")
    if raw.get("DataType") is None:
        raise ConfigError("DataType is required")
    dtype = parse_type(raw["DataType"])

    function = str(raw.get("Function")).lower()
    if function not in FUNCTIONS:
        raise ConfigError(f"unknown Function {raw.get('Function')!r}; supported: {', '.join(FUNCTION_NAMES)}")
    parser, allowed_params = FUNCTIONS[function]
    # Values and Min/Max are column-level keys used by exactly one function each.
    for key, owner in (("Values", "list"), ("Min", "random"), ("Max", "random")):
        if key in raw and function != owner:
            raise ConfigError(f"{key} is only valid with Function: {owner}; use Parameters instead")

    params = {}
    entries = raw.get("Parameters") or []
    if not isinstance(entries, list):
        raise ConfigError("Parameters must be a list of {key, value} entries")
    for entry in entries:
        _check_keys(entry, {"key", "value"}, "Parameters entry")
        params[entry.get("key")] = entry.get("value")
    _check_keys(params, allowed_params, f"Parameters of {raw['Function']}")

    try:
        null_probability = float(raw.get("NullProbability") or 0)
    except (TypeError, ValueError):
        null_probability = -1
    if not 0 <= null_probability <= 1:
        raise ConfigError(f"NullProbability must be between 0 and 1, got {raw['NullProbability']!r}")

    generator = parser(Settings(raw.get("Values"), raw.get("Min"), raw.get("Max"), params,
                                first_row, last_row, earlier_dates))
    _check_type(generator, dtype)
    return ColumnSpec(raw["Name"], dtype, null_probability, generator)


def parse_config(text: str, rows: Optional[int] = None, row_offset: int = 0) -> TableSpec:
    """Validates the whole config. Raises ConfigError naming the bad column."""
    try:
        config = yaml.load(text, Loader=_TextLoader)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML: {exc}") from None
    _check_keys(config, {"ROWS", "COLUMNS"}, "config")
    if rows is None:
        if config.get("ROWS") is None:
            raise ConfigError("no row count: set ROWS in the config or pass --rows")
        rows = _to_int(config["ROWS"], "ROWS")
    if rows < 1 or row_offset < 0 or row_offset + rows >= MAX_BIGINT:
        raise ConfigError("rows must be >= 1 and row-offset >= 0")
    if not isinstance(config.get("COLUMNS"), list) or not config["COLUMNS"]:
        raise ConfigError("COLUMNS must be a non-empty list")

    columns: List[ColumnSpec] = []
    seen, dates = set(), []
    for position, raw in enumerate(config["COLUMNS"], start=1):
        name = raw.get("Name") if isinstance(raw, dict) else None
        label = f"column {position} ({name})"
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{label}: Name is required")
        if name.lower() in seen:
            raise ConfigError(f"{label}: duplicate column name (names are case-insensitive)")
        seen.add(name.lower())
        try:
            column = _parse_column(raw, row_offset + 1, row_offset + rows, dates)
        except ConfigError as exc:
            raise ConfigError(f"{label}: {exc}") from None
        columns.append(column)
        if column.generator.kind == "date":
            dates.append(name)
    return TableSpec(rows, row_offset, columns)


# --------------------------------------------------------------------------
# Spark job
# --------------------------------------------------------------------------
def build_dataframe(spark, table: TableSpec, seed: int, partitions: Optional[int] = None):
    """Returns the lazy DataFrame with exactly the configured columns, in order."""
    partitions = partitions or math.ceil(table.rows / DEFAULT_ROWS_PER_PARTITION)
    first = table.row_offset + 1
    rows = spark.range(first, first + table.rows, 1, partitions).withColumnRenamed("id", ROW)
    built: Dict[str, Any] = {}
    for column in table.columns:
        draw = Draw(seed, column.name)
        value = column.generator.build(draw, built).cast(column.type.spark)
        if column.null_probability > 0:
            value = F.when(draw.fraction("null") >= F.lit(column.null_probability), value)
        built[column.name] = value
    return rows.select(*[value.alias(name) for name, value in built.items()])


def write(df, args) -> None:
    writer = df.write.mode(args.mode).format(args.format)
    if args.compression:
        writer = writer.option("compression", args.compression)
    if args.format == "csv":
        writer = writer.options(header=args.csv_header, sep=args.csv_delimiter, nullValue=args.csv_null,
                                quote='"', escape="\\", timestampFormat="yyyy-MM-dd HH:mm:ss")
    elif args.format == "json":
        writer = writer.options(ignoreNullFields=False, timestampFormat="yyyy-MM-dd HH:mm:ss")
    writer.save(args.output)


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate mock table data from a YAML config with Spark (AWS EMR Serverless).",
        epilog="Config reference and EMR Serverless commands: spark/README.md", allow_abbrev=False)
    parser.add_argument("--config", required=True, help="YAML column definitions: s3://... or a local path")
    parser.add_argument("--output", help="target directory, s3://... or local; required unless "
                                         "--preview or --validate-only is used")
    parser.add_argument("--rows", type=_positive, help="TOTAL number of rows (default: ROWS in the config)")
    parser.add_argument("--row-offset", type=int, default=0,
                        help="number of rows generated by earlier runs; row numbers, and so sequence values, "
                             "continue after it (default: 0)")
    parser.add_argument("--format", choices=["csv", "parquet", "json", "orc"], default="csv",
                        help="output format; json means one object per line (default: csv)")
    parser.add_argument("--mode", choices=["error", "overwrite", "append"], default="error",
                        help="if --output already exists: fail, replace everything in it, or add files "
                             "(default: error)")
    parser.add_argument("--partitions", type=_positive,
                        help="parallel tasks = maximum number of output files (default: one per "
                             f"{DEFAULT_ROWS_PER_PARTITION:,} rows)")
    parser.add_argument("--seed", type=int, help="integer that makes the data reproducible (default: random; "
                                                 "the seed used is printed in the summary)")
    parser.add_argument("--compression", help="codec, e.g. gzip, snappy, zstd, none (default: Spark's default "
                                              "for the format)")
    parser.add_argument("--csv-header", action="store_true", help="write a header line in every CSV file")
    parser.add_argument("--csv-delimiter", default=",", help="CSV field separator (default: ,)")
    parser.add_argument("--csv-null", default="\\N", help="CSV text that represents NULL (default: \\N)")
    parser.add_argument("--preview", type=_positive, metavar="N",
                        help="print the first N rows and exit without writing")
    parser.add_argument("--validate-only", action="store_true",
                        help="check the config and exit; needs no Spark if --config is a local path")
    args = parser.parse_args(argv)
    if not (args.output or args.preview or args.validate_only):
        parser.error("--output is required unless --preview or --validate-only is used")
    return args


def _spark_session():
    if F is None:
        raise ConfigError("pyspark is not installed; without it only --validate-only with a local --config works")
    from pyspark.sql import SparkSession

    # Whole-stage codegen would put all columns into one Java method. Beyond 8,000 bytes
    # the JVM never compiles it, which makes long strings and wide tables several times
    # slower. Without it Spark generates many small methods instead.
    return (SparkSession.builder.appName("mockdata")
            .config("spark.sql.session.timeZone", "UTC")
            .config("spark.sql.codegen.wholeStage", "false").getOrCreate())


def run(args: argparse.Namespace) -> Dict[str, Any]:
    spark = None
    try:
        if os.path.isfile(args.config):
            with open(args.config, encoding="utf-8") as handle:
                text = handle.read()
        elif "://" not in args.config:
            raise ConfigError(f"config file not found: {args.config}")
        else:
            spark = _spark_session()
            text = spark.read.text(args.config, wholetext=True).first()[0]

        table = parse_config(text, args.rows, args.row_offset)
        summary = {"status": "ok", "rows": table.rows, "row_offset": table.row_offset,
                   "columns": [c.name for c in table.columns]}
        if args.validate_only:
            return {**summary, "action": "validated"}

        spark = spark or _spark_session()
        seed = secrets.randbits(32) if args.seed is None else args.seed
        summary["seed"] = seed
        df = build_dataframe(spark, table, seed, args.partitions)
        df.printSchema()
        if args.preview:
            df.show(args.preview, truncate=False)
            return {**summary, "action": "previewed"}
        write(df, args)
        return {**summary, "action": "written", "output": args.output, "format": args.format}
    finally:
        if spark is not None:
            spark.stop()


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        summary = run(args)
    except ConfigError as exc:
        print(f"mockdata: error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    exit_code = main()
    if exit_code:
        sys.exit(exit_code)
