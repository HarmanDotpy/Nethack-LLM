"""Native-CLI isolation tests need Bubblewrap; Gemini uses Docker instead."""
import shutil
import pytest


def pytest_collection_modifyitems(items):
    native_isolation = {
        'test_filesystem_isolation_hides_home_and_preserves_workspace',
        'test_filesystem_isolation_can_import_workspace_api',
        'test_filesystem_isolation_does_not_recursively_bind_host_root',
    }
    if not shutil.which('bwrap'):
        for item in items:
            if item.originalname in native_isolation:
                item.add_marker(pytest.mark.skip(reason='Optional original native CLI backend needs bwrap; Gemini Docker isolation is tested separately'))
