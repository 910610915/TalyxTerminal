# Static checks and targeted fast check

Run from the repository root (TypeScript resolution uses `web/node_modules`):

```powershell
& .\.venv\Scripts\python.exe -B scripts/checks/fast_check.py
& .\.venv\Scripts\python.exe -B scripts/checks/check_boundaries.py --strict
& .\.venv\Scripts\python.exe -B scripts/checks/check_antipatterns.py --strict
& .\.venv\Scripts\python.exe -B scripts/checks/check_ratchet.py --strict
& .\.venv\Scripts\python.exe -B scripts/checks/check_public_tests.py --strict
```

- `fast_check.py`: maps changed files (via `git diff`, `--base <ref>`, or explicit paths) to affected pure unit tests (skipping `@pytest.mark.slow` and `timing`), matching Vitest specs, `ruff`, contract checks, and static checks, printing only failures. Pass `--include-slow` to include process-spawning tests.
- `check_boundaries.py`: verifies import direction in Python and TypeScript across four ownership layers: shared vocabulary (`contracts`, `vocabulary`), the platform, modules, and the window's assembly layer (`web/src/shell`, `main.tsx`). Modules may import only another module's public parts and must declare that dependency in their manifest. The SDK does not import the host, the kernel or `web/src`. Required dependencies must not form a cycle. Any violation fails the check. `tests/governance/test_boundaries.py` runs the same check under pytest. Third-party `node_modules` are excluded on both sides.
- `check_antipatterns.py`: uses Python `ast` and the TypeScript compiler AST to catch two high-regression anti-patterns in production code: (1) swallowing broad exceptions with empty bodies (`except Exception: pass`, `except BaseException: pass`, or bare `except: pass`) in Python; and (2) Zustand `useStore` selectors in TypeScript that return freshly allocated arrays/objects or `.map`/`.filter`/`.flatMap`/`.slice`/`.concat` results without wrapping in `useShallow` / `shallow` (which triggers React `#185` infinite re-render loops). `tests/governance/test_antipatterns.py` runs the same check under pytest.
- `check_ratchet.py`: incremental safety and typing ratchet backed by `ratchet_baseline.json` (can be tightened monotonically via `--tighten-baseline`). Enforces zero new broad exception swallowing in Python, zero empty `catch` blocks / `as any` casts in TypeScript, zero `.unwrap()` / `panic!()` in Rust production code, and basic pyright type-safety checks across touched Python modules.
- `check_public_tests.py`: verifies tests under `tests/` remain self-contained and do not reference unavailable internal tooling or restricted recordings. `tests/governance/test_public_tests.py` runs the same check under pytest.

See [docs/architecture.md](../../docs/architecture.md) for the boundaries this enforces and [docs/development.md](../../docs/development.md) for the full set of checks.
