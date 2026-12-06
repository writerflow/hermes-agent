import os


def test_tests_import_the_exported_tree():
    import hermes_constants

    assert hermes_constants.__file__.startswith("/work/"), hermes_constants.__file__


def test_pin_source_not_in_image():
    # The image build bind-mounts the pin's source at /src for one step; it must not remain.
    assert not os.path.exists("/src")
