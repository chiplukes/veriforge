"""Reject the system tasks and functions no engine implements
(`check_system_calls`).

An unknown system function read x, and an unknown system task was skipped,
on every engine, with no error: ``$urandom`` was x, ``$abs(-1.5)`` 0.0,
``$timeformat`` and ``$printtimescale`` did nothing (ivtest's gold files
found them; both are lowered now, sim/timescale.py). Now the simulator
refuses the design instead.

The check runs on the module the engines get, after the lowering passes:
display variants (``$displayh``) are ``$display`` by then, ``$random`` is
``$__vf_random``, the real-number functions are ``$__vf_real``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from veriforge.model.expressions import FunctionCall
from veriforge.model.statements import SystemTaskCall

if TYPE_CHECKING:
    from veriforge.model.design import Module

# (Every name here is handled by the reference engine or by a lowering pass;
# the others have their own code or run on the reference executor.
# tests/test_sim/test_system_calls.py checks each is named in the sources.)
SUPPORTED = frozenset(
    """
    $__2state $__vf_random $__vf_random_seed $__vf_rdisp $__vf_real $__vf_reference
    $acos $acosh $asin $asinh $atan $atan2 $atanh $bits $bitstoreal $ceil $changed $clog2 $cos $cosh
    $countbits $countones $dimensions $display $dist_chi_square $dist_erlang $dist_exponential $dist_normal
    $dist_poisson $dist_t $dist_uniform $dumpall $dumpfile $dumpflush $dumplimit $dumpoff $dumpon $dumpvars
    $error $exit $exp $fatal $fclose $fdisplay $fell $feof $ferror $fflush $fgetc $fgets $finish $floor $fopen
    $fread $fscanf $fseek $fstrobe $ftell $fwrite $high $hypot $increment $info $isunknown $itor $left $ln $log10
    $low $monitor $monitoroff $monitoron $onehot $onehot0 $pow $random $readmemb $readmemh $readmempath $realtime
    $realtobits $rewind $right $rose $rtoi $sformat $sformatf $signed $sin $sinh $size $sqrt $sscanf $stime
    $stop $strobe $swrite $swriteb $swriteh $swriteo $tan $tanh $test$plusargs $time $ungetc $unpacked_dimensions $unsigned
    $urandom $urandom_range $value$plusargs $warning $write $writememb $writememh
    """.split()
)
_PREFIXES = ("$__vf_str_",)  # (string methods, lowered: `$__vf_str_len`)


def is_supported(name: str) -> bool:
    name = name.lower()
    return name in SUPPORTED or name.startswith(_PREFIXES)


# cm:6c1d8a
def check_system_calls(module: Module) -> None:
    """Raise ``NotImplementedError`` naming every system task or function
    in *module* that no engine implements (see the module docstring)."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    unknown: dict[str, str] = {}
    for node in iter_nodes(module, set()):
        if isinstance(node, SystemTaskCall):
            name, kind = node.task_name, "task"
        elif isinstance(node, FunctionCall) and node.name.startswith("$"):
            name, kind = node.name, "function"
        else:
            continue
        if not is_supported(name) and name not in unknown:
            loc = getattr(node, "loc", None)
            where = f" at {loc.file}:{loc.line}" if loc is not None and getattr(loc, "line", None) else ""
            unknown[name] = f"{name} ({kind}{where})"
    if unknown:
        raise NotImplementedError(
            f"System {'tasks/functions' if len(unknown) > 1 else 'task/function'} not supported by the simulator: "
            + ", ".join(unknown.values())
            + f" (module {module.name!r})"
        )
