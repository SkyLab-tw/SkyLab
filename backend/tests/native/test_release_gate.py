def test_native_extension_is_required() -> None:
    import skylab_native

    assert skylab_native.__version__() != ""
