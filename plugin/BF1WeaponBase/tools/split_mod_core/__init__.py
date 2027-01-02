"""Modular core package for BF1 Frosty .fbmod/.fbproject splitting, conflict checking, and fusion.

Architecture & Design Patterns:
  - `constants.py`  : Shared Frosty hashes, magic numbers, and 7-module taxonomy.
  - `binary_io.py`  : CAS/LZ4 codecs, readers, streaming writer, and `ModReaderFactory`.
  - `ebx_codec.py`  : EBX v2 parser/walker and `EbxBinaryBuilder` (Builder pattern).
  - `ebx_merger.py` : `EbxMergeStrategy` + `EbxMergerRegistry` (Strategy + Chain of Responsibility).
  - `handlers.py`   : Custom handler differs + `HandlerMergerRegistry` (Factory + Registry).
  - `classifier.py` : Record classifier and dependency graph analyzer.
  - `conflicts.py`  : Mod inspector, Frosty Manager integration, and conflict checker.
  - `fuser.py`            : Multi-mod fusion engine + `ConflictPolicyRegistry` (Strategy pattern).
  - `splitter.py`         : Single-mod splitter and README generator.
  - `vehicle_relocator.py`: Automated standalone relocation engine ("修改转新增") for stock-overriding vehicle mods.
  - `weapon_relocator.py` : Automated standalone relocation engine ("修改转新增") for stock-overriding weapon mods.
  - `field_decisions.py`  : Interactive field- & record-level conflict decision manifest export/apply engine.
"""
from .constants import *  # noqa: F401, F403
from .binary_io import *  # noqa: F401, F403
from .frostbite_db import *  # noqa: F401, F403
from .moddata_reader import *  # noqa: F401, F403
from .handler_materialize import *  # noqa: F401, F403
from .moddata_plus_builder import *  # noqa: F401, F403
from .ebx_codec import *  # noqa: F401, F403
from .ebx_merger import *  # noqa: F401, F403
from .handlers import *  # noqa: F401, F403
from .classifier import *  # noqa: F401, F403
from .conflicts import *  # noqa: F401, F403
from .packaging import *  # noqa: F401, F403
from .fuser import *  # noqa: F401, F403
from .splitter import *  # noqa: F401, F403
from .vehicle_relocator import *  # noqa: F401, F403
from .weapon_relocator import *  # noqa: F401, F403
from .field_decisions import *  # noqa: F401, F403
from .param_tuner import *  # noqa: F401, F403
