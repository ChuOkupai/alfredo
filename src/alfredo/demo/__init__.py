"""Demo mode: a separate, fictitious Alfredo home to show what scoped memory looks like.

`alfredo demo init` creates `~/.alfredo-demo` (never the real `~/.alfredo`), writes a
config.toml for the fictitious persona, a demo-only SQLCipher key stored in a file inside the
demo home (the OS keyring is never touched), and seeds `data.toml` through MemoryService so
the FTS/vector indexes and the audit log stay consistent.
"""

from __future__ import annotations

from alfredo.demo.seed import (
    DEFAULT_DEMO_HOME,
    DemoError,
    DemoInfo,
    demo_config,
    init_demo,
    load_dataset,
    open_demo_service,
    resolve_demo_home,
)
from alfredo.demo.tour import estimate_tokens, run_tour

__all__ = [
    "DEFAULT_DEMO_HOME",
    "DemoError",
    "DemoInfo",
    "demo_config",
    "estimate_tokens",
    "init_demo",
    "load_dataset",
    "open_demo_service",
    "resolve_demo_home",
    "run_tour",
]
