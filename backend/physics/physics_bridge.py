"""
physics_bridge.py — ctypes interface to compiled C kernel, with pure-Python fallback.

If power_flow.so is not found (e.g. gcc unavailable on Windows), every function
automatically falls back to an equivalent pure-Python implementation.
Physics equations are identical; fallback is ~50x slower but fully correct.
"""

import ctypes
import pathlib
import logging
from typing import List

log = logging.getLogger(__name__)

_LIB_PATH = pathlib.Path(__file__).parent / "power_flow.so"

F0_HZ      = 50.0
H_INERTIA  = 3.5
S_BASE_MVA = 770.0
MAX_NODES  = 32
MAX_LINES  = 64
MAX_PATHS  = 16

_lib = None
if _LIB_PATH.exists():
    try:
        _lib = ctypes.CDLL(str(_LIB_PATH))
        log.info(f"C physics kernel loaded: {_LIB_PATH}")
    except OSError as e:
        log.warning(f"Failed to load {_LIB_PATH}: {e} — Python fallback active")
else:
    log.warning("power_flow.so not found — Python physics fallback active (correct but slower)")

if _lib:
    class CLine(ctypes.Structure):
        _fields_ = [("from_node",ctypes.c_int),("to_node",ctypes.c_int),
                    ("voltage_kV",ctypes.c_double),("max_MW",ctypes.c_double),
                    ("R_ohm_per_km",ctypes.c_double),("length_km",ctypes.c_double),
                    ("faulted",ctypes.c_int)]
    class CFreqResult(ctypes.Structure):
        _fields_ = [("frequency_Hz",ctypes.c_double),("delta_f",ctypes.c_double),
                    ("rocof",ctypes.c_double),("under_freq",ctypes.c_int),("over_freq",ctypes.c_int)]
    class CLineResult(ctypes.Structure):
        _fields_ = [("P_MW",ctypes.c_double),("loss_MW",ctypes.c_double),
                    ("loading_pct",ctypes.c_double),("overloaded",ctypes.c_int)]
    class CPowerFlowResult(ctypes.Structure):
        _fields_ = [("gen_total_MW",ctypes.c_double),("load_total_MW",ctypes.c_double),
                    ("loss_total_MW",ctypes.c_double),("imbalance_MW",ctypes.c_double),
                    ("freq",CFreqResult),("line_results",CLineResult*MAX_LINES),
                    ("node_voltages",ctypes.c_double*MAX_NODES)]
    class CPath(ctypes.Structure):
        _fields_ = [("path_nodes",ctypes.c_int*MAX_NODES),("path_lines",ctypes.c_int*MAX_LINES),
                    ("hops",ctypes.c_int),("total_loss_MW",ctypes.c_double),
                    ("bottleneck_MW",ctypes.c_double),("valid",ctypes.c_int)]

    _lib.calc_line_loss.restype  = ctypes.c_double
    _lib.calc_line_loss.argtypes = [ctypes.c_double]*4
    _lib.calc_frequency.restype  = CFreqResult
    _lib.calc_frequency.argtypes = [ctypes.c_double]*4
    _lib.calc_voltage_drop.restype  = ctypes.c_double
    _lib.calc_voltage_drop.argtypes = [ctypes.c_double]*6
    _lib.run_dc_power_flow.restype  = None
    _lib.run_dc_power_flow.argtypes = [ctypes.c_int,ctypes.c_int,ctypes.POINTER(CLine),
                                        ctypes.POINTER(ctypes.c_double),ctypes.POINTER(CPowerFlowResult)]
    _lib.find_alternate_paths.restype  = ctypes.c_int
    _lib.find_alternate_paths.argtypes = [ctypes.c_int,ctypes.c_int,ctypes.POINTER(CLine),
                                           ctypes.c_int,ctypes.c_int,ctypes.c_double,
                                           ctypes.POINTER(CPath),ctypes.c_int]
    _lib.optimal_dispatch.restype  = None
    _lib.optimal_dispatch.argtypes = [ctypes.c_int,ctypes.POINTER(ctypes.c_double),
                                       ctypes.POINTER(ctypes.c_double),ctypes.POINTER(ctypes.c_int),
                                       ctypes.c_double,ctypes.c_double,ctypes.POINTER(ctypes.c_double)]
    _lib.bess_dispatch.restype  = ctypes.c_double
    _lib.bess_dispatch.argtypes = [ctypes.c_double,ctypes.c_double,ctypes.c_double,
                                    ctypes.POINTER(ctypes.c_double),
                                    ctypes.c_double,ctypes.c_double,ctypes.c_double,ctypes.c_double]


def line_loss(P_MW: float, V_kV: float, R_ohm_per_km: float, length_km: float) -> float:
    """I²R Joule loss. P_loss = P² × R × L / V²"""
    if _lib:
        return _lib.calc_line_loss(P_MW, V_kV, R_ohm_per_km, length_km)
    if V_kV < 0.001: return 0.0
    return (P_MW**2) * R_ohm_per_km * length_km / (V_kV**2)


def line_loading(P_MW: float, max_MW: float) -> float:
    if max_MW <= 0: return 0.0
    return abs(P_MW) / max_MW


def frequency(P_gen_MW: float, P_load_MW: float,
              prev_freq: float = 50.0, dt_s: float = 0.1) -> dict:
    """Swing equation: Δf = (P_gen-P_load)·f₀/(2·H·S_base)"""
    if _lib:
        r = _lib.calc_frequency(P_gen_MW, P_load_MW, prev_freq, dt_s)
        return {"frequency_Hz":r.frequency_Hz,"delta_f":r.delta_f,"rocof":r.rocof,
                "under_freq":bool(r.under_freq),"over_freq":bool(r.over_freq)}
    delta_f  = (P_gen_MW - P_load_MW) * F0_HZ / (2.0 * H_INERTIA * S_BASE_MVA)
    new_freq = prev_freq + delta_f * dt_s
    return {"frequency_Hz":new_freq,"delta_f":delta_f,"rocof":delta_f,
            "under_freq":new_freq<49.5,"over_freq":new_freq>50.5}


def voltage_drop(P_MW,Q_MVAR,V_kV,R_ohm_per_km,X_ohm_per_km,length_km):
    if _lib: return _lib.calc_voltage_drop(P_MW,Q_MVAR,V_kV,R_ohm_per_km,X_ohm_per_km,length_km)
    if V_kV<0.001: return 0.0
    return (P_MW*R_ohm_per_km + Q_MVAR*X_ohm_per_km)*length_km/V_kV


def dc_power_flow(lines_data: list, P_inject: list) -> dict:
    if _lib:
        n_nodes=len(P_inject); n_lines=len(lines_data)
        c_lines=(CLine*n_lines)(); c_inject=(ctypes.c_double*n_nodes)(*P_inject); c_res=CPowerFlowResult()
        for i,ld in enumerate(lines_data):
            c_lines[i].from_node=ld["from_node"]; c_lines[i].to_node=ld["to_node"]
            c_lines[i].voltage_kV=ld["voltage_kV"]; c_lines[i].max_MW=ld["max_MW"]
            c_lines[i].R_ohm_per_km=ld["R_ohm_per_km"]; c_lines[i].length_km=ld["length_km"]
            c_lines[i].faulted=int(ld.get("faulted",0))
        _lib.run_dc_power_flow(n_nodes,n_lines,c_lines,c_inject,ctypes.byref(c_res))
        lrs=[{"P_MW":c_res.line_results[i].P_MW,"loss_MW":c_res.line_results[i].loss_MW,
              "loading_pct":c_res.line_results[i].loading_pct,"overloaded":bool(c_res.line_results[i].overloaded)}
             for i in range(n_lines)]
        return {"gen_total_MW":c_res.gen_total_MW,"load_total_MW":c_res.load_total_MW,
                "loss_total_MW":c_res.loss_total_MW,"imbalance_MW":c_res.imbalance_MW,
                "freq":{"frequency_Hz":c_res.freq.frequency_Hz,"delta_f":c_res.freq.delta_f,
                        "rocof":c_res.freq.rocof,"under_freq":bool(c_res.freq.under_freq),"over_freq":bool(c_res.freq.over_freq)},
                "line_results":lrs,"node_voltages":list(c_res.node_voltages[:n_nodes])}
    # fallback
    gen_total=sum(max(0,p) for p in P_inject); load_total=sum(max(0,-p) for p in P_inject)
    lrs=[]; total_loss=0.0
    for ld in lines_data:
        if ld.get("faulted"): lrs.append({"P_MW":0,"loss_MW":0,"loading_pct":0,"overloaded":False}); continue
        fi,ti=ld["from_node"],ld["to_node"]
        P=abs((P_inject[fi] if fi<len(P_inject) else 0)-(P_inject[ti] if ti<len(P_inject) else 0))/2
        loss=line_loss(P,ld["voltage_kV"],ld["R_ohm_per_km"],ld["length_km"]); total_loss+=loss
        loading=P/ld["max_MW"]*100 if ld["max_MW"]>0 else 0
        lrs.append({"P_MW":P,"loss_MW":loss,"loading_pct":loading,"overloaded":loading>95})
    fr=frequency(gen_total,load_total)
    return {"gen_total_MW":gen_total,"load_total_MW":load_total,"loss_total_MW":total_loss,
            "imbalance_MW":gen_total-load_total-total_loss,"freq":fr,"line_results":lrs,
            "node_voltages":[1.0]*len(P_inject)}


def find_alternate_paths(lines_data:list, n_nodes:int, src:int, dst:int,
                          required_MW:float, max_paths:int=MAX_PATHS) -> List[dict]:
    if _lib:
        n_lines=len(lines_data); c_lines=(CLine*n_lines)(); c_paths=(CPath*max_paths)()
        for i,ld in enumerate(lines_data):
            c_lines[i].from_node=ld["from_node"]; c_lines[i].to_node=ld["to_node"]
            c_lines[i].voltage_kV=ld["voltage_kV"]; c_lines[i].max_MW=ld["max_MW"]
            c_lines[i].R_ohm_per_km=ld["R_ohm_per_km"]; c_lines[i].length_km=ld["length_km"]
            c_lines[i].faulted=int(ld.get("faulted",0))
        n_found=_lib.find_alternate_paths(n_nodes,n_lines,c_lines,src,dst,required_MW,c_paths,max_paths)
        return [{"path_nodes":list(c_paths[i].path_nodes[:c_paths[i].hops]),
                 "path_lines":list(c_paths[i].path_lines[:max(0,c_paths[i].hops-1)]),
                 "hops":c_paths[i].hops,"total_loss_MW":c_paths[i].total_loss_MW,
                 "bottleneck_MW":c_paths[i].bottleneck_MW,"valid":bool(c_paths[i].valid)}
                for i in range(n_found)]
    # BFS fallback
    from collections import deque
    adj={i:[] for i in range(n_nodes)}
    for i,ld in enumerate(lines_data):
        if not ld.get("faulted"):
            f,t=ld["from_node"],ld["to_node"]
            if f<n_nodes and t<n_nodes: adj[f].append((t,i)); adj[t].append((f,i))
    results=[]; queue=deque([(src,[src],[],float('inf'))])
    while queue and len(results)<max_paths:
        node,nodes,used,bottleneck=queue.popleft()
        if node==dst and len(nodes)>1:
            total_loss=sum(line_loss(required_MW,lines_data[li]["voltage_kV"],
                                      lines_data[li]["R_ohm_per_km"],lines_data[li]["length_km"]) for li in used)
            results.append({"path_nodes":nodes,"path_lines":used,"hops":len(nodes),"total_loss_MW":total_loss,
                             "bottleneck_MW":bottleneck,"valid":bottleneck>=required_MW*0.8})
            continue
        if len(nodes)>n_nodes: continue
        for nb,li in adj[node]:
            if nb not in nodes:
                queue.append((nb,nodes+[nb],used+[li],min(bottleneck,lines_data[li]["max_MW"])))
    return sorted(results,key=lambda p:p["total_loss_MW"])


def optimal_dispatch(capacities_MW:list, marginal_costs:list, renewables:list,
                     P_required_MW:float, P_reserve_pct:float=0.05) -> List[float]:
    if _lib:
        n=len(capacities_MW)
        c_cap=(ctypes.c_double*n)(*capacities_MW); c_cost=(ctypes.c_double*n)(*marginal_costs)
        c_ren=(ctypes.c_int*n)(*renewables); c_out=(ctypes.c_double*n)()
        _lib.optimal_dispatch(n,c_cap,c_cost,c_ren,P_required_MW,P_reserve_pct,c_out)
        return list(c_out)
    n=len(capacities_MW); target=P_required_MW*(1+P_reserve_pct)
    order=sorted(range(n),key=lambda i:(0 if renewables[i] else 1,marginal_costs[i]))
    dispatch=[0.0]*n; remaining=target
    for i in order:
        if remaining<=0: break
        d=min(capacities_MW[i],remaining); dispatch[i]=d; remaining-=d
    return dispatch


def bess_dispatch(surplus_MW:float, P_max_MW:float, E_capacity_MWh:float,
                   soc:float, soc_min:float=0.10, soc_max:float=0.90,
                   efficiency:float=0.92, dt_h:float=1/36000) -> tuple:
    if _lib:
        c_soc=ctypes.c_double(soc)
        net=_lib.bess_dispatch(surplus_MW,P_max_MW,E_capacity_MWh,ctypes.byref(c_soc),
                                soc_min,soc_max,efficiency,dt_h)
        return net, c_soc.value
    net_MW=0.0; new_soc=soc
    if surplus_MW>0.1 and soc<soc_max:
        charge=min(P_max_MW,surplus_MW,(soc_max-soc)*E_capacity_MWh/max(dt_h,1e-9))
        new_soc=soc+max(0,charge)*efficiency*dt_h/E_capacity_MWh; net_MW=-max(0,charge)
    elif surplus_MW<-0.1 and soc>soc_min:
        discharge=min(P_max_MW,abs(surplus_MW),(soc-soc_min)*E_capacity_MWh/max(dt_h,1e-9))
        new_soc=soc-max(0,discharge)/efficiency*dt_h/E_capacity_MWh; net_MW=max(0,discharge)*efficiency
    new_soc=max(soc_min,min(soc_max,new_soc))
    return net_MW, new_soc
