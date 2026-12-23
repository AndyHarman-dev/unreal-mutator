# mutator

Mutation testing for Clojure, Java, Go, TypeScript, Rust, Python, and Swift. One run detects the language of each source file, applies that language's mutation rules, and writes the snapshot [uml-viewer](https://github.com/unclebob/uml-viewer) already reads.

Clojure follows [clj-mutate](https://github.com/unclebob/clj-mutate). Go follows [mutate4go](https://github.com/unclebob/mutate4go). Java follows [mutate4java](https://github.com/unclebob/mutate4java). TypeScript, Rust, and Python use the same decisions as Java, spelled in that language. Function names and namespaces come from [crapper](https://github.com/unclebob/crapper), which is what uml-viewer joins to `.metrics/crap.edn`.

A mutant is killed when the tests fail or time out. It survives when the tests still pass. A worker that cannot run the tests on the unmutated source is not a kill. That run stops the way a failed baseline does, and the snapshot is left as it was. A site on a line the coverage report does not hit is uncovered and is not run. The score uml-viewer paints is killed / (killed + survived).

## Run

```bash
./mutator
```

The first run creates `.venv` and installs the tool. crapper has to be checked out next to this directory (`../crapper`), because that is where the namespace and function names come from. From a project root the tool walks the tree and writes `.metrics/mutate/<namespace>.edn`.

Directories such as `vendor`, `node_modules`, `target`, `build`, `.build`, `.swiftpm`, `DerivedData`, and `testdata` are skipped at any depth. A test directory (`test`, `tests`, `spec`, `specs`, or `__tests__`) is skipped when it is the first component of the path, and so is `src/test` and `src/tests`. A deeper directory with one of those names, such as `src/pkg/test`, is mutated. Files whose names mark them as tests, such as `test_foo.py`, `foo_test.go`, or `foo.test.ts`, are also skipped. Swift also skips a directory whose name ends with `Tests` (`Tests`, `AppTests`) at any depth, and a file named `*Tests.swift`.

The first run of a tree executes every covered mutant. Start with the file you are working on.

```bash
./mutator src/demo/core.clj          # one file, or a directory
./mutator --scan src/demo           # list sites, do not run tests
./mutator --changed                 # additions and edits (Git or Perforce; exit 4 if none)
./mutator --mutate-all              # rerun killed mutants too
./mutator --no-coverage             # do not skip uncovered lines
./mutator --use-existing-coverage   # read reports already on disk
./mutator --test-command "pytest -q tests/test_demo.py"
./mutator --max-workers 3 src/demo/core.clj
```

Once a snapshot exists, the next run is differential. It reruns survivors and every site in a function whose text changed. Killed mutants in an unchanged function stay killed. `--since-last-run` is that same selection. `--mutate-all` ignores it.

Exit `0` when every executed mutant was killed. Exit `2` when the baseline tests fail, or the unmutated worker cannot run them. Exit `3` when a mutant survives. A failed baseline does not rewrite the snapshot.

## Workers

Mutants of one file run at the same time. The default is one worker per core. `--max-workers` sets the cap. The run uses the smaller of that cap, the number of cores, and the number of selected sites. Files are still taken one at a time.

Each worker is a directory under `target/mutation-workers`. The file being mutated is a private copy. A module that reaches that file through a relative import is copied too, so Node resolves the import to the private copy. The rest of the tree is linked. An Xcode project, workspace, or asset catalog is copied: xcodebuild realpaths a project symlink, and actool will not follow a symlinked catalog. The original files stay as they are. The overlay is removed when that file's mutants finish.

The baseline still runs once, in the real tree, before any worker starts. One worker then runs that same command on the unmutated copy. If that fails, the failure is not a kill. The mutant command runs inside the worker, in the same directory it would have used in the real tree, so a relative path such as `src` or `./pkg` refers to the overlay. A copy left under `target/mutator-backup/` by an interrupted older run is restored before a non-scan run.

## Snapshot

uml-viewer loads every `*.edn` file under `.metrics/mutate`. Each file is one namespace. A Java file with an inner class, or a Go file with a function and a method, therefore writes more than one file. Two Go files in the same package share one snapshot, and rerunning one of them keeps the other's forms.

```clojure
{:version 1
 :source "src/demo/board.py"
 :namespace "demo.board.Board"
 :outcomes {"[\"src/demo/board.py\",\"demo.board.Board\",\"defn/place\",10,11,\">\",\">=\"]" :survived}
 :forms [{:id "defn/place"
          :kind "defn"
          :file "src/demo/board.py"
          :line 2
          :end-line 4
          :hash "…"
          :killed 1
          :survived 1
          :uncovered 0
          :sites 2}
         {:id "defn-/_hide"
          :kind "defn-"
          :killed 0
          :survived 0
          :uncovered 1
          :sites 1}]}
```

`:namespace` is the class key crapper uses. The form id is what the viewer splits:

| Form id | Operation | Private |
| --- | --- | --- |
| `defn/place` | `place` | no |
| `defn-/hide` | `hide` | yes |

`:sites` is every mutation in the function, including uncovered ones. The viewer prints `---no mutation sites---` when that count is zero.

| Language | `:namespace` | `:name` |
| --- | --- | --- |
| Clojure | the `ns` | the `defn` / `defn-` name |
| Java | `package.Class`, or `package.Outer.Inner` | the method name |
| Go | the package import path, or `import/path.Receiver` | the function or method name |
| TypeScript | the dotted module path, or `module.Class` | the function or method name |
| Rust | `crate::module`, or `crate::module::Type` | the function or method name |
| Python | the dotted module path, or `module.Class` | the function or method name |
| Swift | the module, or `Module.Type` | the function, method, initializer, or stored closure |

`defn-` is Clojure's private form. Elsewhere a private method, an unexported Go function, a Python name that starts with `_`, a Rust function that is not `pub`, a TypeScript `private` / `#` name, or a Swift `private` / `fileprivate` declaration uses `defn-/`. A closure that crapper does not report as its own entry, including a closure stored in a local `let`, is attributed to the enclosing function.

## What each language mutates

Tokens inside strings, comments, and quoted Clojure forms are left alone. A replacement that does not compile fails the test run and counts as killed.

| Language | Mutations |
| --- | --- |
| Clojure | clj-mutate's head symbols: `+`/`-`, `*` to `/`, `inc`/`dec`, comparisons, `=`/`not=`, `if`/`if-not`, `when`/`when-not`, `and`/`or`, and the seq, predicate, and coercion pairs. `true`/`false` and `0`/`1` anywhere. |
| Java | `true`/`false`, `==`/`!=`, `<`/`<=`, `>`/`>=`, `+`/`-`, `*`/`/`, `&&`/`||`, delete `!` and unary `-`, `0`/`1`. Constructors are not entries, matching crapper. |
| Go | mutate4go: `+`/`-`, `*` to `/` only, comparisons, `==`/`!=`, `true`/`false`, `&&`/`||`, `0`/`1`. |
| TypeScript | the Java set, plus `===`/`!==`, `??` to `||`, and `?.` to `.`. A call or index drops `?.` (`a?.()` becomes `a()`). `.js`, `.jsx`, `.mjs`, and `.cjs` use these rules. |
| Rust | the Java set (`&&`/`||`, `!`, unary `-`). |
| Python | the Java set, spelled `and`/`or`, `not`, and `True`/`False`. |
| Swift | the Java set, plus `===`/`!==` and `??` to `||`. A boolean condition of `if`, `guard`, `while`, or `repeat-while` is wrapped in `!()`. Comma-separated conditions are each negated. A `let` or `var` binding is not. Logical `!` and unary `-` are deleted. Force-unwrap `!` is left alone. Statements and `return`s are not deleted; the other languages do not delete them either. |

Swift does not mutate `?.`. The `?` on an optional type is not an operator. `if case` is not split by the grammar crapper uses, so that statement contributes no sites.

## Tests and coverage

The baseline command has to pass before any mutant runs. A mutant's timeout is ten times that baseline, and at least two seconds. `--timeout-factor` changes the multiple. `--test-command` replaces the default. Defaults:

| Language | Command | Where |
| --- | --- | --- |
| Clojure | `clj -M:spec --tag ~no-mutate` when Speclj is on the classpath, otherwise `clj -M:test` or `bb spec` | nearest `deps.edn` or `bb.edn` |
| Java | `mvn -q test -DexcludeTags=no-mutate` | nearest `pom.xml` |
| Go | `go test -count=1` of the file's package | nearest `go.mod` |
| TypeScript | `npm test` | nearest `package.json` |
| Rust | `cargo test` | nearest `Cargo.toml` |
| Python | the project's `.venv` or `venv` Python running `pytest`, or `unittest discover` | nearest project file |
| Swift | `swift test` when a `Package.swift` contains the file. Otherwise `xcodebuild test` for the nearest `.xcworkspace` or `.xcodeproj` | the package directory, or the directory that holds the Xcode project |

`--xcode-scheme` sets the Xcode scheme. Without it, the run uses the first shared scheme, or the project name when the project has no shared scheme. `--xcode-destination` is the `xcodebuild -destination` value, passed as one argument. An iOS run needs it, for example `platform=iOS Simulator,name=iPhone 16`. iOS and Xcode tests run only on a Mac with Xcode. A file inside a SwiftPM package is tested with `swift test` even when an Xcode project is also in the tree.

```bash
./mutator --xcode-scheme App --xcode-destination 'platform=iOS Simulator,name=iPhone 16'
```

Coverage is generated with crapper's commands unless `--use-existing-coverage` or `--no-coverage` is set. A file missing from the report is treated as uncovered, and the run says so. Swift coverage is the JSON crapper writes under `target/coverage/swift/`: llvm-cov export after `swift test --enable-code-coverage`, or `xcrun xccov view --report --json` after `xcodebuild test -enableCodeCoverage YES`. A hit region marks every line from its start through its end. A nested region with count zero leaves those lines uncovered, and a line in no region is uncovered. An xccov summary has no regions, so the function's line is covered when that function has covered lines.

## Unreal C++ (preview)

Use a **writable, disposable project workspace** with the `.uproject` at its root. Close other editors and do not edit the workspace during a run. The preview supports an installed Win64 x64 shared Development Editor target, one implementation file, and at most 16 selected sites. It rejects linked input/output paths and additional project or plugin directories; it is not a sandbox for project build scripts or tests. It does not open files in Perforce or change read-only permissions. `--scan` remains read-only and can inventory headers as well.

```bash
./mutator --root 'C:/path/to/project-copy' --scan --no-coverage -s Source
./mutator --root 'C:/path/to/project-copy' --unreal-target SampleEditor \
  --test-filter Sample.Inventory --lines 42,46 Source/Sample/Inventory.cpp
```

Use an explicit editor target present as `Source/<Name>.Target.cs`. A project can map a file or glob to a single automation filter in `.ubmode/unreal.toml`:

```toml
[tests.map]
"Source/**/InventoryRules.cpp" = "Project.Inventory.Rules"
```

`--test-filter` overrides the mapping, which overrides `[tests] default_filter`. Without any of them, the run stops. Patterns are case-sensitive paths relative to the nearest config's root; exact paths beat globs and conflicting globs stop the run. Use crapper and mutator versions with the shared mapping resolver. Mutator uses the same resolved filter for coverage, the original baseline and every trial.

Unreal coverage uses crapper and requires a fresh measurement on an up-to-date baseline build; `--no-coverage` tries all sites in the selected lines or file, but still needs a test filter. The preview does not accept existing coverage or custom commands and does not carry forward previous verdicts. `[tests] nullrhi` and `timeout_seconds` apply; `--timeout-factor` does not.

- **Execution:** build and test the original C++ and module rules first. The only temporary change for that baseline is enabling the reporter plugin. Each mutant is applied to source, rebuilt and tested in a fresh editor process. The runner must finish with the same test inventory, the selected receipt's module DLL loaded, a terminal report and exit code 0. Use deterministic tests that do not depend on state left on disk or in external services. `--no-schemata` is accepted for compatibility; same-process schema batching is experimental and cannot produce a CLI score.
- **Scoring:** a completed test failure kills a mutant. MSVC compilation rejections appear as `EXCLUDED`, outside both outcome counts. A failed baseline, incorrect build, missing tests, crash, timeout, or unfinished trial stops the run without writing a snapshot. Empty selections or all-excluded runs also produce no snapshot.
- **Restore:** the tool restores the source and `.uproject`, checks original input bytes and rebuilds the clean editor before writing a snapshot. The plugin copy, logs, test reports and recovery copies stay in `target/ubmut-*`. If `target/ubmut-pending.json` remains, stop using that workspace. Inspect the reported conflict and `journal.json` in each unverified `stage-N/`, latest first. That stage holds the planned originals; `displaced-on-stage/` and `displaced-on-restore/` hold files actually moved aside and can contain newer saves, even if a stage recorded a restore before a late save. Compare them with the current files (a path can be missing if interrupted between moves). Recover any intervening edits before restoring and rebuilding. Remove the marker only after verifying the original files and a successful clean build.

The scanner uses crapper's offset-preserving macro rewrite, but does not select a synthetic preprocessor branch for mutation. Declaration conditions are not negated. Template arguments, `case` values and compile-time contexts remain excluded. C++ execution requires `--unreal-target`; it does not fall back to another language's runner.

### Timing a physical mutation run

The Unreal execution CLI prints wall time and saves `target/ubmut-*/timings.json`, next to its build and editor logs. It records coverage, baseline build and editor time, each mutant build and editor run, and the final clean rebuild. `other_seconds` includes preflight, lock wait, staging/restoration outside the build, and snapshot work. There is no coverage phase when `--no-coverage` is supplied. The coverage phase may include a fresh startup measurement or reuse a cached one.

Use `phase_seconds.mutant_build` to estimate how much work a shared schema build might replace. Compare runs with the same target, filter, site selection, and warm/cold build conditions. Reusing an instrumented binary would not itself remove editor boots, coverage, or the clean rebuild; it would also add its own instrumentation build and baseline checks.

Step status describes whether the phase completed, not a mutation verdict: an assertion that kills a mutant can come from a completed editor step. If a normal error or interrupt reaches cleanup after a run directory was created, the report records the elapsed work so far. The report is diagnostic only; it neither publishes scores nor clears a recovery marker. A forced process stop can prevent the timing report from being written.

### Reproduce the Unreal validation

From the repository on Windows Git Bash with UE 5.8 and the Win64 build toolchain, choose a **new** scratch directory for each run:

```bash
PYTHONPATH=src .venv/Scripts/python.exe tests/fixtures/unreal_schema_probe.py \
  'C:/path/to/UE_5.8' 'C:/path/to/probe-isolated' --cli naive
PYTHONPATH=src .venv/Scripts/python.exe tests/fixtures/unreal_schema_probe.py \
  'C:/path/to/UE_5.8' 'C:/path/to/probe-failed-baseline' --cli baseline-failure
```

The first probe kills a boundary mutant whose result is cached in a local static, leaves an unexercised mutant alive, and excludes a variant rejected by MSVC. The second runs a failing baseline and verifies that no mutant was scored. Both check original file bytes, marker removal and the expected snapshot behavior. They are not part of the default suite. `tests/test_cpp_schema.py` exercises the separate schema experiment with MSVC (`cl`) or `c++` on `PATH`; those tests are not sufficient to make it a scoring mode.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```
