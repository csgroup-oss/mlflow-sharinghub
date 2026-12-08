"""Basic package test."""


def test_package_import() -> None:
    """Import package."""
    import mlflow_sharinghub  # noqa: F401, PLC0415


def test_package_version_is_defined() -> None:
    """Check imported package have __version__ defined."""
    import mlflow_sharinghub  # noqa: PLC0415

    assert mlflow_sharinghub.__version__ != "undefined"
