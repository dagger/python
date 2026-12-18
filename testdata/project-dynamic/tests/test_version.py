from importlib.metadata import version


def test_installed_version() -> None:
    assert version("project-dynamic") == "1.2.3"
