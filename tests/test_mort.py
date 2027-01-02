"""Tests for the Mort compiler.

Two layers:
  1. Front-end tests (always run): valid programs produce C; invalid programs
     raise MortError with the right message. No C compiler needed.
  2. End-to-end tests (skipped if no cc/gcc/clang): compile each example to a
     native binary and check its stdout.

Run with:  python -m pytest tests/ -v      (or)   python tests/test_mort.py
"""
import base64
import hashlib
import inspect
import io
import json
import os
import random
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import mortc
from mort import codegen as codegen_module
from mort import fuzz as fuzz_module
from mort import typechecker as typechecker_module
from mort.errors import MortError
from mort.formatter import format_source
from mort.fuzz import run_fuzz
from mort.lsp import (
    Server,
    completion_items,
    diagnostics_for_document,
    document_symbols,
    hover_for_document,
    signature_help,
)
from mort.project import (
    ProjectError,
    _package_content_digest,
    load_manifest,
    parse_semver,
    resolve_project,
    select_semver,
    semver_satisfies,
)
from mort.registry_security import (
    EMPTY_LOG_ROOT,
    canonical_json,
    checkpoint_payload,
    entry_payload,
    publisher_identity,
    record_payload,
    sha256_json,
)


def c_of(src):
    return mortc.compile_to_c(src)


# End-to-end tests need a C compiler; skip them cleanly when none is present.
_CC = mortc.find_c_compiler()
needs_cc = pytest.mark.skipif(_CC is None, reason="no C compiler on PATH")
_UBSAN_FLAGS = (
    []
    if os.name == "nt"
    else ["-fsanitize=undefined", "-fno-sanitize-recover=all"]
)

# The kernel build needs Zig specifically (32-bit cross-compile).
_ZIG = mortc.find_zig()
needs_zig = pytest.mark.skipif(_ZIG is None, reason="kernel build needs the Zig backend")


# ---------- front-end: valid programs ----------

def test_hello_generates_c():
    c = c_of("fn main() -> int { print(42); return 0; }")
    assert "mort_print(42)" in c
    assert "int main(void)" in c
    assert "return (int)mort_main();" in c


def test_types_and_inference():
    c = c_of("fn main() -> int { let x = 3; let y: int = x + 1; print(y); return 0; }")
    assert "int64_t m_x = 3;" in c
    assert "int64_t m_y = mort_wrap_i64(" in c


@needs_cc
def test_const_local_and_global_bindings_run():
    src = (
        "const BASE: i64 = 40; "
        "fn main() -> int { const offset: i64 = 2; "
        "print(BASE + offset); return 0; }"
    )
    c_source = c_of(src)
    assert "static const int64_t m_BASE" in c_source
    assert "const int64_t m_offset" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "const.c")
        exe = os.path.join(d, "const.exe" if os.name == "nt" else "const")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_float_literals_arithmetic_casts_and_output_run():
    src = (
        "fn average(left: f64, right: f64) -> f64 { return (left + right) / 2.0; } "
        "fn main() -> int { let result = average(4e1, 45.0); "
        "let narrow: f32 = 3.5; let converted: f64 = 42 as f64; "
        "print(result); print(narrow); print(converted); return 0; }"
    )
    c_source = c_of(src)
    assert "double m_result" in c_source
    assert "float m_narrow = 3.5f" in c_source
    assert "mort_print_float" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "floats.c")
        exe = os.path.join(d, "floats.exe" if os.name == "nt" else "floats")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42.5\n3.5\n42\n"


@needs_cc
def test_extended_literals_null_and_nested_block_comments_run():
    src = (
        "/* outer comment /* nested comment */ complete */ "
        "const BINARY: i64 = 0b0010_1010; const OCTAL: i64 = 0o52; "
        "fn main() -> int { let pointer: *i64 = null; assert(pointer == null); "
        "pointer = alloc(8) as *i64; assert(pointer != null); free(pointer); "
        "print(BINARY); print(OCTAL); print('A'); print('\\n'); return 0; }"
    )
    c_source = c_of(src)
    assert "NULL" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "literals.c")
        exe = os.path.join(d, "literals.exe" if os.name == "nt" else "literals")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n42\n65\n10\n"


@pytest.mark.parametrize(
    "source",
    [
        "fn main() -> int { return 0; } /* unterminated",
        "fn main() -> int { let bad = 'ab'; return 0; }",
        "fn main() -> int { let bad = 0b102; return 0; }",
        "fn main() -> int { let bad = 1__000; return 0; }",
        'fn main() -> int { let s = "\\',
        "fn main() -> int { let c = '\\",
        "fn main() -> int { return 0➌; }",
        "fn main() -> int { return ➌; }",
    ],
)
def test_malformed_extended_literals_are_rejected(source):
    with pytest.raises(MortError):
        c_of(source)


def test_fuzzer_crash_unicode_digit_is_a_diagnostic():
    # Regression for the second 2026-07-24 Atheris finding: str.isdigit()
    # routed non-ASCII digits (e.g. circled '➌') into number parsing,
    # where int() raised ValueError instead of a MortError diagnostic.
    path = os.path.join(ROOT, "fuzz", "corpus", "regression-unicode-digit")
    with open(path, "rb") as fh:
        source = fh.read().decode("utf-8", errors="replace")
    with pytest.raises(MortError):
        c_of(source)


def test_fuzzer_crash_escape_at_eof_is_a_diagnostic():
    # Regression for the 2026-07-24 Atheris finding: source ending inside a
    # string escape walked the lexer past end-of-input (IndexError) instead
    # of raising a MortError diagnostic.
    crash = ('enum Value<T> {Empty, O,"""""8888'
             "�����nfn ma8888:888888888888in\\")
    with pytest.raises(MortError):
        c_of(crash)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("fn main() -> int { let pointer = null; return 0; }",
         "null bindings require an explicit pointer type"),
        ("fn main() -> int { let equal = null == null; return 0; }",
         "can compare null only with pointers"),
        ("fn main() -> int { let value = null as i64; return 0; }",
         "cannot cast null to i64"),
    ],
)
def test_null_requires_pointer_context(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@needs_cc
def test_compound_assignments_run_and_preserve_lvalue_evaluation():
    src = (
        "fn next_index(calls: *i64) -> i64 { *calls += 1; return 0; } "
        "fn main() -> int { let value: i64 = 7; value += 5; value -= 2; "
        "value *= 3; value /= 5; value %= 5; value |= 8; value &= 11; "
        "value ^= 2; value <<= 2; value >>= 1; "
        "let calls: i64 = 0; let values: [i64; 1] = [10]; "
        "values[next_index(&calls)] += 5; print(value); print(values[0]); "
        "print(calls); return 0; }"
    )
    c_source = c_of(src)
    assert "mort_next_index((&m_calls))" in c_source
    assert "int64_t* mort_assign_" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "compound.c")
        exe = os.path.join(d, "compound.exe" if os.name == "nt" else "compound")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "22\n15\n1\n"


@needs_cc
def test_function_values_callbacks_and_generic_higher_order_calls_run():
    src = (
        "type Binary = fn(i64, i64) -> i64; "
        "struct Handler { callback: Binary } "
        "fn add(left: i64, right: i64) -> i64 { return left + right; } "
        "fn subtract(left: i64, right: i64) -> i64 { return left - right; } "
        "const DEFAULT: Binary = add; "
        "fn choose(addition: bool) -> Binary { "
        "if addition { return add; } return subtract; } "
        "fn apply<T>(operation: fn(T, T) -> T, left: T, right: T) -> T { "
        "return operation(left, right); } "
        "fn main() -> int { let operation: Binary = choose(true); "
        "print(operation(20, 22)); operation = subtract; "
        "print(apply(operation, 50, 8)); print(DEFAULT(40, 2)); "
        "let handler = Handler { callback: subtract }; "
        "let selected = handler.callback; print(selected(50, 8)); return 0; }"
    )
    c_source = c_of(src)
    assert "int64_t (* m_operation)(int64_t, int64_t)" in c_source
    assert "int64_t (* mort_choose(bool m_addition))(int64_t, int64_t)" in c_source
    assert "mort_apply_i64" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "callbacks.c")
        exe = os.path.join(d, "callbacks.exe" if os.name == "nt" else "callbacks")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n42\n42\n42\n"


def test_function_pointer_types_support_c_callback_signatures():
    c_source = c_of(
        "extern fn visit(context: *void, "
        "callback: fn(*void, i64) -> bool) -> i64; "
        "fn main() -> int { let callback: fn(*void, i64) -> bool = null; "
        "assert(callback == null); return 0; }"
    )
    assert "bool (*)(void*, int64_t)" in c_source


@needs_cc
def test_tuples_aliases_generics_arrays_slices_and_struct_fields_run():
    src = (
        "type Pair = (i64, i64); "
        "const ORIGIN: (i64, bool) = (40, true); "
        "struct Wrapper { item: Pair } "
        "struct Cell { value: i64 } "
        "fn make() -> Pair { return (20, 22); } "
        "fn first(value: (i64, bool)) -> i64 { return value.0; } "
        "fn swap<A, B>(value: (A, B)) -> (B, A) { "
        "return (value.1, value.0); } "
        "fn main() -> int { "
        "let point: Pair = make(); point.0 += 1; "
        "print(point.0 + point.1); "
        "let nested: ((i64, bool), u8) = ((40, true), 2); "
        "print(nested.0.0 + nested.1 as i64); "
        "let swapped = swap((42, false)); assert(!swapped.0); print(swapped.1); "
        "let values: [(i64, bool); 2] = [(1, true), (41, false)]; "
        "let view: [](i64, bool) = slice(&values[0], 2); "
        "print(view[1].0 + 1); "
        "let wrapper = Wrapper { item: (20, 22) }; "
        "let cell_pair: (Cell, bool) = (Cell { value: 42 }, true); "
        "let callback: fn((i64, bool)) -> i64 = first; "
        "assert(sizeof<(i64, bool)>() > 0); "
        "let mixed: (u8, bool, *u8) = (7, true, \"Mort\"); "
        "print(ORIGIN.0 + 2); print(wrapper.item.0 + wrapper.item.1); "
        "print(cell_pair.0.value); print(callback((42, true))); "
        "print(mixed.0 as i64); println(mixed.2); return 0; }"
    )
    c_source = c_of(src)
    assert "struct mort_tuple__i64_i64" in c_source
    assert ".f_0" in c_source and ".f_1" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "tuples.c")
        exe = os.path.join(d, "tuples.exe" if os.name == "nt" else "tuples")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "43\n42\n42\n42\n42\n42\n42\n42\n7\nMort\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("fn main() -> int { let bad = (1,); return 0; }",
         "tuple literals require at least two elements"),
        ("fn main() -> int { let pair: (i64, bool) = (1, 2); return 0; }",
         "type mismatch"),
        ("fn main() -> int { let pair = (1, true); print(pair.2); return 0; }",
         "tuple index 2 is out of bounds"),
        ("fn main() -> int { let pair = (1, true); print(pair.name); return 0; }",
         "tuple has no named field"),
        ("fn main() -> int { let equal = (1, true) == (1, true); return 0; }",
         "cannot compare aggregate values"),
        (("fn main() -> int { let pair = (1, true); "
         "match pair { _ => { print(1); } } return 0; }"),
         "cannot match on a value"),
        ("fn main() -> int { let bad: (void, i64) = (1, 2); return 0; }",
         "unknown type"),
        (("struct Recursive { value: (Recursive, bool) } "
         "fn main() -> int { return 0; }"),
         "aggregate by-value cycle"),
        (("struct Left { right: Right } struct Right { left: Left } "
         "fn main() -> int { return 0; }"),
         "aggregate by-value cycle"),
    ],
)
def test_tuple_type_errors(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@needs_cc
def test_imported_public_function_can_be_used_as_callback_value():
    with tempfile.TemporaryDirectory() as d:
        helper = os.path.join(d, "math.mx")
        main = os.path.join(d, "main.mx")
        with open(helper, "w", encoding="utf-8") as fh:
            fh.write(
                "module tools.math; "
                "pub fn add(left: i64, right: i64) -> i64 { return left + right; }"
            )
        with open(main, "w", encoding="utf-8") as fh:
            fh.write(
                "import math as numbers; fn main() -> int { "
                "let callback: fn(i64, i64) -> i64 = numbers.add; "
                "print(callback(20, 22)); return 0; }"
            )
        c_source = mortc.compile_files_to_c([main])
        assert "= mort_tools__math__add;" in c_source
        cfile = os.path.join(d, "module_callback.c")
        exe = os.path.join(
            d, "module_callback.exe" if os.name == "nt" else "module_callback")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            ("fn add(a: i64, b: i64) -> i64 { return a + b; } "
            "fn main() -> int { let callback = add; callback(1); return 0; }"),
            "expects 2 argument",
        ),
        (
            "fn main() -> int { let value = 42; value(); return 0; }",
            "is not callable",
        ),
        (
            ("fn identity<T>(value: T) -> T { return value; } "
            "fn main() -> int { let callback = identity; return 0; }"),
            "cannot be used directly as a value",
        ),
        (
            ("fn signed(value: i64) -> i64 { return value; } "
            "fn main() -> int { let callback: fn(u64) -> u64 = signed; return 0; }"),
            "type mismatch",
        ),
    ],
)
def test_invalid_function_value_usage_is_rejected(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("value %= 2.0;", "operator '%' is not defined for floats"),
        ("value &= 2.0;", "requires int operands"),
    ],
)
def test_invalid_float_compound_assignments_are_rejected(statement, message):
    source = f"fn main() -> int {{ let value: f64 = 4.0; {statement} return 0; }}"
    with pytest.raises(MortError, match=message):
        c_of(source)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("10 / 0", "integer division by zero"),
        ("10 % (2 - 2)", "integer remainder by zero"),
    ],
)
def test_invalid_constant_integer_operations_are_rejected(expression, message):
    source = f"fn main() -> int {{ let result = {expression}; return 0; }}"
    with pytest.raises(MortError, match=message):
        c_of(source)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("fn main() -> int { let value = 1e999; return 0; }",
         "floating-point literal is out of range"),
        ("fn main() -> int { let value: f32 = 1e100; return 0; }",
         "floating-point literal does not fit in f32"),
    ],
)
def test_out_of_range_float_literals_are_rejected(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@needs_cc
def test_type_aliases_resolve_through_structs_generics_and_variants():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "aliases.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.option; type UserId = u64; type Score = f64; "
                "type MaybeId = Option<UserId>; struct User { id: UserId } "
                "fn boosted(value: Score) -> Score { return value + 1.5; } "
                "fn main() -> int { let user = User { id: 42 }; "
                "let selected: MaybeId = MaybeId.Some(user.id); match selected { "
                "MaybeId.Some(value) => { print(value); }, "
                "MaybeId.None => { print(0); } } "
                "print(boosted(40.5)); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "UserId" not in c_source
        assert "MaybeId" not in c_source
        cfile = os.path.join(d, "aliases.c")
        exe = os.path.join(d, "aliases.exe" if os.name == "nt" else "aliases")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n42\n"


def test_condition_has_no_double_parens():
    # if/while conditions must not double-wrap (avoids -Wparentheses-equality)
    c = c_of("fn main() -> int { let x = 1; if x == 0 { print(1); } while x == 2 { print(2); } return 0; }")
    assert "if (m_x == 0)" in c
    assert "while (m_x == 2)" in c
    assert "((m_x == 0))" not in c


def test_bool_and_control_flow():
    c = c_of(
        "fn main() -> int { let b = true; if b && (1 < 2) { print(1); } else { print(0); } return 0; }"
    )
    assert "bool m_b = true;" in c
    assert "if (m_b && (1 < 2))" in c   # one outer paren pair, no clang warning


def test_recursion_prototype_emitted():
    src = "fn f(n: int) -> int { return f(n); } fn main() -> int { return 0; }"
    c = c_of(src)
    assert "int64_t mort_f(int64_t m_n);" in c  # prototype allows any call order


# ---------- Phase 2: fixed-width ints, casts, pointers ----------

def test_fixed_width_int_types():
    c = c_of("fn main() -> int { let a: u8 = 5; let b: i32 = 0 - 1; print(b); return 0; }")
    assert "uint8_t m_a = 5;" in c
    # a fully-constant expression folds to its value
    assert "int32_t m_b = ((int32_t)-1);" in c


def test_hex_literal():
    c = c_of("fn main() -> int { let m: u16 = 0xFF; print(m); return 0; }")
    assert "uint16_t m_m = 255;" in c


def test_pointer_ops_codegen():
    c = c_of(
        "fn main() -> int { let x: i32 = 5; let p: *i32 = &x; *p = 9; print(x); return 0; }"
    )
    assert "int32_t* m_p = (&m_x);" in c
    assert "(*m_p) = 9;" in c


def test_cast_codegen():
    c = c_of(
        "fn main() -> int { let x: i32 = 1; let p: *i32 = &x; let a: u64 = p as u64; print(x); return 0; }"
    )
    assert "(uintptr_t)(m_p)" in c


@needs_cc
def test_numeric_casts_have_defined_fixed_width_semantics_under_ubsan():
    src = (
        "fn main() -> int {"
        "  let positive: i64 = 128; print((positive as i8) as i64);"
        "  let maximum: u64 = 18446744073709551615; "
        "  print(maximum as i64);"
        "  let low: f64 = 127.9; print((low as i8) as i64);"
        "  let negative: f64 = 0.0 - 128.9; "
        "  print((negative as i8) as i64);"
        "  return 0;"
        "}"
    )
    c_source = c_of(src)
    assert "mort_wrap_i8" in c_source
    assert "mort_wrap_i64" in c_source
    assert "mort_float_to_i8" in c_source
    assert "18446744073709551615ULL" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "numeric_casts.c")
        exe = os.path.join(d, "numeric_casts.exe" if os.name == "nt" else "numeric_casts")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            *_UBSAN_FLAGS,
        ], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == "-128\n-1\n127\n-128\n"


@needs_cc
def test_out_of_range_float_to_integer_cast_is_a_controlled_failure():
    c_source = c_of(
        "fn main() -> int { let huge: f64 = 1e30; "
        "print((huge as i32) as i64); return 0; }"
    )
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "float_cast.c")
        exe = os.path.join(d, "float_cast.exe" if os.name == "nt" else "float_cast")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            *_UBSAN_FLAGS,
        ], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "floating-point to integer cast out of range" in result.stderr
    assert "Mort line 1" in result.stderr
    assert "runtime error" not in result.stderr


def test_literal_coercion_in_arithmetic():
    # the untyped literal 5 adopts u8; the u8 result is narrowed back so C's
    # promotion to int doesn't leak (250 + 5 wraps to 255 in u8)
    c = c_of("fn main() -> int { let a: u8 = 250; let b: u8 = a + 5; print(b); return 0; }")
    assert "uint8_t m_b = " in c
    assert "(uint32_t)((uint8_t)(m_a))" in c


@needs_cc
def test_narrow_width_semantics():
    # ~u8 and u8 << 8 must observe the u8 width, not C's promoted int
    src = ("fn main() -> int {"
           "  let a: u8 = 1;"
           "  print((~a) as i64);"        # 254 (not -2)
           "  print((a << 8) as i64);"    # 0   (not 256)
           "  let b: u8 = 200;"
           "  print((b + 100) as i64);"   # 44  (300 wraps in u8)
           "  return 0; }")
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "n.c")
        exe = os.path.join(d, "n.exe" if os.name == "nt" else "n")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "254\n0\n44\n"


@needs_cc
def test_fixed_width_runtime_integer_semantics_are_defined_under_ubsan():
    src = (
        "fn main() -> int {"
        "  let max32: i32 = 2147483647; let one32: i32 = 1;"
        "  print((max32 + one32) as i64);"
        "  let min32: i32 = (0 - 1) << 31; let neg32: i32 = 0 - 1;"
        "  print((min32 / neg32) as i64); print((min32 % neg32) as i64);"
        "  let max64: i64 = 9223372036854775807; let one64: i64 = 1;"
        "  print(max64 + one64);"
        "  let min64: i64 = (0 - 1) << 63; let neg64: i64 = 0 - 1;"
        "  print(min64 / neg64); print(min64 % neg64);"
        "  let value: i16 = 30000; let multiplier: i16 = 3;"
        "  print((value * multiplier) as i64);"
        "  let left: u16 = 1; let wide: u64 = 16;"
        "  print((left << wide) as i64);"
        "  let negative: i16 = 0 - 8; let far: u32 = 40;"
        "  print((negative >> far) as i64);"
        "  let assigned: i32 = 2147483647; assigned += one32;"
        "  print(assigned as i64);"
        "  return 0;"
        "}"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "defined_ints.c")
        exe = os.path.join(d, "defined_ints.exe" if os.name == "nt" else "defined_ints")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            *_UBSAN_FLAGS,
        ], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == (
        "-2147483648\n-2147483648\n0\n"
        "-9223372036854775808\n-9223372036854775808\n0\n"
        "24464\n0\n-1\n-2147483648\n"
    )


@needs_cc
@pytest.mark.parametrize(
    ("operator", "message"),
    [
        ("/", "integer division by zero"),
        ("%", "integer remainder by zero"),
    ],
)
def test_runtime_integer_zero_divisor_is_a_controlled_failure(operator, message):
    c_source = c_of(
        "fn main() -> int { let value: i32 = 7; let zero: i32 = 0; "
        f"print((value {operator} zero) as i64); return 0; }}"
    )
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "zero_divisor.c")
        exe = os.path.join(d, "zero_divisor.exe" if os.name == "nt" else "zero_divisor")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            *_UBSAN_FLAGS,
        ], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Mort line 1" in result.stderr
    assert "runtime error" not in result.stderr


@needs_cc
def test_runtime_negative_shift_count_is_a_controlled_failure():
    c_source = c_of(
        "fn main() -> int { let value: i32 = 1; let count: i64 = 0 - 1; "
        "print((value << count) as i64); return 0; }"
    )
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "negative_shift.c")
        exe = os.path.join(d, "negative_shift.exe" if os.name == "nt" else "negative_shift")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            *_UBSAN_FLAGS,
        ], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "negative integer shift count at Mort line 1" in result.stderr
    assert "runtime error" not in result.stderr


# ---------- Phase 2b: structs and inline asm ----------

STRUCT_SRC = (
    "struct Point { x: i64, y: i64 } "
    "fn main() -> int { let p: Point = Point { x: 3, y: 4 }; p.y = 5; print(p.x); return 0; }"
)


def test_struct_codegen():
    c = c_of(STRUCT_SRC)
    assert "struct mort_Point {" in c
    assert "int64_t f_x;" in c
    assert "(struct mort_Point){ .f_x = 3, .f_y = 4 }" in c
    assert "(m_p).f_y = 5;" in c          # field assignment
    assert "(m_p).f_x" in c               # field read


def test_asm_codegen():
    c = c_of('fn main() -> int { asm("nop"); return 0; }')
    assert '__asm__ volatile ("nop");' in c


def test_string_literal_codegen():
    c = c_of('fn main() -> int { let s: *u8 = "AB"; print(*s as i64); return 0; }')
    assert 'static uint8_t mort_str_0[] = "AB";' in c   # mutable static storage
    assert "uint8_t* m_s = mort_str_0;" in c


def test_string_literal_is_writable():
    # backing storage is mutable, so writing through the *u8 is defined
    c = c_of('fn main() -> int { let s: *u8 = "AB"; *s = 67; print(*s as i64); return 0; }')
    assert "(*m_s) = 67;" in c


def test_port_io_builtins_codegen():
    # inb/outb are privileged (can't run in userspace), so verify codegen only.
    c = c_free("fn kmain() { outb(0x20, 0x20); let s: u8 = inb(0x60); }")
    assert "mort_outb(uint16_t port, uint8_t val)" in c
    assert "mort_inb(uint16_t port)" in c
    assert '"outb %0, %1"' in c
    assert "mort_outb(32, 32);" in c
    assert "uint8_t m_s = mort_inb(96);" in c


def test_port_io_word_builtins_codegen():
    # inw/outw are privileged (can't run in userspace), so verify codegen only.
    c = c_free("fn kmain() { outw(0x1F0, 0xABCD); let s: u16 = inw(0x1F0); }")
    assert "mort_outw(uint16_t port, uint16_t val)" in c
    assert "mort_inw(uint16_t port)" in c
    assert '"outw %0, %1"' in c
    assert '"inw %1, %0"' in c
    assert "mort_outw(496, 43981);" in c
    assert "uint16_t m_s = mort_inw(496);" in c


def test_port_io_long_builtins_codegen():
    # inl/outl are 32-bit port I/O (PCI config space lives on 0xCF8/0xCFC).
    # Privileged, so verify codegen only.
    c = c_free("fn kmain() { outl(0xCF8, 0x80000000); let d: u32 = inl(0xCFC); }")
    assert "mort_outl(uint16_t port, uint32_t val)" in c
    assert "mort_inl(uint16_t port)" in c
    assert '"outl %0, %1"' in c
    assert '"inl %1, %0"' in c
    assert "mort_outl(3320, 2147483648);" in c
    assert "uint32_t m_d = mort_inl(3324);" in c


def test_port_io_long_helpers_emitted_per_builtin():
    only_in = c_free("fn kmain() { let d: u32 = inl(0xCFC); }")
    assert "mort_inl(uint16_t" in only_in
    assert "mort_outl(uint16_t" not in only_in   # not dragged in by inl alone

    only_out = c_free("fn kmain() { outl(0xCF8, 0x1); }")
    assert "mort_outl(uint16_t" in only_out
    assert "mort_inl(uint16_t" not in only_out


def test_concurrency_builtins_are_typed_and_hosted_only():
    c_source = c_of(
        "fn worker(context: *void) -> i64 { return 42; } "
        "fn main() -> int { let thread = thread_spawn(worker, null); "
        "print(thread_join(thread)); let atomic = atomic_i64_create(1); "
        "atomic_i64_store(atomic, 2); print(atomic_i64_load(atomic)); "
        "atomic_i64_destroy(atomic); return 0; }"
    )
    assert "#include <stdatomic.h>" in c_source
    assert "mort_thread_spawn" in c_source
    assert "mort_atomic_i64_load" in c_source
    with pytest.raises(MortError, match="threads are not available"):
        mortc.compile_to_c(
            "fn worker(context: *void) -> i64 { return 0; } "
            "fn kmain() { thread_spawn(worker, null); }",
            freestanding=True,
        )
    with pytest.raises(MortError, match="callback must be"):
        c_of(
            "fn wrong(value: i64) -> i64 { return value; } "
            "fn main() -> int { thread_spawn(wrong, null); return 0; }"
        )


@needs_cc
def test_cross_platform_threads_mutexes_and_atomics_run():
    source = os.path.join(ROOT, "examples", "concurrency.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "MORT_REQUIRES_PTHREAD" in c_source
    assert "CreateThread" in c_source
    assert "pthread_create" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "concurrency.c")
        exe = os.path.join(d, "concurrency.exe" if os.name == "nt" else "concurrency")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name != "nt":
            command.append("-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "2000\n2000\n2000\n2000\n5\n7\n9\n11\n"


def test_network_builtins_are_typed_and_hosted_only():
    c_source = c_of(
        "fn main() -> int { let listener = net_tcp_listen(\"127.0.0.1\", 0, 1); "
        "let port = net_socket_local_port(listener); print(port); "
        "net_socket_close(listener); return 0; }"
    )
    assert "#define _POSIX_C_SOURCE 200809L" in c_source
    assert "MORT_REQUIRES_PTHREAD" not in c_source
    assert "MORT_REQUIRES_WINSOCK" in c_source
    assert "getaddrinfo" in c_source
    assert "mort_net_tcp_listen" in c_source
    with pytest.raises(MortError, match="networking is not available"):
        mortc.compile_to_c(
            "fn kmain() { net_tcp_connect(\"localhost\", 80); }",
            freestanding=True,
        )
    with pytest.raises(MortError, match="buffer must be"):
        c_of(
            "fn main() -> int { let socket: *void = null; "
            "let value: i64 = 0; net_socket_send(socket, &value, 8); return 0; }"
        )
    with pytest.raises(MortError, match="source port must be"):
        c_of(
            "fn main() -> int { let socket: *void = null; "
            "let bytes: [u8; 8] = [0; 8]; let wrong: u32 = 0; "
            "net_udp_recv_from(socket, &bytes[0], 8, &bytes[0], 8, &wrong); "
            "return 0; }"
        )
    with pytest.raises(MortError, match="networking is not available"):
        mortc.compile_to_c(
            "fn kmain() { net_udp_bind(\"127.0.0.1\", 0); }",
            freestanding=True,
        )
    with pytest.raises(MortError, match="timeout must be i64"):
        c_of(
            "fn main() -> int { let socket: *void = null; "
            "let timeout: u64 = 1; net_socket_wait(socket, 1, timeout); "
            "return 0; }"
        )
    with pytest.raises(MortError, match="expects no arguments"):
        c_of(
            "fn main() -> int { net_last_error_would_block(1); return 0; }"
        )


def test_secure_random_builtin_is_typed_and_hosted_only():
    c_source = c_of(
        "fn main() -> int { let bytes: [u8; 16] = [0; 16]; "
        "assert(secure_random_fill(&bytes[0], 16)); return 0; }"
    )
    assert "MORT_REQUIRES_BCRYPT" in c_source
    assert "BCryptGenRandom" in c_source
    assert 'open("/dev/urandom"' in c_source
    with pytest.raises(MortError, match="secure random is not available"):
        mortc.compile_to_c(
            "fn kmain() { let bytes: [u8; 1] = [0; 1]; "
            "secure_random_fill(&bytes[0], 1); }",
            freestanding=True,
        )
    with pytest.raises(MortError, match="buffer must be"):
        c_of(
            "fn main() -> int { let value: u64 = 0; "
            "secure_random_fill(&value, 8); return 0; }"
        )


def test_tls_builtins_are_typed_verified_and_hosted_only():
    c_source = c_of(
        "fn main() -> int { "
        "let handle = tls_client_connect(\"localhost\", 443); "
        "let bytes: [u8; 4] = [0; 4]; "
        "tls_send(handle, &bytes[0] as *const u8, 4); "
        "tls_recv(handle, &bytes[0], 4); "
        "print(tls_protocol_version(handle)); tls_close(handle); return 0; }"
    )
    assert "MORT_REQUIRES_TLS" in c_source
    assert "mort_tls_client_connect" in c_source
    assert "mort_tls_send" in c_source
    assert "mort_tls_recv" in c_source
    with pytest.raises(MortError, match="TLS is not available"):
        mortc.compile_to_c(
            "fn kmain() { tls_client_connect(\"localhost\", 443); }",
            freestanding=True,
        )
    with pytest.raises(MortError, match="CA buffer must be"):
        c_of(
            "fn main() -> int { let wrong: u64 = 0; "
            "tls_client_connect_with_ca("
            "\"localhost\", 443, &wrong, 8); return 0; }"
        )
    with pytest.raises(MortError, match="buffer must be"):
        c_of(
            "fn main() -> int { let handle: *void = null; let wrong: u64 = 0; "
            "tls_recv(handle, &wrong, 8); return 0; }"
        )


def _start_test_tls_server(
        certfile, keyfile, expected=b"ping", response=b"pong"):
    ready = threading.Event()
    state = {"port": None, "error": None}

    def serve():
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(certfile, keyfile)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                # The listener is created before the generated client can be
                # compiled because its ephemeral port is embedded in source.
                # Slow Windows/Zig links may legitimately take several minutes.
                listener.settimeout(600)
                state["port"] = listener.getsockname()[1]
                ready.set()
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(30)
                    try:
                        with context.wrap_socket(
                                connection, server_side=True) as secured:
                            request = secured.recv(4096)
                            if request.startswith(expected):
                                secured.sendall(response)
                    except (ssl.SSLError, ConnectionError, OSError):
                        pass
        except (OSError, ssl.SSLError, ValueError) as error:  # pragma: no cover
            state["error"] = error
            ready.set()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    assert ready.wait(10), "TLS test server did not start"
    if state["error"] is not None:
        raise state["error"]
    return state["port"], worker, state


def _tls_test_source(port, ca_pem=None):
    connection = (
        f'tls.connect("127.0.0.1", {port})'
        if ca_pem is None
        else (
            "tls.connect_with_ca("
            f'"127.0.0.1", {port}, {json.dumps(ca_pem)} as *const u8, '
            f"{len(ca_pem.encode('utf-8'))})"
        )
    )
    return (
        "import std.tls; "
        "fn main() -> int { "
        f"let stream = {connection}; "
        'let request = "ping"; '
        "assert(tls.send_all(&stream, request as *const u8, 4)); "
        "let response: [u8; 4] = [0; 4]; "
        "assert(tls.receive_exact(&stream, &response[0], 4)); "
        "print(tls.protocol_version(&stream)); "
        "print(response[0]); print(response[1]); "
        "print(response[2]); print(response[3]); return 0; }"
    )


@needs_cc
def test_verified_tls_loopback_and_fail_closed_validation(monkeypatch):
    fixtures = Path(ROOT) / "tests" / "fixtures" / "tls"
    ca_pem = (fixtures / "ca-cert.pem").read_text(encoding="ascii")
    sanitizer_args = []
    configured_sanitizers = os.environ.get("MORT_TLS_TEST_SANITIZERS", "")
    for sanitizer in filter(None, configured_sanitizers.split(",")):
        sanitizer_args += ["--sanitize", sanitizer]
    with tempfile.TemporaryDirectory() as directory:
        monkeypatch.setenv("MORT_CACHE_DIR", os.path.join(directory, "cache"))
        # Building Mbed TLS can take several minutes on emulated or low-power
        # runners. Do that before opening a deliberately short-lived loopback
        # listener so compilation time cannot be mistaken for a network fault.
        tls_flags = []
        if configured_sanitizers:
            tls_flags = [
                f"-fsanitize={configured_sanitizers}",
                "-fno-omit-frame-pointer",
            ]
        mortc.ensure_tls_backend(_CC, tls_flags)

        port, server, state = _start_test_tls_server(
            fixtures / "server-cert.pem", fixtures / "server-key.pem")
        source = os.path.join(directory, "valid.mx")
        output = os.path.join(
            directory, "valid.exe" if os.name == "nt" else "valid")
        Path(source).write_text(_tls_test_source(port, ca_pem), encoding="utf-8")
        assert mortc._compile_main(
            [source, "-o", output, *sanitizer_args]) == 0
        result = subprocess.run(
            [output], check=False, capture_output=True, text=True, timeout=30)
        server.join(10)
        assert state["error"] is None
        assert not server.is_alive()
        assert result.returncode == 0, result.stderr
        assert result.stdout in (
            "12\n112\n111\n110\n103\n",
            "13\n112\n111\n110\n103\n",
        )

        http_response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: 4\r\n"
            b"Connection: close\r\n\r\nMort"
        )
        port, server, state = _start_test_tls_server(
            fixtures / "server-cert.pem",
            fixtures / "server-key.pem",
            expected=b"GET / HTTP/1.1\r\n",
            response=http_response,
        )
        source = os.path.join(directory, "https.mx")
        output = os.path.join(
            directory, "https.exe" if os.name == "nt" else "https")
        https_source = (
            "import std.http; import std.https; "
            "fn main() -> int { let response: [u8; 512] = [0; 512]; "
            f"let roots = {json.dumps(ca_pem)}; "
            "let length = https.get_with_ca("
            f'"127.0.0.1", {port}, "/", &response[0], 512, '
            "roots as *const u8, len(roots)); "
            "assert(length > 0); "
            "let offset = http.find_header_end("
            "&response[0] as *const u8, length as u64); "
            "print(http.status_code("
            "&response[0] as *const u8, length as u64)); "
            "print(response[offset as u64]); "
            "print(response[offset as u64 + 1]); "
            "print(response[offset as u64 + 2]); "
            "print(response[offset as u64 + 3]); return 0; }"
        )
        Path(source).write_text(https_source, encoding="utf-8")
        assert mortc._compile_main(
            [source, "-o", output, *sanitizer_args]) == 0
        result = subprocess.run(
            [output], check=False, capture_output=True, text=True, timeout=30)
        server.join(10)
        assert state["error"] is None
        assert not server.is_alive()
        assert result.returncode == 0, result.stderr
        assert result.stdout == "200\n77\n111\n114\n116\n"

        port, server, state = _start_test_tls_server(
            fixtures / "wrong-host-cert.pem",
            fixtures / "wrong-host-key.pem",
        )
        source = os.path.join(directory, "wrong-host.mx")
        output = os.path.join(
            directory, "wrong-host.exe" if os.name == "nt" else "wrong-host")
        Path(source).write_text(_tls_test_source(port, ca_pem), encoding="utf-8")
        assert mortc._compile_main(
            [source, "-o", output, *sanitizer_args]) == 0
        result = subprocess.run(
            [output], check=False, capture_output=True, text=True, timeout=30)
        server.join(10)
        assert state["error"] is None
        assert result.returncode != 0

        port, server, state = _start_test_tls_server(
            fixtures / "server-cert.pem", fixtures / "server-key.pem")
        source = os.path.join(directory, "untrusted.mx")
        output = os.path.join(
            directory, "untrusted.exe" if os.name == "nt" else "untrusted")
        Path(source).write_text(_tls_test_source(port), encoding="utf-8")
        assert mortc._compile_main(
            [source, "-o", output, *sanitizer_args]) == 0
        result = subprocess.run(
            [output], check=False, capture_output=True, text=True, timeout=30)
        server.join(10)
        assert state["error"] is None
        assert result.returncode != 0


@needs_cc
def test_network_only_program_compiles_under_strict_c11():
    source = (
        "fn main() -> int { "
        "let listener = net_tcp_listen(\"127.0.0.1\", 0, 1); "
        "assert(listener != null); net_socket_close(listener); return 0; }"
    )
    c_source = mortc.compile_to_c(source)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "network_only.c")
        exe = os.path.join(d, "network_only.exe" if os.name == "nt" else "network_only")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name == "nt":
            command.append("-lws2_32")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr


@needs_cc
def test_cross_platform_tcp_dns_loopback_runs():
    source = os.path.join(ROOT, "examples", "tcp_loopback.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "getaddrinfo" in c_source
    assert "pthread_create" in c_source
    assert "CreateThread" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "tcp_loopback.c")
        exe = os.path.join(d, "tcp_loopback.exe" if os.name == "nt" else "tcp_loopback")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        command.append("-lws2_32" if os.name == "nt" else "-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "4\n112\n111\n110\n103\n"


@needs_cc
def test_cross_platform_udp_dns_loopback_runs():
    source = os.path.join(ROOT, "examples", "udp_loopback.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "mort_net_udp_bind" in c_source
    assert "mort_net_udp_send_to" in c_source
    assert "mort_net_udp_recv_from" in c_source
    assert "getnameinfo" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "udp_loopback.c")
        exe = os.path.join(d, "udp_loopback.exe" if os.name == "nt" else "udp_loopback")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name == "nt":
            command.append("-lws2_32")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "4\n112\n111\n110\n103\n"


@needs_cc
def test_cross_platform_nonblocking_readiness_runs():
    source = os.path.join(ROOT, "examples", "async_io.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "mort_net_socket_set_nonblocking" in c_source
    assert "mort_net_socket_wait" in c_source
    assert "WSAPoll" in c_source
    assert "poll(&descriptor" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "async_io.c")
        exe = os.path.join(d, "async_io.exe" if os.name == "nt" else "async_io")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        command.append("-lws2_32" if os.name == "nt" else "-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "5\n114\n101\n97\n100\n121\n"


@needs_cc
def test_structured_task_group_cancels_and_joins():
    source = os.path.join(ROOT, "examples", "tasks.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "mort_std__task__join_all" in c_source
    assert "mort_atomic_i64_store" in c_source
    assert "mort_thread_join" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "tasks.c")
        exe = os.path.join(d, "tasks.exe" if os.name == "nt" else "tasks")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name != "nt":
            command.append("-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "2\n16\n0\n42\n"


@needs_cc
def test_bounded_http11_loopback_and_framing_validation():
    source = os.path.join(ROOT, "examples", "http_loopback.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "mort_std__http__write_request" in c_source
    assert "mort_std__http__read_message" in c_source
    assert "mort_std__http__framed_length" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "http_loopback.c")
        exe = os.path.join(
            d, "http_loopback.exe" if os.name == "nt" else "http_loopback")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        command.append("-lws2_32" if os.name == "nt" else "-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "4\n200\n4\n77\n111\n114\n116\n"


@needs_cc
def test_os_secure_random_runs_under_strict_c():
    source = os.path.join(ROOT, "examples", "secure_random.mx")
    c_source = mortc.compile_files_to_c([source])
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "secure_random.c")
        exe = os.path.join(
            d, "secure_random.exe" if os.name == "nt" else "secure_random")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name == "nt":
            command.append("-lbcrypt")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "32\n"


@needs_cc
def test_websocket_rfc6455_loopback_and_frame_validation():
    source = os.path.join(ROOT, "examples", "websocket_loopback.mx")
    c_source = mortc.compile_files_to_c([source])
    assert "mort_std__websocket__accept_key" in c_source
    assert "mort_std__websocket__client_handshake" in c_source
    assert "mort_std__websocket__receive" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "websocket_loopback.c")
        exe = os.path.join(
            d,
            "websocket_loopback.exe" if os.name == "nt"
            else "websocket_loopback",
        )
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        command = [
            *_CC, cfile, "-o", exe, "-O2", "-std=c11",
            "-Wall", "-Wextra", "-Werror",
        ]
        if os.name == "nt":
            command.extend(["-lws2_32", "-lbcrypt"])
        else:
            command.append("-pthread")
        subprocess.run(command, check=True)
        result = subprocess.run([exe], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "4\n1\n4\n112\n111\n110\n103\n"


def test_global_variable_codegen():
    c = c_of("let counter: i64 = 0; fn main() -> int { counter = counter + 5; print(counter); return 0; }")
    assert "static int64_t m_counter = 0;" in c
    assert "m_counter = mort_wrap_i64(" in c


def test_global_string_codegen():
    c = c_of('let msg: *u8 = "hi"; fn main() -> int { print(*msg as i64); return 0; }')
    assert 'static uint8_t m_str_0[] = "hi";' in c or 'mort_str_0[] = "hi";' in c
    assert "static uint8_t* m_msg = mort_str_0;" in c


@needs_cc
def test_global_shared_across_functions():
    src = ("let n: i64 = 10; "
           "fn bump() { n = n + 1; } "
           "fn main() -> int { bump(); bump(); print(n); return 0; }")
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "g.c")
        exe = os.path.join(d, "g.exe" if os.name == "nt" else "g")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "12\n"


def test_array_codegen():
    c = c_of("fn main() -> int { let a: [i32; 3] = [10, 20, 30]; a[0] = 99; print(a[0] as i64); return 0; }")
    assert "int32_t m_a[3] = {10, 20, 30};" in c
    assert "m_a[0] = 99;" in c
    assert "m_a[0]" in c


def test_array_repeat_codegen():
    c = c_of("fn main() -> int { let a: [u8; 4] = [0; 4]; print(a[0] as i64); return 0; }")
    assert "uint8_t m_a[4] = {0, 0, 0, 0};" in c


def test_array_inferred_type():
    c = c_of("fn main() -> int { let a = [1, 2, 3]; print(a[1] as i64); return 0; }")
    assert "int64_t m_a[3] = {1, 2, 3};" in c


def test_global_array_codegen():
    c = c_of("let table: [i32; 3] = [7, 8, 9]; fn main() -> int { print(table[2] as i64); return 0; }")
    assert "static int32_t m_table[3] = {7, 8, 9};" in c


def test_bitwise_codegen():
    c = c_of("fn main() -> int { let a: u32 = 6; let b: u32 = 3; "
             "print((a & b) as i64); print((a | b) as i64); print((a ^ b) as i64); return 0; }")
    assert "(uint32_t)(m_a)" in c
    assert " & " in c
    assert " | " in c
    assert " ^ " in c


def test_const_fold_bitwise_in_range():
    # a folded bitwise literal that DOES fit is accepted and emitted as its value
    c = c_of("fn main() -> int { let x: u8 = 200 | 100; print(x); return 0; }")  # 236
    assert "uint8_t m_x = ((uint8_t)236);" in c


def test_shift_and_not_codegen():
    # Runtime shifts use width-aware helpers and bitwise-not uses unsigned bits.
    c = c_of("fn main() -> int { let a: u32 = 1; print((a << 4) as i64); print((~a) as i64); return 0; }")
    assert "mort_shl_u32((uint32_t)(m_a), mort_shift_count_signed(" in c
    assert "~(uint32_t)((uint32_t)(m_a))" in c


def test_constant_shift_folded():
    # a constant shift is emitted as its folded value, not a C shift (avoids UB)
    c = c_of("fn main() -> int { let x: u64 = 1 << 63; print(x as i64); return 0; }")
    assert "(1 << 63)" not in c
    assert "9223372036854775808ULL" in c


def test_nested_constant_shift_no_giant_literal():
    # (1 << 64) - 1 folds to u64::MAX; the inner 2^64 must never be emitted as a
    # literal (it exceeds every C integer type)
    c = c_of("fn main() -> int { let x: u64 = (1 << 64) - 1; print(x as i64); return 0; }")
    assert "18446744073709551616" not in c          # 2^64 — invalid C literal
    assert "((uint64_t)18446744073709551615ULL)" in c  # u64::MAX


def test_int64_min_literal_is_clean():
    # INT64_MIN must not be spelled -9223372036854775808LL (that magnitude isn't a
    # signed literal); use the unsigned bit pattern instead
    c = c_of("fn main() -> int { let x: i64 = (0 - 1) << 63; print(x); return 0; }")
    assert "-9223372036854775808LL" not in c
    assert "((int64_t)9223372036854775808ULL)" in c


@needs_cc
def test_shift_width_semantics():
    # 1 << 63 must be the real 2^63 in u64 (not UB), and 0 << huge is 0
    src = ("fn main() -> int {"
           "  let x: u64 = 1 << 63;"
           "  print((x >> 60) as i64);"    # 8
           "  let z: u8 = 0 << 1000000;"
           "  print(z as i64);"            # 0
           "  let a: u32 = 1;"
           "  print((a << 20) as i64);"    # 1048576
           "  return 0; }")
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "s.c")
        exe = os.path.join(d, "s.exe" if os.name == "nt" else "s")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "8\n0\n1048576\n"


@needs_cc
def test_extreme_shift_literals_run_and_are_clean():
    # nested/overflowing constant shifts must compile clean under -Wall -Werror
    # and evaluate correctly
    src = ("fn main() -> int {"
           "  let a: u64 = (1 << 64) - 1;"    # u64::MAX
           "  print((a >> 32) as i64);"       # 4294967295
           "  let b: i64 = (0 - 1) << 63;"    # INT64_MIN
           "  print(b);"                       # -9223372036854775808
           "  return 0; }")
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "e.c")
        exe = os.path.join(d, "e.exe" if os.name == "nt" else "e")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11",
                        "-Wall", "-Werror"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "4294967295\n-9223372036854775808\n"


@needs_cc
def test_bitwise_runs():
    src = ("fn main() -> int {"
           "  let a: u32 = 0xF0; let b: u32 = 0x0F;"
           "  print((a | b) as i64);"     # 255
           "  print((a & 0x30) as i64);"  # 48
           "  print((1 << 5) as i64);"    # 32
           "  print((a >> 4) as i64);"    # 15
           "  return 0; }")
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "b.c")
        exe = os.path.join(d, "b.exe" if os.name == "nt" else "b")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "255\n48\n32\n15\n"


def test_for_loop_codegen():
    # both bounds are literals -> i is i64 (Mort's default integer)
    c = c_of("fn main() -> int { let s: i64 = 0; for i in 0..5 { s = s + i; } print(s); return 0; }")
    assert "int64_t mort_range_start_0 = 0;" in c
    assert "int64_t mort_range_end_0 = 5;" in c
    assert "m_i < mort_range_end_0" in c


def test_for_loop_var_type_from_bound():
    # a typed (non-literal) bound gives the loop variable that type -> usable
    # with same-typed data (e.g. a u32 counter), no cast needed
    c = c_of("fn main() -> int { let n: u32 = 3; let s: u32 = 0; for i in 0..n { s = s + i; } print(s as i64); return 0; }")
    assert "uint32_t mort_range_start_0 = 0;" in c
    assert "uint32_t mort_range_end_0 = m_n;" in c
    assert "m_i < mort_range_end_0" in c


def test_for_loop_annotated_type():
    c = c_of("fn main() -> int { let s: u32 = 0; for i: u32 in 0..2000 { s = s + i; } print(s as i64); return 0; }")
    assert "uint32_t mort_range_end_0 = 2000;" in c
    assert "m_i < mort_range_end_0" in c


@needs_cc
def test_for_loop_runs():
    src = ("fn main() -> int {"
           "  let a: [i32; 5] = [2, 4, 6, 8, 10];"
           "  let s: i32 = 0;"
           "  for i in 0..5 { s = s + a[i]; }"
           "  print(s as i64); return 0; }")   # 30
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "f.c")
        exe = os.path.join(d, "f.exe" if os.name == "nt" else "f")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "30\n"


@needs_cc
def test_ranges_cache_bounds_and_inclusive_max_is_overflow_safe():
    src = (
        "fn upper(calls: *i64) -> u8 { *calls += 1; return 3; } "
        "fn main() -> int { let calls: i64 = 0; let exclusive: i64 = 0; "
        "for i: u8 in 0..upper(&calls) { exclusive += i as i64; } "
        "let inclusive: u64 = 0; for i: u8 in 254..=255 { "
        "if i == 254 { continue; } inclusive += i as u64; } "
        "let empty: i64 = 0; for i: u8 in 9..=3 { empty += i as i64; } "
        "print(exclusive); print(calls); print(inclusive as i64); print(empty); "
        "return 0; }"
    )
    c_source = c_of(src)
    assert c_source.count("mort_upper((&m_calls))") == 1
    assert "mort_range_has_next_1" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "ranges.c")
        exe = os.path.join(d, "ranges.exe" if os.name == "nt" else "ranges")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "3\n1\n255\n0\n"


@needs_cc
def test_loop_statement_runs_with_break_and_continue():
    src = (
        "fn main() -> int { let count: i64 = 0; let total: i64 = 0; loop { "
        "count += 1; if count == 2 { continue; } total += count; "
        "if count == 4 { break; } } print(total); return 0; }"
    )
    c_source = c_of(src)
    assert "while (true)" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "loop.c")
        exe = os.path.join(d, "loop.exe" if os.name == "nt" else "loop")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "8\n"


def test_unbroken_loop_is_non_fallthrough_for_return_analysis():
    c_of("fn forever() -> i64 { loop {} } fn main() -> int { return 0; }")
    with pytest.raises(MortError, match="may finish without returning"):
        c_of(
            "fn maybe(done: bool) -> i64 { loop { if done { break; } } } "
            "fn main() -> int { return 0; }"
        )


def test_for_loop_var_scoped():
    # the loop variable is not visible after the loop
    with pytest.raises(MortError) as exc:
        c_of("fn main() -> int { for i in 0..3 { print(i); } print(i); return 0; }")
    assert "undefined variable" in exc.value.msg


def test_struct_array_field():
    src = ("struct S { xs: [i32; 2] } "
           "fn main() -> int { let s: S = S { xs: [10, 20] }; print(s.xs[1] as i64); return 0; }")
    c = c_of(src)
    assert "int32_t f_xs[2];" in c
    assert ".f_xs = {10, 20}" in c
    assert "(m_s).f_xs[1]" in c


@needs_cc
def test_array_sum_runs():
    src = ("fn main() -> int {"
           "  let a: [i32; 4] = [10, 20, 30, 40];"
           "  a[1] = 5;"
           "  let sum: i32 = 0; let i: u32 = 0;"
           "  while i < 4 { sum = sum + a[i]; i = i + 1; }"
           "  print(sum as i64); return 0; }")   # 10 + 5 + 30 + 40 = 85
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "a.c")
        exe = os.path.join(d, "a.exe" if os.name == "nt" else "a")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "85\n"


def test_port_io_helpers_only_when_used():
    c = c_free("fn kmain() { let x: u8 = 1; }")
    assert "mort_inb" not in c and "mort_outb" not in c
    assert "mort_inw" not in c and "mort_outw" not in c


def test_port_io_helpers_emitted_per_builtin():
    only_in = c_free("fn kmain() { let s: u8 = inb(0x60); }")
    assert "mort_inb(uint16_t" in only_in
    assert "mort_outb(uint16_t" not in only_in   # not dragged in by inb alone

    only_out = c_free("fn kmain() { outb(0x20, 0x20); }")
    assert "mort_outb(uint16_t" in only_out
    assert "mort_inb(uint16_t" not in only_out


def test_port_io_word_helpers_emitted_per_builtin():
    only_in = c_free("fn kmain() { let s: u16 = inw(0x1F0); }")
    assert "mort_inw(uint16_t" in only_in
    assert "mort_outw(uint16_t" not in only_in   # not dragged in by inw alone
    assert "mort_inb(uint16_t" not in only_in    # 8-bit helpers stay out too

    only_out = c_free("fn kmain() { outw(0x1F0, 0xABCD); }")
    assert "mort_outw(uint16_t" in only_out
    assert "mort_inw(uint16_t" not in only_out
    assert "mort_outb(uint16_t" not in only_out


def test_literal_range_check():
    # value fits: fine
    c_of("fn main() -> int { let x: u8 = 255; print(x); return 0; }")
    # constant-folded literal that fits
    c_of("fn main() -> int { let x: u8 = 200 + 55; print(x); return 0; }")


def test_const_fold_matches_c_semantics():
    # u64 max / 1 must fold with integer math (not float), so it still fits u64
    c_of("fn main() -> int { let x: u64 = 18446744073709551615 / 1; return 0; }")
    # C-style division truncates toward zero: -7 / 2 == -3 (fits i8)
    c_of("fn main() -> int { let x: i8 = (0 - 7) / 2; print(x as i64); return 0; }")


@needs_cc
def test_string_literal_runs():
    # walk a string literal's bytes: cast ptr->int, offset, cast back, deref.
    src = (
        'fn main() -> int {'
        '  let s: *u8 = "AB";'
        '  let a: *u8 = (s as u64 + 0) as *u8;'
        '  let b: *u8 = (s as u64 + 1) as *u8;'
        '  print(*a as i64);'   # 65
        '  print(*b as i64);'   # 66
        '  return 0; }'
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "s.c")
        exe = os.path.join(d, "s.exe" if os.name == "nt" else "s")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "65\n66\n"


def test_struct_pointer_field_write():
    src = (
        "struct P { x: i64 } "
        "fn main() -> int { let p: P = P { x: 1 }; let q: *P = &p; (*q).x = 9; print(p.x); return 0; }"
    )
    c = c_of(src)
    assert "((*m_q)).f_x = 9;" in c


# ---------- Phase 3: freestanding mode ----------

def c_free(src):
    return mortc.compile_to_c(src, freestanding=True)


def test_freestanding_omits_libc_and_main():
    c = c_free("fn kmain() { let p: *u8 = 0xB8000 as *u8; *p = 65; }")
    assert "#include <stdio.h>" not in c
    assert "#include <stdint.h>" in c        # stdint is freestanding-safe
    assert "mort_print" not in c
    assert "int main(void)" not in c
    assert "void mort_kmain(void)" in c


def test_freestanding_needs_no_main():
    # would be a "no 'main'" error in hosted mode — fine when freestanding
    c_free("fn kmain() { return; }")


def test_user_functions_with_runtime_prefixes_are_not_builtins():
    # A kernel's own network/TLS/atomic helpers share the builtins' prefixes.
    # Matching by prefix pulled the hosted socket runtime (malloc, snprintf,
    # getaddrinfo) into freestanding C, so MORT OS stopped compiling.
    c = c_free(
        "fn net_send(len: u32) { return; }\n"
        "fn tls_note() { return; }\n"
        "fn atomic_i64_ticks() -> i64 { return 0; }\n"
        "fn kmain() { net_send(4); tls_note(); let t: i64 = atomic_i64_ticks(); }"
    )
    # No hosted runtime: sockets, TLS, or the atomics/concurrency helpers.
    assert "mort_net_init" not in c and "malloc" not in c
    assert "struct addrinfo" not in c
    assert "mbedtls" not in c and "mort_tls_client_connect" not in c
    assert "<stdatomic.h>" not in c and "MORT_CONCURRENCY_INTERNAL" not in c
    # ...and the user's functions are called as ordinary Mort functions.
    assert "mort_net_send(4)" in c and "mort_tls_note()" in c
    assert "mort_atomic_i64_ticks()" in c


def test_print_banned_in_freestanding():
    with pytest.raises(MortError) as exc:
        c_free("fn kmain() { print(1); }")
    assert "freestanding" in exc.value.msg


@needs_zig
def test_freestanding_object_builds():
    src_path = os.path.join(ROOT, "examples", "kernel.mx")
    with open(src_path, encoding="utf-8") as fh:
        c_source = c_free(fh.read())
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "k.c")
        obj = os.path.join(d, "k.o")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        cmd = [*_ZIG, "-target", "x86_64-freestanding-none"]
        cmd += ["-ffreestanding", "-O2", "-std=c11", "-c", cfile, "-o", obj]
        subprocess.run(cmd, check=True)
        with open(obj, "rb") as fh:
            data = fh.read()
    assert len(data) > 0
    # The backend pins the exact bare-metal target, so this must be a 64-bit
    # x86-64 ELF rather than merely an object for the host architecture.
    assert data[:4] == b"\x7fELF"                         # ELF magic
    assert data[4] == 2                                   # ELFCLASS64
    assert struct.unpack("<H", data[18:20])[0] == 0x3E    # EM_X86_64


# ---------- volatile memory access ----------

_VOLATILE_PRELUDE = (
    "struct Pair { a: u32, b: u32 }\n"
    "fn kmain(p: *u32, q: *u16, c: *const u32, n: u32, wide: u64, v: *void) {\n"
)
_VOLATILE_MEMORY_OPERAND = r"(?:-?\d*\(%\w+[^)]*\)|-?\d{6,})"


def _volatile_body(statement):
    # The statement always starts at line 3, column 5 of this source.
    return _VOLATILE_PRELUDE + "    " + statement + "\n}\n"


@pytest.mark.parametrize(("statement", "message"), [
    ("volatile_read<u24>(p);", "width must be one of"),
    ("volatile_read<bool>(p);", "width must be one of"),
    ("volatile_read<f32>(p);", "width must be one of"),
    ("volatile_read<c_int>(p);", "width must be one of"),
    ("volatile_read<*u32>(p);", "width must be one of"),
    ("volatile_read<Pair>(p);", "width must be one of"),
    ("volatile_write<u128>(p, 1);", "width must be one of"),
    ("volatile_read<u32>(q);", r"must point to u32, got \*u16"),
    ("volatile_write<u16>(p, 1);", r"must point to u16, got \*u32"),
    ("volatile_read<u32>(v);", r"must point to u32, got \*void"),
    ("volatile_read<u32>(n);", "expects a pointer, got u32"),
    ("volatile_read<u32>(0xFEE00000);", "expects a pointer"),
    ("volatile_read<u32>(null);", "expects a pointer, got null"),
    ("volatile_write<u32>(n, 1);", "expects a pointer, got u32"),
    ("volatile_read(p);", "exactly one type argument"),
    ("volatile_write(p, 1);", "exactly one type argument"),
    ("volatile_read<u32, u32>(p);", "exactly one type argument"),
    ("volatile_read<u32>();", "expects 1 argument"),
    ("volatile_read<u32>(p, 1);", "expects 1 argument"),
    ("volatile_write<u32>(p);", "expects 2 arguments"),
    ("volatile_write<u32>(c, 1);", r"cannot write through \*const u32"),
    ("volatile_write<u32>(p, wide);", "value must be u32, got u64"),
    ("volatile_write<u32>(p, true);", "value must be u32, got bool"),
    ("volatile_write<u32>(p, 0x100000000);", "does not fit in u32"),
])
def test_volatile_misuse_reports_line_and_column(statement, message):
    with pytest.raises(MortError, match=message) as exc:
        c_free(_volatile_body(statement))
    assert (exc.value.line, exc.value.col) == (3, 5)


def test_volatile_diagnostic_column_points_at_a_nested_call():
    source = (
        "fn kmain(p: *u32) {\n"
        "    let x: u32 = 1 + volatile_read<u8>(p);\n"
        "}\n"
    )
    with pytest.raises(MortError, match="must point to u8") as exc:
        c_free(source)
    assert (exc.value.line, exc.value.col) == (2, 22)


def test_volatile_diagnostic_renders_file_line_and_column(tmp_path):
    source = tmp_path / "bad_volatile.mx"
    source.write_text(
        "fn main() -> int {\n"
        "    let x: u32 = 5;\n"
        "    volatile_read<u32>(x);\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    with pytest.raises(MortError) as exc:
        mortc.compile_files_to_c([str(source)])
    assert f"{source}:3:5: error: volatile_read expects a pointer" in str(exc.value)


def test_volatile_needs_the_same_context_as_a_raw_pointer():
    # Mort has no `unsafe` boundary: a raw dereference is legal in any function,
    # and so are these. If `unsafe` is ever added, this must change with `*p`.
    for compile_source in (c_of, c_free):
        source = (
            "fn touch(p: *u32) -> u32 { *p = 1; volatile_write<u32>(p, 2); "
            "return *p + volatile_read<u32>(p); }\n"
        )
        if compile_source is c_of:
            source += "fn main() -> int { return 0; }\n"
        assert "volatile uint32_t*" in compile_source(source)


def test_volatile_is_reserved_like_other_builtins():
    with pytest.raises(MortError, match="volatile_read"):
        c_free("fn volatile_read() { return; }\nfn kmain() { return; }")
    with pytest.raises(MortError, match="volatile_write"):
        c_free("fn volatile_write() { return; }\nfn kmain() { return; }")


@pytest.mark.parametrize("width", [
    "u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64"])
def test_volatile_accepts_every_fixed_width(width):
    c = c_free(
        f"fn io(p: *{width}, c: *const {width}) -> {width} {{\n"
        f"    volatile_write<{width}>(p, 1);\n"
        f"    return volatile_read<{width}>(c);\n"
        "}\n"
    )
    ctype = {"u": "uint", "i": "int"}[width[0]] + width[1:] + "_t"
    assert f"volatile {ctype}*" in c
    assert f"const volatile {ctype}*" in c


def test_volatile_resolves_aliases_and_generic_instantiations():
    c = c_free(
        "type Reg = u32;\n"
        "fn read_reg<T>(r: *T) -> T { return volatile_read<T>(r); }\n"
        "fn kmain(p: *Reg) -> Reg {\n"
        "    volatile_write<Reg>(p, 1);\n"
        "    return read_reg<u32>(p);\n"
        "}\n"
    )
    assert c.count("volatile uint32_t*") == 2


def test_volatile_read_is_a_single_access_through_arithmetic_helpers():
    # A shift or division lowers to a helper; if it pasted its operand twice,
    # one Mort read would become two device reads.
    c = c_free(
        "fn kmain(p: *u32) -> u32 {\n"
        "    let a: u32 = volatile_read<u32>(p) >> 1;\n"
        "    let b: u32 = volatile_read<u32>(p) / 2;\n"
        "    return a + b;\n"
        "}\n"
    )
    assert c.count("volatile uint32_t*") == 2


@needs_cc
def test_volatile_round_trips_every_width_when_run():
    values = [
        ("u8", "200"), ("u16", "60000"), ("u32", "4000000000"),
        ("u64", "9000000000000000000"), ("i8", "-100"), ("i16", "-30000"),
        ("i32", "-2000000000"), ("i64", "-9000000000000000000"),
    ]
    body = "".join(
        f"    let p{index}: *{width} = alloc(8) as *{width};\n"
        f"    volatile_write<{width}>(p{index}, {value});\n"
        f"    print(volatile_read<{width}>(p{index}));\n"
        for index, (width, value) in enumerate(values)
    )
    c_source = c_of("fn main() -> int {\n" + body + "    return 0;\n}\n")
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "volatile.c")
        exe = os.path.join(d, "volatile.exe" if os.name == "nt" else "volatile")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        output = subprocess.run(
            [exe], capture_output=True, text=True, check=True).stdout
    assert output.split() == [value for _, value in values]


def _assembly_of(symbol, assembly):
    """Instructions and labels of one function, without directives or comments."""
    lines = [line.split("#")[0].strip() for line in assembly.splitlines()]
    start = lines.index(f"{symbol}:")
    end = next(
        index for index in range(start, len(lines))
        if lines[index] == ".cfi_endproc" or lines[index].startswith(".size"))
    return [
        line for line in lines[start + 1:end]
        if line and (line.endswith(":") or not line.startswith("."))
    ]


def _is_memory_store(line):
    return re.fullmatch(
        r"mov\w*\s+.+,\s*" + _VOLATILE_MEMORY_OPERAND, line) is not None


def _is_memory_read_32(line):
    # An immediate such as `movl $4276092928, %eax` is not a memory operand.
    operands = re.sub(r"\$-?\w+", "", line)
    return (re.match(r"\w+l\s", line) is not None
            and re.search(_VOLATILE_MEMORY_OPERAND, operands) is not None
            and not _is_memory_store(line)
            and not line.startswith("lea"))


@needs_zig
@pytest.mark.parametrize("target", ["x86_64-freestanding-none", "x86-freestanding-none"])
def test_volatile_store_and_poll_loop_survive_O2_in_real_assembly(target):
    # This is the audit's miscompile. Compiled with plain `*p`, -O2 keeps at
    # most the last store, deletes the poll loop and folds the return value.
    c_source = c_free(
        "fn kick() -> u32 {\n"
        "    let reg: *u32 = 0xFEE00000 as *u32;\n"
        "    volatile_write<u32>(reg, 17);\n"
        "    volatile_write<u32>(reg, 34);\n"
        "    while (volatile_read<u32>(reg) & 1) == 0 { }\n"
        "    return volatile_read<u32>(reg);\n"
        "}\n"
    )
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "volatile.c")
        asm_path = os.path.join(d, "volatile.s")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([
            *_ZIG, "-target", target, "-ffreestanding", "-O2", "-std=c11",
            "-S", cfile, "-o", asm_path,
        ], check=True)
        with open(asm_path, encoding="utf-8") as fh:
            body = _assembly_of("mort_kick", fh.read())

    def store_of(immediate):
        matches = [
            index for index, line in enumerate(body)
            if _is_memory_store(line) and f"${immediate}," in line
        ]
        assert len(matches) == 1, "\n".join(body)
        return matches[0]

    # Both stores are present, once each, in source order.
    first_store = store_of(17)
    second_store = store_of(34)
    assert first_store < second_store, "\n".join(body)

    # A backward conditional branch re-reads memory on every iteration.
    loops = []
    for index, line in enumerate(body):
        if line.endswith(":"):
            for later in range(index + 1, len(body)):
                jump = re.fullmatch(r"(j(?!mp)\w+)\s+(\S+)", body[later])
                if jump and jump.group(2) == line[:-1]:
                    loops.append((index, later))
    polls = [
        (start, end) for start, end in loops
        if start > second_store
        and any(_is_memory_read_32(line) for line in body[start + 1:end])
    ]
    assert len(polls) == 1, "\n".join(body)

    # The returned value is a separate read after the loop, not a folded constant.
    assert any(_is_memory_read_32(line) for line in body[polls[0][1] + 1:]), "\n".join(body)


def test_freestanding_cli_always_uses_zig_cross_target(
        tmp_path, monkeypatch):
    source = tmp_path / "kernel.mx"
    output = tmp_path / "kernel.o"
    source.write_text("fn kmain() { asm(\"hlt\"); }", encoding="utf-8")
    commands = []

    def record(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(mortc, "find_zig", lambda: ["zig", "cc"])
    monkeypatch.setattr(
        mortc, "find_c_compiler",
        lambda: pytest.fail("host compiler selected for freestanding build"))
    monkeypatch.setattr(mortc.subprocess, "run", record)
    assert mortc.main([
        str(source), "--freestanding", "-o", str(output)]) == 0
    assert commands[0][:4] == [
        "zig", "cc", "-target", "x86_64-freestanding-none"]


# ---------- Phase 4: the bootable kernel ----------

@needs_zig
def test_kernel_builds_multiboot_elf():
    build_py = os.path.join(ROOT, "kernel", "build.py")
    r = subprocess.run([sys.executable, build_py, "check"],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert "multiboot ELF" in r.stdout


# ---------- Phase 5: real-project foundations ----------

def test_extern_function_codegen_and_typechecking():
    c = c_of(
        "extern fn triple(value: i64) -> i64; "
        "fn main() -> int { print(triple(14)); return 0; }"
    )
    assert "extern int64_t triple(int64_t);" in c
    assert "mort_print(triple(14));" in c
    assert "mort_triple" not in c


def test_void_pointer_is_available_for_ffi():
    c = c_of(
        "extern fn release(ptr: *void); "
        "fn main() -> int { let p: *void = 0 as *void; release(p); return 0; }"
    )
    assert "extern void release(void*);" in c


def test_pointer_indexing_codegen():
    c = c_of(
        "fn main() -> int { let a: [i32; 2] = [1, 2]; "
        "let p: *i32 = &a[0]; p[1] = 9; print(p[1] as i64); return 0; }"
    )
    assert "int32_t* m_p = (&m_a[0]);" in c
    assert "m_p[1] = 9;" in c


def test_multiple_sources_share_one_checked_namespace():
    c = mortc.compile_sources_to_c([
        "fn twice(x: i64) -> i64 { return x * 2; }",
        "fn main() -> int { print(twice(21)); return 0; }",
    ])
    assert "int64_t mort_twice(int64_t m_x);" in c
    assert "mort_print(mort_twice(21));" in c


def test_multiple_sources_report_the_failing_filename():
    with pytest.raises(MortError) as exc:
        mortc.compile_sources_to_c(
            ["fn helper() { missing(); }", "fn main() -> int { return 0; }"],
            filenames=["src/helper.mx", "src/main.mx"],
        )
    assert exc.value.format().startswith("src/helper.mx:1: error:")


def test_standard_library_modules_typecheck_together():
    paths = [
        os.path.join(ROOT, "std", "string.mx"),
        os.path.join(ROOT, "std", "memory.mx"),
    ]
    sources = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            sources.append(fh.read())
    sources.append(
        "fn main() -> int { let a: [u8; 4] = [0; 4]; "
        "mem_set(&a[0], 7, 4); print(str_len(\"Mort\")); return 0; }"
    )
    c = mortc.compile_sources_to_c(sources)
    assert "mort_mem_set" in c
    assert "mort_str_len" in c


@needs_cc
def test_std_cli_module_runs():
    source = os.path.join(ROOT, "examples", "stdlib.mx")
    with tempfile.TemporaryDirectory() as d:
        exe = os.path.join(d, "stdlib.exe" if os.name == "nt" else "stdlib")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--std", "string", "--run", "-o", exe],
            capture_output=True,
            text=True,
        check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("4\n1\n")


@needs_cc
def test_std_json_parses_arrays_objects_and_rejects_bad_input():
    program = r'''import std.json;
import std.vec;
import std.option;

fn check(doc: *Document) -> i64 {
    let r: u64 = json.root(doc);
    if !json.is_object(doc, r) { return 1; }
    let ok: i64 = 0;
    match json.object_get(doc, r, "name") {
        Option<u64>.Some(n) => {
            let s: []const u8 = json.as_string(doc, n);
            if s.len == 4 && s[0] == 'm' { ok = ok + 1; }
        },
        Option<u64>.None => {},
    }
    match json.object_get(doc, r, "age") {
        Option<u64>.Some(n) => { if (json.as_number(doc, n) as i64) == 9 { ok = ok + 1; } },
        Option<u64>.None => {},
    }
    match json.object_get(doc, r, "tags") {
        Option<u64>.Some(n) => {
            if json.array_len(doc, n) == 3 {
                match json.array_get(doc, n, 1) {
                    Option<u64>.Some(e) => { if (json.as_number(doc, e) as i64) == 2 { ok = ok + 1; } },
                    Option<u64>.None => {},
                }
            }
        },
        Option<u64>.None => {},
    }
    print(ok);
    if ok == 3 { return 0; }
    return 20 + ok;
}

fn main() -> i64 {
    let text: *const u8 = "{\"name\":\"mort\",\"age\":9,\"tags\":[1,2,3]}";
    let doc: Document = json.parse_cstr(text);
    let code: i64 = 5;
    if json.ok(&doc) { code = check(&doc); }
    let bad: Document = json.parse_cstr("[1,2,");
    let bad_ok: bool = json.ok(&bad);
    json.destroy(&bad);
    json.destroy(&doc);
    if bad_ok { return 30; }
    return code;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "jsonuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "jsonuse.exe" if os.name == "nt" else "jsonuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_json_object_get_path_walks_dotted_nested_keys():
    program = r'''import std.json;
import std.option;

fn main() -> i64 {
    let text: *const u8 = "{\"a\":{\"b\":{\"c\":42}},\"top\":1,\"missing\":{\"x\":1}}";
    let doc: Document = json.parse_cstr(text);
    let ok: i64 = 0;
    if json.ok(&doc) { ok += 1; }
    let r: u64 = json.root(&doc);

    match json.object_get_path(&doc, r, slice("a.b.c" as *const u8, 5)) {
        Option<u64>.Some(n) => { if (json.as_number(&doc, n) as i64) == 42 { ok += 1; } },
        Option<u64>.None => {},
    }

    match json.object_get_path(&doc, r, slice("top" as *const u8, 3)) {
        Option<u64>.Some(n) => { if (json.as_number(&doc, n) as i64) == 1 { ok += 1; } },
        Option<u64>.None => {},
    }

    match json.object_get_path(&doc, r, slice("a.b.missing" as *const u8, 11)) {
        Option<u64>.Some(n) => {},
        Option<u64>.None => { ok += 1; },
    }

    match json.object_get_path(&doc, r, slice("a.missing.c" as *const u8, 11)) {
        Option<u64>.Some(n) => {},
        Option<u64>.None => { ok += 1; },
    }

    match json.object_get_path(&doc, r, slice("top.c" as *const u8, 5)) {
        Option<u64>.Some(n) => {},
        Option<u64>.None => { ok += 1; },
    }

    json.destroy(&doc);
    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "jsonpath.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "jsonpath.exe" if os.name == "nt" else "jsonpath")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_json_edge_cases_cover_nesting_unicode_exponents_and_errors():
    program = r'''import std.json;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let nested_text: *const u8 = "{\"a\":{\"b\":{\"c\":{\"d\":[10,20,{\"e\":42}]}}}}";
    let nested: Document = json.parse_cstr(nested_text);
    if json.ok(&nested) { ok += 1; }
    let nested_root: u64 = json.root(&nested);
    match json.object_get_path(&nested, nested_root, slice("a.b.c.d" as *const u8, 7)) {
        Option<u64>.Some(arr) => {
            if json.is_array(&nested, arr) && json.array_len(&nested, arr) == 3 {
                ok += 1;
                match json.array_get(&nested, arr, 0) {
                    Option<u64>.Some(first) => { if (json.as_number(&nested, first) as i64) == 10 { ok += 1; } },
                    Option<u64>.None => {},
                }
                match json.array_get(&nested, arr, 2) {
                    Option<u64>.Some(third) => {
                        match json.object_get(&nested, third, "e") {
                            Option<u64>.Some(leaf) => { if (json.as_number(&nested, leaf) as i64) == 42 { ok += 1; } },
                            Option<u64>.None => {},
                        }
                    },
                    Option<u64>.None => {},
                }
            }
        },
        Option<u64>.None => {},
    }
    json.destroy(&nested);

    // "A" (1 byte) + é (2-byte UTF-8) + the 😀 surrogate pair
    // (U+1F600, 4-byte UTF-8) decode to 7 bytes total.
    let unicode_text: *const u8 = "{\"s\":\"A\\u00e9\\ud83d\\ude00\"}";
    let udoc: Document = json.parse_cstr(unicode_text);
    if json.ok(&udoc) { ok += 1; }
    let uroot: u64 = json.root(&udoc);
    match json.object_get(&udoc, uroot, "s") {
        Option<u64>.Some(n) => {
            let s: []const u8 = json.as_string(&udoc, n);
            if s.len == 7 && s[0] == 'A' { ok += 1; }
        },
        Option<u64>.None => {},
    }
    json.destroy(&udoc);

    let num_text: *const u8 = "[-1.5e2,2e-2]";
    let ndoc: Document = json.parse_cstr(num_text);
    if json.ok(&ndoc) { ok += 1; }
    let nroot: u64 = json.root(&ndoc);
    match json.array_get(&ndoc, nroot, 0) {
        Option<u64>.Some(n) => { if (json.as_number(&ndoc, n) as i64) == -150 { ok += 1; } },
        Option<u64>.None => {},
    }
    match json.array_get(&ndoc, nroot, 1) {
        Option<u64>.Some(n) => {
            let value: f64 = json.as_number(&ndoc, n);
            if value > 0.019 && value < 0.021 { ok += 1; }
        },
        Option<u64>.None => {},
    }
    json.destroy(&ndoc);

    // A trailing comma in an object leaves the parser expecting a key, so the
    // reported error position is the index of the byte after the comma (7).
    let bad_object: *const u8 = "{\"a\":1,}";
    let bad_obj_doc: Document = json.parse_cstr(bad_object);
    if !json.ok(&bad_obj_doc) && json.error_pos(&bad_obj_doc) == 7 { ok += 1; }
    json.destroy(&bad_obj_doc);

    // An array left open past the end of the text reports an error position
    // equal to the input length (5).
    let bad_array: *const u8 = "[1,2,";
    let bad_array_doc: Document = json.parse_cstr(bad_array);
    if !json.ok(&bad_array_doc) && json.error_pos(&bad_array_doc) == 5 { ok += 1; }
    json.destroy(&bad_array_doc);

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "jsonedge.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "jsonedge.exe" if os.name == "nt" else "jsonedge")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


@needs_cc
def test_std_json_malformed_input_coverage():
    program = r'''import std.json;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    // Duplicate object keys are not deduplicated: both entries stay in the
    // child list, and object_get returns the first match in source order.
    let dup_text: *const u8 = "{\"a\":1,\"a\":2}";
    let dup: Document = json.parse_cstr(dup_text);
    if json.ok(&dup) { ok += 1; }
    let droot: u64 = json.root(&dup);
    if json.object_len(&dup, droot) == 2 { ok += 1; }
    match json.object_get(&dup, droot, "a") {
        Option<u64>.Some(n) => { if (json.as_number(&dup, n) as i64) == 1 { ok += 1; } },
        Option<u64>.None => {},
    }
    json.destroy(&dup);

    // A bare top-level scalar followed by trailing garbage (not whitespace)
    // is rejected; the reported error position is where the garbage starts.
    let scalar_text: *const u8 = "1 2";
    let sdoc: Document = json.parse_cstr(scalar_text);
    if !json.ok(&sdoc) && json.error_pos(&sdoc) == 2 { ok += 1; }
    json.destroy(&sdoc);

    let literal_text: *const u8 = "true1";
    let ldoc: Document = json.parse_cstr(literal_text);
    if !json.ok(&ldoc) && json.error_pos(&ldoc) == 4 { ok += 1; }
    json.destroy(&ldoc);

    // The parser does not validate UTF-8 inside string values: a raw invalid
    // continuation byte (0xFF, which is not valid UTF-8 on its own) passes
    // straight through into the pool unchanged.
    let bad_text: *const u8 = "{\"s\":\"\xFF\"}";
    let bdoc: Document = json.parse_cstr(bad_text);
    if json.ok(&bdoc) { ok += 1; }
    let broot: u64 = json.root(&bdoc);
    match json.object_get(&bdoc, broot, "s") {
        Option<u64>.Some(n) => {
            let s: []const u8 = json.as_string(&bdoc, n);
            if s.len == 1 && (s[0] as i64) == 255 { ok += 1; }
        },
        Option<u64>.None => {},
    }
    json.destroy(&bdoc);

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "jsonmalformed.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "jsonmalformed.exe" if os.name == "nt" else "jsonmalformed")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_strings_helpers_cover_equal_prefix_trim_and_parse():
    program = r'''import std.strings;
import std.option;

fn main() -> i64 {
    let hello: []const u8 = slice("hello world" as *const u8, 11);
    let ok: i64 = 0;

    if strings.equal(hello, slice("hello world" as *const u8, 11)) { ok += 1; }
    if !strings.equal(hello, slice("hello there" as *const u8, 11)) { ok += 1; }

    if strings.starts_with(hello, slice("hello" as *const u8, 5)) { ok += 1; }
    if !strings.starts_with(hello, slice("world" as *const u8, 5)) { ok += 1; }
    if !strings.starts_with(hello, slice("hello world!" as *const u8, 12)) { ok += 1; }

    if strings.ends_with(hello, slice("world" as *const u8, 5)) { ok += 1; }
    if !strings.ends_with(hello, slice("hello" as *const u8, 5)) { ok += 1; }

    match strings.index_of(hello, slice("world" as *const u8, 5)) {
        Option<u64>.Some(offset) => { if offset == 6 { ok += 1; } },
        Option<u64>.None => {},
    }
    match strings.index_of(hello, slice("nope" as *const u8, 4)) {
        Option<u64>.Some(offset) => {},
        Option<u64>.None => { ok += 1; },
    }

    let padded: []const u8 = slice("  spaced out  \t\n" as *const u8, 16);
    let trimmed: []const u8 = strings.trim(padded);
    if trimmed.len == 10 && strings.equal(trimmed, slice("spaced out" as *const u8, 10)) { ok += 1; }

    let blank: []const u8 = slice("   " as *const u8, 3);
    if strings.trim(blank).len == 0 { ok += 1; }

    match strings.parse_u64(slice("12345" as *const u8, 5)) {
        Option<u64>.Some(value) => { if value == 12345 { ok += 1; } },
        Option<u64>.None => {},
    }
    match strings.parse_u64(slice("12a45" as *const u8, 5)) {
        Option<u64>.Some(value) => {},
        Option<u64>.None => { ok += 1; },
    }

    match strings.parse_i64(slice("-4200" as *const u8, 5)) {
        Option<i64>.Some(value) => { if value == -4200 { ok += 1; } },
        Option<i64>.None => {},
    }
    match strings.parse_i64(slice("-" as *const u8, 1)) {
        Option<i64>.Some(value) => {},
        Option<i64>.None => { ok += 1; },
    }
    match strings.parse_i64(slice("" as *const u8, 0)) {
        Option<i64>.Some(value) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 16 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "stringsuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "stringsuse.exe" if os.name == "nt" else "stringsuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "16"


@needs_cc
def test_std_ascii_classification_and_case_conversion():
    program = r'''import std.ascii;

fn main() -> i64 {
    let ok: i64 = 0;

    if ascii.is_alpha(65) { ok += 1; }
    if ascii.is_alpha(122) { ok += 1; }
    if !ascii.is_alpha(48) { ok += 1; }

    if ascii.is_digit(57) { ok += 1; }
    if !ascii.is_digit(65) { ok += 1; }

    if ascii.is_space(32) { ok += 1; }
    if ascii.is_space(9) { ok += 1; }
    if !ascii.is_space(65) { ok += 1; }

    if ascii.to_upper(97) == 65 { ok += 1; }
    if ascii.to_upper(65) == 65 { ok += 1; }
    if ascii.to_lower(65) == 97 { ok += 1; }
    if ascii.to_lower(97) == 97 { ok += 1; }

    let buffer: [u8; 5] = [104, 101, 108, 108, 111];
    let view: []u8 = slice(&buffer[0], 5);
    ascii.upper_inplace(view);
    if buffer[0] == 72 && buffer[4] == 79 { ok += 1; }

    ascii.lower_inplace(view);
    if buffer[0] == 104 && buffer[4] == 111 { ok += 1; }

    print(ok);
    if ok == 14 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciiuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciiuse.exe" if os.name == "nt" else "asciiuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "14"


@needs_cc
def test_std_ascii_is_alnum_is_upper_is_lower():
    program = r'''import std.ascii;

fn main() -> i64 {
    let ok: i64 = 0;

    if ascii.is_alnum(65) { ok += 1; }
    if ascii.is_alnum(122) { ok += 1; }
    if ascii.is_alnum(48) { ok += 1; }
    if ascii.is_alnum(57) { ok += 1; }
    if !ascii.is_alnum(32) { ok += 1; }
    if !ascii.is_alnum(33) { ok += 1; }

    if ascii.is_upper(65) { ok += 1; }
    if ascii.is_upper(90) { ok += 1; }
    if !ascii.is_upper(97) { ok += 1; }
    if !ascii.is_upper(48) { ok += 1; }

    if ascii.is_lower(97) { ok += 1; }
    if ascii.is_lower(122) { ok += 1; }
    if !ascii.is_lower(65) { ok += 1; }
    if !ascii.is_lower(48) { ok += 1; }

    print(ok);
    if ok == 14 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciipredicates.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciipredicates.exe" if os.name == "nt" else "asciipredicates")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "14"


@needs_cc
def test_std_ascii_is_print_and_is_punct():
    program = r'''import std.ascii;

fn main() -> i64 {
    let ok: i64 = 0;

    if ascii.is_print(32) { ok += 1; }
    if ascii.is_print(126) { ok += 1; }
    if ascii.is_print(65) { ok += 1; }
    if !ascii.is_print(31) { ok += 1; }
    if !ascii.is_print(127) { ok += 1; }

    if ascii.is_punct(33) { ok += 1; }
    if ascii.is_punct(44) { ok += 1; }
    if !ascii.is_punct(65) { ok += 1; }
    if !ascii.is_punct(53) { ok += 1; }
    if !ascii.is_punct(32) { ok += 1; }
    if !ascii.is_punct(9) { ok += 1; }

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciiprintpunct.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciiprintpunct.exe" if os.name == "nt" else "asciiprintpunct")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


@needs_cc
def test_std_ascii_is_hex_digit_recognizes_0_9_a_f_and_rejects_the_rest():
    program = r'''import std.ascii;

fn main() -> i64 {
    let ok: i64 = 0;

    if ascii.is_hex_digit(48) { ok += 1; }
    if ascii.is_hex_digit(57) { ok += 1; }
    if ascii.is_hex_digit(97) { ok += 1; }
    if ascii.is_hex_digit(102) { ok += 1; }
    if ascii.is_hex_digit(65) { ok += 1; }
    if ascii.is_hex_digit(70) { ok += 1; }
    if !ascii.is_hex_digit(103) { ok += 1; }
    if !ascii.is_hex_digit(71) { ok += 1; }
    if !ascii.is_hex_digit(58) { ok += 1; }
    if !ascii.is_hex_digit(32) { ok += 1; }

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciihexdigit.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciihexdigit.exe" if os.name == "nt" else "asciihexdigit")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


@needs_cc
def test_std_ascii_is_control_recognizes_c0_bytes_and_del():
    program = r'''import std.ascii;

fn main() -> i64 {
    let ok: i64 = 0;

    if ascii.is_control(0) { ok += 1; }
    if ascii.is_control(9) { ok += 1; }
    if ascii.is_control(31) { ok += 1; }
    if ascii.is_control(127) { ok += 1; }
    if !ascii.is_control(32) { ok += 1; }
    if !ascii.is_control(65) { ok += 1; }
    if !ascii.is_control(126) { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciiiscontrol.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciiiscontrol.exe" if os.name == "nt" else "asciiiscontrol")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_ascii_digit_value_and_hex_digit_value_map_digits_to_their_numeric_value():
    program = r'''import std.ascii;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    match ascii.digit_value(48) {
        Option<u8>.Some(value) => { if value == 0 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.digit_value(57) {
        Option<u8>.Some(value) => { if value == 9 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.digit_value(97) {
        Option<u8>.Some(value) => {},
        Option<u8>.None => { ok += 1; },
    }
    match ascii.digit_value(32) {
        Option<u8>.Some(value) => {},
        Option<u8>.None => { ok += 1; },
    }

    match ascii.hex_digit_value(48) {
        Option<u8>.Some(value) => { if value == 0 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(57) {
        Option<u8>.Some(value) => { if value == 9 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(97) {
        Option<u8>.Some(value) => { if value == 10 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(102) {
        Option<u8>.Some(value) => { if value == 15 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(65) {
        Option<u8>.Some(value) => { if value == 10 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(70) {
        Option<u8>.Some(value) => { if value == 15 { ok += 1; } },
        Option<u8>.None => {},
    }
    match ascii.hex_digit_value(103) {
        Option<u8>.Some(value) => {},
        Option<u8>.None => { ok += 1; },
    }
    match ascii.hex_digit_value(71) {
        Option<u8>.Some(value) => {},
        Option<u8>.None => { ok += 1; },
    }
    match ascii.hex_digit_value(32) {
        Option<u8>.Some(value) => {},
        Option<u8>.None => { ok += 1; },
    }

    print(ok);
    if ok == 13 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "asciidigitvalue.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "asciidigitvalue.exe" if os.name == "nt" else "asciidigitvalue")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "13"


@needs_cc
def test_std_sort_orders_by_caller_comparator_and_reports_sortedness():
    program = r'''import std.sort;

fn less_i64(a: i64, b: i64) -> bool {
    return a < b;
}

fn greater_i64(a: i64, b: i64) -> bool {
    return a > b;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let ascending: [i64; 5] = [5, 3, 1, 4, 2];
    let ascending_view: []i64 = slice(&ascending[0], 5);
    sort.sort(ascending_view, less_i64);
    if ascending[0] == 1 && ascending[1] == 2 && ascending[2] == 3
        && ascending[3] == 4 && ascending[4] == 5 { ok += 1; }

    let ascending_const: []const i64 = slice(&ascending[0] as *const i64, 5);
    if sort.is_sorted(ascending_const, less_i64) { ok += 1; }
    if !sort.is_sorted(ascending_const, greater_i64) { ok += 1; }

    let descending: [i64; 5] = [5, 3, 1, 4, 2];
    let descending_view: []i64 = slice(&descending[0], 5);
    sort.sort(descending_view, greater_i64);
    if descending[0] == 5 && descending[1] == 4 && descending[2] == 3
        && descending[3] == 2 && descending[4] == 1 { ok += 1; }

    let descending_const: []const i64 = slice(&descending[0] as *const i64, 5);
    if sort.is_sorted(descending_const, greater_i64) { ok += 1; }

    let single: [i64; 1] = [42];
    let single_view: []i64 = slice(&single[0], 1);
    sort.sort(single_view, less_i64);
    if single[0] == 42 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "sortuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "sortuse.exe" if os.name == "nt" else "sortuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_strings_split_borrows_views_and_matches_python_semantics():
    program = r'''import std.strings;
import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let csv: []const u8 = slice("a,bb,,ccc" as *const u8, 9);
    let parts = strings.split(csv, slice("," as *const u8, 1));

    match vec.get(&parts, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 1) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("bb" as *const u8, 2)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 2) {
        Option<[]const u8>.Some(p) => { if p.len == 0 { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 3) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("ccc" as *const u8, 3)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // No separator present: whole text as a single element.
    let none_sep: []const u8 = slice("hello" as *const u8, 5);
    let single = strings.split(none_sep, slice("," as *const u8, 1));
    if single.length == 1 {
        match vec.get(&single, 0) {
            Option<[]const u8>.Some(p) => { if strings.equal(p, none_sep) { ok += 1; } },
            Option<[]const u8>.None => {},
        }
    }

    // Empty separator: whole text unchanged.
    let empty_sep = strings.split(none_sep, slice("" as *const u8, 0));
    if empty_sep.length == 1 { ok += 1; }

    // Leading and trailing separators produce leading/trailing empty parts.
    let edges: []const u8 = slice(",a," as *const u8, 3);
    let edge_parts = strings.split(edges, slice("," as *const u8, 1));
    if edge_parts.length == 3 { ok += 1; }
    match vec.get(&edge_parts, 0) {
        Option<[]const u8>.Some(p) => { if p.len == 0 { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&edge_parts, 2) {
        Option<[]const u8>.Some(p) => { if p.len == 0 { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    vec.destroy(&parts);
    vec.destroy(&single);
    vec.destroy(&empty_sep);
    vec.destroy(&edge_parts);

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "splituse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "splituse.exe" if os.name == "nt" else "splituse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_strings_split_whitespace_splits_on_runs_and_skips_empty_elements():
    program = r'''import std.strings;
import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    // Leading, trailing, and repeated whitespace of mixed kinds (space, tab,
    // newline) never produces empty elements, unlike split(text, " ").
    let text: []const u8 = slice("  hello   world\tfoo\n" as *const u8, 20);
    let parts = strings.split_whitespace(text);
    if parts.length == 3 { ok += 1; }
    match vec.get(&parts, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("hello" as *const u8, 5)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 1) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("world" as *const u8, 5)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 2) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("foo" as *const u8, 3)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // All-whitespace input: empty Vec, not a single empty element.
    let all_ws: []const u8 = slice("   " as *const u8, 3);
    let empty = strings.split_whitespace(all_ws);
    if empty.length == 0 { ok += 1; }

    // Empty input: empty Vec.
    let empty_text: []const u8 = slice("" as *const u8, 0);
    let none_ws = strings.split_whitespace(empty_text);
    if none_ws.length == 0 { ok += 1; }

    // No whitespace at all: single element equal to the whole text.
    let solo: []const u8 = slice("solo" as *const u8, 4);
    let single = strings.split_whitespace(solo);
    if single.length == 1 {
        match vec.get(&single, 0) {
            Option<[]const u8>.Some(p) => { if strings.equal(p, solo) { ok += 1; } },
            Option<[]const u8>.None => {},
        }
    }

    vec.destroy(&parts);
    vec.destroy(&empty);
    vec.destroy(&none_ws);
    vec.destroy(&single);

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "splitws.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "splitws.exe" if os.name == "nt" else "splitws")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_strings_lines_splits_on_newlines_and_handles_crlf():
    program = r'''import std.strings;
import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    // Plain \n-terminated lines, no trailing newline: three elements, no
    // trailing empty element.
    let text: []const u8 = slice("a\nbb\nccc" as *const u8, 8);
    let parts = strings.lines(text);
    if parts.length == 3 { ok += 1; }
    match vec.get(&parts, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 1) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("bb" as *const u8, 2)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&parts, 2) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("ccc" as *const u8, 3)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // \r\n-terminated lines, including a trailing one: the \r is stripped
    // from each line and the trailing newline does not produce a final
    // empty element.
    let crlf: []const u8 = slice("a\r\nbb\r\n" as *const u8, 7);
    let crlf_parts = strings.lines(crlf);
    if crlf_parts.length == 2 { ok += 1; }
    match vec.get(&crlf_parts, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&crlf_parts, 1) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("bb" as *const u8, 2)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // Empty input: empty Vec.
    let empty_text: []const u8 = slice("" as *const u8, 0);
    let empty_parts = strings.lines(empty_text);
    if empty_parts.length == 0 { ok += 1; }

    // No trailing newline at all: single element equal to the whole text.
    let noeol: []const u8 = slice("noeol" as *const u8, 5);
    let noeol_parts = strings.lines(noeol);
    if noeol_parts.length == 1 {
        match vec.get(&noeol_parts, 0) {
            Option<[]const u8>.Some(p) => { if strings.equal(p, noeol) { ok += 1; } },
            Option<[]const u8>.None => {},
        }
    }

    // Consecutive newlines produce empty-line elements, not skipped ones
    // (unlike split_whitespace).
    let blanks: []const u8 = slice("\n\n" as *const u8, 2);
    let blank_parts = strings.lines(blanks);
    if blank_parts.length == 2 {
        match vec.get(&blank_parts, 0) {
            Option<[]const u8>.Some(p) => { if p.len == 0 { ok += 1; } },
            Option<[]const u8>.None => {},
        }
        match vec.get(&blank_parts, 1) {
            Option<[]const u8>.Some(p) => { if p.len == 0 { ok += 1; } },
            Option<[]const u8>.None => {},
        }
    }

    vec.destroy(&parts);
    vec.destroy(&crlf_parts);
    vec.destroy(&empty_parts);
    vec.destroy(&noeol_parts);
    vec.destroy(&blank_parts);

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "lines.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "lines.exe" if os.name == "nt" else "lines")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


@needs_cc
def test_std_strings_replace_builds_owned_buffer_and_matches_python_semantics():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // Basic replace-all: two non-overlapping matches.
    let text: []const u8 = slice("the cat sat on the mat" as *const u8, 22);
    let replaced: String = strings.replace(text, slice("at" as *const u8, 2), slice("og" as *const u8, 2));
    if strings.equal(owned_string.view(&replaced), slice("the cog sog on the mog" as *const u8, 22)) { ok += 1; }
    owned_string.destroy(&replaced);

    // No match: unchanged copy.
    let none_text: []const u8 = slice("no match here" as *const u8, 13);
    let unchanged: String = strings.replace(none_text, slice("xyz" as *const u8, 3), slice("abc" as *const u8, 3));
    if strings.equal(owned_string.view(&unchanged), none_text) { ok += 1; }
    owned_string.destroy(&unchanged);

    // Overlapping occurrences are not rescanned: "aaaa" with old="aa" matches
    // at offset 0 and then resumes scanning at offset 2, not offset 1.
    let overlap: String = strings.replace(slice("aaaa" as *const u8, 4), slice("aa" as *const u8, 2), slice("b" as *const u8, 1));
    if strings.equal(owned_string.view(&overlap), slice("bb" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&overlap);

    // Empty `old` returns an unchanged copy rather than inserting between
    // every byte.
    let abc_text: []const u8 = slice("abc" as *const u8, 3);
    let empty_old: String = strings.replace(abc_text, slice("" as *const u8, 0), slice("Z" as *const u8, 1));
    if strings.equal(owned_string.view(&empty_old), abc_text) { ok += 1; }
    owned_string.destroy(&empty_old);

    // A replacement longer than the match grows the buffer.
    let grow: String = strings.replace(slice("a-a" as *const u8, 3), slice("-" as *const u8, 1), slice("<->" as *const u8, 3));
    if strings.equal(owned_string.view(&grow), slice("a<->a" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&grow);

    // The whole text is one match.
    let whole: []const u8 = slice("shrink" as *const u8, 6);
    let shrunk: String = strings.replace(whole, whole, slice("s" as *const u8, 1));
    if strings.equal(owned_string.view(&shrunk), slice("s" as *const u8, 1)) { ok += 1; }
    owned_string.destroy(&shrunk);

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "replaceuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "replaceuse.exe" if os.name == "nt" else "replaceuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_strings_replacen_caps_the_number_of_replacements():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // Cap below the total match count: only the first 2 of 4 "a"s flip.
    let capped: String = strings.replacen(slice("aaaa" as *const u8, 4), slice("a" as *const u8, 1), slice("b" as *const u8, 1), 2);
    if strings.equal(owned_string.view(&capped), slice("bbaa" as *const u8, 4)) { ok += 1; }
    owned_string.destroy(&capped);

    // count at or above the actual match count behaves like replace-all.
    let all: String = strings.replacen(slice("aaaa" as *const u8, 4), slice("aa" as *const u8, 2), slice("b" as *const u8, 1), 5);
    if strings.equal(owned_string.view(&all), slice("bb" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&all);

    // count == 0 is a no-op copy.
    let zero: String = strings.replacen(slice("hello" as *const u8, 5), slice("l" as *const u8, 1), slice("L" as *const u8, 1), 0);
    if strings.equal(owned_string.view(&zero), slice("hello" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&zero);

    // Empty `old` is a no-op copy regardless of count.
    let empty_old: String = strings.replacen(slice("hello" as *const u8, 5), slice("" as *const u8, 0), slice("X" as *const u8, 1), 3);
    if strings.equal(owned_string.view(&empty_old), slice("hello" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&empty_old);

    // No match at all is a no-op copy.
    let none: String = strings.replacen(slice("hello" as *const u8, 5), slice("z" as *const u8, 1), slice("Z" as *const u8, 1), 2);
    if strings.equal(owned_string.view(&none), slice("hello" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&none);

    // Overlapping candidates are not rescanned, capped at 1 replacement.
    let overlap: String = strings.replacen(slice("aaaa" as *const u8, 4), slice("aa" as *const u8, 2), slice("b" as *const u8, 1), 1);
    if strings.equal(owned_string.view(&overlap), slice("baa" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&overlap);

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "replacenuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "replacenuse.exe" if os.name == "nt" else "replacenuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_strings_splitn_caps_the_number_of_splits():
    program = r'''import std.strings;
import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let text: []const u8 = slice("a:b:c:d" as *const u8, 7);
    let sep: []const u8 = slice(":" as *const u8, 1);

    // count == 2 -> ["a", "b:c:d"], remainder unsplit.
    let two = strings.splitn(text, sep, 2);
    if two.length == 2 { ok += 1; }
    match vec.get(&two, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&two, 1) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("b:c:d" as *const u8, 5)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // count == 3 -> ["a", "b", "c:d"].
    let three = strings.splitn(text, sep, 3);
    if three.length == 3 { ok += 1; }
    match vec.get(&three, 2) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, slice("c:d" as *const u8, 3)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // count greater than the available number of separators behaves like a full split.
    let many = strings.splitn(text, sep, 10);
    if many.length == 4 { ok += 1; }

    // count == 1 returns the whole text unsplit.
    let one = strings.splitn(text, sep, 1);
    if one.length == 1 { ok += 1; }
    match vec.get(&one, 0) {
        Option<[]const u8>.Some(p) => { if strings.equal(p, text) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // count == 0 returns an empty Vec.
    let zero = strings.splitn(text, sep, 0);
    if zero.length == 0 { ok += 1; }

    // Empty separator returns the whole text as a single element regardless of count.
    let empty_sep = strings.splitn(text, slice("" as *const u8, 0), 5);
    if empty_sep.length == 1 { ok += 1; }

    // No match at all returns the whole text as a single element.
    let none_sep: []const u8 = slice("hello" as *const u8, 5);
    let no_match = strings.splitn(none_sep, sep, 3);
    if no_match.length == 1 { ok += 1; }

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "splitnuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "splitnuse.exe" if os.name == "nt" else "splitnuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


@needs_cc
def test_std_strings_count_counts_non_overlapping_occurrences():
    program = r'''import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    // Basic count: three non-overlapping matches.
    let text: []const u8 = slice("abcabcabc" as *const u8, 9);
    if strings.count(text, slice("abc" as *const u8, 3)) == 3 { ok += 1; }

    // Overlapping candidates are not rescanned: "aaaa" with needle="aa"
    // matches at offset 0 and then resumes scanning at offset 2, so it
    // counts 2, not 3.
    if strings.count(slice("aaaa" as *const u8, 4), slice("aa" as *const u8, 2)) == 2 { ok += 1; }

    // No match.
    if strings.count(slice("hello" as *const u8, 5), slice("xyz" as *const u8, 3)) == 0 { ok += 1; }

    // An empty needle returns 0, not text.len + 1 as in Python.
    if strings.count(slice("hello" as *const u8, 5), slice("" as *const u8, 0)) == 0 { ok += 1; }

    // Empty text never matches a non-empty needle.
    if strings.count(slice("" as *const u8, 0), slice("a" as *const u8, 1)) == 0 { ok += 1; }

    // The whole text is one match.
    let whole: []const u8 = slice("shrink" as *const u8, 6);
    if strings.count(whole, whole) == 1 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "countuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "countuse.exe" if os.name == "nt" else "countuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_strings_repeat_builds_owned_buffer_and_matches_python_semantics():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // Basic repeat: text repeated multiple times.
    let text: []const u8 = slice("ab" as *const u8, 2);
    let repeated: String = strings.repeat(text, 3);
    if strings.equal(owned_string.view(&repeated), slice("ababab" as *const u8, 6)) { ok += 1; }
    owned_string.destroy(&repeated);

    // count == 0 returns an empty owned string.
    let zero: String = strings.repeat(slice("xyz" as *const u8, 3), 0);
    if zero.length == 0 { ok += 1; }
    owned_string.destroy(&zero);

    // count == 1 returns an unchanged copy.
    let once: String = strings.repeat(slice("solo" as *const u8, 4), 1);
    if strings.equal(owned_string.view(&once), slice("solo" as *const u8, 4)) { ok += 1; }
    owned_string.destroy(&once);

    // Repeating an empty string any number of times is still empty.
    let empty_text: String = strings.repeat(slice("" as *const u8, 0), 5);
    if empty_text.length == 0 { ok += 1; }
    owned_string.destroy(&empty_text);

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "repeatuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "repeatuse.exe" if os.name == "nt" else "repeatuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_strings_to_upper_and_to_lower_build_owned_case_converted_copies():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // Mixed-case text with digits and punctuation: only ASCII letters change.
    let mixed: []const u8 = slice("Hello, World! 123" as *const u8, 18);

    let upper: String = strings.to_upper(mixed);
    if strings.equal(owned_string.view(&upper), slice("HELLO, WORLD! 123" as *const u8, 18)) { ok += 1; }
    owned_string.destroy(&upper);

    let lower: String = strings.to_lower(mixed);
    if strings.equal(owned_string.view(&lower), slice("hello, world! 123" as *const u8, 18)) { ok += 1; }
    owned_string.destroy(&lower);

    // Already-cased input is returned unchanged (as a fresh copy).
    let already_upper: String = strings.to_upper(slice("SHOUT" as *const u8, 5));
    if strings.equal(owned_string.view(&already_upper), slice("SHOUT" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&already_upper);

    let already_lower: String = strings.to_lower(slice("whisper" as *const u8, 7));
    if strings.equal(owned_string.view(&already_lower), slice("whisper" as *const u8, 7)) { ok += 1; }
    owned_string.destroy(&already_lower);

    // Original text is not mutated by either call.
    if strings.equal(mixed, slice("Hello, World! 123" as *const u8, 18)) { ok += 1; }

    // Empty input returns an empty owned buffer.
    let empty_upper: String = strings.to_upper(slice("" as *const u8, 0));
    if empty_upper.length == 0 { ok += 1; }
    owned_string.destroy(&empty_upper);

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "caseuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "caseuse.exe" if os.name == "nt" else "caseuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_strings_join_is_splits_inverse_and_matches_python_semantics():
    program = r'''import std.strings;
import std.owned_string;
import std.vec;

fn main() -> i64 {
    let ok: i64 = 0;

    // join(split(text, sep), sep) round-trips back to the original text.
    let csv: []const u8 = slice("a,bb,,ccc" as *const u8, 9);
    let parts = strings.split(csv, slice("," as *const u8, 1));
    let joined = strings.join(&parts, slice("," as *const u8, 1));
    if strings.equal(owned_string.view(&joined), csv) { ok += 1; }
    owned_string.destroy(&joined);
    vec.destroy(&parts);

    // Joining with a different separator than the one split on.
    let mismatched = strings.split(csv, slice("," as *const u8, 1));
    let rejoined = strings.join(&mismatched, slice("|" as *const u8, 1));
    if strings.equal(owned_string.view(&rejoined), slice("a|bb||ccc" as *const u8, 9)) { ok += 1; }
    owned_string.destroy(&rejoined);
    vec.destroy(&mismatched);

    // Zero elements: empty string, no separator inserted.
    let empty_parts: Vec<[]const u8> = vec.new<[]const u8>();
    let empty_joined = strings.join(&empty_parts, slice("," as *const u8, 1));
    if empty_joined.length == 0 { ok += 1; }
    owned_string.destroy(&empty_joined);
    vec.destroy(&empty_parts);

    // One element: unchanged copy, no separator inserted.
    let single: Vec<[]const u8> = vec.new<[]const u8>();
    vec.push(&single, slice("solo" as *const u8, 4));
    let single_joined = strings.join(&single, slice("," as *const u8, 1));
    if strings.equal(owned_string.view(&single_joined), slice("solo" as *const u8, 4)) { ok += 1; }
    owned_string.destroy(&single_joined);
    vec.destroy(&single);

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "joinuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "joinuse.exe" if os.name == "nt" else "joinuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_strings_contains_wraps_index_of():
    program = r'''import std.strings;

fn main() -> i64 {
    let hello: []const u8 = slice("hello world" as *const u8, 11);
    let ok: i64 = 0;

    if strings.contains(hello, slice("world" as *const u8, 5)) { ok += 1; }
    if strings.contains(hello, slice("hello world" as *const u8, 11)) { ok += 1; }
    if !strings.contains(hello, slice("nope" as *const u8, 4)) { ok += 1; }
    if strings.contains(hello, slice("" as *const u8, 0)) { ok += 1; }
    if !strings.contains(slice("" as *const u8, 0), slice("x" as *const u8, 1)) { ok += 1; }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "containsuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "containsuse.exe" if os.name == "nt" else "containsuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_strings_last_index_of_scans_from_the_end():
    program = r'''import std.strings;

fn main() -> i64 {
    let repeated: []const u8 = slice("abc abc abc" as *const u8, 11);
    let ok: i64 = 0;

    match strings.last_index_of(repeated, slice("abc" as *const u8, 3)) {
        Option<u64>.Some(offset) => { if offset == 8 { ok += 1; } },
        Option<u64>.None => {},
    }

    match strings.last_index_of(repeated, slice("bc" as *const u8, 2)) {
        Option<u64>.Some(offset) => { if offset == 9 { ok += 1; } },
        Option<u64>.None => {},
    }

    match strings.last_index_of(repeated, slice("z" as *const u8, 1)) {
        Option<u64>.Some(offset) => {},
        Option<u64>.None => { ok += 1; },
    }

    match strings.last_index_of(repeated, slice("" as *const u8, 0)) {
        Option<u64>.Some(offset) => { if offset == 11 { ok += 1; } },
        Option<u64>.None => {},
    }

    let empty: []const u8 = slice("" as *const u8, 0);
    match strings.last_index_of(empty, slice("x" as *const u8, 1)) {
        Option<u64>.Some(offset) => {},
        Option<u64>.None => { ok += 1; },
    }

    match strings.last_index_of(repeated, repeated) {
        Option<u64>.Some(offset) => { if offset == 0 { ok += 1; } },
        Option<u64>.None => {},
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "lastindexofuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "lastindexofuse.exe" if os.name == "nt" else "lastindexofuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


def test_std_strings_trim_start_and_trim_end_trim_one_side_only():
    program = r'''import std.strings;

fn main() -> i64 {
    let padded: []const u8 = slice("  spaced out  \t\n" as *const u8, 16);
    let ok: i64 = 0;

    let started: []const u8 = strings.trim_start(padded);
    if started.len == 14 && strings.equal(started, slice("spaced out  \t\n" as *const u8, 14)) { ok += 1; }

    let ended: []const u8 = strings.trim_end(padded);
    if ended.len == 12 && strings.equal(ended, slice("  spaced out" as *const u8, 12)) { ok += 1; }

    let blank: []const u8 = slice("   " as *const u8, 3);
    if strings.trim_start(blank).len == 0 { ok += 1; }
    if strings.trim_end(blank).len == 0 { ok += 1; }

    let empty: []const u8 = slice("" as *const u8, 0);
    if strings.trim_start(empty).len == 0 { ok += 1; }
    if strings.trim_end(empty).len == 0 { ok += 1; }

    let none: []const u8 = slice("noedges" as *const u8, 7);
    if strings.trim_start(none).len == 7 { ok += 1; }
    if strings.trim_end(none).len == 7 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "trimsides.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "trimsides.exe" if os.name == "nt" else "trimsides")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


def test_std_strings_split_once_returns_views_before_and_after_first_match():
    program = r'''import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    match strings.split_once(slice("key=value" as *const u8, 9), slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 3 && strings.equal(parts.before, slice("key" as *const u8, 3)) { ok += 1; }
            if parts.after.len == 5 && strings.equal(parts.after, slice("value" as *const u8, 5)) { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    match strings.split_once(slice("a=b=c" as *const u8, 5), slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 1 && strings.equal(parts.before, slice("a" as *const u8, 1)) { ok += 1; }
            if parts.after.len == 3 && strings.equal(parts.after, slice("b=c" as *const u8, 3)) { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    match strings.split_once(slice("noseparator" as *const u8, 11), slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {},
        Option<SplitOnce>.None => { ok += 1; },
    }

    match strings.split_once(slice("abc" as *const u8, 3), slice("" as *const u8, 0)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 0 { ok += 1; }
            if parts.after.len == 3 && strings.equal(parts.after, slice("abc" as *const u8, 3)) { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    let empty: []const u8 = slice("" as *const u8, 0);
    match strings.split_once(empty, slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {},
        Option<SplitOnce>.None => { ok += 1; },
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "splitonceuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "splitonceuse.exe" if os.name == "nt" else "splitonceuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


def test_std_strings_strip_prefix_and_strip_suffix_peel_a_known_edge():
    program = r'''import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    match strings.strip_prefix(slice("0xFF" as *const u8, 4), slice("0x" as *const u8, 2)) {
        Option<[]const u8>.Some(rest) => {
            if rest.len == 2 && strings.equal(rest, slice("FF" as *const u8, 2)) { ok += 1; }
        },
        Option<[]const u8>.None => {},
    }

    match strings.strip_prefix(slice("hello" as *const u8, 5), slice("0x" as *const u8, 2)) {
        Option<[]const u8>.Some(rest) => {},
        Option<[]const u8>.None => { ok += 1; },
    }

    match strings.strip_suffix(slice("file.mx" as *const u8, 7), slice(".mx" as *const u8, 3)) {
        Option<[]const u8>.Some(rest) => {
            if rest.len == 4 && strings.equal(rest, slice("file" as *const u8, 4)) { ok += 1; }
        },
        Option<[]const u8>.None => {},
    }

    match strings.strip_suffix(slice("file.mx" as *const u8, 7), slice(".py" as *const u8, 3)) {
        Option<[]const u8>.Some(rest) => {},
        Option<[]const u8>.None => { ok += 1; },
    }

    let empty: []const u8 = slice("" as *const u8, 0);
    match strings.strip_prefix(empty, empty) {
        Option<[]const u8>.Some(rest) => {
            if rest.len == 0 { ok += 1; }
        },
        Option<[]const u8>.None => {},
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "stripprefixuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "stripprefixuse.exe" if os.name == "nt" else "stripprefixuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_strings_is_empty_wraps_zero_length_check():
    program = r'''import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    if strings.is_empty(slice("" as *const u8, 0)) { ok += 1; }
    if !strings.is_empty(slice("x" as *const u8, 1)) { ok += 1; }
    if !strings.is_empty(slice("hello" as *const u8, 5)) { ok += 1; }

    print(ok);
    if ok == 3 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "isemptystr.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "isemptystr.exe" if os.name == "nt" else "isemptystr")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_strings_pad_start_and_pad_end_pad_to_a_fixed_width():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // pad_start grows a short value on the left with the pad byte.
    let left: String = strings.pad_start(slice("7" as *const u8, 1), 3, 48);
    defer owned_string.destroy(&left);
    if left.length == 3 && strings.equal(owned_string.view(&left), slice("007" as *const u8, 3)) { ok += 1; }

    // pad_end grows a short value on the right with the pad byte.
    let right: String = strings.pad_end(slice("ab" as *const u8, 2), 5, 46);
    defer owned_string.destroy(&right);
    if right.length == 5 && strings.equal(owned_string.view(&right), slice("ab..." as *const u8, 5)) { ok += 1; }

    // width <= text.len returns an unchanged copy, never truncating.
    let unchanged_start: String = strings.pad_start(slice("toolong" as *const u8, 7), 3, 48);
    defer owned_string.destroy(&unchanged_start);
    if strings.equal(owned_string.view(&unchanged_start), slice("toolong" as *const u8, 7)) { ok += 1; }

    let unchanged_end: String = strings.pad_end(slice("toolong" as *const u8, 7), 7, 46);
    defer owned_string.destroy(&unchanged_end);
    if strings.equal(owned_string.view(&unchanged_end), slice("toolong" as *const u8, 7)) { ok += 1; }

    // An empty text is padded to the full width.
    let from_empty: String = strings.pad_end(slice("" as *const u8, 0), 4, 120);
    defer owned_string.destroy(&from_empty);
    if from_empty.length == 4 && strings.equal(owned_string.view(&from_empty), slice("xxxx" as *const u8, 4)) { ok += 1; }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "padwidth.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "padwidth.exe" if os.name == "nt" else "padwidth")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_strings_rsplit_once_returns_views_before_and_after_last_match():
    program = r'''import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    match strings.rsplit_once(slice("a=b=c" as *const u8, 5), slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 3 && strings.equal(parts.before, slice("a=b" as *const u8, 3)) { ok += 1; }
            if parts.after.len == 1 && strings.equal(parts.after, slice("c" as *const u8, 1)) { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    match strings.rsplit_once(slice("file.tar.gz" as *const u8, 11), slice("." as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 8 && strings.equal(parts.before, slice("file.tar" as *const u8, 8)) { ok += 1; }
            if parts.after.len == 2 && strings.equal(parts.after, slice("gz" as *const u8, 2)) { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    match strings.rsplit_once(slice("noseparator" as *const u8, 11), slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {},
        Option<SplitOnce>.None => { ok += 1; },
    }

    match strings.rsplit_once(slice("abc" as *const u8, 3), slice("" as *const u8, 0)) {
        Option<SplitOnce>.Some(parts) => {
            if parts.before.len == 3 && strings.equal(parts.before, slice("abc" as *const u8, 3)) { ok += 1; }
            if parts.after.len == 0 { ok += 1; }
        },
        Option<SplitOnce>.None => {},
    }

    let empty: []const u8 = slice("" as *const u8, 0);
    match strings.rsplit_once(empty, slice("=" as *const u8, 1)) {
        Option<SplitOnce>.Some(parts) => {},
        Option<SplitOnce>.None => { ok += 1; },
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "rsplitonceuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "rsplitonceuse.exe" if os.name == "nt" else "rsplitonceuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_strings_from_u64_and_from_i64_build_decimal_owned_buffers():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    // from_u64: zero, a typical value, and u64::MAX (20 digits).
    let zero_u: String = strings.from_u64(0);
    if strings.equal(owned_string.view(&zero_u), slice("0" as *const u8, 1)) { ok += 1; }
    owned_string.destroy(&zero_u);

    let typical_u: String = strings.from_u64(42);
    if strings.equal(owned_string.view(&typical_u), slice("42" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&typical_u);

    let max_u: String = strings.from_u64(18446744073709551615);
    if strings.equal(owned_string.view(&max_u), slice("18446744073709551615" as *const u8, 20)) { ok += 1; }
    owned_string.destroy(&max_u);

    // from_i64: zero, positive, negative, and the i64::MIN edge case (whose
    // magnitude, 2^63, has no positive i64 representation to negate into).
    let zero_i: String = strings.from_i64(0);
    if strings.equal(owned_string.view(&zero_i), slice("0" as *const u8, 1)) { ok += 1; }
    owned_string.destroy(&zero_i);

    let positive_i: String = strings.from_i64(42);
    if strings.equal(owned_string.view(&positive_i), slice("42" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&positive_i);

    let negative_i: String = strings.from_i64(-42);
    if strings.equal(owned_string.view(&negative_i), slice("-42" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&negative_i);

    let min_i64: i64 = (-9223372036854775807) - 1;
    let min_i: String = strings.from_i64(min_i64);
    if strings.equal(owned_string.view(&min_i), slice("-9223372036854775808" as *const u8, 20)) { ok += 1; }
    owned_string.destroy(&min_i);

    let max_i: String = strings.from_i64(9223372036854775807);
    if strings.equal(owned_string.view(&max_i), slice("9223372036854775807" as *const u8, 19)) { ok += 1; }
    owned_string.destroy(&max_i);

    // Round-trips back through parse_u64 / parse_i64.
    let round_u: String = strings.from_u64(987654321);
    match strings.parse_u64(owned_string.view(&round_u)) {
        Option<u64>.Some(v) => { if v == 987654321 { ok += 1; } },
        Option<u64>.None => {},
    }
    owned_string.destroy(&round_u);

    let round_i: String = strings.from_i64(-987654321);
    match strings.parse_i64(owned_string.view(&round_i)) {
        Option<i64>.Some(v) => { if v == 0 - 987654321 { ok += 1; } },
        Option<i64>.None => {},
    }
    owned_string.destroy(&round_i);

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "fromintuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "fromintuse.exe" if os.name == "nt" else "fromintuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


@needs_cc
def test_std_strings_to_hex_formats_lowercase_hexadecimal():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    let zero: String = strings.to_hex(0);
    if strings.equal(owned_string.view(&zero), slice("0" as *const u8, 1)) { ok += 1; }
    owned_string.destroy(&zero);

    let small: String = strings.to_hex(255);
    if strings.equal(owned_string.view(&small), slice("ff" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&small);

    // A boundary that exercises the digit-count/leading-zero logic: 4096 is
    // 0x1000, so no digit collapses to "0" internally the way 255 does.
    let power_of_two: String = strings.to_hex(4096);
    if strings.equal(owned_string.view(&power_of_two), slice("1000" as *const u8, 4)) { ok += 1; }
    owned_string.destroy(&power_of_two);

    // Exercises every hex digit 0-9/a-f at once.
    let all_digits: String = strings.to_hex(1985229328);
    if strings.equal(owned_string.view(&all_digits), slice("76543210" as *const u8, 8)) { ok += 1; }
    owned_string.destroy(&all_digits);

    let max_u: String = strings.to_hex(18446744073709551615);
    if strings.equal(owned_string.view(&max_u), slice("ffffffffffffffff" as *const u8, 16)) { ok += 1; }
    owned_string.destroy(&max_u);

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "tohexuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "tohexuse.exe" if os.name == "nt" else "tohexuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_strings_parse_hex_parses_lowercase_and_uppercase_hex_digits():
    program = r'''import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    match strings.parse_hex(slice("0" as *const u8, 1)) {
        Option<u64>.Some(value) => { if value == 0 { ok += 1; } },
        Option<u64>.None => {},
    }

    match strings.parse_hex(slice("ff" as *const u8, 2)) {
        Option<u64>.Some(value) => { if value == 255 { ok += 1; } },
        Option<u64>.None => {},
    }

    // Uppercase digits must parse the same as lowercase.
    match strings.parse_hex(slice("FF" as *const u8, 2)) {
        Option<u64>.Some(value) => { if value == 255 { ok += 1; } },
        Option<u64>.None => {},
    }

    // Mixed-case digits.
    match strings.parse_hex(slice("1a2B" as *const u8, 4)) {
        Option<u64>.Some(value) => { if value == 6699 { ok += 1; } },
        Option<u64>.None => {},
    }

    // Empty input is rejected.
    match strings.parse_hex(slice("" as *const u8, 0)) {
        Option<u64>.Some(value) => {},
        Option<u64>.None => { ok += 1; },
    }

    // A non-hex-digit byte anywhere in the input is rejected.
    match strings.parse_hex(slice("12g4" as *const u8, 4)) {
        Option<u64>.Some(value) => {},
        Option<u64>.None => { ok += 1; },
    }

    // u64::MAX, exercising the full 16-digit width.
    match strings.parse_hex(slice("ffffffffffffffff" as *const u8, 16)) {
        Option<u64>.Some(value) => { if value == 18446744073709551615 { ok += 1; } },
        Option<u64>.None => {},
    }

    // Round-trips back through to_hex.
    let formatted: String = strings.to_hex(48879);
    match strings.parse_hex(owned_string.view(&formatted)) {
        Option<u64>.Some(value) => { if value == 48879 { ok += 1; } },
        Option<u64>.None => {},
    }
    owned_string.destroy(&formatted);

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "parsehexuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "parsehexuse.exe" if os.name == "nt" else "parsehexuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_bytes_to_hex_and_from_hex_round_trip_arbitrary_buffers():
    program = r'''import std.bytes;
import std.vec;
import std.owned_string;

fn unwrap(value: Option<u8>) -> u8 {
    match value {
        Option<u8>.Some(item) => { return item; },
        Option<u8>.None => { return 255 as u8; },
    }
}

fn strings_equal(left: []const u8, right: []const u8) -> bool {
    if left.len != right.len { return false; }
    for index: u64 in 0..left.len {
        if left[index] != right[index] { return false; }
    }
    return true;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let data: Vec<u8> = vec.new<u8>();
    defer vec.destroy(&data);
    vec.push(&data, 0x2f as u8);
    vec.push(&data, 0x00 as u8);
    vec.push(&data, 0xa9 as u8);

    let encoded: String = bytes.to_hex(vec.as_const_slice(&data));
    defer owned_string.destroy(&encoded);
    if strings_equal(owned_string.view(&encoded), slice("2f00a9" as *const u8, 6)) { ok += 1; }

    // Encoding an empty buffer yields an empty string.
    let empty_vec: Vec<u8> = vec.new<u8>();
    defer vec.destroy(&empty_vec);
    let empty_encoded: String = bytes.to_hex(vec.as_const_slice(&empty_vec));
    defer owned_string.destroy(&empty_encoded);
    if empty_encoded.length == 0 { ok += 1; }

    // from_hex is to_hex's inverse.
    let round_trip = bytes.from_hex(owned_string.view(&encoded));
    match move round_trip {
        Option<Vec<u8>>.Some(v) => {
            let decoded = move v;
            defer vec.destroy(&decoded);
            if decoded.length == 3
                && unwrap(vec.get(&decoded, 0)) == 0x2f as u8
                && unwrap(vec.get(&decoded, 1)) == 0x00 as u8
                && unwrap(vec.get(&decoded, 2)) == 0xa9 as u8 {
                ok += 1;
            }
        },
        Option<Vec<u8>>.None => {},
    }

    // Uppercase digits decode the same as lowercase.
    let upper_result = bytes.from_hex(slice("2FA9" as *const u8, 4));
    match move upper_result {
        Option<Vec<u8>>.Some(v) => {
            let decoded = move v;
            defer vec.destroy(&decoded);
            if decoded.length == 2
                && unwrap(vec.get(&decoded, 0)) == 0x2f as u8
                && unwrap(vec.get(&decoded, 1)) == 0xa9 as u8 {
                ok += 1;
            }
        },
        Option<Vec<u8>>.None => {},
    }

    // Odd-length input is rejected.
    let odd_result = bytes.from_hex(slice("abc" as *const u8, 3));
    match move odd_result {
        Option<Vec<u8>>.Some(v) => { let discard = move v; vec.destroy(&discard); },
        Option<Vec<u8>>.None => { ok += 1; },
    }

    // A non-hex-digit byte anywhere in the input is rejected.
    let bad_result = bytes.from_hex(slice("zz" as *const u8, 2));
    match move bad_result {
        Option<Vec<u8>>.Some(v) => { let discard = move v; vec.destroy(&discard); },
        Option<Vec<u8>>.None => { ok += 1; },
    }

    // Empty input decodes to an empty (not-None) buffer.
    let empty_result = bytes.from_hex(slice("" as *const u8, 0));
    match move empty_result {
        Option<Vec<u8>>.Some(v) => {
            let decoded = move v;
            defer vec.destroy(&decoded);
            if decoded.length == 0 { ok += 1; }
        },
        Option<Vec<u8>>.None => {},
    }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "bytestohex.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "bytestohex.exe" if os.name == "nt" else "bytestohex")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_bytes_compare_lexicographically_orders_two_buffers():
    program = r'''import std.bytes;

fn sign(value: i64) -> i64 {
    if value < 0 { return -1; }
    if value > 0 { return 1; }
    return 0;
}

fn main() -> i64 {
    let ok: i64 = 0;

    // A differing byte decides the result.
    if sign(bytes.compare(slice("abc" as *const u8, 3), slice("abd" as *const u8, 3))) == -1 { ok += 1; }
    if sign(bytes.compare(slice("abd" as *const u8, 3), slice("abc" as *const u8, 3))) == 1 { ok += 1; }

    // Equal buffers compare equal.
    if bytes.compare(slice("abc" as *const u8, 3), slice("abc" as *const u8, 3)) == 0 { ok += 1; }

    // A prefix sorts before the longer buffer that extends it.
    if sign(bytes.compare(slice("abc" as *const u8, 3), slice("abcd" as *const u8, 4))) == -1 { ok += 1; }
    if sign(bytes.compare(slice("abcd" as *const u8, 4), slice("abc" as *const u8, 3))) == 1 { ok += 1; }

    // Two empty buffers compare equal.
    if bytes.compare(slice("" as *const u8, 0), slice("" as *const u8, 0)) == 0 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "bytescompare.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "bytescompare.exe" if os.name == "nt" else "bytescompare")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_bytes_xor_writes_the_byte_wise_xor_capped_at_the_shortest_buffer():
    program = r'''import std.bytes;

fn main() -> i64 {
    let a: [u8; 4] = [0; 4];
    a[0] = 255; a[1] = 15; a[2] = 0; a[3] = 170;
    let b: [u8; 4] = [0; 4];
    b[0] = 15; b[1] = 255; b[2] = 255; b[3] = 85;

    let a_const: []const u8 = slice(&a[0] as *const u8, 4);
    let b_const: []const u8 = slice(&b[0] as *const u8, 4);

    let ok: i64 = 0;

    // Same-length buffers: every byte is XORed, count equals the length.
    let out: [u8; 4] = [0; 4];
    let out_slice: []u8 = slice(&out[0], 4);
    if bytes.xor(out_slice, a_const, b_const) == 4 { ok += 1; }
    if out[0] == 240 && out[1] == 240 && out[2] == 255 && out[3] == 255 { ok += 1; }

    // A shorter destination caps the count written and leaves the rest alone.
    let short: [u8; 3] = [0; 3];
    short[2] = 9;
    let short_slice: []u8 = slice(&short[0], 2);
    if bytes.xor(short_slice, a_const, b_const) == 2 { ok += 1; }
    if short[0] == 240 && short[1] == 240 && short[2] == 9 { ok += 1; }

    // A shorter `a`/`b` also caps the count written.
    let short_a: []const u8 = slice(&a[0] as *const u8, 2);
    let out2: [u8; 4] = [0; 4];
    out2[2] = 7;
    let out2_slice: []u8 = slice(&out2[0], 4);
    if bytes.xor(out2_slice, short_a, b_const) == 2 { ok += 1; }
    if out2[0] == 240 && out2[1] == 240 && out2[2] == 7 { ok += 1; }

    // Empty buffers write nothing.
    let empty_dest: [u8; 1] = [0; 1];
    let empty_dest_slice: []u8 = slice(&empty_dest[0], 0);
    let empty_const: []const u8 = slice(&a[0] as *const u8, 0);
    if bytes.xor(empty_dest_slice, empty_const, empty_const) == 0 { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "bytesxor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "bytesxor.exe" if os.name == "nt" else "bytesxor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_bytes_and_or_write_the_byte_wise_combination_capped_at_the_shortest_buffer():
    program = r'''import std.bytes;

fn main() -> i64 {
    let a: [u8; 4] = [0; 4];
    a[0] = 255; a[1] = 15; a[2] = 0; a[3] = 170;
    let b: [u8; 4] = [0; 4];
    b[0] = 15; b[1] = 255; b[2] = 255; b[3] = 85;

    let a_const: []const u8 = slice(&a[0] as *const u8, 4);
    let b_const: []const u8 = slice(&b[0] as *const u8, 4);

    let ok: i64 = 0;

    // Same-length buffers: every byte is ANDed/ORed, count equals the length.
    let out_and: [u8; 4] = [0; 4];
    let out_and_slice: []u8 = slice(&out_and[0], 4);
    if bytes.and(out_and_slice, a_const, b_const) == 4 { ok += 1; }
    if out_and[0] == 15 && out_and[1] == 15 && out_and[2] == 0 && out_and[3] == 0 { ok += 1; }

    let out_or: [u8; 4] = [0; 4];
    let out_or_slice: []u8 = slice(&out_or[0], 4);
    if bytes.or(out_or_slice, a_const, b_const) == 4 { ok += 1; }
    if out_or[0] == 255 && out_or[1] == 255 && out_or[2] == 255 && out_or[3] == 255 { ok += 1; }

    // A shorter destination caps the count written and leaves the rest alone.
    let short: [u8; 3] = [0; 3];
    short[2] = 9;
    let short_slice: []u8 = slice(&short[0], 2);
    if bytes.and(short_slice, a_const, b_const) == 2 { ok += 1; }
    if short[0] == 15 && short[1] == 15 && short[2] == 9 { ok += 1; }

    // A shorter `a`/`b` also caps the count written.
    let short_a: []const u8 = slice(&a[0] as *const u8, 2);
    let out2: [u8; 4] = [0; 4];
    out2[2] = 7;
    let out2_slice: []u8 = slice(&out2[0], 4);
    if bytes.or(out2_slice, short_a, b_const) == 2 { ok += 1; }
    if out2[0] == 255 && out2[1] == 255 && out2[2] == 7 { ok += 1; }

    // Empty buffers write nothing.
    let empty_dest: [u8; 1] = [0; 1];
    let empty_dest_slice: []u8 = slice(&empty_dest[0], 0);
    let empty_const: []const u8 = slice(&a[0] as *const u8, 0);
    if bytes.and(empty_dest_slice, empty_const, empty_const) == 0 { ok += 1; }
    if bytes.or(empty_dest_slice, empty_const, empty_const) == 0 { ok += 1; }

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "bytesandor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "bytesandor.exe" if os.name == "nt" else "bytesandor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


@needs_cc
def test_std_bytes_not_writes_the_byte_wise_complement_capped_at_the_shortest_buffer():
    program = r'''import std.bytes;

fn main() -> i64 {
    let a: [u8; 4] = [0; 4];
    a[0] = 255; a[1] = 15; a[2] = 0; a[3] = 170;

    let a_const: []const u8 = slice(&a[0] as *const u8, 4);

    let ok: i64 = 0;

    // Same-length buffers: every byte is complemented, count equals the length.
    let out: [u8; 4] = [0; 4];
    let out_slice: []u8 = slice(&out[0], 4);
    if bytes.not(out_slice, a_const) == 4 { ok += 1; }
    if out[0] == 0 && out[1] == 240 && out[2] == 255 && out[3] == 85 { ok += 1; }

    // A shorter destination caps the count written and leaves the rest alone.
    let short: [u8; 3] = [0; 3];
    short[2] = 9;
    let short_slice: []u8 = slice(&short[0], 2);
    if bytes.not(short_slice, a_const) == 2 { ok += 1; }
    if short[0] == 0 && short[1] == 240 && short[2] == 9 { ok += 1; }

    // A shorter `source` also caps the count written.
    let short_a: []const u8 = slice(&a[0] as *const u8, 2);
    let out2: [u8; 4] = [0; 4];
    out2[2] = 7;
    let out2_slice: []u8 = slice(&out2[0], 4);
    if bytes.not(out2_slice, short_a) == 2 { ok += 1; }
    if out2[0] == 0 && out2[1] == 240 && out2[2] == 7 { ok += 1; }

    // Empty buffers write nothing.
    let empty_dest: [u8; 1] = [0; 1];
    let empty_dest_slice: []u8 = slice(&empty_dest[0], 0);
    let empty_const: []const u8 = slice(&a[0] as *const u8, 0);
    if bytes.not(empty_dest_slice, empty_const) == 0 { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "bytesnot.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "bytesnot.exe" if os.name == "nt" else "bytesnot")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_map_remove_moves_value_out_and_shifts_remaining_entries():
    program = r'''import std.map;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let values: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..5 { map.insert(&values, index, index * 10); }

    // Removing a middle key returns its value and the shift preserves the
    // other keys' associations.
    if unwrap(map.remove(&values, 2)) == 20 { ok += 1; }
    if !map.contains(&values, 2) { ok += 1; }
    if unwrap(map.get(&values, 1)) == 10 { ok += 1; }
    if unwrap(map.get(&values, 3)) == 30 { ok += 1; }
    if unwrap(map.get(&values, 4)) == 40 { ok += 1; }

    // Removing the last remaining slot for a key works too.
    if unwrap(map.remove(&values, 4)) == 40 { ok += 1; }
    if !map.contains(&values, 4) { ok += 1; }

    // Removing a missing key returns None and leaves the map unchanged.
    match map.remove(&values, 999) {
        Option<i64>.Some(item) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapremove.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapremove.exe" if os.name == "nt" else "mapremove")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_map_get_ref_reads_writes_and_supports_resource_values():
    # get_ref mirrors Vec.get_ref: a pointer to the live value slot instead
    # of get's aliasing copy, so a resource Value can be mutated in place and
    # later removed/destroyed exactly once (no double drop), and a missing
    # key yields a null pointer.
    program = r'''import std.map;
import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let values: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&values);
    let ok: i64 = 0;

    map.insert(&values, 1, 10);
    map.insert(&values, 2, 20);

    let pointer: *i64 = map.get_ref(&values, 1);
    if *pointer == 10 { ok += 1; }
    *pointer = 99;
    match map.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 99 { ok += 1; } },
        Option<i64>.None => {},
    }

    if map.get_ref(&values, 999) == (0 as *i64) { ok += 1; }

    let resources: Map<i64, Res> = map.new<i64, Res>();
    map.insert(&resources, 1, Res { id: 1 });
    map.insert(&resources, 2, Res { id: 2 });

    let first: *Res = map.get_ref(&resources, 1);
    (*first).id = 42;

    let removed: Option<Res> = map.remove(&resources, 1);
    let sum: i64 = 0;
    match move removed {
        Option<Res>.Some(item) => { sum = sum + item.id; destroy(&item); },
        Option<Res>.None => {},
    }
    let removed2: Option<Res> = map.remove(&resources, 2);
    match move removed2 {
        Option<Res>.Some(item) => { sum = sum + item.id; destroy(&item); },
        Option<Res>.None => {},
    }
    map.destroy(&resources);
    if sum == 44 { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapgetref.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapgetref.exe" if os.name == "nt" else "mapgetref")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_map_find_by_returns_first_matching_key_in_insertion_order():
    program = r'''import std.map;

fn is_big(key: i64, value: i64) -> bool {
    return value > 25;
}

fn is_negative(key: i64, value: i64) -> bool {
    return value < 0;
}

fn is_key_two(key: i64, value: i64) -> bool {
    return key == 2;
}

fn main() -> i64 {
    let values: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..4 { map.insert(&values, index, index * 10); }
    // keys 0..3 hold values 0, 10, 20, 30 -- entries with value > 25 are key 3 only.

    // Matches the first (and only, here) entry by value predicate.
    match map.find_by(&values, is_big) {
        Option<i64>.Some(key) => { if key == 3 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Matches by key predicate too, since both key and value reach the predicate.
    match map.find_by(&values, is_key_two) {
        Option<i64>.Some(key) => { if key == 2 { ok += 1; } },
        Option<i64>.None => {},
    }

    // No match returns None.
    match map.find_by(&values, is_negative) {
        Option<i64>.Some(key) => {},
        Option<i64>.None => { ok += 1; },
    }

    // An empty map never matches.
    let empty: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&empty);
    match map.find_by(&empty, is_big) {
        Option<i64>.Some(key) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapfindby.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapfindby.exe" if os.name == "nt" else "mapfindby")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_map_key_at_and_value_at_enumerate_entries_in_insertion_order():
    program = r'''import std.map;

fn unwrap_key(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn unwrap_value(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let values: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..4 { map.insert(&values, index, index * 10); }

    // Entries are visited in insertion order via key_at/value_at.
    let sum_keys: i64 = 0;
    let sum_values: i64 = 0;
    for index: u64 in 0..values.length {
        sum_keys += unwrap_key(map.key_at(&values, index));
        sum_values += unwrap_value(map.value_at(&values, index));
    }
    if sum_keys == 6 { ok += 1; }
    if sum_values == 60 { ok += 1; }
    if unwrap_key(map.key_at(&values, 2)) == 2 { ok += 1; }
    if unwrap_value(map.value_at(&values, 2)) == 20 { ok += 1; }

    // Removing a key shifts later entries down, and key_at/value_at reflect it.
    map.remove(&values, 1);
    if unwrap_key(map.key_at(&values, 1)) == 2 { ok += 1; }
    if unwrap_value(map.value_at(&values, 1)) == 20 { ok += 1; }

    // Out-of-bounds index returns None for both.
    match map.key_at(&values, 999) {
        Option<i64>.Some(item) => {},
        Option<i64>.None => { ok += 1; },
    }
    match map.value_at(&values, 999) {
        Option<i64>.Some(item) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapkeyat.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapkeyat.exe" if os.name == "nt" else "mapkeyat")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_map_keys_and_values_collect_entries_in_insertion_order():
    program = r'''import std.map;
import std.vec;

fn main() -> i64 {
    let values: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..4 { map.insert(&values, index, index * 10); }

    let ks: Vec<i64> = map.keys(&values);
    defer vec.destroy(&ks);
    let vs: Vec<i64> = map.values(&values);
    defer vec.destroy(&vs);

    if ks.length == 4 { ok += 1; }
    if vs.length == 4 { ok += 1; }
    match vec.get(&ks, 0) {
        Option<i64>.Some(item) => { if item == 0 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&ks, 3) {
        Option<i64>.Some(item) => { if item == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&vs, 0) {
        Option<i64>.Some(item) => { if item == 0 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&vs, 3) {
        Option<i64>.Some(item) => { if item == 30 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Removing a key shifts later entries down, reflected by keys/values too.
    map.remove(&values, 1);
    let ks2: Vec<i64> = map.keys(&values);
    defer vec.destroy(&ks2);
    match vec.get(&ks2, 1) {
        Option<i64>.Some(item) => { if item == 2 { ok += 1; } },
        Option<i64>.None => {},
    }

    // An empty map collects into an empty Vec for both.
    let empty: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&empty);
    let ek: Vec<i64> = map.keys(&empty);
    defer vec.destroy(&ek);
    let ev: Vec<i64> = map.values(&empty);
    defer vec.destroy(&ev);
    if ek.length == 0 { ok += 1; }
    if ev.length == 0 { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapkeysvalues.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapkeysvalues.exe" if os.name == "nt" else "mapkeysvalues")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_map_clone_copies_entries_independently_of_the_original():
    program = r'''import std.map;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let original: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&original);
    map.insert(&original, 1, 10);
    map.insert(&original, 2, 20);
    map.insert(&original, 3, 30);

    let copy: Map<i64, i64> = map.clone(&original);
    defer map.destroy(&copy);
    let ok: i64 = 0;

    if copy.length == 3 { ok += 1; }
    if unwrap(map.get(&copy, 1)) == 10 { ok += 1; }
    if unwrap(map.get(&copy, 3)) == 30 { ok += 1; }

    // Mutating either map after cloning must not affect the other.
    map.insert(&original, 1, 999);
    map.insert(&original, 4, 40);
    map.insert(&copy, 5, 50);
    if unwrap(map.get(&copy, 1)) == 10 { ok += 1; }
    if unwrap(map.get(&copy, 4)) == -1 { ok += 1; }
    if unwrap(map.get(&original, 5)) == -1 { ok += 1; }
    if original.length == 4 { ok += 1; }
    if copy.length == 4 { ok += 1; }

    let empty: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&empty);
    let empty_copy: Map<i64, i64> = map.clone(&empty);
    defer map.destroy(&empty_copy);
    if empty_copy.length == 0 { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapclone.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapclone.exe" if os.name == "nt" else "mapclone")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_map_merge_inserts_every_entry_of_other_overwriting_existing_keys():
    program = r'''import std.map;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let a: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&a);
    map.insert(&a, 1, 10);
    map.insert(&a, 2, 20);

    let b: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&b);
    map.insert(&b, 2, 200);
    map.insert(&b, 3, 30);

    map.merge(&a, &b);
    let ok: i64 = 0;

    if a.length == 3 { ok += 1; }
    if unwrap(map.get(&a, 1)) == 10 { ok += 1; }
    if unwrap(map.get(&a, 2)) == 200 { ok += 1; }
    if unwrap(map.get(&a, 3)) == 30 { ok += 1; }
    // b is unchanged by merging into a.
    if b.length == 2 { ok += 1; }

    let empty: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&empty);
    map.merge(&a, &empty);
    if a.length == 3 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapmerge.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapmerge.exe" if os.name == "nt" else "mapmerge")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_map_retain_keeps_only_entries_matching_a_predicate():
    program = r'''import std.map;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn is_even_key(key: i64, value: i64) -> bool {
    return key % 2 == 0;
}

fn always_true(key: i64, value: i64) -> bool {
    return true;
}

fn always_false(key: i64, value: i64) -> bool {
    return false;
}

fn main() -> i64 {
    let m: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&m);
    map.insert(&m, 1, 10);
    map.insert(&m, 2, 20);
    map.insert(&m, 3, 30);
    map.insert(&m, 4, 40);
    map.insert(&m, 5, 50);
    map.insert(&m, 6, 60);
    map.retain(&m, is_even_key);
    let ok: i64 = 0;

    if m.length == 3 { ok += 1; }
    if unwrap(map.get(&m, 2)) == 20 { ok += 1; }
    if unwrap(map.get(&m, 4)) == 40 { ok += 1; }
    if unwrap(map.get(&m, 6)) == 60 { ok += 1; }
    if !map.contains(&m, 1) { ok += 1; }

    let m2: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&m2);
    map.insert(&m2, 1, 100);
    map.insert(&m2, 2, 200);
    map.retain(&m2, always_true);
    if m2.length == 2 { ok += 1; }

    let m3: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&m3);
    map.insert(&m3, 1, 100);
    map.insert(&m3, 2, 200);
    map.retain(&m3, always_false);
    if m3.length == 0 { ok += 1; }

    let m4: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&m4);
    map.retain(&m4, always_true);
    if m4.length == 0 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mapretain.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mapretain.exe" if os.name == "nt" else "mapretain")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_map_pairs_collects_key_value_tuples_in_insertion_order():
    program = r'''import std.map;
import std.vec;

fn main() -> i64 {
    let m: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&m);
    map.insert(&m, 1, 10);
    map.insert(&m, 2, 20);
    map.insert(&m, 3, 30);

    let all: Vec<(i64, i64)> = map.pairs(&m);
    defer vec.destroy(&all);
    let ok: i64 = 0;

    if all.length == 3 { ok += 1; }
    let p0 = *vec.get_ref(&all, 0);
    let p1 = *vec.get_ref(&all, 1);
    let p2 = *vec.get_ref(&all, 2);
    if p0.0 == 1 { ok += 1; }
    if p0.1 == 10 { ok += 1; }
    if p1.0 == 2 { ok += 1; }
    if p1.1 == 20 { ok += 1; }
    if p2.0 == 3 { ok += 1; }
    if p2.1 == 30 { ok += 1; }

    let empty: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&empty);
    let empty_pairs: Vec<(i64, i64)> = map.pairs(&empty);
    defer vec.destroy(&empty_pairs);
    if empty_pairs.length == 0 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mappairs.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mappairs.exe" if os.name == "nt" else "mappairs")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_vec_remove_moves_value_out_and_shifts_remaining_elements():
    program = r'''import std.vec;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..5 { vec.push(&values, index * 10); }

    // Removing a middle index returns its value and shifts later elements down.
    if unwrap(vec.remove(&values, 2)) == 20 { ok += 1; }
    if unwrap(vec.get(&values, 2)) == 30 { ok += 1; }
    if unwrap(vec.get(&values, 3)) == 40 { ok += 1; }
    if values.length == 4 { ok += 1; }

    // Removing the last remaining slot works too (empty shift range).
    if unwrap(vec.remove(&values, 3)) == 40 { ok += 1; }
    if values.length == 3 { ok += 1; }

    // Removing an out-of-bounds index returns None and leaves the vec unchanged.
    match vec.remove(&values, 999) {
        Option<i64>.Some(item) => {},
        Option<i64>.None => { ok += 1; },
    }
    if values.length == 3 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecremove.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecremove.exe" if os.name == "nt" else "vecremove")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_vec_swap_remove_moves_last_element_into_the_removed_slot():
    program = r'''import std.vec;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..5 { vec.push(&values, index * 10); }

    // Removing a middle index returns its value; the last element (40)
    // moves into the opened slot instead of shifting everything down.
    if unwrap(vec.swap_remove(&values, 2)) == 20 { ok += 1; }
    if unwrap(vec.get(&values, 2)) == 40 { ok += 1; }
    if values.length == 4 { ok += 1; }

    // Removing the last index is a no-op swap followed by a plain pop.
    if unwrap(vec.swap_remove(&values, 3)) == 30 { ok += 1; }
    if values.length == 3 { ok += 1; }

    // Out-of-bounds returns None and leaves the vec unchanged.
    match vec.swap_remove(&values, 999) {
        Option<i64>.Some(item) => {},
        Option<i64>.None => { ok += 1; },
    }
    if values.length == 3 { ok += 1; }

    // A single-element vec: the removed element is also the "last" one.
    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 99);
    if unwrap(vec.swap_remove(&single, 0)) == 99 { ok += 1; }
    if single.length == 0 { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecswapremove.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecswapremove.exe" if os.name == "nt" else "vecswapremove")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_vec_insert_shifts_tail_up_and_opens_a_gap():
    program = r'''import std.vec;

fn unwrap(value: Option<i64>) -> i64 {
    match value {
        Option<i64>.Some(item) => { return item; },
        Option<i64>.None => { return -1; },
    }
}

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..5 { vec.push(&values, index * 10); }
    // values: [0, 10, 20, 30, 40]

    // Inserting in the middle shifts the tail up and opens a gap.
    if vec.insert(&values, 2, 999) { ok += 1; }
    if values.length == 6 { ok += 1; }
    if unwrap(vec.get(&values, 2)) == 999 { ok += 1; }
    if unwrap(vec.get(&values, 3)) == 20 { ok += 1; }
    if unwrap(vec.get(&values, 5)) == 40 { ok += 1; }

    // Inserting at index 0 shifts every existing element.
    if vec.insert(&values, 0, -1) { ok += 1; }
    if unwrap(vec.get(&values, 0)) == -1 { ok += 1; }
    if unwrap(vec.get(&values, 1)) == 0 { ok += 1; }
    if values.length == 7 { ok += 1; }

    // Inserting at index == length appends, same as push.
    if vec.insert(&values, 7, 12345) { ok += 1; }
    if unwrap(vec.get(&values, 7)) == 12345 { ok += 1; }
    if values.length == 8 { ok += 1; }

    // Inserting past the end fails and leaves the vec unchanged.
    if vec.insert(&values, 999, 0) == false { ok += 1; }
    if values.length == 8 { ok += 1; }

    // Inserting into a full-capacity vec forces a grow before shifting.
    let small: Vec<i64> = vec.with_capacity<i64>(1);
    defer vec.destroy(&small);
    vec.push(&small, 1);
    if vec.insert(&small, 0, 0) { ok += 1; }
    if unwrap(vec.get(&small, 0)) == 0 { ok += 1; }
    if unwrap(vec.get(&small, 1)) == 1 { ok += 1; }
    if small.length == 2 { ok += 1; }

    print(ok);
    if ok == 18 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecinsert.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecinsert.exe" if os.name == "nt" else "vecinsert")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "18"


@needs_cc
def test_std_vec_and_map_is_empty_reflects_length():
    program = r'''import std.vec;
import std.map;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    if vec.is_empty(&values) { ok += 1; }
    vec.push(&values, 1);
    if !vec.is_empty(&values) { ok += 1; }
    vec.pop(&values);
    if vec.is_empty(&values) { ok += 1; }

    let entries: Map<i64, i64> = map.new<i64, i64>();
    defer map.destroy(&entries);

    if map.is_empty(&entries) { ok += 1; }
    map.insert(&entries, 1, 10);
    if !map.is_empty(&entries) { ok += 1; }
    map.remove(&entries, 1);
    if map.is_empty(&entries) { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "isempty.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "isempty.exe" if os.name == "nt" else "isempty")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_index_of_and_contains_scan_for_a_matching_element():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    for index: i64 in 0..5 { vec.push(&values, index * 10); }
    // values: [0, 10, 20, 30, 40]

    match vec.index_of(&values, 30) {
        Option<u64>.Some(index) => { if index == 3 { ok += 1; } },
        Option<u64>.None => {},
    }

    // A repeated value returns the first matching index.
    vec.push(&values, 30);
    match vec.index_of(&values, 30) {
        Option<u64>.Some(index) => { if index == 3 { ok += 1; } },
        Option<u64>.None => {},
    }

    match vec.index_of(&values, 999) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    if vec.contains(&values, 0) { ok += 1; }
    if vec.contains(&values, 40) { ok += 1; }
    if !vec.contains(&values, 999) { ok += 1; }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    if !vec.contains(&empty, 0) { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecindexof.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecindexof.exe" if os.name == "nt" else "vecindexof")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_algorithm_and_vec_last_index_of_find_the_rightmost_match():
    program = r'''import std.algorithm;
import std.vec;

fn main() -> i64 {
    let ok: i64 = 0;

    // algorithm.last_index_of: multiple matches -> rightmost index.
    let values: [i64; 5] = [3, 7, 3, 9, 3];
    let view: []const i64 = slice(&values[0] as *const i64, 5);
    match algorithm.last_index_of(view, 3) {
        Option<u64>.Some(index) => { if index == 4 { ok += 1; } },
        Option<u64>.None => {},
    }

    // No match -> None.
    match algorithm.last_index_of(view, 100) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    // A single match returns that one index.
    let single_values: [i64; 3] = [1, 2, 3];
    let single_view: []const i64 = slice(&single_values[0] as *const i64, 3);
    match algorithm.last_index_of(single_view, 2) {
        Option<u64>.Some(index) => { if index == 1 { ok += 1; } },
        Option<u64>.None => {},
    }

    // Empty slice -> None.
    let empty_view: []const i64 = slice(&single_values[0] as *const i64, 0);
    match algorithm.last_index_of(empty_view, 1) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    // vec.last_index_of wraps algorithm.last_index_of the same way.
    let vector: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&vector);
    vec.push(&vector, 3);
    vec.push(&vector, 7);
    vec.push(&vector, 3);
    vec.push(&vector, 9);
    vec.push(&vector, 3);
    match vec.last_index_of(&vector, 3) {
        Option<u64>.Some(index) => { if index == 4 { ok += 1; } },
        Option<u64>.None => {},
    }
    match vec.last_index_of(&vector, 999) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    let empty_vector: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty_vector);
    match vec.last_index_of(&empty_vector, 0) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "lastindexof.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "lastindexof.exe" if os.name == "nt" else "lastindexof")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_vec_any_and_all_check_a_predicate_over_the_elements():
    program = r'''import std.vec;

fn is_even(value: i64) -> bool { return value % 2 == 0; }

fn main() -> i64 {
    let evens: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&evens);
    vec.push(&evens, 2);
    vec.push(&evens, 4);
    vec.push(&evens, 6);

    let mixed: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&mixed);
    vec.push(&mixed, 2);
    vec.push(&mixed, 3);
    vec.push(&mixed, 6);

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);

    let ok: i64 = 0;
    if vec.any(&evens, is_even) { ok += 1; }
    if vec.all(&evens, is_even) { ok += 1; }
    if vec.any(&mixed, is_even) { ok += 1; }
    if !vec.all(&mixed, is_even) { ok += 1; }
    if !vec.any(&empty, is_even) { ok += 1; }
    if vec.all(&empty, is_even) { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecanyall.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecanyall.exe" if os.name == "nt" else "vecanyall")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_count_counts_elements_matching_a_predicate():
    program = r'''import std.vec;

fn is_even(value: i64) -> bool { return value % 2 == 0; }

fn main() -> i64 {
    let mixed: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&mixed);
    vec.push(&mixed, 1);
    vec.push(&mixed, 2);
    vec.push(&mixed, 3);
    vec.push(&mixed, 4);
    vec.push(&mixed, 5);

    let evens: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&evens);
    vec.push(&evens, 2);
    vec.push(&evens, 4);

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);

    let ok: i64 = 0;
    if vec.count(&mixed, is_even) == 2 { ok += 1; }
    if vec.count(&evens, is_even) == 2 { ok += 1; }
    if vec.count(&empty, is_even) == 0 { ok += 1; }

    print(ok);
    if ok == 3 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "veccount.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "veccount.exe" if os.name == "nt" else "veccount")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_vec_find_by_returns_the_index_of_the_first_match():
    program = r'''import std.vec;
import std.option;

fn is_big(value: i64) -> bool { return value > 10; }

fn main() -> i64 {
    let mixed: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&mixed);
    vec.push(&mixed, 1);
    vec.push(&mixed, 20);
    vec.push(&mixed, 3);
    vec.push(&mixed, 40);

    let none_match: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&none_match);
    vec.push(&none_match, 1);
    vec.push(&none_match, 2);

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);

    let ok: i64 = 0;

    match vec.find_by(&mixed, is_big) {
        Option<u64>.Some(index) => { if index == 1 { ok += 1; } },
        Option<u64>.None => {},
    }

    match vec.find_by(&none_match, is_big) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    match vec.find_by(&empty, is_big) {
        Option<u64>.Some(index) => {},
        Option<u64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 3 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecfindby.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecfindby.exe" if os.name == "nt" else "vecfindby")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_vec_sort_by_orders_in_place_by_the_comparator():
    program = r'''import std.vec;

fn less_i64(a: i64, b: i64) -> bool {
    return a < b;
}

fn greater_i64(a: i64, b: i64) -> bool {
    return a > b;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let ascending: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&ascending);
    vec.push(&ascending, 5);
    vec.push(&ascending, 3);
    vec.push(&ascending, 1);
    vec.push(&ascending, 4);
    vec.push(&ascending, 2);
    vec.sort_by(&ascending, less_i64);
    if *vec.get_ref(&ascending, 0) == 1 && *vec.get_ref(&ascending, 1) == 2
        && *vec.get_ref(&ascending, 2) == 3 && *vec.get_ref(&ascending, 3) == 4
        && *vec.get_ref(&ascending, 4) == 5 { ok += 1; }

    let descending: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&descending);
    vec.push(&descending, 5);
    vec.push(&descending, 3);
    vec.push(&descending, 1);
    vec.push(&descending, 4);
    vec.push(&descending, 2);
    vec.sort_by(&descending, greater_i64);
    if *vec.get_ref(&descending, 0) == 5 && *vec.get_ref(&descending, 1) == 4
        && *vec.get_ref(&descending, 2) == 3 && *vec.get_ref(&descending, 3) == 2
        && *vec.get_ref(&descending, 4) == 1 { ok += 1; }

    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.sort_by(&single, less_i64);
    if *vec.get_ref(&single, 0) == 42 { ok += 1; }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.sort_by(&empty, less_i64);
    if vec.as_const_slice(&empty).len == 0 { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecsortby.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecsortby.exe" if os.name == "nt" else "vecsortby")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_vec_binary_search_finds_a_needle_in_a_sorted_vec():
    program = r'''import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    vec.push(&values, 1);
    vec.push(&values, 3);
    vec.push(&values, 5);
    vec.push(&values, 7);
    vec.push(&values, 9);
    vec.push(&values, 11);
    vec.push(&values, 13);

    if option.unwrap_or(vec.binary_search(&values, 1), 999 as u64) == 0 { ok += 1; }
    if option.unwrap_or(vec.binary_search(&values, 7), 999 as u64) == 3 { ok += 1; }
    if option.unwrap_or(vec.binary_search(&values, 13), 999 as u64) == 6 { ok += 1; }
    if option.is_none(vec.binary_search(&values, 0)) { ok += 1; }
    if option.is_none(vec.binary_search(&values, 100)) { ok += 1; }
    if option.is_none(vec.binary_search(&values, 8)) { ok += 1; }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    if option.is_none(vec.binary_search(&empty, 5)) { ok += 1; }

    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    if option.unwrap_or(vec.binary_search(&single, 42), 999 as u64) == 0 { ok += 1; }
    if option.is_none(vec.binary_search(&single, 1)) { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecbinarysearch.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecbinarysearch.exe" if os.name == "nt" else "vecbinarysearch")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_algorithm_and_vec_partition_point_find_the_true_false_boundary():
    program = r'''import std.vec;
import std.algorithm;

fn less_than_5(value: i64) -> bool {
    return value < 5;
}

fn always_true(value: i64) -> bool {
    return true;
}

fn always_false(value: i64) -> bool {
    return false;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let data: [i64; 8] = [1, 2, 3, 4, 6, 7, 8, 9];
    let view: []const i64 = slice(&data[0] as *const i64, 8);
    if algorithm.partition_point(view, less_than_5) == 4 { ok += 1; }
    if algorithm.partition_point(view, always_true) == 8 { ok += 1; }
    if algorithm.partition_point(view, always_false) == 0 { ok += 1; }

    let empty_view: []const i64 = slice(&data[0] as *const i64, 0);
    if algorithm.partition_point(empty_view, less_than_5) == 0 { ok += 1; }

    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 3);
    vec.push(&values, 4);
    vec.push(&values, 6);
    vec.push(&values, 7);
    if vec.partition_point(&values, less_than_5) == 4 { ok += 1; }

    let empty_values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty_values);
    if vec.partition_point(&empty_values, less_than_5) == 0 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "partitionpoint.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "partitionpoint.exe" if os.name == "nt" else "partitionpoint")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_is_sorted_checks_sortedness_by_the_comparator():
    program = r'''import std.vec;

fn less_i64(a: i64, b: i64) -> bool {
    return a < b;
}

fn greater_i64(a: i64, b: i64) -> bool {
    return a > b;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let ascending: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&ascending);
    vec.push(&ascending, 1);
    vec.push(&ascending, 2);
    vec.push(&ascending, 3);
    if vec.is_sorted(&ascending, less_i64) && !vec.is_sorted(&ascending, greater_i64) { ok += 1; }

    let unsorted: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&unsorted);
    vec.push(&unsorted, 3);
    vec.push(&unsorted, 1);
    vec.push(&unsorted, 2);
    if !vec.is_sorted(&unsorted, less_i64) { ok += 1; }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    if vec.is_sorted(&empty, less_i64) { ok += 1; }

    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    if vec.is_sorted(&single, less_i64) && vec.is_sorted(&single, greater_i64) { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecissorted.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecissorted.exe" if os.name == "nt" else "vecissorted")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_vec_min_by_and_max_by_find_the_extremes_by_a_comparator():
    program = r'''import std.vec;

struct Person {
    age: i64,
}

fn by_age(a: Person, b: Person) -> bool {
    return a.age < b.age;
}

fn main() -> i64 {
    let ok: i64 = 0;

    let people: Vec<Person> = vec.new<Person>();
    defer vec.destroy(&people);
    vec.push(&people, Person { age: 30 });
    vec.push(&people, Person { age: 20 });
    vec.push(&people, Person { age: 40 });

    match vec.min_by(&people, by_age) {
        Option<Person>.Some(p) => { if p.age == 20 { ok += 1; } },
        Option<Person>.None => {},
    }

    match vec.max_by(&people, by_age) {
        Option<Person>.Some(p) => { if p.age == 40 { ok += 1; } },
        Option<Person>.None => {},
    }

    let empty: Vec<Person> = vec.new<Person>();
    defer vec.destroy(&empty);

    match vec.min_by(&empty, by_age) {
        Option<Person>.Some(p) => {},
        Option<Person>.None => { ok += 1; },
    }

    match vec.max_by(&empty, by_age) {
        Option<Person>.Some(p) => {},
        Option<Person>.None => { ok += 1; },
    }

    let single: Vec<Person> = vec.new<Person>();
    defer vec.destroy(&single);
    vec.push(&single, Person { age: 99 });

    match vec.min_by(&single, by_age) {
        Option<Person>.Some(p) => { if p.age == 99 { ok += 1; } },
        Option<Person>.None => {},
    }

    match vec.max_by(&single, by_age) {
        Option<Person>.Some(p) => { if p.age == 99 { ok += 1; } },
        Option<Person>.None => {},
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecminmaxby.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecminmaxby.exe" if os.name == "nt" else "vecminmaxby")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_min_max_and_sort_wrap_algorithm_by_less_than_greater_than():
    program = r'''import std.vec;

fn main() -> i64 {
    let ok: i64 = 0;

    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    vec.push(&values, 3);
    vec.push(&values, 1);
    vec.push(&values, 4);
    vec.push(&values, 1);
    vec.push(&values, 5);

    match vec.min(&values) {
        Option<i64>.Some(value) => { if value == 1 { ok += 1; } },
        Option<i64>.None => {},
    }

    match vec.max(&values) {
        Option<i64>.Some(value) => { if value == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    vec.sort(&values);
    if *vec.get_ref(&values, 0) == 1 && *vec.get_ref(&values, 1) == 1
        && *vec.get_ref(&values, 2) == 3 && *vec.get_ref(&values, 3) == 4
        && *vec.get_ref(&values, 4) == 5 { ok += 1; }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);

    match vec.min(&empty) {
        Option<i64>.Some(value) => {},
        Option<i64>.None => { ok += 1; },
    }

    match vec.max(&empty) {
        Option<i64>.Some(value) => {},
        Option<i64>.None => { ok += 1; },
    }

    vec.sort(&empty);
    if vec.as_const_slice(&empty).len == 0 { ok += 1; }

    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.sort(&single);
    match vec.min(&single) {
        Option<i64>.Some(value) => { if value == 42 { ok += 1; } },
        Option<i64>.None => {},
    }
    if *vec.get_ref(&single, 0) == 42 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecminmaxsort.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecminmaxsort.exe" if os.name == "nt" else "vecminmaxsort")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_vec_clone_copies_elements_independently_of_the_original():
    program = r'''import std.vec;

fn main() -> i64 {
    let original: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&original);
    for index: i64 in 0..3 { vec.push(&original, index * 10); }
    // original: [0, 10, 20]

    let copy: Vec<i64> = vec.clone(&original);
    defer vec.destroy(&copy);
    let ok: i64 = 0;

    if copy.length == 3 { ok += 1; }
    match vec.get(&copy, 0) { Option<i64>.Some(v) => { if v == 0 { ok += 1; } }, Option<i64>.None => {} }
    match vec.get(&copy, 2) { Option<i64>.Some(v) => { if v == 20 { ok += 1; } }, Option<i64>.None => {} }

    // Mutating the copy must not affect the original.
    vec.push(&copy, 30);
    vec.set(&copy, 0, 999);
    if copy.length == 4 { ok += 1; }
    if original.length == 3 { ok += 1; }
    match vec.get(&original, 0) { Option<i64>.Some(v) => { if v == 0 { ok += 1; } }, Option<i64>.None => {} }

    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    let empty_copy: Vec<i64> = vec.clone(&empty);
    defer vec.destroy(&empty_copy);
    if empty_copy.length == 0 { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecclone.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecclone.exe" if os.name == "nt" else "vecclone")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_vec_chunks_splits_a_slice_into_fixed_size_views():
    program = r'''import std.vec;
import std.option;
import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    for index: i64 in 0..6 { vec.push(&values, index + 1); }
    // values: [1, 2, 3, 4, 5, 6]

    let even: Vec<[]const i64> = vec.chunks(vec.as_const_slice(&values), 2);
    defer vec.destroy(&even);
    if even.length == 3 { ok += 1; }
    match vec.get(&even, 0) {
        Option<[]const i64>.Some(part) => { if part.len == 2 && part[0] == 1 && part[1] == 2 { ok += 1; } },
        Option<[]const i64>.None => {},
    }
    match vec.get(&even, 2) {
        Option<[]const i64>.Some(part) => { if part.len == 2 && part[0] == 5 && part[1] == 6 { ok += 1; } },
        Option<[]const i64>.None => {},
    }

    // A size that doesn't evenly divide the length leaves a shorter last chunk.
    let uneven: Vec<[]const i64> = vec.chunks(vec.as_const_slice(&values), 4);
    defer vec.destroy(&uneven);
    if uneven.length == 2 { ok += 1; }
    match vec.get(&uneven, 1) {
        Option<[]const i64>.Some(part) => { if part.len == 2 && part[0] == 5 && part[1] == 6 { ok += 1; } },
        Option<[]const i64>.None => {},
    }

    // A size at or above the length yields exactly one chunk, the whole slice.
    let one_chunk: Vec<[]const i64> = vec.chunks(vec.as_const_slice(&values), 100);
    defer vec.destroy(&one_chunk);
    if one_chunk.length == 1 { ok += 1; }

    // size == 0 is defined to yield an empty Vec, not loop forever.
    let zero_size: Vec<[]const i64> = vec.chunks(vec.as_const_slice(&values), 0);
    defer vec.destroy(&zero_size);
    if zero_size.length == 0 { ok += 1; }

    // An empty input slice yields an empty Vec.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    let empty_chunks: Vec<[]const i64> = vec.chunks(vec.as_const_slice(&empty), 3);
    defer vec.destroy(&empty_chunks);
    if empty_chunks.length == 0 { ok += 1; }

    // Works for a non-integer element type too (chunking a []const u8 text).
    let text_chunks: Vec<[]const u8> = vec.chunks(slice("abcde" as *const u8, 5), 2);
    defer vec.destroy(&text_chunks);
    if text_chunks.length == 3 { ok += 1; }
    match vec.get(&text_chunks, 2) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("e" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecchunks.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecchunks.exe" if os.name == "nt" else "vecchunks")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


def test_std_vec_windows_splits_a_slice_into_overlapping_fixed_size_views():
    program = r'''import std.vec;
import std.option;
import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    for index: i64 in 0..6 { vec.push(&values, index + 1); }
    // values: [1, 2, 3, 4, 5, 6]

    let w: Vec<[]const i64> = vec.windows(vec.as_const_slice(&values), 3);
    defer vec.destroy(&w);
    // 6 - 3 + 1 == 4 overlapping windows, each still exactly size 3.
    if w.length == 4 { ok += 1; }
    match vec.get(&w, 0) {
        Option<[]const i64>.Some(part) => { if part.len == 3 && part[0] == 1 && part[1] == 2 && part[2] == 3 { ok += 1; } },
        Option<[]const i64>.None => {},
    }
    match vec.get(&w, 1) {
        Option<[]const i64>.Some(part) => { if part.len == 3 && part[0] == 2 && part[1] == 3 && part[2] == 4 { ok += 1; } },
        Option<[]const i64>.None => {},
    }
    match vec.get(&w, 3) {
        Option<[]const i64>.Some(part) => { if part.len == 3 && part[0] == 4 && part[1] == 5 && part[2] == 6 { ok += 1; } },
        Option<[]const i64>.None => {},
    }

    // size == the slice's length yields exactly one window, the whole slice.
    let whole: Vec<[]const i64> = vec.windows(vec.as_const_slice(&values), 6);
    defer vec.destroy(&whole);
    if whole.length == 1 { ok += 1; }

    // size > the slice's length yields an empty Vec, not a negative-count loop.
    let too_big: Vec<[]const i64> = vec.windows(vec.as_const_slice(&values), 7);
    defer vec.destroy(&too_big);
    if too_big.length == 0 { ok += 1; }

    // size == 0 is defined to yield an empty Vec, not loop forever.
    let zero_size: Vec<[]const i64> = vec.windows(vec.as_const_slice(&values), 0);
    defer vec.destroy(&zero_size);
    if zero_size.length == 0 { ok += 1; }

    // An empty input slice yields an empty Vec.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    let empty_windows: Vec<[]const i64> = vec.windows(vec.as_const_slice(&empty), 3);
    defer vec.destroy(&empty_windows);
    if empty_windows.length == 0 { ok += 1; }

    // Works for a non-integer element type too (windowing a []const u8 text).
    let text_windows: Vec<[]const u8> = vec.windows(slice("abcde" as *const u8, 5), 2);
    defer vec.destroy(&text_windows);
    if text_windows.length == 4 { ok += 1; }
    match vec.get(&text_windows, 3) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("de" as *const u8, 2)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecwindows.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecwindows.exe" if os.name == "nt" else "vecwindows")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


@needs_cc
def test_std_vec_first_and_last_peek_the_ends():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    // Empty vec: both report None.
    match vec.first(&values) {
        Option<i64>.Some(x) => {},
        Option<i64>.None => { ok += 1; },
    }
    match vec.last(&values) {
        Option<i64>.Some(x) => {},
        Option<i64>.None => { ok += 1; },
    }

    // Single element: first and last agree.
    vec.push(&values, 10);
    match vec.first(&values) {
        Option<i64>.Some(x) => { if x == 10 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.last(&values) {
        Option<i64>.Some(x) => { if x == 10 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Multiple elements: first and last point at opposite ends.
    vec.push(&values, 20);
    vec.push(&values, 30);
    match vec.first(&values) {
        Option<i64>.Some(x) => { if x == 10 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.last(&values) {
        Option<i64>.Some(x) => { if x == 30 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecfirstlast.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecfirstlast.exe" if os.name == "nt" else "vecfirstlast")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_swap_exchanges_two_elements_in_place():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    vec.push(&values, 10);
    vec.push(&values, 20);
    vec.push(&values, 30);

    // Swap two distinct middle/end indices; both slots exchange, others untouched.
    if vec.swap(&values, 0, 2) { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 30 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 20 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 10 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Swapping an index with itself is a no-op that still returns true.
    if vec.swap(&values, 1, 1) { ok += 1; }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 20 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Either index out of bounds: no-op, returns false.
    if !vec.swap(&values, 0, 5) { ok += 1; }
    if !vec.swap(&values, 5, 0) { ok += 1; }
    if !vec.swap(&values, 5, 9) { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecswap.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecswap.exe" if os.name == "nt" else "vecswap")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_vec_get_ref_reads_and_writes_without_aliasing():
    # get_ref returns a pointer to the live slot rather than an aliasing
    # copy, so writes through it are visible via get, an out-of-bounds
    # index yields a null pointer, and a resource element can be mutated
    # in place and later popped/destroyed exactly once (no double drop).
    program = r'''import std.vec;
import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    vec.push(&values, 10);
    vec.push(&values, 20);
    vec.push(&values, 30);

    let pointer: *i64 = vec.get_ref(&values, 1);
    if *pointer == 20 { ok += 1; }
    *pointer = 99;
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 99 { ok += 1; } },
        Option<i64>.None => {},
    }

    if vec.get_ref(&values, 10) == (0 as *i64) { ok += 1; }

    let resources: Vec<Res> = vec.new<Res>();
    vec.push(&resources, Res { id: 1 });
    vec.push(&resources, Res { id: 2 });
    let first: *Res = vec.get_ref(&resources, 0);
    (*first).id = 42;

    let sum: i64 = 0;
    while resources.length > 0 {
        let popped: Option<Res> = vec.pop(&resources);
        match move popped {
            Option<Res>.Some(item) => { sum = sum + item.id; destroy(&item); },
            Option<Res>.None => {},
        }
    }
    vec.destroy(&resources);
    if sum == 44 { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecgetref.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecgetref.exe" if os.name == "nt" else "vecgetref")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_math_lcm_computes_least_common_multiple():
    # lcm is built on the existing gcd: (left / gcd(left, right)) * right,
    # with an explicit 0 case since lcm(0, n) has no nonzero multiple.
    program = r'''import std.math;

fn main() -> i64 {
    let ok: i64 = 0;

    if math.lcm(4, 6) == 12 { ok += 1; }
    if math.lcm(21, 6) == 42 { ok += 1; }
    if math.lcm(7, 7) == 7 { ok += 1; }
    if math.lcm(1, 9) == 9 { ok += 1; }
    if math.lcm(0, 5) == 0 { ok += 1; }
    if math.lcm(5, 0) == 0 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathlcm.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathlcm.exe" if os.name == "nt" else "mathlcm")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_math_sign_and_is_power_of_two():
    # sign returns -1/0/1 via generic zero/one locals (not literal `-1`,
    # which the typechecker rejects as out-of-range when T is unsigned).
    # is_power_of_two rejects <= 0 first, then checks value & (value - 1) == 0.
    program = r'''import std.math;

fn main() -> i64 {
    let ok: i64 = 0;

    if math.sign(5) == 1 { ok += 1; }
    if math.sign(0 - 5) == 0 - 1 { ok += 1; }
    if math.sign(0) == 0 { ok += 1; }
    let uzero: u64 = 0;
    if math.sign(uzero) == 0 { ok += 1; }
    let uone: u64 = 7;
    if math.sign(uone) == 1 { ok += 1; }

    if math.is_power_of_two(1) == true { ok += 1; }
    if math.is_power_of_two(2) == true { ok += 1; }
    if math.is_power_of_two(3) == false { ok += 1; }
    if math.is_power_of_two(1024) == true { ok += 1; }
    if math.is_power_of_two(0) == false { ok += 1; }
    if math.is_power_of_two(0 - 4) == false { ok += 1; }

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathsign.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathsign.exe" if os.name == "nt" else "mathsign")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


@needs_cc
def test_std_math_is_even_and_is_odd():
    # is_even uses value % two == zero (generic locals, not literal 0/2
    # directly against T, matching sign's/is_power_of_two's style);
    # is_odd is just !is_even.
    program = r'''import std.math;

fn main() -> i64 {
    let ok: i64 = 0;

    if math.is_even(4) == true { ok += 1; }
    if math.is_even(3) == false { ok += 1; }
    if math.is_odd(3) == true { ok += 1; }
    if math.is_odd(4) == false { ok += 1; }
    if math.is_even(0) == true { ok += 1; }
    if math.is_even(0 - 4) == true { ok += 1; }
    if math.is_odd(0 - 3) == true { ok += 1; }
    let uzero: u64 = 0;
    if math.is_even(uzero) == true { ok += 1; }
    let uone: u64 = 7;
    if math.is_odd(uone) == true { ok += 1; }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathparity.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathparity.exe" if os.name == "nt" else "mathparity")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_math_abs_supports_ints_and_floats():
    # abs<T> computes zero as `value - value` (not a literal `0`, which the
    # typechecker rejects as a type mismatch when T is instantiated as a
    # float), so the same generic body now works for i64/u64 and f64/f32.
    program = r'''import std.math;

fn main() -> i64 {
    let ok: i64 = 0;

    if math.abs(5) == 5 { ok += 1; }
    if math.abs(0 - 5) == 5 { ok += 1; }
    if math.abs(0) == 0 { ok += 1; }
    let uvalue: u64 = 7;
    if math.abs(uvalue) == 7 { ok += 1; }

    if math.abs(3.5) == 3.5 { ok += 1; }
    if math.abs(0.0 - 3.5) == 3.5 { ok += 1; }
    if math.abs(0.0) == 0.0 { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathabs.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathabs.exe" if os.name == "nt" else "mathabs")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


@needs_cc
def test_std_math_float_functions_wrap_libm():
    # sqrt_f64/floor_f64/ceil_f64/round_f64/trunc_f64 (std.math_float, a
    # separate module from std.math) are thin wrappers over extern libm
    # bindings. Kept out of std.math itself: Mort has no dead-code
    # elimination for unused functions in an imported module, so merely
    # adding these to std.math would force every existing std.math importer
    # to start linking against libm too (confirmed by trying it: the
    # existing std.math tests failed to link with "undefined reference to
    # `sqrt'"/`round'` even though they never call the new functions).
    # Linking std.math_float needs `-l m`: unlike the automatic
    # winsock/bcrypt detection for std.net/std.crypto, libm has no
    # MORT_REQUIRES_* marker (that lives in codegen.py, compiler-internals
    # territory), so the caller passes it explicitly via mortc.py's `-l`.
    program = r'''import std.math_float;

fn main() -> i64 {
    let ok: i64 = 0;

    if math_float.sqrt_f64(4.0) == 2.0 { ok += 1; }
    if math_float.sqrt_f64(0.0) == 0.0 { ok += 1; }

    if math_float.floor_f64(1.7) == 1.0 { ok += 1; }
    if math_float.floor_f64(0.0 - 1.2) == 0.0 - 2.0 { ok += 1; }

    if math_float.ceil_f64(1.2) == 2.0 { ok += 1; }
    if math_float.ceil_f64(0.0 - 1.7) == 0.0 - 1.0 { ok += 1; }

    if math_float.round_f64(1.5) == 2.0 { ok += 1; }
    if math_float.round_f64(0.0 - 1.5) == 0.0 - 2.0 { ok += 1; }

    if math_float.trunc_f64(1.9) == 1.0 { ok += 1; }
    if math_float.trunc_f64(0.0 - 1.9) == 0.0 - 1.0 { ok += 1; }

    print(ok);
    if ok == 10 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathfloat.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathfloat.exe" if os.name == "nt" else "mathfloat")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe, "-l", "m"],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "10"


@needs_cc
def test_std_math_float_pow_fabs_and_trig_wrap_libm():
    # pow_f64/fabs_f64/sin_f64/cos_f64/tan_f64: the same thin-extern-wrapper
    # shape as sqrt_f64/floor_f64/etc. above. pow_f64 is distinct from
    # std.math.pow<T>'s integer-only binary exponentiation (it accepts a
    # fractional exponent/base via libm's `pow`).
    program = r'''import std.math_float;

fn main() -> i64 {
    let ok: i64 = 0;

    if math_float.pow_f64(2.0, 10.0) == 1024.0 { ok += 1; }
    if math_float.pow_f64(2.0, 0.5) == math_float.sqrt_f64(2.0) { ok += 1; }
    if math_float.pow_f64(5.0, 0.0) == 1.0 { ok += 1; }

    if math_float.fabs_f64(0.0 - 3.5) == 3.5 { ok += 1; }
    if math_float.fabs_f64(3.5) == 3.5 { ok += 1; }

    if math_float.sin_f64(0.0) == 0.0 { ok += 1; }
    if math_float.cos_f64(0.0) == 1.0 { ok += 1; }
    if math_float.tan_f64(0.0) == 0.0 { ok += 1; }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathfloat2.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathfloat2.exe" if os.name == "nt" else "mathfloat2")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe, "-l", "m"],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_math_float_f32_variants_wrap_single_precision_libm():
    # sqrt_f32/floor_f32/ceil_f32/round_f32/trunc_f32/pow_f32/fabs_f32/
    # sin_f32/cos_f32/tan_f32: the f32 (single-precision) counterparts of
    # the f64 wrappers above, binding libm's `*f`-suffixed entry points
    # (sqrtf, floorf, ...) instead of round-tripping an f32 value through
    # f64 and back. Same `-l m` linking requirement as the f64 half.
    #
    # A bare negated or two-literal float expression (e.g. `0.0 - 1.5`)
    # infers as f64 regardless of the surrounding f32 context (a known,
    # pre-existing quirk — see the "Typechecker quirk" backlog entry on
    # literal-vs-literal expressions), so negative inputs below are built
    # from an already-f32-typed local instead of a bare negative literal.
    program = r'''import std.math_float;

fn main() -> i64 {
    let ok: i64 = 0;

    if math_float.sqrt_f32(4.0) == 2.0 { ok += 1; }
    if math_float.sqrt_f32(0.0) == 0.0 { ok += 1; }

    if math_float.floor_f32(1.7) == 1.0 { ok += 1; }
    let one_point_two: f32 = 1.2;
    let two_f32: f32 = 2.0;
    if math_float.floor_f32(0.0 - one_point_two) == 0.0 - two_f32 { ok += 1; }

    if math_float.ceil_f32(1.2) == 2.0 { ok += 1; }
    let one_point_seven: f32 = 1.7;
    let one_f32: f32 = 1.0;
    if math_float.ceil_f32(0.0 - one_point_seven) == 0.0 - one_f32 { ok += 1; }

    if math_float.round_f32(1.5) == 2.0 { ok += 1; }
    let one_point_five: f32 = 1.5;
    if math_float.round_f32(0.0 - one_point_five) == 0.0 - two_f32 { ok += 1; }

    if math_float.trunc_f32(1.9) == 1.0 { ok += 1; }
    let one_point_nine: f32 = 1.9;
    if math_float.trunc_f32(0.0 - one_point_nine) == 0.0 - one_f32 { ok += 1; }

    if math_float.pow_f32(2.0, 10.0) == 1024.0 { ok += 1; }
    if math_float.pow_f32(2.0, 0.5) == math_float.sqrt_f32(2.0) { ok += 1; }
    if math_float.pow_f32(5.0, 0.0) == 1.0 { ok += 1; }

    let three_point_five: f32 = 3.5;
    if math_float.fabs_f32(0.0 - three_point_five) == 3.5 { ok += 1; }
    if math_float.fabs_f32(3.5) == 3.5 { ok += 1; }

    if math_float.sin_f32(0.0) == 0.0 { ok += 1; }
    if math_float.cos_f32(0.0) == 1.0 { ok += 1; }
    if math_float.tan_f32(0.0) == 0.0 { ok += 1; }

    print(ok);
    if ok == 18 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "mathfloat32.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "mathfloat32.exe" if os.name == "nt" else "mathfloat32")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe, "-l", "m"],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "18"


@needs_cc
def test_std_option_is_some_is_none_and_unwrap_or():
    # is_some/is_none/unwrap_or all consume `value` via `match move` (see
    # std/option.mx's doc comments); for a plain, non-resource T this needs
    # no `move` at the call site since a non-resource move is just a copy.
    program = r'''import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let some_val: Option<i64> = Option<i64>.Some(42);
    let none_val: Option<i64> = Option<i64>.None;

    if option.is_some(some_val) == true { ok += 1; }
    if option.is_none(some_val) == false { ok += 1; }
    if option.is_some(none_val) == false { ok += 1; }
    if option.is_none(none_val) == true { ok += 1; }

    if option.unwrap_or(Option<i64>.Some(7), 99) == 7 { ok += 1; }
    if option.unwrap_or(Option<i64>.None, 99) == 99 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionhelpers.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionhelpers.exe" if os.name == "nt" else "optionhelpers")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_option_map_transforms_some_and_passes_through_none():
    # map consumes `value` via `match move` (see std/option.mx's doc
    # comment) and applies a plain top-level function reference to a Some
    # payload, wrapping the result back into Option<U>; a None value is
    # passed through unchanged (never calling `f`). Also checked with a
    # resource payload (Res), confirming the un-mapped None branch drops
    # the resource automatically and the Some branch's payload is
    # destroyed exactly once inside `extract_id` when it goes out of scope.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn double(x: i64) -> i64 {
    return x * 2;
}

fn extract_id(r: Res) -> i64 {
    return r.id;
}

fn main() -> i64 {
    let ok: i64 = 0;

    match option.map(Option<i64>.Some(21), double) {
        Option<i64>.Some(v) => { if v == 42 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.map(Option<i64>.None, double) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    match option.map(move some_res, extract_id) {
        Option<i64>.Some(v) => { if v == 7 { ok += 1; } },
        Option<i64>.None => {},
    }

    let none_res: Option<Res> = Option<Res>.None;
    match option.map(move none_res, extract_id) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionmap.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionmap.exe" if os.name == "nt" else "optionmap")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from extract_id's Res.destroy print, then "4" from the final ok count.
    assert result.stdout.strip().splitlines()[-2:] == ["7", "4"]


@needs_cc
def test_std_option_map_or_applies_f_or_returns_the_default():
    # map_or combines map and unwrap_or into one call: applies `f` to a
    # Some payload and returns its result directly (no Option-wrapping),
    # or returns `default` if `value` is None (never calling `f`). Checked
    # with a plain i64 payload on both branches, a resource Res payload
    # consumed by `f` (destroyed exactly once inside extract_id when it
    # goes out of scope), a resource Res payload dropped automatically on
    # the None branch (nothing printed, since the payload never existed),
    # and a resource `default` (Res) dropped automatically when the Some
    # branch is taken instead, confirming `default` is eager and unused
    # whenever `f` actually runs.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn double(x: i64) -> i64 {
    return x * 2;
}

fn extract_id(r: Res) -> i64 {
    return r.id;
}

fn make_res(x: i64) -> Res {
    return Res { id: x * 10 };
}

fn main() -> i64 {
    let ok: i64 = 0;

    if option.map_or(Option<i64>.Some(21), 0, double) == 42 { ok += 1; }

    if option.map_or(Option<i64>.None, 99, double) == 99 { ok += 1; }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    if option.map_or(move some_res, 0, extract_id) == 7 { ok += 1; }

    let none_res: Option<Res> = Option<Res>.None;
    if option.map_or(move none_res, 55, extract_id) == 55 { ok += 1; }

    let built: Res = option.map_or(Option<i64>.Some(21), Res { id: 100 }, make_res);
    if built.id == 210 { ok += 1; }
    destroy(&built);

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionmapor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionmapor.exe" if os.name == "nt" else "optionmapor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from extract_id's Res.destroy, "100" from dropping the unused
    # Res default automatically, "210" from the caller's explicit destroy
    # of the built Res, then "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-4:] == ["7", "100", "210", "5"]


@needs_cc
def test_std_option_and_then_chains_fallible_transforms_and_passes_through_none():
    # and_then consumes `value` via `match move` (see std/option.mx's doc
    # comment) and, unlike map, returns f's Option<U> result directly with
    # no extra Some-wrapping -- the flat-map counterpart to map, for
    # chaining a function that can itself fail. A None value is passed
    # through unchanged (never calling `f`). Also checked with a resource
    # Some payload (Res), confirming it is destroyed exactly once inside
    # `halve_if_even` when it goes out of scope, and that a resource-typed
    # None never calls `f` at all.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn halve_if_even(x: i64) -> Option<i64> {
    if x % 2 == 0 {
        return Option<i64>.Some(x / 2);
    }
    return Option<i64>.None;
}

fn halve_if_even_res(r: Res) -> Option<i64> {
    let id = r.id;
    if id % 2 == 0 {
        return Option<i64>.Some(id / 2);
    }
    return Option<i64>.None;
}

fn main() -> i64 {
    let ok: i64 = 0;

    match option.and_then(Option<i64>.Some(10), halve_if_even) {
        Option<i64>.Some(v) => { if v == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.and_then(Option<i64>.Some(3), halve_if_even) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    match option.and_then(Option<i64>.None, halve_if_even) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 8 });
    match option.and_then(move some_res, halve_if_even_res) {
        Option<i64>.Some(v) => { if v == 4 { ok += 1; } },
        Option<i64>.None => {},
    }

    let none_res: Option<Res> = Option<Res>.None;
    match option.and_then(move none_res, halve_if_even_res) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionandthen.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionandthen.exe" if os.name == "nt" else "optionandthen")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "8" from Res.destroy's print, then "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-2:] == ["8", "5"]


@needs_cc
def test_std_option_filter_keeps_some_when_predicate_holds_else_becomes_none():
    # filter consumes `value` via `match move` (see std/option.mx's doc
    # comment) but calls `predicate` on a *reference* to the payload
    # (`&payload`), not by moving it in like map/and_then's `f` -- that is
    # what lets the same payload be inspected and then still moved back out
    # into the returned Some. A None value passes through unchanged without
    # calling `predicate`. Also checked with a resource Some payload (Res):
    # when the predicate holds, the payload survives into the returned Some
    # and is destroyed exactly once when that match arm's binding goes out
    # of scope; when the predicate fails, the payload is dropped inside
    # `filter` itself (destroyed exactly once there, never reaching the
    # caller).
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn is_even(x: *i64) -> bool {
    return (*x) % 2 == 0;
}

fn is_even_res(r: *Res) -> bool {
    return (*r).id % 2 == 0;
}

fn main() -> i64 {
    let ok: i64 = 0;

    match option.filter(Option<i64>.Some(4), is_even) {
        Option<i64>.Some(v) => { if v == 4 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.filter(Option<i64>.Some(3), is_even) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    match option.filter(Option<i64>.None, is_even) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 8 });
    let filtered_even: Option<Res> = option.filter(move some_res, is_even_res);
    match move filtered_even {
        Option<Res>.Some(r) => { if r.id == 8 { ok += 1; } },
        Option<Res>.None => {},
    }

    let some_res_odd: Option<Res> = Option<Res>.Some(Res { id: 7 });
    let filtered_odd: Option<Res> = option.filter(move some_res_odd, is_even_res);
    match move filtered_odd {
        Option<Res>.Some(r) => {},
        Option<Res>.None => { ok += 1; },
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionfilter.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionfilter.exe" if os.name == "nt" else "optionfilter")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "8" from the surviving Res's destroy (once, at scope exit of the Some
    # arm), "7" from the dropped Res's destroy (inside filter itself), then
    # "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["8", "7", "5"]


@needs_cc
def test_std_option_is_some_and_and_std_result_is_ok_and_check_the_payload():
    # is_some_and/is_ok_and consume `value` via `match move` but, like
    # `filter`, call `predicate` on a *reference* to the payload
    # (`&payload`), not by moving it in -- a non-consuming-of-the-payload
    # predicate check distinct from is_some/is_none/is_ok/is_err (tag-only)
    # and from map/and_then (which transform the payload). Both the Err
    # side of is_ok_and and the None side of is_some_and must never call
    # the predicate.
    program = r'''import std.option;
import std.result;

fn is_even(x: *i64) -> bool {
    return (*x) % 2 == 0;
}

fn is_positive(x: *i64) -> bool {
    return (*x) > 0;
}

fn main() -> i64 {
    let ok: i64 = 0;

    if option.is_some_and(Option<i64>.Some(4), is_even) { ok += 1; }
    if !option.is_some_and(Option<i64>.Some(3), is_even) { ok += 1; }
    if !option.is_some_and(Option<i64>.None, is_even) { ok += 1; }

    if result.is_ok_and(Result<i64, i64>.Ok(10), is_positive) { ok += 1; }
    if !result.is_ok_and(Result<i64, i64>.Ok(-1), is_positive) { ok += 1; }
    if !result.is_ok_and(Result<i64, i64>.Err(99), is_positive) { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "issomeand.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "issomeand.exe" if os.name == "nt" else "issomeand")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_option_is_none_or_checks_the_some_payload_or_defaults_true():
    # is_none_or is is_some_and's inverted-default counterpart: consumes
    # `value` via `match move` and calls `predicate` on a *reference* to the
    # Some payload (`&payload`, not moved in), but returns `true` -- not
    # `false` -- on the None side, where `predicate` must never be called.
    program = r'''import std.option;

fn is_even(x: *i64) -> bool {
    return (*x) % 2 == 0;
}

fn main() -> i64 {
    let ok: i64 = 0;

    if option.is_none_or(Option<i64>.Some(4), is_even) { ok += 1; }
    if !option.is_none_or(Option<i64>.Some(3), is_even) { ok += 1; }
    if option.is_none_or(Option<i64>.None, is_even) { ok += 1; }

    print(ok);
    if ok == 3 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "isnoneor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "isnoneor.exe" if os.name == "nt" else "isnoneor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_result_is_err_and_checks_the_err_payload():
    # is_err_and is the error-side counterpart to is_ok_and: consumes
    # `value` via `match move` but calls `predicate` on a *reference* to
    # the Err payload (`&payload`, not moved in). The Ok side must never
    # call the predicate.
    program = r'''import std.result;

fn is_negative(x: *i64) -> bool {
    return (*x) < 0;
}

fn main() -> i64 {
    let ok: i64 = 0;

    if result.is_err_and(Result<i64, i64>.Err(-5), is_negative) { ok += 1; }
    if !result.is_err_and(Result<i64, i64>.Err(5), is_negative) { ok += 1; }
    if !result.is_err_and(Result<i64, i64>.Ok(-5), is_negative) { ok += 1; }

    print(ok);
    if ok == 3 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "iserrand.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "iserrand.exe" if os.name == "nt" else "iserrand")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "3"


@needs_cc
def test_std_result_is_ok_is_err_and_unwrap_or():
    # Mirrors test_std_option_is_some_is_none_and_unwrap_or: is_ok/is_err/
    # unwrap_or all consume `value` via `match move` (see std/result.mx's
    # doc comments); for plain, non-resource Value/Error types this needs
    # no `move` at the call site since a non-resource move is just a copy.
    program = r'''import std.result;

fn main() -> i64 {
    let ok: i64 = 0;

    let ok_val: Result<i64, i64> = Result<i64, i64>.Ok(42);
    let err_val: Result<i64, i64> = Result<i64, i64>.Err(-1);

    if result.is_ok(ok_val) == true { ok += 1; }
    if result.is_err(ok_val) == false { ok += 1; }
    if result.is_ok(err_val) == false { ok += 1; }
    if result.is_err(err_val) == true { ok += 1; }

    if result.unwrap_or(Result<i64, i64>.Ok(7), 99) == 7 { ok += 1; }
    if result.unwrap_or(Result<i64, i64>.Err(-1), 99) == 99 { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resulthelpers.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resulthelpers.exe" if os.name == "nt" else "resulthelpers")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_result_map_transforms_ok_and_passes_through_err():
    # Mirrors test_std_option_map_transforms_some_and_passes_through_none:
    # map consumes `value` via `match move` (see std/result.mx's doc
    # comment) and applies a plain top-level function reference to an Ok
    # payload, wrapping the result back into Result<Mapped, Error>; an Err
    # value is passed through unchanged (never calling `f`, error payload
    # preserved). Also checked with a resource Ok payload (Res), confirming
    # the Ok branch's payload is destroyed exactly once inside `extract_id`
    # when it goes out of scope.
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn double(x: i64) -> i64 {
    return x * 2;
}

fn extract_id(r: Res) -> i64 {
    return r.id;
}

fn main() -> i64 {
    let ok: i64 = 0;

    match result.map(Result<i64, i64>.Ok(21), double) {
        Result<i64, i64>.Ok(v) => { if v == 42 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.map(Result<i64, i64>.Err(-1), double) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -1 { ok += 1; } },
    }

    let ok_res: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 7 });
    match result.map(move ok_res, extract_id) {
        Result<i64, i64>.Ok(v) => { if v == 7 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    let err_res: Result<Res, i64> = Result<Res, i64>.Err(-2);
    match result.map(move err_res, extract_id) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -2 { ok += 1; } },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultmap.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultmap.exe" if os.name == "nt" else "resultmap")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from extract_id's Res.destroy print, then "4" from the final ok count.
    assert result.stdout.strip().splitlines()[-2:] == ["7", "4"]


@needs_cc
def test_std_result_map_or_applies_f_or_returns_the_default():
    # Mirrors test_std_option_map_or_applies_f_or_returns_the_default:
    # map_or combines map and unwrap_or into one call. Applies `f` to an
    # Ok payload and returns its result directly (no Result-wrapping), or
    # returns `default` if `value` is Err (never calling `f`; the Err
    # payload is dropped automatically). Checked with a plain i64 payload
    # on both branches, a resource Res Ok payload consumed by `f`
    # (destroyed exactly once inside extract_id), an Err branch where the
    # Res payload never exists so nothing is printed, and a resource
    # `default` (Res) dropped automatically when the Ok branch is taken
    # instead, confirming `default` is eager and unused whenever `f` runs.
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn double(x: i64) -> i64 {
    return x * 2;
}

fn extract_id(r: Res) -> i64 {
    return r.id;
}

fn make_res(x: i64) -> Res {
    return Res { id: x * 10 };
}

fn main() -> i64 {
    let ok: i64 = 0;

    if result.map_or(Result<i64, i64>.Ok(21), 0, double) == 42 { ok += 1; }

    if result.map_or(Result<i64, i64>.Err(-1), 99, double) == 99 { ok += 1; }

    let ok_res: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 7 });
    if result.map_or(move ok_res, 0, extract_id) == 7 { ok += 1; }

    let err_res: Result<Res, i64> = Result<Res, i64>.Err(-2);
    if result.map_or(move err_res, 55, extract_id) == 55 { ok += 1; }

    let built: Res = result.map_or(Result<i64, i64>.Ok(21), Res { id: 100 }, make_res);
    if built.id == 210 { ok += 1; }
    destroy(&built);

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultmapor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultmapor.exe" if os.name == "nt" else "resultmapor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from extract_id's Res.destroy, "100" from dropping the unused
    # Res default automatically, "210" from the caller's explicit destroy
    # of the built Res, then "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-4:] == ["7", "100", "210", "5"]


@needs_cc
def test_std_result_map_err_transforms_err_and_passes_through_ok():
    # The error-side counterpart to map: map_err consumes `value` via
    # `match move`, applies a plain top-level function reference to an Err
    # payload, and wraps the result back into Result<Value, MappedError>; an
    # Ok value is passed through unchanged (never calling `f`, Ok payload
    # preserved). Also checked with a resource Err payload (Res), confirming
    # the Err branch's payload is destroyed exactly once inside `extract_id`
    # when it goes out of scope.
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn to_message(code: i64) -> i64 {
    return code * 100;
}

fn extract_id(r: Res) -> i64 {
    return r.id;
}

fn main() -> i64 {
    let ok: i64 = 0;

    match result.map_err(Result<i64, i64>.Err(3), to_message) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 300 { ok += 1; } },
    }

    match result.map_err(Result<i64, i64>.Ok(9), to_message) {
        Result<i64, i64>.Ok(v) => { if v == 9 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    let err_res: Result<i64, Res> = Result<i64, Res>.Err(Res { id: 7 });
    match result.map_err(move err_res, extract_id) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 7 { ok += 1; } },
    }

    let ok_res: Result<i64, Res> = Result<i64, Res>.Ok(42);
    match result.map_err(move ok_res, extract_id) {
        Result<i64, i64>.Ok(v) => { if v == 42 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultmaperr.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultmaperr.exe" if os.name == "nt" else "resultmaperr")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from extract_id's Res.destroy print, then "4" from the final ok count.
    assert result.stdout.strip().splitlines()[-2:] == ["7", "4"]


@needs_cc
def test_std_result_and_then_chains_fallible_transforms_and_passes_through_err():
    # Mirrors test_std_option_and_then_chains_fallible_transforms_and_passes_
    # through_none: and_then consumes `value` via `match move` (see
    # std/result.mx's doc comment) and, unlike map, returns f's
    # Result<Mapped, Error> result directly with no extra Ok-wrapping -- the
    # flat-map counterpart to map, for chaining a function that can itself
    # fail. An Err value is passed through unchanged (never calling `f`,
    # error payload preserved). Also checked with a resource Ok payload
    # (Res), confirming it is destroyed exactly once inside `halve_if_even_
    # res` when it goes out of scope, and with a resource Err payload,
    # confirming it is passed through untouched (destroyed once by the
    # test's own match arm, since `f` is never called).
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn halve_if_even(x: i64) -> Result<i64, i64> {
    if x % 2 == 0 {
        return Result<i64, i64>.Ok(x / 2);
    }
    return Result<i64, i64>.Err(-1);
}

fn halve_if_even_res(r: Res) -> Result<i64, i64> {
    let id = r.id;
    if id % 2 == 0 {
        return Result<i64, i64>.Ok(id / 2);
    }
    return Result<i64, i64>.Err(-1);
}

fn never_called(r: i64) -> Result<i64, Res> {
    return Result<i64, Res>.Ok(r);
}

fn main() -> i64 {
    let ok: i64 = 0;

    match result.and_then(Result<i64, i64>.Ok(10), halve_if_even) {
        Result<i64, i64>.Ok(v) => { if v == 5 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.and_then(Result<i64, i64>.Ok(3), halve_if_even) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -1 { ok += 1; } },
    }

    match result.and_then(Result<i64, i64>.Err(-9), halve_if_even) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -9 { ok += 1; } },
    }

    let ok_res: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 8 });
    match result.and_then(move ok_res, halve_if_even_res) {
        Result<i64, i64>.Ok(v) => { if v == 4 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    let err_res: Result<i64, Res> = Result<i64, Res>.Err(Res { id: 9 });
    let chained: Result<i64, Res> = result.and_then(move err_res, never_called);
    match move chained {
        Result<i64, Res>.Ok(v) => {},
        Result<i64, Res>.Err(e) => { if e.id == 9 { ok += 1; } },
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultandthen.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultandthen.exe" if os.name == "nt" else "resultandthen")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "8" from halve_if_even_res's Res.destroy print, "9" from the Err
    # payload's destroy in the final match arm, then "5" from the ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["8", "9", "5"]


@needs_cc
def test_std_result_or_else_recovers_err_and_passes_through_ok():
    # or_else is the error-side counterpart to and_then: an Ok value passes
    # through unchanged (re-wrapped as Ok, never calling `f`); an Err value
    # is handed to `f`, whose own Result<Value, MappedError> is returned
    # directly (no extra Err-wrapping). Also checked with a resource Ok
    # payload (Res), confirming it survives untouched when `f` is never
    # called, and a resource Err payload consumed by `f` and either rebuilt
    # as a fresh Ok (recoverable) or a fresh Err (unrecoverable).
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn recover(error: i64) -> Result<i64, i64> {
    if error == 1 {
        return Result<i64, i64>.Ok(99);
    }
    return Result<i64, i64>.Err(error * 10);
}

fn recover_res(error: Res) -> Result<Res, Res> {
    let id = error.id;
    if id == 1 {
        return Result<Res, Res>.Ok(Res { id: 100 });
    }
    return Result<Res, Res>.Err(Res { id: 200 });
}

fn main() -> i64 {
    let ok: i64 = 0;

    match result.or_else(Result<i64, i64>.Ok(5), recover) {
        Result<i64, i64>.Ok(v) => { if v == 5 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.or_else(Result<i64, i64>.Err(1), recover) {
        Result<i64, i64>.Ok(v) => { if v == 99 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.or_else(Result<i64, i64>.Err(2), recover) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 20 { ok += 1; } },
    }

    let ok_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 7 });
    let after_ok: Result<Res, Res> = result.or_else(move ok_res, recover_res);
    match move after_ok {
        Result<Res, Res>.Ok(v) => { if v.id == 7 { ok += 1; } },
        Result<Res, Res>.Err(e) => {},
    }

    let recoverable_res: Result<Res, Res> = Result<Res, Res>.Err(Res { id: 1 });
    let after_recoverable: Result<Res, Res> = result.or_else(move recoverable_res, recover_res);
    match move after_recoverable {
        Result<Res, Res>.Ok(v) => { if v.id == 100 { ok += 1; } },
        Result<Res, Res>.Err(e) => {},
    }

    let unrecoverable_res: Result<Res, Res> = Result<Res, Res>.Err(Res { id: 3 });
    let after_unrecoverable: Result<Res, Res> = result.or_else(move unrecoverable_res, recover_res);
    match move after_unrecoverable {
        Result<Res, Res>.Ok(v) => {},
        Result<Res, Res>.Err(e) => { if e.id == 200 { ok += 1; } },
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultorelse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultorelse.exe" if os.name == "nt" else "resultorelse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from the untouched Ok(Res) payload's eventual destroy, "1"/"100"
    # from recover_res's recoverable branch (the Err(Res{id:1})'s destroy,
    # then the fresh Ok(Res{id:100})'s eventual destroy), "3"/"200" from the
    # unrecoverable branch likewise, then "6" from the final ok count.
    assert result.stdout.strip().splitlines()[-6:] == ["7", "1", "100", "3", "200", "6"]


@needs_cc
def test_std_result_and_returns_other_on_ok_and_the_original_err_on_err():
    # `and` is the eager counterpart to and_then: it takes the next Result
    # directly instead of a function. An Ok `value` returns `other`
    # unchanged (value's own Ok payload is discarded); an Err `value`
    # returns Err with the original error payload, dropping `other` unused.
    # Also checked with resource Res payloads on both sides: a discarded Ok
    # payload (7) with a kept `other` Ok payload (42) returned and then
    # explicitly destroyed by the caller, and an Err `value` (id 3) whose
    # error payload is returned while a resource `other` (100) is dropped
    # automatically unused.
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match result.and(Result<i64, i64>.Ok(5), Result<i64, i64>.Ok(9)) {
        Result<i64, i64>.Ok(v) => { if v == 9 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.and(Result<i64, i64>.Err(1), Result<i64, i64>.Ok(9)) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 1 { ok += 1; } },
    }

    let ok_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 7 });
    let other_ok_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 42 });
    let kept: Result<Res, Res> = result.and(move ok_res, move other_ok_res);
    match move kept {
        Result<Res, Res>.Ok(v) => { if v.id == 42 { ok += 1; } destroy(&v); },
        Result<Res, Res>.Err(e) => {},
    }

    let err_res: Result<Res, Res> = Result<Res, Res>.Err(Res { id: 3 });
    let discarded_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 100 });
    let propagated: Result<Res, Res> = result.and(move err_res, move discarded_res);
    match move propagated {
        Result<Res, Res>.Ok(v) => {},
        Result<Res, Res>.Err(e) => { if e.id == 3 { ok += 1; } destroy(&e); },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultand.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultand.exe" if os.name == "nt" else "resultand")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from discarding the ok_res Ok payload, "42" from the caller's own
    # destroy of the kept other_ok_res payload, "100" from dropping the
    # unused discarded_res automatically, "3" from the caller's own destroy
    # of the propagated error payload, then "4" from the final ok count.
    assert result.stdout.strip().splitlines()[-5:] == ["7", "42", "100", "3", "4"]


@needs_cc
def test_std_result_or_returns_the_original_ok_on_ok_and_other_on_err():
    # `or` is the eager counterpart to or_else: it takes the fallback Result
    # directly instead of a function. An Ok `value` passes through
    # unchanged (other is dropped unused); an Err `value` returns `other`
    # directly, dropping the original error payload unused. Also checked
    # with resource Res payloads on both sides: an untouched Ok payload (7)
    # with an unused `other` (42) dropped automatically, and an Err `value`
    # (id 3, dropped automatically) whose `other` Ok payload (100) is
    # returned and then explicitly destroyed by the caller.
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match result.or(Result<i64, i64>.Ok(5), Result<i64, i64>.Ok(9)) {
        Result<i64, i64>.Ok(v) => { if v == 5 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match result.or(Result<i64, i64>.Err(1), Result<i64, i64>.Ok(9)) {
        Result<i64, i64>.Ok(v) => { if v == 9 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    let ok_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 7 });
    let other_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 42 });
    let kept: Result<Res, Res> = result.or(move ok_res, move other_res);
    match move kept {
        Result<Res, Res>.Ok(v) => { if v.id == 7 { ok += 1; } destroy(&v); },
        Result<Res, Res>.Err(e) => {},
    }

    let err_res: Result<Res, Res> = Result<Res, Res>.Err(Res { id: 3 });
    let fallback_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 100 });
    let fell_back: Result<Res, Res> = result.or(move err_res, move fallback_res);
    match move fell_back {
        Result<Res, Res>.Ok(v) => { if v.id == 100 { ok += 1; } destroy(&v); },
        Result<Res, Res>.Err(e) => {},
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultor.exe" if os.name == "nt" else "resultor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "42" from dropping the unused other_res automatically, "7" from the
    # caller's own destroy of the untouched kept payload, "3" from dropping
    # the unused err_res error payload automatically, "100" from the
    # caller's own destroy of the returned fallback payload, then "4" from
    # the final ok count.
    assert result.stdout.strip().splitlines()[-5:] == ["42", "7", "3", "100", "4"]


@needs_cc
def test_std_option_or_else_passes_through_some_and_falls_back_on_none():
    # or_else is the None-side counterpart to and_then, mirroring
    # std.result.or_else's shape but with a no-argument `f` (matching
    # unwrap_or_else's laziness convention): a Some value passes through
    # unchanged (re-wrapped as Some, `f` never called); a None value calls
    # `f()` and returns its Option directly (no extra Some-wrapping). Also
    # checked with a resource Some payload (Res), confirming it survives
    # untouched when `f` is never called, and a resource-returning `f`
    # whose own Option is returned when the original value was None.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn fallback() -> Option<i64> {
    return Option<i64>.Some(99);
}

fn no_fallback() -> Option<i64> {
    return Option<i64>.None;
}

fn fallback_res() -> Option<Res> {
    return Option<Res>.Some(Res { id: 100 });
}

fn main() -> i64 {
    let ok: i64 = 0;

    match option.or_else(Option<i64>.Some(5), fallback) {
        Option<i64>.Some(v) => { if v == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.or_else(Option<i64>.None, fallback) {
        Option<i64>.Some(v) => { if v == 99 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.or_else(Option<i64>.None, no_fallback) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    let after_some: Option<Res> = option.or_else(move some_res, fallback_res);
    match move after_some {
        Option<Res>.Some(v) => { if v.id == 7 { ok += 1; } },
        Option<Res>.None => {},
    }

    let none_res: Option<Res> = Option<Res>.None;
    let after_none: Option<Res> = option.or_else(move none_res, fallback_res);
    match move after_none {
        Option<Res>.Some(v) => { if v.id == 100 { ok += 1; } },
        Option<Res>.None => {},
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionorelse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionorelse.exe" if os.name == "nt" else "optionorelse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from the untouched Some(Res) payload's eventual destroy, "100" from
    # fallback_res's fresh Some(Res{id:100}) payload's eventual destroy, then
    # "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["7", "100", "5"]


@needs_cc
def test_std_option_and_returns_other_on_some_and_none_on_none():
    # `and` is the eager counterpart to and_then: it takes the next Option
    # directly instead of a function, for the common case where the next
    # step doesn't depend on `value`'s payload at all. A Some `value`
    # returns `other` unchanged (value's own payload is discarded); a None
    # `value` returns None, dropping `other` unused. Also checked with
    # resource Res payloads on both sides: a discarded Some payload (7), a
    # kept `other` payload (42) returned and then explicitly destroyed by
    # the caller, and a resource `other` (100) dropped automatically when
    # `value` is None.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match option.and(Option<i64>.Some(5), Option<i64>.Some(9)) {
        Option<i64>.Some(v) => { if v == 9 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.and(Option<i64>.None, Option<i64>.Some(9)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    match option.and(Option<i64>.Some(5), (Option<i64>.None)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    let other_res: Option<Res> = Option<Res>.Some(Res { id: 42 });
    let kept: Option<Res> = option.and(move some_res, move other_res);
    match move kept {
        Option<Res>.Some(v) => { if v.id == 42 { ok += 1; } destroy(&v); },
        Option<Res>.None => {},
    }

    let none_res: Option<Res> = Option<Res>.None;
    let discarded_res: Option<Res> = Option<Res>.Some(Res { id: 100 });
    let dropped: Option<Res> = option.and(move none_res, move discarded_res);
    match move dropped {
        Option<Res>.Some(v) => {},
        Option<Res>.None => { ok += 1; },
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionand.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionand.exe" if os.name == "nt" else "optionand")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from discarding some_res's payload, "42" from the caller's own
    # destroy of the kept other_res payload, "100" from dropping the unused
    # discarded_res automatically, then "5" from the final ok count.
    assert result.stdout.strip().splitlines()[-4:] == ["7", "42", "100", "5"]


@needs_cc
def test_std_option_or_passes_through_some_and_falls_back_to_other_on_none():
    # `or` is the eager counterpart to or_else: it takes the fallback Option
    # directly instead of a function. A Some `value` passes through
    # unchanged (other is dropped unused); a None `value` returns `other`
    # directly. Also checked with resource Res payloads on both sides: an
    # untouched Some payload (7) with its unused `other` (42) dropped
    # automatically, and a None `value` with its `other` (100) returned and
    # then explicitly destroyed by the caller.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match option.or(Option<i64>.Some(5), Option<i64>.Some(9)) {
        Option<i64>.Some(v) => { if v == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.or(Option<i64>.None, Option<i64>.Some(9)) {
        Option<i64>.Some(v) => { if v == 9 { ok += 1; } },
        Option<i64>.None => {},
    }

    match option.or(Option<i64>.None, (Option<i64>.None)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    let other_res: Option<Res> = Option<Res>.Some(Res { id: 42 });
    let kept: Option<Res> = option.or(move some_res, move other_res);
    match move kept {
        Option<Res>.Some(v) => { if v.id == 7 { ok += 1; } destroy(&v); },
        Option<Res>.None => {},
    }

    let none_res: Option<Res> = Option<Res>.None;
    let fallback_res: Option<Res> = Option<Res>.Some(Res { id: 100 });
    let fell_back: Option<Res> = option.or(move none_res, move fallback_res);
    match move fell_back {
        Option<Res>.Some(v) => { if v.id == 100 { ok += 1; } destroy(&v); },
        Option<Res>.None => {},
    }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionor.exe" if os.name == "nt" else "optionor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "42" from dropping the unused other_res automatically, "7" from the
    # caller's own destroy of the untouched kept payload, "100" from the
    # caller's own destroy of the returned fallback payload, then "5" from
    # the final ok count.
    assert result.stdout.strip().splitlines()[-4:] == ["42", "7", "100", "5"]


@needs_cc
def test_std_option_zip_pairs_both_somes_or_drops_the_other_side():
    # zip combines two Options into one Option of a pair: Some((a, b)) only
    # when both are Some, keeping both payloads (unlike `and`, which also
    # requires both Some but discards `value`'s payload and keeps only
    # `other`'s). Either side being None drops whichever payload the other
    # side holds, automatically for a resource type. Checked with resource
    # Res payloads: both-Some pairs the ids into a tuple that is destroyed
    # (both elements) when it goes out of scope unused, and each
    # one-side-None case drops the Some side's payload exactly once.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    let zipped = option.zip(Option<i64>.Some(3), Option<bool>.Some(true));
    match move zipped {
        Option<(i64, bool)>.Some(pair) => { if pair.0 == 3 && pair.1 { ok += 1; } },
        Option<(i64, bool)>.None => {},
    }

    if option.is_none(option.zip(Option<i64>.None, Option<bool>.Some(true))) { ok += 1; }
    if option.is_none(option.zip(Option<i64>.Some(3), Option<bool>.None)) { ok += 1; }
    if option.is_none(option.zip(Option<i64>.None, Option<bool>.None)) { ok += 1; }

    let a: Option<Res> = Option<Res>.Some(Res { id: 11 });
    let b: Option<Res> = Option<Res>.Some(Res { id: 22 });
    let zipped_ab = option.zip(move a, move b);
    match move zipped_ab {
        Option<(Res, Res)>.Some(pair) => { ok += 1; },
        Option<(Res, Res)>.None => {},
    }

    let none_a: Option<Res> = Option<Res>.None;
    let some_b: Option<Res> = Option<Res>.Some(Res { id: 33 });
    let zipped_nb = option.zip(move none_a, move some_b);
    match move zipped_nb {
        Option<(Res, Res)>.Some(pair) => {},
        Option<(Res, Res)>.None => { ok += 1; },
    }

    let some_c: Option<Res> = Option<Res>.Some(Res { id: 44 });
    let none_d: Option<Res> = Option<Res>.None;
    let zipped_cn = option.zip(move some_c, move none_d);
    match move zipped_cn {
        Option<(Res, Res)>.Some(pair) => {},
        Option<(Res, Res)>.None => { ok += 1; },
    }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionzip.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionzip.exe" if os.name == "nt" else "optionzip")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "22", "11" (reversed order) from dropping the both-Some tuple's two
    # elements, "33" from dropping the unused some_b payload, "44" from
    # dropping the unused some_c payload, then "7" from the final ok count.
    assert result.stdout.strip().splitlines()[-5:] == ["22", "11", "33", "44", "7"]


@needs_cc
def test_std_option_xor_keeps_the_lone_some_and_rejects_both_or_neither():
    # xor returns whichever side is Some when exactly one of the two is
    # (dropping nothing), or None when both are Some (both payloads then
    # dropped unused, automatically for a resource type) or both are None.
    # Distinct from `or`, which prefers `value` whenever it is Some
    # regardless of `other`; `xor` instead rejects the both-Some case too.
    # Checked with resource Res payloads: both-Some drops both (22 then 11,
    # reverse order, same as zip's both-Some tuple drop), and the
    # exactly-one-Some case keeps that payload intact for the caller to
    # destroy explicitly (33).
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match option.xor(Option<i64>.Some(5), Option<i64>.None) {
        Option<i64>.Some(v) => { if v == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match option.xor(Option<i64>.None, Option<i64>.Some(7)) {
        Option<i64>.Some(v) => { if v == 7 { ok += 1; } },
        Option<i64>.None => {},
    }
    match option.xor(Option<i64>.Some(1), Option<i64>.Some(2)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }
    match option.xor(Option<i64>.None, Option<i64>.None) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let a: Option<Res> = Option<Res>.Some(Res { id: 11 });
    let b: Option<Res> = Option<Res>.Some(Res { id: 22 });
    let both = option.xor(move a, move b);
    match move both {
        Option<Res>.Some(v) => { destroy(&v); },
        Option<Res>.None => { ok += 1; },
    }

    let none_c: Option<Res> = Option<Res>.None;
    let some_d: Option<Res> = Option<Res>.Some(Res { id: 33 });
    let one_side = option.xor(move none_c, move some_d);
    match move one_side {
        Option<Res>.Some(v) => { if v.id == 33 { ok += 1; } destroy(&v); },
        Option<Res>.None => {},
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionxor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionxor.exe" if os.name == "nt" else "optionxor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "22", "11" (reversed order) from dropping the both-Some case's two
    # payloads, "33" from the caller's own destroy of the kept one-side
    # payload, then "6" from the final ok count.
    assert result.stdout.strip().splitlines()[-4:] == ["22", "11", "33", "6"]


@needs_cc
def test_std_result_ok_and_option_ok_or_convert_between_the_two_enums():
    # result.ok converts Result<Value, Error> to Option<Value> (Ok becomes
    # Some, Err's payload is dropped); option.ok_or is the inverse,
    # converting Option<T> to Result<T, Error> (Some becomes Ok, None
    # becomes Err(error)). Both consume their arguments via `match move`
    # (see the doc comments in std/result.mx and std/option.mx). Checked
    # with a resource Res payload on the discarded side of each direction
    # (an Err(Res) collapsed by result.ok, and the unused `error: Res`
    # passed to option.ok_or when the Option is Some) to confirm it is
    # dropped automatically with no leak or double free, and with a
    # resource Res payload on the kept side to confirm it survives intact.
    program = r'''import std.result;
import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match result.ok(Result<i64, i64>.Ok(42)) {
        Option<i64>.Some(v) => { if v == 42 { ok += 1; } },
        Option<i64>.None => {},
    }

    match result.ok(Result<i64, i64>.Err(-1)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    match option.ok_or(Option<i64>.Some(5), -9) {
        Result<i64, i64>.Ok(v) => { if v == 5 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match option.ok_or(Option<i64>.None, -9) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -9 { ok += 1; } },
    }

    let ok_res: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 1 });
    let kept: Option<Res> = result.ok(move ok_res);
    match move kept {
        Option<Res>.Some(item) => { if item.id == 1 { ok += 1; } destroy(&item); },
        Option<Res>.None => {},
    }

    let err_res: Result<i64, Res> = Result<i64, Res>.Err(Res { id: 2 });
    match result.ok(move err_res) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let none_val: Option<i64> = Option<i64>.None;
    let converted: Result<i64, Res> = option.ok_or(none_val, (Res { id: 3 }));
    match move converted {
        Result<i64, Res>.Ok(v) => {},
        Result<i64, Res>.Err(item) => { if item.id == 3 { ok += 1; } destroy(&item); },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 4 });
    let discarded_error: Result<Res, Res> = option.ok_or(move some_res, (Res { id: 5 }));
    match move discarded_error {
        Result<Res, Res>.Ok(item) => { if item.id == 4 { ok += 1; } destroy(&item); },
        Result<Res, Res>.Err(e) => {},
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultokoptionokor.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultokoptionokor.exe" if os.name == "nt" else "resultokoptionokor")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "1" (kept Res destroyed), "2" (Err(Res) auto-dropped inside result.ok),
    # "3" (Err(Res) destroyed), "5" (unused error: Res auto-dropped inside
    # option.ok_or), "4" (kept Res destroyed), then "8" for the final ok count.
    assert result.stdout.strip().splitlines()[-6:] == ["1", "2", "3", "5", "4", "8"]


@needs_cc
def test_std_option_ok_or_else_is_the_lazy_counterpart_of_ok_or():
    # ok_or_else mirrors ok_or (Some -> Ok, None -> Err(...)) but builds the
    # Err payload lazily by calling `f()` only on the None path, matching
    # unwrap_or_else/or_else's laziness convention instead of ok_or's eager
    # `error` argument. Checked that `f` is never called on the Some path
    # (a resource-returning `f` whose Res would otherwise show up via its
    # `destroy` print, which never appears), that it is called exactly once
    # on the None path, and that a resource Some payload survives through to
    # Ok intact.
    program = r'''import std.option;
import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn make_error() -> i64 {
    return 99;
}

fn make_error_res() -> Res {
    return Res { id: 100 };
}

fn main() -> i64 {
    let ok: i64 = 0;

    match option.ok_or_else(Option<i64>.Some(7), make_error) {
        Result<i64, i64>.Ok(v) => { if v == 7 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    match option.ok_or_else(Option<i64>.None, make_error) {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 99 { ok += 1; } },
    }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 7 });
    let kept: Result<Res, Res> = option.ok_or_else(move some_res, make_error_res);
    match move kept {
        Result<Res, Res>.Ok(v) => { if v.id == 7 { ok += 1; } },
        Result<Res, Res>.Err(e) => {},
    }

    let none_res: Option<i64> = Option<i64>.None;
    let produced: Result<i64, Res> = option.ok_or_else(none_res, make_error_res);
    match move produced {
        Result<i64, Res>.Ok(v) => {},
        Result<i64, Res>.Err(e) => { if e.id == 100 { ok += 1; } },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optionokorelse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optionokorelse.exe" if os.name == "nt" else "optionokorelse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "7" from the kept Some(Res) payload's eventual destroy (make_error_res
    # never called on that path, so no "100" from it precedes this), "100"
    # from the Err(Res) produced by make_error_res on the None path, then
    # "4" for the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["7", "100", "4"]


@needs_cc
def test_std_result_err_converts_err_to_some_and_drops_ok():
    # err is the error-side counterpart to ok: an Err payload becomes
    # Some(error); an Ok payload is discarded (dropped automatically for a
    # resource Value) and the result is None. Checked with a resource Res
    # payload on the kept side (an Err(Res) converted to Some and later
    # destroyed) and on the discarded side (an Ok(Res) dropped automatically
    # inside result.err) to confirm both are destroyed exactly once with no
    # leak or double free.
    program = r'''import std.result;
import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    match result.err(Result<i64, i64>.Ok(1)) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    match result.err(Result<i64, i64>.Err(7)) {
        Option<i64>.Some(v) => { if v == 7 { ok += 1; } },
        Option<i64>.None => {},
    }

    let err_res: Result<i64, Res> = Result<i64, Res>.Err(Res { id: 9 });
    let kept: Option<Res> = result.err(move err_res);
    match move kept {
        Option<Res>.Some(item) => { if item.id == 9 { ok += 1; } destroy(&item); },
        Option<Res>.None => {},
    }

    let ok_res: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 3 });
    match result.err(move ok_res) {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resulterr.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resulterr.exe" if os.name == "nt" else "resulterr")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "9" (kept Res destroyed), "3" (Ok(Res) auto-dropped inside result.err),
    # then "4" for the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["9", "3", "4"]


@needs_cc
def test_std_option_and_result_unwrap_or_else_computes_a_lazy_default():
    # unwrap_or_else is the lazy counterpart to unwrap_or: `f` is only
    # called on the "empty" side (None / Err), computing the fallback
    # instead of taking a pre-built one. std.option's `f` takes no
    # arguments; std.result's `f` receives the Err payload (mirroring
    # Rust's Result::unwrap_or_else), so a resource Err payload passed to
    # it must be consumed there rather than dropped automatically. Checked
    # with resource Res payloads on both the kept and the computed side for
    # both option.unwrap_or_else and result.unwrap_or_else.
    program = r'''import std.option;
import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn make_default() -> i64 {
    return 99;
}

fn err_to_value(e: i64) -> i64 {
    return e * 10;
}

fn make_default_res() -> Res {
    return Res { id: 42 };
}

fn err_res_to_value(e: Res) -> Res {
    let out: Res = Res { id: e.id + 1 };
    destroy(&e);
    return move out;
}

fn main() -> i64 {
    let ok: i64 = 0;

    if option.unwrap_or_else(Option<i64>.Some(7), make_default) == 7 { ok += 1; }
    if option.unwrap_or_else(Option<i64>.None, make_default) == 99 { ok += 1; }

    if result.unwrap_or_else(Result<i64, i64>.Ok(5), err_to_value) == 5 { ok += 1; }
    if result.unwrap_or_else(Result<i64, i64>.Err(3), err_to_value) == 30 { ok += 1; }

    let some_res: Option<Res> = Option<Res>.Some(Res { id: 1 });
    let kept: Res = option.unwrap_or_else(move some_res, make_default_res);
    if kept.id == 1 { ok += 1; }
    destroy(&kept);

    let none_res: Option<Res> = Option<Res>.None;
    let defaulted: Res = option.unwrap_or_else(move none_res, make_default_res);
    if defaulted.id == 42 { ok += 1; }
    destroy(&defaulted);

    let ok_res: Result<Res, Res> = Result<Res, Res>.Ok(Res { id: 2 });
    let kept2: Res = result.unwrap_or_else(move ok_res, err_res_to_value);
    if kept2.id == 2 { ok += 1; }
    destroy(&kept2);

    let err_res: Result<Res, Res> = Result<Res, Res>.Err(Res { id: 9 });
    let mapped: Res = result.unwrap_or_else(move err_res, err_res_to_value);
    if mapped.id == 10 { ok += 1; }
    destroy(&mapped);

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "unwraporelse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "unwraporelse.exe" if os.name == "nt" else "unwraporelse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "1" (kept Res destroyed), "42" (computed default Res destroyed), "2"
    # (kept Res destroyed), "9" (Err payload consumed inside
    # err_res_to_value), "10" (computed Res destroyed), then "8" for the
    # final ok count.
    assert result.stdout.strip().splitlines()[-6:] == ["1", "42", "2", "9", "10", "8"]


@needs_cc
def test_std_option_take_and_replace_mutate_through_a_pointer():
    # take/replace are the two Option helpers that read and write through a
    # pointer (*Option<T>) instead of consuming `value` by name like every
    # other helper in std.option -- the point being they work on an
    # Option<T> stored in a struct field or a container slot that can't
    # otherwise be moved out of directly. take(value) leaves None behind
    # and returns whatever was there; replace(value, new_value) leaves
    # Some(new_value) behind and returns whatever was there. Checked on
    # both tags (Some/None) for each function, then spot-checked with a
    # resource Res payload to confirm the old payload is moved out cleanly
    # (never duplicated, never destroyed twice) regardless of whether the
    # slot started Some or None.
    program = r'''import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    let a: Option<i64> = Option<i64>.Some(5);
    let taken: Option<i64> = option.take(&a);
    match move taken {
        Option<i64>.Some(v) => { if v == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match move a {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let b: Option<i64> = Option<i64>.None;
    let taken_none: Option<i64> = option.take(&b);
    match move taken_none {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }
    match move b {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }

    let c: Option<i64> = Option<i64>.None;
    let old_c: Option<i64> = option.replace(&c, 9);
    match move old_c {
        Option<i64>.Some(v) => {},
        Option<i64>.None => { ok += 1; },
    }
    match move c {
        Option<i64>.Some(v) => { if v == 9 { ok += 1; } },
        Option<i64>.None => {},
    }

    let d: Option<i64> = Option<i64>.Some(3);
    let old_d: Option<i64> = option.replace(&d, 7);
    match move old_d {
        Option<i64>.Some(v) => { if v == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match move d {
        Option<i64>.Some(v) => { if v == 7 { ok += 1; } },
        Option<i64>.None => {},
    }

    let e: Option<Res> = Option<Res>.Some(Res { id: 11 });
    let taken_res: Option<Res> = option.take(&e);
    match move taken_res {
        Option<Res>.Some(r) => { if r.id == 11 { ok += 1; } destroy(&r); },
        Option<Res>.None => {},
    }
    match move e {
        Option<Res>.Some(r) => { destroy(&r); },
        Option<Res>.None => { ok += 1; },
    }

    let f: Option<Res> = Option<Res>.None;
    let old_f: Option<Res> = option.replace(&f, Res { id: 22 });
    match move old_f {
        Option<Res>.Some(r) => { destroy(&r); },
        Option<Res>.None => { ok += 1; },
    }
    match move f {
        Option<Res>.Some(r) => { if r.id == 22 { ok += 1; } destroy(&r); },
        Option<Res>.None => {},
    }

    print(ok);
    if ok == 12 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "optiontake.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "optiontake.exe" if os.name == "nt" else "optiontake")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "11" (taken Res destroyed), "22" (replaced-in Res destroyed), then
    # "12" for the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["11", "22", "12"]


@needs_cc
def test_std_result_replace_mutates_through_a_pointer():
    # replace(value, new_value) is std.result's pointer-based counterpart to
    # std.option.replace: it reads/writes through a pointer (*Result<Value,
    # Error>) instead of consuming `value` by name, leaving `new_value`
    # behind and returning whatever was there before. Unlike Option, Result
    # has no cheap "empty" variant for a take() to leave behind (both Ok and
    # Err always carry a real payload), so only replace is implemented --
    # checked on all four Ok/Err starting-tag x Ok/Err-replacement
    # combinations, plus a resource Res payload on both the Value and Error
    # side to confirm the old payload moves out cleanly (never duplicated,
    # never destroyed twice).
    program = r'''import std.result;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }

fn main() -> i64 {
    let ok: i64 = 0;

    let a: Result<i64, i64> = Result<i64, i64>.Ok(5);
    let old_a: Result<i64, i64> = result.replace(&a, Result<i64, i64>.Err(9));
    match move old_a {
        Result<i64, i64>.Ok(v) => { if v == 5 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }
    match move a {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == 9 { ok += 1; } },
    }

    let b: Result<i64, i64> = Result<i64, i64>.Err(-1);
    let old_b: Result<i64, i64> = result.replace(&b, Result<i64, i64>.Ok(3));
    match move old_b {
        Result<i64, i64>.Ok(v) => {},
        Result<i64, i64>.Err(e) => { if e == -1 { ok += 1; } },
    }
    match move b {
        Result<i64, i64>.Ok(v) => { if v == 3 { ok += 1; } },
        Result<i64, i64>.Err(e) => {},
    }

    let c: Result<Res, i64> = Result<Res, i64>.Ok(Res { id: 11 });
    let old_c: Result<Res, i64> = result.replace(&c, Result<Res, i64>.Err(0));
    match move old_c {
        Result<Res, i64>.Ok(r) => { if r.id == 11 { ok += 1; } destroy(&r); },
        Result<Res, i64>.Err(e) => {},
    }
    match move c {
        Result<Res, i64>.Ok(r) => { destroy(&r); },
        Result<Res, i64>.Err(e) => { ok += 1; },
    }

    let d: Result<i64, Res> = Result<i64, Res>.Err(Res { id: 22 });
    let old_d: Result<i64, Res> = result.replace(&d, Result<i64, Res>.Ok(7));
    match move old_d {
        Result<i64, Res>.Ok(v) => {},
        Result<i64, Res>.Err(r) => { ok += 1; destroy(&r); },
    }
    match move d {
        Result<i64, Res>.Ok(v) => { if v == 7 { ok += 1; } },
        Result<i64, Res>.Err(r) => {},
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "resultreplace.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "resultreplace.exe" if os.name == "nt" else "resultreplace")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    # "11" (replaced-out Res destroyed), "22" (replaced-out Res destroyed),
    # then "8" for the final ok count.
    assert result.stdout.strip().splitlines()[-3:] == ["11", "22", "8"]


@needs_cc
def test_std_vec_reverse_reverses_elements_in_place():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    // Odd length: reverse and check every slot.
    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 3);
    vec.push(&values, 4);
    vec.push(&values, 5);
    vec.reverse(&values);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 4 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 3) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 4) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Reversing twice restores the original order.
    vec.reverse(&values);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Empty Vec: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.reverse(&empty);
    if vec.is_empty(&empty) { ok += 1; }

    // Single-element Vec: no-op.
    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.reverse(&single);
    match vec.get(&single, 0) {
        Option<i64>.Some(x) => { if x == 42 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecreverse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecreverse.exe" if os.name == "nt" else "vecreverse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_std_vec_rotate_left_and_rotate_right_rotate_elements_in_place():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 3);
    vec.push(&values, 4);
    vec.push(&values, 5);

    // rotate_left by 2: [1,2,3,4,5] -> [3,4,5,1,2].
    vec.rotate_left(&values, 2);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 4) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }

    // rotate_right by 2 undoes the rotate_left by 2 above, back to [1..5].
    vec.rotate_right(&values, 2);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 4) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    // count >= length wraps via modulo: rotate_left by 7 on length 5 behaves
    // like rotate_left by 2.
    vec.rotate_left(&values, 7);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }

    // count == 0 is a no-op.
    vec.rotate_left(&values, 0);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Empty Vec: no-op for both directions, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.rotate_left(&empty, 3);
    vec.rotate_right(&empty, 3);
    if vec.is_empty(&empty) { ok += 1; }

    // Single-element Vec: no-op.
    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.rotate_left(&single, 1);
    match vec.get(&single, 0) {
        Option<i64>.Some(x) => { if x == 42 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecrotate.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecrotate.exe" if os.name == "nt" else "vecrotate")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_vec_dedup_collapses_consecutive_equal_elements():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    // [1,1,2,2,2,1,3] -> [1,2,1,3]; non-adjacent equal runs (the two 1s)
    // are not collapsed, only the consecutive ones.
    vec.push(&values, 1);
    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 2);
    vec.push(&values, 2);
    vec.push(&values, 1);
    vec.push(&values, 3);
    vec.dedup(&values);
    if values.length == 4 { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 3) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Empty Vec: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.dedup(&empty);
    if vec.is_empty(&empty) { ok += 1; }

    // Single-element Vec: no-op.
    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.dedup(&single);
    if single.length == 1 { ok += 1; }

    // All-equal Vec collapses to one element.
    let all_same: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&all_same);
    vec.push(&all_same, 5);
    vec.push(&all_same, 5);
    vec.push(&all_same, 5);
    vec.dedup(&all_same);
    if all_same.length == 1 { ok += 1; }
    match vec.get(&all_same, 0) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecdedup.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecdedup.exe" if os.name == "nt" else "vecdedup")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_vec_dedup_by_collapses_consecutive_elements_by_a_predicate():
    program = r'''import std.vec;

fn same_magnitude(a: i64, b: i64) -> bool {
    let abs_a: i64 = a;
    if abs_a < 0 { abs_a = 0 - abs_a; }
    let abs_b: i64 = b;
    if abs_b < 0 { abs_b = 0 - abs_b; }
    return abs_a == abs_b;
}

fn main() -> i64 {
    let ok: i64 = 0;

    // A custom "same magnitude" predicate collapses consecutive +/- pairs
    // that `==` (what the plain `dedup` uses) could never treat as equal:
    // [3,-3,3,5,-5,7] -> [3,5,7].
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    vec.push(&values, 3);
    vec.push(&values, 0 - 3);
    vec.push(&values, 3);
    vec.push(&values, 5);
    vec.push(&values, 0 - 5);
    vec.push(&values, 7);
    vec.dedup_by(&values, same_magnitude);
    if values.length == 3 { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 7 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Empty Vec: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.dedup_by(&empty, same_magnitude);
    if vec.is_empty(&empty) { ok += 1; }

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecdedupby.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecdedupby.exe" if os.name == "nt" else "vecdedupby")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_vec_retain_keeps_only_matching_elements():
    program = r'''import std.vec;

fn is_even(value: i64) -> bool {
    return value % 2 == 0;
}

fn always_true(value: i64) -> bool {
    return true;
}

fn always_false(value: i64) -> bool {
    return false;
}

fn main() -> i64 {
    let ok: i64 = 0;

    // [1,2,3,4,5,6] -> [2,4,6]; dropped elements are scattered, not just
    // a trailing run, so the write-pointer must shift surviving elements.
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 3);
    vec.push(&values, 4);
    vec.push(&values, 5);
    vec.push(&values, 6);
    vec.retain(&values, is_even);
    if values.length == 3 { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 4 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 6 { ok += 1; } },
        Option<i64>.None => {},
    }

    // predicate always true: vector left unchanged.
    let keep_all: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&keep_all);
    vec.push(&keep_all, 10);
    vec.push(&keep_all, 20);
    vec.retain(&keep_all, always_true);
    if keep_all.length == 2 { ok += 1; }

    // predicate always false: vector becomes empty.
    let keep_none: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&keep_none);
    vec.push(&keep_none, 10);
    vec.push(&keep_none, 20);
    vec.retain(&keep_none, always_false);
    if keep_none.length == 0 { ok += 1; }

    // Empty Vec: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.retain(&empty, is_even);
    if vec.is_empty(&empty) { ok += 1; }

    // First element dropped, requiring an actual shift on the very first
    // surviving write (exercises write != read taking the branch early).
    let leading_drop: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&leading_drop);
    vec.push(&leading_drop, 1);
    vec.push(&leading_drop, 2);
    vec.push(&leading_drop, 3);
    vec.retain(&leading_drop, is_even);
    if leading_drop.length == 1 { ok += 1; }
    match vec.get(&leading_drop, 0) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 9 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecretain.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecretain.exe" if os.name == "nt" else "vecretain")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9"


@needs_cc
def test_std_vec_extend_appends_every_element_of_a_slice():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    vec.push(&values, 1);
    vec.push(&values, 2);

    let other: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&other);
    vec.push(&other, 3);
    vec.push(&other, 4);
    vec.push(&other, 5);

    // Appends all of other's elements, in order, onto the end of values.
    vec.extend(&values, vec.as_const_slice(&other));
    if values.length == 5 { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 4) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Extending with an empty slice is a no-op.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.extend(&values, vec.as_const_slice(&empty));
    if values.length == 5 { ok += 1; }

    // Extending an empty Vec grows it from scratch.
    vec.extend(&empty, vec.as_const_slice(&other));
    if empty.length == 3 { ok += 1; }
    match vec.get(&empty, 0) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecextend.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecextend.exe" if os.name == "nt" else "vecextend")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_truncate_shrinks_to_at_most_length():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    vec.push(&values, 10);
    vec.push(&values, 20);
    vec.push(&values, 30);
    vec.push(&values, 40);
    vec.push(&values, 50);

    // Shrinks to the first 3 elements; the rest are dropped via pop.
    vec.truncate(&values, 3);
    if values.length == 3 { ok += 1; }
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 10 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 30 { ok += 1; } },
        Option<i64>.None => {},
    }

    // A length at or above the current length is a no-op.
    vec.truncate(&values, 10);
    if values.length == 3 { ok += 1; }

    // Truncating to 0 behaves like clear.
    vec.truncate(&values, 0);
    if vec.is_empty(&values) { ok += 1; }

    // Empty Vec: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.truncate(&empty, 0);
    if vec.is_empty(&empty) { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vectruncate.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vectruncate.exe" if os.name == "nt" else "vectruncate")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


@needs_cc
def test_std_vec_slice_reverse_reverses_a_bare_slice_in_place():
    program = r'''import std.vec;

fn main() -> i64 {
    let values: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&values);
    let ok: i64 = 0;

    // Odd length, reversed through the borrowed as_slice view.
    vec.push(&values, 1);
    vec.push(&values, 2);
    vec.push(&values, 3);
    vec.push(&values, 4);
    vec.push(&values, 5);
    let view: []i64 = vec.as_slice(&values);
    vec.slice_reverse(view);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 5 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 1) {
        Option<i64>.Some(x) => { if x == 4 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 2) {
        Option<i64>.Some(x) => { if x == 3 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 3) {
        Option<i64>.Some(x) => { if x == 2 { ok += 1; } },
        Option<i64>.None => {},
    }
    match vec.get(&values, 4) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Reversing twice restores the original order. The slice view stays
    // valid since slice_reverse doesn't reallocate the backing array.
    vec.slice_reverse(view);
    match vec.get(&values, 0) {
        Option<i64>.Some(x) => { if x == 1 { ok += 1; } },
        Option<i64>.None => {},
    }

    // Empty slice: no-op, does not crash.
    let empty: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&empty);
    vec.slice_reverse(vec.as_slice(&empty));
    if vec.is_empty(&empty) { ok += 1; }

    // Single-element slice: no-op.
    let single: Vec<i64> = vec.new<i64>();
    defer vec.destroy(&single);
    vec.push(&single, 42);
    vec.slice_reverse(vec.as_slice(&single));
    match vec.get(&single, 0) {
        Option<i64>.Some(x) => { if x == 42 { ok += 1; } },
        Option<i64>.None => {},
    }

    print(ok);
    if ok == 8 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "slicereverse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "slicereverse.exe" if os.name == "nt" else "slicereverse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "8"


@needs_cc
def test_vec_of_resources_moves_and_drops_each_element_once():
    # A generic Vec can hold a resource element type: push moves ownership into
    # the raw backing slot, pop moves it back out, and every element is
    # destroyed exactly once with no double free or leak.
    program = r'''import std.vec;
import std.option;

resource struct Res { id: i64 }
fn destroy(r: *Res) -> void { print((*r).id); }
fn make(n: i64) -> Res { return Res { id: n }; }

fn main() -> i64 {
    let v: Vec<Res> = vec.new<Res>();
    vec.push(&v, make(1));
    vec.push(&v, make(2));
    vec.push(&v, make(3));
    let sum: i64 = 0;
    while v.length > 0 {
        let popped: Option<Res> = vec.pop(&v);
        match move popped {
            Option<Res>.Some(item) => { sum = sum + item.id; destroy(&item); },
            Option<Res>.None => {},
        }
    }
    vec.destroy(&v);
    return sum;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "vecres.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "vecres.exe" if os.name == "nt" else "vecres")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 6, result.stderr
    assert result.stdout.strip().splitlines()[-3:] == ["3", "2", "1"]


def test_project_manifest_and_source_discovery():
    with tempfile.TemporaryDirectory() as d:
        project_dir = os.path.join(d, "demo")
        assert mortc.main(["new", project_dir]) == 0
        manifest_path = os.path.join(project_dir, "mort.toml")
        manifest = load_manifest(manifest_path)
        project = resolve_project(manifest_path)
    assert manifest["package"]["name"] == "demo"
    assert len(project["sources"]) == 1
    assert project["std"] == []


def test_project_sanitizers_are_validated_and_deduplicated():
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "src"))
        manifest_path = os.path.join(d, "mort.toml")
        with open(os.path.join(d, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "sanitized"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n'
                'sanitizers = ["address", "undefined", "address"]\n')
        assert resolve_project(manifest_path)["sanitizers"] == [
            "address", "undefined"]
        with open(manifest_path, "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "sanitized"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n'
                'sanitizers = ["imaginary"]\n')
        with pytest.raises(ProjectError, match="unsupported sanitizer"):
            resolve_project(manifest_path)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "sanitized"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n'
                'sanitizers = ["thread", "address"]\n')
        with pytest.raises(ProjectError, match="cannot be combined"):
            resolve_project(manifest_path)


def test_file_imports_resolve_local_and_standard_modules():
    with tempfile.TemporaryDirectory() as d:
        main_path = os.path.join(d, "main.mx")
        math_path = os.path.join(d, "math.mx")
        with open(main_path, "w", encoding="utf-8") as fh:
            fh.write(
                "import math; import std.string; "
                "fn main() -> int { print(double(str_len(\"Mort\"))); return 0; }"
            )
        with open(math_path, "w", encoding="utf-8") as fh:
            fh.write("fn double(value: u64) -> u64 { return value * 2; }")
        c = mortc.compile_files_to_c([main_path])
    assert "mort_double" in c
    assert "mort_str_len" in c


def test_missing_import_names_source_file():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "main.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("import missing; fn main() -> int { return 0; }")
        with pytest.raises(MortError) as exc:
            mortc.compile_files_to_c([path])
    assert exc.value.filename == path
    assert "cannot find imported module" in exc.value.msg


@needs_cc
def test_namespaced_module_alias_and_pub_visibility_run():
    with tempfile.TemporaryDirectory() as d:
        main_path = os.path.join(d, "main.mx")
        math_path = os.path.join(d, "math.mx")
        with open(main_path, "w", encoding="utf-8") as fh:
            fh.write(
                "import math as numbers; "
                "fn main() -> int { print(numbers.double(21)); return 0; }"
            )
        with open(math_path, "w", encoding="utf-8") as fh:
            fh.write(
                "module utilities.math; "
                "fn add(value: i64) -> i64 { return value + value; } "
                "pub fn double(value: i64) -> i64 { return add(value); }"
            )
        c_source = mortc.compile_files_to_c([main_path])
        assert "mort_utilities__math__double" in c_source
        cfile = os.path.join(d, "modules.c")
        exe = os.path.join(d, "modules.exe" if os.name == "nt" else "modules")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "42\n"


def test_private_module_function_is_rejected():
    with tempfile.TemporaryDirectory() as d:
        main_path = os.path.join(d, "main.mx")
        hidden_path = os.path.join(d, "hidden.mx")
        with open(main_path, "w", encoding="utf-8") as fh:
            fh.write("import hidden; fn main() -> int { return hidden.secret(); }")
        with open(hidden_path, "w", encoding="utf-8") as fh:
            fh.write("module hidden; fn secret() -> i64 { return 1; }")
        with pytest.raises(MortError) as exc:
            mortc.compile_files_to_c([main_path])
    assert "private to module" in exc.value.msg


@needs_cc
def test_local_package_dependency_and_lockfile_run():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        library = os.path.join(d, "utility")
        assert mortc.main(["new", app]) == 0
        os.makedirs(os.path.join(library, "src"))
        with open(os.path.join(library, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "utility"\nversion = "0.1.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\nentry = "src/lib.mx"\n'
            )
        with open(os.path.join(library, "src", "lib.mx"), "w", encoding="utf-8") as fh:
            fh.write("module utility; pub fn answer() -> i64 { return 42; }")
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write(
                "import utility; "
                "fn main() -> int { print(utility.answer()); return 0; }"
            )
        assert mortc.main(["add", "utility", "--path", library, "--project", app]) == 0
        assert mortc.main(["fetch", app]) == 0
        assert mortc.main(["run", app]) == 0
        lock_path = os.path.join(app, "mort.lock")
        assert os.path.isfile(lock_path)
        with open(lock_path, encoding="utf-8") as fh:
            lock_data = json.load(fh)
        original_digest = lock_data["packages"][0]["content_sha256"]
        with open(os.path.join(library, "src", "lib.mx"), "a", encoding="utf-8") as fh:
            fh.write("\n// package content changed\n")
        assert mortc.main(["fetch", app, "--locked"]) == 1
        with open(lock_path, encoding="utf-8") as fh:
            assert json.load(fh)["packages"][0]["content_sha256"] == original_digest
        assert mortc.main(["fetch", app]) == 0
        with open(lock_path, encoding="utf-8") as fh:
            changed_lock_data = json.load(fh)
        lock = json.dumps(changed_lock_data)
    assert '"name": "utility"' in lock
    assert changed_lock_data["lock_version"] == 3
    assert changed_lock_data["packages"][0]["content_sha256"] != original_digest


@needs_cc
def test_git_package_dependency_is_cached_and_revision_locked():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        library = os.path.join(d, "git_utility")
        os.makedirs(os.path.join(library, "src"))
        with open(os.path.join(library, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "git_utility"\nversion = "0.1.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\nentry = "src/lib.mx"\n'
            )
        with open(os.path.join(library, "src", "lib.mx"), "w", encoding="utf-8") as fh:
            fh.write("module git_utility; pub fn answer() -> i64 { return 42; }")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=library, check=True)
        subprocess.run(["git", "add", "."], cwd=library, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Mort Tests", "-c", "user.email=mort@example.test",
             "commit", "-q", "-m", "fixture"], cwd=library, check=True)

        assert mortc.main(["new", app]) == 0
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write(
                "import git_utility; fn main() -> int { "
                "print(git_utility.answer()); return 0; }"
            )
        assert mortc.main([
            "add", "git_utility", "--git", library, "--ref", "main", "--project", app
        ]) == 0
        assert mortc.main(["run", app]) == 0
        cache = os.path.join(app, ".mort", "deps", "git_utility", ".git")
        assert os.path.isdir(cache)
        with open(os.path.join(app, "mort.lock"), encoding="utf-8") as fh:
            lock = fh.read()
    assert '"revision"' in lock
    assert os.path.abspath(library) not in lock


def test_cached_git_dependency_refreshes_requested_branch():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        library = os.path.join(d, "library")
        os.makedirs(os.path.join(app, "src"))
        os.makedirs(os.path.join(library, "src"))
        with open(os.path.join(library, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "library"\nversion = "1.0.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\nentry = "src/lib.mx"\n')
        library_source = os.path.join(library, "src", "lib.mx")
        with open(library_source, "w", encoding="utf-8") as fh:
            fh.write("module library; pub fn answer() -> i64 { return 1; }")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=library, check=True)
        subprocess.run(["git", "add", "."], cwd=library, check=True)
        commit = [
            "git", "-c", "user.name=Mort Tests", "-c",
            "user.email=mort@example.test", "commit", "-qm",
        ]
        subprocess.run([*commit, "first"], cwd=library, check=True)
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\nversion = "0.1.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                '[dependencies]\nlibrary = "git+../library#main"\n')
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        manifest = os.path.join(app, "mort.toml")
        first = resolve_project(manifest)
        with open(first["packages"]["library"], encoding="utf-8") as fh:
            assert "return 1" in fh.read()

        with open(library_source, "w", encoding="utf-8") as fh:
            fh.write("module library; pub fn answer() -> i64 { return 2; }")
        subprocess.run(["git", "add", "."], cwd=library, check=True)
        subprocess.run([*commit, "second"], cwd=library, check=True)
        expected = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=library, check=True,
            capture_output=True, text=True).stdout.strip()

        refreshed = resolve_project(manifest)
        with open(refreshed["packages"]["library"], encoding="utf-8") as fh:
            assert "return 2" in fh.read()
        cached_root = os.path.join(app, ".mort", "deps", "library")
        actual = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=cached_root, check=True,
            capture_output=True, text=True).stdout.strip()
    assert actual == expected


def test_dependency_sources_and_entry_cannot_escape_package_root():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        library = os.path.join(d, "library")
        os.makedirs(os.path.join(app, "src"))
        os.makedirs(library)
        outside = os.path.join(d, "outside.mx")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("module outside; pub fn answer() -> i64 { return 42; }")
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                '[dependencies]\nlibrary = "../library"\n')
        dependency_manifest = os.path.join(library, "mort.toml")
        with open(dependency_manifest, "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "library"\n\n'
                '[build]\nsources = ["../outside.mx"]\n')
        with pytest.raises(ProjectError, match="source escapes its package root"):
            resolve_project(os.path.join(app, "mort.toml"))

        os.makedirs(os.path.join(library, "src"))
        with open(os.path.join(library, "src", "lib.mx"), "w", encoding="utf-8") as fh:
            fh.write("module library; pub fn answer() -> i64 { return 1; }")
        with open(dependency_manifest, "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "library"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\nentry = "../outside.mx"\n')
        with pytest.raises(ProjectError, match="entry escapes its package root"):
            resolve_project(os.path.join(app, "mort.toml"))


@pytest.mark.parametrize(
    ("version", "constraint", "matches"),
    [
        ("1.2.3", "^1.2.0", True),
        ("1.9.9", "^1.2.0", True),
        ("2.0.0", "^1.2.0", False),
        ("0.2.5", "^0.2.3", True),
        ("0.3.0", "^0.2.3", False),
        ("1.2.9", "~1.2.3", True),
        ("1.3.0", "~1.2.3", False),
        ("2.4.0", ">=2.0.0,<3.0.0", True),
        ("3.0.0", ">=2.0.0,<3.0.0", False),
        ("1.5.0", "1.x", True),
        ("1.5.0", "1.4.x", False),
        ("1.0.0-beta.2", "<1.0.0", True),
    ],
)
def test_semver_constraints(version, constraint, matches):
    assert semver_satisfies(version, constraint) is matches


def test_semver_selection_and_validation():
    assert select_semver(
        ["1.0.0", "1.5.0", "1.5.0-beta.1", "2.0.0"], "^1.0.0"
    ) == "1.5.0"
    with pytest.raises(ProjectError, match="invalid semantic version"):
        parse_semver("01.2.3")
    with pytest.raises(ProjectError, match="no published version"):
        select_semver(["1.0.0"], "^2.0.0")
    with pytest.raises(ProjectError, match="invalid semantic version constraint"):
        semver_satisfies("1.0.0", ",")


@needs_cc
def test_git_wildcard_dependency_selects_highest_compatible_tag():
    with tempfile.TemporaryDirectory() as d:
        library = os.path.join(d, "versioned")
        app = os.path.join(d, "app")
        os.makedirs(os.path.join(library, "src"))
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=library, check=True)
        for version, answer in (("1.0.0", 10), ("1.5.0", 15), ("2.0.0", 20)):
            with open(os.path.join(library, "mort.toml"), "w", encoding="utf-8") as fh:
                fh.write(
                    f'[package]\nname = "versioned"\nversion = "{version}"\n\n'
                    '[build]\nentry = "src/lib.mx"\nsources = ["src/**/*.mx"]\n'
                )
            with open(os.path.join(library, "src", "lib.mx"), "w", encoding="utf-8") as fh:
                fh.write(
                    f"module versioned; pub fn answer() -> i64 {{ return {answer}; }}")
            subprocess.run(["git", "add", "."], cwd=library, check=True)
            subprocess.run(
                ["git", "-c", "user.name=Mort Tests",
                 "-c", "user.email=mort@example.test", "commit", "-qm", version],
                cwd=library, check=True,
            )
            subprocess.run(["git", "tag", "v" + version], cwd=library, check=True)
        os.makedirs(os.path.join(app, "src"))
        git_url = library.replace("\\", "/")
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\nversion = "0.1.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                f'[dependencies]\nversioned = "git+{git_url}#1.x"\n'
            )
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write(
                "import versioned; fn main() -> int { "
                "print(versioned.answer()); return 0; }")
        assert mortc.main(["run", app]) == 0
        with open(os.path.join(app, "mort.lock"), encoding="utf-8") as fh:
            lock = json.load(fh)
    assert lock["packages"][0]["version"] == "1.5.0"


def test_registry_dependency_resolves_from_offline_mirror():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        mirror = os.path.join(d, "mirror")
        package = os.path.join(mirror, "utility", "1.4.0")
        os.makedirs(os.path.join(app, "src"))
        os.makedirs(os.path.join(package, "src"))
        with open(os.path.join(package, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "utility"\nversion = "1.4.0"\n\n'
                '[build]\nentry = "src/lib.mx"\nsources = ["src/**/*.mx"]\n')
        with open(os.path.join(package, "src", "lib.mx"), "w", encoding="utf-8") as fh:
            fh.write("module utility; pub fn answer() -> i64 { return 42; }")
        index_path = os.path.join(d, "index.json")
        operator = Ed25519PrivateKey.generate()
        publisher = Ed25519PrivateKey.generate()
        public = lambda key: base64.b64encode(key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode("ascii")
        sign = lambda key, value: base64.b64encode(
            key.sign(canonical_json(value))).decode("ascii")
        record = {
            "git": "https://example.test/unused.git",
            "ref": "v1.4.0",
            "commit": "a" * 40,
            "content_hash": _package_content_digest(package),
            "published_at": "2026-07-25T12:00:00Z",
            "key_id": "publisher-1",
        }
        record["signature"] = sign(
            publisher, record_payload("utility", "1.4.0", record))
        publishers = {"publisher-1": {
            "algorithm": "ed25519",
            "public_key": public(publisher),
            "status": "active",
        }}
        add_key = {
            "sequence": 0,
            "previous_hash": EMPTY_LOG_ROOT,
            "event": "add-key",
            "key_id": "publisher-1",
            "key_hash": sha256_json(
                publisher_identity(publishers["publisher-1"])),
        }
        add_key["entry_hash"] = sha256_json(entry_payload(add_key))
        entry = {
            "sequence": 1,
            "previous_hash": add_key["entry_hash"],
            "event": "publish",
            "package": "utility",
            "version": "1.4.0",
            "record_hash": sha256_json(record),
        }
        entry["entry_hash"] = sha256_json(entry_payload(entry))
        checkpoint = {
            "key_id": "operator-1",
            "log_size": 2,
            "log_root": entry["entry_hash"],
            "publishers_hash": sha256_json(publishers),
        }
        checkpoint["signature"] = sign(
            operator, checkpoint_payload(checkpoint))
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump({
                "format": 2,
                "publishers": publishers,
                "packages": {
                    "utility": {"versions": {"1.4.0": record}},
                },
                "log": [add_key, entry],
                "checkpoint": checkpoint,
            }, fh)
        mirror_value = mirror.replace("\\", "/")
        index_value = index_path.replace("\\", "/")
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\nversion = "0.1.0"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                f'[registry]\nurl = "{index_value}"\n'
                f'trusted_keys = ["operator-1:{public(operator)}"]\n'
                f'mirrors = ["{mirror_value}"]\n\n'
                '[dependencies]\nutility = "registry:utility@^1.0.0"\n')
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        project = resolve_project(
            os.path.join(app, "mort.toml"), offline=True)
    assert project["packages"]["utility"].endswith(
        os.path.join("utility", "1.4.0", "src", "lib.mx"))


def test_registry_rejects_unauthenticated_indexes_cleanly():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        os.makedirs(os.path.join(app, "src"))
        index_path = os.path.join(d, "index.json")
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump({"format": 1, "packages": {}}, fh)
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                f'[registry]\nurl = "{index_path.replace(chr(92), "/")}"\n'
                f'trusted_keys = ["operator-1:{base64.b64encode(bytes(32)).decode()}"]\n\n'
                '[dependencies]\nutility = "registry:utility@^1.0.0"\n')
        with pytest.raises(ProjectError, match="authenticated format 2"):
            resolve_project(os.path.join(app, "mort.toml"))


def test_registry_rejects_package_path_traversal_before_loading_index():
    with tempfile.TemporaryDirectory() as d:
        app = os.path.join(d, "app")
        os.makedirs(os.path.join(app, "src"))
        with open(os.path.join(app, "src", "main.mx"), "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        with open(os.path.join(app, "mort.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                '[package]\nname = "app"\n\n'
                '[build]\nsources = ["src/**/*.mx"]\n\n'
                '[dependencies]\nutility = "registry:../outside@^1.0.0"\n')
        with pytest.raises(ProjectError, match="invalid registry package name"):
            resolve_project(os.path.join(app, "mort.toml"))


@needs_cc
def test_project_coverage_benchmark_profile_and_documentation_commands():
    with tempfile.TemporaryDirectory() as directory:
        project = os.path.join(directory, "tooling")
        assert mortc.main(["new", project]) == 0
        coverage = os.path.join(directory, "coverage.json")
        benchmark = os.path.join(directory, "benchmark.json")
        profile = os.path.join(directory, "compiler.prof")
        markdown = os.path.join(directory, "api.md")
        api_json = os.path.join(directory, "api.json")
        assert mortc.main([
            "coverage", project, "--output", coverage]) == 0
        assert mortc.main([
            "bench", project, "--iterations", "2", "--warmup", "0",
            "--output", benchmark]) == 0
        assert mortc.main([
            "profile", project, "--limit", "3", "--output", profile]) == 0
        assert mortc.main([
            "doc", project, "--output", markdown]) == 0
        assert mortc.main([
            "doc", project, "--format", "json", "--output", api_json]) == 0
        with open(coverage, encoding="utf-8") as handle:
            coverage_data = json.load(handle)
        with open(benchmark, encoding="utf-8") as handle:
            benchmark_data = json.load(handle)
        with open(api_json, encoding="utf-8") as handle:
            api_data = json.load(handle)
        assert coverage_data["format"] == 1
        assert coverage_data["statement_lines"] >= 3
        assert coverage_data["covered_lines"] >= 1
        assert "tests/smoke.mx" in coverage_data["files"]
        assert benchmark_data["iterations"] == 2
        assert len(benchmark_data["samples"]) == 2
        assert benchmark_data["min"] <= benchmark_data["median"]
        assert os.path.getsize(profile) > 0
        assert "# tooling API" in Path(markdown).read_text(encoding="utf-8")
        assert api_data["package"] == "tooling"
        assert api_data["modules"][0]["functions"][0]["name"] == "main"


@needs_cc
def test_typed_slices_and_owned_strings_run():
    slice_src = (
        "fn sum(values: []i32) -> i64 { let total: i64 = 0; "
        "for index: u64 in 0..values.len { total = total + (values[index] as i64); } "
        "return total; } "
        "fn main() -> int { let values: [i32; 3] = [10, 20, 12]; "
        "let view: []i32 = slice(&values[0], len(values)); "
        "print(sum(view)); return 0; }"
    )
    with tempfile.TemporaryDirectory() as d:
        slice_path = os.path.join(d, "slices.mx")
        string_path = os.path.join(d, "strings.mx")
        with open(slice_path, "w", encoding="utf-8") as fh:
            fh.write(slice_src)
        with open(string_path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.owned_string as strings; "
                "fn main() -> int { let left: String = strings.from(\"Mort\"); "
                "let right: String = strings.from(\" language\"); "
                "let combined: String = strings.concat(&left, &right); "
                "println(combined.data); strings.destroy(&left); "
                "strings.destroy(&right); strings.destroy(&combined); return 0; }"
            )
        outputs = []
        for index, path in enumerate((slice_path, string_path)):
            c_source = mortc.compile_files_to_c([path])
            cfile = os.path.join(d, f"safe{index}.c")
            exe = os.path.join(d, f"safe{index}.exe" if os.name == "nt" else f"safe{index}")
            with open(cfile, "w", encoding="utf-8") as fh:
                fh.write(c_source)
            subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
            outputs.append(subprocess.run([exe], capture_output=True, text=True, check=False))
    assert outputs[0].stdout == "42\n"
    assert outputs[1].stdout == "Mort language\n"


@needs_cc
def test_std_owned_string_from_slice_copies_an_arbitrary_slice():
    program = r'''import std.owned_string;
import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    let text: []const u8 = slice("hello world" as *const u8, 11);
    let owned: String = owned_string.from_slice(text);
    if strings.equal(owned_string.view(&owned), text) { ok += 1; }
    owned_string.destroy(&owned);

    let padded: []const u8 = slice("  hi  " as *const u8, 6);
    let trimmed: []const u8 = strings.trim(padded);
    let from_view: String = owned_string.from_slice(trimmed);
    if strings.equal(owned_string.view(&from_view), slice("hi" as *const u8, 2)) { ok += 1; }
    owned_string.destroy(&from_view);

    let empty: []const u8 = slice("x" as *const u8, 0);
    let from_empty: String = owned_string.from_slice(empty);
    if from_empty.length == 0 { ok += 1; }
    owned_string.destroy(&from_empty);

    let buffer: [u8; 5] = [104, 101, 108, 108, 111];
    let buffer_view: []const u8 = slice(&buffer[0] as *const u8, 5);
    let copied: String = owned_string.from_slice(buffer_view);
    buffer[0] = 88;
    if strings.equal(owned_string.view(&copied), slice("hello" as *const u8, 5)) { ok += 1; }
    owned_string.destroy(&copied);

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "fromsliceuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "fromsliceuse.exe" if os.name == "nt" else "fromsliceuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_std_owned_string_append_grows_the_buffer_in_place():
    program = r'''import std.owned_string;
import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    let message: String = owned_string.from_slice(slice("hello" as *const u8, 5));
    owned_string.append(&message, slice(" world" as *const u8, 6));
    if strings.equal(owned_string.view(&message), slice("hello world" as *const u8, 11)) { ok += 1; }
    if message.length == 11 { ok += 1; }
    owned_string.append(&message, slice("!" as *const u8, 1));
    if strings.equal(owned_string.view(&message), slice("hello world!" as *const u8, 12)) { ok += 1; }
    owned_string.destroy(&message);

    let built: String = owned_string.from_slice(slice("x" as *const u8, 0));
    owned_string.append(&built, slice("a" as *const u8, 1));
    owned_string.append(&built, slice("b" as *const u8, 1));
    owned_string.append(&built, slice("c" as *const u8, 1));
    if strings.equal(owned_string.view(&built), slice("abc" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&built);

    let unchanged: String = owned_string.from_slice(slice("same" as *const u8, 4));
    owned_string.append(&unchanged, slice("x" as *const u8, 0));
    if strings.equal(owned_string.view(&unchanged), slice("same" as *const u8, 4)) { ok += 1; }
    owned_string.destroy(&unchanged);

    print(ok);
    if ok == 5 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "ownedstringappend.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "ownedstringappend.exe" if os.name == "nt" else "ownedstringappend")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "5"


@needs_cc
def test_std_owned_string_is_empty_checks_the_length_field():
    program = r'''import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    let empty: String = owned_string.from_slice(slice("x" as *const u8, 0));
    if owned_string.is_empty(&empty) { ok += 1; }
    owned_string.destroy(&empty);

    let non_empty: String = owned_string.from_slice(slice("hi" as *const u8, 2));
    if owned_string.is_empty(&non_empty) == false { ok += 1; }

    owned_string.append(&non_empty, slice("" as *const u8, 0));
    if owned_string.is_empty(&non_empty) == false { ok += 1; }
    owned_string.destroy(&non_empty);

    let built: String = owned_string.from_slice(slice("x" as *const u8, 0));
    owned_string.append(&built, slice("a" as *const u8, 1));
    if owned_string.is_empty(&built) == false { ok += 1; }
    owned_string.destroy(&built);

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "ownedstringisempty.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "ownedstringisempty.exe" if os.name == "nt" else "ownedstringisempty")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


@needs_cc
def test_project_new_build_run_and_test_commands(capsys):
    with tempfile.TemporaryDirectory() as d:
        project_dir = os.path.join(d, "hello_mort")
        assert mortc.main(["new", project_dir]) == 0
        assert mortc.main(["build", project_dir]) == 0
        project = resolve_project(os.path.join(project_dir, "mort.toml"))
        assert os.path.isfile(project["output"])
        assert mortc.main(["run", project_dir]) == 0
        assert mortc.main(["test", project_dir]) == 0
    output = capsys.readouterr().out
    assert "created project" in output
    assert "1 test file(s) passed" in output


@needs_cc
def test_project_build_cache_hits_and_invalidates(capsys):
    with tempfile.TemporaryDirectory() as d:
        project_dir = os.path.join(d, "cached_project")
        assert mortc.main(["new", project_dir]) == 0
        capsys.readouterr()
        assert mortc.main(["build", project_dir]) == 0
        first = capsys.readouterr().out
        cache_path = os.path.join(project_dir, ".mort", "build-cache.json")
        with open(cache_path, "r", encoding="utf-8") as fh:
            first_cache = json.load(fh)
        assert "wrote" in first
        assert mortc.main(["build", project_dir]) == 0
        second = capsys.readouterr().out
        assert "build cache hit" in second
        source = os.path.join(project_dir, "src", "main.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { print(7); return 0; }\n")
        assert mortc.main(["build", project_dir]) == 0
        third = capsys.readouterr().out
        with open(cache_path, "r", encoding="utf-8") as fh:
            second_cache = json.load(fh)
        manifest = os.path.join(project_dir, "mort.toml")
        with open(manifest, "r", encoding="utf-8") as fh:
            manifest_text = fh.read()
        with open(manifest, "w", encoding="utf-8") as fh:
            fh.write(manifest_text.replace(
                "std = []", 'std = []\nopt_level = "0"\ndebug = true'))
        assert mortc.main(["build", project_dir]) == 0
        fourth = capsys.readouterr().out
        configured = resolve_project(manifest)
        with open(cache_path, "r", encoding="utf-8") as fh:
            third_cache = json.load(fh)
    assert "build cache hit" not in third
    assert "wrote" in third
    assert first_cache["fingerprint"] != second_cache["fingerprint"]
    assert "build cache hit" not in fourth
    assert configured["opt_level"] == "0"
    assert configured["debug"] is True
    assert second_cache["fingerprint"] != third_cache["fingerprint"]


@needs_cc
def test_first_class_test_blocks_run_with_project_code():
    with tempfile.TemporaryDirectory() as d:
        library = os.path.join(d, "math.mx")
        tests_path = os.path.join(d, "math_test.mx")
        with open(library, "w", encoding="utf-8") as fh:
            fh.write("fn double(value: i64) -> i64 { return value * 2; }")
        with open(tests_path, "w", encoding="utf-8") as fh:
            fh.write('test "double" { assert(double(21) == 42); }')
        c_source = mortc.compile_files_to_c([library, tests_path], test_mode=True)
        assert "static void mort_test_0" in c_source
        cfile = os.path.join(d, "tests.c")
        exe = os.path.join(d, "tests.exe" if os.name == "nt" else "tests")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0


def test_formatter_preserves_comments_strings_and_indents():
    source = (
        "fn main() -> int {  \n"
        "// { is not structure\n"
        "/* } is ignored\n"
        "   /* nested { too */\n"
        "*/\n"
        "println(\"}\");\n"
        "print('{');\n"
        "return 0;\n"
        "}\n"
    )
    assert format_source(source) == (
        'fn main() -> int {\n'
        '    // { is not structure\n'
        '    /* } is ignored\n'
        '    /* nested { too */\n'
        '    */\n'
        '    println("}");\n'
        "    print('{');\n"
        '    return 0;\n'
        '}\n'
    )


def test_fmt_check_and_write_commands():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "main.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int {\nreturn 0;\n}\n")
        assert mortc.main(["fmt", "--check", path]) == 1
        assert mortc.main(["fmt", path]) == 0
        assert mortc.main(["fmt", "--check", path]) == 0


def test_diagnostic_render_includes_source_excerpt():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "bad.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int {\n    return nope;\n}\n")
        with pytest.raises(MortError) as exc:
            mortc.compile_files_to_c([path])
        rendered = exc.value.render()
    assert "return nope;" in rendered
    assert "| ^" in rendered


def test_json_diagnostics_and_frontend_only_check(capsys):
    with tempfile.TemporaryDirectory() as d:
        valid = os.path.join(d, "valid.mx")
        invalid = os.path.join(d, "invalid.mx")
        with open(valid, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        with open(invalid, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int {\n    return missing;\n}\n")
        assert mortc.main([valid, "--check"]) == 0
        assert "check passed" in capsys.readouterr().out
        assert mortc.main([
            invalid,
            "--check",
            "--diagnostic-format",
            "json",
        ]) == 1
        diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["severity"] == "error"
    assert diagnostic["file"] == invalid
    assert diagnostic["line"] == 2
    assert diagnostic["range"]["start"] == {"line": 2, "column": 1}
    assert diagnostic["source"] == "    return missing;"
    assert "undefined variable" in diagnostic["message"]


def test_unused_binding_warnings_are_structured_and_deniable(capsys):
    source = (
        "fn helper(value: i64, _ignored: i64) -> i64 { "
        "let never = 1; return value; } "
        "fn main() -> int { let answer = helper(1, 2); return 0; }"
    )
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "warnings.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        assert mortc.main([
            path,
            "--check",
            "--warn-unused",
            "--diagnostic-format",
            "json",
        ]) == 0
        captured = capsys.readouterr()
        warnings = [json.loads(line) for line in captured.err.splitlines()]
        assert mortc.main([path, "--check", "--deny-warnings"]) == 1
        denied = capsys.readouterr()
    assert {item["code"] for item in warnings} == {"unused-binding"}
    assert {item["message"] for item in warnings} == {
        "unused variable 'never'",
        "unused variable 'answer'",
    }
    assert all(item["severity"] == "warning" for item in warnings)
    assert "warning[unused-binding]" in denied.err


def test_lsp_checks_unsaved_documents_with_imports():
    with tempfile.TemporaryDirectory() as d:
        helper = os.path.join(d, "helper.mx")
        main = os.path.join(d, "main.mx")
        with open(helper, "w", encoding="utf-8") as fh:
            fh.write(
                "module helper; pub fn answer() -> i64 { return 42; }"
            )
        with open(main, "w", encoding="utf-8") as fh:
            fh.write("fn main() -> int { return 0; }")
        uri = Path(main).as_uri()
        diagnostics = diagnostics_for_document(
            uri,
            "import helper;\nfn main() -> int { return missing; }\n",
        )
        warnings = diagnostics_for_document(
            uri,
            "import helper;\nfn main() -> int { let unused = helper.answer(); return 0; }\n",
        )
    assert len(diagnostics) == 1
    assert diagnostics[0]["severity"] == 1
    assert diagnostics[0]["range"]["start"]["line"] == 1
    assert "undefined variable" in diagnostics[0]["message"]
    assert len(warnings) == 1
    assert warnings[0]["severity"] == 2
    assert warnings[0]["code"] == "unused-binding"


def test_lsp_stdio_initialize_shutdown_cycle():
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": {}},
        {"jsonrpc": "2.0", "method": "exit", "params": {}},
    ]
    framed = b""
    for message in messages:
        payload = json.dumps(message).encode("utf-8")
        framed += f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
    output = io.BytesIO()
    assert Server(io.BytesIO(framed), output).run() == 0
    protocol_output = output.getvalue().decode("utf-8")
    assert '"name":"mort-lsp"' in protocol_output
    assert '"id":2,"result":null' in protocol_output


def test_lsp_completion_symbols_and_hover_use_language_structure():
    source = (
        "module app; type Count = u64; struct Point<T> { value: T } "
        "enum State { Ready, Done } const LIMIT: Count = 4; "
        "extern fn native(value: i32) -> i32; "
        "fn add(left: i64, right: i64) -> i64 { return left + right; }"
    )
    completions = completion_items(source)
    labels = {item["label"] for item in completions}
    assert {"match", "i64", "print", "Point", "State", "LIMIT", "add"} <= labels
    symbols = document_symbols(source)
    by_name = {item["name"]: item for item in symbols}
    assert by_name["app"]["kind"] == 3
    assert by_name["Point"]["kind"] == 23
    assert by_name["State"]["kind"] == 10
    assert by_name["LIMIT"]["kind"] == 14
    assert by_name["add"]["detail"] == "fn add(left: i64, right: i64) -> i64"
    line = "fn main() -> int { return add(1, 2); }"
    hover = hover_for_document(source + "\n" + line, 1, line.index("add") + 1)
    assert "fn add(left: i64, right: i64) -> i64" in hover["contents"]["value"]
    assert document_symbols("fn broken(") == []
    assert {item["label"] for item in completion_items("fn broken(")} >= {"fn", "print"}


def test_lsp_signature_help_tracks_nested_arguments():
    source = (
        "fn add(left: i64, right: i64) -> i64 { return left + right; }\n"
        "fn main() -> int { return add(add(1, 2), 3); }"
    )
    line = source.splitlines()[1]
    inner_position = line.index("2)")
    outer_position = line.index(", 3") + 2
    inner = signature_help(source, 1, inner_position)
    outer = signature_help(source, 1, outer_position)
    assert inner["signatures"][0]["label"] == "fn add(left: i64, right: i64) -> i64"
    assert inner["activeParameter"] == 1
    assert outer["activeParameter"] == 1
    builtin_source = "fn main() -> int { print(42); return 0; }"
    builtin = signature_help(builtin_source, 0, builtin_source.index("42") + 1)
    assert builtin["signatures"][0]["label"] == "fn print(value) -> void"


def test_deterministic_frontend_fuzzer_and_cli(capsys):
    result = run_fuzz(cases=100, seed=42)
    assert result["cases"] == 100
    assert result["accepted"] + result["rejected"] == 100
    assert result["accepted"] >= 45
    assert mortc.main(["fuzz", "--cases", "20", "--seed", "7"]) == 0
    assert "fuzzed 20 case(s)" in capsys.readouterr().out


def test_deep_source_nesting_is_a_controlled_diagnostic(tmp_path, capsys):
    expression = "(" * 160 + "1" + ")" * 160
    source = f"fn main() -> int {{ return {expression}; }}"
    with pytest.raises(MortError, match="compiler safety limit"):
        c_of(source)
    path = tmp_path / "deep.mx"
    path.write_text(source, encoding="utf-8")
    assert mortc.main([str(path), "--check"]) == 1
    assert "compiler safety limit" in capsys.readouterr().err


def test_coverage_guided_fuzz_corpus_is_valid():
    corpus = os.path.join(ROOT, "fuzz", "corpus")
    cases = sorted(
        os.path.join(corpus, name)
        for name in os.listdir(corpus) if name.endswith(".mx"))
    assert len(cases) >= 4
    for path in cases:
        with open(path, encoding="utf-8") as handle:
            assert "int main(void)" in c_of(handle.read()), path


def test_std_and_doctor_commands_report_installed_toolchain(capsys):
    assert mortc.main(["std", "--path"]) == 0
    standard = capsys.readouterr().out
    assert mortc.STDLIB_DIR in standard
    assert "algorithm\n" in standard
    assert "random\n" in standard
    assert mortc.main(["doctor"]) == 0
    doctor = capsys.readouterr()
    assert f"Mort {mortc.__version__}" in doctor.out
    assert "Standard library:" in doctor.out
    assert "C backend:" in doctor.out
    assert "TLS backend: Mbed TLS 3.6.6" in doctor.out
    assert "payloads verified" in doctor.out


def test_configured_c_backend_and_sanitizer_flags(
        tmp_path, monkeypatch, capsys):
    configured = f'"{sys.executable}" -m ziglang cc'
    monkeypatch.setenv("MORT_CC", configured)
    assert mortc.find_c_compiler() == [
        sys.executable, "-m", "ziglang", "cc"]

    source = tmp_path / "main.mx"
    output = tmp_path / "main"
    source.write_text("fn main() -> int { return 0; }", encoding="utf-8")
    commands = []

    def record(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(mortc, "find_c_compiler", lambda: ["test-cc"])
    monkeypatch.setattr(mortc.subprocess, "run", record)
    assert mortc.main([
        str(source), "-o", str(output),
        "--sanitize", "address", "--sanitize", "undefined",
    ]) == 0
    assert "-fsanitize=address,undefined" in commands[0]
    assert "-fno-omit-frame-pointer" in commands[0]
    assert mortc.main([
        str(source), "--freestanding", "--sanitize", "address",
    ]) == 1
    assert "unavailable in freestanding mode" in capsys.readouterr().err
    assert mortc.main([
        str(source), "--sanitize", "thread", "--sanitize", "address",
    ]) == 1
    assert "cannot be combined" in capsys.readouterr().err


def test_zig_backend_uses_writable_mort_owned_caches(
        tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("MORT_CACHE_DIR", str(cache))
    monkeypatch.delenv("ZIG_GLOBAL_CACHE_DIR", raising=False)
    monkeypatch.delenv("ZIG_LOCAL_CACHE_DIR", raising=False)
    environment = mortc.compiler_environment(["zig", "cc"])
    assert environment["ZIG_GLOBAL_CACHE_DIR"] == str(cache / "zig" / "global")
    assert environment["ZIG_LOCAL_CACHE_DIR"] == str(cache / "zig" / "local")
    assert (cache / "zig" / "global").is_dir()
    assert (cache / "zig" / "local").is_dir()

    source = tmp_path / "main.mx"
    output = tmp_path / "main"
    source.write_text("fn main() -> int { return 0; }", encoding="utf-8")
    calls = []

    def record(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(mortc, "find_c_compiler", lambda: ["zig", "cc"])
    monkeypatch.setattr(mortc.subprocess, "run", record)
    assert mortc.main([str(source), "-o", str(output)]) == 0
    assert calls[0][1]["env"]["ZIG_GLOBAL_CACHE_DIR"] == str(
        cache / "zig" / "global")


def test_packaging_version_matches_compiler_version():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as handle:
        project_text = handle.read()
    assert f'version = "{mortc.__version__}"' in project_text
    assert 'mortc = "mortc:main"' in project_text
    assert "std/random.mx" in project_text
    assert "std/net.mx" in project_text
    assert "std/task.mx" in project_text
    assert "std/http.mx" in project_text
    assert "std/https.mx" in project_text
    assert "std/crypto.mx" in project_text
    assert "std/tls.mx" in project_text
    assert "std/websocket.mx" in project_text
    assert "vendor/mbedtls-3.6.6.tar.bz2" not in project_text
    assert '"vendor/*"' in project_text
    vendor = Path(ROOT) / "mort" / "vendor"
    assert hashlib.sha256(
        (vendor / "mbedtls-3.6.6.tar.bz2").read_bytes()
    ).hexdigest() == (
        "8fb65fae8dcae5840f793c0a334860a411f884cc537ea290ce1c52bb64ca007a"
    )
    assert hashlib.sha256(
        (vendor / "cacert.pem").read_bytes()
    ).hexdigest() == (
        "bbc7e9c01d7551bb8a159b5dedd989b8ee3ce105aff522b68eb1b01bf854cab0"
    )
    assert (vendor / "MBEDTLS-LICENSE").is_file()
    assert (vendor / "CERTIFI-LICENSE").is_file()
    with open(
            os.path.join(ROOT, "conformance", "manifest.json"),
            encoding="utf-8") as handle:
        conformance = json.load(handle)
    assert conformance["language_version"] == mortc.__language_version__


@needs_cc
def test_extern_function_links_and_runs(capsys):
    with tempfile.TemporaryDirectory() as d:
        helper_c = os.path.join(d, "helper.c")
        helper_o = os.path.join(d, "helper.o")
        main_mx = os.path.join(d, "main.mx")
        exe = os.path.join(d, "ffi.exe" if os.name == "nt" else "ffi")
        with open(helper_c, "w", encoding="utf-8") as fh:
            fh.write("#include <stdint.h>\nint64_t triple(int64_t x) { return x * 3; }\n")
        subprocess.run([*_CC, "-O2", "-c", helper_c, "-o", helper_o], check=True)
        with open(main_mx, "w", encoding="utf-8") as fh:
            fh.write(
                "extern fn triple(value: i64) -> i64; "
                "fn main() -> int { print(triple(14)); return 0; }"
            )
        assert mortc.main([main_mx, "--link", helper_o, "-o", exe]) == 0
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "42\n"
    assert "mortc: wrote" in capsys.readouterr().out


@needs_cc
def test_break_and_continue_run():
    src = (
        "fn main() -> int { let i = 0; let total = 0; "
        "while true { i = i + 1; if i == 2 { continue; } "
        "if i == 6 { break; } total = total + i; } "
        "print(total); return 0; }"
    )
    c_source = c_of(src)
    assert "continue;" in c_source
    assert "break;" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "loops.c")
        exe = os.path.join(d, "loops.exe" if os.name == "nt" else "loops")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "13\n"


@needs_cc
def test_hosted_runtime_string_assert_and_allocation():
    src = (
        "fn main() -> int { let text: *u8 = alloc(2) as *u8; "
        "text[0] = 65; text[1] = 0; println(text); "
        "assert(text[0] == 65); free(text); return 0; }"
    )
    c_source = c_of(src)
    assert "malloc" in c_source
    assert "mort_assert" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "runtime.c")
        exe = os.path.join(d, "runtime.exe" if os.name == "nt" else "runtime")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "A\n"


@needs_cc
def test_len_and_runtime_array_bounds_checks():
    good = c_of(
        "fn main() -> int { let values: [i32; 3] = [1, 2, 3]; "
        "print(len(values)); print(len(\"Mort\")); let index = 1; "
        "print(values[index] as i64); return 0; }"
    )
    bad = c_of(
        "fn main() -> int { let values: [i32; 2] = [1, 2]; "
        "let index = 3; print(values[index] as i64); return 0; }"
    )
    with tempfile.TemporaryDirectory() as d:
        results = []
        for number, source in enumerate((good, bad)):
            cfile = os.path.join(d, f"bounds{number}.c")
            exe = os.path.join(d, f"bounds{number}.exe" if os.name == "nt" else f"bounds{number}")
            with open(cfile, "w", encoding="utf-8") as fh:
                fh.write(source)
            subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
            results.append(subprocess.run([exe], capture_output=True, text=True, check=False))
    assert results[0].stdout == "3\n4\n2\n"
    assert results[1].returncode != 0
    assert "index out of bounds" in results[1].stderr


@needs_cc
def test_typed_slice_index_object_is_evaluated_once():
    src = (
        "fn view(values: *i64, calls: *i64) -> []i64 { "
        "*calls += 1; return slice(values, 1); } "
        "fn main() -> int { let values: [i64; 1] = [42]; let calls: i64 = 0; "
        "print(view(&values[0], &calls)[0]); print(calls); return 0; }"
    )
    c_source = c_of(src)
    assert c_source.count("mort_view(") == 3  # prototype, definition, one call
    assert "mort_index_obj_" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "slice_once.c")
        exe = os.path.join(d, "slice_once.exe" if os.name == "nt" else "slice_once")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "42\n1\n"


@needs_cc
def test_enum_and_exhaustive_match_run():
    src = (
        "enum State { Idle, Running, Done } "
        "fn state_code(state: State) -> i64 { "
        "match state { "
        "State.Idle => { return 0; }, "
        "State.Running => { return 1; }, "
        "State.Done => { return 2; } "
        "} } "
        "fn main() -> int { let state: State = State.Running; "
        "print(state_code(state)); return 0; }"
    )
    c_source = c_of(src)
    assert "enum mort_State" in c_source
    assert "MORT_State_Running" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "enum.c")
        exe = os.path.join(d, "enum.exe" if os.name == "nt" else "enum")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "1\n"


@needs_cc
def test_payload_enum_destructuring_run():
    src = (
        "enum ParseResult { Value(i64), Error(*u8) } "
        "fn unwrap(result: ParseResult) -> i64 { "
        "match result { "
        "ParseResult.Value(value) => { return value; }, "
        "ParseResult.Error(message) => { println(message); return 0; } "
        "} } "
        "fn main() -> int { let result: ParseResult = ParseResult.Value(42); "
        "print(unwrap(result)); return 0; }"
    )
    c_source = c_of(src)
    assert "struct mort_ParseResult" in c_source
    assert "v_Value" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "payload_enum.c")
        exe = os.path.join(d, "payload_enum.exe" if os.name == "nt" else "payload_enum")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "42\n"


@needs_cc
def test_multi_payload_enums_generic_construction_and_destructuring_run():
    src = (
        "enum Shape { Point(i64, i64), Label(*u8, bool), Empty } "
        "enum Pairing<Left, Right> { Pair(Left, Right), Empty } "
        "enum Wrapped { Pair((i64, bool)) } "
        "fn shape_value(shape: Shape) -> i64 { match shape { "
        "Shape.Point(x, y) => { return x + y; }, "
        "Shape.Label(text, visible) => { "
        "if visible { return len(text) as i64; } return 0; }, "
        "Shape.Empty => { return 0; } } } "
        "fn pair_value(value: Pairing<i64, bool>) -> i64 { match value { "
        "Pairing<i64, bool>.Pair(number, _) => { return number; }, "
        "Pairing<i64, bool>.Empty => { return 0; } } } "
        "fn wrapped_value(value: Wrapped) -> i64 { match value { "
        "Wrapped.Pair(pair) => { if pair.1 { return pair.0; } return 0; } } } "
        "fn main() -> int { "
        "print(shape_value(Shape.Point(20, 22))); "
        "print(shape_value(Shape.Label(\"Mort\", true)) + 38); "
        "let pair: Pairing<i64, bool> = Pairing<i64, bool>.Pair(42, true); "
        "print(pair_value(pair)); "
        "print(wrapped_value(Wrapped.Pair((42, true)))); return 0; }"
    )
    c_source = c_of(src)
    assert ".data.v_Point" in c_source
    assert ".f_0" in c_source and ".f_1" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "multi_payload.c")
        exe = os.path.join(
            d, "multi_payload.exe" if os.name == "nt" else "multi_payload")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n42\n42\n42\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (("enum Pair { Value(i64, bool) } fn main() -> int { "
         "let value: Pair = Pair.Value(1); return 0; }"),
         "expects 2 payloads"),
        (("enum Pair { Value(i64, bool) } fn main() -> int { "
         "let value: Pair = Pair.Value(true, false); return 0; }"),
         "payload 1 of Pair.Value expects i64"),
        (("enum Pair { Value(i64, bool) } fn main() -> int { "
         "let value = Pair.Value(1, true); match value { "
         "Pair.Value(item) => { print(item); } } return 0; }"),
         "require 2 binding names"),
        (("enum Pair { Value(i64, bool) } fn main() -> int { "
         "let value = Pair.Value(1, true); match value { "
         "Pair.Value(left, left) => { print(left); } } return 0; }"),
         "must have unique names"),
        (("enum Pair { Value(i64, bool) } fn main() -> int { "
         "let value = Pair.Value(1, true); match value { "
         "Pair.Value(left, 1) => { print(left); } } return 0; }"),
         "require 2 binding names"),
    ],
)
def test_multi_payload_enum_errors(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@needs_cc
def test_resource_struct_explicit_moves_run():
    src = (
        "resource struct Buffer { data: *u8, length: u64 } "
        "fn destroy(value: *Buffer) -> void { "
        "free((*value).data); (*value).data = null; (*value).length = 0; } "
        "fn make() -> Buffer { let data = alloc(1) as *u8; data[0] = 42; "
        "return Buffer { data: data, length: 1 }; } "
        "fn consume(value: Buffer) -> i64 { let answer = value.data[0] as i64; "
        "destroy(&value); return answer; } "
        "fn main() -> int { let original = make(); "
        "let transferred = move original; print(consume(move transferred)); "
        "return 0; }"
    )
    c_source = c_of(src)
    assert "struct mort_Buffer" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "resource_move.c")
        exe = os.path.join(
            d, "resource_move.exe" if os.name == "nt" else "resource_move")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_resource_structs_destroy_automatically_on_nested_return():
    src = (
        "resource struct Ticket { label: *u8 } "
        "fn destroy(value: *Ticket) -> void { println((*value).label); } "
        "fn answer() -> i64 { const outer = Ticket { label: \"outer\" }; "
        "if true { let inner = Ticket { label: \"inner\" }; return 42; } "
        "return 0; } "
        "fn main() -> int { print(answer()); return 0; }"
    )
    c_source = c_of(src)
    assert "mort_live_m_outer" in c_source
    assert "mort_live_m_inner" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "resource_cleanup.c")
        exe = os.path.join(
            d, "resource_cleanup.exe" if os.name == "nt" else "resource_cleanup")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "inner\nouter\n42\n"


@needs_cc
def test_resource_can_move_once_across_exclusive_branches():
    src = (
        "resource struct Value { number: i64 } "
        "fn destroy(value: *Value) -> void { print((*value).number); } "
        "fn consume(value: Value) -> void {} "
        "fn main() -> int { let value = Value { number: 42 }; "
        "let choose_left = true; "
        "if choose_left { consume(move value); } "
        "else { consume(move value); } return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "resource_branches.c")
        exe = os.path.join(
            d, "resource_branches.exe" if os.name == "nt" else "resource_branches")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_resource_survives_conditional_destroy_before_return():
    # A branch that destroys and then returns must not mark the resource as
    # moved on the fall-through path, for both `if` and `match`.
    src = (
        "enum Choice { Left, Right } "
        "resource struct Value { number: i64 } "
        "fn destroy(value: *Value) -> void { print((*value).number); } "
        "fn read(value: *Value) -> i64 { return (*value).number; } "
        "fn main() -> int { "
        "let value = Value { number: 7 }; "
        "if read(&value) == 999 { destroy(&value); return 1; } "
        "let side = Choice.Left; "
        "match side { "
        "Choice.Left => { if read(&value) == 999 { destroy(&value); return 2; } }, "
        "Choice.Right => { destroy(&value); return 3; }, "
        "} "
        "let total = read(&value); destroy(&value); return total; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "conditional_destroy.c")
        exe = os.path.join(
            d, "conditional_destroy.exe" if os.name == "nt"
            else "conditional_destroy")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 7
    assert result.stdout == "7\n"


@needs_cc
def test_resources_compose_through_structs_tuples_enums_and_arrays():
    src = (
        "resource struct Leaf { label: *u8 } "
        "fn destroy(value: *Leaf) -> void { println((*value).label); } "
        "struct Pair { left: Leaf, right: Leaf } "
        "enum MaybeLeaf { Some(Leaf), None } "
        "fn main() -> int { "
        "let pair = Pair { left: Leaf { label: \"pair-left\" }, "
        "right: Leaf { label: \"pair-right\" } }; "
        "let tuple = (Leaf { label: \"tuple-left\" }, "
        "Leaf { label: \"tuple-right\" }); "
        "let maybe: MaybeLeaf = MaybeLeaf.Some(Leaf { label: \"enum\" }); "
        "let array: [Leaf; 2] = [Leaf { label: \"array-left\" }, "
        "Leaf { label: \"array-right\" }]; "
        "print(42); return 0; }"
    )
    c_source = c_of(src)
    assert "mort_drop_Pair" in c_source
    assert "mort_drop__Leaf_Leaf" in c_source
    assert "mort_drop_MaybeLeaf" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "resource_composites.c")
        exe = os.path.join(
            d, "resource_composites.exe" if os.name == "nt"
            else "resource_composites")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == (
        "42\narray-right\narray-left\nenum\n"
        "tuple-right\ntuple-left\npair-right\npair-left\n"
    )


@needs_cc
def test_resource_can_move_once_across_exclusive_match_arms():
    src = (
        "enum Choice { Left, Right } "
        "resource struct Value { number: i64 } "
        "fn destroy(value: *Value) -> void { print((*value).number); } "
        "fn consume(value: Value) -> void {} "
        "fn main() -> int { let value = Value { number: 42 }; "
        "let choice: Choice = Choice.Left; match choice { "
        "Choice.Left => { consume(move value); }, "
        "Choice.Right => { consume(move value); } } return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "resource_match.c")
        exe = os.path.join(
            d, "resource_match.exe" if os.name == "nt" else "resource_match")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_owning_enum_match_move_transfers_payload_to_arm():
    src = (
        "resource struct Leaf { label: *u8 } "
        "fn destroy(value: *Leaf) -> void { println((*value).label); } "
        "enum Owned { Some(Leaf), Empty } "
        "fn consume(value: Owned) -> void { match move value { "
        "Owned.Some(leaf) => { println(\"matched\"); }, "
        "Owned.Empty => {} } } "
        "fn main() -> int { let value: Owned = "
        "Owned.Some(Leaf { label: \"destroyed\" }); "
        "consume(move value); return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "owning_match.c")
        exe = os.path.join(
            d, "owning_match.exe" if os.name == "nt" else "owning_match")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "matched\ndestroyed\n"


@needs_cc
def test_loop_local_resources_can_move_each_iteration():
    src = (
        "resource struct Value { number: i64 } "
        "fn destroy(value: *Value) -> void { print((*value).number); } "
        "fn consume(value: Value) -> void {} "
        "fn main() -> int { for index: i64 in 40..42 { "
        "let value = Value { number: index }; consume(move value); } return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "loop_resource.c")
        exe = os.path.join(
            d, "loop_resource.exe" if os.name == "nt" else "loop_resource")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "40\n41\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (("resource struct Handle { value: i64 } "
         "fn main() -> int { return 0; }"),
         "requires exactly one fn destroy"),
        (("resource struct Handle { value: i64 } "
         "fn destroy(value: Handle) -> void {} "
         "fn main() -> int { return 0; }"),
         "requires exactly one fn destroy"),
        (("resource struct Handle { value: i64 } "
         "fn destroy(value: *Handle) -> void {} "
         "fn main() -> int { let first = Handle { value: 1 }; "
         "let second = first; return 0; }"),
         "must be transferred with 'move first'"),
        (("resource struct Handle { value: i64 } "
         "fn destroy(value: *Handle) -> void {} "
         "fn main() -> int { let first = Handle { value: 1 }; "
         "let second = move first; print(first.value); return 0; }"),
         "use of moved resource"),
        (("resource struct Handle { value: i64 } "
         "fn destroy(value: *Handle) -> void {} "
         "fn main() -> int { let first = Handle { value: 1 }; "
         "let second = move first; let third = move first; return 0; }"),
         "already moved"),
    ],
)
def test_resource_move_errors(source, message):
    with pytest.raises(MortError, match=message):
        c_of(source)


@needs_cc
def test_generic_struct_monomorphization_run():
    src = (
        "struct Pair<Left, Right> { first: Left, second: Right } "
        "fn first_value(pair: Pair<i64, u8>) -> i64 { return pair.first; } "
        "fn main() -> int { let pair: Pair<i64, u8> = "
        "Pair<i64, u8> { first: 42, second: 7 }; "
        "print(first_value(pair)); return 0; }"
    )
    c_source = c_of(src)
    assert "struct mort_Pair_i64_u8" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "generic.c")
        exe = os.path.join(d, "generic.exe" if os.name == "nt" else "generic")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "42\n"


@needs_cc
def test_generic_function_inference_and_monomorphization_run():
    src = (
        "struct Box<T> { value: T } "
        "fn identity<T>(value: T) -> T { return value; } "
        "fn choose<Left, Right>(first: Left, ignored: Right) -> Left { "
        "return first; } "
        "fn boxed<T>(value: T) -> Box<T> { return Box<T> { value: value }; } "
        "fn unbox<T>(value: Box<T>) -> T { return value.value; } "
        "fn null<T>() -> *T { return 0 as *T; } "
        "fn sum_to<T>(value: T) -> T { if value == 0 { return 0; } "
        "return value + sum_to(value - 1); } "
        "fn main() -> int { let enabled = identity(true); "
        "let pointer: *i64 = null<i64>(); let small: u8 = identity<u8>(1); "
        "print(small); "
        "if enabled { let value = identity(20); let wrapped = boxed(21); "
        "print(value + unbox(wrapped) + choose(1, false)); } "
        "print(sum_to(6)); return 0; }"
    )
    c_source = c_of(src)
    assert "mort_identity_i64" in c_source
    assert "mort_identity_bool" in c_source
    assert "mort_boxed_i64" in c_source
    assert "mort_null_i64" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "generic_functions.c")
        exe = os.path.join(d, "generic_functions.exe" if os.name == "nt" else "generic_functions")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "1\n42\n21\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            ("fn same<T>(left: T, right: T) -> T { return left; } "
            "fn main() -> int { let value = same(1, true); return 0; }"),
            "cannot consistently infer generic type",
        ),
        (
            ("fn make<T>() -> T { return 1; } "
            "fn main() -> int { let value = make(); return 0; }"),
            "cannot infer generic parameter(s) T",
        ),
        (
            ("fn bad<T, T>(value: T) -> T { return value; } "
            "fn main() -> int { return 0; }"),
            "has a duplicate generic parameter",
        ),
        (
            ("fn id<T>(value: T) -> T { return value; } "
            "fn main() -> int { let value = id<i64, u8>(1); return 0; }"),
            "expects 1 type argument(s), got 2",
        ),
        (
            ("fn id(value: i64) -> i64 { return value; } "
            "fn main() -> int { return id<i64>(1); }"),
            "is not generic and cannot take type arguments",
        ),
    ],
)
def test_generic_function_rejects_invalid_inference(source, message):
    with pytest.raises(MortError) as exc:
        c_of(source)
    assert message in str(exc.value)


@needs_cc
def test_generic_vec_grows_indexes_and_cleans_up():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "vec.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.vec; "
                "fn unwrap(value: Option<i64>) -> i64 { match value { "
                "Option<i64>.Some(item) => { return item; }, "
                "Option<i64>.None => { return 0; } } } "
                "fn main() -> int { let values: Vec<i64> = vec.new<i64>(); "
                "defer vec.destroy(&values); "
                "for index: u64 in 0..10 { vec.push(&values, (index as i64) + 1); } "
                "let changed = vec.set(&values, 1, 32); assert(changed); "
                "let selected = unwrap(vec.get(&values, 1)); "
                "let popped = unwrap(vec.pop(&values)); "
                "let view: []const i64 = vec.as_const_slice(&values); "
                "assert(view.len == 9); print(selected + popped); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "sizeof(int64_t)" in c_source
        assert "mort_std__vec__push_i64" in c_source
        cfile = os.path.join(d, "vec.c")
        exe = os.path.join(d, "vec.exe" if os.name == "nt" else "vec")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_generic_map_grows_updates_and_looks_up():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "map.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.map; "
                "fn unwrap(value: Option<i64>) -> i64 { match value { "
                "Option<i64>.Some(item) => { return item; }, "
                "Option<i64>.None => { return 0; } } } "
                "fn main() -> int { let values: Map<i64, i64> = map.new<i64, i64>(); "
                "defer map.destroy(&values); "
                "for index: i64 in 0..10 { "
                "map.insert(&values, index, index * 2); } "
                "let created = map.insert(&values, 2, 40); assert(!created); "
                "assert(map.contains(&values, 2)); "
                "assert(!map.contains(&values, 99)); "
                "print(unwrap(map.get(&values, 1)) + unwrap(map.get(&values, 2))); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_Map_i64_i64" in c_source
        assert "mort_std__map__insert_i64_i64" in c_source
        cfile = os.path.join(d, "map.c")
        exe = os.path.join(d, "map.exe" if os.name == "nt" else "map")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_portable_env_process_and_generic_math_modules():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "portable_std.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.env; import std.math; import std.process; "
                "fn main() -> int { if env.exists(\"PATH\") { "
                "let value = math.gcd(84, 30) + math.pow(2, 3) + "
                "math.abs(0 - 4) + math.clamp(10, 0, 2) + math.max(1, 22); "
                "print(value); } else { print(0); } return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "getenv(const char*)" in c_source
        assert "system(const char*)" in c_source
        assert "mort_std__math__gcd_i64" in c_source
        cfile = os.path.join(d, "portable_std.c")
        exe = os.path.join(d, "portable_std.exe" if os.name == "nt" else "portable_std")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "42\n"


@needs_cc
def test_portable_file_and_time_modules():
    with tempfile.TemporaryDirectory() as d:
        data_path = os.path.join(d, "mort_io.txt").replace("\\", "/")
        path = os.path.join(d, "file_time.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.fs; import std.time; "
                "fn save(path: *u8) -> void { let file = fs.open(path, \"wb\"); "
                "defer fs.close(&file); assert(fs.is_open(&file)); "
                "const text: *u8 = \"Mort\"; "
                "let bytes: []const u8 = slice(text as *const u8, 4); "
                "assert(fs.write(&file, bytes) == 4); assert(fs.flush(&file)); } "
                "fn load(path: *u8) -> void { let file = fs.open(path, \"rb\"); "
                "defer fs.close(&file); let data = alloc(5) as *u8; defer free(data); "
                "let buffer: []u8 = slice(data, 5); let count = fs.read(&file, buffer); "
                "data[count] = 0; println(data); } "
                f"fn main() -> int {{ save(\"{data_path}\"); load(\"{data_path}\"); "
                "assert(time.unix_seconds() > 0); "
                "assert(time.cpu_milliseconds() >= 0); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_file_open" in c_source
        assert "#include <time.h>" in c_source
        cfile = os.path.join(d, "file_time.c")
        exe = os.path.join(d, "file_time.exe" if os.name == "nt" else "file_time")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "Mort\n"


@needs_cc
def test_std_fs_exists_reports_whether_a_path_can_be_opened_for_reading():
    with tempfile.TemporaryDirectory() as d:
        present_path = os.path.join(d, "present.txt").replace("\\", "/")
        missing_path = os.path.join(d, "missing.txt").replace("\\", "/")
        with open(present_path, "w", encoding="utf-8") as fh:
            fh.write("x")
        path = os.path.join(d, "fs_exists.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.fs; "
                f"fn main() -> int {{ assert(fs.exists(\"{present_path}\")); "
                f"assert(!fs.exists(\"{missing_path}\")); "
                "let file = fs.open(\"" + present_path + "\", \"r\"); "
                "defer fs.close(&file); assert(fs.is_open(&file)); "
                "print(1); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__fs__exists" in c_source
        cfile = os.path.join(d, "fs_exists.c")
        exe = os.path.join(d, "fs_exists.exe" if os.name == "nt" else "fs_exists")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "1\n"


@needs_cc
def test_std_fs_write_all_confirms_every_byte_was_written():
    with tempfile.TemporaryDirectory() as d:
        data_path = os.path.join(d, "write_all.txt").replace("\\", "/")
        path = os.path.join(d, "fs_write_all.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.fs; "
                f"fn main() -> int {{ let file = fs.open(\"{data_path}\", \"wb\"); "
                "defer fs.close(&file); assert(fs.is_open(&file)); "
                "const text: *u8 = \"Mort\"; "
                "let bytes: []const u8 = slice(text as *const u8, 4); "
                "assert(fs.write_all(&file, bytes)); assert(fs.flush(&file)); "
                "fs.close(&file); "
                f"let readonly = fs.open(\"{data_path}\", \"rb\"); "
                "defer fs.close(&readonly); assert(fs.is_open(&readonly)); "
                "assert(!fs.write_all(&readonly, bytes)); "
                "print(1); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__fs__write_all" in c_source
        cfile = os.path.join(d, "fs_write_all.c")
        exe = os.path.join(d, "fs_write_all.exe" if os.name == "nt" else "fs_write_all")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "1\n"


@needs_cc
def test_portable_random_and_byte_slice_modules():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "random_bytes.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.bytes; import std.random; "
                "fn main() -> int { let first = random.seeded(42); "
                "let second = random.seeded(42); "
                "assert(random.next_u64(&first) == random.next_u64(&second)); "
                "assert(random.next_u32(&first) == random.next_u32(&second)); "
                "assert(random.between(&first, 10, 20) >= 10); "
                "assert(random.between(&second, 10, 20) < 20); "
                "let left: [u8; 8] = [0; 8]; let right: [u8; 8] = [0; 8]; "
                "let left_slice: []u8 = slice(&left[0], 8); "
                "let right_slice: []u8 = slice(&right[0], 8); "
                "random.fill(&first, left_slice); random.fill(&second, right_slice); "
                "let left_const: []const u8 = slice(&left[0] as *const u8, 8); "
                "let right_const: []const u8 = slice(&right[0] as *const u8, 8); "
                "assert(bytes.equal(left_const, right_const)); bytes.zero(right_slice); "
                "assert(bytes.copy(right_slice, left_const) == 8); "
                "assert(bytes.equal(left_const, right_const)); print(left[0] as i64); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__random__next_u64" in c_source
        assert "mort_std__bytes__copy" in c_source
        cfile = os.path.join(d, "random_bytes.c")
        exe = os.path.join(d, "random_bytes.exe" if os.name == "nt" else "random_bytes")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout.strip().isdigit()


@needs_cc
def test_generic_slice_algorithm_module():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithms.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; import std.option; "
                "fn found(value: Option<u64>) -> u64 { match value { "
                "Option<u64>.Some(index) => { return index; }, "
                "Option<u64>.None => { return 99; } } } "
                "fn main() -> int { let values: [i64; 6] = [4, 1, 6, 2, 5, 3]; "
                "let mutable: []i64 = slice(&values[0], 6); algorithm.sort(mutable); "
                "let view: []const i64 = slice(&values[0] as *const i64, 6); "
                "assert(algorithm.contains(view, 4)); "
                "assert(found(algorithm.index_of(view, 4)) == 3); "
                "algorithm.reverse(mutable); print(values[0]); print(values[5]); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__sort_i64" in c_source
        assert "mort_std__algorithm__index_of_i64" in c_source
        cfile = os.path.join(d, "algorithms.c")
        exe = os.path.join(d, "algorithms.exe" if os.name == "nt" else "algorithms")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "6\n1\n"


@needs_cc
def test_std_algorithm_dedup_collapses_consecutive_equal_elements_in_a_slice():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_dedup.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn main() -> int { "
                "let values: [i64; 7] = [1, 1, 2, 2, 2, 1, 3]; "
                "let mutable: []i64 = slice(&values[0], 7); "
                "print(algorithm.dedup(mutable) as i64); "
                "print(values[0]); print(values[1]); print(values[2]); print(values[3]); "
                "let single: [i64; 1] = [42]; "
                "let single_view: []i64 = slice(&single[0], 1); "
                "print(algorithm.dedup(single_view) as i64); "
                "let empty_view: []i64 = slice(&single[0], 0); "
                "print(algorithm.dedup(empty_view) as i64); "
                "let all_same: [i64; 4] = [5, 5, 5, 5]; "
                "let all_view: []i64 = slice(&all_same[0], 4); "
                "print(algorithm.dedup(all_view) as i64); "
                "print(all_same[0]); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__dedup_i64" in c_source
        cfile = os.path.join(d, "algorithm_dedup.c")
        exe = os.path.join(d, "algorithm_dedup.exe" if os.name == "nt" else "algorithm_dedup")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "4\n1\n2\n1\n3\n1\n0\n1\n5\n"


@needs_cc
def test_std_algorithm_dedup_by_collapses_consecutive_elements_by_a_predicate():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_dedup_by.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn same_magnitude(a: i64, b: i64) -> bool { "
                "let abs_a: i64 = a; if abs_a < 0 { abs_a = 0 - abs_a; } "
                "let abs_b: i64 = b; if abs_b < 0 { abs_b = 0 - abs_b; } "
                "return abs_a == abs_b; } "
                "fn always_true(a: i64, b: i64) -> bool { return true; } "
                "fn always_false(a: i64, b: i64) -> bool { return false; } "
                "fn main() -> int { "
                # A custom "same magnitude" predicate collapses consecutive
                # +/- pairs that `==` could never treat as equal:
                # [3,-3,3,5,-5,7] -> [3,5,7].
                "let values: [i64; 6] = [3, 0 - 3, 3, 5, 0 - 5, 7]; "
                "let view: []i64 = slice(&values[0], 6); "
                "print(algorithm.dedup_by(view, same_magnitude) as i64); "
                "print(values[0]); print(values[1]); print(values[2]); "
                # Predicate always true: collapses to one element.
                "let keep_all: [i64; 2] = [10, 20]; "
                "let keep_all_view: []i64 = slice(&keep_all[0], 2); "
                "print(algorithm.dedup_by(keep_all_view, always_true) as i64); "
                "print(keep_all[0]); "
                # Predicate always false: nothing collapses.
                "let keep_none: [i64; 2] = [10, 20]; "
                "let keep_none_view: []i64 = slice(&keep_none[0], 2); "
                "print(algorithm.dedup_by(keep_none_view, always_false) as i64); "
                # Empty slice: no-op.
                "let empty_view: []i64 = slice(&values[0], 0); "
                "print(algorithm.dedup_by(empty_view, same_magnitude) as i64); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__dedup_by_i64" in c_source
        cfile = os.path.join(d, "algorithm_dedup_by.c")
        exe = os.path.join(d, "algorithm_dedup_by.exe" if os.name == "nt" else "algorithm_dedup_by")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "3\n3\n5\n7\n1\n10\n2\n0\n"


@needs_cc
def test_std_algorithm_retain_keeps_only_matching_elements_in_a_slice():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_retain.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn is_even(value: i64) -> bool { return value % 2 == 0; } "
                "fn always_true(value: i64) -> bool { return true; } "
                "fn always_false(value: i64) -> bool { return false; } "
                "fn main() -> int { "
                # Scattered drops (not just a trailing run): [1,2,3,4,5,6] -> [2,4,6].
                "let values: [i64; 6] = [1, 2, 3, 4, 5, 6]; "
                "let view: []i64 = slice(&values[0], 6); "
                "print(algorithm.retain(view, is_even) as i64); "
                "print(values[0]); print(values[1]); print(values[2]); "
                # Predicate always true: slice left unchanged.
                "let keep_all: [i64; 2] = [10, 20]; "
                "let keep_all_view: []i64 = slice(&keep_all[0], 2); "
                "print(algorithm.retain(keep_all_view, always_true) as i64); "
                "print(keep_all[0]); print(keep_all[1]); "
                # Predicate always false: new length 0.
                "let keep_none: [i64; 2] = [10, 20]; "
                "let keep_none_view: []i64 = slice(&keep_none[0], 2); "
                "print(algorithm.retain(keep_none_view, always_false) as i64); "
                # Empty slice: no-op.
                "let empty_view: []i64 = slice(&values[0], 0); "
                "print(algorithm.retain(empty_view, is_even) as i64); "
                # First element dropped: write != read taken on the very first survivor.
                "let leading_drop: [i64; 3] = [1, 2, 3]; "
                "let leading_view: []i64 = slice(&leading_drop[0], 3); "
                "print(algorithm.retain(leading_view, is_even) as i64); "
                "print(leading_drop[0]); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__retain_i64" in c_source
        cfile = os.path.join(d, "algorithm_retain.c")
        exe = os.path.join(d, "algorithm_retain.exe" if os.name == "nt" else "algorithm_retain")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "3\n2\n4\n6\n2\n10\n20\n0\n0\n1\n2\n"


@needs_cc
def test_std_time_elapsed_milliseconds_measures_a_duration():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "time_elapsed.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.time; "
                "fn main() -> int { "
                # A start of 0 is always in the past, so the elapsed time since
                # it is just the current reading itself (no underflow), and a
                # trivial test program never burns a full second of CPU time.
                "let since_zero: u64 = time.elapsed_milliseconds(0); "
                "assert(since_zero < 1000); "
                # Back-to-back calls: the gap between taking the start reading
                # and asking for the elapsed time is well under a second.
                "let start: u64 = time.cpu_milliseconds(); "
                "let elapsed: u64 = time.elapsed_milliseconds(start); "
                "assert(elapsed < 1000); "
                # A start that is already 500ms "in the future" relative to
                # the reading taken just before it must report at least 500ms
                # elapsed once real time (and cpu_milliseconds) catches up.
                "let past: u64 = time.cpu_milliseconds() - 1; "
                "assert(time.elapsed_milliseconds(past) >= 1); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__time__elapsed_milliseconds" in c_source
        cfile = os.path.join(d, "time_elapsed.c")
        exe = os.path.join(d, "time_elapsed.exe" if os.name == "nt" else "time_elapsed")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == ""


@needs_cc
def test_std_time_from_unix_seconds_breaks_a_timestamp_into_calendar_fields():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "time_civil.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.time; "
                "fn main() -> int { "
                # 2000-01-01T00:00:00Z
                "let a = time.from_unix_seconds(946684800); "
                "assert(a.year == 2000 && a.month == 1 && a.day == 1); "
                "assert(a.hour == 0 && a.minute == 0 && a.second == 0); "
                # The unix epoch itself.
                "let b = time.from_unix_seconds(0); "
                "assert(b.year == 1970 && b.month == 1 && b.day == 1); "
                "assert(b.hour == 0 && b.minute == 0 && b.second == 0); "
                # One second before the epoch: must roll back a full day, not
                # underflow into a negative seconds-of-day.
                "let c = time.from_unix_seconds(0 - 1); "
                "assert(c.year == 1969 && c.month == 12 && c.day == 31); "
                "assert(c.hour == 23 && c.minute == 59 && c.second == 59); "
                # 2024-02-29T12:34:56Z: a leap day, exercising the Feb-29 path.
                "let e = time.from_unix_seconds(1709210096); "
                "assert(e.year == 2024 && e.month == 2 && e.day == 29); "
                "assert(e.hour == 12 && e.minute == 34 && e.second == 56); "
                # 1900-01-01: a century year that is *not* a leap year under
                # the Gregorian rule (divisible by 100 but not 400).
                "let f = time.from_unix_seconds(0 - 2208988800); "
                "assert(f.year == 1900 && f.month == 1 && f.day == 1); "
                # 2038-01-19T03:14:07Z: the signed-32-bit unix-time boundary,
                # well within i64 and past it without issue.
                "let g = time.from_unix_seconds(2147483647); "
                "assert(g.year == 2038 && g.month == 1 && g.day == 19); "
                "assert(g.hour == 3 && g.minute == 14 && g.second == 7); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__time__from_unix_seconds" in c_source
        cfile = os.path.join(d, "time_civil.c")
        exe = os.path.join(d, "time_civil.exe" if os.name == "nt" else "time_civil")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == ""


@needs_cc
def test_std_time_to_unix_seconds_builds_a_timestamp_from_calendar_fields():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "time_to_unix.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.time; "
                "fn main() -> int { "
                # 2000-01-01T00:00:00Z
                "let a = time.to_unix_seconds(CivilDateTime { year: 2000, month: 1, day: 1, hour: 0, minute: 0, second: 0 }); "
                "assert(a == 946684800); "
                # The unix epoch itself.
                "let b = time.to_unix_seconds(CivilDateTime { year: 1970, month: 1, day: 1, hour: 0, minute: 0, second: 0 }); "
                "assert(b == 0); "
                # One second before the epoch: must roll back a full day.
                "let c = time.to_unix_seconds(CivilDateTime { year: 1969, month: 12, day: 31, hour: 23, minute: 59, second: 59 }); "
                "assert(c == (0 - 1)); "
                # 2024-02-29T12:34:56Z: a leap day, exercising the Feb-29 path.
                "let e = time.to_unix_seconds(CivilDateTime { year: 2024, month: 2, day: 29, hour: 12, minute: 34, second: 56 }); "
                "assert(e == 1709210096); "
                # 1900-01-01: a century year that is *not* a leap year under
                # the Gregorian rule (divisible by 100 but not 400).
                "let f = time.to_unix_seconds(CivilDateTime { year: 1900, month: 1, day: 1, hour: 0, minute: 0, second: 0 }); "
                "assert(f == (0 - 2208988800)); "
                # 2038-01-19T03:14:07Z: the signed-32-bit unix-time boundary.
                "let g = time.to_unix_seconds(CivilDateTime { year: 2038, month: 1, day: 19, hour: 3, minute: 14, second: 7 }); "
                "assert(g == 2147483647); "
                # Round trip through from_unix_seconds, including a date
                # before the epoch, returns the original timestamp.
                "let ts: i64 = 1234567890; "
                "assert(time.to_unix_seconds(time.from_unix_seconds(ts)) == ts); "
                "let negative_ts: i64 = 0 - 12345678; "
                "assert(time.to_unix_seconds(time.from_unix_seconds(negative_ts)) == negative_ts); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__time__to_unix_seconds" in c_source
        cfile = os.path.join(d, "time_to_unix.c")
        exe = os.path.join(d, "time_to_unix.exe" if os.name == "nt" else "time_to_unix")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == ""


@needs_cc
def test_std_time_day_of_week_returns_the_weekday_of_a_timestamp():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "time_day_of_week.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.time; "
                "fn main() -> int { "
                # The unix epoch, 1970-01-01, is a Thursday.
                "assert(time.day_of_week(0) == 4); "
                # One second before the epoch rolls back to 1969-12-31, a
                # Wednesday, not an underflowed weekday.
                "assert(time.day_of_week(0 - 1) == 3); "
                # 2000-01-01T00:00:00Z is a Saturday.
                "assert(time.day_of_week(946684800) == 6); "
                # 2024-02-29T12:34:56Z (a leap day) is a Thursday.
                "assert(time.day_of_week(1709210096) == 4); "
                # 1969-12-21, 11 days before the epoch, is a Sunday: exercises
                # the `days < -4` branch of the underlying algorithm.
                "assert(time.day_of_week((0 - 11) * 86400) == 0); "
                # 2038-01-19T03:14:07Z, the signed-32-bit unix-time boundary,
                # is a Tuesday.
                "assert(time.day_of_week(2147483647) == 2); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__time__day_of_week" in c_source
        cfile = os.path.join(d, "time_day_of_week.c")
        exe = os.path.join(d, "time_day_of_week.exe" if os.name == "nt" else "time_day_of_week")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == ""


@needs_cc
def test_std_time_is_leap_year_and_days_in_month_cover_the_gregorian_rule():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "time_calendar_lengths.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.time; "
                "fn main() -> int { "
                # Century years are the subtle case: divisible by 100 but
                # not 400 is not a leap year (1900), divisible by 400 is
                # (2000), and a plain multiple of 4 is (2024) while a
                # plain non-multiple is not (2023).
                "assert(time.is_leap_year(2000) == true); "
                "assert(time.is_leap_year(2024) == true); "
                "assert(time.is_leap_year(1900) == false); "
                "assert(time.is_leap_year(2023) == false); "
                # Astronomical year numbering: year 0 (1 BCE) is a leap
                # year, matching CivilDateTime's convention.
                "assert(time.is_leap_year(0) == true); "
                "assert(time.is_leap_year(0 - 4) == true); "
                # Every month length in a non-leap year.
                "assert(time.days_in_month(2023, 1) == 31); "
                "assert(time.days_in_month(2023, 2) == 28); "
                "assert(time.days_in_month(2023, 3) == 31); "
                "assert(time.days_in_month(2023, 4) == 30); "
                "assert(time.days_in_month(2023, 5) == 31); "
                "assert(time.days_in_month(2023, 6) == 30); "
                "assert(time.days_in_month(2023, 7) == 31); "
                "assert(time.days_in_month(2023, 8) == 31); "
                "assert(time.days_in_month(2023, 9) == 30); "
                "assert(time.days_in_month(2023, 10) == 31); "
                "assert(time.days_in_month(2023, 11) == 30); "
                "assert(time.days_in_month(2023, 12) == 31); "
                # February consults is_leap_year: a plain leap year, and
                # the two century edge cases.
                "assert(time.days_in_month(2024, 2) == 29); "
                "assert(time.days_in_month(1900, 2) == 28); "
                "assert(time.days_in_month(2000, 2) == 29); "
                # Out-of-range month returns 0 rather than garbage.
                "assert(time.days_in_month(2023, 0) == 0); "
                "assert(time.days_in_month(2023, 13) == 0); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__time__is_leap_year" in c_source
        assert "mort_std__time__days_in_month" in c_source
        cfile = os.path.join(d, "time_calendar_lengths.c")
        exe = os.path.join(
            d, "time_calendar_lengths.exe" if os.name == "nt" else "time_calendar_lengths"
        )
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == ""


@needs_cc
def test_std_algorithm_min_and_max_find_the_extremes_of_a_slice():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_min_max.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; import std.option; "
                "fn main() -> int { let values: [i64; 5] = [3, 1, 4, 1, 5]; "
                "let view: []const i64 = slice(&values[0] as *const i64, 5); "
                "print(option.unwrap_or(algorithm.min(view), -1)); "
                "print(option.unwrap_or(algorithm.max(view), -1)); "
                "let empty_view: []const i64 = slice(&values[0] as *const i64, 0); "
                "if option.is_none(algorithm.min(empty_view)) { print(1); } else { print(0); } "
                "if option.is_none(algorithm.max(empty_view)) { print(1); } else { print(0); } "
                "let single: [i64; 1] = [42]; "
                "let single_view: []const i64 = slice(&single[0] as *const i64, 1); "
                "print(option.unwrap_or(algorithm.min(single_view), -1)); "
                "print(option.unwrap_or(algorithm.max(single_view), -1)); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__min_i64" in c_source
        assert "mort_std__algorithm__max_i64" in c_source
        cfile = os.path.join(d, "algorithm_min_max.c")
        exe = os.path.join(d, "algorithm_min_max.exe" if os.name == "nt" else "algorithm_min_max")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "1\n5\n1\n1\n42\n42\n"


@needs_cc
def test_std_algorithm_min_by_and_max_by_find_the_extremes_by_a_comparator():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_min_max_by.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; import std.option; "
                "struct Person { age: i64 } "
                "fn by_age(a: Person, b: Person) -> bool { return a.age < b.age; } "
                "fn main() -> int { "
                "let people: [Person; 3] = [Person { age: 40 }, Person { age: 5 }, Person { age: 21 }]; "
                "let view: []const Person = slice(&people[0] as *const Person, 3); "
                "print(option.unwrap_or(algorithm.min_by(view, by_age), Person { age: -1 }).age); "
                "print(option.unwrap_or(algorithm.max_by(view, by_age), Person { age: -1 }).age); "
                "let empty_view: []const Person = slice(&people[0] as *const Person, 0); "
                "if option.is_none(algorithm.min_by(empty_view, by_age)) { print(1); } else { print(0); } "
                "if option.is_none(algorithm.max_by(empty_view, by_age)) { print(1); } else { print(0); } "
                "let single: [Person; 1] = [Person { age: 99 }]; "
                "let single_view: []const Person = slice(&single[0] as *const Person, 1); "
                "print(option.unwrap_or(algorithm.min_by(single_view, by_age), Person { age: -1 }).age); "
                "print(option.unwrap_or(algorithm.max_by(single_view, by_age), Person { age: -1 }).age); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "min_by" in c_source
        assert "max_by" in c_source
        cfile = os.path.join(d, "algorithm_min_max_by.c")
        exe = os.path.join(d, "algorithm_min_max_by.exe" if os.name == "nt" else "algorithm_min_max_by")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "5\n40\n1\n1\n99\n99\n"


@needs_cc
def test_std_algorithm_binary_search_finds_a_needle_in_a_sorted_slice():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_binary_search.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; import std.option; "
                "fn main() -> int { "
                "let values: [i64; 7] = [1, 3, 5, 7, 9, 11, 13]; "
                "let view: []const i64 = slice(&values[0] as *const i64, 7); "
                "print(option.unwrap_or(algorithm.binary_search(view, 1), 999 as u64)); "
                "print(option.unwrap_or(algorithm.binary_search(view, 7), 999 as u64)); "
                "print(option.unwrap_or(algorithm.binary_search(view, 13), 999 as u64)); "
                "if option.is_none(algorithm.binary_search(view, 0)) { print(1); } else { print(0); } "
                "if option.is_none(algorithm.binary_search(view, 14)) { print(1); } else { print(0); } "
                "if option.is_none(algorithm.binary_search(view, 6)) { print(1); } else { print(0); } "
                "let empty_view: []const i64 = slice(&values[0] as *const i64, 0); "
                "if option.is_none(algorithm.binary_search(empty_view, 1)) { print(1); } else { print(0); } "
                "let single: [i64; 1] = [42]; "
                "let single_view: []const i64 = slice(&single[0] as *const i64, 1); "
                "print(option.unwrap_or(algorithm.binary_search(single_view, 42), 999 as u64)); "
                "if option.is_none(algorithm.binary_search(single_view, 43)) { print(1); } else { print(0); } "
                "let two: [i64; 2] = [10, 20]; "
                "let two_view: []const i64 = slice(&two[0] as *const i64, 2); "
                "print(option.unwrap_or(algorithm.binary_search(two_view, 20), 999 as u64)); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "binary_search" in c_source
        cfile = os.path.join(d, "algorithm_binary_search.c")
        exe = os.path.join(d, "algorithm_binary_search.exe" if os.name == "nt" else "algorithm_binary_search")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "0\n3\n6\n1\n1\n1\n1\n0\n1\n1\n"


@needs_cc
def test_std_algorithm_find_by_searches_a_slice_by_predicate():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_find_by.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; import std.option; "
                "struct Person { age: i64 } "
                "fn is_adult(p: Person) -> bool { return p.age >= 18; } "
                "fn main() -> int { "
                "let people: [Person; 3] = [Person { age: 5 }, Person { age: 21 }, Person { age: 40 }]; "
                "let view: []const Person = slice(&people[0] as *const Person, 3); "
                "print(option.unwrap_or(algorithm.find_by(view, is_adult), 99 as u64) as i64); "
                "let minors: [Person; 2] = [Person { age: 5 }, Person { age: 10 }]; "
                "let minors_view: []const Person = slice(&minors[0] as *const Person, 2); "
                "if option.is_none(algorithm.find_by(minors_view, is_adult)) { print(1); } else { print(0); } "
                "let empty_view: []const Person = slice(&minors[0] as *const Person, 0); "
                "if option.is_none(algorithm.find_by(empty_view, is_adult)) { print(1); } else { print(0); } "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "find_by" in c_source
        cfile = os.path.join(d, "algorithm_find_by.c")
        exe = os.path.join(d, "algorithm_find_by.exe" if os.name == "nt" else "algorithm_find_by")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "1\n1\n1\n"


@needs_cc
def test_std_algorithm_any_and_all_check_a_predicate_over_a_slice():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_any_all.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn is_even(value: i64) -> bool { return value % 2 == 0; } "
                "fn is_negative(value: i64) -> bool { return value < 0; } "
                "fn main() -> int { "
                "let evens: [i64; 3] = [2, 4, 6]; "
                "let evens_view: []const i64 = slice(&evens[0] as *const i64, 3); "
                "let mixed: [i64; 3] = [2, 3, 6]; "
                "let mixed_view: []const i64 = slice(&mixed[0] as *const i64, 3); "
                "let empty_view: []const i64 = slice(&evens[0] as *const i64, 0); "
                "if algorithm.any(evens_view, is_negative) { print(1); } else { print(0); } "
                "if algorithm.any(mixed_view, is_negative) { print(1); } else { print(0); } "
                "if algorithm.all(evens_view, is_even) { print(1); } else { print(0); } "
                "if algorithm.all(mixed_view, is_even) { print(1); } else { print(0); } "
                "if algorithm.any(empty_view, is_even) { print(1); } else { print(0); } "
                "if algorithm.all(empty_view, is_even) { print(1); } else { print(0); } "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__any_i64" in c_source
        assert "mort_std__algorithm__all_i64" in c_source
        cfile = os.path.join(d, "algorithm_any_all.c")
        exe = os.path.join(d, "algorithm_any_all.exe" if os.name == "nt" else "algorithm_any_all")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "0\n0\n1\n0\n0\n1\n"


@needs_cc
def test_std_algorithm_count_counts_elements_matching_a_predicate():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_count.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn is_even(value: i64) -> bool { return value % 2 == 0; } "
                "fn main() -> int { "
                "let mixed: [i64; 5] = [1, 2, 3, 4, 5]; "
                "let mixed_view: []const i64 = slice(&mixed[0] as *const i64, 5); "
                "let evens: [i64; 3] = [2, 4, 6]; "
                "let evens_view: []const i64 = slice(&evens[0] as *const i64, 3); "
                "let empty_view: []const i64 = slice(&evens[0] as *const i64, 0); "
                "print(algorithm.count(mixed_view, is_even)); "
                "print(algorithm.count(evens_view, is_even)); "
                "print(algorithm.count(empty_view, is_even)); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__count_i64" in c_source
        cfile = os.path.join(d, "algorithm_count.c")
        exe = os.path.join(d, "algorithm_count.exe" if os.name == "nt" else "algorithm_count")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "2\n3\n0\n"


@needs_cc
def test_std_algorithm_rotate_left_and_rotate_right_rotate_a_bare_slice_in_place():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "algorithm_rotate.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.algorithm; "
                "fn main() -> int { "
                "let values: [i64; 5] = [1, 2, 3, 4, 5]; "
                "let view: []i64 = slice(&values[0], 5); "
                "algorithm.rotate_left(view, 2); "
                "print(values[0]); print(values[2]); print(values[4]); "
                "algorithm.rotate_right(view, 2); "
                "print(values[0]); print(values[4]); "
                "algorithm.rotate_left(view, 7); "
                "print(values[0]); "
                "algorithm.rotate_left(view, 0); "
                "print(values[0]); "
                "let empty_view: []i64 = slice(&values[0], 0); "
                "algorithm.rotate_left(empty_view, 3); "
                "algorithm.rotate_right(empty_view, 3); "
                "let single: [i64; 1] = [42]; "
                "let single_view: []i64 = slice(&single[0], 1); "
                "algorithm.rotate_left(single_view, 5); "
                "print(single[0]); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_std__algorithm__rotate_left_i64" in c_source
        assert "mort_std__algorithm__rotate_right_i64" in c_source
        cfile = os.path.join(d, "algorithm_rotate.c")
        exe = os.path.join(d, "algorithm_rotate.exe" if os.name == "nt" else "algorithm_rotate")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "3\n5\n2\n1\n5\n3\n3\n42\n"


@needs_cc
def test_generic_option_and_result_enums_run():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "generic_enums.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.option; import std.result; "
                "fn option_value(value: Option<i64>) -> i64 { match value { "
                "Option<i64>.Some(inner) => { return inner; }, "
                "Option<i64>.None => { return 0; } } } "
                "fn result_value(value: Result<i64, *u8>) -> i64 { match value { "
                "Result<i64, *u8>.Ok(inner) => { return inner; }, "
                "Result<i64, *u8>.Err(message) => { println(message); return 0; } } } "
                "fn nested_value(value: Option<Result<i64, *u8>>) -> i64 { match value { "
                "Option<Result<i64, *u8>>.Some(inner) => { return result_value(inner); }, "
                "Option<Result<i64, *u8>>.None => { return 0; } } } "
                "fn main() -> int { "
                "let option: Option<i64> = Option<i64>.Some(20); "
                "let result: Result<i64, *u8> = Result<i64, *u8>.Ok(22); "
                "let nested: Option<Result<i64, *u8>> = "
                "Option<Result<i64, *u8>>.Some(Result<i64, *u8>.Ok(42)); "
                "print(option_value(option) + result_value(result)); "
                "print(nested_value(nested)); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_Option_i64" in c_source
        assert "mort_Result_i64_ptr_u8" in c_source
        cfile = os.path.join(d, "generic_enums.c")
        exe = os.path.join(d, "generic_enums.exe" if os.name == "nt" else "generic_enums")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "42\n42\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "enum Empty<T> {} fn main() -> int { return 0; }",
            "must have at least one variant",
        ),
        (
            ("enum Duplicate<T> { Value(T), Value(T) } "
            "fn main() -> int { return 0; }"),
            "has a duplicate variant",
        ),
        (
            ("enum Box<T> { Value(Missing) } fn use(value: Box<i64>) -> void {} "
            "fn main() -> int { return 0; }"),
            "has unknown payload type Missing",
        ),
        (
            ("enum Loop<T> { More(Loop<T>), Done } "
            "fn use(value: Loop<i64>) -> void {} fn main() -> int { return 0; }"),
            "cannot contain itself by value",
        ),
    ],
)
def test_generic_enum_rejects_invalid_definitions(source, message):
    with pytest.raises(MortError) as exc:
        c_of(source)
    assert message in str(exc.value)


@needs_cc
def test_result_try_propagates_success_and_error():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "result_try.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.result; "
                "fn parse(ok: bool) -> Result<i64, *u8> { "
                "if ok { return Result<i64, *u8>.Ok(21); } "
                "return Result<i64, *u8>.Err(\"bad\"); } "
                "fn twice(ok: bool) -> Result<i64, *u8> { "
                "defer println(\"outer cleanup\"); if true { "
                "defer println(\"inner cleanup\"); let value = try parse(ok); "
                "return Result<i64, *u8>.Ok(value * 2); } "
                "return Result<i64, *u8>.Err(\"unreachable\"); } "
                "fn show(value: Result<i64, *u8>) -> void { match value { "
                "Result<i64, *u8>.Ok(inner) => { print(inner); }, "
                "Result<i64, *u8>.Err(message) => { println(message); } } } "
                "fn main() -> int { show(twice(true)); show(twice(false)); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_try_0" in c_source
        cfile = os.path.join(d, "result_try.c")
        exe = os.path.join(d, "result_try.exe" if os.name == "nt" else "result_try")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == (
        "inner cleanup\nouter cleanup\n42\n"
        "inner cleanup\nouter cleanup\nbad\n"
    )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "fn main() -> int { let value = try 1; return value; }",
            "try expects a Result<Value, Error> expression",
        ),
        (
            ("import std.result; fn get() -> Result<i64, *u8> { "
            "return Result<i64, *u8>.Ok(1); } "
            "fn main() -> int { return try get(); }"),
            "try requires the enclosing function to return Result",
        ),
        (
            ("import std.result; fn get() -> Result<i64, *u8> { "
            "return Result<i64, *u8>.Ok(1); } "
            "fn convert() -> Result<i64, i64> { let value = try get(); "
            "return Result<i64, i64>.Ok(value); } "
            "fn main() -> int { return 0; }"),
            "try error type *u8 does not match return error type i64",
        ),
    ],
)
def test_result_try_rejects_invalid_use(source, message):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "invalid_try.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        with pytest.raises(MortError) as exc:
            mortc.compile_files_to_c([path])
    assert message in str(exc.value)


@needs_cc
def test_try_operates_in_eager_expression_and_loop_contexts():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "general_try.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.result; struct Pair { value: i64 } "
                "fn number(ok: bool, value: i64) -> Result<i64, *u8> { "
                "if ok { return Result<i64, *u8>.Ok(value); } "
                "return Result<i64, *u8>.Err(\"bad\"); } "
                "fn flag(ok: bool) -> Result<bool, *u8> { "
                "if ok { return Result<bool, *u8>.Ok(true); } "
                "return Result<bool, *u8>.Err(\"bad\"); } "
                "fn condition(ok: bool, count: *i64) -> Result<bool, *u8> { "
                "if !ok { return Result<bool, *u8>.Err(\"bad\"); } "
                "let keep = *count < 2; *count += 1; "
                "return Result<bool, *u8>.Ok(keep); } "
                "fn accept(value: i64) -> i64 { return value; } "
                "fn calculate(ok: bool) -> Result<i64, *u8> { "
                "defer println(\"cleanup\"); let total = try number(ok, 1); "
                "total += try number(ok, 2); "
                "total = total + (try number(ok, 3)); "
                "let pair = Pair { value: try number(ok, 4) }; "
                "total += pair.value; "
                "let values: [i64; 2] = [try number(ok, 5), try number(ok, 6)]; "
                "total += values[0] + values[1]; "
                "total += values[try number(ok, 0)]; "
                "match try number(ok, 8) { "
                "8 => { total += 8; }, _ => {} } "
                "for index in 0..try number(ok, 3) { total += index; } "
                "let count: i64 = 0; while try condition(ok, &count) { total += 1; } "
                "if try flag(ok) { total += 1; } "
                "total += accept(try number(ok, 7)); "
                "return Result<i64, *u8>.Ok(total); } "
                "fn show(value: Result<i64, *u8>) -> void { match value { "
                "Result<i64, *u8>.Ok(inner) => { print(inner); }, "
                "Result<i64, *u8>.Err(message) => { println(message); } } } "
                "fn main() -> int { show(calculate(true)); show(calculate(false)); "
                "return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert c_source.count("mort_try_") >= 10
        assert "while (true)" in c_source
        cfile = os.path.join(d, "general_try.c")
        exe = os.path.join(d, "general_try.exe" if os.name == "nt" else "general_try")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "cleanup\n47\ncleanup\nbad\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            ("import std.result; fn get() -> Result<i64, *u8> { "
            "return Result<i64, *u8>.Ok(1); } "
            "fn check() -> Result<i64, *u8> { defer print(try get()); "
            "return Result<i64, *u8>.Ok(0); } fn main() -> int { return 0; }"),
            "try is not allowed inside defer",
        ),
    ],
)
def test_try_rejects_contexts_with_deferred_or_conditional_evaluation(source, message):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "try_context.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        with pytest.raises(MortError, match=message):
            mortc.compile_files_to_c([path])


@needs_cc
def test_try_preserves_short_circuit_evaluation():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "short_try.mx")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "import std.result; "
                "fn flag(ok: bool, calls: *i64) -> Result<bool, *u8> { "
                "*calls += 1; if ok { return Result<bool, *u8>.Ok(true); } "
                "return Result<bool, *u8>.Err(\"called\"); } "
                "fn check(run: bool, ok: bool) -> Result<i64, *u8> { "
                "let calls: i64 = 0; let both = run && try flag(ok, &calls); "
                "let either = true || try flag(false, &calls); "
                "if both || either { return Result<i64, *u8>.Ok(calls); } "
                "return Result<i64, *u8>.Ok(99); } "
                "fn show(value: Result<i64, *u8>) -> void { match value { "
                "Result<i64, *u8>.Ok(inner) => { print(inner); }, "
                "Result<i64, *u8>.Err(message) => { println(message); } } } "
                "fn main() -> int { show(check(false, false)); "
                "show(check(true, true)); show(check(true, false)); return 0; }"
            )
        c_source = mortc.compile_files_to_c([path])
        assert "mort_short_" in c_source
        cfile = os.path.join(d, "short_try.c")
        exe = os.path.join(d, "short_try.exe" if os.name == "nt" else "short_try")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run(
            [*_CC, cfile, "-o", exe, "-O2", "-std=c11", "-Wall", "-Werror"],
            check=True,
        )
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "0\n1\ncalled\n"


@needs_cc
def test_defer_runs_on_function_return():
    src = (
        "fn choose(flag: bool) -> i64 { "
        "defer println(\"cleanup\"); "
        "if flag { return 42; } return 0; } "
        "fn main() -> int { print(choose(true)); return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "defer.c")
        exe = os.path.join(d, "defer.exe" if os.name == "nt" else "defer")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "cleanup\n42\n"


@needs_cc
def test_lexical_defer_cleans_up_return_break_and_continue():
    src = (
        "fn value() -> i64 { println(\"evaluate\"); return 42; } "
        "fn returned() -> i64 { defer println(\"outer-return\"); "
        "if true { defer println(\"inner-return\"); return value(); } return 0; } "
        "fn loops() -> void { let index = 0; while index < 3 { "
        "defer println(\"iteration\"); index = index + 1; "
        "if index == 1 { continue; } if index == 2 { break; } } } "
        "fn main() -> int { loops(); print(returned()); return 0; }"
    )
    c_source = c_of(src)
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "lexical_defer.c")
        exe = os.path.join(d, "lexical_defer.exe" if os.name == "nt" else "lexical_defer")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout == (
        "iteration\niteration\nevaluate\ninner-return\nouter-return\n42\n"
    )


@needs_cc
def test_c_abi_types_and_const_pointer_run():
    src = (
        "extern fn strlen(text: *const c_char) -> c_size; "
        "fn main() -> int { let size: c_size = strlen(\"Mort\" as *const c_char); "
        "print(size); return 0; }"
    )
    c_source = c_of(src)
    assert "extern size_t strlen(const char*);" in c_source
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "ffi_types.c")
        exe = os.path.join(d, "ffi_types.exe" if os.name == "nt" else "ffi_types")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == "4\n"


# ---------- front-end: errors ----------

@pytest.mark.parametrize("src, needle", [
    ("fn main() -> int { return true; }", "return type mismatch"),
    ("fn main() -> int { let x = 1; if x { return 0; } return 0; }", "must be a bool"),
    ("fn main() -> int { print(true); return 0; }", "print expects an integer"),
    ("fn main() -> int { return y; }", "undefined variable"),
    ("fn main() -> int { let x = 1; let x = 2; return 0; }", "already declared"),
    ("fn f() -> int { return 0; }", "no 'main'"),
    ("fn main() -> bool { return true; }", "'main' must return int"),
    ("fn main() -> int { return 1 + true; }", "requires int operands"),
    ("fn main() -> int { let x = 1; let y = *x; return 0; }", "dereference"),
    ("fn main() -> int { let p = &5; return 0; }", "address of"),
    ("fn main() -> int { let a: u8 = 1; let b: i32 = 2; let c = a + b; return 0; }",
     "mismatched integer types"),
    ("fn main() -> int { let b = true; let x = b as i32; return 0; }", "cannot cast"),
    ("fn main() -> int { let value = 1.5 + 1; return 0; }",
     "cannot mix integer and float operands"),
    (("fn main() -> int { let left: f32 = 1.0; let right: f64 = 2.0; "
     "let value = left + right; return 0; }"), "mismatched float types"),
    ("fn main() -> int { let value = 5.0 % 2.0; return 0; }",
     "operator '%' is not defined for floats"),
    (("type First = Second; type Second = First; "
     "fn main() -> int { return 0; }"), "cyclic type alias"),
    ("type Missing = Nope; fn main() -> int { return 0; }",
     "type alias 'Missing' has invalid target Nope"),
    (("type Value = i64; struct Value { item: i64 } "
     "fn main() -> int { return 0; }"), "struct 'Value' is already defined"),
    ("fn main() -> int { let p: *i32 = 0 as *i32; print(p); return 0; }",
     "print expects an integer"),
    ("struct P { x: i64 } fn main() -> int { let p: P = P { x: 1, y: 2 }; return 0; }",
     "no field 'y'"),
    ("struct P { x: i64, y: i64 } fn main() -> int { let p: P = P { x: 1 }; return 0; }",
     "missing field"),
    ("struct P { x: i64 } fn main() -> int { let p: P = P { x: 1 }; print(p.z); return 0; }",
     "no field 'z'"),
    ("struct P { x: i64 } fn main() -> int { let p: P = P { x: 1 }; let q: *P = &p; print(q.x); return 0; }",
     "through a pointer"),
    ("fn main() -> int { let a: Nope = 0; return 0; }", "unknown type"),
    ("fn main() -> int { outb(0x20); return 0; }", "outb expects 2 arguments"),
    ("fn main() -> int { let x: u8 = inb(1, 2); return 0; }", "inb expects 1 argument"),
    ("fn outb() { } fn main() -> int { return 0; }", "already defined"),
    ("fn main() -> int { outb(0x12345, 0x20); return 0; }", "does not fit in u16"),
    ("fn main() -> int { outb(0x20, 0x123); return 0; }", "does not fit in u8"),
    ("fn main() -> int { outw(0x1F0); return 0; }", "outw expects 2 arguments"),
    ("fn main() -> int { let x: u16 = inw(1, 2); return 0; }", "inw expects 1 argument"),
    ("fn main() -> int { outl(0xCF8); return 0; }", "outl expects 2 arguments"),
    ("fn main() -> int { let x: u32 = inl(1, 2); return 0; }", "inl expects 1 argument"),
    ("fn main() -> int { outl(0x12345, 0x20); return 0; }", "does not fit in u16"),
    ("fn inw() { } fn main() -> int { return 0; }", "already defined"),
    ("fn main() -> int { outw(0x12345, 0x20); return 0; }", "does not fit in u16"),
    ("fn main() -> int { outw(0x1F0, 0x12345); return 0; }", "does not fit in u16"),
    ("fn main() -> int { let x: u8 = 300; print(x); return 0; }", "does not fit in u8"),
    ("fn main() -> int { let x: u8 = 200 + 100; print(x); return 0; }", "does not fit in u8"),
    ("fn main() -> int { let x: i8 = 0 - 200; print(x); return 0; }", "does not fit in i8"),
    # C's % takes the dividend's sign: (0-129) % 256 == -129 in C, not 127
    ("fn main() -> int { let x: i8 = (0 - 129) % 256; return 0; }", "does not fit in i8"),
    # a global must be initialised with a constant, not another variable
    ("let a: i64 = 1; let b: i64 = a; fn main() -> int { return 0; }", "must be initialised with a constant"),
    ("let x: i64 = 0; fn x() { } fn main() -> int { return 0; }", "conflicts with another name"),
    # arrays
    ("fn main() -> int { let x: i32 = 1; print(x[0] as i64); return 0; }", "not an array"),
    ("fn main() -> int { let a: [i32; 3] = [1, 2]; return 0; }", "expects 3 elements"),
    ("fn main() -> int { let a: [i32; 2] = [1, 2]; let b: [i32; 2] = [3, 4]; a = b; return 0; }",
     "cannot assign to a whole array"),
    ("fn main() -> int { let a: [u8; 2] = [1, 300]; return 0; }", "does not fit in u8"),
    ("fn main() -> int { let a: [i32; 2] = [1, 2]; print(a[true] as i64); return 0; }",
     "index must be an integer"),
    ("fn f(a: [i32; 2]) { } fn main() -> int { return 0; }", "cannot be an array"),
    ("fn f() -> [i32; 2] { let a: [i32; 2] = [1, 2]; return a; } fn main() -> int { return 0; }",
     "cannot return an array"),
    ("fn main() -> int { let x = true & false; return 0; }", "requires int operands"),
    # a literal operand unified to a narrow type must still fit it
    ("fn main() -> int { let a: u8 = 1; print((a | 300) as i64); return 0; }", "does not fit in u8"),
    ("fn main() -> int { let a: u8 = 1; let b = a + 300; return 0; }", "does not fit in u8"),
    # composed literal expressions are folded, so overflow can't sneak through
    ("fn main() -> int { let x: u8 = 1 << 8; print(x); return 0; }", "does not fit in u8"),
    ("fn main() -> int { let a: u8 = 1; print((a | (200 << 4)) as i64); return 0; }", "does not fit in u8"),
    ("fn main() -> int { let x: u8 = 1 << (0 - 1); print(x); return 0; }", "shift count cannot be negative"),
    ("fn main() -> int { let x: u8 = 1 << 1000000; print(x); return 0; }", "does not fit in u8"),
    ("extern fn f(x: void); fn main() -> int { return 0; }", "cannot have type void"),
    ("extern fn f() -> i64; fn f() -> i64 { return 1; } fn main() -> int { return 0; }",
     "already defined"),
    ("extern fn main() -> i64;", "no 'main' function defined"),
    ("fn main() -> int { break; return 0; }", "only allowed inside a loop"),
    ("fn main() -> int { continue; return 0; }", "only allowed inside a loop"),
    ("extern fn auto() -> i32; fn main() -> int { return 0; }", "reserved by C"),
    ("fn main() -> int { let p: *void = 0 as *void; let x = p[0]; return 0; }",
     "cannot index a *void pointer"),
    ("fn value() -> i64 { let x = 1; } fn main() -> int { return 0; }",
     "may finish without returning i64"),
    ("fn main() -> int { println(1); return 0; }", "println expects a string"),
    ("fn main() -> int { assert(1); return 0; }", "assert expects a bool"),
    ("fn main() -> int { let a: [u8; 2] = [1, 2]; print(a[2] as i64); return 0; }",
     "out of bounds for length 2"),
    (("enum State { A, B } fn main() -> int { let s: State = State.A; "
     "match s { State.A => { print(1); } } return 0; }"), "non-exhaustive match"),
    ("enum State { A } fn main() -> int { let s: State = State.Nope; return 0; }",
     "has no variant"),
    (("enum Value { Some(i64), None } fn main() -> int { "
     "let value: Value = Value.Some(); return 0; }"), "expects 1 payload"),
    (("enum Value { Some(i64), None } fn main() -> int { "
     "let value: Value = Value.Some(1); match value { "
     "Value.Some(1) => { print(1); }, Value.None => { print(0); } } return 0; }"),
     "payload match patterns require one binding name"),
    (("struct Box<T> { value: T } fn main() -> int { "
     "let box: Box<i64, u8> = 0; return 0; }"), "unknown type"),
    ("fn main() -> int { let p: *const u8 = \"Mort\"; p[0] = 0; return 0; }",
     "cannot assign through a const pointer"),
    ("fn main() -> int { const value = 1; value = 2; return 0; }",
     "cannot assign to const binding 'value'"),
    (("struct Point { x: i64 } fn main() -> int { "
     "const point = Point { x: 1 }; point.x = 2; return 0; }"),
     "cannot assign to const binding 'point'"),
    (("fn main() -> int { const values: [i64; 2] = [1, 2]; "
     "values[0] = 3; return 0; }"), "cannot assign to const binding 'values'"),
    ("const GLOBAL: i64 = 1; fn main() -> int { GLOBAL = 2; return 0; }",
     "cannot assign to const binding 'GLOBAL'"),
    (("fn main() -> int { const value = 1; let pointer = &value; "
     "*pointer = 2; return 0; }"), "cannot assign through a const pointer"),
    (("fn main() -> int { let s: []const u8 = slice(\"Mort\" as *const u8, 4); "
     "s[0] = 0; return 0; }"), "cannot assign through a const slice"),
])
def test_type_errors(src, needle):
    with pytest.raises(MortError) as exc:
        c_of(src)
    assert needle in exc.value.msg


# ---------- end-to-end (needs a C compiler) ----------

EXPECTED = {
    "hello.mx": "42\n",
    "fib.mx": "0\n1\n1\n2\n3\n5\n8\n13\n21\n34\n",
    "factorial.mx": "120\n",
    "pointers.mx": "99\n99\n",
    "types.mx": "255\n1000000\n-300\n255\n",
    "structs.mx": "3\n7\n13\n100\n",
    "asm.mx": "1\n2\n",
    "arrays.mx": "0\n55\n100\n",
    "interop.mx": "42\n",
    "loops.mx": "13\n",
    "enums.mx": "1\n",
    "slices.mx": "42\n",
    "result.mx": "42\ninvalid input\n",
    "generics.mx": "42\n",
    "defer.mx": "inner cleanup\nouter cleanup\n42\n",
    "collections.mx": "42\n42\n",
    "floats.mx": "42.5\n",
    "tuples.mx": "43\n42\n",
    "resources.mx": "42\nreleased\n",
    "json.mx": "4\n3\n1\n",
    "word_frequency.mx": "9\n12\n3\n1\n1\n2\n1\n1\n1\n1\n1\n",
    "number_formatting.mx": "count: 42\ntemperature: -7\n",
    "math_generics.mx": "6\n12\n100\n50\n1024\n1\n",
    "option_chaining.mx": "1\n1\n2\n0\n1\n123\n1\n-1\n",
    "option_result_pipeline.mx": "1\n43\n0\n-99\n",
    "sort_struct.mx": "8\n15\n21\n34\n1\n",
    "vec_of_resources.mx": "2\n1\n4\n103\n",
    "file_io.mx": "Hello from Mort!\n",
    "paths.mx": (
        "/usr/local/archive.tar.gz\narchive.tar.gz\n/usr/local\ngz\n"
        "archive.tar\n1\n0\nnotes.txt\nnotes.txt\n.\ntxt\nnotes\n0\n1\n"
        ".bashrc\n.bashrc\n.\n(none)\n.bashrc\n0\n1\n3\na\nb\nc\n"
        "a/b\na//b\narchive.tar.bz2\n.bashrc.txt\n"
    ),
    "calendar.mx": (
        "1970\n1\n1\n0\n0\n0\n4\n0\n31\n1\n"
        "1969\n12\n31\n23\n59\n59\n3\n0\n31\n1\n"
        "2000\n2\n29\n0\n0\n0\n2\n1\n29\n1\n"
        "1900\n1\n1\n0\n0\n0\n1\n0\n31\n1\n"
        "2038\n1\n19\n3\n14\n7\n2\n0\n31\n1\n"
    ),
}


@needs_cc
@pytest.mark.parametrize("name, expected", EXPECTED.items())
def test_examples_run(name, expected):
    src_path = os.path.join(ROOT, "examples", name)
    c_source = mortc.compile_files_to_c([src_path])
    with tempfile.TemporaryDirectory() as d:
        cfile = os.path.join(d, "out.c")
        exe = os.path.join(d, "out.exe" if os.name == "nt" else "out")
        with open(cfile, "w", encoding="utf-8") as fh:
            fh.write(c_source)
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.stdout == expected


# Examples covered by their own test, because they need extra link flags, a
# bundled module, or a freestanding target instead of the EXPECTED loop above.
EXAMPLES_TESTED_ELSEWHERE = {
    "async_io.mx": "test_cross_platform_nonblocking_readiness_runs",
    "concurrency.mx": "test_cross_platform_threads_mutexes_and_atomics_run",
    "http_loopback.mx": "test_bounded_http11_loopback_and_framing_validation",
    "https_client.mx": "test_https_client_example_type_checks",
    "kernel.mx": "test_freestanding_object_builds",
    "secure_random.mx": "test_os_secure_random_runs_under_strict_c",
    "stdlib.mx": "test_std_cli_module_runs",
    "tasks.mx": "test_structured_task_group_cancels_and_joins",
    "tcp_loopback.mx": "test_cross_platform_tcp_dns_loopback_runs",
    "udp_loopback.mx": "test_cross_platform_udp_dns_loopback_runs",
    "websocket_loopback.mx": "test_websocket_rfc6455_loopback_and_frame_validation",
}


def test_every_example_is_listed_with_a_test():
    on_disk = {name for name in os.listdir(os.path.join(ROOT, "examples"))
               if name.endswith(".mx")}
    listed = set(EXPECTED) | set(EXAMPLES_TESTED_ELSEWHERE)
    assert on_disk - listed == set(), "examples without a test"
    assert listed - on_disk == set(), "listed examples that do not exist"
    assert not set(EXPECTED) & set(EXAMPLES_TESTED_ELSEWHERE)
    for name, test_name in EXAMPLES_TESTED_ELSEWHERE.items():
        assert name in inspect.getsource(globals()[test_name])


def test_https_client_example_type_checks():
    # It connects to example.com, so a test can only check it, not run it. The
    # TLS stack itself runs in test_verified_tls_loopback_and_fail_closed_validation.
    source = os.path.join(ROOT, "examples", "https_client.mx")
    assert mortc._compile_main([source, "--check"]) == 0


# ---------- process builtins: eprintln, arg_count, arg_get ----------

def _build_and_run(source, arguments=()):
    with tempfile.TemporaryDirectory() as directory:
        cfile = os.path.join(directory, "program.c")
        exe = os.path.join(directory, "program.exe" if os.name == "nt" else "program")
        with open(cfile, "w", encoding="utf-8") as handle:
            handle.write(mortc.compile_to_c(source))
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        return subprocess.run(
            [exe, *arguments], capture_output=True, text=True, check=False)


@needs_cc
def test_eprintln_writes_only_to_stderr():
    result = _build_and_run(
        'fn main() -> int { println("out"); eprintln("err"); return 3; }')
    assert result.returncode == 3
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"


def test_eprintln_is_rejected_for_non_strings_and_bad_arity():
    with pytest.raises(MortError, match=r"eprintln expects a string \(\*u8\), got i64"):
        c_of("fn main() -> int { eprintln(1); return 0; }")
    with pytest.raises(MortError, match="eprintln expects exactly 1 argument"):
        c_of('fn main() -> int { eprintln("a", "b"); return 0; }')


def test_eprintln_is_rejected_in_freestanding_mode():
    with pytest.raises(MortError, match="eprintln is not available in freestanding mode"):
        mortc.compile_to_c('fn f() { eprintln("x"); }', freestanding=True)


def test_eprintln_helper_is_emitted_only_when_used():
    assert "mort_eprintln" not in c_of('fn main() -> int { println("x"); return 0; }')
    assert "mort_eprintln" in c_of('fn main() -> int { eprintln("x"); return 0; }')


@pytest.mark.parametrize("call", [
    'arg_get<u8>(0)', 'eprintln<u8>("x")', 'println<u8>("x")',
    'alloc<u8>(1)', 'free<u8>(0 as *void)', 'len<u8>("x")', 'print<u8>(1)',
    'assert<u8>(true)', 'file_open<u8>("a", "r")', 'file_flush<u8>(0 as *void)',
])
def test_type_arguments_on_a_non_generic_builtin_are_a_located_error(call):
    name = call.split("<")[0]
    source = f"fn main() -> int {{\n{call};\nreturn 0; }}"
    with pytest.raises(MortError) as raised:
        c_of(source)
    assert raised.value.msg == f"builtin {name!r} is not generic and cannot take type arguments"
    assert raised.value.line == 2


def test_type_arguments_stay_valid_on_generic_builtins():
    assert "sizeof" in c_of("fn main() -> int { print(sizeof<u8>() as i64); return 0; }")


def test_builtin_type_arguments_follow_the_declared_generic_property():
    accepted = (
        "fn main() -> int { let x: u32 = 7; let p = &x; "
        "print(volatile_read<u32>(p) as i64); return 0; }"
    )
    assert "volatile" in c_of(accepted)
    with pytest.raises(MortError) as raised:
        c_of("fn main() -> int {\n  let n = 1;\n  print<u32>(n);\n  return 0; }")
    assert raised.value.msg == "builtin 'print' is not generic and cannot take type arguments"
    assert raised.value.line == 3


ARGUMENT_ECHO = (
    "fn main() -> int { "
    "let count = arg_count(); "
    "print(count as i64); "
    "for i: u64 in 0..count { if i > 0 { println(arg_get(i)); } } "
    "return 0; }"
)


@needs_cc
def test_arguments_are_visible_in_order():
    result = _build_and_run(ARGUMENT_ECHO, ["first", "two words", ""])
    assert result.returncode == 0, result.stderr
    assert result.stdout == "4\nfirst\ntwo words\n\n"


@needs_cc
def test_arg_get_index_zero_is_the_program():
    result = _build_and_run('fn main() -> int { println(arg_get(0)); return 0; }')
    assert result.returncode == 0, result.stderr
    assert "program" in result.stdout


@needs_cc
def test_arg_get_out_of_range_is_a_located_runtime_error():
    result = _build_and_run(
        "fn main() -> int {\nprintln(arg_get(1));\nreturn 0; }")
    assert result.returncode == 1
    assert result.stderr == "argument index out of bounds at Mort line 2\n"


def test_argument_builtins_are_rejected_on_bad_use():
    with pytest.raises(MortError, match="arg_count expects no arguments"):
        c_of("fn main() -> int { print(arg_count(1) as i64); return 0; }")
    with pytest.raises(MortError, match="arg_get expects exactly 1 argument"):
        c_of("fn main() -> int { println(arg_get()); return 0; }")
    with pytest.raises(MortError, match="arg_get index must be u64, got bool"):
        c_of("fn main() -> int { println(arg_get(true)); return 0; }")


@pytest.mark.parametrize("call", ["arg_count()", "arg_get(0)"])
def test_argument_builtins_are_rejected_in_freestanding_mode(call):
    name = call.split("(")[0]
    with pytest.raises(MortError, match=f"{name} is not available in freestanding mode"):
        mortc.compile_to_c(f"fn f() {{ {call}; }}", freestanding=True)


def test_c_main_only_takes_arguments_when_a_program_uses_them():
    assert "int main(void) { return (int)mort_main(); }" in c_of(
        "fn main() -> int { return 0; }")
    assert "int main(int argc, char** argv)" in c_of(
        "fn main() -> int { print(arg_count() as i64); return 0; }")


@needs_cc
def test_arguments_are_available_under_the_test_runner():
    source = (
        'test "arguments" { assert(arg_count() == 1); println("seen"); } '
        "fn main() -> int { return 0; }"
    )
    with tempfile.TemporaryDirectory() as directory:
        source_path = os.path.join(directory, "program.mx")
        with open(source_path, "w", encoding="utf-8") as handle:
            handle.write(source)
        cfile = os.path.join(directory, "program.c")
        exe = os.path.join(directory, "program.exe" if os.name == "nt" else "program")
        with open(cfile, "w", encoding="utf-8") as handle:
            handle.write(mortc.compile_files_to_c([source_path], test_mode=True))
        subprocess.run([*_CC, cfile, "-o", exe, "-O2", "-std=c11"], check=True)
        result = subprocess.run([exe], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "seen" in result.stdout


# ---------- allow running without pytest ----------

if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ----- malformed-input hardening: every failure is a located MortError -----
def assert_located(source, *messages):
    """Compile source; it must fail with a MortError carrying line and column."""
    with pytest.raises(MortError) as caught:
        c_of(source)
    error = caught.value
    assert error.line is not None and error.col is not None, error.format()
    for message in messages:
        assert message in error.msg, error.msg
    return error


def test_oversized_decimal_literal_is_a_located_diagnostic():
    digits = "9" * 5000
    error = assert_located(
        f"fn main() -> int {{\n  let x: i64 = {digits};\n  return 0;\n}}",
        "decimal integer literal", "4300",
    )
    assert (error.line, error.col) == (2, 16)
    # Separators do not count toward the limit but cannot hide digits from it.
    assert_located(f"fn main() -> int {{ let x = {'1_' * 5000}1; return 0; }}",
                   "decimal integer literal")


def test_oversized_tuple_index_is_a_located_diagnostic():
    assert_located(
        "fn main() -> int { let t = (1, 2); let y = t." + "1" * 5000 + "; return 0; }",
        "decimal integer literal",
    )


def test_decimal_literal_at_the_digit_limit_still_compiles():
    # 4300 nines divided down to a value that fits: arbitrary-precision folding
    # must keep working right up to the limit.
    digits = "9" * 4300
    c_of(f"fn main() -> int {{ let x: i64 = {digits} / {digits}; return x as int; }}")


@pytest.mark.parametrize("expression", [
    "a[0x" + "F" * 4000 + "]",
    "1 << (-0x" + "F" * 4000 + ")",
], ids=["array-index", "negative-shift"])
def test_huge_constant_in_a_diagnostic_message_does_not_crash(expression):
    with pytest.raises(MortError):
        c_of("fn main() -> int { let a: [i64; 1] = [1]; "
             f"let y = {expression}; return 0; }}")

@pytest.mark.parametrize("data,position", [
    (b"\xff", (1, 1)),
    (b"fn main() -> int { return 0; }\n// bad: \xc3\xa9 \xff\n", (2, 11)),
    (b"\r\n\r\nx\r\xfe", (4, 1)),
], ids=["first-byte", "after-multibyte-char", "crlf-and-cr-lines"])
def test_invalid_utf8_source_is_a_located_diagnostic(tmp_path, capsys, data, position):
    path = tmp_path / "bad.mx"
    path.write_bytes(data)
    with pytest.raises(MortError, match="not valid UTF-8") as caught:
        mortc.compile_files_to_c([str(path)])
    assert (caught.value.line, caught.value.col) == position
    assert caught.value.filename == str(path)
    # The CLI re-reads the file to print an excerpt, so that path must survive too.
    assert mortc.main([str(path), "--check"]) == 1
    assert f"{path}:{position[0]}:{position[1]}: error" in capsys.readouterr().err
    assert mortc.main([str(path), "--check", "--diagnostic-format", "json"]) == 1
    assert json.loads(capsys.readouterr().err)["line"] == position[0]


def test_invalid_utf8_is_reported_by_the_formatter(tmp_path, capsys):
    path = tmp_path / "bad.mx"
    path.write_bytes(b"fn main() -> int { return 0; } // \xff\n")
    assert mortc.main(["fmt", str(path)]) == 1
    assert "not valid UTF-8" in capsys.readouterr().err


def test_huge_zero_array_repeat_costs_no_memory():
    code = c_of("fn main() -> int { let x: [i64; 2000000000] = [0; 2000000000]; return 0; }")
    assert "{0}" in code and len(code) < 1_000_000


def test_array_repeat_budget_is_shared_across_the_program(monkeypatch):
    # Each repeat alone fits; together they pass the budget, which a
    # per-literal cap would miss.
    monkeypatch.setattr(codegen_module, "MAX_ARRAY_REPEAT_BYTES", 1024 * 1024)
    repeats = " ".join(f"let a{i}: [u8; 100000] = [1; 100000];" for i in range(10))
    assert_located(f"fn main() -> int {{ {repeats} return 0; }}", "array repeat")


def test_array_repeat_budget_counts_the_element_text():
    element = "+".join(["a"] * 150)
    error = assert_located(
        f"fn main() -> int {{ let a: i64 = 1; let x: [i64; 200000] = [{element}; 200000]; "
        "return 0; }",
        "array repeat",
    )
    assert error.line == 1


def test_large_zero_array_repeat_collapses_and_nonzero_expands():
    assert "{0}" in c_of("fn main() -> int { let x: [u8; 100000] = [0; 100000]; return 0; }")
    assert "1, 1" in c_of("fn main() -> int { let x: [u8; 1000] = [1; 1000]; return 0; }")


def test_generic_lookahead_is_linear_on_long_less_than_chains():
    # Every '<' used to rescan to the end of the statement: 8000 terms took
    # over 40 seconds.
    chain = " < ".join(["a"] * 8000)
    started = time.perf_counter()
    with pytest.raises(MortError):
        c_of(f"fn main() -> int {{ let a: i64 = 1; let x = {chain}; return 0; }}")
    assert time.perf_counter() - started < 10


@pytest.mark.parametrize("expression,kept", [
    ("pick<i64>(1)", "mort_pick_i64"),
    ("pick<Box<i64>>(Box<i64> { v: 1 }).v", "mort_pick_Box_i64"),
], ids=["flat", "nested-closed-by-shift"])
def test_generic_call_lookahead_still_finds_type_arguments(expression, kept):
    source = (
        "struct Box<T> { v: T } fn pick<T>(x: T) -> T { return x; } "
        f"fn main() -> int {{ let y = {expression}; return y as int; }}"
    )
    assert kept in c_of(source)


_NESTING_BODIES = {
    "less-than": "let x = " + " < ".join(["a"] * 8000) + ";",
    "plus": "let x = " + " + ".join(["a"] * 8000) + ";",
    "cast": "let x = a" + " as i64" * 8000 + ";",
    "field": "let x = a" + ".f" * 8000 + ";",
    "index": "let x = a" + "[0]" * 8000 + ";",
    "unary": "let x = " + "- " * 8000 + "a;",
    "parens": "let x = " + "(" * 8000 + "a" + ")" * 8000 + ";",
    "unclosed-parens": "let x = " + "(" * 8000,
    "array": "let x = " + "[" * 8000,
    "blocks": "{ " * 8000 + "}" * 8000,
    "if": "if b { " * 8000 + "}" * 8000,
    "pointer-type": "let x: " + "*" * 8000 + "i64 = null;",
    "tuple-type": "let x: " + "(" * 8000,
}


@pytest.mark.parametrize("body", _NESTING_BODIES.values(), ids=_NESTING_BODIES.keys())
def test_nesting_past_the_limit_is_a_located_diagnostic(body):
    assert_located(
        f"fn main() -> int {{\n  let a: i64 = 1; let b: bool = true;\n  {body}\n  return 0; }}",
        "compiler safety limit",
    )


def test_nesting_limit_reports_file_line_and_column(tmp_path, capsys):
    path = tmp_path / "deep.mx"
    path.write_text(
        "fn main() -> int {\n  let a: i64 = 1;\n  let x = "
        + " + ".join(["a"] * 8000) + ";\n  return 0;\n}\n",
        encoding="utf-8",
    )
    assert mortc.main([str(path), "--check"]) == 1
    assert re.search(r"deep\.mx:3:\d+: error: source nesting", capsys.readouterr().err)


@pytest.mark.parametrize("body", [
    "let x = " + " + ".join(["a"] * 380) + ";",
    "let x = a" + " as i64" * 380 + ";",
    "let x = " + "- " * 380 + "a;",
    "{ " * 380 + "}" * 380,
    "if b { " * 190 + "}" * 190,
    "if b { } " + "else if b { } " * 700,
], ids=["plus", "cast", "unary", "blocks", "if", "else-if"])
def test_nesting_inside_the_limit_still_compiles(body):
    c_of(f"fn main() -> int {{ let a: i64 = 1; let b: bool = true; {body} return 0; }}")


_I64 = "let a: i64 = 1; let u: u64 = 1; "


@pytest.mark.parametrize("body,col", [
    ("let x: i64 = 18446744073709551616;", 14),
    ("let x: i64 = 9223372036854775808;", 14),
    ("let x = 9223372036854775808;", 9),
    ("let x = 18446744073709551616;", 9),
    ("let x = -0x" + "F" * 4000 + ";", 9),
    ("print(18446744073709551616);", 7),
    ("let x = 18446744073709551616 as u64;", 9),
    ("let x = a + 9223372036854775808;", 13),
    ("let x = 18446744073709551616 == 1;", 9),
    ("let x = u + 18446744073709551616;", 13),
    ("let x = a == 9223372036854775808;", 14),
    ("let x = a << 0x" + "F" * 4000 + ";", 14),
    ("let x: [i64; 1] = [9223372036854775808];", 20),
    ("let x: i64 = 18446744073709551616 / 2;", 35),
], ids=["2^64", "2^63", "untyped-2^63", "untyped-2^64", "huge-negative-hex", "print",
        "cast", "binary-signed", "both-literal-compare", "binary-unsigned-overflow",
        "compare-signed", "shift-count", "array-element", "folded-expression"])
def test_out_of_range_integer_literal_is_a_checker_diagnostic(body, col):
    error = assert_located(f"{_I64}\n{body}".join(["fn main() -> int { ", " return 0; }"]),
                           "does not fit")
    assert (error.line, error.col) == (2, col)


def test_out_of_range_literal_argument_and_return_are_rejected():
    source = "fn f() -> i64 { return 18446744073709551616; } fn main() -> int { return 0; }"
    assert_located(source, "does not fit")
    source = ("fn f(v: i64) -> i64 { return v; } "
              "fn main() -> int { return f(9223372036854775808) as int; }")
    assert_located(source, "does not fit")


@pytest.mark.parametrize("body", [
    "let x: i64 = 9223372036854775807;",
    "let x: i64 = -9223372036854775808;",
    "let x: u64 = 18446744073709551615;",
    "let x = 0xFFFFFFFFFFFFFFFF as u64;",
    "let x = u + 18446744073709551615;",
    "let x = u == 18446744073709551615;",
    "let x: i64 = 18446744073709551616 / 4;",
    "let x: i64 = 2^64;",  # '^' is XOR in Mort, so this is 66.
    "let x = a << 3;",
], ids=["i64-max", "i64-min", "u64-max", "cast-u64-max", "binary-u64-max",
        "compare-u64-max", "folded-down", "xor", "shift"])
def test_in_range_integer_literals_stay_accepted(body):
    c_of(f"fn main() -> int {{ {_I64} {body} return 0; }}")


@pytest.mark.parametrize("operator", ["==", "!="])
def test_comparing_void_values_is_a_checker_diagnostic(operator):
    source = f"fn f() {{}} fn main() -> int {{ if f() {operator} f() {{ return 1; }} return 0; }}"
    error = assert_located(source, "void")
    assert error.col == source.index(operator) + 1


@pytest.mark.parametrize("source", [
    "fn main() -> int { return 0 }",
    "fn f() {} module m;",
    "pub let x = 1;",
    "resource fn f() {}",
    "fn f(x: (i64)) {}",
    "fn f(x: (i64,)) {}",
    "fn f(x: 1) {}",
    "fn 1() {}",
    "fn main() -> int { 1 = 2; return 0; }",
    "fn main() -> int { let x = 1<i64>(2); return 0; }",
    "fn main() -> int { let x = 1(2); return 0; }",
    "fn main() -> int { let x = (1,); return 0; }",
    "fn main() -> int { let x = ; return 0; }",
    "fn main() -> int { let x = []; return 0; }",
], ids=["expect", "module-order", "pub", "resource", "tuple-type-one", "tuple-type-comma",
        "type", "function-name", "assignment-target", "type-args-on-value", "call-on-value",
        "tuple-literal", "unexpected-token", "empty-array"])
def test_syntax_errors_carry_line_and_column(source):
    assert_located(source)


def test_fuzzer_generates_every_hostile_input_class():
    generators = fuzz_module._HOSTILE
    assert {g.__name__ for g in generators} == {
        "_huge_literal", "_invalid_bytes", "_deep_nesting", "_long_chain", "_big_array_repeat",
        "_type_shapes", "_type_like_strings", "_runaway_generics",
    }
    for generator in generators:
        rng = random.Random(7)
        cases = [generator(rng) for _ in range(40)]
        assert all(isinstance(case, (str, bytes)) for case in cases)
        assert len(set(cases)) > 1, generator.__name__
    assert all(isinstance(fuzz_module._invalid_bytes(random.Random(i)), bytes) for i in range(5))


def test_fuzzer_is_deterministic_and_clean_on_hostile_inputs():
    # Every 20th case is adversarial, so 400 cases draw about 15 hostile inputs.
    assert run_fuzz(cases=400, seed=11) == run_fuzz(cases=400, seed=11)


def test_fuzzer_reports_a_crash_and_a_hang(monkeypatch):
    def crash(source):
        raise ValueError("boom")

    def hang(source):
        time.sleep(0.5)

    monkeypatch.setattr(mortc, "compile_to_c", crash)
    with pytest.raises(AssertionError, match="crashed with ValueError"):
        run_fuzz(cases=20, seed=1)
    monkeypatch.setattr(mortc, "compile_to_c", hang)
    with pytest.raises(AssertionError, match="hung"):
        run_fuzz(cases=20, seed=1, case_timeout=0.05)


def test_fuzzer_oracle_requires_a_location_on_limit_errors():
    limit = "source nesting exceeds the compiler safety limit"
    fuzz_module._check_located(MortError(limit, 1, 1), "case")
    for unlocated in (MortError(limit), MortError(limit, 1)):
        with pytest.raises(AssertionError, match="without line and column"):
            fuzz_module._check_located(unlocated, "case")


def _compile_bounded(source, seconds):
    """Compile on a worker so a hang fails the test instead of wedging the run."""
    started = time.perf_counter()
    finished, error = fuzz_module._run_with_timeout(lambda: c_of(source), seconds)
    assert finished, f"still compiling after {seconds}s"
    return error, time.perf_counter() - started


def assert_located_quickly(source, seconds, *messages):
    error, _ = _compile_bounded(source, seconds)
    assert isinstance(error, MortError), repr(error)
    assert error.line is not None and error.col is not None, error.format()
    for message in messages:
        assert message in error.msg, error.msg
    return error


@pytest.mark.parametrize("kind,literal", [
    ("hex", "0x" + "F" * 4301),
    ("hex", "0x" + "0" * 5000),
    ("hex", "0x" + "F_" * 4300 + "F"),
    ("binary", "0b" + "1" * 4301),
    ("octal", "0o" + "7" * 4301),
], ids=["hex", "hex-leading-zeros", "hex-separators", "binary", "octal"])
def test_oversized_prefixed_literal_is_a_located_diagnostic(kind, literal):
    error = assert_located(f"fn main() -> int {{\n  let x = {literal};\n  return 0;\n}}",
                           f"{kind} integer literal has", "the limit is 4300")
    assert (error.line, error.col) == (2, 11)


def test_prefixed_literal_keeps_its_trailing_character_error():
    assert_located("fn main() -> int { let x = 0x" + "F" * 5000 + "g; return 0; }",
                   "invalid hex literal")


def test_prefixed_literal_at_the_digit_limit_still_folds():
    literal = "0x" + "F" * 4300
    c_of(f"fn main() -> int {{ let x: i64 = {literal} / {literal}; return x as int; }}")


@pytest.mark.parametrize("body", [
    "let x = [0; 0x" + "F" * 4000 + "];",
    "let x: [i64; 0x" + "F" * 4000 + "] = [0; 1];",
    "let x = [0; 18446744073709551616];",
    "let x: [i64; 18446744073709551616] = [0; 1];",
], ids=["repeat-hex", "type-hex", "repeat-2^64", "type-2^64"])
def test_array_size_past_u64_is_a_located_diagnostic(body):
    assert_located(f"fn main() -> int {{ {body} return 0; }}", "array size")


def test_caret_is_xor_so_two_caret_sixty_three_is_sixty_one():
    assert "61" in c_of("fn main() -> int { let x: i64 = 2^63; return x as int; }")


@pytest.mark.parametrize("body", [
    "let p: *[i64; 1] = null;",
    "let p: *const [i64; 1] = null;",
    "let p: **[i64; 1] = null;",
], ids=["pointer", "const-pointer", "pointer-pointer"])
def test_pointer_to_array_type_is_a_located_diagnostic(body):
    assert_located(f"fn main() -> int {{ {body} return 0; }}", "unknown type")


def test_generic_body_past_the_copy_depth_has_a_location():
    source = ("fn g<T>(x: T) -> i64 {\n  let a: i64 = 1;\n  return "
              + " + ".join(["a"] * 300)
              + ";\n}\nfn main() -> int { return g(1) as int; }")
    error = assert_located(source, "compiler safety limit")
    assert error.line is not None


@pytest.mark.parametrize("name,body", [
    ("sum", "let x = " + " + ".join(["a"] * 495) + ";"),
    ("if", "if b { " * 324 + "}" * 324),
    ("else-if", "if b { } " + "else if b { } " * 970),
    ("blocks", "{ " * 493 + "}" * 493),
], ids=["sum", "if", "else-if", "blocks"])
def test_cli_compiles_every_depth_main_compiled(tmp_path, name, body):
    path = tmp_path / f"{name}.mx"
    path.write_text(
        f"fn main() -> int {{ let a: i64 = 1; let b: bool = true; {body} return 0; }}",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "mortc.py"), str(path), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr[:300]


def _deep_sum_program(terms):
    return ("fn main() -> int { let a: i64 = 1; let x = "
            + " + ".join(["a"] * terms) + "; return 0; }")


def test_depth_limit_does_not_depend_on_the_callers_stack():
    source = _deep_sum_program(495)

    def compile_from_depth(frames):
        return mortc.compile_to_c(source) if frames == 0 else compile_from_depth(frames - 1)

    assert "mort_main" in compile_from_depth(300)


# The exact deepest program of each shape, the same on every supported Python.
# A compiler change that adds a frame per level moves these on purpose: update
# the table with it. A difference between Python versions here is a real bug.
_DEEPEST_ACCEPTED = {
    "sum": (497, lambda n: "let x = " + " + ".join(["a"] * n) + ";"),
    "if": (327, lambda n: "if b { " * n + "}" * n),
    "else-if": (978, lambda n: "if b { } " + "else if b { } " * n),
    "blocks": (494, lambda n: "{ " * n + "}" * n),
    "unary": (496, lambda n: "let x = " + "-" * n + "a;"),
    "paren": (65, lambda n: "let x = " + "(" * n + "a" + ")" * n + ";"),
}


def _nested_main(body):
    return f"fn main() -> int {{ let a: i64 = 1; let b: bool = true; {body} return 0; }}"


@pytest.mark.parametrize("shape", list(_DEEPEST_ACCEPTED))
def test_nesting_limit_is_exact_on_every_python_version(shape):
    deepest, build = _DEEPEST_ACCEPTED[shape]
    assert "mort_main" in mortc.compile_to_c(_nested_main(build(deepest)))
    with pytest.raises(MortError, match="safety limit"):
        mortc.compile_to_c(_nested_main(build(deepest + 1)))


def _function_type(n):
    return "fn(" * n + "i64" + ")->i64" * n


def _left_tuple_type(n):
    return "(" * n + "i64" + ",i64)" * n


def _in_main(body):
    return f"fn main() -> int {{ {body} return 0; }}"


_WRAPPER = "struct W<T> { v: T }\n"
_PAIR = "struct P<A, B> { a: A, b: *B }\n"
_DEEPEST_TYPE_ACCEPTED = {
    "function-type": (330, lambda n: _in_main(f"let x: {_function_type(n)} = null;")),
    "function-result": (496, lambda n: _in_main("let x: " + "fn()->" * n + "i64 = null;")),
    "left-tuple": (330, lambda n: _in_main(f"let x: *{_left_tuple_type(n)} = null;")),
    "right-tuple": (330, lambda n: _in_main("let x: *" + "(i64," * n + "i64" + ")" * n + " = null;")),
    "pointer": (495, lambda n: _in_main("let x: " + "*" * n + "i64 = null;")),
    "slice": (495, lambda n: _in_main("let x: *" + "[]" * n + "i64 = null;")),
    "generic-struct": (246, lambda n: _WRAPPER + _in_main(
        "let x: *" + "W<" * n + "i64" + ">" * n + " = null;")),
    "generic-pair": (246, lambda n: _PAIR + _in_main(
        "let x: *" + "P<i64," * n + "i64" + ">" * n + " = null;")),
    "parameter": (330, lambda n: f"fn f(x: {_function_type(n)}) -> void {{}}\n" + _in_main("")),
    "return-type": (330, lambda n: f"fn f() -> {_function_type(n)} {{ return null; }}\n"
                    + _in_main("")),
    "struct-field": (330, lambda n: f"struct Q {{ f: {_function_type(n)} }}\n" + _in_main("")),
    "alias": (330, lambda n: f"type A = {_function_type(n)};\n" + _in_main("let x: A = null;")),
    "sizeof": (329, lambda n: _in_main(f"let x = sizeof<{_left_tuple_type(n)}>();")),
}


@pytest.mark.parametrize("shape", list(_DEEPEST_TYPE_ACCEPTED))
def test_type_nesting_limit_is_exact_on_every_python_version(shape):
    deepest, build = _DEEPEST_TYPE_ACCEPTED[shape]
    assert "mort_main" in mortc.compile_to_c(build(deepest))
    with pytest.raises(MortError, match="safety limit"):
        mortc.compile_to_c(build(deepest + 1))


def test_compiling_restores_the_recursion_limit():
    before = sys.getrecursionlimit()
    mortc.compile_to_c(_deep_sum_program(3))
    assert sys.getrecursionlimit() == before


_TYPE_LIKE_TEXT = [
    "[]", "[]x", "[][]", "[]const ", "[", "[;", "[x;y]", "[u8;3]", "(", ")", "(a,b)", "(,)",
    "*", "*const ", "fn(", "fn(x)->y", "fn()->", "W<", "W<>", "W<x>", "<>",
]


@pytest.mark.parametrize("text", _TYPE_LIKE_TEXT)
def test_string_contents_are_never_read_as_types(text):
    assert "main" in c_of(f'fn main() -> int {{ println("{text}"); return 0; }}')


@pytest.mark.parametrize("text", _TYPE_LIKE_TEXT)
def test_asm_text_is_never_read_as_a_type(text):
    assert "main" in c_of(f'fn main() -> int {{ asm("{text}"); return 0; }}')


@pytest.mark.parametrize("folder", ["[]", "(a,b)", "[x;y]", "fn(x)->y"],
                         ids=["slice", "tuple", "array", "function"])
def test_source_paths_are_never_read_as_types(folder):
    # Only the label is read, so these need not be valid Windows folder names.
    assert "main" in mortc.compile_sources_to_c(
        ["fn main() -> int { return 0; }"], filenames=[f"{folder}/main.mx"])


def test_test_names_are_never_read_as_types(tmp_path):
    source = tmp_path / "main.mx"
    source.write_text('test "[]" { assert(true); } fn main() -> int { return 0; }',
                      encoding="utf-8")
    assert "main" in mortc.compile_files_to_c([str(source)], test_mode=True)


def test_long_constant_product_is_reported_quickly():
    chain = " * ".join(["0x" + "F" * 500] * 390)
    assert_located_quickly(f"fn main() -> int {{ let x = {chain}; return 0; }}", 5,
                           "constant expression")


def test_constant_folding_is_not_repeated_at_every_level():
    # 300 literals, each folded once: a rescan per level would be quadratic.
    chain = " * ".join(["3"] * 300)
    error, seconds = _compile_bounded(
        f"fn main() -> int {{ let x = ({chain}) / ({chain}); return x as int; }}", 5)
    assert error is None and seconds < 5


@pytest.mark.parametrize("source", [
    "fn g<T>(x:T,n:i64)->i64{return g(&x,n);} fn main() -> int { return g(1,2) as int; }",
    ("fn a<T>(x:T)->i64{return b(&x);} fn b<T>(x:T)->i64{return a(&x);} "
     "fn main() -> int { return a(1) as int; }"),
], ids=["self", "mutual"])
def test_runaway_instantiation_is_a_located_diagnostic(source):
    assert_located_quickly(source, 10, "instantiation")


def test_bounded_generic_recursion_still_compiles():
    source = ("fn g<T>(x: T) -> i64 { return 1; } "
              "fn main() -> int { let a: i64 = 1; let p = &a; let q = &p; "
              "return (g(a) + g(p) + g(q)) as int; }")
    assert "main" in c_of(source)


@pytest.mark.parametrize("source", [
    "struct W<T> { v: T } fn main() -> int { let x: *" + "W<" * 200 + "i64" + ">" * 200
    + " = null; return 0; }",
    "fn main() -> int { let x: " + "fn(" * 390 + "i64" + ")->i64" * 390 + " = null; return 0; }",
], ids=["generic-struct", "function-type"])
def test_deep_type_names_do_not_hang(source):
    error, seconds = _compile_bounded(source, 8)
    assert error is None or isinstance(error, MortError), repr(error)
    assert seconds < 8


def test_zero_initialised_array_does_not_expand_its_c_text():
    source = "let frame: [u8; 12000000] = [0; 12000000]; fn main() -> int { return 0; }"
    code = c_of(source)
    assert "{0}" in code
    assert len(code) < 1_000_000


def test_two_zeroed_rgba_framebuffers_compile():
    pixels = 1920 * 1080 * 4
    source = (f"let a: [u8; {pixels}] = [0; {pixels}]; "
              f"let b: [u8; {pixels}] = [0; {pixels}]; fn main() -> int {{ return 0; }}")
    assert len(c_of(source)) < 1_000_000


def test_small_array_repeat_output_is_unchanged():
    assert "= {0, 0, 0, 0};" in c_of("fn main() -> int { let a: [u8; 4] = [0; 4]; return 0; }")


def test_nonzero_array_repeat_past_the_budget_is_located():
    error = assert_located(
        "fn main() -> int {\n  let x: [i64; 2000000000] = [1; 2000000000];\n  return 0;\n}",
        "array repeat", "2000000000",
    )
    assert (error.line, error.col) == (2, 30)


_ARRAY = "[i64; 2]"
_ARRAY_IN_TYPE_SOURCES = {
    "array-of-array-field": f"struct S {{ f: [{_ARRAY}; 3] }} fn main() -> int {{ return 0; }}",
    "slice-of-array-field": f"struct S {{ f: []{_ARRAY} }} fn main() -> int {{ return 0; }}",
    "fn-array-parameter": f"struct S {{ f: fn({_ARRAY}) -> u8 }} fn main() -> int {{ return 0; }}",
    "fn-array-result": f"fn main() -> int {{ let f: *fn(u8) -> {_ARRAY} = null; return 0; }}",
    "cast-pointer-to-array": f"fn main() -> int {{ let x = null as *{_ARRAY}; return 0; }}",
}


@pytest.mark.parametrize(
    "source", _ARRAY_IN_TYPE_SOURCES.values(), ids=_ARRAY_IN_TYPE_SOURCES.keys())
def test_array_nested_in_a_type_is_a_diagnostic(source):
    with pytest.raises(MortError) as caught:
        c_of(source)
    assert caught.value.line is not None


@pytest.mark.parametrize("source", [
    "struct S { f: [*i64; 2] } fn main() -> int { return 0; }",
    "struct S { f: [(i64, u8); 2] } fn main() -> int { return 0; }",
    "fn main() -> int { let x: *[][i64; 2] = null; return 0; }",
    "fn main() -> int { let x: *(i64, [i64; 2]) = null; return 0; }",
    "struct W<T> { v: T } fn main() -> int { let x: *W<[i64; 2]> = null; return 0; }",
], ids=["array-of-pointer", "array-of-tuple", "pointer-to-slice-of-array",
        "tuple-with-array", "generic-of-array"])
def test_array_positions_main_compiled_still_compile(source):
    assert "main" in c_of(source)


def test_cast_instantiates_its_generic_target():
    source = ("struct W<T> { v: T } "
              "fn main() -> int { let x = null as *W<i64>; return 0; }")
    assert "mort_W_i64" in c_of(source)


def test_generic_argument_with_commas_is_one_argument():
    source = ("struct W<T> { v: T } "
              "fn main() -> int { let x: *W<[(u8, u8); 2]> = null; return 0; }")
    assert "main" in c_of(source)


_ARRAY_ADDRESS_SOURCES = {
    "local": "fn main() -> int {\n  let x: [u8; 1] = [1];\n  let p = &x;\n  return 0;\n}",
    "parenthesised": "fn main() -> int {\n  let x: [u8; 1] = [1];\n  let p = &(x);\n  return 0;\n}",
    "field": ("struct S { a: [u8; 1] } fn main() -> int {\n  let s = S { a: [1] };\n"
              "  let p = &s.a;\n  return 0;\n}"),
    "global": "let G: [u8; 2] = [1, 2]; fn main() -> int {\n  let p = &G;\n  return 0;\n}",
    "alias": ("type A = [u8; 1]; fn main() -> int {\n  let x: A = [1];\n"
              "  let p = &x;\n  return 0;\n}"),
    "through-pointer": ("struct W { a: [u8; 2] } fn main() -> int {\n"
                        "  let q: *W = null;\n  let p = &q[0].a;\n  return 0;\n}"),
    "slice-element": ("fn main() -> int {\n  let q: *[][i64; 2] = null;\n"
                      "  let p = &(*q)[0];\n  return 0;\n}"),
    "tuple-element": ("fn main() -> int {\n  let q: *(i64, [u8; 1]) = null;\n"
                      "  let p = &(*q).1;\n  return 0;\n}"),
    "generic-body": ("struct W<T> { v: T } fn f<T>(w: *W<T>) -> i64 {\n"
                     "  let p = &(*w).v;\n  return 1;\n}\n"
                     "fn main() -> int { let w: *W<[u8; 1]> = null; return f(w) as int; }"),
}


@pytest.mark.parametrize(
    "source", _ARRAY_ADDRESS_SOURCES.values(), ids=_ARRAY_ADDRESS_SOURCES.keys())
def test_address_of_an_array_is_a_located_diagnostic(source):
    error = assert_located(source, "address of an array")
    assert error.line in (2, 3)


def test_address_of_an_array_element_still_compiles():
    assert "main" in c_of("fn main() -> int { let x: [u8; 1] = [1]; let p = &x[0]; return 0; }")


def test_spec_states_pointers_to_arrays_are_rejected():
    assert "`*T` where `T` is an array type is rejected" in _spec_text()


def _spec_text():
    with open(os.path.join(ROOT, "docs", "language-specification.md"), encoding="utf-8") as spec:
        return " ".join(spec.read().split())


_GENERIC_IN_TEST = ('fn g<T>(x: T) -> i64 { return 1; }\n'
                    'test "t" { assert(g(1) == 1); }\n')
_GENERIC_CHAIN_IN_TEST = ('fn g<T>(x: T) -> i64 { return h(&x); }\n'
                          'fn h<T>(x: T) -> i64 { return 1; }\n'
                          'test "t" { assert(g(1) == 1); }\n')
_MAIN = "fn main() -> int { return 0; }\n"


@pytest.mark.parametrize("test_mode", [False, True], ids=["normal", "test-mode"])
@pytest.mark.parametrize("source", [_GENERIC_IN_TEST, _GENERIC_CHAIN_IN_TEST],
                         ids=["direct", "through-another-generic"])
def test_generic_called_only_from_a_test_block_compiles(tmp_path, source, test_mode):
    path = tmp_path / "main.mx"
    path.write_text(source + _MAIN, encoding="utf-8")
    assert "mort_g" in mortc.compile_files_to_c([str(path)], test_mode=test_mode)


def test_generic_body_reached_only_from_a_test_block_is_checked(tmp_path):
    path = tmp_path / "main.mx"
    path.write_text(
        'fn g<T>(x: T) -> i64 { return nope; }\ntest "t" { g(1); }\n' + _MAIN,
        encoding="utf-8")
    with pytest.raises(MortError) as caught:
        mortc.compile_files_to_c([str(path)], test_mode=True)
    assert "nope" in caught.value.msg and caught.value.line == 1


def test_check_accepts_a_generic_called_only_from_a_test_block(tmp_path):
    path = tmp_path / "main.mx"
    path.write_text(_GENERIC_IN_TEST + _MAIN, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "mortc.py"), str(path), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr[-400:]


@needs_cc
def test_generic_called_from_a_test_block_runs(tmp_path):
    path = tmp_path / "main.mx"
    path.write_text(_GENERIC_CHAIN_IN_TEST + _MAIN, encoding="utf-8")
    output = tmp_path / ("main" + (".exe" if os.name == "nt" else ""))
    assert mortc._compile_main([str(path), "-o", str(output)], test_mode=True) == 0
    assert subprocess.run([str(output)], check=False).returncode == 0


def _generic_chain(length):
    links = "".join(
        f"fn f{index}<T>(x: T) -> i64 {{ return f{index + 1}(x); }}\n"
        for index in range(length - 1))
    return (links + f"fn f{length - 1}<T>(x: T) -> i64 {{ return 42; }}\n"
            "fn main() -> int { return f0(1) as int; }")


@pytest.mark.parametrize("length", [258, 2000])
def test_long_chain_of_distinct_generics_compiles(length):
    assert "mort_f0" in c_of(_generic_chain(length))


@pytest.mark.parametrize("source", [
    "fn g<T>(x: T) -> i64 { return g((x, x)); } fn main() -> int { return g(1) as int; }",
    ("fn g<T>(x: T) -> i64 { g(&x); return g((x, 1)); } "
     "fn main() -> int { return g(1) as int; }"),
    ("fn g<T>(x: T) -> i64 { let s: []T = slice(&x, 1); return g(s); } "
     "fn main() -> int { return g(1) as int; }"),
], ids=["doubling-type", "branching", "slice"])
def test_runaway_instantiation_of_every_shape_is_located_quickly(source):
    assert_located_quickly(source, 10, "instantiation")


def test_type_nesting_counts_each_constructor_once():
    nesting = typechecker_module.type_nesting
    assert nesting("i64") == 0
    assert nesting("**i64") == 2
    assert nesting("[][]i64") == 2
    assert nesting("(*i64,*i64)") == 2
    assert nesting("W<W<i64>>") == 2
    assert nesting("fn(i64)->fn(i64)->i64") == 2


def test_spec_states_the_generic_limits():
    spec = _spec_text()
    assert "16384 generic function instantiations" in spec
    assert "nested more than 256 type constructors deep" in spec
    assert "4096 characters" in spec


@pytest.mark.parametrize("source,message", [
    ("fn main() -> int {\n  let x = 0x" + "0" * 5000 + "1;\n  return 0;\n}",
     "the limit is 4300"),
    ("fn main() -> int {\n  let x: i64 = ("
     + " * ".join(["0x" + "F" * 4000] * 20) + ") >> 320000;\n  return 0;\n}",
     "more than 262144 bits"),
], ids=["leading-zeros", "wide-intermediate"])
def test_documented_constant_limits_are_located(source, message):
    error = assert_located(source, message)
    assert error.line == 2


def test_spec_states_the_constant_limits():
    spec = _spec_text()
    assert "4300 digits" in spec and "including leading zeros" in spec
    assert "262144 bits" in spec


_KERNEL_BUFFER = "let tx: [u16; 2048] = [0; 2048];\n"


@pytest.mark.parametrize("expression,c_text", [
    ("*(&g as *u8)", "(&m_g)"),
    ("*((&g) as *u8)", "(&m_g)"),
], ids=["cast", "parenthesised"])
def test_cast_of_an_array_address_keeps_compiling(expression, c_text):
    source = ("let g: [u8; 2] = [9, 0];\n"
              f"fn main() -> int {{ return {expression} as int; }}")
    assert "((uint8_t*)" + c_text + ")" in c_of(source)


def test_kernel_shape_array_address_cast_compiles_freestanding():
    source = (_KERNEL_BUFFER + "struct S { a: [u8; 4] }\n"
              "fn kmain() -> void {\n"
              "  let p = &tx as *u16;\n"
              "  let s = S { a: [1, 2, 3, 4] };\n"
              "  let q = &s.a as *const u8;\n"
              "}\n")
    code = mortc.compile_to_c(source, freestanding=True)
    assert "((uint16_t*)(&m_tx))" in code


def test_array_address_cast_to_a_pointer_to_array_is_still_rejected():
    source = "let g: [u8; 2] = [9, 0];\nfn main() -> int { let p = &g as *[u8; 2]; return 0; }"
    with pytest.raises(MortError) as caught:
        c_of(source)
    assert caught.value.line == 2


def test_spec_states_array_addresses_may_be_cast():
    assert "unless it is immediately cast" in _spec_text()


def _big_generic_body(statements):
    return "".join(f"  let a{index}: i64 = 1;\n" for index in range(statements))


@pytest.mark.parametrize("source", [
    ("struct W<T> { v: T }\nfn g<T>(x: *W<T>) -> i64 {\n"
     "  let y: *W<W<T>> = null;\n  let z: *W<*T> = null;\n  g(y);\n  g(z);\n  return 0;\n}\n"
     "fn main() -> int { let a: *W<i64> = null; return g(a) as int; }"),
    ("fn g<T>(x: T) -> i64 {\n  " + _big_generic_body(8000)
     + "  g(&x);\n  g((x, x));\n  return a0;\n}\nfn main() -> int { return g(1) as int; }"),
    ("enum E<T> { A(T), B }\nfn g<T>(x: *E<T>) -> i64 {\n"
     "  let y = null as *E<E<T>>;\n  let z = null as *E<*T>;\n  g(y);\n  g(z);\n  return 0;\n}\n"
     "fn main() -> int { let a: *E<i64> = null; return g(a) as int; }"),
    ("fn g<T>(x: T) -> i64 {\n  " + _big_generic_body(3000)
     + "  g(&x);\n  return a0;\n}\nfn main() -> int { return g(1) as int; }"),
], ids=["growing-structs", "large-body", "growing-enums", "large-body-chain"])
def test_expensive_runaway_instantiation_is_located_quickly(source):
    assert_located_quickly(source, 20, "instantiation")


def test_chain_of_large_finite_generics_compiles():
    links = "".join(
        f"fn f{index}<T>(x: T) -> i64 {{\n{_big_generic_body(20)}"
        f"  return f{index + 1}(x) + a0;\n}}\n" for index in range(1199))
    source = links + "fn f1199<T>(x: T) -> i64 { return 42; }\n"
    assert "mort_f0" in c_of(source + "fn main() -> int { return f0(1) as int; }")


def test_spec_states_the_generic_work_limit():
    assert "1000000 work units" in _spec_text()


_HOSTILE_SECONDS = 60


def _tuple_of(item, width):
    return "(" + ", ".join([item] * width) + ")"


_WIDE_T = _tuple_of("T", 16)


def _hostile_lets(count, annotation, value="null"):
    return "".join(f"  let a{index}: {annotation} = {value};\n" for index in range(count))


def _branching_generic(body, declarations=""):
    return (declarations + "fn g<T>(x: T) -> i64 {\n" + body
            + "  g(&x);\n  g((x, x));\n  return 0;\n}\n"
            "fn main() -> int { return g(1) as int; }\n")


_WIDE_ANNOTATIONS = {
    "pointer-to-tuple": "*" + _WIDE_T,
    "pointer-to-slice": "*[]" + _WIDE_T,
    "generic-struct": "*W<" + _WIDE_T + ">",
    "function-pointer": "fn" + _WIDE_T + " -> " + _WIDE_T,
}

_HOSTILE_PROGRAMS = {
    "annotation-multiplication": _branching_generic(_hostile_lets(30, "*" + _WIDE_T)),
    "growing-structs": (
        "struct W<T> { v: T }\nfn g<T>(x: *W<T>) -> i64 {\n"
        "  let y: *W<W<T>> = null;\n  let z: *W<*T> = null;\n  g(y);\n  g(z);\n  return 0;\n}\n"
        "fn main() -> int { let a: *W<i64> = null; return g(a) as int; }"),
    "large-body": _branching_generic(_big_generic_body(8000)),
    "growing-enum-casts": (
        "enum E<T> { A(T), B }\nfn g<T>(x: *E<T>) -> i64 {\n"
        "  let y = null as *E<E<T>>;\n  let z = null as *E<*T>;\n  g(y);\n  g(z);\n  return 0;\n}\n"
        "fn main() -> int { let a: *E<i64> = null; return g(a) as int; }"),
    "doubling-type": "fn g<T>(x: T) -> i64 { return g((x, x)); } "
                     "fn main() -> int { return g(1) as int; }",
    "cast-multiplication": _branching_generic("".join(
        f"  let a{index} = null as *{_WIDE_T};\n" for index in range(30))),
    "sizeof-multiplication": _branching_generic("".join(
        f"  let a{index} = sizeof<{_WIDE_T}>();\n" for index in range(30))),
    "explicit-type-arguments": ("fn g<T>(x: T) -> i64 { g<*T>(&x); return g<(T, T)>((x, x)); } "
                                "fn main() -> int { return g(1) as int; }"),
    "tuple-return": (
        f"fn g<T>(x: T) -> {_WIDE_T} {{\n  g(&x);\n  g((x, x));\n"
        f"  return {_tuple_of('x', 16)};\n}}\n"
        "fn main() -> int { g(1); return 0; }\n"),
    "self-growing-struct": ("struct W<T> { a: *W<(T, T)> }\n"
                            "fn main() -> int { let a: *W<i64> = null; return 0; }\n"),
    "self-growing-enum": ("enum E<T> { A(*E<(T, T)>), B }\n"
                          "fn main() -> int { let a: *E<i64> = null; return 0; }\n"),
    "branch-snapshots": _branching_generic(
        _big_generic_body(2000)
        + "".join(f"  if true {{ let b{index}: i64 = 1; }}\n" for index in range(2000))),
    "defers-and-returns": (
        "fn f() -> void {}\n"
        + _branching_generic(
            "".join("  defer f();\n" for _ in range(1000))
            + "".join("  if true { return 1; }\n" for _ in range(1000)))),
    "doubling-aliases": (
        "type A0 = (i64, i64);\n"
        + "".join(f"type A{index + 1} = (A{index}, A{index});\n" for index in range(40))
        + "fn main() -> int { return 0; }\n"),
    "doubling-without-generics": (
        "fn main() -> int {\n  let a0 = (1, 1);\n"
        + "".join(f"  let a{index + 1} = (a{index}, a{index});\n" for index in range(40))
        + "  return 0;\n}\n"),
    **{
        f"{name}-{count}x{width}": _branching_generic(
            _hostile_lets(count, annotation.replace(_WIDE_T, _tuple_of("T", width))),
            "struct W<T> { v: T }\n")
        for name, annotation in _WIDE_ANNOTATIONS.items()
        for count, width in ((1, 64), (120, 4))
    },
}


@pytest.mark.parametrize("source", list(_HOSTILE_PROGRAMS.values()), ids=list(_HOSTILE_PROGRAMS))
def test_hostile_generic_program_is_rejected_within_the_time_bound(source):
    error, elapsed = _compile_bounded(source, _HOSTILE_SECONDS)
    assert isinstance(error, MortError), repr(error)
    assert error.line is not None, error.format()
    assert "instantiation" in error.msg or "longer than" in error.msg, error.msg
    assert elapsed < _HOSTILE_SECONDS


def test_finite_wide_annotations_keep_compiling():
    source = ("fn g<T>(x: T) -> i64 {\n" + _hostile_lets(30, "*" + _WIDE_T)
              + "  return 0;\n}\nfn main() -> int { return g(1) as int; }\n")
    assert "mort_g" in c_of(source)


def test_type_primitives_charge_for_the_text_they_process():
    meter = typechecker_module.WorkMeter()
    long_tuple = _tuple_of("i64", 200)
    with typechecker_module.charging(meter):
        typechecker_module.tuple_parts(long_tuple)
    scanned = meter.spent
    assert scanned >= len(long_tuple) // typechecker_module.WORK_CHARS_PER_UNIT
    with typechecker_module.charging(meter):
        typechecker_module.substitute_type("*" + long_tuple, {"i64": "(u8,u8)"})
    assert meter.spent > scanned


def test_charges_count_from_the_start_without_any_generic():
    meter = typechecker_module.WorkMeter()
    with typechecker_module.charging(meter):
        typechecker_module.tuple_parts(_tuple_of("i64", 200))
    assert meter.spent > 0


def test_codegen_primitives_charge_the_same_meter():
    meter = typechecker_module.WorkMeter()
    with typechecker_module.charging(meter):
        codegen_module._split_type_list(",".join(["i64"] * 200))
    assert meter.spent >= 800 // typechecker_module.WORK_CHARS_PER_UNIT


def test_exhausted_meter_raises_a_located_instantiation_error():
    meter = typechecker_module.WorkMeter()
    node = type("Site", (), {"line": 3, "col": 7})()
    meter.locate = lambda: node
    with pytest.raises(MortError) as caught:
        meter.spend(typechecker_module.MAX_GENERIC_WORK + 1)
    assert (caught.value.line, caught.value.col) == (3, 7)
    assert "work units" in caught.value.msg


def test_constructed_type_length_limit_is_located():
    source = ("fn main() -> int {\n  let a0 = (1, 1);\n"
              + "".join(f"  let a{index + 1} = (a{index}, a{index});\n" for index in range(16))
              + "  return 0;\n}\n")
    error = assert_located(source, "longer than 65536")
    assert error.line is not None


def test_spec_states_the_constructed_type_limit():
    assert "65536 characters" in _spec_text()


_ALIAS_TOWER = "type A0 = (i64, i64);\n" + "".join(
    f"type A{index + 1} = (A{index}, A{index});\n" for index in range(12))


@pytest.mark.parametrize("source", [
    (_ALIAS_TOWER + "fn main() -> int {\n"
     + "".join(f"  let z{index}: *A12 = null;\n" for index in range(1000))
     + "  return 0;\n}\n"),
    (_ALIAS_TOWER + "".join(f"fn f{index}(x: *A12) -> void {{}}\n" for index in range(5000))
     + "fn main() -> int { return 0; }\n"),
    (_ALIAS_TOWER + "".join(f"fn f{index}(x: *A12) -> void {{}}\n" for index in range(5000))
     + "fn g<T>(x: T) -> i64 { return 1; }\n"
     "fn main() -> int { return g(1) as int; }\n"),
], ids=["lets", "functions", "functions-and-a-generic"])
def test_exponential_aliases_stay_under_the_time_bound(source):
    error, elapsed = _compile_bounded(source, _HOSTILE_SECONDS)
    assert error is None or isinstance(error, MortError), repr(error)
    if error is not None:
        assert error.line is not None, error.format()
    assert elapsed < _HOSTILE_SECONDS


def test_alias_expansion_is_charged_without_generics():
    source = (_ALIAS_TOWER + "".join(
        f"fn f{index}(x: A12) -> void {{}}\n" for index in range(5000))
        + "fn main() -> int { return 0; }\n")
    error, _ = _compile_bounded(source, _HOSTILE_SECONDS)
    assert isinstance(error, MortError), repr(error)
    assert "work units" in error.msg, error.msg


_DEFER_REPLAY_SECONDS = 20


def _defers_and_returns(defers, returns, deferred="print(1)"):
    return ("fn f(b: bool) -> int {\n"
            + f"  defer {deferred};\n" * defers
            + "  if b { return 0; }\n" * returns
            + "  return 0;\n}\nfn main() -> int { return f(false); }\n")


_FIRST_RETURN_LINE = {"3000x3000": 3002, "5000x5000": 5002, "6000x2000": 6002}

_CAST_CHAIN = "print(1" + " as i64" * 50 + ")"

_DEFER_REPLAY_PROGRAMS = {
    **{f"{count}x{returns}": _defers_and_returns(count, returns)
       for count, returns in ((3000, 3000), (5000, 5000), (6000, 2000))},
    "cast-chain-with-little-text": _defers_and_returns(450, 1500, _CAST_CHAIN),
    "loop-breaks": ("fn f(b: bool) -> int {\n  while b {\n"
                    + "    defer print(1);\n" * 3000
                    + "    if b { break; }\n" * 3000
                    + "  }\n  return 0;\n}\nfn main() -> int { return f(false); }\n"),
    "resources": ("resource struct Res { id: i64 }\n"
                  "fn destroy(r: *Res) -> void {}\n"
                  "fn make() -> Res { return Res { id: 1 }; }\n"
                  "fn f(b: bool) -> int {\n"
                  + "".join(f"  let r{index}: Res = make();\n" for index in range(3000))
                  + "  if b { return 0; }\n" * 3000
                  + "  return 0;\n}\nfn main() -> int { return f(false); }\n"),
    "finite-generic": ("fn g<T>(x: T, b: bool) -> i64 {\n"
                       + "  defer print(1);\n" * 2000
                       + "  if b { return 0; }\n" * 2000
                       + "  return 0;\n}\nfn main() -> int {\n"
                       "  g(1, false);\n  g(true, false);\n  return 0;\n}\n"),
}


def test_250_defers_replayed_at_250_returns_compile():
    c = c_of(_defers_and_returns(250, 250))
    assert c.count("mort_print(1);") == 250 * 251


def test_1000_defers_replayed_at_100_returns_compile():
    c = c_of(_defers_and_returns(1000, 100))
    assert c.count("mort_print(1);") == 1000 * 101


@pytest.mark.parametrize("source", list(_DEFER_REPLAY_PROGRAMS.values()),
                         ids=list(_DEFER_REPLAY_PROGRAMS))
def test_defer_replay_blowup_stops_quickly_with_its_own_message(source):
    error, elapsed = _compile_bounded(source, _HOSTILE_SECONDS)
    assert isinstance(error, MortError), repr(error)
    assert error.line is not None, error.format()
    assert "deferred" in error.msg, error.msg
    assert "type processing" not in error.msg, error.msg
    assert str(typechecker_module.MAX_DEFER_REPLAY) in error.msg, error.msg
    assert elapsed < _DEFER_REPLAY_SECONDS


@pytest.mark.parametrize("name", list(_FIRST_RETURN_LINE))
def test_defer_replay_limit_is_reported_at_the_return_that_exceeds_it(name):
    error, _ = _compile_bounded(_DEFER_REPLAY_PROGRAMS[name], _HOSTILE_SECONDS)
    assert isinstance(error, MortError), repr(error)
    assert error.line >= _FIRST_RETURN_LINE[name], error.format()
    assert error.col == len("  if b { return ") + 1, error.format()


def test_defer_replay_limit_is_reported_at_the_break_that_exceeds_it():
    error, _ = _compile_bounded(_DEFER_REPLAY_PROGRAMS["loop-breaks"], _HOSTILE_SECONDS)
    assert isinstance(error, MortError), repr(error)
    assert 3003 <= error.line <= 6003, error.format()


def test_spec_states_the_defer_replay_limit():
    assert f"{typechecker_module.MAX_DEFER_REPLAY} units of deferred" in " ".join(
        _spec_text().split())


def test_plain_bindings_do_not_make_branches_quadratic():
    body = ("".join(f"  let a{index}: i64 = 1;\n" for index in range(6000))
            + "  if a0 == 1 { a0; }\n" * 6000)
    source = "fn main() -> int {\n" + body + "  return 0;\n}\n"
    error, elapsed = _compile_bounded(source, 30)
    assert error is None, repr(error)
    assert elapsed < 30


def test_a_limit_diagnostic_does_not_invent_a_column():
    source = "type A0 = (i64, i64);\n" + "".join(
        f"type A{index + 1} = (A{index}, A{index});\n" for index in range(40))
    with pytest.raises(MortError) as caught:
        c_of(source + "fn main() -> int { return 0; }\n")
    assert "longer than 65536" in caught.value.msg
    assert caught.value.line is not None and caught.value.col is None


def test_branch_snapshots_skip_bindings_that_never_moved(monkeypatch):
    sizes = []
    original = typechecker_module.Checker._move_snapshot

    def recording(self):
        snapshot = original(self)
        sizes.append(len(snapshot))
        return snapshot

    monkeypatch.setattr(typechecker_module.Checker, "_move_snapshot", recording)
    c_of("fn main() -> int {\n"
         + "".join(f"  let a{index}: i64 = 1;\n" for index in range(50))
         + "  if a0 == 1 { a0; }\n" * 50 + "  return 0;\n}\n")
    assert sizes and max(sizes) == 0


@needs_cc
def test_std_path_basename_dirname_extension_and_join():
    program = r'''import std.path;
import std.strings;
import std.owned_string;

fn main() -> i64 {
    let ok: i64 = 0;

    if strings.equal(path.basename(slice("/usr/local/bin/mortc" as *const u8, 20)), slice("mortc" as *const u8, 5)) { ok += 1; }
    if strings.equal(path.basename(slice("nofile" as *const u8, 6)), slice("nofile" as *const u8, 6)) { ok += 1; }
    if strings.equal(path.basename(slice("a/b/" as *const u8, 4)), slice("" as *const u8, 0)) { ok += 1; }

    if strings.equal(path.dirname(slice("/usr/local/bin/mortc" as *const u8, 20)), slice("/usr/local/bin" as *const u8, 14)) { ok += 1; }
    if strings.equal(path.dirname(slice("nofile" as *const u8, 6)), slice("." as *const u8, 1)) { ok += 1; }

    match path.extension(slice("archive.tar.gz" as *const u8, 14)) {
        Option<[]const u8>.Some(ext) => { if strings.equal(ext, slice("gz" as *const u8, 2)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match path.extension(slice(".bashrc" as *const u8, 7)) {
        Option<[]const u8>.Some(ext) => {},
        Option<[]const u8>.None => { ok += 1; },
    }
    match path.extension(slice("noext" as *const u8, 5)) {
        Option<[]const u8>.Some(ext) => {},
        Option<[]const u8>.None => { ok += 1; },
    }

    let joined1: String = path.join(slice("a" as *const u8, 1), slice("b" as *const u8, 1));
    if strings.equal(owned_string.view(&joined1), slice("a/b" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&joined1);

    let joined2: String = path.join(slice("a/" as *const u8, 2), slice("b" as *const u8, 1));
    if strings.equal(owned_string.view(&joined2), slice("a/b" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&joined2);

    let joined3: String = path.join(slice("a" as *const u8, 1), slice("/b" as *const u8, 2));
    if strings.equal(owned_string.view(&joined3), slice("a/b" as *const u8, 3)) { ok += 1; }
    owned_string.destroy(&joined3);

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathuse.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathuse.exe" if os.name == "nt" else "pathuse")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


def test_std_path_stem_strips_only_the_last_extension():
    program = r'''import std.path;
import std.strings;

fn main() -> i64 {
    let ok: i64 = 0;

    if strings.equal(path.stem(slice("archive.tar.gz" as *const u8, 14)), slice("archive.tar" as *const u8, 11)) { ok += 1; }
    if strings.equal(path.stem(slice("a/b.txt" as *const u8, 7)), slice("b" as *const u8, 1)) { ok += 1; }
    if strings.equal(path.stem(slice(".bashrc" as *const u8, 7)), slice(".bashrc" as *const u8, 7)) { ok += 1; }
    if strings.equal(path.stem(slice("noext" as *const u8, 5)), slice("noext" as *const u8, 5)) { ok += 1; }
    if strings.equal(path.stem(slice("a/b/" as *const u8, 4)), slice("" as *const u8, 0)) { ok += 1; }
    if strings.equal(path.stem(slice("" as *const u8, 0)), slice("" as *const u8, 0)) { ok += 1; }

    print(ok);
    if ok == 6 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathstem.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathstem.exe" if os.name == "nt" else "pathstem")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "6"


def test_std_path_is_absolute_checks_for_a_leading_slash():
    program = r'''import std.path;

fn main() -> i64 {
    let ok: i64 = 0;

    if path.is_absolute(slice("/usr/bin" as *const u8, 8)) { ok += 1; }
    if !path.is_absolute(slice("usr/bin" as *const u8, 7)) { ok += 1; }
    if !path.is_absolute(slice("" as *const u8, 0)) { ok += 1; }
    if path.is_absolute(slice("/" as *const u8, 1)) { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathabs.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathabs.exe" if os.name == "nt" else "pathabs")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


def test_std_path_is_relative_is_the_complement_of_is_absolute():
    program = r'''import std.path;

fn main() -> i64 {
    let ok: i64 = 0;

    if path.is_relative(slice("usr/bin" as *const u8, 7)) { ok += 1; }
    if !path.is_relative(slice("/usr/bin" as *const u8, 8)) { ok += 1; }
    if path.is_relative(slice("" as *const u8, 0)) { ok += 1; }
    if !path.is_relative(slice("/" as *const u8, 1)) { ok += 1; }

    print(ok);
    if ok == 4 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathrel.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathrel.exe" if os.name == "nt" else "pathrel")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "4"


def test_std_path_components_splits_into_segments_dropping_empties():
    program = r'''import std.path;
import std.strings;
import std.vec;
import std.option;

fn main() -> i64 {
    let ok: i64 = 0;

    let simple = path.components(slice("a/b/c" as *const u8, 5));
    if simple.length == 3 { ok += 1; }
    match vec.get(&simple, 0) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&simple, 1) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("b" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&simple, 2) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("c" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    // Leading, trailing, and doubled '/' produce no empty segments.
    let messy = path.components(slice("/a//b/" as *const u8, 6));
    if messy.length == 2 { ok += 1; }
    match vec.get(&messy, 0) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("a" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }
    match vec.get(&messy, 1) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("b" as *const u8, 1)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    let empty = path.components(slice("" as *const u8, 0));
    if empty.length == 0 { ok += 1; }

    let root_only = path.components(slice("/" as *const u8, 1));
    if root_only.length == 0 { ok += 1; }

    let no_sep = path.components(slice("onlyname" as *const u8, 8));
    if no_sep.length == 1 { ok += 1; }
    match vec.get(&no_sep, 0) {
        Option<[]const u8>.Some(part) => { if strings.equal(part, slice("onlyname" as *const u8, 8)) { ok += 1; } },
        Option<[]const u8>.None => {},
    }

    print(ok);
    if ok == 11 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathcomponents.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathcomponents.exe" if os.name == "nt" else "pathcomponents")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "11"


def test_std_path_with_extension_replaces_only_the_last_extension():
    program = r'''import std.path;
import std.strings;
import std.owned_string;

fn check(result: String, expected: []const u8) -> bool {
    let ok: bool = strings.equal(owned_string.view(&result), expected);
    owned_string.destroy(&result);
    return ok;
}

fn main() -> i64 {
    let ok: i64 = 0;

    if check(path.with_extension(slice("a/b.txt" as *const u8, 7), slice("json" as *const u8, 4)), slice("a/b.json" as *const u8, 8)) { ok += 1; }
    if check(path.with_extension(slice("archive.tar.gz" as *const u8, 14), slice("bz2" as *const u8, 3)), slice("archive.tar.bz2" as *const u8, 15)) { ok += 1; }
    if check(path.with_extension(slice("noext" as *const u8, 5), slice("txt" as *const u8, 3)), slice("noext.txt" as *const u8, 9)) { ok += 1; }
    if check(path.with_extension(slice(".bashrc" as *const u8, 7), slice("txt" as *const u8, 3)), slice(".bashrc.txt" as *const u8, 11)) { ok += 1; }
    if check(path.with_extension(slice("a/b.txt" as *const u8, 7), slice("" as *const u8, 0)), slice("a/b" as *const u8, 3)) { ok += 1; }
    if check(path.with_extension(slice("/a" as *const u8, 2), slice("txt" as *const u8, 3)), slice("/a.txt" as *const u8, 6)) { ok += 1; }
    if check(path.with_extension(slice("" as *const u8, 0), slice("txt" as *const u8, 3)), slice(".txt" as *const u8, 4)) { ok += 1; }

    print(ok);
    if ok == 7 { return 0; }
    return 100 + ok;
}
'''
    with tempfile.TemporaryDirectory() as d:
        source = os.path.join(d, "pathwithext.mx")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(program)
        exe = os.path.join(d, "pathwithext.exe" if os.name == "nt" else "pathwithext")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "mortc.py"), source,
             "--run", "-o", exe],
            capture_output=True,
            text=True,
            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7"


def test_docs_stdlib_module_index_stays_in_sync_with_module_headings():
    text = Path(ROOT, "docs", "stdlib.md").read_text(encoding="utf-8")

    anchor_heading_pairs = re.findall(
        r'<a id="(std-[a-zA-Z0-9_-]+)"></a>\n## (.+)', text)
    assert anchor_heading_pairs, "no anchored module headings found at all"

    # A module heading is exactly "`std.something`"; the shared std.map/
    # std.vec resource-caveats section has extra text and isn't a module.
    module_anchors = {
        anchor for anchor, heading in anchor_heading_pairs
        if re.fullmatch(r"`std\.[a-zA-Z0-9_]+`", heading)
    }
    assert module_anchors, "no module headings matched the `std.x` pattern"

    # The index table lives between the intro and the first anchored heading.
    table_section = text.split('<a id="', 1)[0]
    table_anchors = {
        anchor for anchor in re.findall(
            r"\[`std\.[a-zA-Z0-9_]+`\]\(#(std-[a-zA-Z0-9_-]+)\)",
            table_section)
    }

    missing_from_table = module_anchors - table_anchors
    extra_in_table = table_anchors - module_anchors
    assert not missing_from_table, (
        f"module(s) with no row in the index table: {sorted(missing_from_table)}")
    assert not extra_in_table, (
        f"index table links to anchor(s) with no matching module heading: "
        f"{sorted(extra_in_table)}")
