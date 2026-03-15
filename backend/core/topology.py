"""
topology.py — Grid topology graph built from grid_infrastructure.json.

Assigns integer node indices to every bus, plant, and substation.
All physics code works on indices; this module maps names ↔ indices.
"""

import json
import pathlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

ROOT = pathlib.Path(__file__).parent.parent.parent  # project root


@dataclass
class TopologyNode:
    idx: int
    node_id: str
    node_type: str          # "plant" | "hv_bus" | "zone_sub"
    zone: Optional[str]
    lat: float
    lon: float
    max_MW: float
    voltage_kV: float


@dataclass
class TopologyLine:
    line_id: str
    from_idx: int
    to_idx: int
    from_id: str
    to_id: str
    voltage_kV: float
    max_MW: float
    R_ohm_per_km: float
    length_km: float
    faulted: bool = False

    def to_c_dict(self) -> dict:
        return {
            "from_node":    self.from_idx,
            "to_node":      self.to_idx,
            "voltage_kV":   self.voltage_kV,
            "max_MW":       self.max_MW,
            "R_ohm_per_km": self.R_ohm_per_km,
            "length_km":    self.length_km,
            "faulted":      int(self.faulted),
        }


class GridTopology:
    """Singleton topology graph. Load once; query cheaply."""

    def __init__(self, infra_json: Optional[pathlib.Path] = None):
        path = infra_json or ROOT / "grid_infrastructure.json"
        with open(path) as f:
            raw = json.load(f)

        self.meta      = raw["meta"]
        self.nodes:    Dict[str, TopologyNode] = {}
        self.lines:    Dict[str, TopologyLine] = {}
        self._idx_map: Dict[str, int]          = {}
        self._name_map: Dict[int, str]         = {}
        self._idx_ctr  = 0

        self._load_nodes(raw)
        self._load_lines(raw)

        # Pre-compute adjacency list
        self.adj: Dict[int, List[Tuple[int, str]]] = {n.idx: [] for n in self.nodes.values()}
        for ln in self.lines.values():
            self.adj[ln.from_idx].append((ln.to_idx, ln.line_id))
            self.adj[ln.to_idx].append((ln.from_idx, ln.line_id))

    # ── Private helpers ───────────────────────────────────────────────────
    def _new_idx(self, node_id: str) -> int:
        idx = self._idx_ctr
        self._idx_ctr += 1
        self._idx_map[node_id]  = idx
        self._name_map[idx]     = node_id
        return idx

    def _load_nodes(self, raw: dict):
        # External plants
        for p in raw["external_plants"]:
            idx = self._new_idx(p["plant_id"])
            self.nodes[p["plant_id"]] = TopologyNode(
                idx=idx, node_id=p["plant_id"], node_type="plant",
                zone=None,
                lat=p["location"]["lat"], lon=p["location"]["lon"],
                max_MW=p["capacity_MW"], voltage_kV=400.0,
            )

        # Backbone nodes (HV bus + zone substations)
        for n in raw["backbone_nodes"]:
            idx = self._new_idx(n["node_id"])
            kV = float(n.get("voltage_primary_kV", 400))
            self.nodes[n["node_id"]] = TopologyNode(
                idx=idx, node_id=n["node_id"],
                node_type="hv_bus" if n["node_id"] == "HV_BUS_MAIN" else "zone_sub",
                zone=n.get("zone"),
                lat=n["location"]["lat"], lon=n["location"]["lon"],
                max_MW=n["max_capacity_MW"],
                voltage_kV=kV,
            )

        # Local plants (inside zones)
        for zone_id, zp in raw["zone_profiles"].items():
            for p in zp["local_plants"]:
                pid = p["plant_id"]
                if pid not in self._idx_map:
                    idx = self._new_idx(pid)
                    # Local plants connect to their zone substation
                    sub_id = f"SUB_{zone_id}"
                    sub    = self.nodes.get(sub_id)
                    lat    = zp["location"]["lat"]
                    lon    = zp["location"]["lon"]
                    self.nodes[pid] = TopologyNode(
                        idx=idx, node_id=pid, node_type="local_plant",
                        zone=zone_id, lat=lat, lon=lon,
                        max_MW=p["capacity_MW"], voltage_kV=11.0,
                    )

    def _load_lines(self, raw: dict):
        # Map friendly names to node keys
        name_to_key = {
            "COAL_PLANT_EXT_01": "COAL_PLANT_EXT_01",
            "COAL_PLANT_EXT_02": "COAL_PLANT_EXT_02",
            "SOLAR_FARM_EXT_01": "SOLAR_FARM_EXT_01",
            "WIND_FARM_EXT_01":  "WIND_FARM_EXT_01",
            "HV_BUS_MAIN":       "HV_BUS_MAIN",
            "SUB_A":             "SUB_A",
            "SUB_B":             "SUB_B",
            "SUB_C":             "SUB_C",
        }

        for tl in raw["transmission_lines"]:
            from_id = tl["from"]
            to_id   = tl["to"]
            from_key = name_to_key.get(from_id, from_id)
            to_key   = name_to_key.get(to_id,   to_id)

            if from_key not in self._idx_map or to_key not in self._idx_map:
                continue

            self.lines[tl["line_id"]] = TopologyLine(
                line_id     = tl["line_id"],
                from_idx    = self._idx_map[from_key],
                to_idx      = self._idx_map[to_key],
                from_id     = from_key,
                to_id       = to_key,
                voltage_kV  = tl["voltage_kV"],
                max_MW      = tl["max_capacity_MW"],
                R_ohm_per_km= tl["resistance_ohm_per_km"],
                length_km   = tl["length_km"],
                faulted     = tl.get("line_status", "NOMINAL") != "NOMINAL",
            )

    # ── Public API ────────────────────────────────────────────────────────
    def idx(self, node_id: str) -> int:
        return self._idx_map[node_id]

    def name(self, idx: int) -> str:
        return self._name_map.get(idx, f"NODE_{idx}")

    def n_nodes(self) -> int:
        return self._idx_ctr

    def lines_as_c_list(self) -> list:
        return [ln.to_c_dict() for ln in self.lines.values()]

    def fault_line(self, line_id: str):
        if line_id in self.lines:
            self.lines[line_id].faulted = True

    def restore_line(self, line_id: str):
        if line_id in self.lines:
            self.lines[line_id].faulted = False

    def zone_sub_idx(self, zone: str) -> int:
        return self._idx_map[f"SUB_{zone}"]

    def hv_bus_idx(self) -> int:
        return self._idx_map["HV_BUS_MAIN"]

    def get_inter_zone_lines(self) -> List[TopologyLine]:
        """Return the three 33kV inter-zone tie lines."""
        return [ln for ln in self.lines.values() if "SUB_" in ln.from_id and "SUB_" in ln.to_id]

    def get_hv_feeder(self, zone: str) -> Optional[TopologyLine]:
        """Return the 110kV HV feeder from HV_BUS_MAIN to a zone substation."""
        key = f"TL_HV_SUB{zone}"
        return self.lines.get(key)


# Module-level singleton
_topo: Optional[GridTopology] = None

def get_topology() -> GridTopology:
    global _topo
    if _topo is None:
        _topo = GridTopology()
    return _topo
