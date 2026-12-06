def test_tests_import_the_exported_tree():
    import hermes_constants

    assert hermes_constants.__file__.startswith("/work/"), hermes_constants.__file__
