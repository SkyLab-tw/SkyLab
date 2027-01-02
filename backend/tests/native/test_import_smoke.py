def test_skylab_native_imports():
    import skylab_native

    assert skylab_native.__version__() == "0.1.0"
