def pre_safe_import_module(api):
    # PyGObject namespace modules are otherwise treated as missing; mark Atspi as a
    # runtime module so its hook below runs and bundles Atspi-2.0.typelib.
    api.add_runtime_module(api.module_name)
