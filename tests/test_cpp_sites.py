"""C++ mutation sites join the functions crapper reports."""

from pathlib import Path

from mutator.cli import parse_args, select_files
from mutator.functions import is_private, sites_in_file
from mutator.sites import cpp_sites


def _module(tmp_path: Path, relative: str, source: str) -> Path:
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    game = tmp_path / "Source" / "Game"
    game.mkdir(parents=True, exist_ok=True)
    (game / "Game.Build.cs").write_text("", encoding="utf-8")
    path = game / relative
    path.write_text(source, encoding="utf-8")
    return path


SOURCE = """\
int Total(int Count)
{
    if (Count == 1) { return 2; }
    else if (Count != 2) { return 3; }
    while (Count > 0) { Count = Count - 1; }
    do { Count--; } while (Count < 5);
    for (int I = 0; I < Count; ++I) { Count = I + 1; }
    for (const auto& Item : Items) { Sum += Item > 0 ? Item : 0; }
    const bool bFlag = Count > 1 && Ready;
    bool bOther = true || false;
    int N = -Count;
    int M = !N;
    if (!Ready) { return N ? 1 : 0; }
    return M + 2;
}
"""


def _sites(tmp_path: Path, source: str = SOURCE):
    path = _module(tmp_path, "Demo.cpp", source)
    return sites_in_file(source, path, tmp_path, "Source/Game/Demo.cpp")


def _pairs(sites):
    return {(site.original, site.mutant) for site in sites}


def test_cpp_operators_match_the_other_languages_and_negate_conditions(tmp_path):
    sites = _sites(tmp_path)
    pairs = _pairs(sites)
    assert ("==", "!=") in pairs
    assert ("!=", "==") in pairs
    assert (">", ">=") in pairs
    assert ("<", "<=") in pairs
    assert ("+", "-") in pairs
    assert ("-", "+") in pairs
    assert ("&&", "||") in pairs
    assert ("||", "&&") in pairs
    assert ("true", "false") in pairs
    assert ("false", "true") in pairs
    assert ("-", "") in pairs  # unary minus deleted
    assert ("!", "") in pairs  # logical not deleted
    negated = {site.original for site in sites if site.mutant == f"!({site.original})"}
    assert negated == {
        "Count == 1",
        "Count != 2",
        "Count > 0",
        "(Count < 5)",  # do-while: the condition is its parenthesized form
        "I < Count",
        "!Ready",
    }
    # The do-while condition is negated as its parenthesized form, both real.
    assert ("(Count < 5)", "!((Count < 5))") in pairs
    # all sites belong to Total
    assert {site.name for site in sites} == {"Total"}
    assert {site.namespace for site in sites} == {"Game"}


EXCLUDED = """\
int Work(int Count, int Boost = 1 + 2)
{
    static_assert(Count > 0, "positive");
    constexpr int K = 1 + 2;
    consteval int J(int X) { return X + 1; }
    enum class EKind { A = 1, B = 2 };
    int Values[1 + 1] = {};
    check(Count > 0);
    checkf(Count > 0, TEXT("bad"));
    ensureMsgf(Count < 5, TEXT("bad"));
    verify(Count != 0);
    UE_LOG(LogTemp, Warning, TEXT("x %d"), (int)(Count > 0));
    UE_CLOG(Count > 0.5f, LogTemp, Warning, TEXT("y"));
    SCOPE_CYCLE_COUNTER(STAT_X);
    TRACE_CPUPROFILER_EVENT_SCOPE(Work);
    switch (Count) { case 1: return 2; default: break; }
    TArray<int, 1 + 1> Rows;
    return 0;
}
"""


def test_excluded_contexts_produce_no_sites(tmp_path):
    sites = _sites(tmp_path, EXCLUDED)
    assert sites == []


def test_sites_inside_rewritten_macro_arguments_are_dropped(tmp_path):
    """A span inside an erased macro's call is not a compiled expression."""

    source = 'void Tick(float Dt)\n{\n    UE_LOG(LogTemp, Warning, TEXT("x %d"), (int)(Dt > 0));\n    if (Dt > 0.f) { Sum = 1; }\n}\n'
    path = _module(tmp_path, "Tick.cpp", source)
    sites = sites_in_file(source, path, tmp_path, "Source/Game/Tick.cpp")
    # only the if's sites survive; the UE_LOG argument's `Dt > 0` does not
    assert _pairs(sites) == {("Dt > 0.f", "!(Dt > 0.f)"), (">", ">=")}


PRIVATE = """\
class FMachine
{
public:
    int Public(int X) { return X + 1; }

private:
    int Hidden(int X) { return X > 0 ? 1 : 0; }
    bool Secret() const { return true; }
};
"""


def test_private_functions_get_the_private_form_id(tmp_path):
    source = PRIVATE
    path = _module(tmp_path, "Machine.cpp", source)
    sites = sites_in_file(source, path, tmp_path, "Source/Game/Machine.cpp")
    public = [site for site in sites if site.name == "Public"]
    hidden = [site for site in sites if site.name == "Hidden"]
    secret = [site for site in sites if site.name == "Secret"]
    assert {site.form_id for site in public} == {"defn/Public"}
    assert {site.form_id for site in hidden} == {"defn-/Hidden"}
    assert {site.form_id for site in secret} == {"defn-/Secret"}
    assert {site.namespace for site in public + hidden + secret} == {"Game.FMachine"}


def test_a_cpp_test_path_and_generated_files_are_not_selected(tmp_path):
    _module(tmp_path, "Demo.cpp", SOURCE)
    _module(tmp_path, "Demo.spec.cpp", SOURCE)
    (tmp_path / "Source" / "Game" / "Test").mkdir(exist_ok=True)
    (tmp_path / "Source" / "Game" / "Test" / "Helpers.cpp").write_text(SOURCE, encoding="utf-8")
    (tmp_path / "Source" / "Game" / "Demo.gen.cpp").write_text(SOURCE, encoding="utf-8")
    (tmp_path / "Intermediate" / "Build" / "Demo.cpp").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "Intermediate" / "Build" / "Demo.cpp").write_text(SOURCE, encoding="utf-8")
    options = parse_args(["--root", str(tmp_path)])
    files = select_files(options)
    assert [path.name for path in files] == ["Demo.cpp"]


def test_a_cpp_run_without_a_test_command_is_a_clear_skip(tmp_path, capsys):
    from mutator.cli import run

    path = _module(tmp_path, "Demo.cpp", SOURCE)
    code = run(["--no-coverage", "--mutate-all", "--root", str(tmp_path), "Source/Game/Demo.cpp"])
    assert code == 0
    err = capsys.readouterr().err
    assert "mutation runs for C++ are not built yet" in err
    assert "--scan lists sites" in err


def test_cpp_scan_lists_sites(tmp_path, capsys):
    from mutator.cli import run

    _module(tmp_path, "Demo.cpp", SOURCE)
    code = run(["--scan", "--no-coverage", "--root", str(tmp_path)])
    assert code == 0
    out = capsys.readouterr().out
    assert "== -> !=" in out
    assert "!= -> ==" in out
