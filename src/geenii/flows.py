import logging
import os
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

FLOW_FILE_SUFFIXES = (".yaml", ".yml", ".json", ".toml")


@dataclass
class FlowSpec:
    name: str
    filepath: str
    source: str | None = None  # the flow dir it was found in


@dataclass
class FlowRegistry:
    flows: list[FlowSpec] = field(default_factory=list)

    def register(self, flow: FlowSpec):
        self.flows.append(flow)

    def load_all_from_dir(self, dirpath: str):
        """Add all yaml, toml and json files in dirpath (if it exists)"""
        if not os.path.isdir(dirpath):
            return
        for filename in sorted(os.listdir(dirpath)):
            filepath = os.path.join(dirpath, filename)
            if os.path.isfile(filepath) and filename.lower().endswith(FLOW_FILE_SUFFIXES):
                flow = FlowSpec(name=os.path.splitext(filename)[0], filepath=filepath, source=dirpath)
                logger.debug(f"Adding flow: {flow}")
                self.flows.append(flow)

    def get(self, name: str) -> FlowSpec | None:
        """The flow with that name; a later dir (the working directory's) overrides an earlier one (the user's)"""
        return next((f for f in reversed(self.flows) if f.name == name), None)

    def unique(self) -> list[FlowSpec]:
        """The flows by name, each the one get() returns, in name order"""
        by_name: dict[str, FlowSpec] = {}
        for f in self.flows:
            by_name[f.name] = f
        return [by_name[n] for n in sorted(by_name)]
