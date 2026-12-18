from importlib import import_module


def __getattr__(name: str) -> object:
    return getattr(import_module("setuptools.build_meta"), name)
