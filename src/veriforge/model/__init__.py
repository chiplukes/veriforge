"""Verilog Semantic Model — public API.

Usage:
    from veriforge.model import Design, Module, Port, Net, Variable, Parameter
    from veriforge.model import Instance, PortConnection, ParameterBinding
    from veriforge.model import ContinuousAssign
    from veriforge.model import AlwaysBlock, InitialBlock, SensitivityType
    from veriforge.model import (
        Statement, BlockingAssign, NonblockingAssign, IfStatement, CaseStatement,
        CaseItem, ForLoop, WhileLoop, ForeverLoop, RepeatLoop, SeqBlock, ParBlock,
        WaitStatement, DisableStatement, EventTrigger, TaskEnable, SystemTaskCall, ElaborationTask,
        DelayControl, EventControl, SensitivityEdge,
    )
    from veriforge.model import PortDirection, NetKind, VariableKind
    from veriforge.model import Expression, Identifier, Literal, BinaryOp, Range
    from veriforge.model import VerilogNode, SourceLocation, Comment
"""

# Assignments
from .assignments import ContinuousAssign

# Base classes
from .base import Comment, SourceLocation, VerilogNode

# Behavioral
from .behavioral import AlwaysBlock, FinalBlock, InitialBlock, SensitivityType

# Design & Module
from .design import Design, Module

# Functions & Tasks
from .functions import FunctionDecl, TaskDecl

# Generate constructs
from .generate import (
    GenerateBlock,
    GenerateCase,
    GenerateCaseItem,
    GenerateFor,
    GenerateIf,
    GenvarDecl,
)

# Expressions
from .expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    EmptyArgument,
    FunctionCall,
    Identifier,
    Literal,
    Mintypmax,
    PartSelect,
    Range,
    RangeSelect,
    Replication,
    StreamingConcatenation,
    StringLiteral,
    TernaryOp,
    AssignExpr,
    UnaryOp,
    WidthCast,
)

# Instances
from .instances import DefParam, Instance, ParameterBinding, PortConnection

# Nets
from .nets import Net, NetKind

# Parameters
from .parameters import Parameter

# Ports
from .ports import Port, PortDirection

# User-defined primitives
from .primitives import Primitive, UdpRow

# Specify
from .specify import SpecifyBlock

# Assertions
from .assertions import AssertionItem, ImmediateAssertion, ProceduralAssertion

# SV types
from .sv_types import EnumMember, EnumType, StructField, StructType, TypedefDecl, UnionType

# Interfaces
from .interface import Interface, Modport, ModportPort

# Packages
from .package import ImportDecl, Package

# Statements
from .statements import (
    BlockingAssign,
    BreakStatement,
    CaseItem,
    CaseStatement,
    ContinueStatement,
    DelayControl,
    DisableStatement,
    ElaborationTask,
    DoWhileLoop,
    EventControl,
    EventTrigger,
    ForeachLoop,
    ForeverLoop,
    ForLoop,
    NonblockingAssign,
    ProceduralContinuousAssign,
    ParBlock,
    RepeatLoop,
    ReturnStatement,
    SeqBlock,
    SensitivityEdge,
    Statement,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
    IfStatement,
)

# Variables
from .variables import Variable, VariableKind

__all__ = [
    "AlwaysBlock",
    "AssertionItem",
    "AssignExpr",
    "BinaryOp",
    "BitSelect",
    "BlockingAssign",
    "BreakStatement",
    "CaseItem",
    "CaseStatement",
    "Comment",
    "Concatenation",
    "ContinueStatement",
    "ContinuousAssign",
    "DefParam",
    "DelayControl",
    "Design",
    "DisableStatement",
    "DoWhileLoop",
    "ElaborationTask",
    "EmptyArgument",
    "EnumMember",
    "EnumType",
    "EventControl",
    "EventTrigger",
    "Expression",
    "FinalBlock",
    "ForLoop",
    "ForeachLoop",
    "ForeverLoop",
    "FunctionCall",
    "FunctionDecl",
    "GenerateBlock",
    "GenerateCase",
    "GenerateCaseItem",
    "GenerateFor",
    "GenerateIf",
    "GenvarDecl",
    "Identifier",
    "IfStatement",
    "ImmediateAssertion",
    "ImportDecl",
    "InitialBlock",
    "Instance",
    "Interface",
    "Literal",
    "Mintypmax",
    "Modport",
    "ModportPort",
    "Module",
    "Net",
    "NetKind",
    "NonblockingAssign",
    "Package",
    "ParBlock",
    "Parameter",
    "ParameterBinding",
    "PartSelect",
    "Port",
    "PortConnection",
    "PortDirection",
    "Primitive",
    "ProceduralAssertion",
    "ProceduralContinuousAssign",
    "Range",
    "RangeSelect",
    "RepeatLoop",
    "Replication",
    "ReturnStatement",
    "SensitivityEdge",
    "SensitivityType",
    "SeqBlock",
    "SourceLocation",
    "SpecifyBlock",
    "Statement",
    "StreamingConcatenation",
    "StringLiteral",
    "StructField",
    "StructType",
    "SystemTaskCall",
    "TaskDecl",
    "TaskEnable",
    "TernaryOp",
    "TypedefDecl",
    "UdpRow",
    "UnaryOp",
    "UnionType",
    "Variable",
    "VariableKind",
    "VerilogNode",
    "WaitStatement",
    "WhileLoop",
    "WidthCast",
]
