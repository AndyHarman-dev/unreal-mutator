"""Skip tests whose fixtures need an OS capability this machine lacks.

Each list is explicit so a skip is visible in review. A symlink test runs again
as soon as the machine can create symlinks (Windows Developer Mode, or admin).
"""

import os
import tempfile
from pathlib import Path

import pytest


def _can_symlink() -> bool:
    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw) / "target"
        target.write_text("x", encoding="utf-8")
        try:
            os.symlink(target, Path(raw) / "link")
        except OSError:
            return False
    return True


SYMLINK_TESTS = {
    "test_importers_keep_queries_hashes_bare_specifiers_and_nesting",
    "test_node_imports_the_worker_copy_through_a_relative_specifier",
    "test_workers_can_be_created_twice_and_under_a_missing_directory",
    "test_workers_keep_a_private_copy_and_link_the_rest",
    "test_python_command_keeps_the_virtualenv_symlink",
    "test_a_worker_copies_an_asset_catalog_and_keeps_safe_links",
    "test_a_worker_copies_an_xcode_bundle_and_links_a_file_with_that_suffix",
    "test_a_worker_does_not_share_swift_build_directories",
    "test_delete_tree_unlinks_a_symlink_that_vanishes",
    "test_delete_tree_unlinks_a_symlink_without_following_it",
    "test_symlink_replaces_a_file_and_creates_a_missing_parent",
}

# Tests that drive a full mutation run (workers and all). On a machine with
# no symlink privilege the run now stops with the preflight message instead,
# so these follow the workers tests out of the suite there.
MUTATION_RUN_TESTS = {
    "test_real_python_mutants_update_the_snapshot",
    "test_a_failed_coverage_command_does_not_read_the_report",
    "test_mutation_holds_the_project_test_lock_and_scan_does_not",
    "test_blocked_cpp_coverage_is_reported_not_raised",
    "test_cli_exit_codes_follow_kills_baseline_failure_and_an_empty_tree",
    "test_a_scan_does_not_restore_a_backup_and_a_run_does",
    "test_a_failing_xcodebuild_baseline_records_no_kills",
    "test_a_swift_run_records_killed_and_survived_on_the_crapper_namespace",
}

POSIX_TOOL_TESTS = {
    "test_a_go_package_path_is_one_argument",
    "test_a_run_invokes_swift_test_and_xcodebuild_with_the_destination",
    "test_xcodebuild_compiles_the_mutant_in_the_worker",
    "test_xcodebuild_workspace_compiles_the_mutant_in_the_worker",
    "test_a_compiling_mutant_survives_when_the_worker_catalog_is_real",
    "test_an_unmutated_worker_build_failure_is_not_a_kill",
    "test_an_unmutated_worker_build_failure_without_output_is_not_a_kill",
}


def pytest_collection_modifyitems(config, items):
    no_symlink = pytest.mark.skip(reason="this machine cannot create symlinks")
    no_posix = pytest.mark.skip(reason="fake tool is a POSIX shell script")
    symlinks = _can_symlink()
    for item in items:
        if item.name in SYMLINK_TESTS and not symlinks:
            item.add_marker(no_symlink)
        if item.name in MUTATION_RUN_TESTS and not symlinks:
            item.add_marker(no_symlink)
        if item.name in POSIX_TOOL_TESTS and os.name == "nt":
            item.add_marker(no_posix)
