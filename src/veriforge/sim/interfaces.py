"""Lower SystemVerilog interfaces for simulation.

An interface instance becomes an instance of a module with the interface's
contents, so flattening gives it signals ``inf.req`` like any instance. An
interface port (``handshake.src inf``) becomes ordinary ports, one per signal
the module can reach (``inf.req``, ``inf.grt``), connected to the interface
instance's signals.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.design import Interface, Module
from veriforge.model.base import VerilogNode
from veriforge.model.expressions import BitSelect, Expression, Identifier
from veriforge.model.instances import WILDCARD_PORT, Instance, ParameterBinding, PortConnection
from veriforge.model.ports import Port, PortDirection
from veriforge.model.parameters import Parameter
from veriforge.model.statements import BlockingAssign, NonblockingAssign

if TYPE_CHECKING:
    from veriforge.model.design import Design

_GENERIC = "interface"


class _Bundle:
    """One interface port of one module: its interface and the signals it
    reaches, with their directions as seen from inside the module."""

    def __init__(self, port: Port, iface: Interface, signals: dict[str, Any]) -> None:
        self.port = port
        self.iface = iface
        self.signals = signals  # name -> declaration (Net, Variable or the interface's Port)
        self.modport = iface.get_modport(port.modport_name) if port.modport_name else None
        self.written: set[str] = set()

    def direction(self, name: str) -> PortDirection:
        if self.modport is not None:
            for mp in self.modport.ports:
                if mp.name == name and mp.direction != PortDirection.INOUT:
                    return mp.direction
        return PortDirection.OUTPUT if name in self.written else PortDirection.INPUT


# cm:6a1d4e
def lower_interfaces(design: Design) -> None:
    """Rewrite *design*'s interfaces as modules and every interface port as
    ordinary ports, in place, for flattening and every engine.

    Each interface is added to ``design.modules`` (a plain ``Module``), so
    ``handshake inf(.clk(clk));`` flattens like a module instance. A module's
    interface port ``inf`` becomes a port ``inf.<s>`` for each signal ``s``
    of the interface its modport lists (all of them without one), output
    when the modport says so or, for an ``inout`` or no modport, when the
    module (or an instance it passes the port to) assigns it; references
    ``inf.s`` read it. The interface's parameters come along as
    ``inf__<p>`` parameters, set from the interface instance's overrides, so
    a width such as ``logic [W-1:0] data`` keeps its value. Each connection
    ``.inf(x)`` (or ``.inf(x.modport)``, or by ``.*``) becomes a connection
    per signal to the interface instance's (or the parent's own interface
    port's) signals.

    An array of interface ports (``taxi_axis_if.snk s[N]``) gives each
    signal's port the array's unpacked dimension, ``s.tdata[N]``, and
    ``s[i].tdata`` selects from it; ``s[0].W`` (any element) is the
    parameter ``s__W``. An array of interface instances
    (``taxi_axis_if f[N] ();``) of an interface with only signals becomes
    one unpacked array per signal, ``f.tdata[N]``. Multi-dimensional arrays,
    arrays of an interface with ports or logic, and calls of an interface's
    tasks or functions through a port raise NotImplementedError.
    """
    ifaces = {i.name: i for i in design.interfaces}
    if not ifaces:
        return
    module_names = {m.name for m in design.modules}
    for iface in design.interfaces:
        if iface.name not in module_names:
            design.modules.append(_as_module(iface))
    modules = list(design.modules)
    ports_of = {m.name: list(m.ports) for m in modules}  # (as declared: positional connections index them)
    arrays = {m.name: _lower_instance_arrays(m, ifaces) for m in modules}

    # Interface instances in every module (instance name -> interface).
    iface_insts: dict[str, dict[str, Instance]] = {
        m.name: {i.instance_name: i for i in _instances(m) if i.module_name in ifaces} for m in modules
    }

    bundles: dict[str, dict[str, _Bundle]] = {}
    for module in modules:
        found: dict[str, _Bundle] = {}
        for port in module.ports:
            if not port.interface_name:
                continue
            if len(port.dimensions) > 1:
                raise NotImplementedError(
                    f"a multi-dimensional array of interfaces ({port.name!r} in {module.name!r}) is not supported"
                )
            iface_name = port.interface_name
            if iface_name == _GENERIC:
                iface_name = _generic_type(module, port, modules, iface_insts, ifaces) or ""
            found_iface = ifaces.get(iface_name)
            if found_iface is None:
                raise ValueError(f"port {port.name!r} of {module.name!r}: no interface {port.interface_name!r}")
            signals = _signals(found_iface, port.modport_name)
            found[port.name] = _Bundle(port, found_iface, signals)
        if found:
            bundles[module.name] = found
    if not bundles:
        return

    # What each module assigns through each port, passed up through instances.
    for module in modules:
        for name, bundle in bundles.get(module.name, {}).items():
            bundle.written = _assigned(module, name)
    changed = True
    while changed:
        changed = False
        for module in modules:
            mine = bundles.get(module.name, {})
            for inst in _instances(module):
                for port_name, actual in _connections(inst, ports_of.get(inst.module_name)):
                    child = bundles.get(inst.module_name, {}).get(port_name)
                    if child is None or not isinstance(actual, Identifier) or actual.hierarchy:
                        continue
                    parent = mine.get(actual.name)
                    if parent is not None and not child.written <= parent.written:
                        parent.written |= child.written
                        changed = True

    for module in modules:
        mine = bundles.get(module.name, {})
        for inst in _instances(module):
            _rewrite_connections(
                inst, ports_of.get(inst.module_name), bundles, mine, iface_insts[module.name], arrays[module.name]
            )
        if mine:
            _rewrite_module(module, mine)


class _Array:
    """An array of interface instances lowered to per-signal arrays."""

    def __init__(self, inst: Instance, iface: Interface) -> None:
        self.inst = inst
        self.iface = iface
        self.signals = _signals(iface, None)


def _lower_instance_arrays(module: Module, ifaces: dict[str, Interface]) -> dict[str, _Array]:
    """Replace *module*'s arrays of interface instances by an unpacked array
    per signal (``f.tdata``) and localparams ``f__P``, and its references
    ``f[i].s`` by selects; the result's entries say which were lowered."""
    found: dict[str, _Array] = {}
    for inst in _instances(module):
        iface = ifaces.get(inst.module_name)
        if iface is None or inst.instance_array is None:
            continue
        if inst not in module.instances:
            raise NotImplementedError(f"an array of interfaces in a generate block ({inst.instance_name!r})")
        if iface.ports or iface.always_blocks or iface.continuous_assigns or iface.instances or iface.initial_blocks:
            raise NotImplementedError(
                f"an array of interface {iface.name!r} ({inst.instance_name!r} in {module.name!r}):"
                " only an interface of signals alone is supported"
            )
        found[inst.instance_name] = _Array(inst, iface)
    if not found:
        return found
    for name, array in found.items():
        module.instances.remove(array.inst)
        params = _local_params(module, name, array.iface, _binding_values(array.iface, array.inst))
        for decl in array.signals.values():
            if getattr(decl, "dimensions", None):
                raise NotImplementedError(f"an array of interfaces with an array signal ({name}.{decl.name})")
            new = copy.deepcopy(decl)
            new.name = f"{name}.{decl.name}"
            new.dimensions = [copy.deepcopy(array.inst.instance_array)]
            _rename(new, params)
            (module.nets if type(new).__name__ == "Net" else module.variables).append(new)
    _rewrite_references(module, {n: set(a.signals) for n, a in found.items()}, {n: a.iface for n, a in found.items()})
    return found


def _binding_values(iface: Interface, inst: Instance) -> dict[str, Expression]:
    public = [p for p in iface.parameters if not p.is_local]
    values: dict[str, Expression] = {}
    for index, binding in enumerate(inst.parameter_bindings):
        if binding.value is None:
            continue
        if binding.name is not None:
            values[binding.name] = binding.value
        elif index < len(public):
            values[public[index].name] = binding.value
    return values


def _local_params(module: Module, prefix: str, iface: Interface, values: dict[str, Expression]) -> dict[str, str]:
    """Add *iface*'s parameters to *module* as localparams ``prefix__P`` (the
    instance's *values* or the defaults); returns the renaming."""
    params = {p.name: f"{prefix}__{p.name}" for p in iface.parameters}
    for p in iface.parameters:
        param: Parameter = copy.deepcopy(p)
        param.name = params[p.name]
        param.in_port_list = False
        param.is_local = True
        if p.name in values:
            param.default_value = copy.deepcopy(values[p.name])
        else:
            _rename(param, params)
        module.parameters.append(param)
    return params


def _split_index(text: str) -> tuple[str, str | None]:
    """``"s[n+1]"`` -> ``("s", "n+1")``; ``"s"`` -> ``("s", None)``."""
    if text.endswith("]") and "[" in text:
        base, index = text.split("[", 1)
        return base, index[:-1]
    return text, None


def _rewrite_references(module: Module, signals: dict[str, set[str]], ifaces: dict[str, Interface]) -> None:
    """References ``b.s`` / ``b[i].s`` / ``b[i].P`` to the interface port or
    array *b* (one of *signals*' keys) become ``b.s`` / a select of it /
    the parameter ``b__P``."""
    from veriforge.sim.elaborate import _parse_scope_index  # noqa: PLC0415
    from veriforge.sim.sv_functions import _replace_statements  # noqa: PLC0415

    replacements: dict[int, object] = {}
    for node in module.walk():
        if isinstance(node, Identifier) and node.hierarchy and len(node.hierarchy) == 1:
            base, index = _split_index(node.hierarchy[0])
            if base not in signals:
                continue
            if any(p.name == node.name for p in ifaces[base].parameters):
                # (`localparam W = s_axis.DATA_W;`: the instance's value.)
                node.name, node.hierarchy = f"{base}__{node.name}", None
                continue
            if node.name not in signals[base]:
                raise ValueError(f"{node.hierarchy[0]}.{node.name} in {module.name!r}: not in its interface or modport")
            node.name, node.hierarchy = f"{base}.{node.name}", None
            if index is not None:
                select = BitSelect(Identifier(node.name, loc=node.loc), _parse_scope_index(index), loc=node.loc)
                replacements[id(node)] = select
        elif type(node).__name__ in ("FunctionCall", "TaskEnable"):
            callee = str(getattr(node, "name", None) or getattr(node, "task_name", None) or "")
            if "." in callee and _split_index(callee.split(".", 1)[0])[0] in signals:
                raise NotImplementedError(f"calling {callee!r} through an interface port is not supported")
    if replacements:
        _replace_statements(module, replacements, set())


def _as_module(iface: Interface) -> Module:
    module = Module(iface.name, loc=iface.loc)
    for slot in Module.__slots__:
        if slot != "name":
            setattr(module, slot, copy.copy(getattr(iface, slot)))
    return module


def _instances(module: Module) -> list[Instance]:
    return [n for n in module.walk() if isinstance(n, Instance)]


def _signals(iface: Interface, modport_name: str | None) -> dict[str, Any]:
    decls: dict[str, Any] = {}
    every: list[Any] = [*iface.ports, *iface.nets, *iface.variables]
    for decl in every:
        decls.setdefault(decl.name, decl)
    if modport_name is None:
        return decls
    modport = iface.get_modport(modport_name)
    if modport is None:
        raise ValueError(f"interface {iface.name!r} has no modport {modport_name!r}")
    return {p.name: decls[p.name] for p in modport.ports if p.name in decls}


def _generic_type(
    module: Module,
    port: Port,
    modules: list[Module],
    iface_insts: dict[str, dict[str, Instance]],
    ifaces: dict[str, Interface],
) -> str | None:
    """A generic `interface p` port's interface: that of an interface
    instance connected to it anywhere (the first found)."""
    for parent in modules:
        for inst in _instances(parent):
            if inst.module_name != module.name:
                continue
            for name, actual in _connections(inst, module.ports):
                if name != port.name or not isinstance(actual, Identifier):
                    continue
                base = actual.hierarchy[0] if actual.hierarchy else actual.name
                found = iface_insts[parent.name].get(base)
                if found is not None:
                    return found.module_name
                own = parent.get_port(base)
                if own is not None and own.interface_name and own.interface_name != _GENERIC:
                    return own.interface_name
    return None


def _connections(inst: Instance, ports: list[Port] | None) -> list[tuple[str, Expression | None]]:
    """*inst*'s connections by port name (positional ones through *ports*,
    port order; ``.*`` as ``.p(p)`` for the interface ports left)."""
    out: list[tuple[str, Expression | None]] = []
    ports = ports or []
    wildcard = False
    for index, conn in enumerate(inst.port_connections):
        if conn.port_name == WILDCARD_PORT:
            wildcard = True
        elif conn.is_named and conn.port_name is not None:
            out.append((conn.port_name, conn.expression))
        elif not conn.is_named and index < len(ports):
            out.append((ports[index].name, conn.expression))
    if wildcard:
        named = {name for name, _ in out}
        out.extend((p.name, Identifier(p.name)) for p in ports if p.interface_name and p.name not in named)
    return out


def _assigned(module: Module, port_name: str) -> set[str]:
    """The signals ``port_name.s`` that *module* assigns (continuous or
    procedural assignment targets)."""
    written: set[str] = set()
    for node in module.walk():
        if isinstance(node, (ContinuousAssign, BlockingAssign, NonblockingAssign)):
            for ident in node.lhs.walk():
                if (
                    isinstance(ident, Identifier)
                    and ident.hierarchy
                    and len(ident.hierarchy) == 1
                    and _split_index(ident.hierarchy[0])[0] == port_name
                ):
                    written.add(ident.name)
    return written


def _rewrite_module(module: Module, bundles: dict[str, _Bundle]) -> None:
    """Replace each interface port of *module* with its signals' ports and
    its references ``p.s`` with the ports' names."""
    ports: list[Port] = []
    for port in module.ports:
        bundle = bundles.get(port.name)
        if bundle is None:
            ports.append(port)
            continue
        params = {p.name: f"{port.name}__{p.name}" for p in bundle.iface.parameters}
        for p in bundle.iface.parameters:
            param = copy.deepcopy(p)
            param.name = params[p.name]
            param.in_port_list = False
            _rename(param, params)
            module.parameters.append(param)
        if port.dimensions and any(getattr(d, "dimensions", None) for d in bundle.signals.values()):
            raise NotImplementedError(f"an array of interfaces with an array signal ({port.name!r} in {module.name!r})")
        for name, decl in bundle.signals.items():
            new = Port(
                f"{port.name}.{name}",
                bundle.direction(name),
                net_type=getattr(decl, "net_type", None),
                data_type=_data_type(decl),
                width=copy.deepcopy(decl.width),
                dimensions=copy.deepcopy(port.dimensions or getattr(decl, "dimensions", [])),
                packed_dim_count=getattr(decl, "packed_dim_count", 0),
                packed_only=getattr(decl, "packed_only", False),
                signed=bool(decl.signed),
                loc=port.loc,
            )
            _rename(new, params)
            ports.append(new)
    module.ports = ports
    _rewrite_references(
        module, {n: set(b.signals) for n, b in bundles.items()}, {n: b.iface for n, b in bundles.items()}
    )


def _data_type(decl: Any) -> str | None:
    kind = getattr(decl, "kind", None)
    if isinstance(decl, Port):
        return decl.data_type
    if kind is not None and type(kind).__name__ == "VariableKind":
        return kind.value
    return None


def _rename(node: Any, names: dict[str, str]) -> None:
    for ident in node.walk():
        if isinstance(ident, Identifier) and not ident.hierarchy and ident.name in names:
            ident.name = names[ident.name]


def _rewrite_connections(
    inst: Instance,
    child_ports: list[Port] | None,
    bundles: dict[str, dict[str, _Bundle]],
    mine: dict[str, _Bundle],
    iface_insts: dict[str, Instance],
    arrays: dict[str, _Array] | None = None,
) -> None:
    """Expand *inst*'s connections to interface ports into one per signal,
    and pass the interface's parameter values on."""
    child_bundles = bundles.get(inst.module_name)
    if not child_bundles or child_ports is None:
        return
    conns = _connections(inst, child_ports)
    keep = [c for c in inst.port_connections if c.port_name != WILDCARD_PORT and c.is_named]
    if any(not c.is_named for c in inst.port_connections):  # (positional: by name from here on)
        keep = [
            PortConnection(port_name=name, expression=expr, loc=inst.loc)
            for name, expr in conns
            if name not in child_bundles
        ]
    else:
        keep = [c for c in keep if c.port_name not in child_bundles]
        if any(c.port_name == WILDCARD_PORT for c in inst.port_connections):
            keep.append(PortConnection(port_name=WILDCARD_PORT, loc=inst.loc))
    arrays = arrays or {}
    for name, actual in conns:
        bundle = child_bundles.get(name)
        if bundle is None:
            continue
        index: Expression | None = None
        if isinstance(actual, BitSelect) and isinstance(actual.target, Identifier):
            index, actual = actual.index, actual.target  # (`.inf(arr[i])`: one element of an array)
        if not isinstance(actual, Identifier):
            raise NotImplementedError(f"interface port {name!r} of {inst.instance_name!r}: {actual!r} is not supported")
        base = actual.name
        if actual.hierarchy:  # (`.inf(inf.src)`: a modport of an instance or port)
            base = actual.hierarchy[0]
        if index is None and "[" in base:  # (`.inf(arr[i].src)`)
            base, text = _split_index(base)
            if text is not None:
                from veriforge.sim.elaborate import _parse_scope_index  # noqa: PLC0415

                index = _parse_scope_index(text)

        def element(signal: str, base: str = base, index: Expression | None = index) -> Expression:
            whole = Identifier(f"{base}.{signal}")
            return whole if index is None else BitSelect(whole, copy.deepcopy(index))

        if base in mine or base in arrays:  # (the parent's own interface port or array, passed on)
            for sig in bundle.signals:
                keep.append(PortConnection(port_name=f"{name}.{sig}", expression=element(sig)))
            for p in bundle.iface.parameters:
                if not p.is_local:
                    inst.parameter_bindings.append(
                        ParameterBinding(name=f"{name}__{p.name}", value=Identifier(f"{base}__{p.name}"))
                    )
        elif base in iface_insts:
            for sig in bundle.signals:
                keep.append(PortConnection(port_name=f"{name}.{sig}", expression=Identifier(sig, hierarchy=[base])))
            _pass_parameters(inst, name, bundle, iface_insts[base])
        else:
            raise ValueError(f"interface port {name!r} of {inst.instance_name!r}: no interface instance {base!r}")
    inst.port_connections = keep


def _pass_parameters(inst: Instance, port_name: str, bundle: _Bundle, source: Instance) -> None:
    values = _binding_values(bundle.iface, source)
    if values:
        inst.has_parameter_override = True
    positional = any(b.name is None for b in inst.parameter_bindings)
    if positional and values:
        raise NotImplementedError(
            f"instance {inst.instance_name!r}: positional parameters with an interface port are not supported"
        )
    for name, value in values.items():
        inst.parameter_bindings.append(ParameterBinding(name=f"{port_name}__{name}", value=copy.deepcopy(value)))
