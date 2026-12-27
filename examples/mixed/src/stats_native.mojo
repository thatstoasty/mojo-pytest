"""The Python extension module that exposes `stats` to Python."""

from stats import mean, standard_deviation
from std.os import abort
from std.python import PythonObject
from std.python.bindings import PythonModuleBuilder


@export
def PyInit_stats_native() abi(.c) -> PythonObject:
    try:
        var module = PythonModuleBuilder("stats_native")
        module.def_function[py_mean]("mean")
        module.def_function[py_standard_deviation]("standard_deviation")
        return module.finalize()
    except e:
        abort(String("failed to create stats_native: ", e))


def py_mean(values: PythonObject) raises -> PythonObject:
    return PythonObject(mean(_to_list(values)))


def py_standard_deviation(values: PythonObject) raises -> PythonObject:
    return PythonObject(standard_deviation(_to_list(values)))


def _to_list(values: PythonObject) raises -> List[Float64]:
    var result = List[Float64](capacity=len(values))
    for value in values:
        result.append(Float64(py=value))
    return result^
